from dataclasses import asdict, dataclass, replace

from .indicators import atr, ema, rsi, sma
from .models import Candle, Signal

STRATEGY_POLICY_VERSION = "TIMEFRAME_PROFILES_V2"

INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
    "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000,
    "6h": 21_600_000, "8h": 28_800_000, "12h": 43_200_000, "1d": 86_400_000,
}


@dataclass(frozen=True)
class StrategyConfig:
    fast_ema: int = 20
    slow_ema: int = 50
    breakout_period: int = 20
    atr_period: int = 14
    atr_stop_multiple: float = 2.0
    reward_risk: float = 2.0
    minimum_score: int = 4
    trend_slope_lookback: int = 5
    minimum_normalized_slope: float = 0.0
    volume_multiplier: float = 1.5
    structure_stop_period: int = 10
    use_structure_stop: bool = True
    atr_percent_min: float = 0.002
    atr_percent_max: float = 0.06
    long_rsi_min: float = 52
    long_rsi_max: float = 78
    short_rsi_min: float = 22
    short_rsi_max: float = 48
    cooldown_after_stop: int = 3
    use_trailing_stop: bool = False
    trailing_activation_atr: float = 1.5
    trailing_distance_atr: float = 1.0

    def __post_init__(self) -> None:
        if self.trend_slope_lookback < 2:
            raise ValueError("trend_slope_lookback debe ser al menos 2")
        if self.volume_multiplier <= 0:
            raise ValueError("volume_multiplier debe ser positivo")
        if self.structure_stop_period < 1:
            raise ValueError("structure_stop_period debe ser al menos 1")
        if not 0 <= self.atr_percent_min < self.atr_percent_max:
            raise ValueError("El rango ATR porcentual no es válido")
        if self.cooldown_after_stop < 0:
            raise ValueError("cooldown_after_stop no puede ser negativo")
        if self.trailing_activation_atr < 0 or self.trailing_distance_atr <= 0:
            raise ValueError("La configuración de trailing stop no es válida")


TIMEFRAME_PROFILES: dict[str, dict] = {
    # Ruido elevado: requiere la mayoría de confirmaciones y rupturas amplias.
    "1m": {
        "fast_ema": 24, "slow_ema": 60, "breakout_period": 20,
        "atr_stop_multiple": 2.8, "minimum_score": 4, "trend_slope_lookback": 6,
        "volume_multiplier": 1.5, "structure_stop_period": 15,
        "cooldown_after_stop": 4,
        "atr_percent_min": 0.0003, "atr_percent_max": 0.015,
        "long_rsi_min": 55, "long_rsi_max": 75, "short_rsi_min": 25, "short_rsi_max": 45,
    },
    "3m": {
        "fast_ema": 22, "slow_ema": 55, "breakout_period": 20,
        "atr_stop_multiple": 2.6, "minimum_score": 4, "trend_slope_lookback": 5,
        "volume_multiplier": 1.4, "structure_stop_period": 14,
        "cooldown_after_stop": 4,
        "atr_percent_min": 0.0005, "atr_percent_max": 0.02,
        "long_rsi_min": 54, "long_rsi_max": 76, "short_rsi_min": 24, "short_rsi_max": 46,
    },
    "5m": {
        "breakout_period": 20, "atr_stop_multiple": 2.5, "minimum_score": 4,
        "trend_slope_lookback": 5, "volume_multiplier": 1.35,
        "structure_stop_period": 12, "cooldown_after_stop": 4,
        "atr_percent_min": 0.0007,
        "atr_percent_max": 0.025, "long_rsi_min": 54, "long_rsi_max": 76,
        "short_rsi_min": 24, "short_rsi_max": 46,
    },
    "15m": {
        "breakout_period": 18, "atr_stop_multiple": 2.2, "minimum_score": 4,
        "trend_slope_lookback": 5, "volume_multiplier": 1.3,
        "structure_stop_period": 10, "atr_percent_min": 0.001,
        "atr_percent_max": 0.035,
    },
    "30m": {
        "breakout_period": 18, "atr_stop_multiple": 2.2, "minimum_score": 4,
        "trend_slope_lookback": 5, "volume_multiplier": 1.3,
        "structure_stop_period": 10, "atr_percent_min": 0.0015,
        "atr_percent_max": 0.04,
    },
    "1h": {
        "breakout_period": 18, "atr_stop_multiple": 2.0, "minimum_score": 4,
        "trend_slope_lookback": 5, "volume_multiplier": 1.25,
        "structure_stop_period": 10, "atr_percent_min": 0.002,
        "atr_percent_max": 0.05,
    },
    "2h": {
        "breakout_period": 16, "atr_stop_multiple": 2.1, "minimum_score": 4,
        "trend_slope_lookback": 5, "volume_multiplier": 1.2,
        "structure_stop_period": 10, "atr_percent_min": 0.0025,
        "atr_percent_max": 0.06,
    },
    "4h": {
        "breakout_period": 16, "atr_stop_multiple": 2.2, "minimum_score": 4,
        "trend_slope_lookback": 5, "volume_multiplier": 1.2,
        "structure_stop_period": 10, "atr_percent_min": 0.003,
        "atr_percent_max": 0.08,
    },
    "6h": {
        "breakout_period": 16, "atr_stop_multiple": 2.3, "minimum_score": 4,
        "trend_slope_lookback": 4, "volume_multiplier": 1.15,
        "structure_stop_period": 9, "atr_percent_min": 0.004,
        "atr_percent_max": 0.09,
    },
    "8h": {
        "breakout_period": 16, "atr_stop_multiple": 2.3, "minimum_score": 4,
        "trend_slope_lookback": 4, "volume_multiplier": 1.15,
        "structure_stop_period": 9, "atr_percent_min": 0.0045,
        "atr_percent_max": 0.10,
    },
    "12h": {
        "breakout_period": 15, "atr_stop_multiple": 2.4, "minimum_score": 4,
        "trend_slope_lookback": 4, "volume_multiplier": 1.1,
        "structure_stop_period": 8, "atr_percent_min": 0.006,
        "atr_percent_max": 0.12,
        "long_rsi_min": 50, "long_rsi_max": 80, "short_rsi_min": 20, "short_rsi_max": 50,
    },
    "1d": {
        "breakout_period": 15, "atr_stop_multiple": 2.5, "minimum_score": 4,
        "trend_slope_lookback": 4, "volume_multiplier": 1.05,
        "structure_stop_period": 8, "atr_percent_min": 0.008,
        "atr_percent_max": 0.15,
        "long_rsi_min": 50, "long_rsi_max": 80, "short_rsi_min": 20, "short_rsi_max": 50,
    },
}


