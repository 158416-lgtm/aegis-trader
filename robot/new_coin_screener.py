"""Evaluador de monedas nuevas: detecta subidas de volumen y valida si son operables.

Escanea los futuros de Binance buscando:
1. Monedas con subida de volumen reciente (picos vs su media)
2. Con historial suficiente para evaluar (>= 60 velas 1h)
3. Valida con backtest de ruptura 1h excluyendo el pump inicial del listado
4. Filtra las ya bombeadas (>20% en 48h = perseguir, no anticipar)
5. Puntúa por novedad del listado (más nuevas = mayor prioridad)

Solo recomienda las que pasan la validación. Las memecoins tienen riesgo alto:
este módulo NO opera solo, solo propone candidatas para revisión manual.
"""
from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timezone


def fetch_24h_tickers() -> list[dict]:
    """Todos los tickers 24h de futuros USDT."""
    with urllib.request.urlopen(
        "https://fapi.binance.com/fapi/v1/ticker/24hr", timeout=15
    ) as resp:
        tickers = json.loads(resp.read())
    return [t for t in tickers if t.get("symbol", "").endswith("USDT")]


def crypto_listing_metadata() -> dict[str, dict]:
    """Metadatos de cada símbolo de futuros: tipo real y fecha de listado.

    Distingue criptomonedas (`underlyingType=COIN`) de acciones tokenizadas
    (`EQUITY`/`HK_EQUITY`, alto market cap) — estas últimas no son memecoins
    y no deben aparecer en el evaluador de monedas nuevas. `onboardDate` da la
    fecha exacta de listado en Binance Futures.
    """
    try:
        with urllib.request.urlopen(
            "https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=15
        ) as resp:
            info = json.loads(resp.read())
    except Exception:
        return {}
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    out: dict[str, dict] = {}
    for s in info.get("symbols", []):
        if s.get("status") != "TRADING" or s.get("quoteAsset") != "USDT":
            continue
        underlying = str(s.get("underlyingType") or "")
        onboard = int(s.get("onboardDate") or 0)
        out[s["symbol"]] = {
            "is_crypto": underlying == "COIN",
            "underlying_type": underlying,
            "onboard_date": onboard,
            "listing_days_onboard": (
                round((now_ms - onboard) / 86_400_000, 1) if onboard else None
            ),
        }
    return out


def new_listings(max_days: int = 30) -> list[dict]:
    """Criptomonedas listadas en Binance Futures hace <= `max_days`.

    Usa `onboardDate` (fecha real de listado) y excluye acciones tokenizadas.
    Son las candidatas más tempranas que el bot puede ver — antes de que el
    volumen y el market cap se disparen.
    """
    meta = crypto_listing_metadata()
    result = []
    for symbol, m in meta.items():
        if not m.get("is_crypto"):
            continue
        days = m.get("listing_days_onboard")
        if days is None or days > max_days:
            continue
        result.append(
            {
                "symbol": symbol,
                "listing_days": days,
                "onboard_date": m.get("onboard_date"),
            }
        )
    result.sort(key=lambda x: x["listing_days"])
    return result


def volume_surge_candidates(
    tickers: list[dict], *, min_quote_volume_m: float = 50.0, top_n: int = 20
) -> list[dict]:
    """Candidatas por volumen alto y cambio fuerte en 24h.

    Filtra por volumen mínimo en USDT para evitar ilíquidas, y ordena por
    una puntuación combinada de volumen + movimiento absoluto.
    """
    scored = []
    for t in tickers:
        try:
            vol_m = float(t.get("quoteVolume", 0)) / 1e6
            chg = abs(float(t.get("priceChangePercent", 0)))
        except (TypeError, ValueError):
            continue
        if vol_m < min_quote_volume_m:
            continue
        # Puntuación: volumen (log) + movimiento
        import math

        score = math.log10(max(vol_m, 1)) * 10 + chg
        scored.append(
            {
                "symbol": t["symbol"],
                "change_pct": float(t.get("priceChangePercent", 0)),
                "volume_m": vol_m,
                "score": round(score, 1),
            }
        )
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_n]


