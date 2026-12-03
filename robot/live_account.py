import threading
import time
from decimal import Decimal

from .binance import BinanceClient


class LiveAccountMonitor:
    """Monitor aislado de Binance real. No expone ninguna operación TRADE."""

    CONFIRMATION = "SOLO LECTURA REAL"

    def __init__(self, client: BinanceClient | None = None):
        self.client = client or BinanceClient(testnet=False)
        if self.client.base_url != BinanceClient.LIVE_URL:
            raise ValueError("El monitor real requiere el endpoint de producción")
        self.connected = False
        self.last_update: int | None = None
        self.last_error: str | None = None
        self.account: dict = {}
        self.positions: list[dict] = []
        self._lock = threading.RLock()

    @property
    def configured(self) -> bool:
        return bool(self.client.api_key and self.client.api_secret)

    def status(self) -> dict:
        with self._lock:
            return {
                "configured": self.configured,
                "connected": self.connected,
                "authority": "READ_ONLY_MONITOR",
                "environment": "BINANCE_FUTURES_REAL",
                "last_update": self.last_update,
                "last_error": self.last_error,
                "account": self.account,
                "positions": self.positions,
            }

    def connect(self, api_key: str, api_secret: str, confirmation: str) -> dict:
        if confirmation != self.CONFIRMATION:
            raise RuntimeError(f'Escribe exactamente "{self.CONFIRMATION}"')
        if not api_key or not api_secret:
            raise ValueError("La API Key y el secreto reales son obligatorios")
        if len(api_key) > 512 or len(api_secret) > 512:
            raise ValueError("Las credenciales superan la longitud permitida")
        with self._lock:
            self.client.api_key = api_key
            self.client.api_secret = api_secret
        try:
            return self.refresh()
        except Exception:
            # Una clave inválida no debe permanecer cargada.
            self.disconnect()
            raise

    def refresh(self) -> dict:
        if not self.configured:
            raise RuntimeError("La cuenta real no está configurada")
        try:
            self.client.sync_time()
            account = self.client.account()
            positions = [
                item
                for item in self.client.positions()
                if Decimal(str(item.get("positionAmt", "0"))) != 0
            ]
            safe_account = {
                "availableBalance": float(account.get("availableBalance", 0)),
                "totalWalletBalance": float(account.get("totalWalletBalance", 0)),
                "totalUnrealizedProfit": float(account.get("totalUnrealizedProfit", 0)),
            }
            with self._lock:
                self.connected = True
                self.last_update = int(time.time() * 1000)
                self.last_error = None
                self.account = safe_account
                self.positions = positions
            return self.status()
        except Exception as error:
            with self._lock:
                self.connected = False
                self.last_error = str(error)
            raise

    def disconnect(self) -> None:
        with self._lock:
            self.client.api_key = ""
            self.client.api_secret = ""
            self.connected = False
            self.account = {}
            self.positions = []
            self.last_error = None

