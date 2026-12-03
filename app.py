from dataclasses import replace
from dataclasses import replace
import json
import os
import threading
import time
import re
from functools import lru_cache
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


from robot.ai_reviewer import AIReviewer
from robot.alerts import AlertManager
from robot.backtest import run_backtest
from robot.binance import BinanceClient
from robot.discord_bot import DiscordBot
from robot.indicators import ema
from robot.live_account import LiveAccountMonitor
from robot.paper import PaperBroker
from robot.paper_cycle import find_largest_candle_gap, process_paper_candle
from robot.production_readiness import ProductionReadiness, ReadinessConfig
from robot.production_approval import ProductionApproval
from robot.risk import RiskConfig, RiskManager
from robot.storage import Storage
from robot.strategy import (
    StrategyConfig,
    STRATEGY_POLICY_VERSION,
    INTERVAL_MS,
    EmaCrossConfig,
    EmaCrossStrategy,
    MeanReversionStrategy,
    MeanReversionConfig,
    TrendBreakoutStrategy,
    strategy_config_for_interval,
)
from robot.testnet_execution import (
    ExecutionBlocked,
    LiveExecutionEngine,
    TestnetExecutionEngine,
)
from robot.trade_memory import TradeMemory
from robot.user_stream import UserDataStream

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA_DIR = ROOT / "data"
PORT = int(os.getenv("PORT", "8080"))
VALID_INTERVALS = ["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"]
LIVE_CANDLE_LIMIT = 500
BACKTEST_CANDLE_LIMIT = 1000
TESTNET_EXECUTION_ENABLED = os.getenv("AEGIS_TESTNET_EXECUTION", "false").lower() == "true"
RECONCILE_INTERVAL_SECONDS = max(10, int(os.getenv("AEGIS_RECONCILE_SECONDS", "20")))

storage = Storage(DATA_DIR / "aegis.db")
market = {
    "symbol": storage.setting("symbol", os.getenv("TRADING_SYMBOL", "BTCUSDT")).upper(),
    "interval": storage.setting("interval", os.getenv("TRADING_INTERVAL", "15m")),
    "version": 0,
}
testnet_client = BinanceClient(
    api_key=os.getenv("BINANCE_TESTNET_API_KEY", ""),
    api_secret=os.getenv("BINANCE_TESTNET_API_SECRET", ""),
    testnet=True,
)
live_market_client = BinanceClient(testnet=False)
live_execution_client = BinanceClient(testnet=False)
live_account = LiveAccountMonitor()
execution_mode = {"mode": "TESTNET" if TESTNET_EXECUTION_ENABLED else "PAPER_LOCAL"}
risk = RiskManager(
    RiskConfig(
        risk_per_trade=max(0.0001, float(os.getenv("AEGIS_RISK_PER_TRADE", "0.005"))),
        daily_loss_limit=max(0.001, float(os.getenv("AEGIS_DAILY_LOSS_LIMIT", "0.02"))),
        max_entries_per_day=max(1, int(os.getenv("AEGIS_MAX_ENTRIES_PER_DAY", "5"))),
    )
)
alerts = AlertManager(
    os.getenv("AEGIS_ALERT_WEBHOOK_URL", ""),
    on_result=lambda success, event, payload: storage.event(
        "ALERT_DELIVERED" if success else "ALERT_DELIVERY_FAILED",
        {"event": event, **payload},
    ),
)
trade_memory = TradeMemory(storage)
paper_snapshot = storage.snapshot("paper_broker")
paper_initial_equity = float(os.getenv("AEGIS_PAPER_INITIAL_EQUITY", "1000"))


def _discord_positions():
    engine = active_execution_engine()
    return list(getattr(engine, "positions", []))


def _discord_state():
    is_testnet = testnet_mode()
    is_live = live_mode()
    engine = active_execution_engine()
    balance = float(engine.account.get("totalWalletBalance", 0))
    with state_lock:
        sig = dict(state.get("signal") or {})
        running = state["running"]
    return {
        "running": running,
        "equity": balance,
        "realized_pnl": _realized_pnl_remote(engine) if (is_testnet or is_live) else broker.realized_pnl,
        "signal": sig,
    }


def _discord_close_position(symbol: str) -> str:
    engine = active_execution_engine()
    result = engine.close_position(symbol, reason="comando Discord")
    return f"{result}"


def _discord_close_all() -> str:
    engine = active_execution_engine()
    result = engine.close_all_positions(reason="comando Discord")
    return f"{result}"


discord_bot = DiscordBot(
    os.getenv("AEGIS_DISCORD_BOT_TOKEN", ""),
    interval_seconds=int(os.getenv("AEGIS_DISCORD_SUMMARY_SECONDS", "7200")),
    get_positions=_discord_positions,
    get_state=_discord_state,
    close_position=_discord_close_position,
    close_all=_discord_close_all,
    on_event=lambda name, data: storage.event(name, data),
)

broker = (
    PaperBroker.from_dict(paper_snapshot)
    if paper_snapshot
    else PaperBroker(paper_initial_equity, paper_initial_equity)
)
production_readiness = ProductionReadiness(
    storage,
    ReadinessConfig(
        observation_days=max(30, int(os.getenv("AEGIS_READINESS_DAYS", "30"))),
        minimum_paper_trades=max(30, int(os.getenv("AEGIS_READINESS_PAPER_TRADES", "30"))),
        minimum_active_days=max(10, int(os.getenv("AEGIS_READINESS_ACTIVE_DAYS", "10"))),
        minimum_testnet_entries=max(10, int(os.getenv("AEGIS_READINESS_TESTNET_ENTRIES", "10"))),
        maximum_drawdown=min(0.05, float(os.getenv("AEGIS_READINESS_MAX_DRAWDOWN", "0.05"))),
        minimum_profit_factor=max(1.10, float(os.getenv("AEGIS_READINESS_MIN_PROFIT_FACTOR", "1.10"))),
        require_alerts=os.getenv("AEGIS_READINESS_REQUIRE_ALERTS", "true").lower() == "true",
        require_paper_stats=os.getenv("AEGIS_READINESS_REQUIRE_PAPER", "true").lower() == "true",
    ),
    initial_equity=paper_initial_equity,
)
production_approval = ProductionApproval(
    storage,
    production_readiness,
    alerts.status,
    market_context=lambda: {
        "symbol": market["symbol"],
        "interval": market["interval"],
    },
)
# Migra operaciones paper existentes a la memoria idempotente al actualizar versiones.
for historical_trade in broker.trades:
    trade_memory.remember(historical_trade)
testnet_engine = TestnetExecutionEngine(
    client=testnet_client,
    risk=risk,
    storage=storage,
    enabled=TESTNET_EXECUTION_ENABLED,
    leverage=int(os.getenv("AEGIS_TESTNET_LEVERAGE", "2")),
    on_alert=alerts.notify,
)
user_stream = UserDataStream(testnet_client, testnet_engine.on_user_event)
live_risk = RiskManager(
    RiskConfig(
        risk_per_trade=0.001,
        daily_loss_limit=0.01,
        max_notional_multiple=1.0,
        fee_rate=risk.config.fee_rate,
        slippage_rate=risk.config.slippage_rate,
    )
)
live_engine = LiveExecutionEngine(
    client=live_execution_client,
    risk=live_risk,
    storage=storage,
    authorization_check=production_approval.authorization,
    leverage=1,
    on_alert=alerts.notify,
)
live_user_stream = UserDataStream(live_execution_client, live_engine.on_user_event)
AI_PROVIDER = os.getenv("AEGIS_AI_PROVIDER", "openai").strip().lower()
AI_MODEL = os.getenv("AEGIS_AI_MODEL", "").strip()
if not AI_MODEL and AI_PROVIDER == "openai":
    AI_MODEL = os.getenv("OPENAI_MODEL", "").strip()
ai_reviewer = AIReviewer(
    api_key=os.getenv("AEGIS_AI_API_KEY", os.getenv("OPENAI_API_KEY", "")),
    model=AI_MODEL,
    provider=AI_PROVIDER,
    base_url=os.getenv("AEGIS_AI_BASE_URL", ""),
)
state_lock = threading.Lock()
# Registro de qué perfil/estrategia abrió cada posición abierta (símbolo -> perfil).
# Las posiciones de Binance no traen su estrategia; este mapa lo conserva para que
# check_trend_reversal sepa si una posición es de tendencia (cierra si se revierte)
# o de reversión a la media (no cierra en el primer cruce, espera el rebote).
position_profiles: dict[str, str] = {}
state = {
    "running": False,
    "connected": False,
    "last_update": None,
    "last_error": None,
    "signal": None,
    "candles": [],
    "backtest": None,
    "last_processed_close_by_symbol": {},
    "catalog": [],
    "catalog_updated": None,
}


def testnet_mode() -> bool:
    return execution_mode["mode"] == "TESTNET"


def live_mode() -> bool:
    return execution_mode["mode"] == "LIVE"


def active_execution_engine():
    return live_engine if live_mode() else testnet_engine


def active_market_client() -> BinanceClient:
    return live_market_client


@lru_cache(maxsize=len(VALID_INTERVALS))
def active_strategy(interval: str) -> TrendBreakoutStrategy:
    """Perfil estable por temporalidad; cambios de entorno requieren reinicio."""
    config = strategy_config_for_interval(interval)
    values = config.__dict__.copy()
    optional_overrides = {
        "volume_multiplier": ("AEGIS_VOLUME_MULTIPLIER", float),
        "trend_slope_lookback": ("AEGIS_TREND_SLOPE_LOOKBACK", int),
        "structure_stop_period": ("AEGIS_STRUCTURE_STOP_PERIOD", int),
        "atr_percent_min": ("AEGIS_ATR_PERCENT_MIN", float),
        "atr_percent_max": ("AEGIS_ATR_PERCENT_MAX", float),
        "cooldown_after_stop": ("AEGIS_COOLDOWN_AFTER_STOP", int),
        "trailing_activation_atr": ("AEGIS_TRAILING_ACTIVATION_ATR", float),
        "trailing_distance_atr": ("AEGIS_TRAILING_DISTANCE_ATR", float),
    }
    for field, (environment_key, converter) in optional_overrides.items():
        stored = bot_setting(field, environment_key, "").strip()
        if stored:
            values[field] = converter(stored)
    stored_structure_stop = bot_setting("use_structure_stop", "AEGIS_STRUCTURE_STOP", "").strip()
    if stored_structure_stop:
        values["use_structure_stop"] = stored_structure_stop.lower() == "true"
    stored_trailing = bot_setting("use_trailing_stop", "AEGIS_TRAILING_ENABLED", "").strip()
    if stored_trailing:
        values["use_trailing_stop"] = stored_trailing.lower() == "true"
    return TrendBreakoutStrategy(StrategyConfig(**values))


def bot_setting(key: str, env_key: str, default: str) -> str:
    """Preferencia de configuración: SQLite (dashboard) > variable de entorno > valor base."""
    return storage.setting(key, os.getenv(env_key, default))


def active_symbols() -> list[str]:
    """Símbolos en los que el bot opera. Cuando se configuran varios, procesa
    cada uno en cada ciclo y permite posiciones simultáneas en distintos pares."""
    raw = bot_setting("trading_symbols", "AEGIS_TRADING_SYMBOLS", "").strip()
    if not raw:
        return [market["symbol"]]
    symbols = [item.strip().upper() for item in raw.split(",") if item.strip()]
    return symbols or [market["symbol"]]


def intrabar_symbols() -> list[str]:
    """Símbolos donde la RUPTURA usa entrada intrabarra (detectar antes del
    cierre). Validado en 250 días + walk-forward: BTC (+4→+49) y SOL (+4→+28)
    mejoran; ADA, ZEC, ETH, BNB empeoran y se quedan con velas cerradas."""
    raw = bot_setting("intrabar_symbols", "AEGIS_INTRABAR_SYMBOLS", "BTCUSDT,SOLUSDT").strip()
    if not raw:
        return []
    return [item.strip().upper() for item in raw.split(",") if item.strip()]


