from dataclasses import dataclass

from .models import Candle, Signal
from .paper import PaperBroker
from .risk import RiskManager
from .storage import Storage
from .strategy import INTERVAL_MS
from .trade_memory import TradeMemory


@dataclass(frozen=True)
class PaperCycleResult:
    processed: bool
    opened: bool
    closed_trade: dict | None
    remembered: bool


def find_largest_candle_gap(candles: list[Candle], interval: str) -> dict | None:
    """Devuelve el hueco más reciente entre velas cerradas consecutivas cuando
    supera 1,5×el intervalo (velas faltantes), o None si la serie es contigua."""
    if len(candles) < 2 or interval not in INTERVAL_MS:
        return None
    threshold = INTERVAL_MS[interval] * 1.5
    for index in range(len(candles) - 1, 0, -1):
        gap_ms = candles[index].open_time - candles[index - 1].close_time
        if gap_ms > threshold:
            return {
                "after_candle_time": candles[index].open_time,
                "gap_ms": gap_ms,
                "missing_candles": max(0, int(round(gap_ms / INTERVAL_MS[interval]))) - 1,
            }
    return None


def process_paper_candle(
    *,
    candle: Candle,
    signal: Signal,
    broker: PaperBroker,
    risk: RiskManager,
    storage: Storage,
    memory: TradeMemory,
    running: bool,
    symbol: str,
    interval: str,
    last_processed_close: int | None,
    strategy_context: dict | None = None,
    cooldown_candles: int = 0,
) -> PaperCycleResult:
    """Procesa atómicamente para la app una vela cerrada y persiste el resultado."""
    if candle.close_time == last_processed_close:
        return PaperCycleResult(False, False, None, False)

    closed_trade = broker.on_candle(candle, risk)
    if (
        closed_trade
        and closed_trade.get("reason") == "STOP"
        and cooldown_candles > 0
        and interval in INTERVAL_MS
    ):
        broker.cooldown_until = int(closed_trade["closed_at"]) + INTERVAL_MS[interval] * cooldown_candles
    opened = False
    if running and broker.position is None:
        opened = broker.open(
            signal,
            risk,
            candle.close_time,
            symbol,
            interval,
            strategy_context=strategy_context,
        )

    storage.save_snapshot("paper_broker", broker.to_dict())
    remembered = bool(closed_trade and memory.remember(closed_trade))
    if remembered:
        storage.event(
            "PAPER_TRADE_REMEMBERED",
            {
                "symbol": closed_trade["symbol"],
                "interval": closed_trade["interval"],
                "side": closed_trade["side"],
                "net_pnl": closed_trade["net_pnl"],
            },
        )
    return PaperCycleResult(True, opened, closed_trade, remembered)