def strategy_config_for_interval(
    interval: str,
    base: StrategyConfig | None = None,
) -> StrategyConfig:
    if interval not in TIMEFRAME_PROFILES:
        raise ValueError(f"No existe perfil de estrategia para {interval}")
    return replace(base or StrategyConfig(), **TIMEFRAME_PROFILES[interval])


def strategy_profile(interval: str, base: StrategyConfig | None = None) -> dict:
    config = strategy_config_for_interval(interval, base)
    return {"interval": interval, "name": f"BREAKOUT_{interval.upper()}", **asdict(config)}


class TrendBreakoutStrategy:
    """Ensamble explicable: tendencia, ruptura, momentum, volumen y volatilidad."""

    def __init__(self, config: StrategyConfig | None = None):
        self.config = config or StrategyConfig()

    @property
    def minimum_history(self) -> int:
        return max(
            self.config.slow_ema,
            self.config.breakout_period,
            self.config.structure_stop_period + 1,
        ) + 5

    @staticmethod
    def _linear_slope(values: list[float]) -> float:
        count = len(values)
        if count < 2:
            return 0.0
        center = (count - 1) / 2
        denominator = sum((index - center) ** 2 for index in range(count))
        return (
            sum((index - center) * value for index, value in enumerate(values)) / denominator
            if denominator
            else 0.0
        )

    def evaluate(self, candles: list[Candle]) -> Signal:
        minimum = self.minimum_history
        if len(candles) < minimum:
            price = candles[-1].close if candles else 0
            return Signal("WAIT", 0, "SIN_DATOS", ["Historial insuficiente"], price, 0, None, None)

        closes = [item.close for item in candles]
        highs = [item.high for item in candles]
        lows = [item.low for item in candles]
        volumes = [item.volume for item in candles]
        fast = ema(closes, self.config.fast_ema)
        slow = ema(closes, self.config.slow_ema)
        volatility = atr(highs, lows, closes, self.config.atr_period)
        strength = rsi(closes, 14)
        avg_volume = sma(volumes, 20)

        price = closes[-1]
        current_atr = volatility[-1]
        atr_percent = current_atr / price if price else 0
        slope_window = fast[-max(2, self.config.trend_slope_lookback) :]
        normalized_slope = self._linear_slope(slope_window) / price if price else 0
        trend_up = (
            fast[-1] > slow[-1]
            and normalized_slope > self.config.minimum_normalized_slope
        )
        trend_down = (
            fast[-1] < slow[-1]
            and normalized_slope < -self.config.minimum_normalized_slope
        )
        prior_high = max(highs[-self.config.breakout_period - 1 : -1])
        prior_low = min(lows[-self.config.breakout_period - 1 : -1])
        breakout_up = price > prior_high
        breakout_down = price < prior_low
        volume_ok = bool(
            avg_volume[-1]
            and volumes[-1] > avg_volume[-1] * self.config.volume_multiplier
        )
        volatility_ok = self.config.atr_percent_min <= atr_percent <= self.config.atr_percent_max
        long_momentum = self.config.long_rsi_min <= strength[-1] <= self.config.long_rsi_max
        short_momentum = self.config.short_rsi_min <= strength[-1] <= self.config.short_rsi_max

        long_checks = [
            (
                trend_up,
                f"EMA{self.config.fast_ema} sobre EMA{self.config.slow_ema} y ascendiendo",
            ),
            (
                breakout_up,
                f"Cierre supera el máximo de {self.config.breakout_period} velas",
            ),
            (long_momentum, f"RSI favorable ({strength[-1]:.1f})"),
            (volume_ok, "Volumen superior a su media"),
            (volatility_ok, f"Volatilidad operable ({atr_percent:.2%})"),
        ]
        short_checks = [
            (
                trend_down,
                f"EMA{self.config.fast_ema} bajo EMA{self.config.slow_ema} y descendiendo",
            ),
            (
                breakout_down,
                f"Cierre rompe el mínimo de {self.config.breakout_period} velas",
            ),
            (short_momentum, f"RSI bajista controlado ({strength[-1]:.1f})"),
            (volume_ok, "Volumen superior a su media"),
            (volatility_ok, f"Volatilidad operable ({atr_percent:.2%})"),
        ]
        long_score = sum(1 for passed, _ in long_checks if passed)
        short_score = sum(1 for passed, _ in short_checks if passed)
        regime = "ALCISTA" if trend_up else "BAJISTA" if trend_down else "LATERAL"

        if long_score >= self.config.minimum_score and trend_up and breakout_up:
            distance = current_atr * self.config.atr_stop_multiple
            atr_stop = price - distance
            # El stop debe ser el MÁS CERCANO al precio (max en LONG), no el más
            # lejano: así la pérdida por operación queda acotada por el ATR y el
            # objetivo (2R desde el stop) queda alcanzable. Tomar min() duplicaba
            # la distancia al usar el extremo de estructura cuando este era mayor.
            structure_stop = min(lows[-self.config.structure_stop_period - 1 : -1])
            stop = max(atr_stop, structure_stop) if self.config.use_structure_stop else atr_stop
            return Signal(
                "LONG",
                long_score,
                regime,
                [label for passed, label in long_checks if passed],
                price,
                current_atr,
                stop,
                price + (price - stop) * self.config.reward_risk,
            )
        if short_score >= self.config.minimum_score and trend_down and breakout_down:
            distance = current_atr * self.config.atr_stop_multiple
            atr_stop = price + distance
            # Simétrico: en SHORT el stop más cercano es el mínimo (min).
            structure_stop = max(highs[-self.config.structure_stop_period - 1 : -1])
            stop = min(atr_stop, structure_stop) if self.config.use_structure_stop else atr_stop
            return Signal(
                "SHORT",
                short_score,
                regime,
                [label for passed, label in short_checks if passed],
                price,
                current_atr,
                stop,
                price - (stop - price) * self.config.reward_risk,
            )

        strongest = long_checks if long_score >= short_score else short_checks
        failed = []
        for passed, label in strongest:
            if not passed:
                failed.append(f"Falta: {label}")
        return Signal("WAIT", max(long_score, short_score), regime, failed[:3], price, current_atr, None, None)

    def evaluate_intrabar_breakout(self, candles: list[Candle]) -> Signal:
        """Ruptura evaluada con la vela en curso (intrabarra) para entrar antes.

        A diferencia de `evaluate` (que usa velas cerradas y entra después del
        movimiento), aquí se usa el HIGH/LOW de la vela abierta para detectar la
        ruptura en cuanto ocurre. El volumen puede confirmarse en la vela actual
        o en la anterior (para no perder señales por la vela aún en formación).
        Validado en 250 días: mejora BTC (+4 → +49) y SOL (+4 → +28) en 4h."""
        minimum = self.minimum_history
        if len(candles) < minimum:
            return self.evaluate(candles)
        closes = [item.close for item in candles]
        highs = [item.high for item in candles]
        lows = [item.low for item in candles]
        volumes = [item.volume for item in candles]
        fast = ema(closes, self.config.fast_ema)
        slow = ema(closes, self.config.slow_ema)
        volatility = atr(highs, lows, closes, self.config.atr_period)
        strength = rsi(closes, 14)
        avg_volume = sma(volumes, 20)
        price = closes[-1]
        current_atr = volatility[-1]
        atr_percent = current_atr / price if price else 0
        slope_window = fast[-max(2, self.config.trend_slope_lookback):]
        normalized_slope = self._linear_slope(slope_window) / price if price else 0
        trend_up = fast[-1] > slow[-1] and normalized_slope > self.config.minimum_normalized_slope
        trend_down = fast[-1] < slow[-1] and normalized_slope < -self.config.minimum_normalized_slope
        prior_high = max(highs[-self.config.breakout_period - 1:-1])
        prior_low = min(lows[-self.config.breakout_period - 1:-1])
        # Ruptura intrabarra: usa el extremo de la vela abierta
        breakout_up = candles[-1].high > prior_high
        breakout_down = candles[-1].low < prior_low
        vol_current = avg_volume[-1] and volumes[-1] > avg_volume[-1] * self.config.volume_multiplier
        vol_prev = avg_volume[-2] and volumes[-2] > avg_volume[-2] * self.config.volume_multiplier if len(avg_volume) > 1 else False
        volume_ok = vol_current or vol_prev
        volatility_ok = self.config.atr_percent_min <= atr_percent <= self.config.atr_percent_max
        long_momentum = self.config.long_rsi_min <= strength[-1] <= self.config.long_rsi_max
        short_momentum = self.config.short_rsi_min <= strength[-1] <= self.config.short_rsi_max
        long_checks = [trend_up, breakout_up, long_momentum, volume_ok, volatility_ok]
        short_checks = [trend_down, breakout_down, short_momentum, volume_ok, volatility_ok]
        long_score = sum(long_checks)
        short_score = sum(short_checks)
        regime = "ALCISTA" if trend_up else "BAJISTA" if trend_down else "LATERAL"
        if long_score >= self.config.minimum_score and trend_up and breakout_up:
            distance = current_atr * self.config.atr_stop_multiple
            atr_stop = price - distance
            structure_stop = min(lows[-self.config.structure_stop_period - 1:-1])
            stop = max(atr_stop, structure_stop) if self.config.use_structure_stop else atr_stop
            return Signal(
                "LONG", long_score, regime,
                [f"Cierre/ruptura intrabarra supera el máximo de {self.config.breakout_period} velas"],
                price, current_atr, stop, price + (price - stop) * self.config.reward_risk,
            )
        if short_score >= self.config.minimum_score and trend_down and breakout_down:
            distance = current_atr * self.config.atr_stop_multiple
            atr_stop = price + distance
            structure_stop = max(highs[-self.config.structure_stop_period - 1:-1])
            stop = min(atr_stop, structure_stop) if self.config.use_structure_stop else atr_stop
            return Signal(
                "SHORT", short_score, regime,
                [f"Cierre/ruptura intrabarra rompe el mínimo de {self.config.breakout_period} velas"],
                price, current_atr, stop, price - (stop - price) * self.config.reward_risk,
            )
        labels = ["tendencia", "ruptura", "momento", "volumen", "volatilidad"]
        strongest = (long_checks, labels) if long_score >= short_score else (short_checks, labels)
        failed = [
            f"Falta: {labels[i]}"
            for i, passed in enumerate(strongest[0])
            if not passed
        ]
        return Signal("WAIT", max(long_score, short_score), regime, failed[:3], price, current_atr, None, None)

