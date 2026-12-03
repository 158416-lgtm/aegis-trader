"""Descarga masiva de historial de velas de Binance para entrenar/validar.

Usa la paginación de la API de Binance (startTime) para descargar todo el
historial disponible de un símbolo en una temporalidad y lo guarda en la tabla
`candles_history` de SQLite (idempotente: las velas ya descargadas se ignoran).

Esto da a los backtests años de datos (en vez de las últimas 1000 velas) y a la
memoria estadística un contexto mucho más amplio para estimar patrones.

Uso (desde la consola):
    PYTHONPATH=. .venv/bin/python -m robot.history_downloader
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .binance import BinanceClient
from .storage import Storage

INTERVALS_MS = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "8h": 28_800_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
    "3d": 259_200_000,
    "1w": 604_800_000,
}


class HistoryDownloader:
    """Descarga historial masivo de Binance y lo persiste en SQLite."""

    def __init__(self, client: BinanceClient, storage: Storage):
        self.client = client
        self.storage = storage
        self.total_inserted = 0
        self.errors: list[str] = []

    def download_symbol(
        self,
        symbol: str,
        interval: str,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        max_batches: int = 200,
        delay: float = 0.15,
    ) -> int:
        """Descarga el historial completo de un símbolo paginando hacia atrás.

        Devuelve el número de velas insertadas. Es idempotente: si se interrumpe
        y se vuelve a ejecutar, continúa desde donde quedó (las velas ya guardadas
        se ignoran)."""
        step = INTERVALS_MS.get(interval)
        if not step:
            self.errors.append(f"Intervalo no válido: {interval}")
            return 0
        # Determinar el rango de descarga: desde el inicio del historial o desde
        # el primer hueco en lo ya descargado.
        server_time = self.client.server_time()
        end_time = end_time or server_time
        if start_time is None:
            # Buscar el inicio del historial: probar desde hace ~4 años
            start_time = end_time - 4 * 365 * 86_400_000
            # Ajustar al inicio real: avanzar hasta encontrar datos
            start_time = self._find_data_start(symbol, interval, start_time, end_time)
        inserted = 0
        cursor = start_time
        batches = 0
        while cursor < end_time and batches < max_batches:
            try:
                candles = self._fetch_range(symbol, interval, cursor, min(cursor + step * 999, end_time))
                if not candles:
                    break
                n = self.storage.save_candles_batch(candles, symbol, interval)
                inserted += n
                self.total_inserted += n
                batches += 1
                # Avanzar al open_time de la última vela + 1 para no repetir
                last_open = candles[-1].open_time
                cursor = last_open + 1
                if n == 0 and len(candles) > 0:
                    # Todas ya estaban guardadas; avanzar igual para no quedarnos en bucle
                    pass
                time.sleep(delay)
            except Exception as error:
                self.errors.append(f"{symbol} {interval} batch {batches}: {str(error)[:80]}")
                time.sleep(1)
        return inserted

    def _fetch_range(self, symbol: str, interval: str, start: int, end: int) -> list:
        """Solicita velas en un rango usando startTime/endTime (vía request crudo)."""
        rows = self.client._request(
            "/fapi/v1/klines",
            {
                "symbol": symbol,
                "interval": interval,
                "limit": 1000,
                "startTime": start,
                "endTime": end,
            },
        )
        from .models import Candle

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

    def _find_data_start(self, symbol: str, interval: str, probe_start: int, end_time: int) -> int:
        """Busca el primer timestamp con datos, para no descargar siglos vacíos."""
        step = INTERVALS_MS[interval]
        # Probar en saltos grandes hasta encontrar datos
        low, high = probe_start, end_time
        # Simple: buscar el inicio haciendo una sola petición lejana
        try:
            rows = self.client._request(
                "/fapi/v1/klines",
                {"symbol": symbol, "interval": interval, "limit": 1, "startTime": probe_start},
            )
            if rows:
                return int(rows[0][0])
            # Si no hay datos en el probe, avanzar hacia el presente en saltos
            cursor = probe_start
            while cursor < end_time:
                rows = self.client._request(
                    "/fapi/v1/klines",
                    {"symbol": symbol, "interval": interval, "limit": 1, "startTime": cursor},
                )
                if rows:
                    return int(rows[0][0])
                cursor += 30 * 86_400_000  # saltos de 30 días
                time.sleep(0.1)
        except Exception:
            pass
        return probe_start

    def download_batch(
        self,
        symbols: list[str],
        intervals: list[str],
        *,
        max_batches: int = 100,
    ) -> dict:
        """Descarga varios símbolos/temporalidades y devuelve un resumen."""
        result = {}
        for interval in intervals:
            for symbol in symbols:
                before = self.storage.candles_history_count(symbol, interval)
                n = self.download_symbol(
                    symbol, interval, max_batches=max_batches
                )
                after = self.storage.candles_history_count(symbol, interval)
                result[f"{symbol} {interval}"] = {
                    "inserted": n,
                    "total_guardadas": after,
                }
                print(f"  {symbol} {interval}: +{n} (total {after})")
        return result


def main() -> None:
    import os

    project = Path(__file__).resolve().parent.parent
    storage = Storage(project / "data" / "aegis.db")
    client = BinanceClient(testnet=False)
    downloader = HistoryDownloader(client, storage)
    symbols = [
        s.strip()
        for s in os.getenv(
            "HISTORY_SYMBOLS",
            "BTCUSDT,SOLUSDT,PAXGUSDT,ATOMUSDT,ETHUSDT,BNBUSDT,LINKUSDT,XAGUSDT",
        ).split(",")
        if s.strip()
    ]
    intervals = [
        s.strip()
        for s in os.getenv("HISTORY_INTERVALS", "1h,4h,1d").split(",")
        if s.strip()
    ]
    print("Descargando historial para:", symbols, "en", intervals)
    result = downloader.download_batch(symbols, intervals, max_batches=150)
    print("\n=== RESUMEN ===")
    for key, value in result.items():
        print(f"  {key}: {value}")
    if downloader.errors:
        print("\nErrores:", len(downloader.errors))
        for err in downloader.errors[:10]:
            print(f"  {err}")


if __name__ == "__main__":
    main()
