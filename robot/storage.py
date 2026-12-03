import json
import sqlite3
import threading
from pathlib import Path
from typing import Any


class Storage:
    """Persistencia SQLite mínima para configuración, broker y eventos."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            # WAL permite que el dashboard lea mientras los workers persisten
            # eventos/snapshots, reduciendo errores transitorios "database locked".
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS snapshots (
                    key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS trade_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_key TEXT NOT NULL UNIQUE,
                    environment TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    side TEXT NOT NULL,
                    opened_at INTEGER NOT NULL,
                    closed_at INTEGER NOT NULL,
                    net_pnl REAL NOT NULL,
                    successful INTEGER NOT NULL,
                    context TEXT NOT NULL,
                    trade_payload TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_trade_memory_market
                    ON trade_memory(symbol, interval, side, closed_at);
                CREATE INDEX IF NOT EXISTS idx_trade_memory_readiness
                    ON trade_memory(environment, symbol, interval, closed_at);
                CREATE TABLE IF NOT EXISTS candles_history (
                    symbol TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    open_time INTEGER NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    close_time INTEGER NOT NULL,
                    PRIMARY KEY (symbol, interval, open_time)
                );
                CREATE INDEX IF NOT EXISTS idx_candles_history_lookup
                    ON candles_history(symbol, interval, open_time);
                """
            )

    def setting(self, key: str, default: str) -> str:
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                (key, value),
            )

    def snapshot(self, key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT payload FROM snapshots WHERE key = ?", (key,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def save_snapshot(self, key: str, payload: dict[str, Any]) -> None:
        serialized = json.dumps(payload, ensure_ascii=False)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO snapshots(key, payload) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET payload = excluded.payload, updated_at = CURRENT_TIMESTAMP
                """,
                (key, serialized),
            )

    def event(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO events(event_type, payload) VALUES(?, ?)",
                (event_type, json.dumps(payload, ensure_ascii=False)),
            )

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 500))
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, event_type, payload, created_at FROM events ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "type": row["event_type"],
                "payload": json.loads(row["payload"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def event_statistics(
        self,
        event_types: list[str],
        since_ms: int | None = None,
    ) -> dict[str, Any]:
        if not event_types:
            return {
                "total": 0,
                "first_at": None,
                "last_at": None,
                "active_days": 0,
                "by_type": {},
            }
        placeholders = ",".join("?" for _ in event_types)
        since_clause = "AND created_at >= datetime(?, 'unixepoch')" if since_ms is not None else ""
        parameters: list[Any] = list(event_types)
        if since_ms is not None:
            parameters.append(since_ms / 1000)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT event_type, COUNT(*) AS total, MIN(created_at) AS first_at,
                       MAX(created_at) AS last_at
                FROM events WHERE event_type IN ({placeholders})
                {since_clause}
                GROUP BY event_type
                """,
                parameters,
            ).fetchall()
            active_days = connection.execute(
                f"""
                SELECT COUNT(DISTINCT date(created_at)) AS total
                FROM events WHERE event_type IN ({placeholders})
                {since_clause}
                """,
                parameters,
            ).fetchone()
        by_type = {str(row["event_type"]): int(row["total"]) for row in rows}
        first_values = [str(row["first_at"]) for row in rows if row["first_at"]]
        last_values = [str(row["last_at"]) for row in rows if row["last_at"]]
        return {
            "total": sum(by_type.values()),
            "first_at": min(first_values) if first_values else None,
            "last_at": max(last_values) if last_values else None,
            "active_days": int(active_days["total"]) if active_days else 0,
            "by_type": by_type,
        }

    def remember_trade(self, trade: dict[str, Any], environment: str = "PAPER_LOCAL") -> bool:
        """Guarda todos los resultados de forma idempotente; nunca solo los ganadores."""
        symbol = str(trade.get("symbol", "UNKNOWN"))
        interval = str(trade.get("interval", "UNKNOWN"))
        side = str(trade.get("side", "UNKNOWN"))
        opened_at = int(trade.get("opened_at", 0))
        closed_at = int(trade.get("closed_at", 0))
        trade_key = f"{environment}:{symbol}:{interval}:{side}:{opened_at}:{closed_at}"
        net_pnl = float(trade.get("net_pnl", 0))
        context = dict(trade.get("entry_context") or {})
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO trade_memory(
                    trade_key, environment, symbol, interval, side, opened_at,
                    closed_at, net_pnl, successful, context, trade_payload
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade_key,
                    environment,
                    symbol,
                    interval,
                    side,
                    opened_at,
                    closed_at,
                    net_pnl,
                    int(net_pnl > 0),
                    json.dumps(context, ensure_ascii=False),
                    json.dumps(trade, ensure_ascii=False),
                ),
            )
            return cursor.rowcount > 0

    def trade_memory(
        self,
        limit: int = 5000,
        *,
        environment: str | None = None,
        symbol: str | None = None,
        interval: str | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 20_000))
        filters: list[str] = []
        parameters: list[Any] = []
        for column, value in (
            ("environment", environment),
            ("symbol", symbol),
            ("interval", interval),
        ):
            if value:
                filters.append(f"{column} = ?")
                parameters.append(value)
        where = f"WHERE {' AND '.join(filters)}" if filters else ""
        parameters.append(safe_limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, environment, symbol, interval, side, opened_at, closed_at,
                       net_pnl, successful, context, trade_payload, created_at
                FROM trade_memory {where} ORDER BY closed_at DESC LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [
            {
                "id": row["id"],
                "environment": row["environment"],
                "symbol": row["symbol"],
                "interval": row["interval"],
                "side": row["side"],
                "opened_at": row["opened_at"],
                "closed_at": row["closed_at"],
                "net_pnl": row["net_pnl"],
                "successful": bool(row["successful"]),
                "context": json.loads(row["context"]),
                "trade": json.loads(row["trade_payload"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def update_trade_realized_pnl(
        self, *, symbol: str, opened_at: int, net_pnl: float
    ) -> bool:
        """Corrige el net_pnl de un trade ya registrado con el PnL realizado real
        que llegó después (rp del fill de Binance). Evita que un cierre ganador
        quede registrado como pérdida cuando el snapshot usó el markPrice antes
        de que llegara el fill real."""
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE trade_memory
                SET net_pnl = ?, successful = ?
                WHERE symbol = ? AND opened_at = ?
                  AND closed_at > 0
                """,
                (float(net_pnl), int(float(net_pnl) > 0), symbol, int(opened_at)),
            )
            return cursor.rowcount > 0

    def save_candles_batch(self, candles: list, symbol: str, interval: str) -> int:
        """Guarda un lote de velas históricas de forma idempotente (INSERT OR
        IGNORE por símbolo+intervalo+open_time). Devuelve cuántas se insertaron."""
        if not candles:
            return 0
        rows = [
            (
                symbol,
                interval,
                int(item.open_time),
                float(item.open),
                float(item.high),
                float(item.low),
                float(item.close),
                float(item.volume),
                int(item.close_time),
            )
            for item in candles
        ]
        with self._lock, self._connect() as connection:
            inserted = 0
            for row in rows:
                try:
                    cursor = connection.execute(
                        """
                        INSERT OR IGNORE INTO candles_history(
                            symbol, interval, open_time, open, high, low, close,
                            volume, close_time
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        row,
                    )
                    inserted += cursor.rowcount
                except Exception:
                    continue
            return inserted

    def candles_history_count(self, symbol: str | None = None, interval: str | None = None) -> int:
        """Cuántas velas históricas hay guardadas (opcionalmente filtradas)."""
        filters: list[str] = []
        params: list[Any] = []
        for column, value in (("symbol", symbol), ("interval", interval)):
            if value:
                filters.append(f"{column} = ?")
                params.append(value)
        where = f"WHERE {' AND '.join(filters)}" if filters else ""
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) FROM candles_history {where}", params
            ).fetchone()
            return int(row[0])

    def candles_history(
        self,
        symbol: str,
        interval: str,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 5000,
    ) -> list[dict]:
        """Consulta velas históricas guardadas, ordenadas por tiempo."""
        filters = ["symbol = ?", "interval = ?"]
        params: list[Any] = [symbol, interval]
        if start_time is not None:
            filters.append("open_time >= ?")
            params.append(int(start_time))
        if end_time is not None:
            filters.append("open_time <= ?")
            params.append(int(end_time))
        params.append(max(1, min(int(limit), 200_000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT open_time, open, high, low, close, volume, close_time
                FROM candles_history
                WHERE {' AND '.join(filters)}
                ORDER BY open_time ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [
            {
                "open_time": row[0],
                "open": row[1],
                "high": row[2],
                "low": row[3],
                "close": row[4],
                "volume": row[5],
                "close_time": row[6],
            }
            for row in rows
        ]
