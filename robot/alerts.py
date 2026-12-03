import json
import queue
import threading
import time
import urllib.request
from datetime import datetime
from typing import Callable
from urllib.parse import urlparse


class AlertManager:
    """Webhook opcional con cola limitada, reintentos y un único worker."""

    def __init__(
        self,
        webhook_url: str = "",
        max_queue: int = 100,
        max_attempts: int = 3,
        retry_delay: float = 0.5,
        on_result: Callable[[bool, str, dict], None] | None = None,
    ):
        self.webhook_url = webhook_url.strip()
        self.max_attempts = max(1, int(max_attempts))
        self.retry_delay = max(0.0, float(retry_delay))
        self._on_result = on_result or (lambda _success, _event, _payload: None)
        self.last_error: str | None = None
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[str, dict]] = queue.Queue(maxsize=max(1, max_queue))
        self._worker: threading.Thread | None = None

    @property
    def configured(self) -> bool:
        return bool(self.webhook_url)

    def status(self) -> dict:
        with self._lock:
            return {
                "configured": self.configured,
                "sent": self.sent,
                "failed": self.failed,
                "dropped": self.dropped,
                "pending": self._queue.qsize(),
                "last_error": self.last_error,
            }

    def notify(self, event_type: str, payload: dict) -> None:
        if not self.configured:
            return
        self._ensure_worker()
        try:
            self._queue.put_nowait((event_type, payload))
        except queue.Full:
            with self._lock:
                self.dropped += 1
                self.last_error = "Cola de alertas llena; alerta descartada"
            self._on_result(False, event_type, {"error": self.last_error, "dropped": True})

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._work,
                daemon=True,
                name="aegis-alert-worker",
            )
            self._worker.start()

    def _work(self) -> None:
        while True:
            event_type, payload = self._queue.get()
            try:
                self._send_with_retries(event_type, payload)
            finally:
                self._queue.task_done()

    def _send_with_retries(self, event_type: str, payload: dict) -> bool:
        for attempt in range(1, self.max_attempts + 1):
            try:
                self._deliver_once(event_type, payload)
                with self._lock:
                    self.sent += 1
                    self.last_error = None
                self._on_result(True, event_type, payload)
                return True
            except Exception as error:
                if attempt < self.max_attempts and self.retry_delay:
                    time.sleep(self.retry_delay * attempt)
                last_error = str(error)
        with self._lock:
            self.failed += 1
            self.last_error = last_error
        self._on_result(False, event_type, {"error": last_error, "dropped": False})
        return False

    @staticmethod
    def _is_discord_webhook(url: str) -> bool:
        parsed = urlparse(url)
        return (
            parsed.netloc.lower() in {"discord.com", "discordapp.com"}
            and "/api/webhooks/" in parsed.path.lower()
        )

    def _deliver_once(self, event_type: str, payload: dict) -> None:
        body = self._format_payload(event_type, payload)
        request = urllib.request.Request(
            self.webhook_url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "Aegis-Trader/0.3"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            status = int(getattr(response, "status", 200))
            if status < 200 or status >= 300:
                raise RuntimeError(f"Webhook respondió HTTP {status}")

    _EVENT_TITLES = {
        "TESTNET_ENTRY_PROTECTED": "✅ ENTRADA ABIERTA (Testnet)",
        "REAL_ENTRY_PROTECTED": "✅ ENTRADA ABIERTA (Real)",
        "PAPER_TRADE_REMEMBERED": "📓 Operación paper cerrada",
        "TESTNET_EXECUTION_BLOCKED": "⛔ Entrada bloqueada",
        "REAL_EXECUTION_BLOCKED": "⛔ Entrada bloqueada",
        "TESTNET_CONTRADICTORY_SIGNAL": "⚠️ Señal contraria a tu posición",
        "REAL_CONTRADICTORY_SIGNAL": "⚠️ Señal contraria a tu posición",
        "TESTNET_CONTRADICTION_CLOSED": "🔒 Posición cerrada por señal contraria",
        "REAL_CONTRADICTION_CLOSED": "🔒 Posición cerrada por señal contraria",
        "TESTNET_RECONCILE_FAILED": "⚠️ Fallo de conexión con Binance",
        "REAL_RECONCILE_FAILED": "⚠️ Fallo de conexión con Binance",
        "TESTNET_SUPERVISOR_FAILED": "⚠️ Supervisión falló",
        "REAL_SUPERVISOR_FAILED": "⚠️ Supervisión falló",
        "TESTNET_STRATEGY_HALTED": "🛑 Estrategia detenida por error",
        "REAL_STRATEGY_HALTED": "🛑 Estrategia detenida por error",
        "TESTNET_SESSION_CONNECTED": "🔌 Testnet conectada",
        "TESTNET_SESSION_DISCONNECTED": "🔌 Testnet desconectada",
        "TESTNET_ARMED": "🛡️ Motor armado (Testnet)",
        "TESTNET_DISARMED": "🛡️ Motor desarmado",
        "TESTNET_AUTO_REARMED": "♻️ Motor rearmado automáticamente",
        "TESTNET_AUTO_REARM_FAILED": "⚠️ No se pudo rearmar automáticamente",
        "TESTNET_EMERGENCY_STOP": "🚨 EMERGENCIA TESTNET",
        "REAL_EMERGENCY_STOP": "🚨 EMERGENCIA REAL",
        "POSITION_CLOSED": "🔒 Posición cerrada manualmente",
        "POSITIONS_CLOSED_ALL": "🔒 Todas las posiciones cerradas",
        "TESTNET_EXIT_COOLDOWN_ACTIVATED": "⏳ Cooldown activado tras salida",
        "UNPROTECTED_POSITION": "🚨 Posición sin protección",
        "TRAILING_STOP_MOVED": "📈 Stop dinámico movido",
        "TRAILING_STOP_FAILED": "⚠️ Fallo al mover el stop dinámico",
        "STALE_SIGNAL_SKIPPED": "⏸️ Señal vencida omitida",
        "CANDLE_GAP_DETECTED": "⚠️ Hueco en velas detectado",
        "TESTNET_TRADE_PERMISSION_VALIDATED": "🔑 Permiso de trading validado",
        "SETTINGS_UPDATED": "⚙️ Configuración actualizada",
        "TESTNET_ENTRY_FAILED": "❌ Fallo al abrir entrada",
        "REAL_ENTRY_FAILED": "❌ Fallo al abrir entrada",
        "AEGIS_ALERT_TEST": "🧪 Prueba de alertas",
        "TESTNET_POSITION_CLOSED": "🔒 Posición cerrada",
        "REAL_POSITION_CLOSED": "🔒 Posición cerrada",
        "ALERT_DELIVERY_FAILED": "❌ No se pudo entregar esta alerta",
        "NEW_COIN_SURGE_DETECTED": "🚀 Moneda nueva con subida fresca",
        "MEMECOIN_CANDIDATE": "🧪 Memecoin candidata detectada (DEX)",
        "FOMO_CANDIDATE": "🔥 FOMO: memecoin prometedora (antes del pump)",
        "FOMO_STREAM_ALERT": "⚡ FOMO EN VIVO: compra coordinada detectada",
    }

    @staticmethod
    def _prettify(payload: dict) -> list[str]:
        """Convierte un payload a líneas legibles, sin JSON crudo."""
        lines: list[str] = []
        field_labels = {
            "symbol": "Símbolo",
            "side": "Lado",
            "signal_side": "Señal quería",
            "position_side": "Posición actual",
            "interval": "Temporalidad",
            "strategy": "Estrategia",
            "quantity": "Cantidad",
            "risk_usdt": "Riesgo USDT",
            "entry": "Entrada",
            "entry_price": "Entrada",
            "exit": "Salida",
            "stop": "Stop",
            "target": "Objetivo",
            "reason": "Motivo",
            "net_pnl": "PnL",
            "error": "Error",
            "leverage": "Apalancamiento",
            "environment": "Entorno",
            "action": "Acción",
            "price": "Precio",
            "new_stop": "Nuevo stop",
            "event": "Evento",
            "symbols": "Símbolos",
            "closed": "Cerradas",
            "failed": "Fallidas",
            "change_pct": "Cambio 24h %",
            "volume_m": "Volumen 24h $M",
            "volume_ratio": "Volumen vs media",
            "price_chg_6h": "Precio últimas 6h %",
            "backtest_ops": "Backtest operaciones",
            "backtest_net": "Backtest neto USDT",
            "backtest_win": "Backtest aciertos",
            "listing_days": "Días listada",
            "taker_buy_ratio": "Presión de compra (taker)",
            "oi_change_6h": "Open interest 6h %",
            "funding_rate": "Funding %",
            "network": "Red",
            "score": "Puntuación",
            "verdict": "Veredicto",
            "contrato": "Contrato",
            "enlace": "Enlace",
            "operar_en": "Operar en",
            "market_cap_usd": "Market cap USD",
            "holders": "Holders",
            "board": "Board FOMO",
            "trader": "Último trader",
            "red": "Red",
            "motivos": "Motivos",
            "warnings": "Avisos",
            "liquidity_usd": "Liquidez USD",
            "volume_h24": "Volumen 24h USD",
            "fdv_usd": "FDV USD",
            "age_minutes": "Edad (minutos)",
            "buys": "Compras",
            "sells": "Ventas",
            "safety": "Seguridad",
            "candles": "Velas",
            "until_ms": "Hasta",
        }
        for key, value in payload.items():
            if key in {"entry_context", "approved_limits", "trailing", "approved_limits"}:
                if key == "entry_context" and isinstance(value, dict):
                    profile = str(value.get("profile_name") or "")
                    if profile:
                        lines.append("Estrategia: " + profile)
                continue
            label = field_labels.get(key, key.replace("_", " ").title())
            if key == "net_pnl" and isinstance(value, (int, float)):
                lines.append(f"• {label}: **{value:+.2f} USDT**")
            elif key == "risk_usdt" and isinstance(value, (int, float)):
                lines.append(f"• {label}: **{value:.2f} USDT**")
            elif key == "until_ms" and isinstance(value, (int, float)):
                when = datetime.fromtimestamp(value / 1000).strftime("%d-%m %H:%M")
                lines.append(f"• {label}: {when}")
            elif key == "reason" and str(value) == "manual":
                lines.append(f"• {label}: cierre manual")
            elif key == "ok" and value is True:
                lines.append("• El motor volvió a armarse tras recuperar la conexión")
            else:
                lines.append(f"• {label}: {value}")
        return lines

    def _format_payload(self, event_type: str, payload: dict) -> bytes:
        if self._is_discord_webhook(self.webhook_url):
            title = self._EVENT_TITLES.get(event_type, f"ℹ️ {event_type}")
            stamp = datetime.now().strftime("%d-%m %H:%M")
            # PnL siempre al principio para que se lea rápido.
            pnl = payload.get("net_pnl")
            header = f"**{title}** · {stamp}"
            if pnl is not None and isinstance(pnl, (int, float)):
                header = f"**{title}** · PnL **{pnl:+.2f} USDT** · {stamp}"
            detail_lines = self._prettify(payload)
            detail = "\n".join(detail_lines) if detail_lines else "_Sin detalles_"
            content = f"{header}\n```\n{detail}\n```"
            # El enlace debe ir FUERA del bloque de código para que sea clicable
            # en Discord (dentro de ``` no se puede hacer clic).
            link = payload.get("enlace")
            if link and link != "—":
                content = f"{header}\n```\n{detail}\n```\n🔗 {link}"
            if len(content) > 1900:
                content = content[:1900]
            return json.dumps(
                {"username": "Aegis Trader", "content": content},
                ensure_ascii=False,
            ).encode()
        return json.dumps(
            {"source": "Aegis Trader", "event": event_type, "payload": payload},
            ensure_ascii=False,
        ).encode()
