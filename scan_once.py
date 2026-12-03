#!/usr/bin/env python3
"""Ejecuta UN escaneo de memecoins y postea alertas a Discord.

Pensado para GitHub Actions (cron): corre, alerta y sale. NO mantiene proceso
vivo ni WebSockets. Deduplica entre ejecuciones con un archivo de estado
(persistido vía actions/cache), para no repetir la misma alerta cada corrida.

Seguridad: no imprime secretos; el webhook y la API key vienen por variables de
entorno (GitHub Secrets). Con AEGIS_DRY_RUN=1 no envía nada (solo imprime).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


DRY = env("AEGIS_DRY_RUN") in {"1", "true", "yes", "on"}
WEBHOOK = env("AEGIS_ALERT_WEBHOOK_URL") or env("DISCORD_WEBHOOK_URL")
NETWORKS = [n.strip() for n in env("AEGIS_MEMECOIN_NETWORKS", "solana,bsc,base").split(",") if n.strip()]
MIN_SCORE = float(env("AEGIS_MEMECOIN_MIN_SCORE", "60"))
MAX_ALERTS = int(env("AEGIS_MAX_ALERTS", "5"))
CHECKS = int(env("AEGIS_MEMECOIN_CHECKS", "6"))
STATE_FILE = Path(env("AEGIS_STATE_FILE", "state/seen.json"))
STATE_TTL_H = float(env("AEGIS_STATE_TTL_HOURS", "24"))
FOMO = env("AEGIS_GHA_FOMO", "0") in {"1", "true", "yes"} and bool(env("AEGIS_FOMO_API_KEY"))


def load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text())
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_state(state: dict) -> None:
    cutoff = time.time() - STATE_TTL_H * 3600
    pruned = {k: v for k, v in state.items() if isinstance(v, (int, float)) and v >= cutoff}
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(pruned, separators=(",", ":")))


def post(event_type: str, payload: dict) -> bool:
    if DRY or not WEBHOOK:
        print(f"[dry] {event_type}: {payload.get('symbol')} score={payload.get('score')} verdict={payload.get('verdict')}")
        return True
    try:
        from robot.alerts import AlertManager

        AlertManager(WEBHOOK)._deliver_once(event_type, payload)  # POST síncrono
        return True
    except Exception as error:  # no romper la corrida por una alerta
        print(f"[post error] {event_type}: {error}")
        return False


def main() -> int:
    from robot.memecoin_scanner import format_alert, scan

    state = load_state()
    sent = 0
    seen_new = 0

    try:
        candidates = scan(NETWORKS, max_safety_checks=CHECKS)
    except Exception as error:
        print(f"[scan error] {error}")
        candidates = []

    for cand in candidates:
        if sent >= MAX_ALERTS:
            break
        key = cand.get("token_address") or cand.get("pool_address") or cand.get("symbol")
        if not key or key in state:
            continue
        if cand.get("score", 0) < MIN_SCORE:
            continue
        # Mismo filtro que el monitor: descartar avisos de riesgo/rug.
        if any(("riesgo" in w.lower() or "rug" in w.lower()) for w in cand.get("warnings", [])):
            continue
        seen_new += 1
        if post("MEMECOIN_CANDIDATE", format_alert(cand)):
            state[key] = time.time()
            sent += 1

    if FOMO:
        try:
            from robot.fomo_api import FomoClient, format_alert as fomo_format
            from robot.fomo_api import scan as fomo_scan

            client = FomoClient()
            for cand in fomo_scan(client):
                if sent >= MAX_ALERTS:
                    break
                key = cand.get("address") or cand.get("symbol")
                if not key or key in state:
                    continue
                if cand.get("score", 0) < MIN_SCORE or cand.get("verdict") != "PROMETEDORA":
                    continue
                if post("FOMO_CANDIDATE", fomo_format(cand)):
                    state[key] = time.time()
                    sent += 1
        except Exception as error:
            print(f"[fomo error] {error}")

    save_state(state)
    print(
        f"redes={NETWORKS} candidatos={len(candidates)} nuevos={seen_new} "
        f"enviados={sent} dry={DRY}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
