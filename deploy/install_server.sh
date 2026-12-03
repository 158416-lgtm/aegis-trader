#!/usr/bin/env bash
# Instalador del lado del SERVIDOR (ejecutar con sudo en la VM).
# Idempotente: se puede volver a correr sin romper nada.
#
# Qué hace:
#   1. Crea el usuario de sistema `aegis` (si no existe).
#   2. Ajusta permisos del proyecto y de .env (600).
#   3. Importa /tmp/aegis.env como .env si está presente (o crea uno desde
#      .env.example y avisa).
#   4. Crea el venv e instala dependencias (vía aegis.sh install).
#   5. Instala y arranca las unidades systemd (servicio + backup diario).
#
# Variables opcionales: AEGIS_DIR (default /opt/aegis-trader), AEGIS_USER (aegis)
set -euo pipefail

APP_DIR="${AEGIS_DIR:-/opt/aegis-trader}"
APP_USER="${AEGIS_USER:-aegis}"
APP_HOME="/home/${APP_USER}"
UNIT_DIR="/etc/systemd/system"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "ERROR: ejecuta este script con sudo." >&2
    exit 1
fi
if [[ ! -f "$APP_DIR/aegis.sh" ]]; then
    echo "ERROR: no encuentro $APP_DIR/aegis.sh. ¿Subiste el proyecto a $APP_DIR?" >&2
    exit 1
fi
command -v python3 >/dev/null || { echo "Falta python3. Instala: sudo apt install -y python3 python3-venv"; exit 1; }
python3 -c 'import venv' 2>/dev/null || { echo "Falta python3-venv. Instala: sudo apt install -y python3 python3-venv"; exit 1; }

# 1) Usuario de sistema
if ! id "$APP_USER" >/dev/null 2>&1; then
    echo "[install] creando usuario de sistema $APP_USER"
    useradd --system -m -d "$APP_HOME" -s /usr/sbin/nologin "$APP_USER"
fi

# 2) Permisos del proyecto
echo "[install] ajustando permisos de $APP_DIR"
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod +x "$APP_DIR/aegis.sh"
[[ -f "$APP_DIR/deploy/backup.sh" ]] && chmod +x "$APP_DIR/deploy/backup.sh"

# 3) .env
if [[ -f /tmp/aegis.env ]]; then
    echo "[install] importando .env desde /tmp/aegis.env"
    install -m 600 -o "$APP_USER" -g "$APP_USER" /tmp/aegis.env "$APP_DIR/.env"
    rm -f /tmp/aegis.env
elif [[ ! -f "$APP_DIR/.env" ]]; then
    if [[ -f "$APP_DIR/.env.example" ]]; then
        install -m 600 -o "$APP_USER" -g "$APP_USER" "$APP_DIR/.env.example" "$APP_DIR/.env"
        echo "[install] AVISO: se creó .env desde .env.example."
        echo "          EDITA $APP_DIR/.env con tus claves y luego: sudo systemctl restart aegis-trader"
    fi
fi
if [[ -f "$APP_DIR/.env" ]]; then
    chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
    chmod 600 "$APP_DIR/.env"
fi

# 4) venv + dependencias
echo "[install] creando venv e instalando dependencias (como $APP_USER)"
runuser -u "$APP_USER" -- env HOME="$APP_HOME" "$APP_DIR/aegis.sh" install

# 5) systemd
echo "[install] instalando unidades systemd"
install -m 644 "$APP_DIR/deploy/aegis-trader.service" "$UNIT_DIR/aegis-trader.service"
install -m 644 "$APP_DIR/deploy/aegis-backup.service" "$UNIT_DIR/aegis-backup.service"
install -m 644 "$APP_DIR/deploy/aegis-backup.timer"   "$UNIT_DIR/aegis-backup.timer"
systemctl daemon-reload
systemctl enable --now aegis-trader.service
systemctl enable --now aegis-backup.timer

sleep 2
echo
systemctl --no-pager --full status aegis-trader.service || true
echo
echo "[install] LISTO."
echo "  - Logs en vivo:     journalctl -u aegis-trader -f"
echo "  - Reiniciar:        sudo systemctl restart aegis-trader"
echo "  - Estado backup:    systemctl list-timers aegis-backup.timer"
echo "  - Dashboard (desde tu PC): ssh -L 8080:127.0.0.1:8080 ubuntu@<IP>  y abre http://localhost:8080"
