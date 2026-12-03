"""Integración con la API de FOMO (fomoapi.io) para descubrir memecoins.

FOMO (fomo.family) es la app social de trading de memecoins. Su API pública
(fomoapi.io, independiente) expone las señales que de verdad importan para
entrar ANTES de que suba el precio:

  - Boards de tokens: trending, most-held y **graduated** (tokens early-stage,
    típicamente bajo $1M de market cap — justo lo que buscamos).
  - Stats por token: nº de holders, concentración del top 10, y flujo neto de
    compra/venta en ventanas de 5m/1h/4h/24h.
  - Devs del token: el deployer y los insiders con su posición y PnL — la señal
    de rug más barata que existe (si el dev está vendiendo, se ve aquí).
  - Holders smart money: qué traders seguidos por FOMO tienen el token.

Requiere una API key (gratis en https://fomoapi.io/dashboard, correo sin
contraseña). Se lee de AEGIS_FOMO_API_KEY. El plan gratis da 250.000 créditos/
mes (~1.000 llamadas normales); por eso el monitoreo es conservador por defecto.

Este módulo SOLO descubre y alerta; no ejecuta órdenes.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

FOMO_API = "https://api.fomoapi.io"

# Mapa red -> networkId que usa FOMO en algunos endpoints.
NETWORK_IDS = {
    "solana": 1399811149,
    "robinhood": 4663,
    "base": 8453,
    "bsc": 56,
    "eth": 1,
}
# Inverso: los boards devuelven la red como id numérico, no como texto.
NETWORK_NAMES = {v: k for k, v in NETWORK_IDS.items()}

# Monedas nativas por red (para saber dónde se opera)
OPERABLE_EN = {
    "solana": "Axiom / FOMO (SOL)",
    "base": "Axiom / FOMO (Base)",
    "bsc": "Axiom / FOMO (BNB)",
    "robinhood": "Axiom / FOMO (Robinhood)",
    "eth": "Axiom (ETH, experiment.) / Uniswap",
}


class FomoClient:
    """Cliente de la API de FOMO con seguimiento de créditos."""

    def __init__(self, api_key: str = ""):
        self.api_key = (api_key or os.getenv("AEGIS_FOMO_API_KEY", "")).strip()
        self.credits_remaining: int | None = None
        self.last_error: str | None = None
        self.calls = 0

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _get(self, path: str, params: dict | None = None, retries: int = 3):
        if not self.configured:
            self.last_error = "sin API key de FOMO"
            return None
        url = f"{FOMO_API}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(retries + 1):
            req = urllib.request.Request(
                url,
                headers={
                    "authorization": f"Bearer {self.api_key}",
                    "User-Agent": "Aegis-Trader/1.0 (fomo)",
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    remaining = resp.headers.get("x-credits-remaining")
                    if remaining is not None:
                        try:
                            self.credits_remaining = int(remaining)
                        except ValueError:
                            pass
                    self.calls += 1
                    self.last_error = None
                    return json.loads(resp.read())
            except urllib.error.HTTPError as error:
                code = error.code
                self.last_error = f"HTTP {code}"
                if code in (401, 402):  # sin key / sin créditos: no reintentar
                    return None
                if attempt < retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                return None
            except Exception as error:
                # Errores de red transitorios (DNS, "No route to host", timeout):
                # reintentar con espera creciente antes de darse por vencido.
                self.last_error = str(error)[:80]
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return None
        return None

    # ---------------------------------------------------------------- boards
    def token_board(self, board: str, limit: int = 25) -> list[dict]:
        """Board de tokens: 'trending', 'most-held' o 'graduated'.

        `graduated` son los early-stage (típicamente < $1M market cap): la mejor
        fuente para entrar antes de que suba.
        """
        d = self._get(f"/v2/leaderboard/tokens/{board}", {"limit": limit})
        if not d or d.get("available") is False:
            return []
        out = []
        for t in d.get("tokens", []):
            tok = t.get("token", {}) or {}
            out.append(
                {
                    "board": board,
                    "rank": t.get("rank"),
                    "symbol": tok.get("symbol"),
                    "name": tok.get("name"),
                    "address": tok.get("address"),
                    "network": _network_of({"network": t.get("network")}),
                    "holders": t.get("holders"),
                    "price_usd": t.get("priceUsd"),
                    "change_24h": t.get("change24h"),
                    "market_cap_usd": t.get("marketCapUsd"),
                    "image": t.get("image"),
                }
            )
        return out

    # ------------------------------------------------------------ por token
    def token_stats(self, address: str, network: str = "solana") -> dict:
        """Holders, concentración top 10 y flujo neto de compra/venta."""
        params = {}
        nid = NETWORK_IDS.get(network)
        if nid:
            params["networkId"] = nid
        d = self._get(f"/v2/token/{address}/stats", params or None)
        if not d:
            return {}
        return {
            "holders": d.get("holders"),
            "top10_holders_percent": d.get("top10HoldersPercent"),
            "flow": d.get("windows") or {},
        }

    def token_devs(self, address: str, network: str = "solana") -> list[dict]:
        """Deployer e insiders con su posición y PnL (señal de rug)."""
        params = {}
        nid = NETWORK_IDS.get(network)
        if nid:
            params["networkId"] = nid
        d = self._get(f"/v2/token/{address}/devs", params or None)
        if not d:
            return []
        return d.get("devs") or d.get("holders") or []

    def token_holders(self, address: str, limit: int = 20) -> list[dict]:
        """Traders seguidos por FOMO que tienen el token (smart money)."""
        d = self._get(f"/token/{address}/holders", {"limit": limit})
        if not d:
            return []
        return d.get("holders") or []


def score_token(token: dict, stats: dict | None = None, devs: list | None = None) -> dict:
    """Puntúa un token de FOMO (0-100) con market cap, holders, flujo y devs.

    Enfoque: premia market cap bajo (recorrido), muchos holders, buena
    distribución (top 10 bajo), flujo neto de compra positivo y ausencia de
    devs vendiendo. Penaliza lo contrario.
    """
    score = 0.0
    reasons: list[str] = []
    warnings: list[str] = []
    fatal = False

    mcap = token.get("market_cap_usd") or 0
    holders = (stats or {}).get("holders") or token.get("holders")
    top10 = (stats or {}).get("top10_holders_percent")
    flow = (stats or {}).get("flow") or {}

    # 1) Market cap (30): early-stage bajo = más recorrido; pero con suelo.
    if 0 < mcap <= 250_000:
        score += 30
        reasons.append(f"market cap muy bajo (${mcap:,.0f})")
    elif mcap <= 1_000_000:
        score += 24
        reasons.append(f"market cap bajo (${mcap:,.0f})")
    elif mcap <= 5_000_000:
        score += 14
    elif mcap <= 20_000_000:
        score += 6
    else:
        warnings.append(f"market cap alto (${mcap:,.0f})")

    # 2) Holders (20): más holders = más comunidad real.
    if isinstance(holders, int):
        if holders >= 1000:
            score += 20
            reasons.append(f"{holders} holders")
        elif holders >= 300:
            score += 14
        elif holders >= 100:
            score += 8
        else:
            warnings.append(f"pocos holders ({holders})")

    # 3) Distribución top 10 (20): menor concentración = menos riesgo de dump.
    if isinstance(top10, (int, float)):
        if top10 <= 30:
            score += 20
            reasons.append(f"bien distribuido (top10 {top10:.0f}%)")
        elif top10 <= 50:
            score += 10
        else:
            score -= 10
            warnings.append(f"top 10 concentra {top10:.0f}%")

    # 4) Flujo neto (20): compras dominan = entra dinero.
    h1 = flow.get("1h") or {}
    net1h = h1.get("netVolumeUsd")
    ratio = h1.get("buySellRatio")
    if isinstance(net1h, (int, float)) and net1h > 0:
        score += 12
        reasons.append(f"flujo neto 1h +${net1h:,.0f}")
    elif isinstance(net1h, (int, float)) and net1h < 0:
        warnings.append(f"flujo neto 1h ${net1h:,.0f}")
    if isinstance(ratio, (int, float)) and ratio >= 1.3:
        score += 8
        reasons.append(f"ratio compra/venta {ratio:.2f}")

    # 5) Devs / insiders (eliminatorio si están vendiendo fuerte)
    if devs:
        selling = [
            d
            for d in devs
            if d.get("isDev") and (d.get("realizedPnlUsd") or 0) > 0
            and (d.get("amount") or 0) == 0
        ]
        if selling:
            fatal = True
            warnings.append("el dev ya vendió su posición")
        elif any(d.get("isDev") for d in devs):
            warnings.append("el dev aún tiene tokens propios")

    score = max(0.0, min(100.0, score))
    verdict = (
        "DESCARTAR" if fatal
        else ("PROMETEDORA" if score >= 65 and not warnings else ("VIGILAR" if score >= 50 else "DESCARTAR"))
    )
    return {
        **token,
        "score": round(score, 1),
        "verdict": verdict,
        "reasons": reasons,
        "warnings": warnings,
    }


def _network_of(token: dict) -> str:
    """Nombre de red normalizado. FOMO puede devolver el id numérico o texto."""
    net = token.get("network")
    if isinstance(net, int):
        return NETWORK_NAMES.get(net, "solana")
    if isinstance(net, str) and net.strip():
        lowered = net.strip().lower()
        if lowered.isdigit():
            return NETWORK_NAMES.get(int(lowered), "solana")
        return lowered
    return "solana"


def scan(client: FomoClient, *, boards=("graduated", "trending"), enrich_top: int = 5) -> list[dict]:
    """Escanea los boards de FOMO y puntúa los tokens (con stats/devs del top)."""
    collected: dict[str, dict] = {}
    for board in boards:
        for t in client.token_board(board, limit=25):
            addr = t.get("address")
            if not addr:
                continue
            if addr not in collected:
                collected[addr] = t
    # Pre-ordenar por market cap ascendente (early-stage primero)
    ordered = sorted(collected.values(), key=lambda t: t.get("market_cap_usd") or 9e12)
    result = []
    for i, token in enumerate(ordered):
        stats = None
        devs = None
        if i < enrich_top and token.get("address"):
            net = _network_of(token)
            stats = client.token_stats(token["address"], net)
            devs = client.token_devs(token["address"], net)
            time.sleep(0.3)
        result.append(score_token(token, stats, devs))
    result.sort(key=lambda c: c["score"], reverse=True)
    return result


def format_alert(candidate: dict) -> dict:
    """Payload legible para Discord con contrato, red y dónde operar."""
    net = _network_of(candidate)
    addr = candidate.get("address") or ""
    link = f"https://dexscreener.com/{net}/{addr}" if addr else "—"
    return {
        "symbol": candidate.get("symbol"),
        "red": net,
        "operar_en": OPERABLE_EN.get(net, net),
        "board": candidate.get("board"),
        "score": candidate.get("score"),
        "verdict": candidate.get("verdict"),
        "market_cap_usd": round(candidate.get("market_cap_usd") or 0),
        "holders": candidate.get("holders"),
        "contrato": addr or "—",
        "enlace": link,
        "motivos": "; ".join(candidate.get("reasons", [])[:3]) or "—",
        "warnings": "; ".join(candidate.get("warnings", [])[:3]) or "ninguno",
    }


def fomo_stream_loop(
    storage,
    alerts,
    client: FomoClient,
    *,
    window_seconds: int = 900,
    min_unique_buyers: int = 5,
    min_volume_usd: float = 5000,
    enrich_per_hour: int = 6,
    running_flag=None,
):
    """Monitoreo en TIEMPO REAL del stream de FOMO (barato en créditos).

    Se conecta a `wss://api.fomoapi.io/ws/alerts` (una conexión = ~1 request;
    los mensajes son gratis) y escucha cada compra/venta que los usuarios de
    FOMO hacen. Agrega por token en una ventana deslizante y, cuando un token
    recibe suficientes compradores únicos o volumen, lo enriquece (stats) y
    alerta por Discord.

    Es la forma más eficiente de vigilar toda la noche: ~12% de los créditos
    mensuales del plan gratis, frente al 70%+ de hacer polling de boards.
    """
    import collections
    import websocket

    seen_alerted: set[str] = set()
    # token_address -> agregado en ventana
    agg: dict[str, dict] = {}
    enriched_this_hour = 0
    hour_start = time.time()

    def _enrich_and_alert(addr: str, data: dict) -> None:
        nonlocal enriched_this_hour
        net = data.get("chain") or "solana"
        stats = client.token_stats(addr, net)
        enriched_this_hour += 1
        candidate = {
            "symbol": data.get("symbol"),
            "network": net,
            "address": addr,
            "board": "stream",
            "market_cap_usd": None,
            "holders": (stats or {}).get("holders"),
            "score": 70.0,  # señal fuerte: compra coordinada en vivo
            "verdict": "PROMETEDORA",
            "reasons": [
                f"{data.get('unique_buyers', 0)} compradores únicos",
                f"volumen ${data.get('volume', 0):,.0f}",
            ],
            "warnings": [],
        }
        payload = format_alert(candidate)
        payload["trader"] = data.get("last_trader")
        storage.event("FOMO_STREAM_ALERT", payload)
        alerts.notify("FOMO_STREAM_ALERT", payload)

    while True:
        try:
            if running_flag is not None and not running_flag():
                return
            if not client.configured:
                time.sleep(60)
                continue
            ws = websocket.create_connection(
                f"wss://api.fomoapi.io/ws/alerts?key={client.api_key}",
                timeout=40,
            )
            while True:
                if running_flag is not None and not running_flag():
                    ws.close()
                    return
                try:
                    ws.settimeout(30)
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    raw = None
                except Exception:
                    break
                now = time.time()
                # Reset del contador de enriquecimiento cada hora
                if now - hour_start > 3600:
                    enriched_this_hour = 0
                    hour_start = now
                if raw:
                    try:
                        msg = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if msg.get("type") == "alert" and msg.get("alertType") == "buy":
                        addr = msg.get("tokenAddress")
                        if not addr:
                            continue
                        entry = agg.setdefault(
                            addr,
                            {
                                "symbol": msg.get("token"),
                                "chain": msg.get("chain"),
                                "traders": set(),
                                "volume": 0.0,
                                "first_seen": now,
                                "last_trader": None,
                            },
                        )
                        entry["traders"].add(msg.get("userId") or msg.get("trader"))
                        entry["volume"] += float(msg.get("usdValue") or 0)
                        entry["last_trader"] = msg.get("trader")
                # Evaluar la ventana
                for addr, entry in list(agg.items()):
                    if now - entry["first_seen"] > window_seconds:
                        del agg[addr]
                        continue
                    if addr in seen_alerted:
                        continue
                    buyers = len(entry["traders"])
                    vol = entry["volume"]
                    if buyers >= min_unique_buyers and vol >= min_volume_usd:
                        seen_alerted.add(addr)
                        if enriched_this_hour < enrich_per_hour:
                            _enrich_and_alert(
                                addr,
                                {
                                    "symbol": entry["symbol"],
                                    "chain": entry["chain"],
                                    "unique_buyers": buyers,
                                    "volume": vol,
                                    "last_trader": entry["last_trader"],
                                },
                            )
        except Exception:
            pass
        time.sleep(5)


def fomo_monitor_loop(
    storage,
    alerts,
    client: FomoClient,
    *,
    interval_seconds: int = 2700,
    min_score_alert: float = 65.0,
    running_flag=None,
):
    """Monitoreo continuo de FOMO (por defecto cada 45 min por los créditos).

    Escanea los boards, puntúa y alerta por Discord las PROMETEDORAS que no se
    alertaron antes. Solo alerta y registra — no opera.
    """
    seen: set[str] = set()
    while True:
        try:
            if running_flag is not None and not running_flag():
                return
            if client.configured:
                for cand in scan(client):
                    addr = cand.get("address")
                    if not addr or addr in seen:
                        continue
                    if cand.get("score", 0) < min_score_alert:
                        continue
                    if cand.get("verdict") != "PROMETEDORA":
                        continue
                    seen.add(addr)
                    payload = format_alert(cand)
                    storage.event("FOMO_CANDIDATE", payload)
                    alerts.notify("FOMO_CANDIDATE", payload)
        except Exception:
            pass
        for _ in range(max(1, int(interval_seconds / 15))):
            if running_flag is not None and not running_flag():
                return
            time.sleep(15)
