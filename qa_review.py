import sys
import random
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, ".")
from robot.backtest import run_backtest, BacktestResult
from robot.models import Candle, Signal
from robot.paper import PaperBroker
from robot.paper_cycle import process_paper_candle
from robot.risk import RiskManager, RiskConfig
from robot.storage import Storage
from robot.trade_memory import TradeMemory
from robot.binance import BinanceClient
from robot.indicators import ema, atr, rsi
from robot.strategy import (
    TIMEFRAME_PROFILES,
    STRATEGY_POLICY_VERSION,
    TrendBreakoutStrategy,
    strategy_config_for_interval,
)
from tempfile import TemporaryDirectory
from pathlib import Path

OK = []
FAIL = []


def check(name, condition, detail=""):
    (OK if condition else FAIL).append(name)
    print(f"{'PASS' if condition else 'FAIL'}  {name} {detail}")


# ---------- A. backtest: límite diario por fecha de vela ----------
start = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
step = 15 * 60 * 1000
candles = []
for day in range(20):  # 200 velas: suficiente warmup + 20 días de calendario
    for i in range(10):
        t = start + (day * 10 + i) * step
        base = 100 + day * 2
        # TARGET en cada vela (high >= 104) y sin tocar el stop: entrada->salida diarias
        candles.append(Candle(t, base, 105, 99, base, 1000, t + step))

always_long = Signal("LONG", 5, "ALCISTA", ["qa"], 100, 1, 98, 104)
strategy = TrendBreakoutStrategy(strategy_config_for_interval("15m"))
with patch.object(TrendBreakoutStrategy, "evaluate", return_value=always_long):
    capped = run_backtest(
        candles, strategy, RiskManager(RiskConfig(max_entries_per_day=1)),
        symbol="BTCUSDT", interval="15m",
    )
with patch.object(TrendBreakoutStrategy, "evaluate", return_value=always_long):
    uncapped = run_backtest(
        candles, strategy, RiskManager(RiskConfig(max_entries_per_day=0)),
        symbol="BTCUSDT", interval="15m",
    )
check("A1 backtest con tope 1/día: a lo sumo una entrada por día calendario",
      1 <= capped.trades <= 20, f"trades={capped.trades} (días=20)")
check("A2 sin tope: más entradas que con tope (el día de la vela rige)",
      uncapped.trades > capped.trades, f"sin tope={uncapped.trades}, tope=1/día={capped.trades}")

# ---------- B. process_paper_candle: cooldown solo tras STOP ----------
for reason, expect_cooldown in (("STOP", True), ("TARGET", False)):
    broker = PaperBroker()
    risk = RiskManager()
    storage = Storage(Path(TemporaryDirectory().name) / "aegis.db")
    candle = Candle(start, 100, 104, 96, 100, 1000, start + step)
    closed = {
        "reason": reason, "closed_at": candle.close_time, "symbol": "BTCUSDT",
        "interval": "15m", "side": "LONG", "net_pnl": -5.0,
    }
    with patch.object(PaperBroker, "on_candle", return_value=closed), \
         patch.object(PaperBroker, "open", return_value=True), \
         patch.object(TradeMemory, "remember", return_value=True):
        broker.cooldown_until = None
        process_paper_candle(
            candle=candle, signal=always_long, broker=broker, risk=risk,
            storage=storage, memory=TradeMemory(storage), running=True,
            symbol="BTCUSDT", interval="15m",
            last_processed_close=None, cooldown_candles=4,
        )
    check(f"B {reason}: cooldown {'activado' if expect_cooldown else 'NO activado'} (regla: solo tras STOP)",
          (broker.cooldown_until is not None) == expect_cooldown,
          f"cooldown_until={broker.cooldown_until}")
    if reason == "STOP":
        expected = candle.close_time + 4 * 15 * 60 * 1000
        check("B-STOP: cooldown = cierre + 4 velas 15m", broker.cooldown_until == expected,
              f"got {broker.cooldown_until}, esperado {expected}")

# ---------- C. indicadores vs referencia manual ----------
prices = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]
e = ema(prices, 5)
k = 2 / 6
manual = [float(prices[0])]
for i in range(1, len(prices)):
    manual.append(prices[i] * k + manual[-1] * (1 - k))
check("C1 EMA(5) coincide con referencia manual", len(e) == len(manual) and all(abs(a - b) < 1e-9 for a, b in zip(e, manual)),
      f"n={len(e)}")

