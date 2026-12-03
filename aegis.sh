#!/usr/bin/env bash
# Aegis Trader - lanzador para GNU/Linux
#
# Uso:
#   ./aegis.sh               # arranca en primer plano (Ctrl+C detiene)
#   ./aegis.sh install       # primera instalación: venv, dependencias y .env
#   ./aegis.sh doctor        # comprueba el entorno y los requisitos
#   ./aegis.sh start         # arranca en segundo plano (daemon)
#   ./aegis.sh stop          # detiene el daemon
#   ./aegis.sh restart       # reinicia el daemon
#   ./aegis.sh status        # estado del daemon
#   ./aegis.sh logs          # sigue los registros (Ctrl+C para salir)
#   ./aegis.sh run           # arranca y abre el dashboard en el navegador
#   ./aegis.sh desktop       # crea acceso directo en el menú de aplicaciones
#   ./aegis.sh service       # genera una unidad systemd de usuario
#
# Configuración: variables en .env (puerto, claves, modo testnet, etc.).
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_MIN="3.10"
APP="$PROJECT_DIR/app.py"
VENV="$PROJECT_DIR/.venv"
ENV_FILE="$PROJECT_DIR/.env"
DATA_DIR="$PROJECT_DIR/data"
LOGS_DIR="$PROJECT_DIR/logs"
PID_FILE="$LOGS_DIR/aegis.pid"
LOG_FILE="$LOGS_DIR/aegis.log"
ERR_FILE="$LOGS_DIR/aegis.err"

log() { echo "[aegis] $*"; }
die() { echo "[aegis] error: $*" >&2; exit 1; }