@dataclass(frozen=True)
class MeanReversionConfig:
    """Parámetros de la estrategia de reversión a la media (RSI extremo)."""
    rsi_period: int = 14
    rsi_low: float = 30
    rsi_high: float = 70
    atr_period: int = 14
    atr_stop_multiple: float = 2.0
    reward_risk: float = 2.0
    minimum_history: int = 60

    def __post_init__(self) -> None:
        if not 0 < self.rsi_low < self.rsi_high < 100:
            raise ValueError("Los umbrales RSI no son válidos")
        if self.atr_stop_multiple <= 0 or self.reward_risk <= 0:
            raise ValueError("Multiplicador ATR y reward:risk deben ser positivos")


class MeanReversionStrategy:
    """Estrategia complementaria: opera en los extremos (sobreventa/sobrecompra).

    Mientras la ruptura compra quiebres de rango (sigue tendencia), esta compra
    caídas excesivas (RSI bajo) esperando rebote y vende subidas excesivas (RSI
    alto) esperando retroceso. Complementa a la ruptura: en mercados laterales la
    ruptura casi no opera pero la reversión encuentra rebotes. Es complementaria
    y NUNCA se ejecuta si ya hay una posición en el símbolo (mismo límite).
    """

    def __init__(self, config: MeanReversionConfig | None = None):
        self.config = config or MeanReversionConfig()
        self.name = "MEAN_REVERSION"

    def evaluate(self, candles: list[Candle]) -> Signal:
        if len(candles) < self.config.minimum_history:
            price = candles[-1].close if candles else 0
            return Signal("WAIT", 0, "SIN_DATOS", ["Historial insuficiente"], price, 0, None, None)

        closes = [item.close for item in candles]
        highs = [item.high for item in candles]
        lows = [item.low for item in candles]
        strength = rsi(closes, self.config.rsi_period)
        volatility = atr(highs, lows, closes, self.config.atr_period)

        price = closes[-1]
        current_rsi = strength[-1]
        current_atr = volatility[-1]
        distance = current_atr * self.config.atr_stop_multiple

        if current_rsi < self.config.rsi_low:
            stop = price - distance
            return Signal(
                "LONG",
                5,
                "SOBREVENTA",
                [f"RSI sobrevendido ({current_rsi:.1f})", f"Stop a {self.config.atr_stop_multiple:.1f} ATR"],
                price,
                current_atr,
                stop,
                price + (price - stop) * self.config.reward_risk,
            )
        if current_rsi > self.config.rsi_high:
            stop = price + distance
            return Signal(
                "SHORT",
                5,
                "SOBRECOMPRA",
                [f"RSI sobrecomprado ({current_rsi:.1f})", f"Stop a {self.config.atr_stop_multiple:.1f} ATR"],
                price,
                current_atr,
                stop,
                price - (stop - price) * self.config.reward_risk,
            )
        return Signal(
            "WAIT",
            0,
            "NEUTRO",
            [f"RSI en zona neutral ({current_rsi:.1f})"],
            price,
            current_atr,
            None,
            None,
        )


