import sys
import importlib.util
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from pathlib import Path

sys.path.insert(0, ".")
spec = importlib.util.spec_from_file_location("test_robot", "tests/test_robot.py")
tmod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tmod)
FakeTestnetClient = tmod.FakeTestnetClient

from robot.models import Candle, Signal
from robot.paper import PaperBroker
from robot.risk import RiskManager, RiskConfig
from robot.storage import Storage
from robot.testnet_execution import ExecutionBlocked, TestnetExecutionEngine

OK = []
FAIL = []


def check(name, condition, detail=""):
    (OK if condition else FAIL).append(name)
    print(f"{'PASS' if condition else 'FAIL'}  {name} {detail}")


KEEP_DIRS = []


def make_engine():
    directory = TemporaryDirectory()
    KEEP_DIRS.append(directory)
    storage = Storage(Path(directory.name) / "aegis.db")
    storage.set_setting("symbol", "BTCUSDT")
    client = FakeTestnetClient()
    engine = TestnetExecutionEngine(client, RiskManager(), storage, enabled=True)
    return engine, client


# ---------- 1. cooldown solo con STOP real; cierre ambiguo/manual NO enfría ----------
engine, client = make_engine()
engine.arm("ARMAR TESTNET")
signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
context = {"cooldown_after_stop": 3, "interval": "15m", "trailing": {"enabled": False}}
intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), strategy_context=context)
engine.reconcile()  # captura el stop en el libro previo
client.position_rows = []
client.algos = []  # ambas protecciones desaparecieron (cierre manual/ambiguo)
engine.reconcile()
check("1 cierre ambiguo (no-STOP) NO activa cooldown", engine._symbol_cooldown("BTCUSDT") == 0,
      f"cooldown={engine._symbol_cooldown('BTCUSDT')}")

# ---------- 1b. STOP real sí activa cooldown (y solo en ese símbolo) ----------
intent = engine.execute_signal(signal, 1000, 123457, engine.execution_ticket(), strategy_context=context)
engine.reconcile()
client.position_rows = []
client.cancel_algo_order("BTCUSDT", intent["stop_client_id"])
engine.reconcile()
check("1b stop real activa cooldown en BTC", engine._symbol_cooldown("BTCUSDT") > 0,
      f"cooldown={engine._symbol_cooldown('BTCUSDT')}")
check("1c cooldown NO bloquea a otros símbolos", engine._symbol_cooldown("PAXGUSDT") == 0,
      f"cooldown={engine._symbol_cooldown('PAXGUSDT')}")

# ---------- 2. cooldown por símbolo bloquea la misma ejecución en ese símbolo ----------
engine, client = make_engine()
engine.arm("ARMAR TESTNET")
intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), strategy_context=context)
engine.reconcile()
# la posición se cerró por STOP sin que el motor lo supiera todavía
client.position_rows = []
client.cancel_algo_order("BTCUSDT", intent["stop_client_id"])
orders_before = len(client.orders)
try:
    engine.execute_signal(signal, 1000, 123457, engine.execution_ticket(), strategy_context=context)
    check("2a cooldown pre-ejecución bloquea la entrada", False, "no lanzó bloqueo")
except ExecutionBlocked:
    check("2a cooldown pre-ejecución bloquea la entrada", True)
check("2b sin orden colocada", len(client.orders) == orders_before)
check("2c cooldown activo tras el reconcile pre-ejecución", engine._symbol_cooldown("BTCUSDT") > 0,
      f"cooldown={engine._symbol_cooldown('BTCUSDT')}")

# ---------- 3. cooldown TARGET NO bloquea (regresión del selectivo) ----------
engine, client = make_engine()
engine.arm("ARMAR TESTNET")
intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), strategy_context=context)
engine.reconcile()
client.position_rows = []
client.cancel_algo_order("BTCUSDT", intent["target_client_id"])
engine.reconcile()
check("3 salida por TARGET no activa cooldown", engine._symbol_cooldown("BTCUSDT") == 0,
      f"cooldown={engine._symbol_cooldown('BTCUSDT')}")

# ---------- 4. reconcile-pre-ejecución desarma si la posición remota no está protegida ----------
engine, client = make_engine()
engine.arm("ARMAR TESTNET")
client.position_rows = [
    {"symbol": "BTCUSDT", "positionAmt": "10", "entryPrice": "100", "markPrice": "100"}
]
client.algos = []
try:
    engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), strategy_context=context)
    check("4 posición remota sin protección desarma y bloquea", False)
except RuntimeError:
    pass
check("4 posición remota sin protección desarma y bloquea",
      not engine.armed and not engine.ready and not client.orders)

# ---------- 5. gap detection en refresh (app) ----------
import app as app_module
from robot.strategy import StrategyConfig

fake_dir = TemporaryDirectory()
KEEP_DIRS.append(fake_dir)
fake_storage = Storage(Path(fake_dir.name) / "aegis.db")

class GapClient:
    def __init__(self, gap_open):
        self.gap_open = gap_open
        self.base = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        self.step = 15 * 60 * 1000
        self.last = None

    def candles(self, symbol, interval, limit):
        count = 300
        result = []
        open_time = self.base
        for i in range(count):
            if i == 150 and self.gap_open:  # hueco en medio de la serie (caso real)
                open_time += self.step * 3
            result.append(Candle(open_time, 100, 101, 99, 100, 1000, open_time + self.step))
            open_time += self.step
        return result

