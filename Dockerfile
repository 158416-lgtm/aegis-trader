# Imagen para desplegar Aegis Trader en PaaS (Railway / Northflank / cualquier
# host de contenedores). No modifica el bot: arranca app.py tal cual.
#
# Importante: el bot corre como WORKER (no necesita puerto público). El
# dashboard escucha en 127.0.0.1:8080 dentro del contenedor y no se expone;
# la interfaz real es Discord. Monta un volumen persistente en /app/data para
# conservar la SQLite (aegis.db).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Dependencias primero (mejor caché de capas)
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Código del bot
COPY . .

# Carpetas de datos (se sobrescriben/superponen con el volumen persistente)
RUN mkdir -p /app/data /app/logs && chmod +x /app/start.sh

# start.sh lanza un keepalive de salida (para que Railway no duerma el worker)
# y arranca el bot tal cual. Al ser un worker, no se publica ningún puerto.
CMD ["bash", "start.sh"]
