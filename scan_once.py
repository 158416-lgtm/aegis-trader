#!/usr/bin/env python3
"""Ejecuta UN escaneo de memecoins y postea alertas a Discord (GitHub Actions).

Corre, alerta y sale. NO mantiene proceso vivo ni WebSockets. Usa los MISMOS
módulos y el MISMO webhook de Discord que el bot local (robot.memecoin_scanner,
robot.fomo_api, robot.alerts), así las alertas llegan igual que antes.

- Dedup entre ejecuciones con un archivo de estado (persistido vía actions/cache).
- (b) Latido: si no hay alertas, manda un "sigo vivo" como máximo cada
  AEGIS_HEARTBEAT_HOURS horas (para saber que el bot está activo sin spam).
Seguridad: no imprime secretos; webhook/API key vienen por entorno (Secrets).
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def env(name: str, default: str = "") -> str:
    value = (os.environ.get(name, "") or "").strip()
    return value if value else default


DRY = env("AEGIS_DRY_RUN") in {"1", "true", "yes", "on"}
WEBHOOK = env("AEGIS_ALERT_WEBHOOK_URL") or env("DISCORD_WEBHOOK_URL")
NETWORKS = [n.strip() for n in env("AEGIS_MEMECOIN_NETWORKS", "solana,bsc,base").split(",") if n.strip()]
MIN_SCORE = float(env("AEGIS_MEMECOIN_MIN_SCORE", "60"))
MAX_ALERTS = int(env("AEGIS_MAX_ALERTS", "5"))
CHECKS = int(env("AEGIS_MEMECOIN_CHECKS", "6"))
STATE_FILE = Path(env("AEGIS_STATE_FILE", "state/seen.json"))
STATE_TTL_H = float(env("AEGIS_STATE_TTL_HOURS", "24"))

FOMO = env("AEGIS_GHA_FOMO", "0") in {"1", "true", "yes"} and bool(env("AEGIS_FOMO_API_KEY"))
FOMO_ENRICH = int(env("AEGIS_FOMO_ENRICH", "0"))       # 0 = solo boards (ahorra créditos)
FOMO_EVERY_HOURS = int(env("AEGIS_FOMO_EVERY_HOURS", "2"))  # cada cuántas horas corre FOMO
HEARTBEAT_HOURS = float(env("AEGIS_HEARTBEAT_HOURS", "6"))

# Modo de PRUEBA: manda una alerta de ejemplo (mismo formato) y sale.
TEST_ALERT = env("AEGIS_TEST_ALERT", "") in {"1", "true", "yes", "on"}

HB_KEY = "_meta_heartbeat"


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
    pruned: dict = {}
    for key, value in state.items():
        if key == HB_KEY:
            pruned[key] = value
        elif isinstance(value, (int, float)) and value >= cutoff:
            pruned[key] = value
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(pruned, separators=(",", ":")))


def post(event_type: str, payload: dict) -> bool:
    """Alerta normal (mismo formato que el bot local)."""
    if DRY or not WEBHOOK:
        print(f"[dry] {event_type}: {payload.get('symbol')} score={payload.get('score')} verdict={payload.get('verdict')}")
        return True
    try:
        from robot.alerts import AlertManager

        AlertManager(WEBHOOK)._deliver_once(event_type, payload)  # POST síncrono
        return True
    except Exception as error:
        print(f"[post error] {event_type}: {error}")
        return False


def post_raw(content: str) -> bool:
    """Mensaje simple a Discord (para el latido/resumen)."""
    if DRY or not WEBHOOK:
        print(f"[dry raw] {content}")
        return True
    try:
        from robot.alerts import AlertManager

        if not AlertManager._is_discord_webhook(WEBHOOK):
            return False
        body = json.dumps({"username": "Aegis Trader", "content": content[:1900]}).encode()
        req = urllib.request.Request(
            WEBHOOK,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "Aegis-Trader/actions"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= int(getattr(resp, "status", 204)) < 300
    except Exception as error:
        print(f"[heartbeat error] {error}")
        return False


def fomo_due() -> bool:
    """FOMO boards solo cada FOMO_EVERY_HOURS horas (controla créditos). 0 = siempre."""
    if FOMO_EVERY_HOURS <= 0:
        return True
    now = datetime.now(timezone.utc)
    return (now.hour % FOMO_EVERY_HOURS == 0) and (now.minute < 5)


def main() -> int:
    from robot.memecoin_scanner import format_alert, scan

    if TEST_ALERT:
        fake = {
            "network": "solana",
            "symbol": "PRUEBA-AEGIS",
            "score": 99.0,
            "verdict": "PRUEBA",
            "token_address": "TEST-ALERT-0000",
            "link": "",
            "liquidity_usd": 123456,
            "volume_h24": 654321,
            "fdv_usd": 987654,
            "age_minutes": 42,
            "buys": 100,
            "sells": 20,
            "safety": "prueba",
            "warnings": ["MENSAJE DE PRUEBA, no es una memecoin real"],
            "reasons": ["verificación del canal Discord de Aegis"],
        }
        ok = post("MEMECOIN_CANDIDATE", format_alert(fake))
        print(f"test_alert enviado={ok}")
        return 0

    state = load_state()
    sent = 0
    passed = 0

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
        if any(("riesgo" in w.lower() or "rug" in w.lower()) for w in cand.get("warnings", [])):
            continue
        passed += 1
        if post("MEMECOIN_CANDIDATE", format_alert(cand)):
            state[key] = time.time()
            sent += 1

    fomo_ran = False
    if FOMO and fomo_due():
        fomo_ran = True
        try:
            from robot.fomo_api import FomoClient, format_alert as fomo_format
            from robot.fomo_api import scan as fomo_scan

            client = FomoClient()
            for cand in fomo_scan(client, enrich_top=FOMO_ENRICH):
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

    # (b) Latido: sin alertas nuevas y ya pasó el intervalo -> "sigo vivo".
    now = time.time()
    last_hb = float(state.get(HB_KEY, 0) or 0)
    heartbeat = False
    if sent == 0 and (now - last_hb) >= HEARTBEAT_HOURS * 3600:
        text = (
            "💓 **Aegis activo** · escaneo sin candidatas nuevas"
            f" · redes: {','.join(NETWORKS)}"
            f" · {datetime.now(timezone.utc).strftime('%d-%m %H:%M')} UTC"
        )
        if post_raw(text):
            state[HB_KEY] = now
            heartbeat = True

    save_state(state)
    print(
        f"redes={NETWORKS} candidatos={len(candidates)} pasaron_filtro={passed} "
        f"enviados={sent} fomo={fomo_ran} heartbeat={heartbeat} dry={DRY}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
