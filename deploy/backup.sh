#!/usr/bin/env bash
# Backup consistente de la base SQLite de Aegis (WAL-safe).
# Usa la API de backup de sqlite3 (vía el python del venv), que copia una
# instantánea coherente aunque el bot esté escribiendo en ese momento.
set -euo pipefail

APP_DIR="${AEGIS_DIR:-/opt/aegis-trader}"
DB="${APP_DIR}/data/aegis.db"
DEST="${AEGIS_BACKUP_DIR:-/opt/aegis-backups}"
PY="${APP_DIR}/.venv/bin/python"
KEEP_DAYS="${AEGIS_BACKUP_KEEP_DAYS:-14}"

mkdir -p "$DEST"

if [[ ! -f "$DB" ]]; then
    echo "[backup] no existe $DB todavía; nada que copiar."
    exit 0
fi

STAMP="$(date +%F_%H%M%S)"
OUT="${DEST}/aegis-${STAMP}.db"

"$PY" - "$DB" "$OUT" <<'PY'
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(src_path)
dst = sqlite3.connect(dst_path)
with dst:
    src.backup(dst)
dst.close()
src.close()
print("[backup] ok:", dst_path)
PY

# Rotación: borra backups con más de N días.
find "$DEST" -maxdepth 1 -name 'aegis-*.db' -type f -mtime "+${KEEP_DAYS}" -delete 2>/dev/null || true
echo "[backup] rotación: conservados los últimos ${KEEP_DAYS} días en ${DEST}"
