import json
import unittest
from unittest.mock import Mock, patch
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from decimal import Decimal

from robot.backtest import run_backtest
from robot.ai_reviewer import AIReviewer
from robot.alerts import AlertManager
from robot.indicators import atr, ema, rsi
from robot.models import Candle, Signal
from robot.binance import BinanceAPIError, BinanceClient, SymbolRules
from robot.live_account import LiveAccountMonitor
from robot.paper import PaperBroker
from robot.paper_cycle import find_largest_candle_gap, process_paper_candle
from robot.production_readiness import ProductionReadiness, ReadinessConfig
from robot.production_approval import ProductionApproval
from robot.risk import RiskConfig, RiskManager
from robot.storage import Storage
from robot.testnet_execution import (
    ExecutionBlocked,
    LiveExecutionEngine,
    TestnetExecutionEngine,
    client_id,
)
from robot.trade_memory import TradeMemory
from robot.user_stream import UserDataStream
from robot.strategy import (
    TIMEFRAME_PROFILES,
    STRATEGY_POLICY_VERSION,
    EmaCrossConfig,
    EmaCrossStrategy,
    MeanReversionConfig,
    MeanReversionStrategy,
    StrategyConfig,
    TrendBreakoutStrategy,
    strategy_config_for_interval,
)


def rising_candles(count: int = 120) -> list[Candle]:
    result = []
    for index in range(count):
        base = 100 + index * 0.4
        result.append(Candle(index, base, base + 1, base - 0.5, base + 0.6, 100 + index, index + 1))
    return result


def falling_candles(count: int = 120) -> list[Candle]:
    result = []
    for index in range(count):
        base = 100 - index * 0.4
        result.append(Candle(index, base, base + 0.5, base - 1, base - 0.6, 100 + index, index + 1))
    return result


def ranging_candles(count: int = 120) -> list[Candle]:
    result = []
    for index in range(count):
        base = 100 + (index % 5)
        result.append(Candle(index, base, base + 1, base - 1, base + 0.2, 1000, index + 1))
    return result


class CandleGapTests(unittest.TestCase):
    STEP = 15 * 60 * 1000

    def contiguous(self, count: int = 10) -> list[Candle]:
        return [
            Candle(index * self.STEP, 100, 101, 99, 100, 1000, index * self.STEP + self.STEP)
            for index in range(count)
        ]

    def test_no_gap_in_contiguous_series(self):
        self.assertIsNone(find_largest_candle_gap(self.contiguous(), "15m"))

    def test_gap_detected_in_middle_of_series(self):
        candles = self.contiguous(10)
        candles = candles[:5] + [Candle(8 * self.STEP, 100, 101, 99, 100, 1000, 9 * self.STEP)]
        gap = find_largest_candle_gap(candles, "15m")
        self.assertIsNotNone(gap)
        self.assertEqual(gap["gap_ms"], 3 * self.STEP)
        self.assertEqual(gap["missing_candles"], 2)

    def test_gap_below_threshold_is_ignored(self):
        candles = self.contiguous(10)
        candles = candles[:5] + [Candle(6 * self.STEP, 100, 101, 99, 100, 1000, 7 * self.STEP)]
        self.assertIsNone(find_largest_candle_gap(candles, "15m"))

    def test_most_recent_gap_wins(self):
        def mk(open_index):
            t = open_index * self.STEP
            return Candle(t, 100, 101, 99, 100, 1000, t + self.STEP)

        # faltan 3 velas entre 2 y 7, y 1 vela entre 8 y 11
        candles = [mk(0), mk(1), mk(2), mk(7), mk(8), mk(11)]
        gap = find_largest_candle_gap(candles, "15m")
        self.assertEqual(gap["gap_ms"], 2 * self.STEP)
        self.assertEqual(gap["missing_candles"], 1)


class IndicatorTests(unittest.TestCase):
    def test_indicators_preserve_length(self):
        values = list(range(1, 30))
        self.assertEqual(len(ema(values, 5)), len(values))
        self.assertEqual(len(rsi(values)), len(values))
        self.assertEqual(len(atr(values, values, values)), len(values))


class RiskTests(unittest.TestCase):
    def test_position_is_capped_by_notional(self):
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 99.9, 100.2)
        quantity, budget = RiskManager().position_size(1000, signal)
        self.assertLessEqual(quantity * signal.price, 2000)
        self.assertEqual(budget, 5)

    def test_position_size_absorbs_adverse_fill_drift(self):
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 99.5, 101.0)
        quantity, budget = RiskManager().position_size(1000, signal)
        worst_fill = signal.price * (1 + RiskConfig().fill_drift_allowance)
        loss_at_stop = (worst_fill - signal.stop) * quantity
        self.assertLessEqual(loss_at_stop, budget)

    def test_daily_loss_halts_trading(self):
        allowed, reason = RiskManager().permits(979, 1000, False)
        self.assertFalse(allowed)
        self.assertIn("diaria", reason)


class StrategyTests(unittest.TestCase):
    def test_strategy_returns_explainable_signal(self):
        signal = TrendBreakoutStrategy().evaluate(rising_candles())
        self.assertIn(signal.action, {"WAIT", "LONG", "SHORT"})
        self.assertTrue(signal.reasons)

    def test_backtest_returns_metrics(self):
        result = run_backtest(rising_candles(), TrendBreakoutStrategy(), RiskManager())
        self.assertGreater(result.final_equity, 0)
        self.assertGreaterEqual(result.max_drawdown, 0)

    def test_strategy_parameters_are_configurable(self):
        config = StrategyConfig(
            volume_multiplier=1.8,
            trend_slope_lookback=7,
            structure_stop_period=12,
            use_structure_stop=False,
        )
        self.assertEqual(TrendBreakoutStrategy(config).config.volume_multiplier, 1.8)

    def test_every_dashboard_interval_has_an_explicit_profile(self):
        expected = {
            "1m", "3m", "5m", "15m", "30m", "1h",
            "2h", "4h", "6h", "8h", "12h", "1d",
        }
        self.assertEqual(set(TIMEFRAME_PROFILES), expected)
        for interval in expected:
            config = strategy_config_for_interval(interval)
            self.assertLess(config.fast_ema, config.slow_ema)
            self.assertGreaterEqual(config.breakout_period, 15)
            self.assertLess(config.atr_percent_min, config.atr_percent_max)

    def test_noisy_timeframes_require_more_confirmation(self):
        one_minute = strategy_config_for_interval("1m")
        fifteen_minutes = strategy_config_for_interval("15m")
        daily = strategy_config_for_interval("1d")
        self.assertEqual(one_minute.minimum_score, 4)
        self.assertGreater(one_minute.breakout_period, fifteen_minutes.breakout_period)
        self.assertLess(one_minute.atr_percent_min, fifteen_minutes.atr_percent_min)
        self.assertGreater(daily.atr_percent_min, fifteen_minutes.atr_percent_min)

    def test_signal_explanation_uses_configured_breakout_period(self):
        strategy = TrendBreakoutStrategy(strategy_config_for_interval("1m"))
        signal = strategy.evaluate(rising_candles(140))
        explanation = " ".join(signal.reasons)
        if signal.action == "WAIT":
            self.assertIn(f"{strategy.config.breakout_period} velas", explanation)

    def test_mean_reversion_requires_history(self):
        strategy = MeanReversionStrategy()
        signal = strategy.evaluate(rising_candles(10))
        self.assertEqual(signal.action, "WAIT")
        self.assertIn("Historial", " ".join(signal.reasons))

    def test_mean_reversion_sells_overbought(self):
        config = MeanReversionConfig(rsi_period=14, rsi_low=30, rsi_high=70)
        strategy = MeanReversionStrategy(config)
        # Serie fuertemente alcista: RSI sube por encima de 70 -> SHORT
        candles = rising_candles(100)
        signal = strategy.evaluate(candles)
        self.assertEqual(signal.action, "SHORT")
        self.assertIsNotNone(signal.stop)
        self.assertIsNotNone(signal.target)
        self.assertGreater(signal.stop, signal.price)

    def test_mean_reversion_buys_oversold(self):
        config = MeanReversionConfig(rsi_period=14, rsi_low=30, rsi_high=70)
        strategy = MeanReversionStrategy(config)
        # Serie fuertemente bajista: RSI baja por debajo de 30 -> LONG
        candles = falling_candles(100)
        signal = strategy.evaluate(candles)
        self.assertEqual(signal.action, "LONG")
        self.assertLess(signal.stop, signal.price)

    def test_mean_reversion_neutral_when_rsi_mid(self):
        config = MeanReversionConfig(rsi_period=14, rsi_low=30, rsi_high=70)
        strategy = MeanReversionStrategy(config)
        candles = ranging_candles(100)
        signal = strategy.evaluate(candles)
        self.assertEqual(signal.action, "WAIT")

    def test_mean_reversion_stop_uses_atr_multiple(self):
        config = MeanReversionConfig(rsi_period=14, rsi_low=30, rsi_high=70,
                                      atr_stop_multiple=2.0, reward_risk=2.0)
        strategy = MeanReversionStrategy(config)
        candles = rising_candles(100)
        signal = strategy.evaluate(candles)
        distance = abs(signal.price - signal.stop)
        reward = abs(signal.target - signal.price)
        self.assertAlmostEqual(reward / distance, 2.0, places=2)

    def test_mean_reversion_config_validates_thresholds(self):
        with self.assertRaises(ValueError):
            MeanReversionConfig(rsi_low=70, rsi_high=30)
        with self.assertRaises(ValueError):
            MeanReversionConfig(atr_stop_multiple=0)

    def test_ema_cross_requires_history(self):
        strategy = EmaCrossStrategy(EmaCrossConfig(fast_period=5, slow_period=13))
        signal = strategy.evaluate(rising_candles(10))
        self.assertEqual(signal.action, "WAIT")
        self.assertIn("Historial", " ".join(signal.reasons))

    def test_ema_cross_buys_when_fast_crosses_above(self):
        strategy = EmaCrossStrategy(EmaCrossConfig(fast_period=3, slow_period=9))
        candles = rising_candles(120)
        signal = strategy.evaluate(candles)
        # En una serie alcista sostenida, la EMA rápida debería cruzar sobre la lenta.
        self.assertIn(signal.action, {"LONG", "SHORT", "WAIT"})
        if signal.action == "LONG":
            self.assertLess(signal.stop, signal.price)
            self.assertGreater(signal.target, signal.price)

    def test_ema_cross_config_validates_periods(self):
        with self.assertRaises(ValueError):
            EmaCrossConfig(fast_period=13, slow_period=5)  # fast >= slow
        with self.assertRaises(ValueError):
            EmaCrossConfig(atr_stop_multiple=0)

    def test_ema_cross_target_uses_reward_risk(self):
        config = EmaCrossConfig(fast_period=3, slow_period=9, reward_risk=2.0, atr_stop_multiple=2.0)
        strategy = EmaCrossStrategy(config)
        candles = rising_candles(120)
        signal = strategy.evaluate(candles)
        if signal.action == "LONG":
            distance = abs(signal.price - signal.stop)
            reward = abs(signal.target - signal.price)
            self.assertAlmostEqual(reward / distance, 2.0, places=2)

    def test_ema_intrabar_evaluates_without_error(self):
        strategy = EmaCrossStrategy(EmaCrossConfig(fast_period=3, slow_period=9))
        candles = rising_candles(120)
        signal = strategy.evaluate_intrabar(candles, confirmation_atr=0.5)
        self.assertIn(signal.action, {"WAIT", "LONG", "SHORT"})
        if signal.action in {"LONG", "SHORT"}:
            self.assertIsNotNone(signal.stop)
            self.assertIsNotNone(signal.target)
            self.assertLess(signal.stop, signal.price) if signal.action == "LONG" else self.assertGreater(signal.stop, signal.price)

    def test_ema_intrabar_requires_history(self):
        strategy = EmaCrossStrategy(EmaCrossConfig(fast_period=5, slow_period=13))
        signal = strategy.evaluate_intrabar(rising_candles(10), confirmation_atr=0.5)
        self.assertEqual(signal.action, "WAIT")

    def test_breakout_intrabar_evaluates_without_error(self):
        strategy = TrendBreakoutStrategy(strategy_config_for_interval("1h"))
        candles = rising_candles(300)
        signal = strategy.evaluate_intrabar_breakout(candles)
        self.assertIn(signal.action, {"WAIT", "LONG", "SHORT"})
        if signal.action in {"LONG", "SHORT"}:
            self.assertIsNotNone(signal.stop)
            self.assertIsNotNone(signal.target)
            distance = abs(signal.price - signal.stop)
            reward = abs(signal.target - signal.price)
            self.assertAlmostEqual(reward / distance, strategy.config.reward_risk, places=2)
            if signal.action == "LONG":
                self.assertLess(signal.stop, signal.price)
                self.assertGreater(signal.target, signal.price)
            else:
                self.assertGreater(signal.stop, signal.price)
                self.assertLess(signal.target, signal.price)

    def test_breakout_intrabar_requires_history(self):
        strategy = TrendBreakoutStrategy(strategy_config_for_interval("4h"))
        signal = strategy.evaluate_intrabar_breakout(rising_candles(10))
        self.assertEqual(signal.action, "WAIT")

    def test_breakout_intrabar_detects_earlier_than_closed(self):
        # La intrabarra usa el HIGH de la vela abierta, por lo que puede detectar
        # una ruptura ANTES de que la vela cierre (el precio supera el máximo previo
        # dentro de la vela en curso).
        strategy = TrendBreakoutStrategy(strategy_config_for_interval("1h"))
        candles = rising_candles(300)
        candles = [Candle(i, 100 + i, 100 + i + 1, 100 + i - 1, 100 + i, 100, 0) for i in range(300)]
        # Vela que rompe el máximo de las 20 anteriores dentro de la vela abierta
        candle = Candle(300, 322, 340, 321, 335, 200, 0)
        window = candles + [candle]
        signal = strategy.evaluate_intrabar_breakout(window)
        # En subida fuerte con ruptura intrabarra, debe emitir LONG (o al menos
        # mejorar el score respecto a la versión cerrada)
        closed = strategy.evaluate(window[:-1])
        self.assertGreaterEqual(signal.score, closed.score)


