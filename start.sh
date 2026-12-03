#!/usr/bin/env bash
# Arranque para Railway (y cualquier contenedor).
#
# Railway (plan gratis) duerme el servicio si no hay TRÁFICO DE SALIDA en 5-10
# minutos. El bot YA genera salida de forma continua porque mantiene WebSockets
# persistentes:
#   - Discord gateway (heartbeat cada ~41 s)  -> si AEGIS_DISCORD_BOT_TOKEN está puesto
#   - Stream en vivo de FOMO                  -> si AEGIS_FOMO_API_KEY está puesta
#   - User data stream de Binance
#   - Escaneos periódicos (memecoins cada 10 min, etc.)
#
# Aun así, este keepalive es un seguro: hace una petición de SALIDA cada 2 min,
# aunque algún WebSocket se caiga o falte una API key.
set -euo pipefail

(
  while true; do
    python - <<'PY' >/dev/null 2>&1 || true
import urllib.request
for url in ("https://api.github.com/zen", "https://1.1.1.1/cdn-cgi/trace"):
    try:
        urllib.request.urlopen(url, timeout=10).read()
        break
    except Exception:
        continue
PY
    sleep 120
  done
) &

# Pruning periódico de la base (cada 6 h) para no llenar el volumen de 0.5 GB.
# Primera pasada a los 10 min (deja que el bot cree la base).
(
  sleep 600
  while true; do
    python /app/prune_db.py || true
    sleep 21600
  done
) &

# Proceso principal del bot, en primer plano (Railway lo supervisa).
exec python -u /app/app.py