def stock_intrabar_symbols() -> list[str]:
    """Símbolos de acciones/índices donde la ruptura usa entrada intrabarra.

    Con el historial disponible (QQQ y MU solo ~2 meses), la intrabarra mejora
    QQQ 4h (proxy NASDAQ, +5→+13) y TSLA (+6), pero empeora MU (-32) y NVDA.
    Solo se aplica a los símbolos validados con datos reales."""
    raw = bot_setting("stock_intrabar_symbols", "AEGIS_STOCK_INTRABAR_SYMBOLS", "QQQUSDT").strip()
    if not raw:
        return []
    return [item.strip().upper() for item in raw.split(",") if item.strip()]


def symbol_intervals() -> dict[str, str]:
    """Temporalidad propia de cada símbolo. Si un símbolo no está en el mapa,
    hereda la temporalidad global del mercado primario."""
    raw = storage.setting("symbol_intervals", "{}").strip()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    valid = set(VALID_INTERVALS)
    return {
        str(symbol).upper(): str(interval)
        for symbol, interval in data.items()
        if str(interval) in valid
    }


def interval_for(symbol: str) -> str:
    """Temporalidad efectiva de un símbolo: la propia si existe, si no la global."""
    return symbol_intervals().get(str(symbol).upper(), market["interval"])


def handle_contradiction(
    symbol: str,
    signal_side: str,
    signal_score: int,
    strategy_name: str,
    positions: list[dict],
    engine,
) -> bool:
    """Detecta si una señal LONG/SHORT contradice una posición abierta.

    - Si la contradicción es FUERTE (score máximo 5) y la posición va en contra
      (P&L negativo), cierra la posición automáticamente para evitar perder más
      y deja que la nueva señal pueda abrir en la dirección correcta.
    - Si es solo informativa, emite alerta y no toca la posición.

    Devuelve True si la señal ya no debe ejecutarse porque la posición que la
    bloqueaba fue cerrada (el motor reintentará en el siguiente ciclo)."""
    if signal_side not in {"LONG", "SHORT"}:
        return False
    try:
        positions = list(positions or [])
    except TypeError:
        positions = []
    for position in positions:
        if str(position.get("symbol", "")).upper() != symbol.upper():
            continue
        amount = float(position.get("positionAmt", 0))
        if amount == 0:
            continue
        position_side = "LONG" if amount > 0 else "SHORT"
        if position_side == signal_side:
            return False
        unrealized = float(position.get("unRealizedProfit") or 0)
        strong = signal_score >= 5 and unrealized < 0
        payload = {
            "symbol": symbol,
            "signal_side": signal_side,
            "position_side": position_side,
            "strategy": strategy_name,
            "unrealized_pnl": unrealized,
            "reason": (
                "La señal contradice la posición y va en contra; posición cerrada"
                if strong
                else "La señal contradice la posición abierta"
            ),
        }
        prefix = "REAL" if live_mode() else "TESTNET"
        if strong:
            storage.event(f"{prefix}_CONTRADICTION_CLOSED", payload)
            alerts.notify(f"{prefix}_CONTRADICTION_CLOSED", payload)
            try:
                engine.close_position(symbol, reason="señal contraria fuerte")
            except Exception as error:
                storage.event(
                    f"{prefix}_CONTRADICTION_CLOSE_FAILED",
                    {"symbol": symbol, "error": str(error)},
                )
        else:
            storage.event(f"{prefix}_CONTRADICTORY_SIGNAL", payload)
            alerts.notify(f"{prefix}_CONTRADICTORY_SIGNAL", payload)
        return True
    return False


def reversion_symbols() -> list[str]:
    """Símbolos donde la estrategia de reversión a la media está activa."""
    raw = bot_setting("reversion_symbols", "AEGIS_REVERSION_SYMBOLS", "").strip()
    if not raw:
        return []
    return [item.strip().upper() for item in raw.split(",") if item.strip()]


# Deduplicación de alertas de ejecución bloqueada: evita spam en Discord cuando
# una posición ya abierta bloquea la misma estrategia en cada ciclo (cada 20 s).
_last_blocked_alert: dict[str, float] = {}


def _notify_execution_blocked(prefix: str, *, symbol: str, interval: str, side: str, strategy: str, reason: str) -> None:
    """Notifica un bloqueo de ejecución, deduplicando por símbolo+estrategia en una
    ventana de 1 hora. El evento se registra siempre; solo la alerta webhook se
    suprime si ya se avisó del mismo bloqueo recientemente."""
    storage.event(f"{prefix}_EXECUTION_BLOCKED", {"reason": reason})
    key = f"{symbol}|{strategy}|{str(reason)[:40]}"
    now = time.time()
    last = _last_blocked_alert.get(key)
    if last is not None and now - last < 3600:
        return
    _last_blocked_alert[key] = now
    alerts.notify(
        f"{prefix}_EXECUTION_BLOCKED",
        {
            "symbol": symbol,
            "interval": interval,
            "side": side,
            "strategy": strategy,
            "reason": reason,
        },
    )


def check_trend_reversal(
    symbol: str,
    candles: list,
    positions: list[dict],
    engine,
    reverse_ema: int = 21,
) -> bool:
    """Revisa si la tendencia de una posición abierta se revirtió y la cierra.

    Regla (validada en 1h con datos reales): si una posición LONG tiene el precio
    de cierre BAJO la EMA{later_period} (o SHORT ENCIMA), la tendencia ya no la
    acompaña — se sale para no devolver lo ganado ni agravar la pérdida.

    Mejora en backtest 1h: BTC -70→-28, ZEC -27→+2.8, SOL -24→+15.9, ADA +20→+31.
    Se aplica SOLO a estrategias de tendencia (ruptura, EMA). Las posiciones de la
    reversión a la media se excluyen mediante position_profiles: esa estrategia
    compra caídas esperando rebote y se rompería si se cierra en el primer cruce
    bajo la EMA.

    Devuelve True si cerró alguna posición."""
    closes = [c.close for c in candles]
    if len(closes) < reverse_ema + 2:
        return False
    try:
        positions = list(positions or [])
    except TypeError:
        positions = []
    for position in positions:
        if str(position.get("symbol", "")).upper() != symbol.upper():
            continue
        amount = float(position.get("positionAmt", 0))
        if amount == 0:
            continue
        profile = position_profiles.get(symbol.upper(), "")
        if "MEAN_REVERSION" in profile:
            continue
        # Tras un reinicio, position_profiles no sabe qué estrategia abrió la
        # posición. Si el símbolo está en reversion_symbols y no hay perfil,
        # se asume reversión (no cerrar en el primer cruce) para no romper la
        # estrategia que compra caídas esperando rebote.
        if not profile and symbol in reversion_symbols():
            continue
        side = "LONG" if amount > 0 else "SHORT"
        slow = ema(closes, reverse_ema)[-1]
        reverted = (side == "LONG" and closes[-1] < slow) or (
            side == "SHORT" and closes[-1] > slow
        )
        if reverted:
            payload = {
                "symbol": symbol,
                "side": side,
                "ema_period": reverse_ema,
                "close_price": closes[-1],
                "ema": slow,
                "unrealized_pnl": float(position.get("unRealizedProfit") or 0),
            }
            prefix = "REAL" if live_mode() else "TESTNET"
            storage.event(f"{prefix}_TREND_REVERSAL_CLOSED", payload)
            alerts.notify(f"{prefix}_TREND_REVERSAL_CLOSED", payload)
            try:
                engine.close_position(symbol, reason=f"reversión de tendencia (EMA{reverse_ema})")
            except Exception as error:
                storage.event(
                    f"{prefix}_TREND_REVERSAL_CLOSE_FAILED",
                    {"symbol": symbol, "error": str(error)},
                )
            return True
    return False



def reversion_intervals() -> dict[str, str]:
    """Temporalidad de la reversión por símbolo (default 1h)."""
    raw = storage.setting("reversion_intervals", "{}").strip()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    valid = set(VALID_INTERVALS)
    return {
        str(symbol).upper(): str(interval)
        for symbol, interval in data.items()
        if str(interval) in valid
    }


def reversion_interval_for(symbol: str) -> str:
    return reversion_intervals().get(str(symbol).upper(), "1h")


def ema_strategies() -> list[dict]:
    """Estrategias de cruce de EMA configuradas (cada una con símbolos,
    temporalidad, periodos y reward:risk). Valores por defecto: los validados
    con walk-forward (EMA 5/13 en 4h y EMA 9/21 en 1h)."""
    raw = storage.setting(
        "ema_strategies",
        "",
    ).strip()
    if not raw:
        return [
            {
                "name": "EMA 5/13",
                "fast": 5,
                "slow": 13,
                "reward_risk": 1.5,
                "atr_mult": 2.0,
                "interval": "4h",
                "symbols": ["ZECUSDT"],
            },
            {
                "name": "EMA 9/21",
                "fast": 9,
                "slow": 21,
                "reward_risk": 2.0,
                "atr_mult": 2.0,
                "interval": "1h",
                "symbols": ["BTCUSDT"],
            },
        ]
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    result = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            result.append(
                {
                    "name": str(item.get("name") or "EMA"),
                    "fast": int(item.get("fast", 5)),
                    "slow": int(item.get("slow", 13)),
                    "reward_risk": float(item.get("reward_risk", 1.5)),
                    "atr_mult": float(item.get("atr_mult", 2.0)),
                    "interval": str(item.get("interval", "4h")),
                    "symbols": [
                        str(s).upper() for s in item.get("symbols", []) if str(s).strip()
                    ],
                }
            )
    return result


def stock_strategies() -> list[dict]:
    """Estrategia de ruptura para acciones tokenizadas (MU, QQQ, etc.).

    Usa la ruptura con perfil exigente (score=5, rr=2.0) validado en 250 días:
    MU es rentable en 3/3 segmentos de walk-forward (+27), QQQ en 2/3 (+24).
    Las acciones tienen dinámica distinta al cripto, por eso config propia."""
    raw = storage.setting("stock_strategies", "").strip()
    if not raw:
        return [
            {
                "name": "Ruptura Acciones",
                "interval": "4h",
                "reward_risk": 2.0,
                "minimum_score": 5,
                "atr_percent_min": 0.001,
                "atr_percent_max": 0.05,
                "symbols": ["MUUSDT", "QQQUSDT"],
            }
        ]
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    result = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            result.append(
                {
                    "name": str(item.get("name") or "Ruptura Acciones"),
                    "interval": str(item.get("interval", "4h")),
                    "reward_risk": float(item.get("reward_risk", 2.0)),
                    "minimum_score": int(item.get("minimum_score", 5)),
                    "atr_percent_min": float(item.get("atr_percent_min", 0.001)),
                    "atr_percent_max": float(item.get("atr_percent_max", 0.05)),
                    "symbols": [
                        str(s).upper() for s in item.get("symbols", []) if str(s).strip()
                    ],
                }
            )
    return result


def load_catalog(force: bool = False) -> list[dict]:
    with state_lock:
        cached = state["catalog"]
        updated = state["catalog_updated"] or 0
    if cached and not force and time.time() - updated < 3600:
        return cached
    symbols = active_market_client().perpetual_usdt_symbols()
    with state_lock:
        state["catalog"] = symbols
        state["catalog_updated"] = time.time()
    return symbols


