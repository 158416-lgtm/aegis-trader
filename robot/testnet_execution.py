import hashlib
import os
import threading
import time
from datetime import date
from decimal import Decimal
from typing import Callable

from .binance import BinanceAPIError, BinanceClient
from .models import Signal
from .risk import RiskManager
from .storage import Storage
from .strategy import INTERVAL_MS
from .trade_memory import TradeMemory


TERMINAL_ORDER_STATES = {"FILLED", "CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH"}


class ExecutionBlocked(RuntimeError):
    """Una condición operativa esperada impide la entrada (cooldown, límite diario,
    posición abierta). No es un fallo: la estrategia debe continuar con la siguiente
    vela y no detenerse ni desarmarse."""


def client_id(prefix: str, *parts: object) -> str:
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).hexdigest()[:20]
    return f"aeg-{prefix}-{digest}"[:36]


class TestnetExecutionEngine:
    """Motor base seguro; Testnet por defecto y LIVE solo mediante subclase autorizada."""

    def __init__(
        self,
        client: BinanceClient,
        risk: RiskManager,
        storage: Storage,
        enabled: bool = False,
        leverage: int = 2,
        on_state_change: Callable[[], None] | None = None,
        on_alert: Callable[[str, dict], None] | None = None,
        environment: str = "TESTNET",
        authorization_check: Callable[[], dict] | None = None,
    ):
        environment = environment.upper()
        expected_url = (
            BinanceClient.TESTNET_URL if environment == "TESTNET" else BinanceClient.LIVE_URL
        )
        if environment not in {"TESTNET", "LIVE"} or client.base_url != expected_url:
            raise ValueError("El cliente Binance no corresponde al entorno de ejecución")
        if environment == "LIVE" and authorization_check is None:
            raise ValueError("El motor real exige una puerta de autorización")
        self.client = client
        self.risk = risk
        self.storage = storage
        self.enabled = enabled
        self.leverage = max(1, min(int(leverage), 5))
        self._parallel_entries = max(1, int(os.getenv("AEGIS_MAX_PARALLEL_ENTRIES", "1")))
        self.environment = environment
        self._prefix = "TESTNET" if environment == "TESTNET" else "REAL"
        self._snapshot_prefix = "testnet" if environment == "TESTNET" else "real"
        self._authorization_check = authorization_check
        self.armed = False
        self.auto_rearmable = False
        self.emergency_active = False
        self.connected = False
        self.last_reconcile: int | None = None
        self.last_error: str | None = None
        self.last_execution_latency_ms: int | None = None
        self.trade_permission_validation: str | None = None
        self.positions: list[dict] = []
        self.open_orders: list[dict] = []
        self.open_algo_orders: list[dict] = []
        self.account: dict = {}
        self.intents: dict[str, dict] = storage.snapshot(f"{self._snapshot_prefix}_intents") or {}
        cooldown_snapshot = storage.snapshot(f"{self._snapshot_prefix}_cooldown") or {}
        # Cooldown por símbolo: una salida en un par no enfría a los demás.
        # Compatibilidad: si existía un cooldown global (antes de esta versión),
        # se migra al símbolo que aparece en el intent más reciente.
        self._cooldown_by_symbol: dict[str, int] = {}
        global_until = int(cooldown_snapshot.get("until_ms") or 0)
        if global_until and int(time.time() * 1000) < global_until:
            last_symbol = str(cooldown_snapshot.get("symbol") or "")
            if not last_symbol and self.intents:
                last_symbol = str(self.intents[sorted(self.intents)[-1]].get("symbol") or "")
            if last_symbol:
                self._cooldown_by_symbol[last_symbol] = global_until
            else:
                # Sin símbolo identificable: aplica a todos de forma conservadora.
                self._cooldown_by_symbol = {"*": global_until}
        daily_entries = storage.snapshot(f"{self._snapshot_prefix}_daily_entries") or {}
        # Límite diario POR SÍMBOLO: cada par tiene su propio cupo de entradas.
        # Compatibilidad: el snapshot antiguo guardaba {date, count} global; se
        # conserva como referencia pero ya no se usa para bloquear.
        self._daily_entries_by_symbol: dict[str, dict[str, int]] = {}
        # Precio real de salida por símbolo, capturado de los fills de órdenes
        # (avgPrice). Se usa para registrar el PnL correcto cuando una posición
        # se cierra externamente (p. ej. desde la web de Binance), en vez de
        # aproximar con el markPrice del último snapshot de reconciliación.
        self._last_exit_price_by_symbol: dict[str, float] = {}
        # PnL realizado real por símbolo, capturado del campo `rp` (realizedProfit)
        # de los fills de Binance. Es la fuente de verdad del net_pnl cuando está
        # disponible: evita que un cierre ganador se registre como pérdida por
        # usar el markPrice del snapshot (que puede llegar antes que el fill real).
        self._last_exit_realized_by_symbol: dict[str, float] = {}
        stored_by_symbol = daily_entries.get("by_symbol")
        if isinstance(stored_by_symbol, dict):
            for symbol, value in stored_by_symbol.items():
                if isinstance(value, dict) and value.get("date"):
                    self._daily_entries_by_symbol[str(symbol)] = {
                        "date": str(value["date"]),
                        "count": int(value.get("count", 0)),
                    }
        self._daily_entries = {
            "date": str(daily_entries.get("date", "")),
            "count": int(daily_entries.get("count", 0)),
        }
        self._lock = threading.RLock()
        self._operation_lock = threading.RLock()
        self._execution_generation = 0
        self._on_state_change = on_state_change or (lambda: None)
        self._on_alert = on_alert or (lambda _event, _payload: None)
        self._memory = TradeMemory(storage)

    @property
    def configured(self) -> bool:
        return bool(self.client.api_key and self.client.api_secret)

    @property
    def ready(self) -> bool:
        return self.configured and self.enabled and self.connected and self.armed and not self.emergency_active

    def parallel_entries_limit(self) -> int:
        """Límite configurable desde el dashboard (SQLite) o variable de entorno."""
        raw = self.storage.setting("max_parallel_entries", str(self._parallel_entries)).strip()
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return max(1, self._parallel_entries)

    def _usdt_override(self, storage_key: str, env_key: str) -> str:
        """Lee un override opcional del usuario en USDT (0 = desactivado).
        Prioridad: SQLite (dashboard) > variable de entorno > 0."""
        return self.storage.setting(storage_key, os.getenv(env_key, "0")).strip()

    def _symbol_cooldown(self, symbol: str) -> int:
        """Cooldown vigente para un símbolo concreto (0 = sin cooldown)."""
        now_ms = int(time.time() * 1000)
        direct = self._cooldown_by_symbol.get(symbol)
        if direct and now_ms < direct:
            return direct
        global_cooldown = self._cooldown_by_symbol.get("*")
        if global_cooldown and now_ms < global_cooldown:
            return global_cooldown
        return 0

    def status(self) -> dict:
        with self._lock:
            return {
                "configured": self.configured,
                "enabled": self.enabled,
                "connected": self.connected,
                "armed": self.armed,
                "ready": self.ready,
                "emergency_active": self.emergency_active,
                "auto_rearmable": self.auto_rearmable,
                "execution_environment": (
                    "BINANCE_FUTURES_TESTNET"
                    if self.environment == "TESTNET"
                    else "BINANCE_FUTURES_REAL"
                ),
                "leverage": self.leverage,
                "parallel_entries_limit": self.parallel_entries_limit(),
                "last_reconcile": self.last_reconcile,
                "last_error": self.last_error,
                "clock_offset_ms": getattr(self.client, "time_offset_ms", 0),
                "last_execution_latency_ms": self.last_execution_latency_ms,
                "trade_permission_validation": self.trade_permission_validation,
                "positions": self.positions,
                "open_orders": self.open_orders,
                "open_algo_orders": self.open_algo_orders,
                "account": self.account,
            }

    def configure_session(self, api_key: str, api_secret: str, leverage: int) -> None:
        limits = self._require_authorized() if self.environment == "LIVE" else None
        if not api_key or not api_secret:
            raise ValueError(f"La API Key y el secreto {self.environment} son obligatorios")
        if limits and int(leverage) > int(limits["max_leverage"]):
            raise ValueError("El apalancamiento supera el límite real aprobado")
        with self._operation_lock, self._lock:
            self.client.api_key = api_key
            self.client.api_secret = api_secret
            self.leverage = max(1, min(int(leverage), 5))
            self.enabled = True
            self.armed = False
            self.emergency_active = False
            self.connected = False
            self.last_error = None
            self.trade_permission_validation = None
            self._execution_generation += 1

    def clear_session(self) -> None:
        with self._operation_lock, self._lock:
            if self.armed or self.positions or self.open_orders or self.open_algo_orders:
                raise RuntimeError(
                    f"Desarma y limpia posiciones y órdenes {self.environment} antes de desconectar"
                )
            self.enabled = False
            self.connected = False
            self.account = {}
            self.last_error = None
            self.trade_permission_validation = None
            self.client.api_key = ""
            self.client.api_secret = ""
            self._execution_generation += 1

    def arm(self, confirmation: str) -> dict:
        if not self.enabled:
            raise RuntimeError(f"La ejecución {self.environment} no está habilitada")
        if not self.configured:
            raise RuntimeError(f"Faltan credenciales de Binance {self.environment}")
        expected_confirmation = (
            "ARMAR TESTNET" if self.environment == "TESTNET" else "ARMAR DINERO REAL"
        )
        if confirmation != expected_confirmation:
            raise RuntimeError("Confirmación inválida")
        if self.environment == "LIVE":
            self._require_authorized()
        self.reconcile()
        if self.account.get("canTrade"):
            self.trade_permission_validation = "ACCOUNT_FLAG"
        elif self.environment == "TESTNET":
            self._validate_testnet_trade_permission()
        else:
            raise RuntimeError("La cuenta LIVE no tiene permiso para operar")
        if float(self.account.get("availableBalance", 0)) <= 0:
            raise RuntimeError(f"La cuenta {self.environment} no tiene balance disponible")
        if self.client.position_mode():
            raise RuntimeError("Aegis requiere modo unilateral; Hedge Mode no está permitido")
        with self._lock:
            self.armed = True
            self.emergency_active = False
            self._event("ARMED", {"environment": self.environment})
        self._on_state_change()
        return self.status()

    def _validate_testnet_trade_permission(self) -> None:
        """Fallback exclusivo de Testnet ante un canTrade incorrecto de Demo.

        POST /fapi/v1/order/test exige permiso TRADE y valida filtros, pero no
        crea una orden ni una posición. Cualquier rechazo conserva el bloqueo.
        """
        if self.environment != "TESTNET":
            raise RuntimeError("La validación alternativa solo está permitida en Testnet")
        symbol = str(self.storage.setting("symbol", "BTCUSDT"))
        mark_price = self.client.mark_price(symbol)
        quantity = self.client.symbol_rules(symbol).quantity(
            Decimal("0"), Decimal(str(mark_price)), market=True
        )
        try:
            self.client.test_order(
                symbol=symbol,
                side="BUY",
                type="MARKET",
                quantity=quantity,
                newClientOrderId=client_id(
                    "permission", symbol, int(time.time() * 1000)
                ),
            )
        except Exception as error:
            self.trade_permission_validation = None
            raise RuntimeError(
                "Binance Testnet informa canTrade=false y la prueba segura de permiso "
                f"TRADE fue rechazada: {error}"
            ) from error
        self.trade_permission_validation = "TEST_ORDER"
        self._event(
            "TRADE_PERMISSION_VALIDATED",
            {"symbol": symbol, "method": "POST /fapi/v1/order/test"},
        )

    def disarm(self, reason: str = "manual", auto_rearmable: bool = False) -> None:
        """Desarma el motor. Si `auto_rearmable=True`, el supervisor puede
        rearmarlo automáticamente cuando la conexión se recupere (solo desarmes
        por fallos transitorios, nunca los manuales del usuario)."""
        with self._lock:
            self.armed = False
            self.auto_rearmable = bool(auto_rearmable)
            self._execution_generation += 1
            self._event("DISARMED", {"reason": reason, "auto_rearmable": bool(auto_rearmable)})
        self._on_state_change()

    def auto_rearm(self) -> bool:
        """Intenta rearmar el motor automáticamente tras un fallo transitorio.

        Solo procede si el desarme fue marcado como auto-rearmable (timeout u
        otro fallo de red), si la conexión ya responde de nuevo y si todas las
        validaciones de seguridad pasan. Si el usuario desarmó manualmente, esto
        no hace nada y el bot se mantiene desarmado.
        """
        with self._lock:
            if self.armed or not self.auto_rearmable:
                return False
            if not self.enabled or not self.configured:
                return False
        try:
            # Verifica primero que la conexión respondió y las posiciones están
            # protegidas; solo entonces arma de nuevo.
            self.reconcile()
            if not self.account.get("canTrade") and self.environment == "TESTNET":
                self._validate_testnet_trade_permission()
            if float(self.account.get("availableBalance", 0)) <= 0:
                return False
            if self.client.position_mode():
                return False
            with self._lock:
                self.armed = True
                self.auto_rearmable = False
                self.emergency_active = False
                self._event("ARMED", {"environment": self.environment, "auto": True})
            self._on_state_change()
            return True
        except Exception:
            # La conexión aún no está estable: se reintenta en el siguiente ciclo.
            return False

    def execution_ticket(self) -> int:
        with self._lock:
            if not self.ready:
                raise RuntimeError(f"El motor {self.environment} no está listo o armado")
            return self._execution_generation

    def invalidate_pending_execution(self, reason: str) -> None:
        with self._lock:
            self._execution_generation += 1
            self._event("PENDING_EXECUTION_INVALIDATED", {"reason": reason})
        self._on_state_change()

    def _assert_execution_ticket(self, ticket: int | None) -> None:
        with self._lock:
            if ticket is None or ticket != self._execution_generation or not self.ready:
                raise RuntimeError("La señal fue invalidada por pausa, desarmado o emergencia")

    def _save_intents(self) -> None:
        self.storage.save_snapshot(f"{self._snapshot_prefix}_intents", self.intents)

    def _event(self, suffix: str, payload: dict) -> None:
        self.storage.event(f"{self._prefix}_{suffix}", payload)

    def _alert(self, suffix: str, payload: dict) -> None:
        self._on_alert(f"{self._prefix}_{suffix}", payload)

    def _require_authorized(self) -> dict:
        if self.environment != "LIVE":
            return {}
        if self._authorization_check is None:
            raise RuntimeError("La puerta de producción no está disponible")
        limits = self._authorization_check()
        if not limits.get("authorized"):
            raise RuntimeError(str(limits.get("reason", "Producción real bloqueada")))
        return limits

    def _active_entry_count(self) -> int:
        return sum(
            1
            for item in self.intents.values()
            if item.get("status") in {"ENTRY_ACCEPTED", "PROTECTED"}
            and not item.get("trade_recorded")
        )

    def _has_position_on_symbol(self, symbol: str) -> bool:
        """¿Ya hay una entrada activa en este símbolo (de cualquier lado)?

        Un motor de margen unilateral no puede mantener LONG y SHORT a la vez en
        el mismo par: una segunda entrada en dirección opuesta cerraría/reduciría
        la primera, operando contra uno mismo. El límite de posiciones paralelas
        se reparte entre símbolos distintos, nunca en el mismo par."""
        return any(
            item.get("symbol") == symbol
            and item.get("status") in {"ENTRY_ACCEPTED", "PROTECTED"}
            and not item.get("trade_recorded")
            for item in self.intents.values()
        )

    def _entries_available(self, symbol: str) -> bool:
        today = date.today().isoformat()
        entry = self._daily_entries_by_symbol.get(symbol)
        if not entry or entry["date"] != today:
            entry = {"date": today, "count": 0}
            self._daily_entries_by_symbol[symbol] = entry
        maximum = int(getattr(self.risk.config, "max_entries_per_day", 0))
        return maximum <= 0 or entry["count"] < maximum

    def _mark_entry_placed(self, symbol: str) -> None:
        today = date.today().isoformat()
        entry = self._daily_entries_by_symbol.get(symbol)
        if not entry or entry["date"] != today:
            entry = {"date": today, "count": 0}
            self._daily_entries_by_symbol[symbol] = entry
        entry["count"] += 1
        self.storage.save_snapshot(
            f"{self._snapshot_prefix}_daily_entries",
            {
                "date": today,
                "by_symbol": self._daily_entries_by_symbol,
            },
        )

    def _apply_exit_cooldown(
        self,
        symbol: str,
        closed_at_ms: int,
        previous_algo_orders: list[dict],
        current_algo_orders: list[dict],
    ) -> None:
        """Aplica cooldown por símbolo solo si la posición salió por STOP real.

        Un cierre manual (con ganancia o no) o un take-profit no enfrían: el
        cooldown existe para evitar volver a entrar justo tras una pérdida por
        stop. Cada símbolo enfriado es independiente del resto."""
        intent = next(
            (
                item
                for item in reversed(list(self.intents.values()))
                if item.get("symbol") == symbol
                and item.get("status") in {"ENTRY_ACCEPTED", "PROTECTED"}
            ),
            None,
        )
        if not intent:
            return
        reason = self._protection_exit_reason(
            symbol, intent, previous_algo_orders, current_algo_orders
        )
        if reason != "STOP":
            # TARGET, cierre manual o motivo ambiguo: no se enfría.
            return
        candles = int(intent.get("cooldown_after_stop") or 0)
        interval = str(intent.get("interval") or self.storage.setting("interval", "15m"))
        if candles > 0 and interval in INTERVAL_MS:
            until_ms = closed_at_ms + INTERVAL_MS[interval] * candles
            self._cooldown_by_symbol[symbol] = until_ms
            self.storage.save_snapshot(
                f"{self._snapshot_prefix}_cooldown_{symbol}",
                {"until_ms": until_ms, "symbol": symbol},
            )
            self._event(
                "EXIT_COOLDOWN_ACTIVATED",
                {
                    "symbol": symbol,
                    "interval": interval,
                    "candles": candles,
                    "until_ms": until_ms,
                },
            )

    def _record_intent_close(
        self,
        intent: dict,
        exit_price: float,
        reason: str,
        closed_at_ms: int,
        realized_pnl: float | None = None,
    ) -> None:
        side = str(intent.get("side"))
        entry_price = Decimal(str(intent.get("entry_price") or "0"))
        quantity = Decimal(str(intent.get("quantity") or "0"))
        if entry_price == 0 or exit_price == 0 or not quantity:
            return
        direction = Decimal(1 if side == "LONG" else -1)
        gross = (Decimal(str(exit_price)) - entry_price) * quantity * direction
        fees = (entry_price + Decimal(str(exit_price))) * quantity * Decimal(
            str(self.risk.config.fee_rate)
        )
        # El PnL real de Binance (rp) es la fuente de verdad cuando está disponible:
        # incluye el precio exacto de salida y comisiones. Evita registrar una
        # ganancia como pérdida cuando el snapshot usó el markPrice.
        net_pnl = float(realized_pnl) if realized_pnl is not None else float(gross - fees)
        trade = {
            "side": side,
            "entry": float(entry_price),
            "exit": exit_price,
            "exit_trigger": exit_price,
            "quantity": float(quantity),
            "net_pnl": net_pnl,
            "reason": reason,
            "opened_at": int(intent.get("created_at") or 0),
            "closed_at": closed_at_ms,
            "symbol": str(intent.get("symbol", "")),
            "interval": str(intent.get("interval") or self.storage.setting("interval", "15m")),
            "entry_context": dict(intent.get("entry_context") or {}),
        }
        intent["trade_recorded"] = True
        self._save_intents()
        if self._memory.remember(trade, environment=self._prefix):
            self._event(
                "TRADE_REMEMBERED",
                {
                    "symbol": trade["symbol"],
                    "side": side,
                    "reason": reason,
                    "net_pnl": net_pnl,
                    "interval": trade["interval"],
                },
            )

    def _remember_closed_position(
        self,
        symbol: str,
        position: dict,
        closed_at_ms: int,
        previous_algo_orders: list[dict],
        current_algo_orders: list[dict],
    ) -> None:
        """Registra cada entrada no consumida que desapareció por completo de la
        cuenta (cierre total de la posición).

        Usa el precio real de salida capturado de los fills (avgPrice) cuando
        está disponible — así el PnL es correcto aunque el cierre se haya hecho
        externamente (web). Si no hay precio capturado, cae al markPrice del
        snapshot como aproximación."""
        captured = self._last_exit_price_by_symbol.pop(symbol, None)
        mark_price = float(
            position.get("markPrice") or position.get("entryPrice") or 0
        )
        exit_price = captured if captured and captured > 0 else mark_price
        if not exit_price:
            return
        for intent in list(self.intents.values()):
            if intent.get("trade_recorded") or intent.get("symbol") != symbol:
                continue
            if intent.get("status") not in {"ENTRY_ACCEPTED", "PROTECTED"}:
                continue
            reason = (
                self._protection_exit_reason(
                    symbol, intent, previous_algo_orders, current_algo_orders
                )
                or "MANUAL"
            )
            self._record_intent_close(intent, exit_price, reason, closed_at_ms)

    @staticmethod
    def _protection_exit_reason(
        symbol: str,
        intent: dict,
        previous_algo_orders: list[dict],
        current_algo_orders: list[dict],
    ) -> str | None:
        """Determina qué protección se consumió comparando las órdenes condicionales
        de la reconciliación anterior y la actual: STOP si desapareció el
        STOP_MARKET, TARGET si desapareció el TAKE_PROFIT_MARKET, None si es
        ambiguo (se trata de forma conservadora como STOP)."""
        previous = {
            str(item.get("clientAlgoId", ""))
            for item in previous_algo_orders
            if str(item.get("symbol")) == symbol
        }
        current = {
            str(item.get("clientAlgoId", ""))
            for item in current_algo_orders
            if str(item.get("symbol")) == symbol
        }
        stop_id = str(intent.get("stop_client_id") or "")
        target_id = str(intent.get("target_client_id") or "")
        stop_consumed = stop_id in previous and stop_id not in current
        target_consumed = target_id in previous and target_id not in current
        if stop_consumed and not target_consumed:
            return "STOP"
        if target_consumed and not stop_consumed:
            return "TARGET"
        return None

    def _strategy_interval(self, strategy_context: dict | None, symbol: str | None) -> str:
        """Devuelve el intervalo REAL de la estrategia que generó la señal.

        El intervalo global del mercado (storage setting 'interval') puede diferir
        del intervalo de la estrategia (p. ej. ruptura de BTC en 1h con el gráfico
        principal en 4h). Registrar el intervalo global en el intent distorsiona el
        historial y la memoria estadística. Prioridad:
        1. `interval` explícito en strategy_context (lo añaden las estrategias EMA)
        2. Intervalo derivado del `profile_name` (BREAKOUT_1H -> 1h, EMA_5_13 -> usa
           el intervalo del contexto de entrada si está)
        3. Intervalo global como último recurso"""
        if strategy_context:
            explicit = str(strategy_context.get("interval") or "").strip()
            if explicit:
                return explicit
            profile = str(strategy_context.get("profile_name") or "").strip()
            for interval in INTERVAL_MS:
                marker = f"_{interval.upper()}"
                if marker in profile:
                    return interval
        return str(self.storage.setting("interval", "15m"))

    def _apply_trailing_stops(self) -> None:
        """Mueve el stop alojado en Binance cuando la posición avanza (opcional)."""
        positions = list(self.positions)
        algo_orders = list(self.open_algo_orders)
        for position in positions:
            symbol = str(position.get("symbol"))
            position_side = "LONG" if Decimal(str(position.get("positionAmt", "0"))) > 0 else "SHORT"
            intent = next(
                (
                    item
                    for item in reversed(list(self.intents.values()))
                    if item.get("symbol") == symbol
                    and item.get("side") == position_side
                    and item.get("status") in {"ENTRY_ACCEPTED", "PROTECTED"}
                ),
                None,
            )
            if not intent:
                continue
            trailing = intent.get("trailing") or {}
            if not trailing.get("enabled"):
                continue
            activation_atr = float(trailing.get("activation_atr") or 0)
            distance_atr = float(trailing.get("distance_atr") or 0)
            atr = float(intent.get("atr") or 0)
            entry = float(intent.get("entry_price") or 0)
            if activation_atr <= 0 or distance_atr <= 0 or atr <= 0 or entry <= 0:
                continue
            mark = float(position.get("markPrice") or position.get("entryPrice") or 0)
            if mark <= 0:
                continue
            current = next(
                (
                    item
                    for item in algo_orders
                    if str(item.get("symbol")) == symbol and "STOP" in str(item.get("type") or item.get("orderType") or "")
                ),
                None,
            )
            current_price = float(current.get("triggerPrice") or 0) if current else 0
            if intent["side"] == "LONG":
                if mark < entry + activation_atr * atr:
                    continue
                new_price = max(mark - distance_atr * atr, float(intent.get("stop") or 0))
                improved = new_price > current_price + atr * 0.3
            else:
                if mark > entry - activation_atr * atr:
                    continue
                new_price = min(mark + distance_atr * atr, float(intent.get("stop") or 0))
                improved = current_price > 0 and new_price < current_price - atr * 0.3
            if not improved:
                continue
            try:
                rules = self.client.symbol_rules(symbol)
                trigger = rules.price(new_price, round_up=intent["side"] == "SHORT")
                self.client.cancel_algo_order(symbol, intent["stop_client_id"])
                self.client.new_algo_order(
                    algoType="CONDITIONAL",
                    symbol=symbol,
                    side="SELL" if intent["side"] == "LONG" else "BUY",
                    closePosition=True,
                    workingType="MARK_PRICE",
                    priceProtect=True,
                    type="STOP_MARKET",
                    triggerPrice=trigger,
                    clientAlgoId=intent["stop_client_id"],
                )
                intent["stop"] = new_price
                self._save_intents()
                self._event(
                    "TRAILING_STOP_MOVED",
                    {"symbol": symbol, "side": intent["side"], "new_stop": new_price},
                )
            except Exception as error:
                self.disarm(f"trailing stop falló: {error}", auto_rearmable=True)
                self.last_error = f"Trailing stop: {error}"
                self._alert("TRAILING_STOP_FAILED", {"symbol": symbol, "error": str(error)})
                return

    def _query_or_place_entry(self, params: dict) -> dict:
        symbol = params["symbol"]
        order_id = params["newClientOrderId"]
        try:
            existing = self.client.query_order(symbol, order_id)
            if existing.get("status") not in {"CANCELED", "EXPIRED", "REJECTED"}:
                return existing
        except BinanceAPIError as error:
            if error.code not in {-2013, -2011}:
                raise
        try:
            return self.client.new_order(**params)
        except Exception as placement_error:
            # Un timeout no prueba que la orden falló. Consultar antes de cualquier reintento.
            try:
                return self.client.query_order(symbol, order_id)
            except Exception as query_error:
                self.disarm("estado de orden desconocido", auto_rearmable=True)
                raise RuntimeError(
                    f"Estado desconocido para {order_id}; ejecución desarmada. "
                    f"Colocación: {placement_error}; consulta: {query_error}"
                ) from placement_error

    def _place_protection(self, intent: dict) -> None:
        symbol = intent["symbol"]
        opposite = "SELL" if intent["side"] == "LONG" else "BUY"
        rules = self.client.symbol_rules(symbol)
        stop_price = rules.price(intent["stop"], round_up=intent["side"] == "SHORT")
        target_price = rules.price(intent["target"], round_up=intent["side"] == "LONG")
        common = {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": opposite,
            "closePosition": True,
            "workingType": "MARK_PRICE",
            "priceProtect": True,
        }
        created: list[str] = []
        try:
            self.client.new_algo_order(
                **common,
                type="STOP_MARKET",
                triggerPrice=stop_price,
                clientAlgoId=intent["stop_client_id"],
            )
            created.append(intent["stop_client_id"])
            self.client.new_algo_order(
                **common,
                type="TAKE_PROFIT_MARKET",
                triggerPrice=target_price,
                clientAlgoId=intent["target_client_id"],
            )
            created.append(intent["target_client_id"])
        except Exception:
            try:
                self.client.cancel_all_algo_orders(symbol)
            except Exception:
                for algo_id in created:
                    try:
                        self.client.cancel_algo_order(symbol, algo_id)
                    except Exception:
                        pass
            self._close_symbol_position(symbol, "protection_failed")
            self.disarm("falló la protección de la posición")
            raise

    def execute_signal(
        self,
        signal: Signal,
        equity: float,
        candle_close_time: int,
        execution_ticket: int | None = None,
        strategy_context: dict | None = None,
        symbol: str | None = None,
    ) -> dict | None:
        with self._operation_lock:
            return self._execute_signal(
                signal, equity, candle_close_time, execution_ticket, strategy_context, symbol
            )

    def metrics(self) -> dict:
        """Resumen operativo del motor para el dashboard."""
        statuses: dict[str, int] = {}
        for intent in self.intents.values():
            statuses[str(intent.get("status"))] = statuses.get(str(intent.get("status")), 0) + 1
        return {
            "total_entries": len(self.intents),
            "by_status": statuses,
            "cooldown_until": self._symbol_cooldown(self.storage.setting("symbol", "BTCUSDT")),
            "cooldown_by_symbol": {
                symbol: until
                for symbol, until in self._cooldown_by_symbol.items()
                if until and int(time.time() * 1000) < until
            },
            "daily_entries_by_symbol": self._daily_entries_by_symbol,
            "last_reconcile": self.last_reconcile,
            "ready": self.ready,
        }

    def _execute_signal(
        self,
        signal: Signal,
        equity: float,
        candle_close_time: int,
        execution_ticket: int | None,
        strategy_context: dict | None = None,
        symbol: str | None = None,
    ) -> dict | None:
        if signal.action not in {"LONG", "SHORT"}:
            return None
        live_limits = self._require_authorized() if self.environment == "LIVE" else None
        if signal.stop is None or signal.target is None:
            raise RuntimeError("La señal no contiene stop y objetivo")
        self._assert_execution_ticket(execution_ticket)
        if self.environment == "LIVE":
            self._require_authorized()
        # Estado remoto fresco antes de entrar: cierra la ventana entre la última
        # reconciliación (hasta 20-60 s atrás) y la ejecución, evitando entradas
        # duplicadas si la posición cambió mientras tanto.
        self._reconcile()
        self._assert_execution_ticket(execution_ticket)
        if self.environment == "LIVE":
            live_limits = self._require_authorized()
        symbol = str(symbol or self.storage.setting("symbol", "BTCUSDT")).upper()
        with self._lock:
            parallel_limit = self.parallel_entries_limit()
            if self._has_position_on_symbol(symbol):
                raise ExecutionBlocked(
                    f"Ya existe una posición en {symbol}: el motor unilateral no "
                    "opera dos direcciones a la vez en el mismo par"
                )
            if self._active_entry_count() >= parallel_limit:
                raise ExecutionBlocked(
                    f"Límite de {parallel_limit} posición{'es' if parallel_limit != 1 else ''} simultánea{'s' if parallel_limit != 1 else ''} alcanzado"
                )
            wallet_balance = float(self.account.get("totalWalletBalance", equity))
        daily_risk = self.storage.snapshot(f"{self._snapshot_prefix}_daily_risk") or {}
        today = date.today().isoformat()
        baseline = (
            float(daily_risk.get("start_equity", wallet_balance))
            if daily_risk.get("date") == today
            else wallet_balance
        )
        permitted, reason = self.risk.permits(wallet_balance, baseline, False)
        if not permitted:
            raise ExecutionBlocked(reason)
        symbol_cooldown = self._symbol_cooldown(symbol)
        if symbol_cooldown and int(time.time() * 1000) < symbol_cooldown:
            raise ExecutionBlocked(
                f"Cooldown tras salida activo en {symbol} hasta {symbol_cooldown}"
            )
        if not self._entries_available(symbol):
            raise ExecutionBlocked(f"Límite diario de entradas alcanzado en {symbol}")

        rules = self.client.symbol_rules(symbol)
        quantity, risk_budget = self.risk.position_size(equity, signal)
        sizing_price = signal.price
        if live_limits:
            sizing_price = float(self.client.mark_price(symbol))
            # Reserva 2% bajo el límite aprobado para variación entre marca y fill.
            capped_quantity = (
                float(live_limits["max_notional_usdt"]) * 0.98 / sizing_price
            )
            quantity = min(quantity, capped_quantity)
        else:
            # El nocional no puede superar el margen disponible: con apalancamiento
            # 1x, un nocional de 2x el saldo falla con "Margin is insufficient".
            margin_cap = equity * self.leverage * 0.95 / sizing_price
            quantity = min(quantity, margin_cap)
        normalized_quantity = rules.quantity(quantity, sizing_price, market=True)
        if live_limits:
            notional = Decimal(normalized_quantity) * Decimal(str(sizing_price))
            if notional > Decimal(str(live_limits["max_notional_usdt"])):
                raise RuntimeError("La orden excede el límite nominal real aprobado")
            if self.leverage > int(live_limits["max_leverage"]):
                raise RuntimeError("El apalancamiento excede el límite real aprobado")
            if self.risk.config.risk_per_trade > float(live_limits["risk_per_trade"]):
                raise RuntimeError("El riesgo configurado excede el límite real aprobado")
        normalized_risk = (
            Decimal(normalized_quantity)
            * abs(Decimal(str(signal.price)) - Decimal(str(signal.stop)))
        )
        if normalized_risk > Decimal(str(risk_budget)) * Decimal("1.05"):
            raise RuntimeError(
                "La cantidad mínima del contrato excede el riesgo permitido; operación rechazada"
            )
        entry_id = client_id("entry", symbol, candle_close_time, signal.action)
        trailing = dict((strategy_context or {}).get("trailing") or {})
        # Overrides opcionales del usuario en USDT: si están configurados, se
        # convierten a precios objetivo y reemplazan los cálculos automáticos del
        # bot (stop a 2 ATR y objetivo a 2:1). Si están en 0, se usan los del bot.
        stop_usdt = float(self._usdt_override("stop_loss_usdt", "AEGIS_STOP_LOSS_USDT"))
        target_usdt = float(self._usdt_override("take_profit_usdt", "AEGIS_TAKE_PROFIT_USDT"))
        quantity_decimal = Decimal(str(normalized_quantity))
        direction = Decimal(1 if signal.action == "LONG" else -1)
        user_stop = signal.stop
        user_target = signal.target
        if stop_usdt > 0 and quantity_decimal > 0:
            distance = Decimal(str(stop_usdt)) / quantity_decimal
            user_stop = float(Decimal(str(signal.price)) - direction * distance)
        if target_usdt > 0 and quantity_decimal > 0:
            distance = Decimal(str(target_usdt)) / quantity_decimal
            user_target = float(Decimal(str(signal.price)) + direction * distance)
        intent = {
            "environment": self.environment,
            "symbol": symbol,
            "side": signal.action,
            "quantity": normalized_quantity,
            "stop": user_stop,
            "target": user_target,
            "risk_usdt": risk_budget,
            "candle_close_time": candle_close_time,
            "entry_client_id": entry_id,
            "stop_client_id": client_id("stop", entry_id),
            "target_client_id": client_id("take", entry_id),
            "status": "PLACING_ENTRY",
            "created_at": int(time.time() * 1000),
            "interval": self._strategy_interval(strategy_context, symbol),
            "cooldown_after_stop": int((strategy_context or {}).get("cooldown_after_stop") or 0),
            "atr": float(signal.atr or 0),
            "trailing": {
                "enabled": bool(trailing.get("enabled", False)),
                "activation_atr": float(trailing.get("activation_atr") or 0),
                "distance_atr": float(trailing.get("distance_atr") or 0),
            },
            "entry_context": {
                "score": float(signal.score or 0),
                "regime": signal.regime,
                "reasons": list(signal.reasons),
                "signal_price": float(signal.price or 0),
                "atr": float(signal.atr or 0),
                "atr_percent": (
                    float(signal.atr or 0) / float(signal.price or 0)
                    if signal.price
                    else 0.0
                ),
                "planned_reward_risk": (
                    abs(float(user_target) - float(signal.price))
                    / abs(float(signal.price) - float(user_stop))
                    if user_stop != signal.price
                    else 0.0
                ),
                "stop_loss_usdt": stop_usdt,
                "take_profit_usdt": target_usdt,
                **dict(strategy_context or {}),
            },
        }
        if live_limits:
            intent["approval_id"] = live_limits["approval_id"]
            intent["approved_limits"] = {
                "max_notional_usdt": live_limits["max_notional_usdt"],
                "risk_per_trade": live_limits["risk_per_trade"],
                "max_leverage": live_limits["max_leverage"],
            }
        with self._lock:
            self.intents[entry_id] = intent
            self._save_intents()

        try:
            started = time.monotonic()
            self.client.sync_time()
            try:
                self.client.change_margin_type(symbol, "ISOLATED")
            except BinanceAPIError as error:
                if error.code != -4046:  # "No need to change margin type."
                    raise
            self.client.change_leverage(symbol, self.leverage)
            self._assert_execution_ticket(execution_ticket)
            if self.environment == "LIVE":
                self._require_authorized()
            order = self._query_or_place_entry(
                {
                    "symbol": symbol,
                    "side": "BUY" if signal.action == "LONG" else "SELL",
                    "type": "MARKET",
                    "quantity": normalized_quantity,
                    "newClientOrderId": entry_id,
                    "newOrderRespType": "RESULT",
                }
            )
            intent["status"] = "ENTRY_ACCEPTED"
            intent["binance_order_id"] = order.get("orderId")
            intent["entry_price"] = float(order.get("avgPrice") or signal.price)
            self._save_intents()
            self._mark_entry_placed(symbol)
            self._place_protection(intent)
            intent["status"] = "PROTECTED"
            self._save_intents()
            self._event("ENTRY_PROTECTED", intent)
            self._alert("ENTRY_PROTECTED", intent)
            self.last_execution_latency_ms = int((time.monotonic() - started) * 1000)
        except Exception as error:
            intent["status"] = "FAILED"
            intent["error"] = str(error)
            self._save_intents()
            self._event("ENTRY_FAILED", intent)
            self._alert("ENTRY_FAILED", {"symbol": symbol, "error": str(error)})
            raise
        # La orden y sus dos protecciones ya fueron aceptadas. Una lectura de
        # reconciliación que falle ahora no puede convertir esa ejecución real
        # en un falso ENTRY_FAILED. El propio reconcile deja el motor desarmado
        # y desconectado hasta poder comprobar nuevamente el estado remoto.
        try:
            self.reconcile()
        except Exception as error:
            intent["status"] = "PROTECTED_RECONCILE_PENDING"
            intent["reconcile_error"] = str(error)
            self._save_intents()
            self._event(
                "ENTRY_RECONCILE_PENDING",
                {
                    "symbol": symbol,
                    "entry_client_id": entry_id,
                    "error": str(error),
                },
            )
            self._alert(
                "ENTRY_RECONCILE_PENDING",
                {"symbol": symbol, "error": str(error)},
            )
        return intent

    def _close_symbol_position(self, symbol: str, reason: str) -> dict | None:
        positions = self.client.positions(symbol)
        position = next(
            (item for item in positions if Decimal(str(item.get("positionAmt", "0"))) != 0),
            None,
        )
        if not position:
            return None
        amount = Decimal(str(position["positionAmt"]))
        side = "SELL" if amount > 0 else "BUY"
        rules = self.client.symbol_rules(symbol)
        mark_price = Decimal(str(position.get("markPrice") or position.get("entryPrice") or "1"))
        quantity = rules.quantity(abs(amount), mark_price, market=True)
        return self._query_or_place_entry(
            {
                "symbol": symbol,
                "side": side,
                "type": "MARKET",
                "quantity": quantity,
                "reduceOnly": True,
                "newClientOrderId": client_id("close", symbol, reason, int(time.time() // 10)),
                "newOrderRespType": "RESULT",
            }
        )

    def cancel_order(self, symbol: str, identifier: str, algo: bool = False) -> dict:
        with self._operation_lock:
            if not symbol or not identifier:
                raise ValueError("Faltan símbolo o identificador de la orden")
            result = (
                self.client.cancel_algo_order(symbol, identifier)
                if algo
                else self.client.cancel_order(symbol, identifier)
            )
            self._event(
                "ORDER_CANCELED",
                {"symbol": symbol, "client_id": identifier, "order_type": "ALGO" if algo else "REGULAR"},
            )
            self._reconcile()
            return result

    def close_position(self, symbol: str, reason: str = "manual") -> dict:
        """Cierra manualmente la posición de un símbolo: cancela sus protecciones
        (stop/objetivo) y envía una orden de mercado de reducción."""
        with self._operation_lock:
            if not symbol:
                raise ValueError("Falta el símbolo a cerrar")
            if not self.configured:
                raise RuntimeError(f"{self.environment} no está configurado")
            try:
                self.client.cancel_all_algo_orders(symbol)
            except BinanceAPIError as error:
                if error.code not in {-2011, -2013}:
                    raise
            result = self._close_symbol_position(symbol, reason)
            if result is None:
                self._reconcile()
                return {"symbol": symbol, "closed": False, "reason": "sin posición abierta"}
            self._reconcile()
            self._event(
                "POSITION_CLOSED",
                {"symbol": symbol, "reason": reason, "order_id": result.get("orderId")},
            )
            self._alert("POSITION_CLOSED", {"symbol": symbol, "reason": reason})
            return {"symbol": symbol, "closed": True, "order_id": result.get("orderId")}

    def close_all_positions(self, reason: str = "manual") -> dict:
        """Cierra todas las posiciones abiertas una a una, sin exigir confirmación
        de emergencia (para el botón 'cerrar todas' del dashboard)."""
        with self._operation_lock:
            if not self.configured:
                raise RuntimeError(f"{self.environment} no está configurado")
            try:
                self.reconcile()
            except Exception:
                pass
            symbols = {
                str(item.get("symbol"))
                for item in self.positions + self.open_orders + self.open_algo_orders
                if item.get("symbol")
            }
            closed: list[str] = []
            failed: list[str] = []
            for symbol in sorted(symbols):
                try:
                    self.client.cancel_all_algo_orders(symbol)
                except BinanceAPIError as error:
                    if error.code not in {-2011, -2013}:
                        failed.append(f"{symbol}: {error}")
                        continue
                try:
                    if self._close_symbol_position(symbol, reason):
                        closed.append(symbol)
                except Exception as error:
                    failed.append(f"{symbol}: {error}")
            try:
                self.reconcile()
            except Exception:
                pass
            payload = {"closed": closed, "failed": failed}
            self._event("POSITIONS_CLOSED_ALL", payload)
            self._alert("POSITIONS_CLOSED_ALL", payload)
            return payload

    def emergency_stop(self, confirmation: str) -> dict:
        expected = "CERRAR TESTNET" if self.environment == "TESTNET" else "CERRAR TODO REAL"
        if confirmation != expected:
            raise RuntimeError("Confirmación de emergencia inválida")
        if not self.configured:
            raise RuntimeError(f"{self.environment} no está configurado")
        # Invalida señales antes de esperar una operación de red que ya esté en curso.
        with self._lock:
            self.armed = False
            self.emergency_active = True
            self._execution_generation += 1
        with self._operation_lock:
            return self._emergency_stop(confirmation)

    def _emergency_stop(self, confirmation: str) -> dict:
        errors: list[str] = []
        try:
            self.reconcile()
        except Exception as error:
            errors.append(f"reconcile: {error}")
        symbols = {
            str(item.get("symbol"))
            for item in self.positions + self.open_orders + self.open_algo_orders
            if item.get("symbol")
        }
        symbols.add(self.storage.setting("symbol", "BTCUSDT"))
        for symbol in sorted(symbols):
            for operation in (self.client.cancel_all_orders, self.client.cancel_all_algo_orders):
                try:
                    operation(symbol)
                except BinanceAPIError as error:
                    if error.code not in {-2011, -2013}:
                        errors.append(f"{symbol}: {error}")
                except Exception as error:
                    errors.append(f"{symbol}: {error}")
            try:
                self._close_symbol_position(symbol, "emergency")
            except Exception as error:
                errors.append(f"{symbol} cierre: {error}")
        try:
            self.reconcile()
        except Exception as error:
            errors.append(f"reconcile final: {error}")
        payload = {"completed": not errors, "errors": errors, "symbols": sorted(symbols)}
        self._event("EMERGENCY_STOP", payload)
        self._alert("EMERGENCY_STOP", payload)
        self._on_state_change()
        return payload

    def reconcile(self) -> dict:
        with self._operation_lock:
            return self._reconcile()

    def _reconcile_remote(self) -> tuple[dict, list[dict], list[dict], list[dict]]:
        self.client.sync_time()
        account = self.client.account()
        positions = self.client.positions()
        orders = self.client.open_orders()
        algo_orders = self.client.open_algo_orders()
        return account, positions, orders, algo_orders

    def _reconcile(self) -> dict:
        if not self.configured:
            raise RuntimeError(f"{self.environment} no está configurado")
        previous_positions = list(self.positions)
        previous_algo_orders = list(self.open_algo_orders)
        try:
            # Los fallos transitorios de red (SSL, read timeout) se reintentan;
            # el código -1021 (timestamp fuera de recvWindow) también se reintenta
            # con una sincronización de reloj fresca: el endpoint demo puede
            # devolverlo de forma esporádica aunque el reloj local esté sano.
            # Solo un fallo persistente desarma el motor.
            network_error: BinanceAPIError | None = None
            account = positions = orders = algo_orders = None
            for attempt in range(3):
                try:
                    account, positions, orders, algo_orders = self._reconcile_remote()
                    break
                except BinanceAPIError as error:
                    network_error = error
                    transient_timestamp = error.code == -1021
                    if (error.http_status is not None and not transient_timestamp) or attempt >= 2:
                        break
                    time.sleep(2)
            if account is None:
                raise network_error or RuntimeError("Reconciliación sin datos remotos")
            nonzero = [
                item for item in positions if Decimal(str(item.get("positionAmt", "0"))) != 0
            ]
            with self._lock:
                self.positions = nonzero
                self.open_orders = orders
                self.open_algo_orders = algo_orders
                self.account = {
                    "availableBalance": float(account.get("availableBalance", 0)),
                    "totalWalletBalance": float(account.get("totalWalletBalance", 0)),
                    "totalUnrealizedProfit": float(account.get("totalUnrealizedProfit", 0)),
                    "canTrade": bool(account.get("canTrade", False)),
                }
                self.connected = True
                self.last_error = None
                self.last_reconcile = int(time.time() * 1000)
            for position in previous_positions:
                symbol = str(position.get("symbol"))
                if symbol and all(str(item.get("symbol")) != symbol for item in nonzero):
                    closed_at = int(time.time() * 1000)
                    self._apply_exit_cooldown(
                        symbol, closed_at, previous_algo_orders, algo_orders
                    )
                    self._remember_closed_position(
                        symbol, position, closed_at, previous_algo_orders, algo_orders
                    )
            # Cierres parciales: una protección consumida sin cerrar la posición completa.
            # Cada entrada tiene su propio stop/target; cuando uno de ellos desaparece
            # del libro remoto (se ejecutó), se registra esa entrada individualmente.
            for intent in list(self.intents.values()):
                if intent.get("trade_recorded") or intent.get("status") not in {
                    "ENTRY_ACCEPTED",
                    "PROTECTED",
                }:
                    continue
                symbol = str(intent.get("symbol", ""))
                if not symbol:
                    continue
                stop_id = str(intent.get("stop_client_id") or "")
                target_id = str(intent.get("target_client_id") or "")
                prev_ids = {
                    str(item.get("clientAlgoId", ""))
                    for item in previous_algo_orders
                    if str(item.get("symbol")) == symbol
                }
                curr_ids = {
                    str(item.get("clientAlgoId", ""))
                    for item in algo_orders
                    if str(item.get("symbol")) == symbol
                }
                if stop_id and stop_id in prev_ids and stop_id not in curr_ids:
                    self._record_intent_close(
                        intent, float(intent["stop"]), "STOP", int(time.time() * 1000)
                    )
                elif target_id and target_id in prev_ids and target_id not in curr_ids:
                    self._record_intent_close(
                        intent, float(intent["target"]), "TARGET", int(time.time() * 1000)
                    )
            daily_risk = self.storage.snapshot(f"{self._snapshot_prefix}_daily_risk") or {}
            today = date.today().isoformat()
            if daily_risk.get("date") != today:
                self.storage.save_snapshot(
                    f"{self._snapshot_prefix}_daily_risk",
                    {
                        "date": today,
                        "start_equity": float(account.get("totalWalletBalance", 0)),
                    },
                )

            protection_types: dict[str, set[str]] = {}
            for item in algo_orders:
                symbol = str(item.get("symbol", ""))
                order_type = str(
                    item.get("type")
                    or item.get("orderType")
                    or item.get("origType")
                    or item.get("algoType")
                    or ""
                )
                protection_types.setdefault(symbol, set()).add(order_type)
            protected_symbols = {
                symbol
                for symbol, types in protection_types.items()
                if {"STOP_MARKET", "TAKE_PROFIT_MARKET"}.issubset(types)
            }
            unprotected = [
                str(item["symbol"]) for item in nonzero if str(item["symbol"]) not in protected_symbols
            ]
            recovered: list[str] = []
            for symbol in list(unprotected):
                intent = next(
                    (
                        item
                        for item in reversed(list(self.intents.values()))
                        if item.get("symbol") == symbol
                        and item.get("status") in {"ENTRY_ACCEPTED", "PROTECTED"}
                    ),
                    None,
                )
                if not intent:
                    continue
                try:
                    self.client.cancel_all_algo_orders(symbol)
                    self._place_protection(intent)
                    recovered.append(symbol)
                except Exception:
                    break
            if recovered:
                algo_orders = self.client.open_algo_orders()
                with self._lock:
                    self.open_algo_orders = algo_orders
                unprotected = [symbol for symbol in unprotected if symbol not in recovered]
            if unprotected:
                self.disarm("posición sin protección detectada")
                self.last_error = f"Posición sin protección: {', '.join(unprotected)}"
                self._alert(
                    "UNPROTECTED_POSITION",
                    {"symbols": unprotected},
                )
            if self.armed:
                self._apply_trailing_stops()
            result = {
                "positions": nonzero,
                "open_orders": orders,
                "open_algo_orders": algo_orders,
                "unprotected_symbols": unprotected,
                "recovered_protection": recovered,
            }
            self.storage.save_snapshot(f"{self._snapshot_prefix}_reconciliation", result)
            self._on_state_change()
            return result
        except Exception as error:
            with self._lock:
                self.connected = False
                # Fue un fallo transitorio (timeout, red): el motor se desarma
                # por seguridad pero queda marcado para auto-rearme cuando la
                # conexión responda de nuevo. Si ya estaba marcado (reintento de
                # auto-rearme), se conserva el flag.
                self.auto_rearmable = self.auto_rearmable or self.armed
                self.armed = False
                self.last_error = str(error)
            self._event("RECONCILE_FAILED", {"error": str(error), "auto_rearmable": self.auto_rearmable})
            self._alert("RECONCILE_FAILED", {"error": str(error)})
            self._on_state_change()
            raise

    def on_user_event(self, event: dict) -> None:
        event_type = str(event.get("e", "UNKNOWN"))
        self.storage.event(f"BINANCE_{event_type}", event)
        if event_type == "ORDER_TRADE_UPDATE":
            self._capture_fill_price(event)
            self._fix_recorded_realized_pnl(event)
        if event_type in {
            "ACCOUNT_UPDATE",
            "ORDER_TRADE_UPDATE",
            "ALGO_UPDATE",
            "listenKeyExpired",
            "CONDITIONAL_ORDER_TRIGGER_REJECT",
        }:
            try:
                self.reconcile()
            except Exception:
                pass

    def _capture_fill_price(self, event: dict) -> None:
        """Captura el precio promedio real de un fill (avgPrice) por símbolo.

        El `ORDER_TRADE_UPDATE` de Binance incluye `o.ap` (precio promedio de
        ejecución) cuando una orden se llena. Esto permite registrar el PnL
        correcto de un cierre, incluso si fue hecho externamente (web), en lugar
        de aproximar con el markPrice del snapshot de reconciliación.

        También captura `o.rp` (realizedProfit), el PnL real que calculó Binance
        para el cierre. Es la fuente de verdad: incluye comisiones y el precio
        exacto de salida, evitando que un cierre ganador se registre como pérdida
        cuando el snapshot llega antes que el fill real."""
        order = event.get("o") or {}
        symbol = str(order.get("s") or "").upper()
        if not symbol:
            return
        avg_price = float(order.get("ap") or 0)
        realized = float(order.get("rp") or 0)
        status = str(order.get("X") or "")
        if status in {"FILLED", "PARTIALLY_FILLED"}:
            with self._lock:
                if avg_price > 0:
                    self._last_exit_price_by_symbol[symbol] = avg_price
                if realized != 0:
                    self._last_exit_realized_by_symbol[symbol] = realized

    def _fix_recorded_realized_pnl(self, event: dict) -> None:
        """Corrige el net_pnl de un trade ya registrado cuando llega el PnL real.

        El `reconcile()` puede registrar un cierre con el markPrice del snapshot
        antes de que el stream entregue el `ORDER_TRADE_UPDATE` con el fill real
        (que incluye `rp`, el realizedProfit de Binance). Cuando el fill llega,
        se actualiza el trade del intent correspondiente con el PnL real, para que
        un cierre ganador no quede registrado como pérdida."""
        order = event.get("o") or {}
        symbol = str(order.get("s") or "").upper()
        realized = float(order.get("rp") or 0)
        status = str(order.get("X") or "")
        if not symbol or realized == 0 or status not in {"FILLED", "PARTIALLY_FILLED"}:
            return
        # El intent más reciente de ese símbolo es el que se cerró.
        intent = next(
            (
                item
                for item in reversed(list(self.intents.values()))
                if item.get("symbol") == symbol
                and item.get("trade_recorded")
                and item.get("created_at")
            ),
            None,
        )
        if not intent:
            return
        opened_at = int(intent.get("created_at") or 0)
        if not opened_at:
            return
        try:
            updated = self._memory.update_trade_realized_pnl(
                symbol=symbol, opened_at=opened_at, net_pnl=realized
            )
            if updated:
                self._event(
                    "TRADE_PNL_CORRECTED",
                    {"symbol": symbol, "net_pnl": realized},
                )
        except Exception:
            pass


class LiveExecutionEngine(TestnetExecutionEngine):
    """Motor real bloqueado por autorización estadística y límites aprobados."""

    def __init__(
        self,
        client: BinanceClient,
        risk: RiskManager,
        storage: Storage,
        authorization_check: Callable[[], dict],
        leverage: int = 1,
        on_state_change: Callable[[], None] | None = None,
        on_alert: Callable[[str, dict], None] | None = None,
    ):
        super().__init__(
            client=client,
            risk=risk,
            storage=storage,
            enabled=True,
            leverage=leverage,
            on_state_change=on_state_change,
            on_alert=on_alert,
            environment="LIVE",
            authorization_check=authorization_check,
        )