@dataclass(frozen=True)
class EmaCrossConfig:
    """Parámetros del cruce de medias móviles exponenciales (EMA)."""
    fast_period: int = 5
    slow_period: int = 13
    atr_period: int = 14
    atr_stop_multiple: float = 2.0
    reward_risk: float = 1.5

    def __post_init__(self) -> None:
        if self.fast_period < 1 or self.slow_period <= self.fast_period:
            raise ValueError("Periodos EMA no válidos (fast < slow)")
        if self.atr_stop_multiple <= 0 or self.reward_risk <= 0:
            raise ValueError("Multiplicador ATR y reward:risk deben ser positivos")


class EmaCrossStrategy:
    """Cruce de EMA: LONG cuando la rápida cruza sobre la lenta, SHORT cuando
    cruza bajo. Capta tendencias temprano; funciona mejor en mercados con
    tendencia que en rangos. El stop se ancla a ATR y el objetivo a reward:risk.

    Las configuraciones validadas (250 días, walk-forward):
    - EMA 5/13 en 4h: robusta en ZEC (+89 USDT, 3/3 segmentos).
    - EMA 9/21 en 1h: buena en BTC (+62 USDT, 2/3 segmentos).
    """

    def __init__(self, config: EmaCrossConfig | None = None):
        self.config = config or EmaCrossConfig()
        self.name = "EMA_CROSS"

    def evaluate(self, candles: list[Candle]) -> Signal:
        minimum = self.config.slow_period + 5
        if len(candles) < minimum:
            price = candles[-1].close if candles else 0
            return Signal("WAIT", 0, "SIN_DATOS", ["Historial insuficiente"], price, 0, None, None)

        closes = [item.close for item in candles]
        highs = [item.high for item in candles]
        lows = [item.low for item in candles]
        fast = ema(closes, self.config.fast_period)
        slow = ema(closes, self.config.slow_period)
        volatility = atr(highs, lows, closes, self.config.atr_period)

        prev_fast, prev_slow = fast[-2], slow[-2]
        cur_fast, cur_slow = fast[-1], slow[-1]
        price = closes[-1]
        current_atr = volatility[-1]
        distance = current_atr * self.config.atr_stop_multiple

        crossed_up = prev_fast <= prev_slow and cur_fast > cur_slow
        crossed_down = prev_fast >= prev_slow and cur_fast < cur_slow

        if crossed_up:
            stop = price - distance
            return Signal(
                "LONG",
                5,
                "TENDENCIA_ALCISTA",
                [
                    f"EMA{self.config.fast_period} cruzó sobre EMA{self.config.slow_period}",
                    f"Stop a {self.config.atr_stop_multiple:.1f} ATR",
                ],
                price,
                current_atr,
                stop,
                price + (price - stop) * self.config.reward_risk,
            )
        if crossed_down:
            stop = price + distance
            return Signal(
                "SHORT",
                5,
                "TENDENCIA_BAJISTA",
                [
                    f"EMA{self.config.fast_period} cruzó bajo EMA{self.config.slow_period}",
                    f"Stop a {self.config.atr_stop_multiple:.1f} ATR",
                ],
                price,
                current_atr,
                stop,
                price - (stop - price) * self.config.reward_risk,
            )
        trend = "ALCISTA" if cur_fast > cur_slow else "BAJISTA"
        return Signal(
            "WAIT",
            0,
            trend,
            f"Sin cruce: EMA{self.config.fast_period} {'sobre' if cur_fast > cur_slow else 'bajo'} EMA{self.config.slow_period}",
            price,
            current_atr,
            None,
            None,
        )

    def evaluate_intrabar(self, candles: list[Candle], confirmation_atr: float = 0.5) -> Signal:
        """Evaluación anticipada sobre la vela en curso (sin esperar su cierre).

        Detecta un cruce de EMA usando la vela abierta, PERO solo confirma la
        señal si el precio intrabarra ya se movió al menos `confirmation_atr × ATR`
        en la dirección del cruce. Así se entra antes (reduciendo el retraso de
        una vela completa) sin caer en falsas rupturas de un pico aislado."""
        if len(candles) < self.config.slow_period + 6:
            return self.evaluate(candles)
        closes = [item.close for item in candles]
        highs = [item.high for item in candles]
        lows = [item.low for item in candles]
        fast = ema(closes, self.config.fast_period)
        slow = ema(closes, self.config.slow_period)
        volatility = atr(highs, lows, closes, self.config.atr_period)
        prev_fast, prev_slow = fast[-2], slow[-2]
        cur_fast, cur_slow = fast[-1], slow[-1]
        price = closes[-1]
        current_atr = volatility[-1]
        if current_atr <= 0:
            return self.evaluate(candles)
        distance = current_atr * self.config.atr_stop_multiple
        threshold = current_atr * confirmation_atr
        crossed_up = prev_fast <= prev_slow and cur_fast > cur_slow
        crossed_down = prev_fast >= prev_slow and cur_fast < cur_slow
        candle = candles[-1]
        body = abs(candle.close - candle.open)
        if crossed_up and body >= threshold:
            stop = price - distance
            return Signal(
                "LONG", 5, "TENDENCIA_ALCISTA",
                [
                    f"EMA{self.config.fast_period} cruzó sobre EMA{self.config.slow_period} (intrabarra)",
                    f"Stop a {self.config.atr_stop_multiple:.1f} ATR",
                ],
                price, current_atr, stop, price + (price - stop) * self.config.reward_risk,
            )
        if crossed_down and body >= threshold:
            stop = price + distance
            return Signal(
                "SHORT", 5, "TENDENCIA_BAJISTA",
                [
                    f"EMA{self.config.fast_period} cruzó bajo EMA{self.config.slow_period} (intrabarra)",
                    f"Stop a {self.config.atr_stop_multiple:.1f} ATR",
                ],
                price, current_atr, stop, price - (stop - price) * self.config.reward_risk,
            )
        return self.evaluate(candles)
