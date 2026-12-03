import time
from datetime import date
from dataclasses import dataclass, field
from typing import Callable

from .models import Candle, Position, Signal
from .risk import RiskManager


def _default_day() -> str:
    return date.today().isoformat()


@dataclass
class PaperBroker:
    equity: float = 1000.0
    start_of_day_equity: float = 1000.0
    position: Position | None = None
    trades: list[dict] = field(default_factory=list)
    realized_pnl: float = 0.0
    trading_day: str = field(default_factory=_default_day)
    entries_today: int = 0
    cooldown_until: int | None = None
    day_provider: Callable[[], str] | None = field(default=None, repr=False, compare=False)

    def open(
        self,
        signal: Signal,
        risk: RiskManager,
        opened_at: int | None = None,
        symbol: str = "UNKNOWN",
        interval: str = "UNKNOWN",
        entry_price: float | None = None,
        strategy_context: dict | None = None,
    ) -> bool:
        self.roll_day()
        permitted, _ = risk.permits(self.equity, self.start_of_day_equity, self.position is not None)
        if not permitted or signal.action not in {"LONG", "SHORT"} or signal.stop is None or signal.target is None:
            return False
        max_entries = int(getattr(risk.config, "max_entries_per_day", 0))
        if max_entries > 0 and self.entries_today >= max_entries:
            return False
        if self.cooldown_until is not None:
            reference_time = opened_at or int(time.time() * 1000)
            if reference_time <= self.cooldown_until:
                return False
        quantity, risk_budget = risk.position_size(self.equity, signal)
        if quantity <= 0:
            return False
        reference_entry = float(entry_price if entry_price is not None else signal.price)
        fill_entry = reference_entry * (
            1 + risk.config.slippage_rate
            if signal.action == "LONG"
            else 1 - risk.config.slippage_rate
        )
        trailing = dict((strategy_context or {}).get("trailing") or {})
        trailing_enabled = bool(trailing.get("enabled", False)) and signal.atr > 0
        self.position = Position(
            side=signal.action,
            entry=fill_entry,
            quantity=quantity,
            stop=signal.stop,
            target=signal.target,
            opened_at=opened_at or int(time.time() * 1000),
            risk_usdt=risk_budget,
            symbol=symbol,
            interval=interval,
            entry_context={
                "score": signal.score,
                "regime": signal.regime,
                "reasons": list(signal.reasons),
                "signal_price": signal.price,
                "atr": signal.atr,
                "atr_percent": signal.atr / signal.price if signal.price else 0.0,
                "planned_reward_risk": (
                    abs(signal.target - signal.price) / abs(signal.price - signal.stop)
                    if signal.stop != signal.price
                    else 0.0
                ),
                "trailing": trailing if trailing_enabled else {},
                **dict(strategy_context or {}),
            },
            trailing_extreme=fill_entry if trailing_enabled else None,
        )
        self.entries_today += 1
        return True

    def on_candle(self, candle: Candle, risk: RiskManager) -> dict | None:
        self.roll_day()
        position = self.position
        if not position:
            return None
        # 1) El stop objetivo se evalúa contra el estado previo (antes de mover el
        #    trailing): en vivo, si el precio toca el stop antes del máximo del
        #    candle, se ejecuta el stop vigente. Aplicar el trailing primero haría
        #    que el propio máximo del candle desplazara el stop y luego su mínimo
        #    lo golpeara, recortando operaciones válidas (falso STOP).
        exit_price = None
        reason = None
        if position.side == "LONG":
            if candle.low <= position.stop:
                exit_price = candle.open if candle.open <= position.stop else position.stop
                reason = "STOP"
            elif candle.high >= position.target:
                exit_price = candle.open if candle.open >= position.target else position.target
                reason = "TARGET"
            direction = 1
        else:
            if candle.high >= position.stop:
                exit_price = candle.open if candle.open >= position.stop else position.stop
                reason = "STOP"
            elif candle.low <= position.target:
                exit_price = candle.open if candle.open <= position.target else position.target
                reason = "TARGET"
            direction = -1
        if exit_price is not None:
            trigger_price = exit_price
            exit_price *= (
                1 - risk.config.slippage_rate
                if position.side == "LONG"
                else 1 + risk.config.slippage_rate
            )
            gross = (exit_price - position.entry) * position.quantity * direction
            fees = (position.entry + exit_price) * position.quantity * risk.config.fee_rate
            net = gross - fees
            self.equity += net
            self.realized_pnl += net
            trade = {
                "side": position.side,
                "entry": position.entry,
                "exit": exit_price,
                "exit_trigger": trigger_price,
                "quantity": position.quantity,
                "net_pnl": net,
                "reason": reason,
                "opened_at": position.opened_at,
                "closed_at": candle.close_time,
                "symbol": position.symbol,
                "interval": position.interval,
                "entry_context": position.entry_context or {},
                "equity_after": self.equity,
            }
            self.trades.insert(0, trade)
            self.position = None
            return trade
        # 2) La posición sigue abierta: ahora sí se mueve el trailing con el
        #    extremo de la vela (es lo que hace el motor en vivo con el mark).
        self._apply_trailing(candle)
        return None

    def _apply_trailing(self, candle: Candle) -> None:
        position = self.position
        if not position or position.trailing_extreme is None:
            return
        trailing = (position.entry_context or {}).get("trailing") or {}
        activation_atr = float(trailing.get("activation_atr", 0))
        distance_atr = float(trailing.get("distance_atr", 0))
        atr = float((position.entry_context or {}).get("atr", 0))
        if activation_atr <= 0 or distance_atr <= 0 or atr <= 0:
            return
        if position.side == "LONG":
            # El extremo de la vela se usa como referencia (en vivo el motor
            # observa el markPrice de forma continua); el stop solo se desplaza
            # tras evaluar primero el stop objetivo del candle (ver on_candle).
            position.trailing_extreme = max(position.trailing_extreme, candle.high)
            if position.trailing_extreme >= position.entry + activation_atr * atr:
                candidate = position.trailing_extreme - distance_atr * atr
                if candidate > position.stop:
                    position.stop = candidate
        else:
            position.trailing_extreme = min(position.trailing_extreme, candle.low)
            if position.trailing_extreme <= position.entry - activation_atr * atr:
                candidate = position.trailing_extreme + distance_atr * atr
                if candidate < position.stop:
                    position.stop = candidate

    def roll_day(self) -> None:
        today = (self.day_provider or _default_day)()
        if self.trading_day != today:
            self.trading_day = today
            self.start_of_day_equity = self.equity
            self.entries_today = 0

    def metrics(self) -> dict:
        """Métricas operativas vivas sobre la serie de operaciones del broker."""
        pnls = [float(trade["net_pnl"]) for trade in self.trades]
        wins = [value for value in pnls if value > 0]
        losses = [value for value in pnls if value < 0]
        gross_loss = abs(sum(losses))
        peak = 0.0
        max_drawdown = 0.0
        for trade in self.trades:
            equity_after = float(trade.get("equity_after", self.equity))
            equity_before = equity_after - float(trade.get("net_pnl", 0))
            peak = max(peak, equity_before, equity_after)
            if peak:
                max_drawdown = max(max_drawdown, (peak - equity_after) / peak)
        return {
            "total_trades": len(pnls),
            "win_rate": len(wins) / len(pnls) if pnls else None,
            "profit_factor": sum(wins) / gross_loss if gross_loss else None,
            "net_pnl": sum(pnls),
            "average_pnl": sum(pnls) / len(pnls) if pnls else None,
            "max_drawdown": max_drawdown,
            "open_position": self.position.to_dict() if self.position else None,
            "entries_today": self.entries_today,
            "cooldown_until": self.cooldown_until,
        }

    def to_dict(self) -> dict:
        return {
            "equity": self.equity,
            "start_of_day_equity": self.start_of_day_equity,
            "position": self.position.to_dict() if self.position else None,
            "trades": self.trades,
            "realized_pnl": self.realized_pnl,
            "trading_day": self.trading_day,
            "entries_today": self.entries_today,
            "cooldown_until": self.cooldown_until,
        }

    @classmethod
    def from_dict(cls, payload: dict | None) -> "PaperBroker":
        if not payload:
            return cls()
        position = Position.from_dict(payload["position"]) if payload.get("position") else None
        return cls(
            equity=float(payload.get("equity", 1000)),
            start_of_day_equity=float(payload.get("start_of_day_equity", 1000)),
            position=position,
            trades=list(payload.get("trades", [])),
            realized_pnl=float(payload.get("realized_pnl", 0)),
            trading_day=str(payload.get("trading_day", date.today().isoformat())),
            entries_today=int(payload.get("entries_today", 0)),
            cooldown_until=(
                int(payload["cooldown_until"]) if payload.get("cooldown_until") is not None else None
            ),
        )