def history_depth(client, symbol: str, interval: str = "1h") -> dict:
    """Cuántas velas 1h tiene y desde cuándo (para saber si es nueva)."""
    try:
        candles = client.candles(symbol, interval, 1000)
    except Exception as error:
        return {"symbol": symbol, "error": str(error)[:60]}
    if not candles:
        return {"symbol": symbol, "error": "sin velas"}
    first = datetime.fromtimestamp(
        candles[0].open_time / 1000, tz=timezone.utc
    ).strftime("%Y-%m-%d")
    return {
        "symbol": symbol,
        "candles": len(candles),
        "since": first,
        "last_price": candles[-1].close,
        "enough_history": len(candles) >= 60,
    }


def market_context(symbol: str) -> dict:
    """Contexto de mercado del símbolo para desempatar candidatas.

    Incluye tres señales institucionales reales (aunque ninguna predice pumps
    por sí sola, juntas ayudan a descartar trampas):
      - taker_buy_ratio: % de volumen que fue compra agresiva (order flow)
      - oi_change_6h: cambio % del open interest (dinero posicionado)
      - funding_rate: tasa actual (extremas = trade muy concurrido, evitar)
    """
    out: dict = {"symbol": symbol}
    try:
        url = (
            "https://fapi.binance.com/fapi/v1/klines"
            f"?symbol={symbol}&interval=1h&limit=6"
        )
        with urllib.request.urlopen(url, timeout=10) as resp:
            k = json.loads(resp.read())
        vol = sum(float(x[5]) for x in k)
        taker_buy = sum(float(x[9]) for x in k)
        out["taker_buy_ratio"] = round(taker_buy / vol, 3) if vol else None
    except Exception:
        out["taker_buy_ratio"] = None
    try:
        url = (
            "https://fapi.binance.com/futures/data/openInterestHist"
            f"?symbol={symbol}&period=1h&limit=7"
        )
        with urllib.request.urlopen(url, timeout=10) as resp:
            oi = json.loads(resp.read())
        if len(oi) >= 7:
            first = float(oi[0]["sumOpenInterestValue"])
            last = float(oi[-1]["sumOpenInterestValue"])
            out["oi_change_6h"] = round((last - first) / first * 100, 2) if first else None
        else:
            out["oi_change_6h"] = None
    except Exception:
        out["oi_change_6h"] = None
    try:
        url = f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={symbol}"
        with urllib.request.urlopen(url, timeout=10) as resp:
            d = json.loads(resp.read())
        out["funding_rate"] = round(float(d.get("lastFundingRate", 0)) * 100, 4)
    except Exception:
        out["funding_rate"] = None
    return out


