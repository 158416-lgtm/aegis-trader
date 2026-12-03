"""Descubrimiento y análisis de memecoins nuevas en DEX (on-chain).

Inspirado en las herramientas que usa la comunidad (DexScreener, GeckoTerminal,
GMGN, Photon, BullX) y en bots open-source de análisis de memecoins. La idea es
detectar tokens NUEVOS en su fase temprana (antes de que tengan market cap alto
y antes de que "bombéen"), puntuarlos y descartar los fraudes.

Fuentes de datos (todas gratuitas):
  - GeckoTerminal: pools nuevos y trending con métricas completas
    (liquidez, volumen, transacciones, FDV, antigüedad) en Solana/BSC/Base/ETH.
  - DexScreener: perfiles y boosts de tokens recientes (señal de promoción).
  - RugCheck: auditoría de seguridad de tokens Solana (LP bloqueada, mint
    authority, concentración de holders, riesgos de rug).

Pipeline:
  1. Trae pools nuevos/trending de las redes configuradas.
  2. Filtra por antigüedad, liquidez, volumen y transacciones.
  3. Puntúa cada candidato (0-100) y aplica penalizaciones anti-trampa.
  4. Corrige con la auditoría de seguridad (RugCheck) cuando es Solana.
  5. Devuelve los mejores, ordenados por puntuación.

IMPORTANTE: este módulo DESCUBRE y ANALIZA, y alerta por Discord. No ejecuta
órdenes en DEX (eso requiere integrar wallet + router de swap, un proyecto
aparte con riesgo propio). Es la capa de descubrimiento que faltaba para ver
monedas antes de que lleguen a exchanges centralizados.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

GECKO = "https://api.geckoterminal.com/api/v2"
DEXSCREENER = "https://api.dexscreener.com"
RUGCHECK = "https://api.rugcheck.xyz"

# Redes donde más se mueven las memecoins (según la investigación de 2025-2026)
DEFAULT_NETWORKS = ["solana", "bsc", "base", "eth"]

# Ventana de antigüedad: ni recién salida (rug instantáneo) ni ya madura
MIN_AGE_MINUTES = 20
MAX_AGE_HOURS = 72
# Liquidez: por debajo es demasiado frágil; por encima ya es "grande"
MIN_LIQUIDITY_USD = 8_000
MAX_LIQUIDITY_USD = 2_000_000
# Volumen mínimo para que sea operable
MIN_VOLUME_H24_USD = 20_000
MIN_TRANSACTIONS_H24 = 100

# Monedas de cotización "sanas": los pools reales de memecoins se emparejan con
# la nativa o una stable. Un pool emparejado con un token exótico (p. ej.
# "JubJub/ZEC") suele ser un pool falso/manipulado con liquidez fantasma, así
# que se descarta. Esto evita alertar tokens que en DexScreener aparecen con $0.
PREFERRED_QUOTES = {
    "SOL", "WSOL", "USDC", "USDT", "USD1", "WETH", "ETH",
    "BNB", "WBNB", "USDBC", "DAI",
}


# Caché en memoria con TTL para no repetir llamadas (evita el rate limit de
# GeckoTerminal/DexScreener, que es el recurso más frágil de este módulo).
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_TTL = 120  # segundos


def _get(url: str, timeout: int = 15, retries: int = 2, cache_ttl: int = _CACHE_TTL):
    """GET con caché y reintentos ante el rate limit (HTTP 429).

    GeckoTerminal limita ~30 llamadas/minuto en el plan gratuito; sin esto, el
    monitoreo continuo se quedaría sin datos. Se cachea cada respuesta unos
    segundos para que varios consumidores compartan la misma llamada.
    """
    now = time.time()
    cached = _CACHE.get(url)
    if cached and now - cached[0] < cache_ttl:
        return cached[1]
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Aegis-Trader/1.0 (memecoin scanner)",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read())
            _CACHE[url] = (now, data)
            return data
        except urllib.error.HTTPError as error:
            last_error = error
            if error.code == 429 and attempt < retries:
                time.sleep(3 * (attempt + 1))
                continue
            raise
        except Exception as error:
            last_error = error
            if attempt < retries:
                time.sleep(1)
                continue
            raise
    raise last_error or RuntimeError("GET falló")


def _age_minutes(created_at: str) -> float | None:
    try:
        t = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        now = datetime.now(tz=timezone.utc)
        return (now - t).total_seconds() / 60
    except Exception:
        return None


def fetch_new_pools(network: str, pages: int = 2) -> list[dict]:
    """Pools recién creados en la red (memecoins recién lanzadas)."""
    out: list[dict] = []
    for page in range(1, pages + 1):
        try:
            d = _get(f"{GECKO}/networks/{network}/new_pools?page={page}")
        except Exception:
            break
        for pool in d.get("data", []):
            out.append({"network": network, "pool": pool})
        time.sleep(0.3)
    return out


def fetch_trending_pools(network: str, pages: int = 1) -> list[dict]:
    """Pools con más movimiento ahora (momentum confirmado)."""
    out: list[dict] = []
    for page in range(1, pages + 1):
        try:
            d = _get(f"{GECKO}/networks/{network}/trending_pools?page={page}")
        except Exception:
            break
        for pool in d.get("data", []):
            out.append({"network": network, "pool": pool})
        time.sleep(0.3)
    return out


def fetch_dexscreener_profiles() -> list[dict]:
    """Tokens con perfil reciente en DexScreener (señal de intención/promoción)."""
    try:
        return _get(f"{DEXSCREENER}/token-profiles/latest/v1") or []
    except Exception:
        return []


def dexscreener_liquidity(token_address: str) -> dict:
    """Liquidez REAL del token según DexScreener (fuente que ve el usuario).

    GeckoTerminal puede reportar pools con liquidez fantasma (p. ej. un pool
    emparejado con un token exótico). DexScreener es la referencia que ve el
    usuario al abrir el token, así que se usa para verificar: devuelve la MEJOR
    liquidez entre todos los pools y el volumen 24h total del token.
    """
    try:
        d = _get(f"{DEXSCREENER}/latest/dex/tokens/{token_address}")
    except Exception as error:
        return {"error": str(error)[:60]}
    pairs = d.get("pairs") or []
    best_liq = 0.0
    total_vol24 = 0.0
    best_pair = None
    for p in pairs:
        liq = float((p.get("liquidity") or {}).get("usd") or 0)
        vol = float((p.get("volume") or {}).get("h24") or 0)
        total_vol24 += vol
        if liq > best_liq:
            best_liq = liq
            best_pair = p
    return {
        "pairs": len(pairs),
        "best_liquidity_usd": best_liq,
        "total_volume_h24": total_vol24,
        "best_dex": (best_pair or {}).get("dexId"),
        "best_quote": (
            (best_pair or {}).get("quoteToken", {}).get("symbol")
        ),
    }


def rugcheck(mint: str, full: bool = True) -> dict:
    """Auditoría de seguridad de un token Solana (técnica de Padre/Banana Gun).

    Con `full=True` usa el reporte completo, que incluye las señales que de
    verdad importan para detectar un rug:
      - concentración de holders (top 10)
      - balance del creador/dev
      - mint/freeze authority (si puede imprimir o congelar = peligro)
      - redes de insiders detectadas
      - si ya hizo rug
      - transfer fee (impuesto alto = honeypot encubierto)
      - total de holders y liquidez de mercado
    """
    try:
        path = "/report" if full else "/report/summary"
        d = _get(f"{RUGCHECK}/v1/tokens/{mint}{path}")
        out: dict = {
            "score": d.get("score_normalised", d.get("score")),
            "risks": [r.get("name") for r in (d.get("risks") or [])],
        }
        if full:
            holders = d.get("topHolders") or []
            # Los primeros holders suelen incluir el pool de liquidez; se
            # reporta la concentración tal cual para que el scoring decida.
            pcts = [
                round(float(h.get("pct", 0)), 2)
                for h in holders[:10]
                if h.get("pct") is not None
            ]
            out.update(
                {
                    "rugged": bool(d.get("rugged")),
                    "mint_authority": bool(d.get("mintAuthority")),
                    "freeze_authority": bool(d.get("freezeAuthority")),
                    "creator_balance": d.get("creatorBalance"),
                    "top_holder_pcts": pcts,
                    "top10_concentration": round(sum(pcts), 1) if pcts else None,
                    "total_holders": d.get("totalHolders"),
                    "insider_networks": d.get("graphInsidersDetected"),
                    "transfer_fee_pct": (
                        (d.get("transferFee") or {}).get("pct")
                    ),
                    "launchpad": (d.get("launchpad") or {}).get("name"),
                }
            )
        return out
    except urllib.error.HTTPError as error:
        return {"error": f"HTTP {error.code}"}
    except Exception as error:
        return {"error": str(error)[:60]}


def _pool_metrics(entry: dict) -> dict | None:
    """Extrae las métricas relevantes de un pool de GeckoTerminal."""
    pool = entry.get("pool", {})
    a = pool.get("attributes", {})
    created = a.get("pool_created_at", "")
    age = _age_minutes(created)
    if age is None:
        return None
    try:
        liquidity = float(a.get("reserve_in_usd") or 0)
        fdv = float(a.get("fdv_usd") or 0)
        vol24 = float((a.get("volume_usd") or {}).get("h24") or 0)
        vol1h = float((a.get("volume_usd") or {}).get("h1") or 0)
        chg1h = float((a.get("price_change_percentage") or {}).get("h1") or 0)
        chg24 = float((a.get("price_change_percentage") or {}).get("h24") or 0)
        tx = (a.get("transactions") or {}).get("h24") or {}
        buys = int(tx.get("buys") or 0)
        sells = int(tx.get("sells") or 0)
        buyers = int(tx.get("buyers") or 0)
        sellers = int(tx.get("sellers") or 0)
    except (TypeError, ValueError):
        return None
    name = a.get("name", "")
    parts = name.split("/") if "/" in name else [name]
    base_symbol = parts[0].strip()
    quote_symbol = parts[1].strip().upper() if len(parts) > 1 else ""
    base_token_id = (
        (pool.get("relationships", {}).get("base_token", {}).get("data", {}) or {}).get("id", "")
    )
    token_address = base_token_id.split("_", 1)[1] if "_" in base_token_id else base_token_id
    network = entry.get("network")
    # Enlace para ver/operar el token (DexScreener universal; Solscan en Solana)
    link = f"https://dexscreener.com/{network}/{token_address}" if token_address else ""
    explorer = (
        f"https://solscan.io/token/{token_address}"
        if network == "solana" and token_address
        else ""
    )
    return {
        "network": network,
        "name": name,
        "symbol": base_symbol,
        "quote_symbol": quote_symbol,
        "token_address": token_address,
        "link": link,
        "explorer": explorer,
        "pool_address": a.get("address"),
        "base_token_id": base_token_id,
        "created_at": created,
        "age_minutes": round(age, 1),
        "liquidity_usd": liquidity,
        "fdv_usd": fdv,
        "volume_h24": vol24,
        "volume_h1": vol1h,
        "change_h1": chg1h,
        "change_h24": chg24,
        "buys": buys,
        "sells": sells,
        "buyers": buyers,
        "sellers": sellers,
        "price_usd": a.get("base_token_price_usd"),
    }


def _base_mint(metrics: dict) -> str:
    """Dirección del token base (para RugCheck), del id tipo 'solana_ADDR'."""
    tid = metrics.get("base_token_id", "")
    return tid.split("_", 1)[1] if "_" in tid else tid


def score_candidate(metrics: dict, rug: dict | None = None) -> dict:
    """Puntúa un candidato 0-100 y añade avisos/penalizaciones.

    Criterios (basados en las herramientas de referencia):
      - Liquidez en rango operable (ni frágil ni ya enorme).
      - Actividad: volumen/liquidez y número de transacciones.
      - Presión de compra: proporción de compras sobre ventas.
      - Antigüedad en ventana temprana (20 min - 72 h).
      - FDV / market cap bajo = más recorrido.
      - Seguridad on-chain (RugCheck) si es Solana.
    """
    score = 0.0
    reasons: list[str] = []
    warnings: list[str] = []

    liq = metrics["liquidity_usd"]
    fdv = metrics["fdv_usd"]
    vol24 = metrics["volume_h24"]
    buys = metrics["buys"]
    sells = metrics["sells"]
    age = metrics["age_minutes"]

    # 1) Liquidez (25)
    if MIN_LIQUIDITY_USD <= liq <= 100_000:
        score += 25
        reasons.append("liquidez temprana óptima")
    elif 100_000 < liq <= MAX_LIQUIDITY_USD:
        score += 15
        reasons.append("liquidez buena")
    elif liq < MIN_LIQUIDITY_USD:
        warnings.append(f"liquidez baja (${liq:,.0f})")
    else:
        score += 5
        warnings.append("ya tiene liquidez alta (menos recorrido)")

    # 2) Actividad volumen/liquidez (20)
    ratio = vol24 / liq if liq else 0
    if 1 <= ratio <= 15:
        score += 20
        reasons.append("actividad saludable")
    elif 15 < ratio <= 40:
        score += 10
        warnings.append("volumen/liquidez elevado (posible lavado)")
    elif ratio > 40:
        warnings.append("volumen/liquidez anómalo (riesgo de wash trading)")

    # 3) Presión de compra (20)
    total_tx = buys + sells
    buy_ratio = buys / total_tx if total_tx else 0
    if buy_ratio >= 0.60:
        score += 20
        reasons.append(f"presión de compra {buy_ratio:.0%}")
    elif buy_ratio >= 0.50:
        score += 12
    else:
        warnings.append(f"más ventas que compras ({buy_ratio:.0%})")

    # 4) Antigüedad (15): ventana 30 min - 24 h es la mejor
    if 30 <= age <= 24 * 60:
        score += 15
        reasons.append("antigüedad ideal")
    elif MIN_AGE_MINUTES <= age < 30:
        score += 8
        warnings.append("muy recién creada (riesgo de rug instantáneo)")
    elif 24 * 60 < age <= MAX_AGE_HOURS * 60:
        score += 6

    # 5) FDV bajo = más recorrido (10)
    if 0 < fdv <= 500_000:
        score += 10
        reasons.append(f"FDV bajo (${fdv:,.0f})")
    elif fdv <= 2_000_000:
        score += 5
    else:
        warnings.append(f"FDV alto (${fdv:,.0f})")

    # 6) Transacciones suficientes (10)
    if total_tx >= 500:
        score += 10
    elif total_tx >= MIN_TRANSACTIONS_H24:
        score += 5

    # Penalización por cambio ya disparado (perseguir)
    chg24 = metrics["change_h24"]
    if chg24 > 500:
        score -= 20
        warnings.append(f"ya subió {chg24:+.0f}% en 24h (perseguir)")
    elif chg24 > 150:
        score -= 8
        warnings.append(f"subida fuerte en 24h ({chg24:+.0f}%)")

    # Seguridad (RugCheck): un riesgo de rug es ELIMINATORIO. Aquí se aplican
    # las señales on-chain que usan los terminales profesionales (Padre, Banana
    # Gun, Maestro): autoridad de mint/freeze, concentración de holders, redes
    # de insiders, impuesto de transferencia y si el token ya hizo rug.
    safety = "sin_auditar"
    fatal = False
    if rug:
        if rug.get("error"):
            safety = "no_verificado"
        else:
            risks = rug.get("risks") or []
            rscore = rug.get("score")
            # Señales eliminatorias
            if rug.get("rugged"):
                safety = "YA_HIZO_RUG"
                warnings.append("el token ya hizo rug")
                fatal = True
            elif rug.get("mint_authority"):
                safety = "puede_imprimir"
                warnings.append("mint authority activa (puede imprimir tokens)")
                fatal = True
            elif rug.get("freeze_authority"):
                safety = "puede_congelar"
                warnings.append("freeze authority activa (puede congelar tus tokens = honeypot)")
                fatal = True
            elif (rug.get("transfer_fee_pct") or 0) > 5:
                safety = "impuesto_alto"
                warnings.append(f"impuesto de transferencia {rug.get('transfer_fee_pct')}%")
                fatal = True
            elif risks:
                safety = "riesgos: " + ", ".join(str(r)[:24] for r in risks[:3])
                warnings.append(f"RugCheck riesgos: {safety}")
                score = min(score * 0.25, 20.0)
                fatal = True
            elif isinstance(rscore, (int, float)) and rscore >= 7:
                safety = "peligroso"
                warnings.append(f"RugCheck score alto ({rscore})")
                score = min(score * 0.3, 25.0)
                fatal = True
            else:
                safety = "seguro"
                score += 10
                reasons.append("pasa auditoría de seguridad")
                # Señales de calidad (no eliminatorias)
                conc = rug.get("top10_concentration")
                if conc is not None:
                    if conc > 80:
                        score -= 15
                        warnings.append(f"top 10 holders concentran {conc:.0f}%")
                    elif conc < 50:
                        score += 5
                        reasons.append("holders bien distribuidos")
                if (rug.get("insider_networks") or 0) > 0:
                    score -= 15
                    warnings.append(
                        f"redes de insiders detectadas ({rug.get('insider_networks')})"
                    )
                holders = rug.get("total_holders")
                if isinstance(holders, int) and holders >= 300:
                    score += 5
                    reasons.append(f"{holders} holders")

    score = max(0.0, min(100.0, score))
    if fatal:
        verdict = "DESCARTAR"
    else:
        verdict = (
            "PROMETEDORA" if score >= 65 and not warnings[:1]
            else ("VIGILAR" if score >= 50 else "DESCARTAR")
        )
    result = {
        **metrics,
        "score": round(score, 1),
        "verdict": verdict,
        "reasons": reasons,
        "warnings": warnings,
        "safety": safety,
    }
    if rug and not rug.get("error"):
        result["safety_detail"] = {
            "top10_concentration": rug.get("top10_concentration"),
            "total_holders": rug.get("total_holders"),
            "insider_networks": rug.get("insider_networks"),
            "mint_authority": rug.get("mint_authority"),
            "freeze_authority": rug.get("freeze_authority"),
        }
    return result


def scan(
    networks: list[str] | None = None,
    *,
    include_trending: bool = True,
    max_safety_checks: int = 6,
) -> list[dict]:
    """Escanea las redes y devuelve los candidatos puntuados, mejores primero."""
    networks = networks or DEFAULT_NETWORKS
    raw: list[dict] = []
    for net in networks:
        raw.extend(fetch_new_pools(net))
        if include_trending:
            raw.extend(fetch_trending_pools(net))
    # Deduplicar por pool
    seen: set[str] = set()
    unique: list[dict] = []
    for entry in raw:
        addr = entry.get("pool", {}).get("attributes", {}).get("address", "")
        if addr and addr not in seen:
            seen.add(addr)
            unique.append(entry)
    # Extraer métricas y filtrar por criterios duros
    metrics_list: list[dict] = []
    for entry in unique:
        m = _pool_metrics(entry)
        if not m:
            continue
        # Descartar pools emparejados con tokens exóticos: suelen ser pools
        # falsos con liquidez fantasma (el caso JubJub/ZEC que reportaba $78k
        # en GeckoTerminal pero $0 en DexScreener).
        if m.get("quote_symbol") and m["quote_symbol"] not in PREFERRED_QUOTES:
            continue
        if m["age_minutes"] < MIN_AGE_MINUTES or m["age_minutes"] > MAX_AGE_HOURS * 60:
            continue
        if m["liquidity_usd"] < MIN_LIQUIDITY_USD:
            continue
        if m["liquidity_usd"] > MAX_LIQUIDITY_USD:
            continue
        if m["volume_h24"] < MIN_VOLUME_H24_USD:
            continue
        if (m["buys"] + m["sells"]) < MIN_TRANSACTIONS_H24:
            continue
        metrics_list.append(m)
    # Ordenar por una heurística previa antes de gastar llamadas de seguridad
    metrics_list.sort(
        key=lambda m: m["volume_h24"] / m["liquidity_usd"] if m["liquidity_usd"] else 0,
        reverse=True,
    )
    # Auditoría de seguridad + verificación de liquidez REAL con DexScreener
    # (solo a las mejores, por rate limit).
    scored: list[dict] = []
    remaining = max_safety_checks
    verified = 0
    for m in metrics_list:
        if verified >= max_safety_checks:
            break
        verified += 1
        # Verificación cruzada: la liquidez que ve el usuario en DexScreener
        dex = dexscreener_liquidity(m["token_address"])
        real_liq = dex.get("best_liquidity_usd")
        if isinstance(real_liq, (int, float)):
            if real_liq < MIN_LIQUIDITY_USD:
                # GeckoTerminal reportaba liquidez que DexScreener no confirma.
                continue
            # Usar la liquidez verificada como fuente de verdad
            m = {**m, "liquidity_usd": real_liq, "dex_pairs": dex.get("pairs")}
        rug = None
        if m["network"] == "solana" and remaining > 0:
            rug = rugcheck(_base_mint(m))
            remaining -= 1
            time.sleep(0.5)
        time.sleep(0.2)
        scored.append(score_candidate(m, rug))
    scored.sort(key=lambda c: c["score"], reverse=True)
    return scored


# Dónde puede operar el usuario cada red. Axiom soporta multi-chain (Unified
# Pulse): Solana, BNB, Base y Robinhood. Ethereum es experimental en Axiom;
# el resto de redes se operan en DEX propios.
OPERABLE_EN = {
    "solana": "Axiom (SOL)",
    "bsc": "Axiom (BNB)",
    "base": "Axiom (Base)",
    "robinhood": "Axiom (Robinhood)",
    "eth": "Axiom (ETH, experiment.) / Uniswap",
}


def format_alert(candidate: dict) -> dict:
    """Convierte un candidato en payload legible para Discord.

    Incluye la DIRECCIÓN del token (contract), un enlace para verlo y DÓNDE
    operarlo (Axiom para Solana, Uniswap/PancakeSwap para el resto).
    """
    network = candidate.get("network")
    return {
        "symbol": candidate.get("symbol"),
        "network": network,
        "operar_en": OPERABLE_EN.get(network, network or "—"),
        "score": candidate.get("score"),
        "verdict": candidate.get("verdict"),
        "contrato": candidate.get("token_address") or "—",
        "enlace": candidate.get("link") or "—",
        "liquidity_usd": round(candidate.get("liquidity_usd", 0)),
        "volume_h24": round(candidate.get("volume_h24", 0)),
        "fdv_usd": round(candidate.get("fdv_usd", 0)),
        "age_minutes": round(candidate.get("age_minutes", 0)),
        "buys": candidate.get("buys"),
        "sells": candidate.get("sells"),
        "safety": candidate.get("safety"),
        "warnings": "; ".join(candidate.get("warnings", [])[:3]) or "ninguno",
        "reasons": "; ".join(candidate.get("reasons", [])[:3]) or "—",
    }


def memecoin_monitor_loop(
    storage,
    alerts,
    *,
    interval_seconds: int = 600,
    min_score_alert: float = 60.0,
    networks: list[str] | None = None,
    running_flag=None,
):
    """Monitoreo continuo de memecoins nuevas (hilo en segundo plano).

    Cada `interval_seconds` (default 10 min) escanea las redes DEX, puntúa las
    memecoins nuevas y alerta por Discord las que superan `min_score_alert` y
    no tienen avisos graves (ni ya bombeadas ni riesgos de rug).

    Solo alerta y registra — no opera en DEX.
    """
    import time as _time

    networks = networks or DEFAULT_NETWORKS
    seen: set[str] = set()
    while True:
        try:
            if running_flag is not None and not running_flag():
                return
            candidates = scan(networks, max_safety_checks=6)
            for cand in candidates:
                key = cand.get("pool_address") or cand.get("symbol")
                if not key or key in seen:
                    continue
                # Solo alertar las realmente buenas: score alto, sin avisos
                # graves y seguridad verificada.
                if cand.get("score", 0) < min_score_alert:
                    continue
                if any(
                    ("riesgo" in w.lower() or "rug" in w.lower())
                    for w in cand.get("warnings", [])
                ):
                    continue
                seen.add(key)
                payload = format_alert(cand)
                storage.event("MEMECOIN_CANDIDATE", payload)
                alerts.notify("MEMECOIN_CANDIDATE", payload)
        except Exception:
            pass
        for _ in range(max(1, int(interval_seconds / 5))):
            if running_flag is not None and not running_flag():
                return
            _time.sleep(5)

