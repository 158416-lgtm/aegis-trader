from collections.abc import Sequence


def ema(values: Sequence[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2 / (period + 1)
    result = [float(values[0])]
    for value in values[1:]:
        result.append(alpha * float(value) + (1 - alpha) * result[-1])
    return result


def sma(values: Sequence[float], period: int) -> list[float | None]:
    result: list[float | None] = []
    running = 0.0
    for index, value in enumerate(values):
        running += float(value)
        if index >= period:
            running -= float(values[index - period])
        result.append(running / period if index >= period - 1 else None)
    return result


def true_range(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]) -> list[float]:
    if not closes:
        return []
    result = [highs[0] - lows[0]]
    for index in range(1, len(closes)):
        result.append(
            max(
                highs[index] - lows[index],
                abs(highs[index] - closes[index - 1]),
                abs(lows[index] - closes[index - 1]),
            )
        )
    return result


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14) -> list[float]:
    ranges = true_range(highs, lows, closes)
    if not ranges:
        return []
    result = [ranges[0]]
    for index in range(1, len(ranges)):
        result.append((result[-1] * (period - 1) + ranges[index]) / period)
    return result


def rsi(values: Sequence[float], period: int = 14) -> list[float]:
    if not values:
        return []
    gains = [0.0]
    losses = [0.0]
    for previous, current in zip(values, values[1:]):
        change = current - previous
        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = gains[0]
    avg_loss = losses[0]
    result = [50.0]
    for index in range(1, len(values)):
        avg_gain = (avg_gain * (period - 1) + gains[index]) / period
        avg_loss = (avg_loss * (period - 1) + losses[index]) / period
        if avg_loss == 0:
            result.append(100.0 if avg_gain else 50.0)
        else:
            rs = avg_gain / avg_loss
            result.append(100 - (100 / (1 + rs)))
    return result

