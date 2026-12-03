from dataclasses import dataclass

from .models import Signal


@dataclass(frozen=True)
class RiskConfig:
    risk_per_trade: float = 0.005
    daily_loss_limit: float = 0.02
    max_notional_multiple: float = 2.0
    fee_rate: float = 0.0005
    slippage_rate: float = 0.0002
    fill_drift_allowance: float = 0.001
    max_entries_per_day: int = 5


class RiskManager:
    def __init__(self, config: RiskConfig | None = None):
        self.config = config or RiskConfig()

    def position_size(self, equity: float, signal: Signal) -> tuple[float, float]:
        if not signal.stop or signal.price <= 0:
            return 0.0, 0.0
        risk_budget = equity * self.config.risk_per_trade
        stop_distance = abs(signal.price - signal.stop)
        # La orden de mercado puede llenarse peor que el precio de la señal
        # (deslizamiento o deriva entre el cierre de la vela y el fill). Se
        # dimensiona contra una distancia efectiva que reserva esa deriva, para
        # que la pérdida en el stop no exceda el presupuesto de riesgo.
        effective_stop_distance = (
            stop_distance + signal.price * self.config.fill_drift_allowance
        )
        raw_quantity = risk_budget / effective_stop_distance
        max_quantity = (equity * self.config.max_notional_multiple) / signal.price
        quantity = min(raw_quantity, max_quantity)
        return max(quantity, 0.0), risk_budget

    def permits(self, equity: float, start_of_day_equity: float, has_position: bool) -> tuple[bool, str]:
        if has_position:
            return False, "Ya existe una posición"
        if equity <= 0:
            return False, "Capital no disponible"
        daily_return = equity / start_of_day_equity - 1 if start_of_day_equity else -1
        if daily_return <= -self.config.daily_loss_limit:
            return False, "Límite de pérdida diaria alcanzado"
        return True, "Riesgo disponible"