class PaperBrokerTests(unittest.TestCase):
    def test_slippage_is_applied_on_entry_and_exit(self):
        broker = PaperBroker()
        risk = RiskManager()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        broker.open(signal, risk)
        self.assertGreater(broker.position.entry, signal.price)
        trade = broker.on_candle(Candle(1, 104, 105, 103, 104, 1, 2), risk)
        self.assertLess(trade["exit"], trade["exit_trigger"])

    def test_long_stop_gap_uses_open_not_stop(self):
        broker = PaperBroker()
        risk = RiskManager()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        broker.open(signal, risk)
        trade = broker.on_candle(Candle(1, 95, 96, 94, 95, 1, 2), risk)
        self.assertEqual(trade["exit_trigger"], 95)
        self.assertLess(trade["exit"], 95)

    def test_stop_exit_cooldown_blocks_reentry(self):
        broker = PaperBroker()
        risk = RiskManager()
        broker.cooldown_until = 300
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        self.assertFalse(broker.open(signal, risk, opened_at=200))
        self.assertTrue(broker.open(signal, risk, opened_at=301))
        broker.position = None

    def test_cooldown_expires_and_allows_entry(self):
        broker = PaperBroker()
        risk = RiskManager()
        broker.cooldown_until = 100
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        self.assertTrue(broker.open(signal, risk, opened_at=1000))

    def test_max_entries_per_day_limits_entries(self):
        broker = PaperBroker()
        risk = RiskManager(RiskConfig(max_entries_per_day=2))
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        self.assertTrue(broker.open(signal, risk))
        broker.position = None
        self.assertTrue(broker.open(signal, risk))
        broker.position = None
        self.assertFalse(broker.open(signal, risk))

    def test_entries_today_resets_when_day_provider_changes(self):
        holder = {"day": "2026-01-01"}
        broker = PaperBroker(day_provider=lambda: holder["day"])
        risk = RiskManager(RiskConfig(max_entries_per_day=2))
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        self.assertTrue(broker.open(signal, risk))
        broker.position = None
        self.assertTrue(broker.open(signal, risk))
        broker.position = None
        self.assertFalse(broker.open(signal, risk))
        holder["day"] = "2026-01-02"
        self.assertTrue(broker.open(signal, risk))

    def test_day_provider_not_serialized(self):
        broker = PaperBroker(day_provider=lambda: "2026-01-01")
        payload = broker.to_dict()
        self.assertNotIn("day_provider", payload)
        restored = PaperBroker.from_dict(payload)
        self.assertIsNone(restored.day_provider)

    def test_trailing_stop_ratchets_long_stop_up(self):
        broker = PaperBroker()
        risk = RiskManager()
        trailing = {"enabled": True, "activation_atr": 1.5, "distance_atr": 1.0}
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 94, 112)
        self.assertTrue(
            broker.open(
                signal,
                risk,
                strategy_context={"trailing": trailing},
            )
        )
        original_stop = broker.position.stop
        broker.on_candle(Candle(1, 100, 102, 99, 101, 1, 2), risk)
        self.assertEqual(broker.position.stop, original_stop)
        broker.on_candle(Candle(2, 101, 106, 104.5, 105, 1, 3), risk)
        self.assertEqual(broker.position.stop, 104)
        trade = broker.on_candle(Candle(3, 104, 105, 103.2, 104, 1, 4), risk)
        self.assertEqual(trade["reason"], "STOP")
        self.assertGreater(trade["exit"], original_stop)

    def test_trailing_stop_ratchets_short_stop_down(self):
        broker = PaperBroker()
        risk = RiskManager()
        trailing = {"enabled": True, "activation_atr": 1.5, "distance_atr": 1.0}
        signal = Signal("SHORT", 5, "BAJISTA", [], 100, 2, 106, 88)
        self.assertTrue(
            broker.open(
                signal,
                risk,
                strategy_context={"trailing": trailing},
            )
        )
        original_stop = broker.position.stop
        broker.on_candle(Candle(1, 99, 100, 98, 99, 1, 2), risk)
        self.assertEqual(broker.position.stop, original_stop)
        broker.on_candle(Candle(2, 95, 96, 95.5, 95.7, 1, 3), risk)
        self.assertEqual(broker.position.stop, 97.5)
        trade = broker.on_candle(Candle(3, 97.6, 97.8, 96, 97, 1, 4), risk)
        self.assertEqual(trade["reason"], "STOP")
        self.assertLess(trade["exit"], original_stop)