find_python() {
    local candidate version
    for candidate in python3.12 python3.11 python3.10 python3; do
        if command -v "$candidate" >/dev/null 2>&1; then
            version="$("$candidate" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "0.0")"
            if [[ "$(printf '%s\n%s\n' "$PYTHON_MIN" "$version" | sort -V | head -n1)" == "$PYTHON_MIN" ]]; then
                printf '%s' "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

PYTHON="$(find_python || true)"

ensure_env_file() {
    if [[ ! -f "$ENV_FILE" && -f "$PROJECT_DIR/.env.example" ]]; then
        cp "$PROJECT_DIR/.env.example" "$ENV_FILE"
        log "creado $ENV_FILE desde .env.example; edítalo con tus credenciales"
    fi
}

load_env() {
    ensure_env_file
    if [[ -f "$ENV_FILE" ]]; then
        while IFS='=' read -r key value; do
            key="${key%%[[:space:]]*}"; value="${value%[[:space:]]}"
            [[ -z "$key" || "$key" =~ ^# ]] && continue
            # El archivo .env tiene menor precedencia que las variables ya exportadas
            # (por ejemplo PORT=8099 en la línea de comandos).
            if [[ -z "${!key+x}" ]]; then
                export "$key=$value"
            fi
        done < "$ENV_FILE"
    fi
}

ensure_venv() {
    if [[ ! -x "$VENV/bin/python" ]]; then
        log "creando entorno virtual en $VENV"
        command -v "$PYTHON" >/dev/null 2>&1 || die "no se encontró Python $PYTHON_MIN+ (instala python3)"
        "$PYTHON" -m venv "$VENV"
    fi
    if [[ -f "$PROJECT_DIR/requirements.txt" ]]; then
        if ! "$VENV/bin/python" -c "import websocket" >/dev/null 2>&1; then
            log "instalando dependencias (requirements.txt)"
            "$VENV/bin/pip" install -q -r "$PROJECT_DIR/requirements.txt"
        fi
    fi
}

ensure_dirs() {
    mkdir -p "$DATA_DIR" "$LOGS_DIR"
}

cmd_install() {
    [[ -n "$PYTHON" ]] || die "no se encontró Python $PYTHON_MIN+ (instala python3)"
    ensure_dirs
    ensure_venv
    ensure_env_file
    log "instalación completa. Arranca con: ./aegis.sh"
}

cmd_doctor() {
    log "directorio: $PROJECT_DIR"
    if [[ -n "$PYTHON" ]]; then
        log "python: $PYTHON ($("$PYTHON" --version 2>&1))"
    else
        log "python: FALTA (se requiere $PYTHON_MIN+)"
    fi
    if [[ -x "$VENV/bin/python" ]]; then
        log "venv: ok ($VENV)"
        "$VENV/bin/python" -c "import websocket" >/dev/null 2>&1 \
            && log "dependencias: ok" || log "dependencias: pendientes (ejecuta ./aegis.sh install)"
    else
        log "venv: no creado (ejecuta ./aegis.sh install)"
    fi
    [[ -f "$ENV_FILE" ]] && log ".env: ok" || log ".env: no existe (se crea en install)"
    if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        log "estado: EN EJECUCIÓN (pid $(cat "$PID_FILE"))"
    else
        log "estado: detenido"
    fi
}

cmd_start() {
    ensure_dirs
    ensure_venv
    load_env
    if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        die "ya está en ejecución (pid $(cat "$PID_FILE")). Usa: ./aegis.sh restart"
    fi
    local port="${PORT:-8080}"
    if curl -fsS -m 2 "http://localhost:$port/api/state" >/dev/null 2>&1; then
        log "el bot ya está activo en http://localhost:$port (servicio systemd o daemon previo)"
        return 0
    fi
    [[ -x "$VENV/bin/python" ]] || die "ejecuta antes: ./aegis.sh install"
    nohup "$VENV/bin/python" -u "$APP" >>"$LOG_FILE" 2>>"$ERR_FILE" &
    echo $! > "$PID_FILE"
    sleep 1
    if kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        log "arrancado (pid $(cat "$PID_FILE")). Dashboard: http://localhost:${PORT:-8080}"
    else
        rm -f "$PID_FILE"
        die "el proceso no arrancó; revisa: ./aegis.sh logs"
    fi
}

cmd_stop() {
    if [[ ! -f "$PID_FILE" ]]; then
        log "no hay daemon registrado"
        return 0
    fi
    pid="$(cat "$PID_FILE")"
    if kill -0 "$pid" 2>/dev/null; then
        kill "$pid"
        for _ in $(seq 1 20); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 0.5
        done
        kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
        log "detenido (pid $pid)"
    else
        log "el proceso ya no existe"
    fi
    rm -f "$PID_FILE"
}

cmd_status() {
    if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
        log "en ejecución (pid $(cat "$PID_FILE"))"
    else
        log "detenido"
    fi
}

cmd_logs() {
    [[ -f "$LOG_FILE" ]] || die "sin registros todavía"
    exec tail -f "$LOG_FILE"
}

cmd_run() {
    ensure_dirs
    ensure_venv
    load_env
    cmd_start
    local port="${PORT:-8080}"
    for _ in $(seq 1 20); do
        if curl -fsS "http://localhost:$port/api/state" >/dev/null 2>&1; then
            break
        fi
        sleep 0.5
    done
    if [[ -n "${DISPLAY:-${WAYLAND_DISPLAY:-}}" ]] && command -v xdg-open >/dev/null 2>&1; then
        xdg-open "http://localhost:$port" >/dev/null 2>&1 || true
    fi
    log "dashboard: http://localhost:$port  (detén con: ./aegis.sh stop)"
    sleep 3
    cmd_logs
}

cmd_desktop() {
    ensure_env_file
    local apps_dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    mkdir -p "$apps_dir"
    cat > "$apps_dir/aegis-trader.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Aegis Trader
Comment=Robot de trading Binance USD-S-M Futures
Exec="$PROJECT_DIR/aegis.sh" run
Terminal=false
Categories=Finance;Office;
EOF
    chmod +x "$apps_dir/aegis-trader.desktop"
    log "acceso directo creado: $apps_dir/aegis-trader.desktop"
    update-desktop-database "$apps_dir" >/dev/null 2>&1 || true
}

cmd_service() {
    local unit="$HOME/.config/systemd/user/aegis-trader.service"
    mkdir -p "$(dirname "$unit")"
    cat > "$unit" <<EOF
[Unit]
Description=Aegis Trader (Binance futures bot)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_DIR
ExecStart="$PROJECT_DIR/aegis.sh"
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF
    log "unidad creada: $unit"
    log "actívala con:"
    log "  systemctl --user daemon-reload"
    log "  systemctl --user enable --now aegis-trader"
    log "  systemctl --user status aegis-trader"
}

case "${1:-}" in
    install) cmd_install ;;
    doctor) cmd_doctor ;;
    start) cmd_start ;;
    stop) cmd_stop ;;
    restart) cmd_stop; cmd_start ;;
    status) cmd_status ;;
    logs) cmd_logs ;;
    run) cmd_run ;;
    desktop) cmd_desktop ;;
    service) cmd_service ;;
    *)
        ensure_dirs
        ensure_venv
        load_env
        exec "$VENV/bin/python" -u "$APP"
        ;;
esac
