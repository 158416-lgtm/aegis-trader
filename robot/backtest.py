from dataclasses import dataclass

from datetime import datetime, timezone

from .models import Candle
from .paper import PaperBroker
from .risk import RiskManager
from .strategy import INTERVAL_MS, TrendBreakoutStrategy


@dataclass(frozen=True)
class BacktestResult:
    initial_equity: float
    final_equity: float
    total_return: float
    max_drawdown: float
    trades: int
    win_rate: float
    profit_factor: float | None

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def run_backtest(
    candles: list[Candle],
    strategy: TrendBreakoutStrategy,
    risk: RiskManager,
    initial_equity: float = 1000,
    symbol: str = "BACKTEST",
    interval: str = "BACKTEST",
    memory=None,
    strategy_context: dict | None = None,
) -> BacktestResult:
    # El día de negociación en el backtest lo marca la fecha de cada vela (UTC),
    # no el reloj real: así el límite de entradas por día y la pérdida diaria se
    # calculan por día de calendario de los datos y no contra el día actual.
    current_day = {"value": ""}

    def candle_day() -> str:
        return current_day["value"]

    broker = PaperBroker(initial_equity, initial_equity, day_provider=candle_day)
    peak = initial_equity
    max_drawdown = 0.0
    warmup = strategy.minimum_history
    pending_signal = None
    for index in range(warmup, len(candles)):
        candle = candles[index]
        current_day["value"] = datetime.fromtimestamp(
            candle.open_time / 1000, tz=timezone.utc
        ).date().isoformat()
        if pending_signal is not None and not broker.position:
            broker.open(
                pending_signal,
                risk,
                candle.open_time,
                entry_price=candle.open,
                symbol=symbol,
                interval=interval,
                strategy_context=strategy_context,
            )
        pending_signal = None
        closed_trade = broker.on_candle(candle, risk)
        if (
            closed_trade
            and closed_trade.get("reason") == "STOP"
            and strategy.config.cooldown_after_stop > 0
            and interval in INTERVAL_MS
        ):
            broker.cooldown_until = (
                int(closed_trade["closed_at"])
                + INTERVAL_MS[interval] * strategy.config.cooldown_after_stop
            )
        if not broker.position:
            signal = strategy.evaluate(candles[: index + 1])
            if signal.action in {"LONG", "SHORT"}:
                pending_signal = signal
        peak = max(peak, broker.equity)
        max_drawdown = max(max_drawdown, (peak - broker.equity) / peak if peak else 0)

    pnls = [trade["net_pnl"] for trade in broker.trades]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_loss = abs(sum(losses))
    profit_factor = sum(wins) / gross_loss if gross_loss > 0 else None
    if memory is not None:
        for trade in broker.trades:
            memory.remember(trade, environment="BACKTEST")
    return BacktestResult(
        initial_equity=initial_equity,
        final_equity=broker.equity,
        total_return=broker.equity / initial_equity - 1,
        max_drawdown=max_drawdown,
        trades=len(pnls),
        win_rate=len(wins) / len(pnls) if pnls else 0,
        profit_factor=profit_factor,
    )