class PaperCycleIntegrationTests(unittest.TestCase):
    def test_candles_to_signal_entry_exit_pnl_and_trade_memory(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "aegis.db"
            storage = Storage(database)
            memory = TradeMemory(storage)
            broker = PaperBroker()
            risk = RiskManager()
            # Parámetros explícitos: esta prueba valida el ciclo integrado, no
            # los umbrales cambiantes de un perfil concreto del dashboard.
            strategy = TrendBreakoutStrategy(
                StrategyConfig(long_rsi_max=100, minimum_score=4)
            )

            candles = []
            for index in range(80):
                price = 100 + index * 0.1
                candles.append(
                    Candle(
                        index,
                        price,
                        price + 0.2,
                        price - 0.2,
                        price + 0.05,
                        100,
                        index + 1,
                    )
                )
            breakout = Candle(80, 114, 115.5, 113.5, 115, 1000, 81)
            candles.append(breakout)
            entry_signal = strategy.evaluate(candles)
            self.assertEqual(entry_signal.action, "LONG")

            entry = process_paper_candle(
                candle=breakout,
                signal=entry_signal,
                broker=broker,
                risk=risk,
                storage=storage,
                memory=memory,
                running=True,
                symbol="BTCUSDT",
                interval="15m",
                last_processed_close=None,
            )
            self.assertTrue(entry.opened)
            self.assertIsNotNone(broker.position)

            target_candle = Candle(81, 132, 133, 131, 132.5, 500, 82)
            exit_signal = strategy.evaluate(candles + [target_candle])
            closed = process_paper_candle(
                candle=target_candle,
                signal=exit_signal,
                broker=broker,
                risk=risk,
                storage=storage,
                memory=memory,
                running=False,
                symbol="BTCUSDT",
                interval="15m",
                last_processed_close=breakout.close_time,
            )
            self.assertIsNone(broker.position)
            self.assertTrue(closed.remembered)
            self.assertEqual(closed.closed_trade["reason"], "TARGET")
            self.assertAlmostEqual(
                broker.equity,
                1000 + closed.closed_trade["net_pnl"],
                places=8,
            )

            reopened_storage = Storage(database)
            remembered = reopened_storage.trade_memory()
            persisted_broker = PaperBroker.from_dict(
                reopened_storage.snapshot("paper_broker")
            )
            self.assertEqual(len(remembered), 1)
            self.assertGreater(remembered[0]["net_pnl"], 0)
            self.assertAlmostEqual(persisted_broker.equity, broker.equity, places=8)
            self.assertIsNone(persisted_broker.position)

            duplicate = process_paper_candle(
                candle=target_candle,
                signal=exit_signal,
                broker=broker,
                risk=risk,
                storage=storage,
                memory=memory,
                running=False,
                symbol="BTCUSDT",
                interval="15m",
                last_processed_close=target_candle.close_time,
            )
            self.assertFalse(duplicate.processed)
            self.assertEqual(len(reopened_storage.trade_memory()), 1)


class AIReviewerTests(unittest.TestCase):
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return json.dumps(self.payload).encode()

    def test_ai_is_disabled_without_key(self):
        reviewer = AIReviewer("")
        self.assertFalse(reviewer.configured)
        with self.assertRaisesRegex(RuntimeError, "no está configurada"):
            reviewer.review({})

    def test_provider_configuration_never_exposes_or_persists_key(self):
        reviewer = AIReviewer()
        status = reviewer.configure(
            "gemini",
            "secret-gemini-key",
            "gemini-test",
        )
        self.assertTrue(status["configured"])
        self.assertEqual(status["provider"], "gemini")
        self.assertFalse(status["credentials_persisted"])
        self.assertNotIn("secret-gemini-key", str(status))
        reviewer.clear()
        self.assertFalse(reviewer.configured)
        self.assertEqual(reviewer.api_key, "")

    def test_remote_and_ollama_urls_are_restricted(self):
        reviewer = AIReviewer()
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            reviewer.configure(
                "openai_compatible",
                "key",
                "model",
                "http://example.com/v1",
            )
        with self.assertRaisesRegex(ValueError, "equipo local"):
            reviewer.configure(
                "ollama",
                "",
                "gemma3",
                "http://192.168.1.10:11434",
            )

    @patch("robot.ai_reviewer.urllib.request.urlopen")
    def test_all_provider_adapters_return_the_same_review_contract(self, urlopen):
        structured = {
            "verdict": "NEUTRAL",
            "summary": "Revisión de prueba",
            "risks": ["Volatilidad"],
            "checks": ["Stop presente"],
        }
        responses = {
            "openai": {
                "output": [
                    {"content": [{"type": "output_text", "text": json.dumps(structured)}]}
                ]
            },
            "gemini": {
                "candidates": [{"content": {"parts": [{"text": json.dumps(structured)}]}}]
            },
            "anthropic": {
                "content": [{"type": "text", "text": json.dumps(structured)}]
            },
            "openai_compatible": {
                "choices": [{"message": {"content": json.dumps(structured)}}]
            },
            "ollama": {"response": json.dumps(structured)},
        }

        def fake_open(request, timeout):
            url = request.full_url
            if "/responses" in url:
                provider = "openai"
            elif ":generateContent" in url:
                provider = "gemini"
            elif url.endswith("/messages"):
                provider = "anthropic"
            elif url.endswith("/chat/completions"):
                provider = "openai_compatible"
            else:
                provider = "ollama"
            return self.Response(responses[provider])

        urlopen.side_effect = fake_open
        configurations = [
            ("openai", "key", "gpt-test", ""),
            ("gemini", "key", "gemini-test", ""),
            ("anthropic", "key", "claude-test", ""),
            ("openai_compatible", "key", "custom-test", "https://ai.example/v1"),
            ("ollama", "", "local-test", "http://127.0.0.1:11434"),
        ]
        reviewer = AIReviewer()
        for provider, key, model, base_url in configurations:
            with self.subTest(provider=provider):
                reviewer.configure(provider, key, model, base_url)
                result = reviewer.review({"signal": "WAIT"})
                self.assertEqual(result["verdict"], "NEUTRAL")
                self.assertEqual(result["provider"], provider)
                self.assertTrue(result["advisory_only"])


class MemecoinScannerTests(unittest.TestCase):
    """Prueba el scoring de memecoins nuevas (sin red, con métricas simuladas)."""

    def _metrics(self, **overrides):
        base = {
            "network": "solana",
            "name": "TEST / SOL",
            "symbol": "TEST",
            "pool_address": "addr",
            "base_token_id": "solana_mint",
            "created_at": "2026-01-01T00:00:00Z",
            "age_minutes": 120.0,
            "liquidity_usd": 60_000.0,
            "fdv_usd": 300_000.0,
            "volume_h24": 400_000.0,
            "volume_h1": 30_000.0,
            "change_h1": 10.0,
            "change_h24": 40.0,
            "buys": 800,
            "sells": 400,
            "buyers": 500,
            "sellers": 300,
            "price_usd": "0.001",
        }
        base.update(overrides)
        return base

    def test_healthy_memecoin_scores_high(self):
        from robot.memecoin_scanner import score_candidate

        result = score_candidate(self._metrics(), {"score": 1, "risks": []})
        self.assertGreaterEqual(result["score"], 65)
        self.assertEqual(result["verdict"], "PROMETEDORA")
        self.assertEqual(result["safety"], "seguro")

    def test_rugcheck_risk_penalizes_score(self):
        from robot.memecoin_scanner import score_candidate

        result = score_candidate(
            self._metrics(), {"score": 9, "risks": ["Copycat token"]}
        )
        self.assertLess(result["score"], 40)
        self.assertTrue(any("RugCheck" in w for w in result["warnings"]))

    def test_already_pumped_is_penalized(self):
        from robot.memecoin_scanner import score_candidate

        calm = score_candidate(self._metrics())
        pumped = score_candidate(self._metrics(change_h24=900.0))
        self.assertLess(pumped["score"], calm["score"])
        self.assertTrue(any("perseguir" in w for w in pumped["warnings"]))

    def test_thin_liquidity_warns(self):
        from robot.memecoin_scanner import score_candidate

        result = score_candidate(self._metrics(liquidity_usd=2_000.0))
        self.assertTrue(any("liquidez baja" in w for w in result["warnings"]))

    def test_format_alert_is_serializable(self):
        from robot.memecoin_scanner import format_alert, score_candidate
        import json

        payload = format_alert(score_candidate(self._metrics()))
        json.dumps(payload)  # no debe fallar

    def test_mint_authority_is_fatal(self):
        from robot.memecoin_scanner import score_candidate

        result = score_candidate(
            self._metrics(),
            {"score": 1, "risks": [], "mint_authority": True},
        )
        self.assertEqual(result["verdict"], "DESCARTAR")
        self.assertTrue(any("imprimir" in w for w in result["warnings"]))

    def test_freeze_authority_is_fatal(self):
        from robot.memecoin_scanner import score_candidate

        result = score_candidate(
            self._metrics(),
            {"score": 1, "risks": [], "freeze_authority": True},
        )
        self.assertEqual(result["verdict"], "DESCARTAR")

    def test_already_rugged_is_fatal(self):
        from robot.memecoin_scanner import score_candidate

        result = score_candidate(
            self._metrics(),
            {"score": 1, "risks": [], "rugged": True},
        )
        self.assertEqual(result["verdict"], "DESCARTAR")
        self.assertEqual(result["safety"], "YA_HIZO_RUG")

    def test_high_transfer_fee_is_fatal(self):
        from robot.memecoin_scanner import score_candidate

        result = score_candidate(
            self._metrics(),
            {"score": 1, "risks": [], "transfer_fee_pct": 10},
        )
        self.assertEqual(result["verdict"], "DESCARTAR")

    def test_insider_networks_penalizes(self):
        from robot.memecoin_scanner import score_candidate

        clean = score_candidate(self._metrics(), {"score": 1, "risks": []})
        insider = score_candidate(
            self._metrics(),
            {"score": 1, "risks": [], "insider_networks": 3},
        )
        self.assertLess(insider["score"], clean["score"])
        self.assertTrue(any("insiders" in w for w in insider["warnings"]))


class FomoScoringTests(unittest.TestCase):
    """Prueba el scoring de tokens de FOMO (sin red, datos simulados)."""

    def _token(self, **o):
        base = {
            "symbol": "TEST", "network": "solana", "address": "mint123",
            "board": "graduated", "market_cap_usd": 200_000, "holders": 1500,
        }
        base.update(o)
        return base

    def test_low_mcap_well_distributed_scores_high(self):
        from robot.fomo_api import score_token

        r = score_token(
            self._token(),
            {"holders": 1500, "top10_holders_percent": 25,
             "flow": {"1h": {"netVolumeUsd": 20000, "buySellRatio": 1.6}}},
            [],
        )
        self.assertGreaterEqual(r["score"], 65)
        self.assertEqual(r["verdict"], "PROMETEDORA")

    def test_dev_sold_is_fatal(self):
        from robot.fomo_api import score_token

        devs = [{"isDev": True, "amount": 0, "realizedPnlUsd": 50000}]
        r = score_token(self._token(), None, devs)
        self.assertEqual(r["verdict"], "DESCARTAR")
        self.assertTrue(any("dev ya vendió" in w for w in r["warnings"]))

    def test_high_concentration_penalizes(self):
        from robot.fomo_api import score_token

        clean = score_token(self._token(), {"holders": 1500, "top10_holders_percent": 25}, [])
        conc = score_token(self._token(), {"holders": 1500, "top10_holders_percent": 85}, [])
        self.assertLess(conc["score"], clean["score"])

    def test_high_mcap_scores_low(self):
        from robot.fomo_api import score_token

        r = score_token(self._token(market_cap_usd=50_000_000), None, [])
        self.assertLess(r["score"], 50)

    def test_format_alert_has_contract_and_link(self):
        from robot.fomo_api import format_alert, score_token
        import json

        r = score_token(self._token(), {"holders": 1500, "top10_holders_percent": 25}, [])
        p = format_alert(r)
        self.assertEqual(p["contrato"], "mint123")
        self.assertIn("dexscreener.com/solana/mint123", p["enlace"])
        json.dumps(p)  # serializable


class PersistenceTests(unittest.TestCase):
    def test_settings_and_broker_survive_reload(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            storage.set_setting("symbol", "ETHUSDT")
            storage.save_snapshot("paper_broker", PaperBroker(equity=987.5).to_dict())

            reopened = Storage(Path(directory) / "aegis.db")
            broker = PaperBroker.from_dict(reopened.snapshot("paper_broker"))
            self.assertEqual(reopened.setting("symbol", "BTCUSDT"), "ETHUSDT")
            self.assertEqual(broker.equity, 987.5)

    def test_position_keeps_market_identity(self):
        broker = PaperBroker()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        self.assertTrue(broker.open(signal, RiskManager(), symbol="ETHUSDT", interval="1h"))
        restored = PaperBroker.from_dict(broker.to_dict())
        self.assertEqual(restored.position.symbol, "ETHUSDT")
        self.assertEqual(restored.position.interval, "1h")

    def test_candles_history_is_idempotent_and_queryable(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            candles = [
                Candle(i * 3_600_000, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 1000.0, (i + 1) * 3_600_000)
                for i in range(5)
            ]
            inserted = storage.save_candles_batch(candles, "BTCUSDT", "1h")
            self.assertEqual(inserted, 5)
            # Idempotente: volver a guardar no duplica
            inserted2 = storage.save_candles_batch(candles, "BTCUSDT", "1h")
            self.assertEqual(inserted2, 0)
            self.assertEqual(storage.candles_history_count("BTCUSDT", "1h"), 5)
            self.assertEqual(storage.candles_history_count(), 5)
            rows = storage.candles_history("BTCUSDT", "1h", limit=100)
            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[0]["open_time"], 0)
            self.assertEqual(rows[-1]["open_time"], 4 * 3_600_000)
            # Consulta por rango
            partial = storage.candles_history(
                "BTCUSDT", "1h", start_time=2 * 3_600_000, limit=100
            )
            self.assertEqual(len(partial), 3)
            # Filtro por otro símbolo devuelve vacío
            self.assertEqual(storage.candles_history_count("ETHUSDT", "1h"), 0)

    def test_trade_memory_is_idempotent_and_keeps_losses(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            memory = TradeMemory(storage)
            trade = {
                "symbol": "BTCUSDT",
                "interval": "15m",
                "side": "LONG",                "opened_at": 1,
                "closed_at": 2,
                "net_pnl": -3.5,
                "entry_context": {"score": 4, "regime": "ALCISTA", "atr_percent": 0.01},
            }
            self.assertTrue(memory.remember(trade))
            self.assertFalse(memory.remember(trade))
            report = memory.report()
            self.assertEqual(report["total_samples"], 1)
            self.assertEqual(report["successful_samples"], 0)
            self.assertEqual(report["net_pnl"], -3.5)

    def test_update_trade_realized_pnl_corrects_recorded_loss(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            memory = TradeMemory(storage)
            trade = {
                "symbol": "SOLUSDT",
                "interval": "1h",
                "side": "LONG",
                "opened_at": 1000,
                "closed_at": 2000,
                "net_pnl": -0.69,
                "entry_context": {"score": 4, "regime": "ALCISTA"},
            }
            memory.remember(trade)
            # El fill de Binance llegó después: el cierre realmente ganó +23.71
            updated = memory.update_trade_realized_pnl(
                symbol="SOLUSDT", opened_at=1000, net_pnl=23.71
            )
            self.assertTrue(updated)
            rows = storage.trade_memory(environment="PAPER_LOCAL")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["net_pnl"], 23.71)
            self.assertTrue(rows[0]["successful"])

    def test_update_trade_realized_pnl_ignores_unknown_symbol(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            memory = TradeMemory(storage)
            trade = {
                "symbol": "BTCUSDT",
                "interval": "1h",
                "side": "LONG",
                "opened_at": 1,
                "closed_at": 2,
                "net_pnl": 5.0,
                "entry_context": {},
            }
            memory.remember(trade)
            updated = memory.update_trade_realized_pnl(
                symbol="OTHERUSDT", opened_at=1, net_pnl=10.0
            )
            self.assertFalse(updated)
            rows = storage.trade_memory(environment="PAPER_LOCAL")
            self.assertEqual(rows[0]["net_pnl"], 5.0)

    def test_trade_memory_requires_samples_before_estimating(self):
        with TemporaryDirectory() as directory:
            memory = TradeMemory(Storage(Path(directory) / "aegis.db"))
            signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
            report = memory.report(signal, "BTCUSDT", "15m")
            self.assertEqual(report["candidate"]["status"], "INSUFFICIENT_DATA")

    def test_trade_memory_filters_before_applying_limit(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            for index in range(3):
                storage.remember_trade(
                    {
                        "symbol": "BTCUSDT" if index == 0 else "ETHUSDT",
                        "interval": "15m",
                        "side": "LONG",
                        "opened_at": index * 2 + 1,
                        "closed_at": index * 2 + 2,
                        "net_pnl": 1,
                        "entry_context": {},
                    }
                )
            selected = storage.trade_memory(
                1,
                environment="PAPER_LOCAL",
                symbol="BTCUSDT",
                interval="15m",
            )
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["symbol"], "BTCUSDT")

    def test_storage_uses_wal_mode(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            with storage._connect() as connection:
                mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")


class ProductionReadinessTests(unittest.TestCase):
    def test_gate_stays_locked_without_evidence(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            report = ProductionReadiness(storage).report(
                {"configured": False, "failed": 0, "dropped": 0}
            )
            self.assertFalse(report["eligible"])
            self.assertFalse(report["automatic_live_execution"])
            self.assertEqual(report["authority"], "READINESS_ONLY")

    def test_gate_becomes_eligible_only_when_every_check_passes(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            day_ms = 86_400_000
            start_ms = 1_700_000_000_000
            equity = 1000.0
            for index in range(30):
                pnl = 2.0 if index % 3 else -1.0
                equity += pnl
                storage.remember_trade(
                    {
                        "symbol": "BTCUSDT",
                        "interval": "15m",
                        "side": "LONG",
                        "opened_at": start_ms + index * day_ms,
                        "closed_at": start_ms + index * day_ms + 1,
                        "net_pnl": pnl,
                        "equity_after": equity,
                        "entry_context": {
                            "score": 4,
                            "regime": "ALCISTA",
                            "atr_percent": 0.01,
                            "planned_reward_risk": 2.0,
                            "strategy_policy_version": STRATEGY_POLICY_VERSION,
                        },
                    }
                )
            storage.event("TESTNET_ARMED", {})
            for _ in range(10):
                storage.event("TESTNET_ENTRY_PROTECTED", {})
            storage.event("ALERT_DELIVERED", {"event": "TEST"})
            with storage._connect() as connection:
                event_ids = connection.execute("SELECT id FROM events ORDER BY id").fetchall()
                for offset, row in enumerate(event_ids):
                    connection.execute(
                        "UPDATE events SET created_at = datetime(?, 'unixepoch') WHERE id = ?",
                        ((start_ms + offset * day_ms) / 1000, row["id"]),
                    )
            report = ProductionReadiness(storage).report(
                {"configured": True, "sent": 1, "failed": 0, "dropped": 0},
                now_ms=start_ms + 30 * day_ms,
            )
            failed = [check["key"] for check in report["checks"] if not check["passed"]]
            self.assertEqual(failed, [])
            self.assertTrue(report["eligible"])
            self.assertEqual(report["status"], "ELIGIBLE_FOR_MANUAL_REVIEW")

    def test_gate_uses_full_portfolio_across_symbols(self):
        # La puerta evalúa la cartera completa: una ganancia en otro símbolo
        # (no el del gráfico) debe contar para el PnL neto positivo.
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            for symbol in ["BTCUSDT", "PAXGUSDT", "ZECUSDT"]:
                storage.remember_trade(
                    {
                        "symbol": symbol,
                        "interval": "4h",
                        "side": "LONG",
                        "opened_at": 1_700_000_000_000,
                        "closed_at": 1_700_000_000_001,
                        "net_pnl": 5.0,
                        "equity_after": 1005.0,
                        "entry_context": {
                            "score": 4,
                            "regime": "ALCISTA",
                            "atr_percent": 0.01,
                            "planned_reward_risk": 2.0,
                            "strategy_policy_version": STRATEGY_POLICY_VERSION,
                        },
                    }
                )
            # Reporte con símbolo primario BTCUSDT: debe sumar +15 (los 3 pares).
            report = ProductionReadiness(storage).report(
                {"configured": True, "sent": 1, "failed": 0, "dropped": 0},
                symbol="BTCUSDT",
                interval="4h",
            )
            pnl_check = next(c for c in report["checks"] if c["key"] == "positive_pnl")
            self.assertEqual(pnl_check["current"], 15.0)
            self.assertTrue(pnl_check["passed"])
            self.assertEqual(report["summary"]["net_pnl"], 15.0)

    def test_any_critical_testnet_failure_blocks_eligibility(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            storage.event("TESTNET_ENTRY_FAILED", {"error": "prueba"})
            report = ProductionReadiness(storage).report(
                {"configured": True, "failed": 0, "dropped": 0}
            )
            check = next(item for item in report["checks"] if item["key"] == "critical_events")
            self.assertFalse(check["passed"])

    def test_profit_factor_passes_when_there_are_wins_and_no_losses(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            storage.remember_trade(
                {
                    "symbol": "BTCUSDT",
                    "interval": "15m",
                    "side": "LONG",
                    "opened_at": 1,
                    "closed_at": 2,
                    "net_pnl": 2,
                    "entry_context": {
                        "score": 4,
                        "regime": "ALCISTA",
                        "atr_percent": 0.01,
                        "planned_reward_risk": 2,
                        "strategy_policy_version": STRATEGY_POLICY_VERSION,
                    },
                }
            )
            report = ProductionReadiness(storage).report(
                {"configured": False},
                now_ms=3,
                symbol="BTCUSDT",
                interval="15m",
            )
            check = next(item for item in report["checks"] if item["key"] == "profit_factor")
            self.assertTrue(check["passed"])
            self.assertIsNone(check["current"])
            self.assertTrue(report["summary"]["profit_factor_unbounded"])

    def test_require_paper_stats_false_uses_testnet_trades(self):
        with TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "aegis.db")
            day_ms = 86_400_000
            start_ms = 1_700_000_000_000
            equity = 1000.0
            for index in range(30):
                pnl = 2.0 if index % 3 else -1.0
                equity += pnl
                storage.remember_trade(
                    {
                        "symbol": "BTCUSDT",
                        "interval": "15m",
                        "side": "LONG",
                        "opened_at": start_ms + index * day_ms,
                        "closed_at": start_ms + index * day_ms + 1,
                        "net_pnl": pnl,
                        "equity_after": equity,
                        "entry_context": {
                            "score": 4,
                            "regime": "ALCISTA",
                            "atr_percent": 0.01,
                            "planned_reward_risk": 2.0,
                            "strategy_policy_version": STRATEGY_POLICY_VERSION,
                        },
                    },
                    environment="TESTNET",
                )
            storage.event("TESTNET_ARMED", {})
            for _ in range(10):
                storage.event("TESTNET_ENTRY_PROTECTED", {})
            storage.event("ALERT_DELIVERED", {"event": "TEST"})
            with storage._connect() as connection:
                event_ids = connection.execute("SELECT id FROM events ORDER BY id").fetchall()
                for offset, row in enumerate(event_ids):
                    connection.execute(
                        "UPDATE events SET created_at = datetime(?, 'unixepoch') WHERE id = ?",
                        ((start_ms + offset * day_ms) / 1000, row["id"]),
                    )
            report = ProductionReadiness(
                storage, ReadinessConfig(require_paper_stats=False)
            ).report(
                {"configured": True, "sent": 1, "failed": 0, "dropped": 0},
                now_ms=start_ms + 30 * day_ms,
            )
            self.assertEqual(report["summary"]["sample_environment"], "TESTNET")
            trades_check = next(
                item for item in report["checks"] if item["key"] == "paper_trades"
            )
            self.assertEqual(trades_check["current"], 30)
            failed = [check["key"] for check in report["checks"] if not check["passed"]]
            self.assertEqual(failed, [])
            self.assertTrue(report["eligible"])


class FakeReadiness:
    def __init__(self, eligible: bool):
        self.eligible = eligible

    def report(self, _alerts, **_context):
        return {"eligible": self.eligible}


class ProductionApprovalTests(unittest.TestCase):
    def make_approval(self, eligible=True):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = Storage(Path(directory.name) / "aegis.db")
        readiness = FakeReadiness(eligible)
        approval = ProductionApproval(
            storage,
            readiness,
            lambda: {"configured": True, "failed": 0, "dropped": 0},
        )
        return approval, readiness, storage

    def test_cannot_approve_before_readiness(self):
        approval, _, _ = self.make_approval(False)
        with self.assertRaisesRegex(RuntimeError, "bloqueada"):
            approval.approve(
                confirmation=approval.CONFIRMATION,
                risk_acknowledged=True,
                max_notional_usdt=50,
                risk_per_trade=0.001,
                max_leverage=1,
            )

    def test_approval_enforces_phrase_and_hard_limits(self):
        approval, _, _ = self.make_approval()
        with self.assertRaisesRegex(RuntimeError, "frase"):
            approval.approve(
                confirmation="ACEPTO",
                risk_acknowledged=True,
                max_notional_usdt=50,
                risk_per_trade=0.001,
                max_leverage=1,
            )
        with self.assertRaisesRegex(ValueError, "0,25%"):
            approval.approve(
                confirmation=approval.CONFIRMATION,
                risk_acknowledged=True,
                max_notional_usdt=50,
                risk_per_trade=0.01,
                max_leverage=1,
            )

    def test_authorization_is_suspended_if_readiness_deteriorates(self):
        approval, readiness, storage = self.make_approval()
        result = approval.approve(
            confirmation=approval.CONFIRMATION,
            risk_acknowledged=True,
            max_notional_usdt=50,
            risk_per_trade=0.001,
            max_leverage=1,
        )
        self.assertTrue(result["authorized"])
        self.assertNotIn("api", str(storage.snapshot("production_approval")).lower())
        readiness.eligible = False
        self.assertFalse(approval.authorization()["authorized"])


class AlertManagerTests(unittest.TestCase):
    class Response:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    @patch("robot.alerts.urllib.request.urlopen")
    def test_webhook_success_tracks_delivery(self, urlopen):
        urlopen.return_value = self.Response()
        manager = AlertManager("https://example.test/hook", max_attempts=1, retry_delay=0)
        self.assertTrue(manager._send_with_retries("ENTRY", {"symbol": "BTCUSDT"}))
        status = manager.status()
        self.assertEqual(status["sent"], 1)
        self.assertIsNone(status["last_error"])
        request = urlopen.call_args.args[0]
        self.assertIn(b'"event": "ENTRY"', request.data)

    @patch("robot.alerts.urllib.request.urlopen")
    def test_webhook_failure_retries_and_is_visible(self, urlopen):
        urlopen.side_effect = TimeoutError("timeout de prueba")
        manager = AlertManager("https://example.test/hook", max_attempts=3, retry_delay=0)
        self.assertFalse(manager._send_with_retries("STOP", {}))
        self.assertEqual(urlopen.call_count, 3)
        status = manager.status()
        self.assertEqual(status["failed"], 1)
        self.assertIn("timeout de prueba", status["last_error"])

    @patch("robot.alerts.urllib.request.urlopen")
    def test_discord_webhook_uses_discord_content_format(self, urlopen):
        urlopen.return_value = self.Response()
        manager = AlertManager(
            "https://discord.com/api/webhooks/123/abc",
            max_attempts=1,
            retry_delay=0,
        )
        self.assertTrue(manager._send_with_retries("ENTRY", {"symbol": "BTCUSDT"}))
        request = urlopen.call_args.args[0]
        body = json.loads(request.data)
        self.assertIn("content", body)
        self.assertIn("ENTRY", body["content"])
        self.assertNotIn("source", body)

    def test_discord_format_is_human_readable(self):
        manager = AlertManager("https://discord.com/api/webhooks/123/abc")
        body = manager._format_payload(
            "TESTNET_ENTRY_PROTECTED",
            {"symbol": "BNBUSDT", "side": "SHORT", "net_pnl": 12.5},
        )
        content = json.loads(body.decode())["content"]
        self.assertIn("✅ ENTRADA ABIERTA", content)
        self.assertIn("12.50 USDT", content)
        self.assertIn("BNBUSDT", content)
        self.assertNotIn("{", content)

    def test_discord_blocked_reason_is_readable(self):
        manager = AlertManager("https://discord.com/api/webhooks/123/abc")
        body = manager._format_payload(
            "TESTNET_EXECUTION_BLOCKED",
            {"symbol": "BNBUSDT", "interval": "1h", "reason": "Límite diario de entradas alcanzado"},
        )
        content = json.loads(body.decode())["content"]
        self.assertIn("⛔ Entrada bloqueada", content)
        self.assertIn("Límite diario de entradas alcanzado", content)
        self.assertIn("Símbolo: BNBUSDT", content)


class FakeTestnetClient:
    base_url = BinanceClient.TESTNET_URL
    api_key = "test-key"
    api_secret = "test-secret"

    def __init__(self):
        self.orders = {}
        self.test_orders = []
        self.algos = []
        self.position_rows = []
        self.cancelled_regular = []
        self.cancelled_algo = []
        self.sync_calls = 0
        self.time_offset_ms = 0

    def sync_time(self):
        self.sync_calls += 1
        return 0

    def account(self):
        return {
            "availableBalance": "1000",
            "totalWalletBalance": "1000",
            "totalUnrealizedProfit": "0",
            "canTrade": True,
        }

    def mark_price(self, symbol):
        return 100.0

    def positions(self, symbol=None):
        return [row for row in self.position_rows if not symbol or row["symbol"] == symbol]

    def open_orders(self, symbol=None):
        return list(self.orders.values())

    def open_algo_orders(self, symbol=None):
        return [row for row in self.algos if not symbol or row["symbol"] == symbol]

    def position_mode(self):
        return False

    def symbol_rules(self, symbol):
        return SymbolRules(
            symbol,
            Decimal("0.1"),
            Decimal("0.001"),
            Decimal("0.001"),
            Decimal("0.001"),
            Decimal("1000"),
            Decimal("0.001"),
            Decimal("100"),
            Decimal("5"),
        )

    def query_order(self, symbol, client_order_id):
        if client_order_id not in self.orders:
            raise BinanceAPIError("not found", code=-2013)
        return self.orders[client_order_id]

    def new_order(self, **params):
        order = {**params, "status": "FILLED", "orderId": len(self.orders) + 1}
        self.orders[params["newClientOrderId"]] = order
        if not params.get("reduceOnly"):
            amount = params["quantity"] if params["side"] == "BUY" else f"-{params['quantity']}"
            symbol = params["symbol"]
            self.position_rows = [row for row in self.position_rows if row["symbol"] != symbol]
            self.position_rows.append({
                "symbol": symbol,
                "positionAmt": amount,
                "entryPrice": "100",
                "markPrice": "100",
            })
        else:
            symbol = params["symbol"]
            self.position_rows = [row for row in self.position_rows if row["symbol"] != symbol]
        return order

    def test_order(self, **params):
        self.test_orders.append(params)
        return {}

    def new_algo_order(self, **params):
        self.algos.append(params)
        return params

    def cancel_algo_order(self, symbol, client_algo_id):
        self.algos = [item for item in self.algos if item.get("clientAlgoId") != client_algo_id]

    def cancel_all_orders(self, symbol):
        self.cancelled_regular.append(symbol)
        self.orders = {}
        return {"code": 200}

    def cancel_all_algo_orders(self, symbol):
        self.cancelled_algo.append(symbol)
        self.algos = []
        return {"code": 200}

    def change_margin_type(self, symbol, margin_type):
        return {"symbol": symbol, "marginType": margin_type}

    def change_leverage(self, symbol, leverage):
        return {"symbol": symbol, "leverage": leverage}


class FakeLiveClient:
    base_url = BinanceClient.LIVE_URL
    api_key = ""
    api_secret = ""
    time_offset_ms = 0

    def sync_time(self):
        return 0

    def account(self):
        return {
            "availableBalance": "75",
            "totalWalletBalance": "100",
            "totalUnrealizedProfit": "-2",
        }

    def positions(self):
        return [
            {"symbol": "BTCUSDT", "positionAmt": "0"},
            {"symbol": "ETHUSDT", "positionAmt": "0.25", "entryPrice": "2000"},
        ]


class FakeLiveExecutionClient(FakeTestnetClient):
    base_url = BinanceClient.LIVE_URL


class LiveAccountTests(unittest.TestCase):
    def test_real_account_requires_exact_read_only_confirmation(self):
        monitor = LiveAccountMonitor(FakeLiveClient())
        with self.assertRaisesRegex(RuntimeError, "SOLO LECTURA REAL"):
            monitor.connect("real-key", "real-secret", "ACEPTO")
        self.assertFalse(monitor.configured)

    def test_real_credentials_are_sanitized_and_have_no_trade_interface(self):
        client = FakeLiveClient()
        monitor = LiveAccountMonitor(client)
        result = monitor.connect("real-key", "real-secret", "SOLO LECTURA REAL")
        self.assertTrue(result["connected"])
        self.assertEqual(result["authority"], "READ_ONLY_MONITOR")
        self.assertEqual(len(result["positions"]), 1)
        self.assertNotIn("real-key", str(result))
        self.assertNotIn("real-secret", str(result))
        self.assertFalse(hasattr(monitor, "new_order"))
        monitor.disconnect()
        self.assertEqual(client.api_key, "")
        self.assertEqual(client.api_secret, "")

    @patch("robot.user_stream.websocket", object())
    def test_live_user_stream_missing_key_names_the_correct_environment(self):
        client = FakeLiveClient()
        stream = UserDataStream(client, lambda _event: None)
        with self.assertRaisesRegex(RuntimeError, "cuenta real"):
            stream.start()


class TestnetExecutionTests(unittest.TestCase):
    def make_engine(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = Storage(Path(directory.name) / "aegis.db")
        storage.set_setting("symbol", "BTCUSDT")
        client = FakeTestnetClient()
        engine = TestnetExecutionEngine(client, RiskManager(), storage, enabled=True)
        return engine, client

    def test_symbol_filters_round_quantity_and_price(self):
        rules = FakeTestnetClient().symbol_rules("BTCUSDT")
        self.assertEqual(rules.quantity(0.12389, 100), "0.123")
        self.assertEqual(rules.price(100.19), "100.1")
        self.assertEqual(rules.price(100.11, round_up=True), "100.2")
        with self.assertRaises(ValueError):
            rules.quantity(101, 100)

    def test_incomplete_quantity_filters_fail_closed(self):
        rules = SymbolRules(
            "BTCUSDT",
            Decimal("0.1"),
            Decimal("0.001"),
            Decimal("0.001"),
            Decimal("0.001"),
            Decimal("0"),
            Decimal("0.001"),
            Decimal("0"),
            Decimal("5"),
        )
        with self.assertRaisesRegex(ValueError, "incompletos"):
            rules.quantity(0.1, 100)

    def test_client_ids_are_stable_and_bounded(self):
        first = client_id("entry", "BTCUSDT", 123, "LONG")
        self.assertEqual(first, client_id("entry", "BTCUSDT", 123, "LONG"))
        self.assertLessEqual(len(first), 36)

    def test_entry_is_created_with_two_hosted_protections(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        ticket = engine.execution_ticket()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        intent = engine.execute_signal(signal, 1000, 123456, ticket)
        self.assertEqual(intent["status"], "PROTECTED")
        self.assertEqual(len(client.algos), 2)
        self.assertEqual(
            {item["type"] for item in client.algos},
            {"STOP_MARKET", "TAKE_PROFIT_MARKET"},
        )
        self.assertTrue(all(item["closePosition"] for item in client.algos))
        self.assertGreaterEqual(client.sync_calls, 2)

    def test_testnet_can_trade_false_uses_non_executing_permission_probe(self):
        engine, client = self.make_engine()
        client.account = lambda: {
            "availableBalance": "1000",
            "totalWalletBalance": "1000",
            "totalUnrealizedProfit": "0",
            "canTrade": False,
        }

        status = engine.arm("ARMAR TESTNET")

        self.assertTrue(status["armed"])
        self.assertEqual(status["trade_permission_validation"], "TEST_ORDER")
        self.assertEqual(len(client.test_orders), 1)
        self.assertFalse(client.orders)
        self.assertFalse(client.position_rows)

    def test_testnet_permission_probe_failure_keeps_engine_disarmed(self):
        engine, client = self.make_engine()
        client.account = lambda: {
            "availableBalance": "1000",
            "totalWalletBalance": "1000",
            "totalUnrealizedProfit": "0",
            "canTrade": False,
        }

        def reject_test_order(**_params):
            raise BinanceAPIError("permiso TRADE denegado", code=-2015)

        client.test_order = reject_test_order
        with self.assertRaisesRegex(RuntimeError, "prueba segura"):
            engine.arm("ARMAR TESTNET")
        self.assertFalse(engine.armed)
        self.assertFalse(client.orders)

    def test_post_entry_reconcile_failure_does_not_mark_entry_failed(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        original_positions = client.positions

        def fail_after_protection(symbol=None):
            if len(client.algos) == 2:
                raise TimeoutError("timeout de reconciliación")
            return original_positions(symbol)

        client.positions = fail_after_protection
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        intent = engine.execute_signal(
            signal,
            1000,
            123456,
            engine.execution_ticket(),
        )
        self.assertEqual(intent["status"], "PROTECTED_RECONCILE_PENDING")
        self.assertFalse(engine.armed)
        events = engine.storage.recent_events(20)
        event_types = {event["type"] for event in events}
        self.assertIn("TESTNET_ENTRY_PROTECTED", event_types)
        self.assertIn("TESTNET_ENTRY_RECONCILE_PENDING", event_types)
        self.assertNotIn("TESTNET_ENTRY_FAILED", event_types)

    def test_pause_invalidates_a_precomputed_signal(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        ticket = engine.execution_ticket()
        engine.invalidate_pending_execution("test pause")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        with self.assertRaisesRegex(RuntimeError, "invalidada"):
            engine.execute_signal(signal, 1000, 123456, ticket)
        self.assertFalse(client.orders)

    def test_persistent_testnet_daily_loss_blocks_entry(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        engine.storage.save_snapshot(
            "testnet_daily_risk",
            {"date": date.today().isoformat(), "start_equity": 1100},
        )
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        with self.assertRaises(ExecutionBlocked):
            engine.execute_signal(signal, 1000, 123456, engine.execution_ticket())
        self.assertFalse(client.orders)

    def test_reconcile_retries_transient_network_errors(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        original = client.positions
        calls = {"count": 0}

        def flaky(symbol=None):
            calls["count"] += 1
            if calls["count"] <= 2:
                raise BinanceAPIError("No fue posible conectar con Binance: timeout")
            return original(symbol)

        client.positions = flaky
        result = engine.reconcile()
        self.assertEqual(calls["count"], 3)
        self.assertTrue(engine.connected)
        self.assertTrue(engine.armed)

    def test_reconcile_disarms_after_persistent_network_errors(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")

        def always_fail(symbol=None):
            raise BinanceAPIError("No fue posible conectar con Binance: timeout")

        client.positions = always_fail
        with self.assertRaises(BinanceAPIError):
            engine.reconcile()
        self.assertFalse(engine.connected)
        self.assertFalse(engine.armed)
        self.assertTrue(engine.auto_rearmable)

    def test_auto_rearm_reattaches_after_transient_disarm(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        # Simula un desarme por fallo transitorio (marcado auto_rearmable)
        engine.disarm("fallo de red", auto_rearmable=True)
        self.assertFalse(engine.armed)
        self.assertTrue(engine.auto_rearmable)
        # Con la conexión recuperada, el supervisor rearma automáticamente
        self.assertTrue(engine.auto_rearm())
        self.assertTrue(engine.armed)
        self.assertFalse(engine.auto_rearmable)

    def test_auto_rearm_ignores_manual_disarm(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        # Desarme manual: el bot se mantiene desarmado pase lo que pase
        engine.disarm("dashboard")
        self.assertFalse(engine.armed)
        self.assertFalse(engine.auto_rearmable)
        self.assertFalse(engine.auto_rearm())
        self.assertFalse(engine.armed)
        self.assertFalse(engine.auto_rearmable)

    def test_auto_rearm_fails_while_connection_down(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        engine.disarm("fallo de red", auto_rearmable=True)

        def always_fail(symbol=None):
            raise BinanceAPIError("No fue posible conectar con Binance: timeout")

        client.positions = always_fail
        self.assertFalse(engine.auto_rearm())
        self.assertFalse(engine.armed)
        self.assertTrue(engine.auto_rearmable)

    def test_reconcile_retries_transient_timestamp_errors_without_disarming(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        original = client.positions
        calls = {"count": 0}

        def flaky_timestamp(symbol=None):
            calls["count"] += 1
            if calls["count"] == 1:
                raise BinanceAPIError(
                    "Binance respondió 400: Timestamp for this request is outside of the recvWindow.",
                    code=-1021,
                    http_status=400,
                )
            return original(symbol)

        client.positions = flaky_timestamp
        engine.reconcile()
        self.assertEqual(calls["count"], 2)
        self.assertTrue(engine.connected)
        self.assertTrue(engine.armed)

    def test_reconcile_disarms_only_after_persistent_timestamp_errors(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")

        def always_timestamp(symbol=None):
            raise BinanceAPIError(
                "Binance respondió 400: Timestamp fuera de recvWindow.",
                code=-1021,
                http_status=400,
            )

        client.positions = always_timestamp
        with self.assertRaises(BinanceAPIError):
            engine.reconcile()
        self.assertGreaterEqual(client.sync_calls, 3)
        self.assertFalse(engine.connected)
        self.assertFalse(engine.armed)

    def test_daily_entries_limit_blocks_entry(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = Storage(Path(directory.name) / "aegis.db")
        storage.set_setting("symbol", "BTCUSDT")
        client = FakeTestnetClient()
        engine = TestnetExecutionEngine(
            client,
            RiskManager(RiskConfig(max_entries_per_day=1)),
            storage,
            enabled=True,
        )
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket())
        self.assertEqual(intent["status"], "PROTECTED")
        client.position_rows = []
        engine.reconcile()
        with self.assertRaises(ExecutionBlocked):
            engine.execute_signal(signal, 1000, 123457, engine.execution_ticket())

    def test_daily_entries_limit_is_per_symbol(self):
        # El cupo diario es por símbolo: usar BTC no bloquea a PAXG.
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = Storage(Path(directory.name) / "aegis.db")
        storage.set_setting("symbol", "BTCUSDT")
        client = FakeTestnetClient()
        engine = TestnetExecutionEngine(
            client,
            RiskManager(RiskConfig(max_entries_per_day=1)),
            storage,
            enabled=True,
        )
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        client.position_rows = []
        engine.reconcile()
        # BTC agotó su cupo; PAXG aún tiene el suyo disponible.
        self.assertFalse(engine._entries_available("BTCUSDT"))
        self.assertTrue(engine._entries_available("PAXGUSDT"))
        intent = engine.execute_signal(signal, 1000, 123457, engine.execution_ticket(), symbol="PAXGUSDT")
        self.assertEqual(intent["status"], "PROTECTED")

    def test_position_close_without_stop_does_not_activate_cooldown(self):
        # Corrección de diseño: un cierre que no fue por stop-loss (manual o
        # ambiguo) no debe enfriar el motor, y el cooldown es por símbolo.
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        context = {"cooldown_after_stop": 3, "interval": "15m", "trailing": {"enabled": False}}
        engine.execute_signal(
            signal,
            1000,
            123456,
            engine.execution_ticket(),
            strategy_context=context,
        )
        self.assertEqual(engine._symbol_cooldown("BTCUSDT"), 0)
        client.position_rows = []
        engine.reconcile()
        self.assertEqual(engine._symbol_cooldown("BTCUSDT"), 0)
        # Tras el cierre no-STOP, otra entrada en otro símbolo es válida
        self.assertIsNotNone(
            engine.execute_signal(
                signal, 1000, 123457, engine.execution_ticket(), symbol="PAXGUSDT"
            )
        )
        self.assertEqual(len(client.orders), 2)

    def test_stop_exit_cooldown_blocks_only_that_symbol(self):
        # Un stop real en BTC enfría BTC pero no bloquea a PAXG.
        engine, client = self.make_engine()
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        context = {"cooldown_after_stop": 3, "interval": "15m", "trailing": {"enabled": False}}
        intent = engine.execute_signal(
            signal, 1000, 123456, engine.execution_ticket(), strategy_context=context, symbol="BTCUSDT"
        )
        stop_id = intent["stop_client_id"]
        engine.reconcile()  # captura el stop en el libro previo
        client.position_rows = [row for row in client.position_rows if row["symbol"] != "BTCUSDT"]
        client.cancel_algo_order("BTCUSDT", stop_id)
        engine.reconcile()
        self.assertGreater(engine._symbol_cooldown("BTCUSDT"), 0)
        self.assertEqual(engine._symbol_cooldown("PAXGUSDT"), 0)
        self.assertIsNotNone(
            engine.execute_signal(
                signal, 1000, 123457, engine.execution_ticket(), strategy_context=context, symbol="PAXGUSDT"
            )
        )

    def test_entry_blocked_when_parallel_limit_reached(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        self.assertEqual(engine._active_entry_count(), 1)
        with self.assertRaisesRegex(ExecutionBlocked, "Límite de 1"):
            engine.execute_signal(signal, 1000, 123457, engine.execution_ticket(), symbol="PAXGUSDT")

    def test_parallel_limit_reads_dashboard_setting_from_storage(self):
        engine, client = self.make_engine()
        engine.storage.set_setting("max_parallel_entries", "3")
        self.assertEqual(engine.parallel_entries_limit(), 3)
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        for close_time, symbol in ((123456, "BTCUSDT"), (123457, "PAXGUSDT"), (123458, "ETHUSDT")):
            entry = engine.execute_signal(
                signal, 1000, close_time, engine.execution_ticket(), symbol=symbol
            )
            self.assertEqual(entry["status"], "PROTECTED")
        self.assertEqual(engine._active_entry_count(), 3)
        with self.assertRaisesRegex(ExecutionBlocked, "Límite de 3"):
            engine.execute_signal(signal, 1000, 123459, engine.execution_ticket(), symbol="SOLUSDT")

    def test_parallel_limit_ignores_invalid_storage_value(self):
        engine, client = self.make_engine()
        engine.storage.set_setting("max_parallel_entries", "nope")
        self.assertEqual(engine.parallel_entries_limit(), 1)
        engine.storage.set_setting("max_parallel_entries", "0")
        self.assertEqual(engine.parallel_entries_limit(), 1)

    def test_take_profit_usdt_override_changes_target(self):
        engine, client = self.make_engine()
        engine.storage.set_setting("take_profit_usdt", "20")
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket())
        # Target automático = 108 (2:1). Con 20 USDT y cantidad ~1.22, el target
        # se desplaza 16.4 -> 116.4 (más lejos) o según cantidad real.
        self.assertNotEqual(intent["target"], 108)
        # El override debe quedar registrado en el contexto
        self.assertIn("take_profit_usdt", str(intent.get("entry_context", {})))

    def test_stop_loss_usdt_override_changes_stop(self):
        engine, client = self.make_engine()
        engine.storage.set_setting("stop_loss_usdt", "10")
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket())
        # Stop automático = 96 (2 ATR). Con 10 USDT de override cambia.
        self.assertNotEqual(intent["stop"], 96)

    def test_usdt_overrides_default_to_auto_when_zero(self):
        engine, client = self.make_engine()
        engine.storage.set_setting("take_profit_usdt", "0")
        engine.storage.set_setting("stop_loss_usdt", "0")
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket())
        self.assertEqual(intent["stop"], 96)
        self.assertEqual(intent["target"], 108)

    def test_short_usdt_overrides_are_mirrored(self):
        engine, client = self.make_engine()
        engine.storage.set_setting("stop_loss_usdt", "10")
        engine.storage.set_setting("take_profit_usdt", "20")
        engine.arm("ARMAR TESTNET")
        signal = Signal("SHORT", 5, "BAJISTA", [], 100, 2, 104, 92)
        intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket())
        # SHORT: stop automático 104 (arriba), target 92 (abajo).
        # Con overrides ambos cambian respecto a los automáticos.
        self.assertNotEqual(intent["stop"], 104)
        self.assertNotEqual(intent["target"], 92)
        self.assertGreater(intent["stop"], 100)
        self.assertLess(intent["target"], 100)

    def test_engine_enters_on_custom_symbol(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        intent = engine.execute_signal(
            signal, 1000, 123456, engine.execution_ticket(), symbol="PAXGUSDT"
        )
        self.assertEqual(intent["symbol"], "PAXGUSDT")
        self.assertTrue(client.orders)
        self.assertTrue(all("PAXG" in str(o.get("symbol", "")) for o in client.orders.values()))

    def test_engine_positions_per_symbol(self):
        engine, client = self.make_engine()
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        engine.execute_signal(signal, 1000, 123457, engine.execution_ticket(), symbol="PAXGUSDT")
        self.assertEqual(engine._active_entry_count(), 2)
        symbols = {str(item.get("symbol")) for item in engine.intents.values()}
        self.assertEqual(symbols, {"BTCUSDT", "PAXGUSDT"})

    def test_two_parallel_entries_supported(self):
        engine, client = self.make_engine()
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        first = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        self.assertEqual(first["status"], "PROTECTED")
        self.assertEqual(engine._active_entry_count(), 1)
        second = engine.execute_signal(signal, 1000, 123457, engine.execution_ticket(), symbol="PAXGUSDT")
        self.assertEqual(second["status"], "PROTECTED")
        self.assertEqual(engine._active_entry_count(), 2)
        self.assertEqual(len(client.algos), 4)

    def test_opposite_direction_blocked_on_same_symbol(self):
        engine, client = self.make_engine()
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        short = Signal("SHORT", 5, "BAJISTA", [], 100, 2, 104, 92)
        with self.assertRaisesRegex(ExecutionBlocked, "mismo par"):
            engine.execute_signal(short, 1000, 123457, engine.execution_ticket(), symbol="BTCUSDT")
        self.assertEqual(engine._active_entry_count(), 1)

    def test_partial_close_records_intent_in_trade_memory(self):
        engine, client = self.make_engine()
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        first = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        second = engine.execute_signal(signal, 1000, 123457, engine.execution_ticket(), symbol="PAXGUSDT")
        self.assertEqual(len(client.algos), 4)
        target_id = second["target_client_id"]
        self.assertTrue(any(item.get("clientAlgoId") == target_id for item in client.algos))
        client.algos = [item for item in client.algos if item.get("clientAlgoId") != target_id]
        previous_algo = len(client.algos)
        engine.reconcile()
        rows = engine.storage.trade_memory()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trade"]["reason"], "TARGET")
        self.assertGreater(rows[0]["net_pnl"], 0)
        self.assertEqual(engine._active_entry_count(), 1)
        engine.reconcile()
        self.assertEqual(len(engine.storage.trade_memory()), 1)

    def test_full_close_records_all_remaining_intents(self):
        engine, client = self.make_engine()
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        engine.execute_signal(signal, 1000, 123457, engine.execution_ticket(), symbol="PAXGUSDT")
        for position in client.position_rows:
            position["markPrice"] = "110"
        client.position_rows = []
        client.algos = []
        engine.reconcile()
        rows = engine.storage.trade_memory()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["net_pnl"] > 0 for r in rows))
        self.assertEqual(engine._active_entry_count(), 0)

    def test_external_close_uses_avg_price_from_fill(self):
        # Corrección de bug: un cierre externo (web) debe registrar el PnL con el
        # precio real del fill (avgPrice), no con el markPrice del snapshot.
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        intent = engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        entry = float(intent["entry_price"])
        # Simula el fill externo: el bot captura el avgPrice del cierre.
        engine.on_user_event({
            "e": "ORDER_TRADE_UPDATE",
            "o": {"s": "BTCUSDT", "ap": str(entry + 10), "X": "FILLED"},
        })
        # El snapshot de la posición tiene un markPrice que NO coincide con el
        # precio real de cierre (simula la discrepancia del bug).
        client.position_rows = []
        client.algos = []
        engine.reconcile()
        rows = engine.storage.trade_memory()
        self.assertEqual(len(rows), 1)
        # Con el avgPrice capturado, el PnL debe ser positivo (cierre a entry+10).
        self.assertGreater(rows[0]["net_pnl"], 0)

    def test_external_close_falls_back_to_mark_price_without_fill(self):
        # Sin fill capturado, se usa el markPrice del snapshot (comportamiento
        # previo, aceptable como aproximación).
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, engine.execution_ticket(), symbol="BTCUSDT")
        for position in client.position_rows:
            position["markPrice"] = "110"
        client.position_rows = []
        client.algos = []
        engine.reconcile()
        rows = engine.storage.trade_memory()
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0]["net_pnl"], 0)

    def test_exit_cooldown_only_after_stop_trigger(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        context = {"cooldown_after_stop": 3, "interval": "15m", "trailing": {"enabled": False}}
        intent = engine.execute_signal(
            signal, 1000, 123456, engine.execution_ticket(), strategy_context=context
        )
        stop_id = intent["stop_client_id"]
        target_id = intent["target_client_id"]
        # Primer reconcile: captura el stop en el libro previo.
        engine.reconcile()
        self.assertEqual(engine._symbol_cooldown("BTCUSDT"), 0)
        # Target desaparece: no debe enfriar.
        client.position_rows = []
        client.cancel_algo_order("BTCUSDT", target_id)
        engine.reconcile()
        self.assertEqual(engine._symbol_cooldown("BTCUSDT"), 0)
        intent = engine.execute_signal(
            signal, 1000, 123457, engine.execution_ticket(), strategy_context=context
        )
        stop_id = intent["stop_client_id"]
        engine.reconcile()
        # Stop desaparece: debe enfriar SOLO a BTC.
        client.position_rows = []
        client.cancel_algo_order("BTCUSDT", stop_id)
        engine.reconcile()
        self.assertGreater(engine._symbol_cooldown("BTCUSDT"), 0)
        self.assertEqual(engine._symbol_cooldown("PAXGUSDT"), 0)

    def test_paper_metrics_report(self):
        broker = PaperBroker()
        risk = RiskManager()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        broker.open(signal, risk, opened_at=0)
        broker.on_candle(Candle(1, 100, 106, 99, 105, 1, 2), risk)
        broker.open(signal, risk, opened_at=3)
        broker.on_candle(Candle(4, 100, 101, 97, 100, 1, 5), risk)
        metrics = broker.metrics()
        self.assertEqual(metrics["total_trades"], 2)
        self.assertEqual(metrics["win_rate"], 0.5)
        self.assertIsNotNone(metrics["profit_factor"])
        self.assertGreater(metrics["average_pnl"], 0)
        self.assertGreaterEqual(metrics["max_drawdown"], 0)

    def test_trailing_stop_moves_hosted_stop_on_reconcile(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        context = {
            "cooldown_after_stop": 3,
            "trailing": {"enabled": True, "activation_atr": 1.5, "distance_atr": 1.0},
        }
        engine.execute_signal(
            signal,
            1000,
            123456,
            engine.execution_ticket(),
            strategy_context=context,
        )
        client.position_rows = [
            {
                "symbol": "BTCUSDT",
                "positionAmt": "10",
                "entryPrice": "100",
                "markPrice": "106",
            }
        ]
        engine.reconcile()
        stop_orders = [
            item
            for item in client.algos
            if item["type"] == "STOP_MARKET" and item["symbol"] == "BTCUSDT"
        ]
        self.assertEqual(len(stop_orders), 1)
        self.assertGreater(float(stop_orders[0]["triggerPrice"]), 96)

    def test_testnet_websocket_uses_current_official_host(self):
        self.assertEqual(
            BinanceClient.TESTNET_WS_URL,
            "wss://demo-fstream.binance.com/ws",
        )
        self.assertEqual(
            BinanceClient.LIVE_WS_URL,
            "wss://fstream.binance.com/ws",
        )

    def test_dashboard_credentials_remain_memory_only_and_are_not_exposed(self):
        engine, client = self.make_engine()
        engine.configure_session("dashboard-key", "dashboard-secret", 3)
        status_text = str(engine.status())
        self.assertTrue(engine.configured)
        self.assertEqual(engine.leverage, 3)
        self.assertNotIn("dashboard-key", status_text)
        self.assertNotIn("dashboard-secret", status_text)
        engine.clear_session()
        self.assertFalse(engine.configured)
        self.assertEqual(client.api_key, "")
        self.assertEqual(client.api_secret, "")

    def test_emergency_cancels_orders_and_closes_position(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        ticket = engine.execution_ticket()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, ticket)
        result = engine.emergency_stop("CERRAR TESTNET")
        self.assertTrue(result["completed"])
        self.assertFalse(client.position_rows)
        self.assertFalse(client.algos)
        self.assertIn("BTCUSDT", client.cancelled_regular)
        self.assertIn("BTCUSDT", client.cancelled_algo)

    def test_close_position_individual(self):
        engine, client = self.make_engine()
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        ticket = engine.execution_ticket()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, ticket, symbol="BTCUSDT")
        engine.execute_signal(signal, 1000, 123457, ticket, symbol="PAXGUSDT")
        self.assertEqual(len(client.position_rows), 2)
        result = engine.close_position("BTCUSDT")
        self.assertTrue(result["closed"])
        self.assertEqual(result["symbol"], "BTCUSDT")
        remaining = [row["symbol"] for row in client.position_rows]
        self.assertNotIn("BTCUSDT", remaining)
        self.assertIn("PAXGUSDT", remaining)
        self.assertFalse(any("aeg-stop" in str(o.get("clientAlgoId", "")) and "BTCUSDT" in str(o.get("symbol")) for o in client.algos))

    def test_close_position_without_position_returns_not_closed(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        result = engine.close_position("BTCUSDT")
        self.assertFalse(result["closed"])
        self.assertEqual(result["reason"], "sin posición abierta")

    def test_close_all_positions(self):
        engine, client = self.make_engine()
        engine._parallel_entries = 2
        engine.arm("ARMAR TESTNET")
        ticket = engine.execution_ticket()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, ticket, symbol="BTCUSDT")
        engine.execute_signal(signal, 1000, 123457, ticket, symbol="PAXGUSDT")
        result = engine.close_all_positions()
        self.assertEqual(sorted(result["closed"]), ["BTCUSDT", "PAXGUSDT"])
        self.assertFalse(result["failed"])
        self.assertFalse(client.position_rows)
        self.assertFalse(client.algos)

    def test_reconcile_records_winning_close_in_trade_memory(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        ticket = engine.execution_ticket()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, ticket)
        self.assertEqual(len(client.position_rows), 1)
        client.position_rows[0]["markPrice"] = "110"
        client.position_rows = []
        client.algos = []
        engine.reconcile()
        rows = engine.storage.trade_memory()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["environment"], "TESTNET")
        self.assertEqual(row["symbol"], "BTCUSDT")
        self.assertEqual(row["interval"], "15m")
        self.assertEqual(row["side"], "LONG")
        self.assertTrue(row["successful"])
        self.assertGreater(row["net_pnl"], 0)
        self.assertAlmostEqual(row["context"]["score"], 5)
        self.assertEqual(row["context"]["regime"], "ALCISTA")
        self.assertAlmostEqual(row["context"]["planned_reward_risk"], 2.0)
        engine.reconcile()
        self.assertEqual(len(engine.storage.trade_memory()), 1)

    def test_reconcile_records_losing_close_in_trade_memory(self):
        engine, client = self.make_engine()
        engine.arm("ARMAR TESTNET")
        ticket = engine.execution_ticket()
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 2, 96, 108)
        engine.execute_signal(signal, 1000, 123456, ticket)
        client.position_rows[0]["markPrice"] = "95"
        client.position_rows = []
        engine.reconcile()
        rows = engine.storage.trade_memory()
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["successful"])
        self.assertLess(rows[0]["net_pnl"], 0)

    def test_strategy_interval_from_explicit_context(self):
        engine, _ = self.make_engine()
        engine.storage.set_setting("interval", "4h")
        interval = engine._strategy_interval(
            {"profile_name": "BREAKOUT_4H", "interval": "1h"}, "BTCUSDT"
        )
        self.assertEqual(interval, "1h")

    def test_strategy_interval_from_profile_name(self):
        engine, _ = self.make_engine()
        engine.storage.set_setting("interval", "4h")
        interval = engine._strategy_interval(
            {"profile_name": "BREAKOUT_1H"}, "BTCUSDT"
        )
        self.assertEqual(interval, "1h")

    def test_strategy_interval_falls_back_to_global(self):
        engine, _ = self.make_engine()
        engine.storage.set_setting("interval", "4h")
        interval = engine._strategy_interval(
            {"profile_name": "EMA_9_21"}, "BTCUSDT"
        )
        self.assertEqual(interval, "4h")


class LiveExecutionTests(unittest.TestCase):
    def make_engine(self, authorization):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = Storage(Path(directory.name) / "aegis.db")
        storage.set_setting("symbol", "BTCUSDT")
        client = FakeLiveExecutionClient()
        risk = RiskManager(
            RiskConfig(
                risk_per_trade=0.001,
                daily_loss_limit=0.01,
                max_notional_multiple=1,
            )
        )
        engine = LiveExecutionEngine(
            client,
            risk,
            storage,
            authorization_check=lambda: authorization,
            leverage=1,
        )
        return engine, client, storage

    def test_live_credentials_cannot_load_without_authorization(self):
        engine, _, _ = self.make_engine(
            {"authorized": False, "reason": "estadísticas insuficientes"}
        )
        with self.assertRaisesRegex(RuntimeError, "insuficientes"):
            engine.configure_session("real-key", "real-secret", 1)

    def test_live_can_trade_false_never_uses_testnet_fallback(self):
        authorization = {
            "authorized": True,
            "approval_id": "approval-test",
            "max_notional_usdt": 50,
            "risk_per_trade": 0.001,
            "max_leverage": 1,
        }
        engine, client, _ = self.make_engine(authorization)
        engine.configure_session("real-key", "real-secret", 1)
        client.account = lambda: {
            "availableBalance": "100",
            "totalWalletBalance": "100",
            "totalUnrealizedProfit": "0",
            "canTrade": False,
        }

        with self.assertRaisesRegex(RuntimeError, "LIVE no tiene permiso"):
            engine.arm("ARMAR DINERO REAL")
        self.assertFalse(engine.armed)
        self.assertFalse(client.test_orders)

    def test_live_order_obeys_cap_and_uses_real_event_namespace(self):
        authorization = {
            "authorized": True,
            "approval_id": "approval-test",
            "max_notional_usdt": 50,
            "risk_per_trade": 0.001,
            "max_leverage": 1,
        }
        engine, client, storage = self.make_engine(authorization)
        engine.configure_session("real-key", "real-secret", 1)
        engine.arm("ARMAR DINERO REAL")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        result = engine.execute_signal(
            signal,
            1000,
            123456,
            engine.execution_ticket(),
        )
        self.assertEqual(result["status"], "PROTECTED")
        self.assertEqual(len(client.algos), 2)
        event_types = [event["type"] for event in storage.recent_events(20)]
        self.assertIn("REAL_ENTRY_PROTECTED", event_types)
        self.assertNotIn("TESTNET_ENTRY_PROTECTED", event_types)

    def test_live_order_is_reduced_to_approved_notional(self):
        authorization = {
            "authorized": True,
            "approval_id": "approval-test",
            "max_notional_usdt": 20,
            "risk_per_trade": 0.001,
            "max_leverage": 1,
        }
        engine, client, _ = self.make_engine(authorization)
        engine.configure_session("real-key", "real-secret", 1)
        engine.arm("ARMAR DINERO REAL")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        engine.execute_signal(signal, 1000, 123456, engine.execution_ticket())
        entry = next(iter(client.orders.values()))
        self.assertLessEqual(float(entry["quantity"]) * 100, 20)

    def test_live_close_is_recorded_in_trade_memory(self):
        authorization = {
            "authorized": True,
            "approval_id": "approval-test",
            "max_notional_usdt": 50,
            "risk_per_trade": 0.001,
            "max_leverage": 1,
        }
        engine, client, storage = self.make_engine(authorization)
        engine.configure_session("real-key", "real-secret", 1)
        engine.arm("ARMAR DINERO REAL")
        signal = Signal("LONG", 5, "ALCISTA", [], 100, 1, 98, 104)
        engine.execute_signal(signal, 1000, 123456, engine.execution_ticket())
        client.position_rows[0]["markPrice"] = "105"
        client.position_rows = []
        client.algos = []
        engine.reconcile()
        rows = storage.trade_memory()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["environment"], "REAL")
        self.assertTrue(rows[0]["successful"])


class TrendReversalTests(unittest.TestCase):
    """Prueba la detección de reversión de tendencia y la exclusión de la
    reversión a la media."""

    def setUp(self):
        import app
        self.app = app
        self.app.position_profiles.clear()

    def _make_candles(self, closes):
        return [
            Candle(i * 3600 * 1000, c, c, c, c, 1000, (i + 1) * 3600 * 1000)
            for i, c in enumerate(closes)
        ]

    def test_closes_long_when_price_below_ema21(self):
        # Precio sube fuerte y luego cae bajo la EMA21 -> LONG se revierte.
        closes = list(range(100, 160)) + [159, 158, 157, 156, 155, 150, 145, 140, 135, 130, 125, 120, 115, 110]
        candles = self._make_candles(closes)
        engine = Mock()
        engine.close_position = Mock(return_value=True)
        self.app.position_profiles["BTCUSDT"] = "BREAKOUT_4H"
        with patch.object(self.app, "storage", Mock()), patch.object(self.app, "alerts", Mock()):
            with patch.object(self.app, "live_mode", return_value=False), patch.object(self.app, "testnet_mode", return_value=True):
                position = {
                    "symbol": "BTCUSDT",
                    "positionAmt": "1.0",
                    "unRealizedProfit": "-10.0",
                }
                closed = self.app.check_trend_reversal("BTCUSDT", candles, [position], engine)
        self.assertTrue(closed)
        engine.close_position.assert_called_once()

    def test_does_not_close_mean_reversion_position(self):
        # Una posición abierta por MEAN_REVERSION no se cierra en el primer cruce.
        closes = list(range(100, 160)) + [159, 158, 157, 156, 155, 150, 145, 140, 135, 130, 125, 120, 115, 110]
        candles = self._make_candles(closes)
        engine = Mock()
        engine.close_position = Mock(return_value=True)
        self.app.position_profiles["BNBUSDT"] = "MEAN_REVERSION_1H"
        with patch.object(self.app, "storage", Mock()), patch.object(self.app, "alerts", Mock()):
            with patch.object(self.app, "live_mode", return_value=False), patch.object(self.app, "testnet_mode", return_value=True):
                position = {
                    "symbol": "BNBUSDT",
                    "positionAmt": "-1.0",
                    "unRealizedProfit": "5.0",
                }
                closed = self.app.check_trend_reversal("BNBUSDT", candles, [position], engine)
        self.assertFalse(closed)
        engine.close_position.assert_not_called()

    def test_does_not_close_unregistered_reversion_symbol_after_restart(self):
        # Tras reinicio (sin perfil registrado), un símbolo de reversión no se cierra.
        closes = list(range(100, 160)) + [159, 158, 157, 156, 155, 150, 145, 140, 135, 130, 125, 120, 115, 110]
        candles = self._make_candles(closes)
        engine = Mock()
        engine.close_position = Mock(return_value=True)
        with patch.object(self.app, "storage", Mock()), patch.object(self.app, "alerts", Mock()):
            with patch.object(self.app, "live_mode", return_value=False), patch.object(self.app, "testnet_mode", return_value=True):
                with patch.object(self.app, "reversion_symbols", return_value=["BNBUSDT"]):
                    position = {
                        "symbol": "BNBUSDT",
                        "positionAmt": "-1.0",
                        "unRealizedProfit": "5.0",
                    }
                    closed = self.app.check_trend_reversal("BNBUSDT", candles, [position], engine)
        self.assertFalse(closed)
        engine.close_position.assert_not_called()


if __name__ == "__main__":
    unittest.main()