def listing_age_days(symbol: str) -> int | None:
    """Días desde el listado real (kline diario más antiguo disponible).

    Las más nuevas tienen mayor prioridad para anticipación, pero necesitan
    mínimo 60 velas 1h para validar. Devuelve None si no se puede determinar.
    """
    try:
        url = (
            "https://fapi.binance.com/fapi/v1/klines"
            f"?symbol={symbol}&interval=1d&startTime=1577836800000&limit=1"
        )
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read())
        if not data:
            return None
        first_ms = int(data[0][0])
        now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
        return max(0, (now_ms - first_ms) // 86_400_000)
    except Exception:
        return None


def already_pumped(client, symbol: str, *, threshold_pct: float = 20.0) -> dict:
    """¿Ya subió demasiado en 48h? Si es así, entrar sería perseguir, no anticipar.

    RAYSOL (+28% en 48h) fue correctamente rechazada por esto: el backtest puede
    salir bien pero la entrada real llegaría tarde. Devuelve True si hay que
    evitarla por ahora.
    """
    try:
        candles = client.candles(symbol, "1h", 60)
    except Exception as error:
        return {"pumped": False, "detail": str(error)[:60]}
    if len(candles) < 48:
        return {"pumped": False, "detail": "poco historial"}
    chg = (candles[-1].close - candles[-48].close) / candles[-48].close * 100
    return {
        "pumped": abs(chg) >= threshold_pct,
        "chg_48h": round(chg, 1),
    }


def volume_acceleration(client, symbol: str, interval: str = "1h") -> dict:
    """¿El volumen está ACELERANDO (creciendo en varios periodos seguidos)?

    Un pico aislado suele ser ruido. Tres periodos consecutivos de volumen
    creciente indican interés sostenido = mejor señal de anticipación que
    un solo pico.
    """
    try:
        candles = client.candles(symbol, interval, 100)
    except Exception as error:
        return {"accelerating": False, "detail": str(error)[:60]}
    if len(candles) < 60:
        return {"accelerating": False, "detail": "poco historial"}
    vols = [x.volume for x in candles]
    # Tres bloques de 8 velas: ¿cada uno mayor que el anterior?
    b1 = sum(vols[-24:-16]) / 8
    b2 = sum(vols[-16:-8]) / 8
    b3 = sum(vols[-8:]) / 8
    accelerating = b1 > 0 and b2 > b1 * 1.2 and b3 > b2 * 1.2
    return {
        "accelerating": accelerating,
        "blocks": [round(b1), round(b2), round(b3)] if b1 else [],
    }


def detect_fresh_surge(client, symbol: str, interval: str = "1h") -> dict:
    """¿El volumen está subiendo AHORA (últimas 6 velas vs media 48)?

    Esto es lo más cercano a "anticipación" que los datos respaldan: no predice
    el pump, pero detecta su inicio en horas en vez de días. Devuelve la fuerza
    de la subida actual para priorizar alertas.
    """
    try:
        candles = client.candles(symbol, interval, 100)
    except Exception as error:
        return {"symbol": symbol, "fresh": False, "detail": str(error)[:60]}
    if len(candles) < 60:
        return {"symbol": symbol, "fresh": False, "detail": "poco historial"}
    vols = [x.volume for x in candles]
    avg_48 = sum(vols[-54:-6]) / 48
    recent_6 = sum(vols[-6:]) / 6
    # Precio: ¿subiendo en las últimas 6 velas?
    price_chg = (
        (candles[-1].close - candles[-6].close) / candles[-6].close * 100
        if candles[-6].close else 0
    )
    ratio = recent_6 / avg_48 if avg_48 > 0 else 0
    fresh = ratio >= 1.8 and price_chg > 2.0
    return {
        "symbol": symbol,
        "fresh": fresh,
        "volume_ratio": round(ratio, 2),
        "price_chg_6h": round(price_chg, 1),
    }


def auto_monitor_loop(
    client,
    storage,
    alerts,
    *,
    interval_seconds: int = 1800,
    running_flag=None,
    on_candidate=None,
):
    """Monitoreo continuo de monedas nuevas (hilo en segundo plano).

    Cada `interval_seconds` (default 30 min):
    1. Escanea tickers por subidas de volumen
    2. Filtra las ya bombeadas (>20% en 48h = perseguir, no anticipar)
    3. Verifica si la subida es FRESCA + volumen ACELERANDO
    4. Si es fresca + acelerando + validación APTA + no alertada → alerta
       por webhook y llama a `on_candidate` para el dashboard

    `running_flag` es un callable que devuelve True mientras debe seguir.
    """
    import time as _time

    seen_alerted: set[str] = set()
    while True:
        try:
            if running_flag is not None and not running_flag():
                return
            tickers = fetch_24h_tickers()
            cands = volume_surge_candidates(
                tickers, min_quote_volume_m=50.0, top_n=25
            )
            for cand in cands:
                sym = cand["symbol"]
                if sym in seen_alerted:
                    continue
                # Filtro 1: no perseguir las ya bombeadas
                pump = already_pumped(client, sym)
                if pump.get("pumped"):
                    continue
                # Filtro 2: subida fresca AHORA
                fresh = detect_fresh_surge(client, sym)
                if not fresh.get("fresh"):
                    continue
                # Filtro 3: volumen acelerando (no pico aislado)
                accel = volume_acceleration(client, sym)
                if not accel.get("accelerating"):
                    continue
                # Filtro 4: no operar si el funding es extremo (trade muy
                # concurrido); evita pagar primas abusivas.
                ctx = market_context(sym)
                funding = ctx.get("funding_rate")
                if funding is not None and abs(funding) > 0.05:
                    continue
                validation = validate_candidate(client, sym)
                if validation.get("verdict") != "APTA":
                    continue
                seen_alerted.add(sym)
                payload = {
                    "symbol": sym,
                    "change_pct": cand.get("change_pct"),
                    "volume_m": cand.get("volume_m"),
                    "volume_ratio": fresh.get("volume_ratio"),
                    "price_chg_6h": fresh.get("price_chg_6h"),
                    "backtest_ops": validation.get("ops"),
                    "backtest_net": validation.get("net"),
                    "backtest_win": validation.get("win_rate"),
                    "listing_days": listing_age_days(sym),
                    **ctx,
                }
                storage.event("NEW_COIN_SURGE_DETECTED", payload)
                alerts.notify("NEW_COIN_SURGE_DETECTED", payload)
                if on_candidate:
                    try:
                        on_candidate(payload)
                    except Exception:
                        pass
        except Exception:
            pass
        for _ in range(int(interval_seconds / 10)):
            if running_flag is not None and not running_flag():
                return
            _time.sleep(10)


def validate_candidate(client, symbol: str, interval: str = "1h") -> dict:
    """Backtest de ruptura 1h excluyendo el pump inicial del listado.

    Devuelve el resultado maduro (sin las primeras 200 velas) y el veredicto.
    """
    import os

    os.environ.setdefault("AEGIS_TRAILING_ENABLED", "false")
    from robot.strategy import TrendBreakoutStrategy, strategy_config_for_interval
    from robot.paper import PaperBroker
    from robot.risk import RiskManager

    try:
        candles = client.candles(symbol, interval, 1000)
    except Exception as error:
        return {"symbol": symbol, "verdict": "ERROR", "detail": str(error)[:60]}
    if len(candles) < 260:
        return {
            "symbol": symbol,
            "verdict": "SIN_DATOS",
            "detail": f"solo {len(candles)} velas",
        }
    from datetime import datetime, timezone

    strategy = TrendBreakoutStrategy(strategy_config_for_interval(interval))
    warmup = strategy.config.slow_ema + 10
    # Fase madura: saltar el pump del listado
    mature = candles[200:]
    current_day = {"value": ""}
    broker = PaperBroker(
        1000, 1000, day_provider=lambda: current_day["value"]
    )
    risk = RiskManager()
    pending = None
    for index in range(warmup, len(mature)):
        candle = mature[index]
        # day_provider real desde la vela (si no, el límite diario bloquea
        # todo tras 5 entradas y la validación sale mal)
        current_day["value"] = datetime.fromtimestamp(
            candle.open_time / 1000, tz=timezone.utc
        ).date().isoformat()
        if pending is not None and not broker.position:
            broker.open(
                pending, risk, candle.open_time,
                entry_price=candle.open, symbol="X", interval="X",
            )
            pending = None
        trade = broker.on_candle(candle, risk)
        if trade and trade.get("reason") == "STOP":
            broker.cooldown_until = int(trade["closed_at"]) + 3600000 * 2
        if not broker.position:
            signal = strategy.evaluate(mature[:index])
            if signal.action in {"LONG", "SHORT"}:
                pending = signal
    pnls = [t["net_pnl"] for t in broker.trades]
    wins = [p for p in pnls if p > 0]
    net = sum(pnls)
    win_rate = len(wins) / len(pnls) if pnls else 0
    verdict = (
        "APTA" if net > 0 and win_rate >= 0.35
        else ("DUDOSA" if net > 0 else "NO_APTA")
    )
    return {
        "symbol": symbol,
        "verdict": verdict,
        "ops": len(pnls),
        "net": round(net, 1),
        "win_rate": round(win_rate, 2),
    }
