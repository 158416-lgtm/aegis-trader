from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class Candle:
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time: int


@dataclass(frozen=True)
class Signal:
    action: str
    score: int
    regime: str
    reasons: list[str]
    price: float
    atr: float
    stop: float | None
    target: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Position:
    side: str
    entry: float
    quantity: float
    stop: float
    target: float
    opened_at: int
    risk_usdt: float
    symbol: str = "UNKNOWN"
    interval: str = "UNKNOWN"
    entry_context: dict[str, Any] | None = None
    trailing_extreme: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Position":
        allowed = {field.name for field in cls.__dataclass_fields__.values()}
        return cls(**{key: value for key, value in payload.items() if key in allowed})