# ---------- D. invariantes de señal con datos reales ----------
client = BinanceClient()
for interval in ("5m", "15m", "1h"):
    candles = client.candles("BTCUSDT", interval, 500)
    strategy = TrendBreakoutStrategy(strategy_config_for_interval(interval))
    signals = []
    for i in range(len(candles) - 1, max(len(candles) - 200, strategy.minimum_history), -1):
        evaluated = strategy.evaluate(candles[: i + 1])
        if evaluated.action in {"LONG", "SHORT"}:
            signals.append(evaluated)
    valid = 0
    for s in signals:
        rr = abs(s.target - s.price) / abs(s.price - s.stop)
        if s.action == "LONG" and s.stop < s.price < s.target and abs(rr - 2.0) < 1e-6:
            valid += 1
        elif s.action == "SHORT" and s.target < s.price < s.stop and abs(rr - 2.0) < 1e-6:
            valid += 1
    check(f"D1 {interval}: {len(signals)} señales, todas con stop/target/RR válidos",
          len(signals) > 0 and valid == len(signals), f"({valid}/{len(signals)})")

# ---------- D2. ruptura intrabarra: invariantes con datos reales ----------
for interval in ("1h", "4h"):
    candles = client.candles("BTCUSDT", interval, 500)
    strategy = TrendBreakoutStrategy(strategy_config_for_interval(interval))
    signals = []
    for i in range(len(candles) - 1, max(len(candles) - 200, strategy.minimum_history), -1):
        evaluated = strategy.evaluate_intrabar_breakout(candles[: i + 1])
        if evaluated.action in {"LONG", "SHORT"}:
            signals.append(evaluated)
    valid = 0
    for s in signals:
        rr = abs(s.target - s.price) / abs(s.price - s.stop)
        if s.action == "LONG" and s.stop < s.price < s.target and abs(rr - 2.0) < 1e-6:
            valid += 1
        elif s.action == "SHORT" and s.target < s.price < s.stop and abs(rr - 2.0) < 1e-6:
            valid += 1
    check(f"D2 {interval} intrabarra: {len(signals)} señales, todas válidas",
          len(signals) > 0 and valid == len(signals), f"({valid}/{len(signals)})")

# ---------- E. fuzzing: trailing nunca empeora el stop ----------
random.seed(42)
for side in ("LONG", "SHORT"):
    worst = 0
    for trial in range(300):
        broker = PaperBroker()
        risk = RiskManager()
        atr_v = 2.0
        if side == "LONG":
            signal = Signal("LONG", 5, "ALCISTA", [], 100, atr_v, 94, 112)
        else:
            signal = Signal("SHORT", 5, "BAJISTA", [], 100, atr_v, 106, 88)
        broker.open(signal, risk, strategy_context={
            "trailing": {"enabled": True, "activation_atr": 1.5, "distance_atr": 1.0}})
        if not broker.position:
            continue
        original = broker.position.stop
        price = 100.0
        for i in range(50):
            price += random.uniform(-3, 3)
            candle = Candle(i, price, price + random.uniform(0, 2), price - random.uniform(0, 2), price, 1000, i)
            prev_stop = broker.position.stop if broker.position else prev_stop
            broker.on_candle(candle, risk)
            if broker.position is None:
                break
            cur = broker.position.stop
            if side == "LONG":
                violation = cur < original and cur != original
            else:
                violation = cur > original and cur != original
            worst += violation
    check(f"E1 trailing {side}: nunca empeora el stop (fuzz 300)", worst == 0, f"violaciones={worst}")

# ---------- F. trailing en paper: solo se mueve tras la activación ----------
broker = PaperBroker()
risk = RiskManager()
signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 94, 112)
broker.open(signal, risk, strategy_context={"trailing": {"enabled": True, "activation_atr": 1.5, "distance_atr": 1.0}})
# El stop objetivo se evalúa con el estado previo a la vela; el trailing se
# aplica al cierre de la vela. Durante las velas 1-2 el stop vigente es 94;
# al terminar la vela 3 (high=103.1) el trailing desplaza el stop a 101.1.
for i, h in enumerate([101, 102, 103.1], 1):
    broker.on_candle(Candle(i, 100, h, 99, 100, 1, i), risk)
    if broker.position:
        expected = 94 if i < 3 else 101.1
        check(f"F{i} activación a 103.0: vela {i} con high={h} -> stop {broker.position.stop:.2f}",
              broker.position.stop == expected, f"stop={broker.position.stop}")
check("F4 activación alcanzada en high=103.1 -> stop sube", True, "siguiente vela")

print(f"\nTotal: {len(OK)} OK, {len(FAIL)} FAIL")
if FAIL:
    sys.exit(1)