def current_settings() -> dict:
    return {
        "trading_symbols": active_symbols(),
        "symbol_intervals": symbol_intervals(),
        "reversion_symbols": reversion_symbols(),
        "reversion_intervals": reversion_intervals(),
        "intrabar_symbols": intrabar_symbols(),
        "stock_intrabar_symbols": stock_intrabar_symbols(),
        "ema_strategies": ema_strategies(),
        "stock_strategies": stock_strategies(),
        "max_parallel_entries": int(
            bot_setting("max_parallel_entries", "AEGIS_MAX_PARALLEL_ENTRIES", "1")
        ),
        "use_trailing_stop": bot_setting(
            "use_trailing_stop", "AEGIS_TRAILING_ENABLED", "false"
        ).lower()
        == "true",
        "trailing_activation_atr": float(
            bot_setting("trailing_activation_atr", "AEGIS_TRAILING_ACTIVATION_ATR", "1.5")
        ),
        "trailing_distance_atr": float(
            bot_setting("trailing_distance_atr", "AEGIS_TRAILING_DISTANCE_ATR", "1.0")
        ),
        "risk_per_trade": float(
            bot_setting("risk_per_trade", "AEGIS_RISK_PER_TRADE", "0.005")
        ),
        "daily_loss_limit": float(
            bot_setting("daily_loss_limit", "AEGIS_DAILY_LOSS_LIMIT", "0.02")
        ),
        "max_entries_per_day": int(
            bot_setting("max_entries_per_day", "AEGIS_MAX_ENTRIES_PER_DAY", "5")
        ),
        "cooldown_after_stop": int(
            bot_setting("cooldown_after_stop", "AEGIS_COOLDOWN_AFTER_STOP", "4")
        ),
        "take_profit_usdt": float(
            bot_setting("take_profit_usdt", "AEGIS_TAKE_PROFIT_USDT", "0")
        ),
        "stop_loss_usdt": float(
            bot_setting("stop_loss_usdt", "AEGIS_STOP_LOSS_USDT", "0")
        ),
        "volume_multiplier": float(
            bot_setting("volume_multiplier", "AEGIS_VOLUME_MULTIPLIER", "1.5")
        ),
        "trend_slope_lookback": int(
            bot_setting("trend_slope_lookback", "AEGIS_TREND_SLOPE_LOOKBACK", "5")
        ),
        "use_structure_stop": bot_setting(
            "use_structure_stop", "AEGIS_STRUCTURE_STOP", "true"
        ).lower()
        == "true",
        "structure_stop_period": int(
            bot_setting("structure_stop_period", "AEGIS_STRUCTURE_STOP_PERIOD", "10")
        ),
    }


def apply_risk_config() -> None:
    """Reconstruye el gestor de riesgo con los valores del dashboard/.env en
    caliente, sin reiniciar el servicio."""
    values = dict(risk.config.__dict__)
    values.update(
        {
            "risk_per_trade": float(
                bot_setting("risk_per_trade", "AEGIS_RISK_PER_TRADE", str(values["risk_per_trade"]))
            ),
            "daily_loss_limit": float(
                bot_setting("daily_loss_limit", "AEGIS_DAILY_LOSS_LIMIT", str(values["daily_loss_limit"]))
            ),
            "max_entries_per_day": int(
                bot_setting("max_entries_per_day", "AEGIS_MAX_ENTRIES_PER_DAY", str(values["max_entries_per_day"]))
            ),
        }
    )
    risk.config = RiskConfig(**values)


def save_settings(payload: dict) -> dict:
    """Valida y persiste los ajustes del bot. Devuelve el nuevo estado de ajustes."""
    requested = payload.get("trading_symbols")
    if not isinstance(requested, list) or not requested:
        raise ValueError("Escribe al menos un símbolo para operar")
    if len(requested) > 8:
        raise ValueError("Máximo 8 símbolos en paralelo")
    catalog = load_catalog(force=True)
    valid_symbols = {item["symbol"] for item in catalog}
    symbols = []
    for item in requested:
        symbol = str(item).strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{5,24}", symbol):
            raise ValueError(f"El contrato {item!r} no tiene un formato válido")
        if symbol not in valid_symbols:
            raise ValueError(f"{symbol} no es un perpetuo USDⓈ-M activo")
        if symbol not in symbols:
            symbols.append(symbol)
    try:
        parallel = int(payload.get("max_parallel_entries", 1))
    except (TypeError, ValueError):
        parallel = 1
    parallel = max(1, min(parallel, 8))
    trailing_enabled = bool(payload.get("use_trailing_stop", False))
    try:
        activation_atr = float(payload.get("trailing_activation_atr", 1.5))
        distance_atr = float(payload.get("trailing_distance_atr", 1.0))
    except (TypeError, ValueError):
        activation_atr, distance_atr = 1.5, 1.0
    activation_atr = max(0.1, min(activation_atr, 10.0))
    distance_atr = max(0.1, min(distance_atr, 10.0))

    def clamped_float(key: str, default: float, minimum: float, maximum: float) -> float:
        try:
            value = float(payload.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(value, maximum))

    def clamped_int(key: str, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(payload.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(value, maximum))

    risk_per_trade = clamped_float("risk_per_trade", 0.005, 0.0001, 0.02)
    daily_loss_limit = clamped_float("daily_loss_limit", 0.02, 0.005, 0.1)
    max_entries_per_day = clamped_int("max_entries_per_day", 5, 1, 50)
    cooldown_after_stop = clamped_int("cooldown_after_stop", 4, 0, 50)
    volume_multiplier = clamped_float("volume_multiplier", 1.5, 1.0, 5.0)
    trend_slope_lookback = clamped_int("trend_slope_lookback", 5, 2, 50)
    use_structure_stop = bool(payload.get("use_structure_stop", True))
    structure_stop_period = clamped_int("structure_stop_period", 10, 1, 50)
    # Overrides opcionales en USDT: 0 = usar los cálculos automáticos del bot.
    take_profit_usdt = clamped_float("take_profit_usdt", 0, 0, 100000)
    stop_loss_usdt = clamped_float("stop_loss_usdt", 0, 0, 100000)

    raw_intervals = payload.get("symbol_intervals")
    requested_intervals: dict[str, str] = {}
    if isinstance(raw_intervals, dict):
        for symbol_key, interval_value in raw_intervals.items():
            symbol_upper = str(symbol_key).upper().strip()
            interval_value = str(interval_value).strip()
            if interval_value not in VALID_INTERVALS:
                continue
            if symbol_upper not in symbols:
                continue
            requested_intervals[symbol_upper] = interval_value

    requested_reversion = payload.get("reversion_symbols", [])
    if not isinstance(requested_reversion, list):
        requested_reversion = []
    reversion_list = []
    for item in requested_reversion:
        symbol = str(item).strip().upper()
        if symbol in valid_symbols and symbol not in reversion_list:
            reversion_list.append(symbol)
    raw_rev_intervals = payload.get("reversion_intervals")
    requested_rev_intervals: dict[str, str] = {}
    if isinstance(raw_rev_intervals, dict):
        for symbol_key, interval_value in raw_rev_intervals.items():
            symbol_upper = str(symbol_key).upper().strip()
            interval_value = str(interval_value).strip()
            if interval_value not in VALID_INTERVALS:
                continue
            if symbol_upper in reversion_list:
                requested_rev_intervals[symbol_upper] = interval_value

    requested_intrabar = payload.get("intrabar_symbols", [])
    if not isinstance(requested_intrabar, list):
        requested_intrabar = []
    intrabar_list = []
    for item in requested_intrabar:
        symbol = str(item).strip().upper()
        if symbol in valid_symbols and symbol not in intrabar_list:
            intrabar_list.append(symbol)

    requested_stock_intrabar = payload.get("stock_intrabar_symbols", [])
    if not isinstance(requested_stock_intrabar, list):
        requested_stock_intrabar = []
    stock_intrabar_list = []
    for item in requested_stock_intrabar:
        symbol = str(item).strip().upper()
        if symbol in valid_symbols and symbol not in stock_intrabar_list:
            stock_intrabar_list.append(symbol)

    raw_ema = payload.get("ema_strategies")
    requested_ema: list[dict] = []
    if isinstance(raw_ema, list):
        for item in raw_ema:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "EMA").strip() or "EMA"
            try:
                fast = max(1, int(item.get("fast", 5)))
                slow = max(fast + 1, int(item.get("slow", 13)))
            except (TypeError, ValueError):
                fast, slow = 5, 13
            reward_risk = max(0.1, min(float(item.get("reward_risk", 1.5)), 10))
            atr_mult = max(0.1, min(float(item.get("atr_mult", 2.0)), 10))
            interval = str(item.get("interval", "4h")).strip()
            if interval not in VALID_INTERVALS:
                interval = "4h"
            ema_symbols = []
            for s in item.get("symbols", []) or []:
                symbol = str(s).strip().upper()
                if symbol in valid_symbols and symbol not in ema_symbols:
                    ema_symbols.append(symbol)
            if not ema_symbols:
                continue
            requested_ema.append(
                {
                    "name": name,
                    "fast": fast,
                    "slow": slow,
                    "reward_risk": reward_risk,
                    "atr_mult": atr_mult,
                    "interval": interval,
                    "symbols": ema_symbols,
                }
            )

    raw_stock = payload.get("stock_strategies")
    requested_stock: list[dict] = []
    if isinstance(raw_stock, list):
        for item in raw_stock:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "Ruptura Acciones").strip() or "Ruptura Acciones"
            interval = str(item.get("interval", "4h")).strip()
            if interval not in VALID_INTERVALS:
                interval = "4h"
            reward_risk = max(0.1, min(float(item.get("reward_risk", 2.0)), 10))
            minimum_score = max(1, min(int(item.get("minimum_score", 5)), 5))
            atr_percent_min = max(0.0001, float(item.get("atr_percent_min", 0.001)))
            atr_percent_max = max(atr_percent_min + 0.0001, float(item.get("atr_percent_max", 0.05)))
            stock_symbols = []
            for s in item.get("symbols", []) or []:
                symbol = str(s).strip().upper()
                if symbol in valid_symbols and symbol not in stock_symbols:
                    stock_symbols.append(symbol)
            if not stock_symbols:
                continue
            requested_stock.append(
                {
                    "name": name,
                    "interval": interval,
                    "reward_risk": reward_risk,
                    "minimum_score": minimum_score,
                    "atr_percent_min": atr_percent_min,
                    "atr_percent_max": atr_percent_max,
                    "symbols": stock_symbols,
                }
            )

    with state_lock:
        primary = market["symbol"]
        if primary not in symbols:
            if state["running"]:
                raise ValueError("Pausa el robot antes de quitar el símbolo principal del gráfico")
            if broker.position:
                raise ValueError("Cierra la posición simulada antes de cambiar el símbolo principal")
            if testnet_mode() and testnet_engine.positions:
                raise ValueError("Cierra la posición Testnet antes de cambiar el símbolo principal")
            if live_mode() and live_engine.positions:
                raise ValueError("Cierra la posición real antes de cambiar el símbolo principal")
            primary = symbols[0]
            market.update(symbol=primary, version=market["version"] + 1)
            state.update(
                signal=None,
                candles=[],
                backtest=None,
                last_processed_close_by_symbol={},
                last_error=None,
            )
            storage.set_setting("symbol", primary)

    storage.set_setting("trading_symbols", ",".join(symbols))
    storage.set_setting("symbol_intervals", json.dumps(requested_intervals))
    storage.set_setting("reversion_symbols", ",".join(reversion_list))
    storage.set_setting("reversion_intervals", json.dumps(requested_rev_intervals))
    storage.set_setting("intrabar_symbols", ",".join(intrabar_list))
    storage.set_setting("stock_intrabar_symbols", ",".join(stock_intrabar_list))
    storage.set_setting("ema_strategies", json.dumps(requested_ema))
    storage.set_setting("stock_strategies", json.dumps(requested_stock))
    storage.set_setting("max_parallel_entries", str(parallel))
    storage.set_setting("use_trailing_stop", "true" if trailing_enabled else "false")
    storage.set_setting("trailing_activation_atr", str(activation_atr))
    storage.set_setting("trailing_distance_atr", str(distance_atr))
    storage.set_setting("risk_per_trade", str(risk_per_trade))
    storage.set_setting("daily_loss_limit", str(daily_loss_limit))
    storage.set_setting("max_entries_per_day", str(max_entries_per_day))
    storage.set_setting("cooldown_after_stop", str(cooldown_after_stop))
    storage.set_setting("take_profit_usdt", str(take_profit_usdt))
    storage.set_setting("stop_loss_usdt", str(stop_loss_usdt))
    storage.set_setting("volume_multiplier", str(volume_multiplier))
    storage.set_setting("trend_slope_lookback", str(trend_slope_lookback))
    storage.set_setting("use_structure_stop", "true" if use_structure_stop else "false")
    storage.set_setting("structure_stop_period", str(structure_stop_period))
    active_strategy.cache_clear()
    apply_risk_config()
    storage.event(
        "SETTINGS_UPDATED",
        {
            "symbols": symbols,
            "max_parallel_entries": parallel,
            "trailing_enabled": trailing_enabled,
            "risk_per_trade": risk_per_trade,
            "daily_loss_limit": daily_loss_limit,
            "max_entries_per_day": max_entries_per_day,
            "cooldown_after_stop": cooldown_after_stop,
            "volume_multiplier": volume_multiplier,
            "trend_slope_lookback": trend_slope_lookback,
            "use_structure_stop": use_structure_stop,
            "structure_stop_period": structure_stop_period,
            "symbol_intervals": requested_intervals,
            "reversion_symbols": reversion_list,
            "reversion_intervals": requested_rev_intervals,
            "intrabar_symbols": intrabar_list,
            "stock_intrabar_symbols": stock_intrabar_list,
            "take_profit_usdt": take_profit_usdt,
            "stop_loss_usdt": stop_loss_usdt,
            "ema_strategies": requested_ema,
            "stock_strategies": requested_stock,
        },
    )
    refresh()
    return current_settings()


