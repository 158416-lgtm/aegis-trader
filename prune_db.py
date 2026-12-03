#!/usr/bin/env python3
"""Pruning de la base SQLite de Aegis para que no llene el volumen (Railway 0.5 GB).

- candles_history: conserva solo las últimas N velas por cada (symbol, interval).
  El bot vuelve a descargar historial bajo demanda; N=3000 cubre de sobra los
  backtests (que usan como máximo 1000 velas) y acota el tamaño de forma estable.
- events: borra eventos con más de D días.
- trade_memory / settings / snapshots: NO se tocan (son pequeños e importantes).

Hace VACUUM solo cuando conviene (archivo grande o se borró mucho), para no
reescribir la base en cada pasada.

Uso:
  python prune_db.py [ruta_db]
Variables:
  AEGIS_DB_PATH            (default /app/data/aegis.db)
  AEGIS_PRUNE_KEEP_CANDLES (default 3000)
  AEGIS_PRUNE_EVENT_DAYS   (default 30)
  AEGIS_PRUNE_VACUUM_MB    (default 120)  umbral: si el archivo supera esto, VACUUM
"""
from __future__ import annotations

import os
import sqlite3
import sys

DB = sys.argv[1] if len(sys.argv) > 1 else os.getenv("AEGIS_DB_PATH", "/app/data/aegis.db")
KEEP_CANDLES = int(os.getenv("AEGIS_PRUNE_KEEP_CANDLES", "3000"))
EVENT_DAYS = int(os.getenv("AEGIS_PRUNE_EVENT_DAYS", "30"))
VACUUM_MB = float(os.getenv("AEGIS_PRUNE_VACUUM_MB", "120"))


def mb(path: str) -> float:
    try:
        return os.path.getsize(path) / 1e6
    except OSError:
        return 0.0


def main() -> int:
    if not os.path.exists(DB):
        print(f"[prune] no existe {DB}; nada que hacer.")
        return 0
    size_before = mb(DB)

    conn = sqlite3.connect(DB, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    cur = conn.cursor()

    def count(table: str) -> int:
        try:
            return cur.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        except sqlite3.Error:
            return 0

    candles_before = count("candles_history")
    events_before = count("events")

    # Velas: conservar las últimas KEEP_CANDLES por (symbol, interval)
    deleted_candles = 0
    try:
        cur.execute("BEGIN")
        cur.execute(
            """
            DELETE FROM candles_history WHERE rowid IN (
                SELECT rid FROM (
                    SELECT rowid AS rid,
                           ROW_NUMBER() OVER (
                               PARTITION BY symbol, interval ORDER BY open_time DESC
                           ) AS rn
                    FROM candles_history
                ) WHERE rn > ?
            )
            """,
            (KEEP_CANDLES,),
        )
        deleted_candles = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
    except sqlite3.Error as error:
        conn.rollback()
        print(f"[prune] aviso candles: {error}")

    # Eventos antiguos
    deleted_events = 0
    try:
        cur.execute("BEGIN")
        cur.execute(
            "DELETE FROM events WHERE created_at < datetime('now', ?)",
            (f"-{EVENT_DAYS} days",),
        )
        deleted_events = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
    except sqlite3.Error as error:
        conn.rollback()
        print(f"[prune] aviso events: {error}")

    conn.close()

    # ¿VACUUM? Si el archivo es grande o se borró una porción grande.
    total_deleted = deleted_candles + deleted_events
    do_vacuum = (size_before >= VACUUM_MB) or (total_deleted > 50000) or (
        candles_before and total_deleted > candles_before * 0.25
    )
    if do_vacuum:
        try:
            vconn = sqlite3.connect(DB, timeout=60)
            vconn.execute("PRAGMA busy_timeout = 60000")
            vconn.execute("VACUUM")
            vconn.close()
        except sqlite3.Error as error:
            print(f"[prune] VACUUM omitido: {error}")

    size_after = mb(DB)
    print(
        f"[prune] velas {candles_before}->{candles_before - deleted_candles} "
        f"(borradas {deleted_candles}, keep {KEEP_CANDLES}/par) | "
        f"eventos {events_before}->{events_before - deleted_events} "
        f"(>{EVENT_DAYS}d) | {size_before:.1f}MB -> {size_after:.1f}MB"
        + (" | VACUUM" if do_vacuum else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
