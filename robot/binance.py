import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from dataclasses import dataclass

from .models import Candle


class BinanceAPIError(RuntimeError):
    def __init__(self, message: str, code: int | None = None, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def _api_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


@dataclass(frozen=True)
class SymbolRules:
    symbol: str
    tick_size: Decimal
    step_size: Decimal
    market_step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    market_min_qty: Decimal
    market_max_qty: Decimal
    min_notional: Decimal

    @staticmethod
    def _floor(value: Decimal, step: Decimal) -> Decimal:
        if step <= 0:
            return value
        return (value / step).to_integral_value(rounding=ROUND_DOWN) * step

    @staticmethod
    def _ceil(value: Decimal, step: Decimal) -> Decimal:
        if step <= 0:
            return value
        return (value / step).to_integral_value(rounding=ROUND_UP) * step

    @staticmethod
    def format(value: Decimal) -> str:
        return format(value.normalize(), "f")

    def quantity(self, raw: float | Decimal, price: float | Decimal, market: bool = True) -> str:
        value = Decimal(str(raw))
        price_value = Decimal(str(price))
        step = self.market_step_size if market and self.market_step_size > 0 else self.step_size
        minimum = self.market_min_qty if market and self.market_min_qty > 0 else self.min_qty
        maximum = self.market_max_qty if market and self.market_max_qty > 0 else self.max_qty
        if step <= 0 or minimum <= 0 or maximum <= 0:
            raise ValueError(
                f"Filtros de cantidad incompletos para {self.symbol}; orden rechazada por seguridad"
            )
        if price_value <= 0:
            raise ValueError(f"Precio inválido para normalizar {self.symbol}")
        value = self._floor(value, step)
        if value < minimum:
            value = self._ceil(minimum, step)
        if self.min_notional > 0 and value * price_value < self.min_notional:
            value = self._ceil(self.min_notional / price_value, step)
        if value > maximum:
            raise ValueError(
                f"La cantidad {self.format(value)} excede el máximo {self.format(maximum)} "
                f"permitido para {self.symbol}"
            )
        if value <= 0:
            raise ValueError(f"La cantidad normalizada de {self.symbol} es cero")
        return self.format(value)

    def price(self, raw: float | Decimal, round_up: bool = False) -> str:
        value = Decimal(str(raw))
        normalized = self._ceil(value, self.tick_size) if round_up else self._floor(value, self.tick_size)
        if normalized <= 0:
            raise ValueError(f"El precio normalizado de {self.symbol} es cero")
        return self.format(normalized)


class BinanceClient:
    LIVE_URL = "https://fapi.binance.com"
    TESTNET_URL = "https://demo-fapi.binance.com"
    TESTNET_WS_URL = "wss://demo-fstream.binance.com/ws"
    LIVE_WS_URL = "wss://fstream.binance.com/ws"

    def __init__(self, api_key: str = "", api_secret: str = "", testnet: bool = True):
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = self.TESTNET_URL if testnet else self.LIVE_URL
        self.time_offset_ms = 0

    def _request(
        self,
        path: str,
        params: dict | None = None,
        signed: bool = False,
        method: str = "GET",
        api_key_required: bool = False,
        _retry_timestamp: bool = True,
    ):
        payload = {key: _api_value(value) for key, value in dict(params or {}).items() if value is not None}
        headers = {"User-Agent": "Aegis-Trader/0.1"}
        if signed:
            if not self.api_key or not self.api_secret:
                raise RuntimeError("Faltan credenciales de Binance")
            payload["timestamp"] = int(time.time() * 1000) + self.time_offset_ms
            payload.setdefault("recvWindow", 5000)
            query = urllib.parse.urlencode(payload)
            payload["signature"] = hmac.new(
                self.api_secret.encode(), query.encode(), hashlib.sha256
            ).hexdigest()
            headers["X-MBX-APIKEY"] = self.api_key
        elif api_key_required:
            if not self.api_key:
                raise RuntimeError("Falta la clave API de Binance")
            headers["X-MBX-APIKEY"] = self.api_key
        query = urllib.parse.urlencode(payload)
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        request = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")
            try:
                parsed = json.loads(detail)
                api_code = parsed.get("code")
                message = parsed.get("msg", detail)
            except json.JSONDecodeError:
                api_code, message = None, detail
            if signed and api_code == -1021 and _retry_timestamp:
                self.sync_time()
                return self._request(
                    path,
                    params,
                    signed=signed,
                    method=method,
                    api_key_required=api_key_required,
                    _retry_timestamp=False,
                )
            raise BinanceAPIError(
                f"Binance respondió {error.code}: {message}",
                code=api_code,
                http_status=error.code,
            ) from error
        except urllib.error.URLError as error:
            raise BinanceAPIError(f"No fue posible conectar con Binance: {error.reason}") from error

    def candles(self, symbol: str = "BTCUSDT", interval: str = "15m", limit: int = 300) -> list[Candle]:
        rows = self._request("/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit})
        return [
            Candle(
                open_time=int(row[0]),
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
                close_time=int(row[6]),
            )
            for row in rows
        ]

    def server_time(self) -> int:
        return int(self._request("/fapi/v1/time")["serverTime"])

    def sync_time(self) -> int:
        started = int(time.time() * 1000)
        server = self.server_time()
        ended = int(time.time() * 1000)
        self.time_offset_ms = server - ((started + ended) // 2)
        return self.time_offset_ms

    def exchange_info(self) -> dict:
        return self._request("/fapi/v1/exchangeInfo")

    def perpetual_usdt_symbols(self) -> list[dict]:
        result = []
        for item in self.exchange_info().get("symbols", []):
            if (
                item.get("status") == "TRADING"
                and item.get("contractType") in {"PERPETUAL", "TRADIFI_PERPETUAL"}
                and item.get("quoteAsset") == "USDT"
            ):
                result.append(
                    {
                        "symbol": item["symbol"],
                        "baseAsset": item.get("baseAsset", ""),
                        "quoteAsset": item.get("quoteAsset", "USDT"),
                    }
                )
        return sorted(result, key=lambda item: item["symbol"])

    def account(self) -> dict:
        return self._request("/fapi/v3/account", signed=True)

    def mark_price(self, symbol: str) -> float:
        result = self._request("/fapi/v1/premiumIndex", {"symbol": symbol})
        return float(result["markPrice"])

    def symbol_rules(self, symbol: str) -> SymbolRules:
        info = next(
            (item for item in self.exchange_info().get("symbols", []) if item.get("symbol") == symbol),
            None,
        )
        if not info or info.get("status") != "TRADING":
            raise ValueError(f"{symbol} no está activo en este entorno")
        filters = {item["filterType"]: item for item in info.get("filters", [])}
        required = {"LOT_SIZE", "MARKET_LOT_SIZE", "PRICE_FILTER", "MIN_NOTIONAL"}
        missing = sorted(required - filters.keys())
        if missing:
            raise ValueError(
                f"Binance no devolvió filtros obligatorios para {symbol}: {', '.join(missing)}"
            )
        lot = filters.get("LOT_SIZE", {})
        market_lot = filters.get("MARKET_LOT_SIZE", lot)
        price_filter = filters.get("PRICE_FILTER", {})
        notional = filters.get("MIN_NOTIONAL", {})
        return SymbolRules(
            symbol=symbol,
            tick_size=Decimal(price_filter.get("tickSize", "0")),
            step_size=Decimal(lot.get("stepSize", "0")),
            market_step_size=Decimal(market_lot.get("stepSize", lot.get("stepSize", "0"))),
            min_qty=Decimal(lot.get("minQty", "0")),
            max_qty=Decimal(lot.get("maxQty", "0")),
            market_min_qty=Decimal(market_lot.get("minQty", lot.get("minQty", "0"))),
            market_max_qty=Decimal(market_lot.get("maxQty", lot.get("maxQty", "0"))),
            min_notional=Decimal(notional.get("notional", "0")),
        )

    def new_order(self, **params) -> dict:
        return self._request("/fapi/v1/order", params, signed=True, method="POST")

    def test_order(self, **params) -> dict:
        """Valida una orden y permisos TRADE sin enviarla al motor de matching."""
        return self._request("/fapi/v1/order/test", params, signed=True, method="POST")

    def query_order(self, symbol: str, client_order_id: str) -> dict:
        return self._request(
            "/fapi/v1/order",
            {"symbol": symbol, "origClientOrderId": client_order_id},
            signed=True,
        )

    def cancel_order(self, symbol: str, client_order_id: str) -> dict:
        return self._request(
            "/fapi/v1/order",
            {"symbol": symbol, "origClientOrderId": client_order_id},
            signed=True,
            method="DELETE",
        )

    def open_orders(self, symbol: str | None = None) -> list[dict]:
        return self._request("/fapi/v1/openOrders", {"symbol": symbol}, signed=True)

    def cancel_all_orders(self, symbol: str) -> dict:
        return self._request("/fapi/v1/allOpenOrders", {"symbol": symbol}, signed=True, method="DELETE")

    def new_algo_order(self, **params) -> dict:
        return self._request("/fapi/v1/algoOrder", params, signed=True, method="POST")

    def open_algo_orders(self, symbol: str | None = None) -> list[dict]:
        return self._request("/fapi/v1/openAlgoOrders", {"symbol": symbol}, signed=True)

    def cancel_algo_order(self, symbol: str, client_algo_id: str) -> dict:
        return self._request(
            "/fapi/v1/algoOrder",
            {"symbol": symbol, "clientAlgoId": client_algo_id},
            signed=True,
            method="DELETE",
        )

    def cancel_all_algo_orders(self, symbol: str) -> dict:
        return self._request("/fapi/v1/algoOpenOrders", {"symbol": symbol}, signed=True, method="DELETE")

    def positions(self, symbol: str | None = None) -> list[dict]:
        return self._request("/fapi/v3/positionRisk", {"symbol": symbol}, signed=True)

    def change_leverage(self, symbol: str, leverage: int) -> dict:
        return self._request(
            "/fapi/v1/leverage",
            {"symbol": symbol, "leverage": leverage},
            signed=True,
            method="POST",
        )

    def change_margin_type(self, symbol: str, margin_type: str = "ISOLATED") -> dict:
        return self._request(
            "/fapi/v1/marginType",
            {"symbol": symbol, "marginType": margin_type},
            signed=True,
            method="POST",
        )

    def position_mode(self) -> bool:
        result = self._request("/fapi/v1/positionSide/dual", signed=True)
        return bool(result.get("dualSidePosition", False))

    def start_user_stream(self) -> str:
        result = self._request("/fapi/v1/listenKey", method="POST", api_key_required=True)
        return str(result["listenKey"])

    def keepalive_user_stream(self) -> None:
        self._request("/fapi/v1/listenKey", method="PUT", api_key_required=True)

    def close_user_stream(self) -> None:
        self._request("/fapi/v1/listenKey", method="DELETE", api_key_required=True)

    def testnet_account_status(self) -> dict:
        if self.base_url != self.TESTNET_URL:
            return {"configured": False, "connected": False, "reason": "Entorno Testnet desactivado"}
        if not self.api_key or not self.api_secret:
            return {"configured": False, "connected": False, "reason": "Faltan claves API de Testnet"}
        account = self.account()
        return {
            "configured": True,
            "connected": True,
            "availableBalance": float(account.get("availableBalance", 0)),
            "totalWalletBalance": float(account.get("totalWalletBalance", 0)),
            "canTrade": bool(account.get("canTrade", False)),
        }