def _realized_pnl_remote(engine) -> float:
    """Pérdida/ganancia realizada real de la cuenta testnet/live.

    La suma de `trade_memory` NO es fiable: ignora las comisiones (~0.04% por
    orden, acumulables) y los cierres manuales/web que no pasan por el registro.
    La verdad es el balance de Binance: profit = balance actual - balance inicial.
    El balance inicial del demo se toma de la primera reconciliación persistida;
    si no existe, se asume el depósito (5000 en testnet)."""
    balance = float(engine.account.get("totalWalletBalance", 0))
    start = storage.setting("testnet_start_balance", "").strip()
    if not start:
        # Registrar el balance actual como punto de partida la primera vez
        storage.set_setting("testnet_start_balance", str(balance))
        start = str(balance)
    return balance - float(start)


def refresh() -> None:
    with state_lock:
        primary_symbol = market["symbol"]
        interval = market["interval"]
        version = market["version"]
    try:
        symbols = active_symbols()
        for symbol in symbols:
            interval = interval_for(symbol)
            candles = active_market_client().candles(symbol, interval, LIVE_CANDLE_LIMIT)
            # La última vela puede estar abierta; las decisiones usan solamente velas cerradas.
            closed = candles[:-1]
            if not closed:
                raise RuntimeError(f"Binance no devolvió velas cerradas para {symbol}")
            # Revisión de reversión de tendencia: si una posición abierta va contra
            # la EMA21, se cierra (mejorado en 1h). No aplica a la reversión a la media.
            if (testnet_mode() or live_mode()) and state["running"]:
                engine = active_execution_engine()
                try:
                    check_trend_reversal(
                        symbol, closed,
                        getattr(engine, "positions", []),
                        engine,
                    )
                except Exception as error:
                    storage.event("TREND_REVERSAL_CHECK_FAILED", {"symbol": symbol, "error": str(error)})
            selected_strategy = active_strategy(interval)
            if symbol in intrabar_symbols():
                # Ruptura intrabarra: detecta la ruptura en la vela en curso
                # (antes del cierre) para reducir el retraso de entrada.
                signal = selected_strategy.evaluate_intrabar_breakout(candles)
            else:
                signal = selected_strategy.evaluate(closed)
            strategy_config = selected_strategy.config
            trailing_context = {
                "enabled": strategy_config.use_trailing_stop,
                "activation_atr": strategy_config.trailing_activation_atr,
                "distance_atr": strategy_config.trailing_distance_atr,
            }
            strategy_context = {
                "strategy_policy_version": STRATEGY_POLICY_VERSION,
                "profile_name": f"BREAKOUT_{interval.upper()}",
                "interval": interval,
                "cooldown_after_stop": strategy_config.cooldown_after_stop,
                "trailing": trailing_context,
            }
            # Una señal solo debe ejecutarse mientras su vela de cierre es reciente.
            # Tras un reinicio o una caída prolongada, la última vela cerrada puede
            # tener horas de antigüedad y su señal ya no es válida para entrar.
            executable = signal
            if signal.action in {"LONG", "SHORT"}:
                candle_age_ms = int(time.time() * 1000) - closed[-1].close_time
                if candle_age_ms > INTERVAL_MS[interval] * 2:
                    executable = replace(signal, action="WAIT", reasons=[*signal.reasons, "Señal vencida"])
                    storage.event(
                        "STALE_SIGNAL_SKIPPED",
                        {
                            "symbol": symbol,
                            "interval": interval,
                            "action": signal.action,
                            "candle_age_ms": candle_age_ms,
                        },
                    )
            signal = executable
            execute_remote = False
            execution_ticket = None
            with state_lock:
                if version != market["version"]:
                    return
                # Un hueco entre velas consecutivas indica datos faltantes (mantenimiento
                # o caída del feed). Se revisa toda la serie (no solo las dos últimas:
                # la última vela puede estar abierta y quedar fuera de `closed`) y se
                # alerta una sola vez por hueco.
                was_connected = state["connected"]
                gap = find_largest_candle_gap(closed, interval)
                if gap is not None:
                    gap_time = int(gap["after_candle_time"])
                    if was_connected and state.get("last_gap_alert") != gap_time:
                        state["last_gap_alert"] = gap_time
                        gap_payload = {"symbol": symbol, "interval": interval, **gap}
                        storage.event("CANDLE_GAP_DETECTED", gap_payload)
                        alerts.notify("CANDLE_GAP_DETECTED", gap_payload)
                last_processed = state.get("last_processed_close_by_symbol", {}).get(symbol)
                is_new_candle = closed[-1].close_time != last_processed
                # Para la ruptura intrabarra, la señal se evalúa sobre la vela en
                # curso cada ciclo (no solo al cierre). Se procesa cuando aparece
                # una señal nueva o cambia la vela, evitando duplicados.
                is_intrabar = symbol in intrabar_symbols()
                if is_new_candle or (is_intrabar and signal.action in {"LONG", "SHORT"}):
                    # Una vela se procesa una sola vez: evita salidas/entradas duplicadas
                    # y no usa retrospectivamente el rango de la vela de entrada.
                    if testnet_mode() or live_mode():
                        engine = active_execution_engine()
                        execute_remote = state["running"] and signal.action in {"LONG", "SHORT"}
                        if execute_remote:
                            execution_ticket = engine.execution_ticket()
                    else:
                        process_paper_candle(
                            candle=candles[-1] if is_intrabar else closed[-1],
                            signal=signal,
                            broker=broker,
                            risk=risk,
                            storage=storage,
                            memory=trade_memory,
                            running=state["running"],
                            symbol=symbol,
                            interval=interval,
                            last_processed_close=last_processed,
                            strategy_context=strategy_context,
                            cooldown_candles=strategy_config.cooldown_after_stop,
                        )
                    if "last_processed_close_by_symbol" not in state:
                        state["last_processed_close_by_symbol"] = {}
                    state["last_processed_close_by_symbol"][symbol] = closed[-1].close_time
                    storage.set_setting(f"last_processed_close_{symbol}", str(closed[-1].close_time))
                if symbol == primary_symbol:
                    state.update(
                        connected=True,
                        last_update=int(time.time() * 1000),
                        last_error=None,
                        signal=signal.to_dict(),
                        candles=[
                            {
                                "time": item.open_time // 1000,
                                "open": item.open,
                                "high": item.high,
                                "low": item.low,
                                "close": item.close,
                                "volume": item.volume,
                            }
                            for item in candles[-180:]
                        ],
                    )
            if execute_remote:
                try:
                    engine = active_execution_engine()
                    equity = float(engine.account.get("availableBalance", 0))
                    handle_contradiction(
                        symbol, signal.action, signal.score,
                        strategy_context.get("profile_name", "RUPTURA"),
                        getattr(engine, "positions", []),
                        engine,
                    )
                    engine.execute_signal(
                        signal,
                        equity,
                        candles[-1].close_time,
                        execution_ticket=execution_ticket,
                        strategy_context=strategy_context,
                        symbol=symbol,
                    )
                    # Registra qué estrategia abrió la posición para que la detección
                    # de reversión sepa si es de tendencia (cierra) o de reversión (no).
                    position_profiles[symbol] = strategy_context.get("profile_name", "RUPTURA")
                except ExecutionBlocked as block:
                    # Condiciones operativas esperadas (cooldown, límite diario, pérdida
                    # diaria, posición abierta): se registran y se continúa con la
                    # siguiente vela. No detienen la estrategia.
                    prefix = "REAL" if live_mode() else "TESTNET"
                    _notify_execution_blocked(
                        prefix,
                        symbol=symbol,
                        interval=interval,
                        side=signal.action,
                        strategy=strategy_context.get("profile_name", "RUPTURA"),
                        reason=str(block),
                    )
                except Exception as error:
                    with state_lock:
                        state["running"] = False
                        state["last_error"] = f"Ejecución remota detenida: {error}"
                    active_execution_engine().disarm("estrategia detenida por error", auto_rearmable=True)
                    prefix = "REAL" if live_mode() else "TESTNET"
                    storage.event(f"{prefix}_STRATEGY_HALTED", {"error": str(error)})

        # --- Segunda estrategia: reversión a la media (RSI extremo) ---
        # Complementa a la ruptura operando en temporalidad corta (default 1h)
        # los extremos de RSI. El motor coordina: el límite de "una posición por
        # símbolo" es compartido, así que nunca se pisa con la ruptura.
        reversion_strategy = MeanReversionStrategy()
        for symbol in reversion_symbols():
            rev_interval = reversion_interval_for(symbol)
            try:
                rev_candles = active_market_client().candles(symbol, rev_interval, LIVE_CANDLE_LIMIT)
                rev_closed = rev_candles[:-1]
                if not rev_closed:
                    continue
                rev_signal = reversion_strategy.evaluate(rev_closed)
                rev_execute = False
                rev_ticket = None
                if rev_signal.action in {"LONG", "SHORT"}:
                    candle_age_ms = int(time.time() * 1000) - rev_closed[-1].close_time
                    if candle_age_ms > INTERVAL_MS[rev_interval] * 2:
                        rev_signal = replace(
                            rev_signal, action="WAIT",
                            reasons=[*rev_signal.reasons, "Señal vencida"],
                        )
                if testnet_mode() or live_mode():
                    engine = active_execution_engine()
                    if state["running"] and rev_signal.action in {"LONG", "SHORT"}:
                        rev_execute = True
                        rev_ticket = engine.execution_ticket()
                elif rev_signal.action in {"LONG", "SHORT"}:
                    rev_last = state.get("last_processed_close_by_symbol", {}).get(symbol)
                    process_paper_candle(
                        candle=rev_closed[-1],
                        signal=rev_signal,
                        broker=broker,
                        risk=risk,
                        storage=storage,
                        memory=trade_memory,
                        running=state["running"],
                        symbol=symbol,
                        interval=rev_interval,
                        last_processed_close=rev_last,
                        strategy_context={
                            "strategy_policy_version": STRATEGY_POLICY_VERSION,
                            "profile_name": "MEAN_REVERSION_1H",
                            "cooldown_after_stop": 4,
                            "trailing": {"enabled": False, "activation_atr": 0, "distance_atr": 0},
                        },
                        cooldown_candles=4,
                    )
                if rev_execute:
                    try:
                        engine = active_execution_engine()
                        equity = float(engine.account.get("availableBalance", 0))
                        handle_contradiction(
                            symbol, rev_signal.action, rev_signal.score,
                            "MEAN_REVERSION", getattr(engine, "positions", []), engine
                        )
                        engine.execute_signal(
                            rev_signal,
                            equity,
                            rev_closed[-1].close_time,
                            execution_ticket=rev_ticket,
                            strategy_context={
                                "strategy_policy_version": STRATEGY_POLICY_VERSION,
                                "profile_name": "MEAN_REVERSION_1H",
                                "cooldown_after_stop": 4,
                                "trailing": {"enabled": False, "activation_atr": 0, "distance_atr": 0},
                            },
                            symbol=symbol,
                        )
                        position_profiles[symbol] = "MEAN_REVERSION_1H"
                    except ExecutionBlocked as block:
                        prefix = "REAL" if live_mode() else "TESTNET"
                        _notify_execution_blocked(
                            prefix,
                            symbol=symbol,
                            interval=rev_interval,
                            side=rev_signal.action,
                            strategy="MEAN_REVERSION",
                            reason=str(block),
                        )
                    except Exception as error:
                        with state_lock:
                            state["running"] = False
                            state["last_error"] = f"Ejecución remota detenida: {error}"
                        active_execution_engine().disarm("estrategia detenida por error", auto_rearmable=True)
                        prefix = "REAL" if live_mode() else "TESTNET"
                        storage.event(f"{prefix}_STRATEGY_HALTED", {"error": str(error)})
                if rev_signal.action in {"LONG", "SHORT"} or rev_execute:
                    if "last_processed_close_by_symbol" not in state:
                        state["last_processed_close_by_symbol"] = {}
                    state["last_processed_close_by_symbol"][symbol] = rev_closed[-1].close_time
                    storage.set_setting(f"last_processed_close_{symbol}", str(rev_closed[-1].close_time))
            except Exception as error:
                storage.event("REVERSION_SYMBOL_FAILED", {"symbol": symbol, "error": str(error)})

        # --- Tercera estrategia: cruce de EMA (configurable por símbolo) ---
        # Cada EMA configurada evalúa sus símbolos en su temporalidad. El motor
        # coordina el límite de 1 posición por símbolo entre TODAS las estrategias.
        for ema_cfg in ema_strategies():
            try:
                ema_fast = int(ema_cfg["fast"])
                ema_slow = int(ema_cfg["slow"])
                ema_interval = str(ema_cfg["interval"])
                ema_strategy = EmaCrossStrategy(
                    EmaCrossConfig(
                        fast_period=ema_fast,
                        slow_period=ema_slow,
                        reward_risk=float(ema_cfg["reward_risk"]),
                        atr_stop_multiple=float(ema_cfg["atr_mult"]),
                    )
                )
                for symbol in ema_cfg["symbols"]:
                    try:
                        ema_candles = active_market_client().candles(symbol, ema_interval, LIVE_CANDLE_LIMIT)
                        ema_closed = ema_candles[:-1]
                        if not ema_closed:
                            continue
                        # Entrada intrabarra: se evalúa también la vela en curso
                        # para detectar el cruce ANTES del cierre (reduce el retraso
                        # de una vela completa). Con filtro de confirmación de 0.5 ATR.
                        ema_signal = ema_strategy.evaluate_intrabar(ema_candles, confirmation_atr=0.5)
                        ema_execute = False
                        ema_ticket = None
                        if ema_signal.action in {"LONG", "SHORT"}:
                            reference = ema_candles[-1].close_time
                            candle_age_ms = int(time.time() * 1000) - reference
                            if candle_age_ms > INTERVAL_MS[ema_interval] * 2:
                                ema_signal = replace(
                                    ema_signal, action="WAIT",
                                    reasons=[*ema_signal.reasons, "Señal vencida"],
                                )
                        if testnet_mode() or live_mode():
                            engine = active_execution_engine()
                            if state["running"] and ema_signal.action in {"LONG", "SHORT"}:
                                ema_execute = True
                                ema_ticket = engine.execution_ticket()
                        elif ema_signal.action in {"LONG", "SHORT"}:
                            ema_last = state.get("last_processed_close_by_symbol", {}).get(symbol)
                            process_paper_candle(
                                candle=ema_candles[-1],
                                signal=ema_signal,
                                broker=broker,
                                risk=risk,
                                storage=storage,
                                memory=trade_memory,
                                running=state["running"],
                                symbol=symbol,
                                interval=ema_interval,
                                last_processed_close=ema_last,
                                strategy_context={
                                    "strategy_policy_version": STRATEGY_POLICY_VERSION,
                                    "profile_name": f"EMA_{ema_fast}_{ema_slow}",
                                    "interval": ema_interval,
                                    "cooldown_after_stop": 2,
                                    "trailing": {"enabled": False, "activation_atr": 0, "distance_atr": 0},
                                },
                                cooldown_candles=2,
                            )
                        if ema_execute:
                            try:
                                engine = active_execution_engine()
                                equity = float(engine.account.get("availableBalance", 0))
                                handle_contradiction(
                                    symbol, ema_signal.action, ema_signal.score,
                                    f"EMA_{ema_fast}_{ema_slow}",
                                    getattr(engine, "positions", []), engine
                                )
                                engine.execute_signal(
                                    ema_signal,
                                    equity,
                                    ema_candles[-1].close_time,
                                    execution_ticket=ema_ticket,
                                    strategy_context={
                                        "strategy_policy_version": STRATEGY_POLICY_VERSION,
                                        "profile_name": f"EMA_{ema_fast}_{ema_slow}",
                                        "interval": ema_interval,
                                        "cooldown_after_stop": 2,
                                        "trailing": {"enabled": False, "activation_atr": 0, "distance_atr": 0},
                                    },
                                    symbol=symbol,
                                )
                                position_profiles[symbol] = f"EMA_{ema_fast}_{ema_slow}"
                            except ExecutionBlocked as block:
                                prefix = "REAL" if live_mode() else "TESTNET"
                                _notify_execution_blocked(
                                    prefix,
                                    symbol=symbol,
                                    interval=ema_interval,
                                    side=ema_signal.action,
                                    strategy=f"EMA_{ema_fast}_{ema_slow}",
                                    reason=str(block),
                                )
                            except Exception as error:
                                with state_lock:
                                    state["running"] = False
                                    state["last_error"] = f"Ejecución remota detenida: {error}"
                                active_execution_engine().disarm("estrategia detenida por error", auto_rearmable=True)
                                prefix = "REAL" if live_mode() else "TESTNET"
                                storage.event(f"{prefix}_STRATEGY_HALTED", {"error": str(error)})
                        if ema_signal.action in {"LONG", "SHORT"} or ema_execute:
                            if "last_processed_close_by_symbol" not in state:
                                state["last_processed_close_by_symbol"] = {}
                            state["last_processed_close_by_symbol"][symbol] = ema_candles[-1].close_time
                            storage.set_setting(f"last_processed_close_{symbol}", str(ema_candles[-1].close_time))
                    except Exception as error:
                        storage.event("EMA_SYMBOL_FAILED", {"symbol": symbol, "error": str(error)})
            except Exception as error:
                storage.event("EMA_STRATEGY_FAILED", {"name": ema_cfg.get("name"), "error": str(error)})

        # --- Cuarta estrategia: ruptura en acciones tokenizadas ---
        # Perfil exigente (score=5, rr=2.0) validado en MU y QQQ (250 días).
        # El motor coordina el límite de 1 posición por símbolo con las demás.
        for stock_cfg in stock_strategies():
            try:
                stock_interval = str(stock_cfg["interval"])
                stock_strategy = TrendBreakoutStrategy(
                    StrategyConfig(
                        reward_risk=float(stock_cfg["reward_risk"]),
                        minimum_score=int(stock_cfg["minimum_score"]),
                        atr_percent_min=float(stock_cfg["atr_percent_min"]),
                        atr_percent_max=float(stock_cfg["atr_percent_max"]),
                    )
                )
                for symbol in stock_cfg["symbols"]:
                    try:
                        stock_candles = active_market_client().candles(symbol, stock_interval, LIVE_CANDLE_LIMIT)
                        stock_closed = stock_candles[:-1]
                        if not stock_closed:
                            continue
                        # La ruptura intrabarra mejora QQQ 4h (proxy NASDAQ) y TSLA,
                        # pero empeora MU. Se aplica solo a los símbolos validados.
                        if symbol in stock_intrabar_symbols():
                            stock_signal = stock_strategy.evaluate_intrabar_breakout(stock_candles)
                        else:
                            stock_signal = stock_strategy.evaluate(stock_closed)
                        stock_execute = False
                        stock_ticket = None
                        stock_is_intrabar = symbol in stock_intrabar_symbols()
                        stock_ref_time = stock_candles[-1].close_time if stock_is_intrabar else stock_closed[-1].close_time
                        if stock_signal.action in {"LONG", "SHORT"}:
                            candle_age_ms = int(time.time() * 1000) - stock_ref_time
                            if candle_age_ms > INTERVAL_MS[stock_interval] * 2:
                                stock_signal = replace(
                                    stock_signal, action="WAIT",
                                    reasons=[*stock_signal.reasons, "Señal vencida"],
                                )
                        if testnet_mode() or live_mode():
                            engine = active_execution_engine()
                            if state["running"] and stock_signal.action in {"LONG", "SHORT"}:
                                stock_execute = True
                                stock_ticket = engine.execution_ticket()
                        elif stock_signal.action in {"LONG", "SHORT"}:
                            stock_last = state.get("last_processed_close_by_symbol", {}).get(symbol)
                            process_paper_candle(
                                candle=stock_closed[-1],
                                signal=stock_signal,
                                broker=broker,
                                risk=risk,
                                storage=storage,
                                memory=trade_memory,
                                running=state["running"],
                                symbol=symbol,
                                interval=stock_interval,
                                last_processed_close=stock_last,
                                strategy_context={
                                    "strategy_policy_version": STRATEGY_POLICY_VERSION,
                                    "profile_name": "RUPTURA_ACCIONES",
                                    "interval": stock_interval,
                                    "cooldown_after_stop": 4,
                                    "trailing": {"enabled": False, "activation_atr": 0, "distance_atr": 0},
                                },
                                cooldown_candles=4,
                            )
                        if stock_execute:
                            try:
                                engine = active_execution_engine()
                                equity = float(engine.account.get("availableBalance", 0))
                                handle_contradiction(
                                    symbol, stock_signal.action, stock_signal.score,
                                    "RUPTURA_ACCIONES", getattr(engine, "positions", []), engine
                                )
                                engine.execute_signal(
                                    stock_signal,
                                    equity,
                                    stock_ref_time,
                                    execution_ticket=stock_ticket,
                                    strategy_context={
                                        "strategy_policy_version": STRATEGY_POLICY_VERSION,
                                        "profile_name": "RUPTURA_ACCIONES",
                                        "interval": stock_interval,
                                        "cooldown_after_stop": 4,
                                        "trailing": {"enabled": False, "activation_atr": 0, "distance_atr": 0},
                                    },
                                    symbol=symbol,
                                )
                                position_profiles[symbol] = "RUPTURA_ACCIONES"
                            except ExecutionBlocked as block:
                                prefix = "REAL" if live_mode() else "TESTNET"
                                _notify_execution_blocked(
                                    prefix,
                                    symbol=symbol,
                                    interval=stock_interval,
                                    side=stock_signal.action,
                                    strategy="RUPTURA_ACCIONES",
                                    reason=str(block),
                                )
                            except Exception as error:
                                with state_lock:
                                    state["running"] = False
                                    state["last_error"] = f"Ejecución remota detenida: {error}"
                                active_execution_engine().disarm("estrategia detenida por error", auto_rearmable=True)
                                prefix = "REAL" if live_mode() else "TESTNET"
                                storage.event(f"{prefix}_STRATEGY_HALTED", {"error": str(error)})
                        if stock_signal.action in {"LONG", "SHORT"} or stock_execute:
                            if "last_processed_close_by_symbol" not in state:
                                state["last_processed_close_by_symbol"] = {}
                            state["last_processed_close_by_symbol"][symbol] = stock_closed[-1].close_time
                            storage.set_setting(f"last_processed_close_{symbol}", str(stock_closed[-1].close_time))
                    except Exception as error:
                        storage.event("STOCK_SYMBOL_FAILED", {"symbol": symbol, "error": str(error)})
            except Exception as error:
                storage.event("STOCK_STRATEGY_FAILED", {"name": stock_cfg.get("name"), "error": str(error)})
    except Exception as error:
        with state_lock:
            state["connected"] = False
            state["last_error"] = str(error)


