import json
import threading
import time
from typing import Callable

from .binance import BinanceClient

try:
    import websocket
except ImportError:  # Permite arrancar paper mode sin la dependencia opcional.
    websocket = None


class UserDataStream:
    """User Data Stream con keepalive, backoff y reconciliación por callback."""

    def __init__(
        self,
        client: BinanceClient,
        on_event: Callable[[dict], None],
        on_status: Callable[[dict], None] | None = None,
    ):
        if client.base_url not in {BinanceClient.TESTNET_URL, BinanceClient.LIVE_URL}:
            raise ValueError("Entorno Binance no admitido por User Data Stream")
        self.client = client
        self.on_event = on_event
        self.on_status = on_status or (lambda status: None)
        self.running = False
        self.connected = False
        self.last_event: int | None = None
        self.last_error: str | None = None
        self.reconnects = 0
        self._thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None
        self._ws = None
        self._listen_key: str | None = None
        self._stop = threading.Event()

    @property
    def dependency_available(self) -> bool:
        return websocket is not None

    def status(self) -> dict:
        return {
            "dependency_available": self.dependency_available,
            "running": self.running,
            "connected": self.connected,
            "last_event": self.last_event,
            "last_error": self.last_error,
            "reconnects": self.reconnects,
        }

    def _publish(self) -> None:
        self.on_status(self.status())

    def start(self) -> None:
        if self.running:
            return
        if not self.dependency_available:
            raise RuntimeError("Instala websocket-client para habilitar User Data Stream")
        if not self.client.api_key:
            environment = (
                "Testnet"
                if self.client.base_url == BinanceClient.TESTNET_URL
                else "la cuenta real"
            )
            raise RuntimeError(f"Falta la clave API de {environment}")
        self.running = True
        self._stop.clear()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive,
            daemon=True,
            name="aegis-listenkey-keepalive",
        )
        self._keepalive_thread.start()
        self._thread = threading.Thread(target=self._run, daemon=True, name="aegis-user-stream")
        self._thread.start()
        self._publish()

    def stop(self) -> None:
        self.running = False
        self._stop.set()
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
        if self._listen_key:
            try:
                self.client.close_user_stream()
            except Exception:
                pass
        self.connected = False
        self._publish()

    def _keepalive(self) -> None:
        while self.running and not self._stop.wait(25 * 60):
            try:
                self.client.keepalive_user_stream()
                self.last_error = None
            except Exception as error:
                self.last_error = f"Keepalive falló: {error}"
                if self._ws:
                    self._ws.close()
                self._publish()
                # El bucle de conexión obtiene/renueva el listenKey; este hilo
                # permanece vivo para mantener la siguiente sesión.

    def _run(self) -> None:
        backoff = 1
        while self.running and not self._stop.is_set():
            try:
                self._listen_key = self.client.start_user_stream()
                base_ws = (
                    BinanceClient.TESTNET_WS_URL
                    if self.client.base_url == BinanceClient.TESTNET_URL
                    else BinanceClient.LIVE_WS_URL
                )
                url = f"{base_ws}/{self._listen_key}"

                def on_open(_ws):
                    nonlocal backoff
                    self.connected = True
                    self.last_error = None
                    backoff = 1
                    self._publish()

                def on_message(_ws, message):
                    try:
                        event = json.loads(message)
                        self.last_event = int(time.time() * 1000)
                        self.on_event(event)
                    except Exception as error:
                        self.last_error = f"Evento inválido: {error}"
                    self._publish()

                def on_error(_ws, error):
                    self.last_error = str(error)
                    self._publish()

                def on_close(_ws, _status, _message):
                    self.connected = False
                    self._publish()

                self._ws = websocket.WebSocketApp(
                    url,
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                )
                self._ws.run_forever(ping_interval=180, ping_timeout=20)
            except Exception as error:
                self.last_error = str(error)
                self.connected = False
                self._publish()
            finally:
                # Una reconexión crea una sesión nueva. Cerrar explícitamente
                # la anterior evita acumular listenKeys hasta su expiración.
                if self._listen_key:
                    try:
                        self.client.close_user_stream()
                    except Exception:
                        pass
                    self._listen_key = None
            if self.running and not self._stop.wait(backoff):
                self.reconnects += 1
                backoff = min(backoff * 2, 60)
        self.connected = False
        self.running = False
        self._publish()