class DummyStrategy:
    def __init__(self):
        self.config = StrategyConfig()
        self.minimum_history = 1

    def evaluate(self, candles):
        return Signal("WAIT", 0, "SIN_DATOS", [], candles[-1].close, 0, None, None)

    def evaluate_intrabar_breakout(self, candles):
        return Signal("WAIT", 0, "SIN_DATOS", [], candles[-1].close, 0, None, None)

    def evaluate_intrabar(self, candles, confirmation_atr=0.5):
        return Signal("WAIT", 0, "SIN_DATOS", [], candles[-1].close, 0, None, None)

events = []
alerts = []
app_module.storage = fake_storage
app_module.broker = PaperBroker()
app_module.trade_memory = None
app_module.alerts = type("A", (), {"notify": lambda self, ev, p: alerts.append(ev)})()
app_module.active_strategy = lambda interval: DummyStrategy()

def patch_client(client, reset_connected=True):
    app_module.market = {"symbol": "BTCUSDT", "interval": "15m", "version": 0}
    app_module.active_market_client = lambda: client
    if reset_connected:
        app_module.state["connected"] = False
    app_module.state["last_gap_alert"] = None

# primer refresh: contiguo -> conecta sin alerta
patch_client(GapClient(gap_open=False))
app_module.refresh()
check("5a primer refresh contiguo sin alerta",
      not alerts and "CANDLE_GAP_DETECTED" not in [row["type"] for row in app_module.storage.recent_events(50)],
      f"alerts={alerts}")
check("5b state conectado", app_module.state["connected"] is True)

# segundo refresh: hueco -> evento + alerta (mantiene connected=True del anterior)
gap_client = GapClient(gap_open=True)
patch_client(gap_client, reset_connected=False)
gap_client.base = app_module.state.get("last_processed_close_by_symbol", {}).get("BTCUSDT", 0) - 15 * 60 * 1000
before = len(app_module.storage.recent_events(200))
app_module.refresh()
after = len(app_module.storage.recent_events(200))
gap_events = [row for row in app_module.storage.recent_events(200) if row["type"] == "CANDLE_GAP_DETECTED"]
check("5c hueco detectado -> evento CANDLE_GAP_DETECTED", len(gap_events) == 1, f"n={len(gap_events)}")
check("5d hueco detectado -> alerta webhook", "CANDLE_GAP_DETECTED" in alerts)

# tercer refresh con el mismo hueco -> deduplicación
app_module.refresh()
gap_events2 = [row for row in app_module.storage.recent_events(200) if row["type"] == "CANDLE_GAP_DETECTED"]
check("5e dedupe: mismo hueco no repite alerta ni evento", len(gap_events2) == 1,
      f"n={len(gap_events2)}")

# ---------- 6. EXECUTION_BLOCKED alerta y NO detiene la estrategia ----------
blocks = []

class RecentClient(GapClient):
    def __init__(self):
        super().__init__(gap_open=False)
        self.base = int((datetime.now(timezone.utc).timestamp() - 10 * 60) * 1000)

class LongStrategy(DummyStrategy):
    def evaluate(self, candles):
        return Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)

    def evaluate_intrabar_breakout(self, candles):
        return Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)

class BlockingEngine:
    account = {"availableBalance": "1000"}

    def execution_ticket(self):
        return 1
    def execute_signal(self, *args, **kwargs):
        raise ExecutionBlocked("Cooldown tras salida activo hasta X")

recent = RecentClient()
patch_client(recent)
app_module.active_strategy = lambda interval: LongStrategy()
app_module.active_execution_engine = lambda: BlockingEngine()
app_module.testnet_mode = lambda: True
app_module.live_mode = lambda: False
app_module.state["running"] = True
app_module.state["last_processed_close_by_symbol"] = {}
app_module.alerts = type("A", (), {"notify": lambda self, ev, p: blocks.append(ev)})()
app_module.refresh()
check("6a EXECUTION_BLOCKED alertado por webhook",
      "TESTNET_EXECUTION_BLOCKED" in blocks, f"blocks={blocks}")
check("6b estrategia sigue en ejecución tras el bloqueo", app_module.state["running"] is True)
check("6c sin error de ejecución", app_module.state["last_error"] is None)

# ---------- 7. metrics: drawdown considera el equity inicial ----------
broker = PaperBroker()
risk = RiskManager()
broker.equity = 1000.0
broker.start_of_day_equity = 1000.0
signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
broker.open(signal, risk, opened_at=0)
broker.on_candle(Candle(1, 100, 101, 96, 97, 1, 2), risk)  # STOP -> pérdida desde 1000
metrics = broker.metrics()
check("7 metrics: drawdown > 0 con primera operación perdedora",
      metrics["max_drawdown"] > 0, f"dd={metrics['max_drawdown']:.4f}")

print(f"\nTotal: {len(OK)} OK, {len(FAIL)} FAIL")
if FAIL:
    sys.exit(1)