def check_all_positions_trend() -> None:
    """Revisa la reversión de tendencia de TODAS las posiciones abiertas, incluidas
    las de símbolos que no están en trading_symbols (p. ej. operados solo por EMA).

    El check_trend_reversal del loop principal solo cubre trading_symbols; SUI
    (operado por EMA 5/13) quedaba fuera. Aquí se revisa cada posición con las
    velas de la temporalidad que le corresponde a ese símbolo."""
    if not (testnet_mode() or live_mode()):
        return
    if not state["running"]:
        return
    engine = active_execution_engine()
    positions = list(getattr(engine, "positions", []))
    for position in positions:
        symbol = str(position.get("symbol", "")).upper()
        amount = float(position.get("positionAmt", 0))
        if amount == 0:
            continue
        if symbol in reversion_symbols():
            continue
        try:
            interval = interval_for(symbol)
            candles = active_market_client().candles(symbol, interval, LIVE_CANDLE_LIMIT)
            if not candles:
                continue
            check_trend_reversal(symbol, candles, [position], engine)
        except Exception as error:
            storage.event("TREND_REVERSAL_CHECK_FAILED", {"symbol": symbol, "error": str(error)})


def worker() -> None:
    while True:
        refresh()
        check_all_positions_trend()
        time.sleep(20)


def testnet_supervisor() -> None:
    while True:
        if testnet_mode() and testnet_engine.configured:
            try:
                testnet_engine.reconcile()
                if not user_stream.running:
                    user_stream.start()
            except Exception as error:
                storage.event("TESTNET_SUPERVISOR_FAILED", {"error": str(error)})
            # Auto-rearme tras fallo transitorio: si el motor se desarmó por un
            # timeout de red (marcado auto_rearmable), se intenta volver a armar
            # ahora que la conexión respondió. Los desarmes manuales del usuario
            # se mantienen desarmados (auto_rearmable=False).
            if not testnet_engine.armed and testnet_engine.auto_rearmable:
                try:
                    if testnet_engine.auto_rearm():
                        storage.event(
                            "TESTNET_AUTO_REARMED",
                            {"reason": "conexión recuperada tras fallo transitorio"},
                        )
                        alerts.notify("TESTNET_AUTO_REARMED", {"ok": True})
                        # El rearme restaura el motor, pero el bot quedó pausado
                        # (running=False) al dispararse el fallo. Se reactiva para
                        # que siga operando 24/7 sin intervención manual.
                        with state_lock:
                            state["running"] = True
                except Exception as error:
                    storage.event("TESTNET_AUTO_REARM_FAILED", {"error": str(error)})
        time.sleep(RECONCILE_INTERVAL_SECONDS)


def live_supervisor() -> None:
    while True:
        if live_mode() and live_engine.configured:
            try:
                if not production_approval.authorization().get("authorized"):
                    with state_lock:
                        state["running"] = False
                    live_engine.disarm("la puerta de producción dejó de ser válida")
                live_engine.reconcile()
                if not live_user_stream.running:
                    live_user_stream.start()
            except Exception as error:
                storage.event("REAL_SUPERVISOR_FAILED", {"error": str(error)})
        time.sleep(RECONCILE_INTERVAL_SECONDS)


class Server(ThreadingHTTPServer):
    allow_reuse_address = True


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, format: str, *args) -> None:
        print(f"[dashboard] {format % args}")

    def end_headers(self) -> None:
        # El dashboard se actualiza en caliente al reiniciar: nunca servimos
        # versiones cacheadas de HTML/JS/CSS que el navegador tenga guardadas.
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def json_response(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 100_000:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except json.JSONDecodeError as error:
            raise ValueError("El cuerpo JSON no es válido") from error

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/state":
            with state_lock:
                is_testnet = testnet_mode()
                is_live = live_mode()
                is_remote = is_testnet or is_live
                remote_engine = active_execution_engine() if is_remote else None
                alerts_status = alerts.status()
                readiness_report = production_readiness.report(
                    alerts_status,
                    symbol=market["symbol"],
                    interval=market["interval"],
                )
                payload = {
                    **{
                        key: value
                        for key, value in state.items()
                        if key not in {"catalog", "catalog_updated"}
                    },
                    "symbol": market["symbol"],
                    "interval": market["interval"],
                    "mode": "TESTNET" if is_testnet else "LIVE" if is_live else "PAPER_LOCAL",
                    "data_source": "BINANCE_FUTURES_REAL",
                    "settings": current_settings(),
                    "equity": (
                        remote_engine.account.get("totalWalletBalance", 0)
                        if is_remote
                        else broker.equity
                    ),
                    "metrics": remote_engine.metrics() if is_remote else broker.metrics(),
                    "realized_pnl": (
                        _realized_pnl_remote(remote_engine)
                        if is_remote
                        else broker.realized_pnl
                    ),
                    "position": broker.position.to_dict() if broker.position and not is_remote else None,
                    "trades": broker.trades[:20] if not is_remote else [],
                    "events": storage.recent_events(30) if is_remote else [],
                    "risk": (live_risk if is_live else risk).config.__dict__,
                    "intervals": VALID_INTERVALS,
                    "strategy_profile": {
                        "name": f"BREAKOUT_{market['interval'].upper()}",
                        "policy_version": STRATEGY_POLICY_VERSION,
                        **active_strategy(market["interval"]).config.__dict__,
                    },
                    "testnet": testnet_engine.status(),
                    "user_stream": user_stream.status(),
                    "live_execution": live_engine.status(),
                    "live_user_stream": live_user_stream.status(),
                    "discord_bot": discord_bot.status(),
                    "production_approval": production_approval.status(readiness_report),
                    "alerts": alerts_status,
                    "production_readiness": readiness_report,
                    "trade_memory": trade_memory.report(
                        state.get("signal"),
                        market["symbol"],
                        market["interval"],
                        {
                            "strategy_policy_version": STRATEGY_POLICY_VERSION,
                            "profile_name": f"BREAKOUT_{market['interval'].upper()}",
                        },
                    ),
                    "live_account": live_account.status(),
                    "ai": ai_reviewer.status(),
                }
            self.json_response(payload)
            return
        if path == "/api/markets":
            try:
                self.json_response({"symbols": load_catalog(), "intervals": VALID_INTERVALS})
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/testnet/status":
            self.json_response({**testnet_engine.status(), "user_stream": user_stream.status()})
            return
        if path == "/api/production/status":
            self.json_response(
                {
                    **production_approval.status(),
                    "engine": live_engine.status(),
                    "user_stream": live_user_stream.status(),
                }
            )
            return
        if path == "/api/events":
            self.json_response({"events": storage.recent_events(100)})
            return
        if path == "/api/settings":
            self.json_response(current_settings())
            return
        if path == "/api/trade-memory":
            with state_lock:
                signal = state.get("signal")
                symbol, interval = market["symbol"], market["interval"]
            self.json_response(
                trade_memory.report(
                    signal,
                    symbol,
                    interval,
                    {
                        "strategy_policy_version": STRATEGY_POLICY_VERSION,
                        "profile_name": f"BREAKOUT_{interval.upper()}",
                    },
                )
            )
            return
        if path == "/api/trades":
            # Historial detallado de operaciones para el dashboard (estrat, lado,
            # entrada/salida, motivo, resultado). Muestra testnet o live según el
            # modo de ejecución; en paper muestra las operaciones simuladas.
            is_testnet = testnet_mode()
            is_live = live_mode()
            environment = "TESTNET" if is_testnet else ("LIVE" if is_live else "PAPER_LOCAL")
            rows = storage.trade_memory(20_000, environment=environment)
            self.json_response(
                {
                    "environment": environment,
                    "trades": [
                        {
                            "id": row["id"],
                            "symbol": row["symbol"],
                            "interval": row["interval"],
                            "side": row["side"],
                            "opened_at": row["opened_at"],
                            "closed_at": row["closed_at"],
                            "net_pnl": row["net_pnl"],
                            "successful": row["successful"],
                            "strategy": row["context"].get("profile_name", "?"),
                            "reason": (row["trade"] or {}).get("reason", "?"),
                            "entry": (row["trade"] or {}).get("entry"),
                            "exit": (row["trade"] or {}).get("exit"),
                        }
                        for row in rows
                    ],
                }
            )
            return
        if path == "/api/history":
            # Resumen del historial masivo descargado (candles_history).
            symbols = sorted({item["symbol"] for item in load_catalog()})
            symbols = [
                s
                for s in symbols
                if storage.candles_history_count(s) > 0
            ]
            intervals = ["1h", "4h", "1d"]
            per_symbol = []
            for symbol in symbols:
                per_symbol.append(
                    {
                        "symbol": symbol,
                        "counts": {
                            iv: storage.candles_history_count(symbol, iv)
                            for iv in intervals
                        },
                    }
                )
            self.json_response(
                {
                    "total_candles": storage.candles_history_count(),
                    "symbols": per_symbol,
                }
            )
            return
        if path == "/api/screener":
            # Evaluador de monedas nuevas: detecta subidas de volumen y valida
            # si son operables con backtest (excluye las que ya se operan).
            try:
                from robot.new_coin_screener import (
                    fetch_24h_tickers,
                    volume_surge_candidates,
                    history_depth,
                    validate_candidate,
                    listing_age_days,
                    already_pumped,
                    volume_acceleration,
                    market_context,
                    crypto_listing_metadata,
                )

                meta = crypto_listing_metadata()
                tickers = [
                    t
                    for t in fetch_24h_tickers()
                    if meta.get(t["symbol"], {}).get("is_crypto", False)
                ]
                raw = volume_surge_candidates(
                    tickers, min_quote_volume_m=50.0, top_n=25
                )
                operated = set(active_symbols()) | set(
                    reversion_symbols()
                )
                for item in ema_strategies():
                    operated |= set(item.get("symbols", []))
                for item in stock_strategies():
                    operated |= set(item.get("symbols", []))
                results = []
                for cand in raw:
                    sym = cand["symbol"]
                    if sym in operated:
                        continue
                    depth = history_depth(
                        active_market_client(), sym
                    )
                    entry = {**cand, **depth}
                    entry["listing_days"] = meta.get(sym, {}).get(
                        "listing_days_onboard"
                    ) or listing_age_days(sym)
                    pump = already_pumped(active_market_client(), sym)
                    entry["pumped"] = pump.get("pumped", False)
                    entry["chg_48h"] = pump.get("chg_48h")
                    accel = volume_acceleration(
                        active_market_client(), sym
                    )
                    entry["accelerating"] = accel.get("accelerating", False)
                    entry.update(market_context(sym))
                    if depth.get("enough_history"):
                        entry.update(
                            validate_candidate(
                                active_market_client(), sym
                            )
                        )
                    else:
                        entry["verdict"] = "SIN_DATOS"
                    results.append(entry)
                    if len(results) >= 12:
                        break
                # Priorizar: nuevas (<30d), no bombeadas, luego el resto.
                def _rank(item):
                    new = 0 if (item.get("listing_days") or 9999) <= 30 else 1
                    pumped = 1 if item.get("pumped") else 0
                    return (new, pumped)

                results.sort(key=_rank)
                from robot.new_coin_screener import new_listings

                self.json_response(
                    {
                        "candidates": results,
                        "new_listings": new_listings(30),
                    }
                )
            except Exception as error:
                self.json_response(
                    {"error": f"screener: {error}"},
                    HTTPStatus.BAD_GATEWAY,
                )
            return
        if path == "/api/memecoins":
            # Descubrimiento de memecoins nuevas en DEX (GeckoTerminal,
            # DexScreener, RugCheck). Solo analiza y propone.
            try:
                from robot.memecoin_scanner import scan

                networks = (
                    (os.getenv("AEGIS_MEMECOIN_NETWORKS", "solana,bsc,base") or "")
                    .split(",")
                )
                networks = [n.strip() for n in networks if n.strip()]
                candidates = scan(networks, max_safety_checks=8)
                self.json_response(
                    {"candidates": candidates[:20], "networks": networks}
                )
            except Exception as error:
                self.json_response(
                    {"error": f"memecoins: {error}"},
                    HTTPStatus.BAD_GATEWAY,
                )
            return
        if path == "/api/fomo":
            # Descubrimiento vía API de FOMO (boards graduated/trending + stats
            # + devs). Requiere AEGIS_FOMO_API_KEY. Solo analiza y propone.
            try:
                from robot.fomo_api import FomoClient, scan

                client = FomoClient()
                if not client.configured:
                    self.json_response(
                        {
                            "error": "Falta AEGIS_FOMO_API_KEY. Consíguela gratis en https://fomoapi.io/dashboard",
                            "configured": False,
                        },
                        HTTPStatus.CONFLICT,
                    )
                    return
                candidates = scan(client)
                self.json_response(
                    {
                        "configured": True,
                        "candidates": candidates[:20],
                        "credits_remaining": client.credits_remaining,
                        "last_error": client.last_error,
                    }
                )
            except Exception as error:
                self.json_response(
                    {"error": f"fomo: {error}"},
                    HTTPStatus.BAD_GATEWAY,
                )
            return
        if path == "/api/backtest":
            try:
                with state_lock:
                    symbol, interval = market["symbol"], market["interval"]
                strategy_config = active_strategy(interval)
                strategy_context = {
                    "strategy_policy_version": STRATEGY_POLICY_VERSION,
                    "profile_name": f"BREAKOUT_{interval.upper()}",
                    "cooldown_after_stop": strategy_config.config.cooldown_after_stop,
                    "trailing": {
                        "enabled": strategy_config.config.use_trailing_stop,
                        "activation_atr": strategy_config.config.trailing_activation_atr,
                        "distance_atr": strategy_config.config.trailing_distance_atr,
                    },
                }
                candles = active_market_client().candles(symbol, interval, BACKTEST_CANDLE_LIMIT)
                result = run_backtest(
                    candles[:-1],
                    strategy_config,
                    risk,
                    symbol=symbol,
                    interval=interval,
                    memory=trade_memory,
                    strategy_context=strategy_context,
                )
                with state_lock:
                    state["backtest"] = result.to_dict()
                self.json_response(result.to_dict())
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        super().do_GET()

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/toggle":
            if (testnet_mode() or live_mode()) and not active_execution_engine().ready:
                self.json_response(
                    {"error": "Arma el entorno activo y verifica la conexión antes de iniciar"},
                    HTTPStatus.CONFLICT,
                )
                return
            with state_lock:
                state["running"] = not state["running"]
                running = state["running"]
                if (testnet_mode() or live_mode()) and not running:
                    active_execution_engine().invalidate_pending_execution("estrategia pausada")
            self.json_response(
                {"running": running, "mode": execution_mode["mode"]}
            )
            return
        if path == "/api/settings":
            try:
                settings = save_settings(self.read_json())
                self.json_response({"ok": True, "settings": settings})
            except ValueError as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/market":
            try:
                payload = self.read_json()
                symbol = str(payload.get("symbol", "")).upper().strip()
                interval = str(payload.get("interval", "")).strip()
                if not re.fullmatch(r"[A-Z0-9]{5,24}", symbol):
                    raise ValueError("El contrato no tiene un formato válido")
                if interval not in VALID_INTERVALS:
                    raise ValueError("La temporalidad no está permitida")
                valid_symbols = {item["symbol"] for item in load_catalog()}
                if symbol not in valid_symbols:
                    raise ValueError("El contrato no es un perpetuo USDⓈ-M activo")
                with state_lock:
                    if state["running"]:
                        raise ValueError("Pausa el robot antes de cambiar el mercado")
                    if broker.position:
                        raise ValueError("Cierra la posición simulada antes de cambiar el mercado")
                    if testnet_mode() and testnet_engine.positions:
                        raise ValueError("Cierra la posición Testnet antes de cambiar el mercado")
                    if live_mode() and live_engine.positions:
                        raise ValueError("Cierra la posición real antes de cambiar el mercado")
                    market.update(symbol=symbol, interval=interval, version=market["version"] + 1)
                    state.update(
                        signal=None,
                        candles=[],
                        backtest=None,
                        last_processed_close_by_symbol={},
                        last_error=None,
                    )
                storage.set_setting("symbol", symbol)
                storage.set_setting("interval", interval)
                storage.set_setting("last_processed_close", "")
                # El buscador de mercado y la lista de operación quedan sincronizados:
                # elegir un símbolo aquí lo añade a los que el bot opera en paralelo.
                stored_symbols = bot_setting("trading_symbols", "AEGIS_TRADING_SYMBOLS", "").strip()
                current = [item.strip().upper() for item in stored_symbols.split(",") if item.strip()]
                if not current:
                    current = [market["symbol"]]
                if symbol not in current:
                    current.append(symbol)
                    storage.set_setting("trading_symbols", ",".join(current))
                # El intervalo del símbolo primario se guarda como su temporalidad
                # propia, de modo que cada símbolo puede tener la suya.
                intervals = symbol_intervals()
                intervals[symbol] = interval
                storage.set_setting("symbol_intervals", json.dumps(intervals))
                storage.event("MARKET_CHANGED", {"symbol": symbol, "interval": interval})
                refresh()
                self.json_response(
                    {
                        "ok": True,
                        "symbol": symbol,
                        "interval": interval,
                        "trading_symbols": active_symbols(),
                    }
                )
            except ValueError as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/testnet/connect":
            try:
                payload = self.read_json()
                api_key = str(payload.get("api_key", "")).strip()
                api_secret = str(payload.get("api_secret", "")).strip()
                leverage = int(payload.get("leverage", 2))
                if not api_key or not api_secret:
                    raise ValueError("Escribe la API Key y el secreto de Futures Testnet")
                if len(api_key) > 512 or len(api_secret) > 512:
                    raise ValueError("Las credenciales superan la longitud permitida")
                if leverage < 1 or leverage > 5:
                    raise ValueError("El apalancamiento permitido es de 1x a 5x")
                with state_lock:
                    if live_engine.configured:
                        raise ValueError("Desconecta primero la sesión de ejecución real")
                    if state["running"] or broker.position:
                        raise ValueError(
                            "Pausa el robot y cierra la posición paper antes de conectar Testnet"
                        )
                    if (
                        testnet_engine.armed
                        or testnet_engine.positions
                        or testnet_engine.open_orders
                        or testnet_engine.open_algo_orders
                    ):
                        raise ValueError("Limpia la sesión Testnet actual antes de cambiar credenciales")
                    testnet_engine.configure_session(api_key, api_secret, leverage)
                    execution_mode["mode"] = "TESTNET"
                    market["version"] += 1
                    state.update(
                        catalog=[],
                        catalog_updated=None,
                        candles=[],
                        signal=None,
                        backtest=None,
                        last_processed_close_by_symbol={},
                        last_error=None,
                    )
                storage.set_setting("last_processed_close", "")
                result = testnet_engine.reconcile()
                if not user_stream.running:
                    user_stream.start()
                storage.event(
                    "TESTNET_SESSION_CONNECTED",
                    {"leverage": testnet_engine.leverage, "credentials_source": "dashboard_memory"},
                )
                refresh()
                self.json_response(
                    {
                        "ok": True,
                        "configured": True,
                        "environment": "BINANCE_FUTURES_TESTNET",
                        "leverage": testnet_engine.leverage,
                        "reconciliation": result,
                    }
                )
            except ValueError as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                # Las claves pueden permanecer en memoria para mostrar el error y
                # permitir desconectarlas, pero jamás se incluyen en la respuesta.
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/live/connect":
            try:
                payload = self.read_json()
                result = live_account.connect(
                    str(payload.get("api_key", "")).strip(),
                    str(payload.get("api_secret", "")).strip(),
                    str(payload.get("confirmation", "")),
                )
                storage.event(
                    "LIVE_READ_ONLY_CONNECTED",
                    {"authority": "READ_ONLY_MONITOR"},
                )
                self.json_response(result)
            except (ValueError, RuntimeError) as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/live/refresh":
            try:
                self.json_response(live_account.refresh())
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/live/disconnect":
            live_account.disconnect()
            storage.event("LIVE_READ_ONLY_DISCONNECTED", {"credentials_cleared": True})
            self.json_response({"ok": True, "configured": False})
            return
        if path == "/api/production/approve":
            try:
                payload = self.read_json()
                with state_lock:
                    if state["running"] or testnet_engine.configured or live_engine.configured:
                        raise ValueError(
                            "Pausa y desconecta las sesiones de ejecución antes de aprobar producción"
                        )
                result = production_approval.approve(
                    confirmation=str(payload.get("confirmation", "")),
                    risk_acknowledged=bool(payload.get("risk_acknowledged", False)),
                    max_notional_usdt=float(payload.get("max_notional_usdt", 0)),
                    risk_per_trade=float(payload.get("risk_per_trade", 0)),
                    max_leverage=int(payload.get("max_leverage", 1)),
                )
                self.json_response(result)
            except (ValueError, RuntimeError) as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            return
        if path == "/api/production/revoke":
            try:
                with state_lock:
                    if state["running"] or live_engine.configured:
                        raise ValueError(
                            "Detén y desconecta completamente la ejecución real antes de revocar"
                        )
                self.json_response(
                    production_approval.revoke(
                        str(self.read_json().get("confirmation", ""))
                    )
                )
            except (ValueError, RuntimeError) as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            return
        if path == "/api/production/connect":
            try:
                payload = self.read_json()
                if str(payload.get("confirmation", "")) != "CONECTAR EJECUCION REAL":
                    raise ValueError("Confirmación de conexión real inválida")
                if not bool(payload.get("risk_acknowledged", False)):
                    raise ValueError("Debes reconocer nuevamente el riesgo de dinero real")
                api_key = str(payload.get("api_key", "")).strip()
                api_secret = str(payload.get("api_secret", "")).strip()
                if not api_key or not api_secret or len(api_key) > 512 or len(api_secret) > 512:
                    raise ValueError("Credenciales reales inválidas")
                authorization = production_approval.authorization()
                if not authorization.get("authorized"):
                    raise ValueError(str(authorization.get("reason", "Producción bloqueada")))
                leverage = int(payload.get("leverage", 1))
                with state_lock:
                    if state["running"] or broker.position or testnet_engine.configured:
                        raise ValueError("Pausa Paper y desconecta Testnet antes de conectar producción")
                    if live_engine.configured:
                        raise ValueError("Ya existe una sesión real configurada")
                    live_engine.risk = RiskManager(
                        RiskConfig(
                            risk_per_trade=float(authorization["risk_per_trade"]),
                            daily_loss_limit=0.01,
                            max_notional_multiple=1.0,
                            fee_rate=risk.config.fee_rate,
                            slippage_rate=risk.config.slippage_rate,
                        )
                    )
                    live_engine.configure_session(api_key, api_secret, leverage)
                    execution_mode["mode"] = "LIVE"
                    market["version"] += 1
                    state.update(
                        catalog=[],
                        catalog_updated=None,
                        candles=[],
                        signal=None,
                        backtest=None,
                        last_processed_close_by_symbol={},
                        last_error=None,
                    )
                storage.set_setting("last_processed_close", "")
                reconciliation = live_engine.reconcile()
                if not live_user_stream.running:
                    live_user_stream.start()
                storage.event(
                    "REAL_SESSION_CONNECTED",
                    {
                        "approval_id": authorization["approval_id"],
                        "limits": {
                            "max_notional_usdt": authorization["max_notional_usdt"],
                            "risk_per_trade": authorization["risk_per_trade"],
                            "max_leverage": authorization["max_leverage"],
                        },
                        "credentials_source": "dashboard_memory",
                    },
                )
                refresh()
                self.json_response(
                    {
                        "ok": True,
                        "environment": "BINANCE_FUTURES_REAL",
                        "reconciliation": reconciliation,
                    }
                )
            except (ValueError, RuntimeError) as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/production/disconnect":
            try:
                if live_engine.armed:
                    raise ValueError("Desarma la ejecución real antes de desconectar")
                if live_engine.connected:
                    live_engine.reconcile()
                if live_engine.positions or live_engine.open_orders or live_engine.open_algo_orders:
                    raise ValueError("Usa Emergencia para limpiar posiciones y órdenes reales")
                live_user_stream.stop()
                with state_lock:
                    state["running"] = False
                    live_engine.clear_session()
                    execution_mode["mode"] = "PAPER_LOCAL"
                    market["version"] += 1
                    state.update(
                        catalog=[],
                        catalog_updated=None,
                        candles=[],
                        signal=None,
                        backtest=None,
                        last_processed_close_by_symbol={},
                        last_error=None,
                    )
                storage.set_setting("last_processed_close", "")
                storage.event("REAL_SESSION_DISCONNECTED", {"credentials_cleared": True})
                refresh()
                self.json_response({"ok": True, "mode": "PAPER_LOCAL"})
            except (ValueError, RuntimeError) as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/production/arm":
            try:
                result = live_engine.arm(str(self.read_json().get("confirmation", "")))
                if not live_user_stream.running:
                    live_user_stream.start()
                self.json_response(result)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            return
        if path == "/api/production/disarm":
            with state_lock:
                state["running"] = False
                live_engine.disarm("dashboard")
            self.json_response(live_engine.status())
            return
        if path == "/api/production/reconcile":
            try:
                self.json_response(live_engine.reconcile())
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/production/emergency":
            try:
                with state_lock:
                    state["running"] = False
                    live_engine.invalidate_pending_execution("emergencia real solicitada")
                self.json_response(
                    live_engine.emergency_stop(
                        str(self.read_json().get("confirmation", ""))
                    )
                )
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            return
        if path == "/api/testnet/disconnect":
            try:
                if testnet_engine.armed:
                    raise ValueError("Desarma Testnet antes de desconectar la cuenta")
                if testnet_engine.connected:
                    testnet_engine.reconcile()
                if (
                    testnet_engine.positions
                    or testnet_engine.open_orders
                    or testnet_engine.open_algo_orders
                ):
                    raise ValueError(
                        "Usa Emergencia para limpiar posiciones y órdenes antes de desconectar"
                    )
                user_stream.stop()
                with state_lock:
                    state["running"] = False
                    testnet_engine.clear_session()
                    execution_mode["mode"] = "PAPER_LOCAL"
                    market["version"] += 1
                    state.update(
                        catalog=[],
                        catalog_updated=None,
                        candles=[],
                        signal=None,
                        backtest=None,
                        last_processed_close_by_symbol={},
                        last_error=None,
                    )
                storage.set_setting("last_processed_close", "")
                storage.event("TESTNET_SESSION_DISCONNECTED", {"credentials_cleared": True})
                refresh()
                self.json_response({"ok": True, "configured": False, "mode": "PAPER_LOCAL"})
            except ValueError as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/testnet/arm":
            try:
                result = testnet_engine.arm(str(self.read_json().get("confirmation", "")))
                if not user_stream.running:
                    user_stream.start()
                self.json_response(result)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            return
        if path == "/api/testnet/disarm":
            with state_lock:
                state["running"] = False
                body = self.read_json() or {}
                # rearmable=false => el usuario pide que se MANTENGA desarmado.
                # rearmable=true  => puede volver a armarse solo tras un fallo
                #                    transitorio (equivale a un fallo de red).
                rearmable = bool(body.get("rearmable", False))
                testnet_engine.disarm("dashboard", auto_rearmable=rearmable)
            self.json_response(testnet_engine.status())
            return
        if path == "/api/testnet/reconcile":
            try:
                self.json_response(testnet_engine.reconcile())
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/testnet/cancel":
            try:
                payload = self.read_json()
                symbol = str(payload.get("symbol", "")).upper()
                order_type = str(payload.get("order_type", "REGULAR")).upper()
                identifier = str(payload.get("client_id", ""))
                result = testnet_engine.cancel_order(
                    symbol, identifier, algo=order_type == "ALGO"
                )
                self.json_response(result)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/close":
            try:
                if not testnet_mode() and not live_mode():
                    raise ValueError("El cierre manual solo aplica en Testnet o cuenta real")
                engine = active_execution_engine()
                payload = self.read_json()
                symbol = str(payload.get("symbol", "")).upper().strip()
                if not symbol:
                    raise ValueError("Falta el símbolo a cerrar")
                result = engine.close_position(symbol, reason="manual")
                refresh()
                self.json_response(result)
            except ValueError as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/close-all":
            try:
                if not testnet_mode() and not live_mode():
                    raise ValueError("El cierre masivo solo aplica en Testnet o cuenta real")
                engine = active_execution_engine()
                with state_lock:
                    state["running"] = False
                    engine.invalidate_pending_execution("cierre masivo solicitado")
                result = engine.close_all_positions(reason="manual")
                refresh()
                self.json_response(result)
            except ValueError as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/testnet/emergency":
            try:
                with state_lock:
                    state["running"] = False
                    testnet_engine.invalidate_pending_execution("emergencia solicitada")
                result = testnet_engine.emergency_stop(
                    str(self.read_json().get("confirmation", ""))
                )
                self.json_response(result)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
            return
        if path == "/api/refresh":
            refresh()
            self.json_response({"ok": True})
            return
        if path == "/api/alerts/test":
            if not alerts.configured:
                self.json_response(
                    {"error": "Configura AEGIS_ALERT_WEBHOOK_URL antes de probar alertas"},
                    HTTPStatus.CONFLICT,
                )
                return
            alerts.notify(
                "AEGIS_ALERT_TEST",
                {"message": "Prueba manual de entrega", "created_at": int(time.time() * 1000)},
            )
            self.json_response({"ok": True, "queued": True})
            return
        if path == "/api/ai/configure":
            try:
                body = self.read_json()
                result = ai_reviewer.configure(
                    provider=str(body.get("provider", "")),
                    api_key=str(body.get("api_key", "")),
                    model=str(body.get("model", "")),
                    base_url=str(body.get("base_url", "")),
                )
                storage.event(
                    "AI_PROVIDER_CONFIGURED",
                    {
                        "provider": result["provider"],
                        "model": result["model"],
                        "credentials_persisted": False,
                    },
                )
                self.json_response(result)
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/ai/disconnect":
            previous = ai_reviewer.status()
            ai_reviewer.clear()
            storage.event(
                "AI_PROVIDER_DISCONNECTED",
                {"provider": previous["provider"], "model": previous["model"]},
            )
            self.json_response(ai_reviewer.status())
            return
        if path == "/api/ai-review":
            with state_lock:
                signal = state["signal"]
                candles = state["candles"][-30:]
                context = {
                    "market": {"symbol": market["symbol"], "interval": market["interval"]},
                    "rules_signal": signal,
                    "strategy_profile": active_strategy(market["interval"]).config.__dict__,
                    "risk_policy": risk.config.__dict__,
                    "position_open": broker.position is not None,
                    "recent_candles": candles,
                    "restriction": "La respuesta es consultiva y no puede ejecutar órdenes.",
                }
            if not signal:
                self.json_response({"error": "Todavía no hay una señal para revisar"}, HTTPStatus.CONFLICT)
                return
            try:
                self.json_response(ai_reviewer.review(context))
            except Exception as error:
                self.json_response({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        self.json_response({"error": "Ruta no encontrada"}, HTTPStatus.NOT_FOUND)


if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=testnet_supervisor, daemon=True).start()
    threading.Thread(target=live_supervisor, daemon=True).start()
    if discord_bot.configured:
        discord_bot.start()
    # Monitoreo continuo de monedas nuevas (cada 30 min escanea subidas
    # frescas de volumen y alerta las APTA validadas con backtest).
    def _screener_running():
        return True

    def _new_coin_monitor():
        from robot.new_coin_screener import auto_monitor_loop

        auto_monitor_loop(
            active_market_client(),
            storage,
            alerts,
            interval_seconds=int(
                os.getenv("AEGIS_SCREENER_SECONDS", "1800")
            ),
            running_flag=_screener_running,
        )

    threading.Thread(target=_new_coin_monitor, daemon=True).start()

    # Descubrimiento continuo de memecoins nuevas en DEX (cada 10 min).
    def _memecoin_monitor():
        from robot.memecoin_scanner import memecoin_monitor_loop

        networks = [
            n.strip()
            for n in (os.getenv("AEGIS_MEMECOIN_NETWORKS", "solana,bsc,base") or "").split(",")
            if n.strip()
        ]
        memecoin_monitor_loop(
            storage,
            alerts,
            interval_seconds=int(os.getenv("AEGIS_MEMECOIN_SECONDS", "600")),
            min_score_alert=float(os.getenv("AEGIS_MEMECOIN_MIN_SCORE", "60")),
            networks=networks,
            running_flag=lambda: True,
        )

    threading.Thread(target=_memecoin_monitor, daemon=True).start()

    # Monitoreo de FOMO en tiempo real vía stream (barato en créditos): escucha
    # las compras de los usuarios de FOMO y alerta las que son coordinadas.
    def _fomo_stream():
        from robot.fomo_api import FomoClient, fomo_stream_loop

        client = FomoClient()
        if not client.configured:
            return
        fomo_stream_loop(
            storage,
            alerts,
            client,
            window_seconds=int(os.getenv("AEGIS_FOMO_WINDOW_SECONDS", "900")),
            min_unique_buyers=int(os.getenv("AEGIS_FOMO_MIN_BUYERS", "5")),
            min_volume_usd=float(os.getenv("AEGIS_FOMO_MIN_VOLUME", "5000")),
            enrich_per_hour=int(os.getenv("AEGIS_FOMO_ENRICH_PER_HOUR", "6")),
            running_flag=lambda: True,
        )

    threading.Thread(target=_fomo_stream, daemon=True).start()
    print(f"Aegis Trader disponible en http://127.0.0.1:{PORT}")
    Server(("127.0.0.1", PORT), Handler).serve_forever()
