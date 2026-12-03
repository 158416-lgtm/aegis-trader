# Despliegue de Aegis Trader en la nube (Oracle Cloud — gratis 24/7)

Objetivo: que el bot corra **24/7 en una VM gratuita**, sin depender de tu PC.
**No se modifica el código del bot**: se sube tal cual y se arranca con `systemd`,
igual que en tu máquina.

> Modelo del bot: worker de larga duración con estado (SQLite), WebSockets de
> salida y dashboard en `127.0.0.1`. Por eso **necesita una VM encendida**, no un
> hosting serverless (Vercel/Netlify/Render se duermen y no sirven).

---

## Requisitos previos

- Cuenta en **Oracle Cloud** con la tarjeta **solo para verificación** (no se
  cobra en "Always Free").
- Elegir una **región fuera de EE.UU.** (p.ej. Frankfurt, Ámsterdam, Singapur):
  Binance (`fapi.binance.com`) bloquea IPs de EE.UU. y rompería la parte de Binance.
- En tu PC: `rsync` y `ssh` (vienen casi siempre; si no, `sudo apt install rsync openssh-client`).

---

## Paso 1 — Crear la VM "Always Free"

1. En Oracle Cloud → **Compute → Instances → Create instance**.
2. **Image:** *Canonical Ubuntu 24.04*.
3. **Shape:** `VM.Standard.A1.Flex` (ARM Ampere, *Always Free*). 1 OCPU / 6 GB basta
   de sobra (el bot usa ~50 MB). Si dice **"Out of capacity"**, prueba:
   - otro *Availability Domain*, o
   - bajar a 1 OCPU, o
   - usar `VM.Standard.E2.1.Micro` (AMD micro, también Always Free, x2).
4. **SSH keys:** descarga la clave privada (`.key`). Guárdala en
   `~/.ssh/oracle_aegis.key` y `chmod 600 ~/.ssh/oracle_aegis.key`.
5. **Networking:** deja la VCN por defecto. La lista de seguridad ya abre **solo
   el puerto 22 (SSH)**. **NO abras el 8080** (el dashboard se accede por túnel).
6. Crea la instancia y apunta la **IP pública**.

---

## Paso 2 — Conectar por SSH

```bash
chmod 600 ~/.ssh/oracle_aegis.key
ssh -i ~/.ssh/oracle_aegis.key ubuntu@<IP_PUBLICA>
```

---

## Paso 3 — Preparar el sistema (en la VM)

```bash
sudo apt update
sudo apt install -y python3 python3-venv rsync
```

(Opcional, firewall local: `sudo ufw allow OpenSSH && sudo ufw enable` — la lista
de seguridad de Oracle ya bloquea el resto.)

---

## Paso 4 — Subir el proyecto desde tu PC

Ejecuta **en tu PC** (no en la VM):

```bash
rsync -av --delete \
  --exclude '.venv' --exclude 'data' --exclude 'logs' \
  --exclude '.env' --exclude '__pycache__' --exclude '.git' \
  -e "ssh -i ~/.ssh/oracle_aegis.key" \
  ~/Documentos/trading_robot/ ubuntu@<IP_PUBLICA>:/tmp/aegis-trader/
```

Luego, en la VM, muévelo a `/opt/aegis-trader`:

```bash
sudo mkdir -p /opt/aegis-trader
sudo rsync -a /tmp/aegis-trader/ /opt/aegis-trader/
```

### 4b — Subir tu `.env` (tus claves)

En tu PC:

```bash
scp -i ~/.ssh/oracle_aegis.key ~/Documentos/trading_robot/.env ubuntu@<IP_PUBLICA>:/tmp/aegis.env
```

El instalador lo moverá a `/opt/aegis-trader/.env` con permisos 600.

> ¿Quieres conservar el histórico de alertas? Opcional, en tu PC:
> ```bash
> scp -i ~/.ssh/oracle_aegis.key ~/Documentos/trading_robot/data/aegis.db ubuntu@<IP_PUBLICA>:/tmp/aegis.db
> ```
> y en la VM: `sudo install -o aegis -g aegis -m 644 /tmp/aegis.db /opt/aegis-trader/data/aegis.db`
> (hazlo **después** del paso 5; si no, empieza con base nueva).

---

## Paso 5 — Instalar y arrancar (en la VM)

```bash
sudo bash /opt/aegis-trader/deploy/install_server.sh
```

Esto crea el usuario `aegis`, ajusta permisos, instala el venv, registra el
servicio `systemd` y el backup diario, y lo arranca. Al final verás el estado.

---

## Paso 6 — Verificar

```bash
systemctl status aegis-trader --no-pager
journalctl -u aegis-trader -f        # logs en vivo (Ctrl+C para salir)
```

Deberías ver el arranque y, si tienes la clave de FOMO, la conexión del stream.
Comprueba también:

```bash
sudo -u aegis /opt/aegis-trader/aegis.sh doctor
```

---

## Paso 7 — Ver el dashboard (sin abrir puertos)

El dashboard escucha en `127.0.0.1:8080` dentro de la VM. Para verlo desde tu PC,
abre un **túnel SSH**:

```bash
ssh -i ~/.ssh/oracle_aegis.key -L 8080:127.0.0.1:8080 ubuntu@<IP_PUBLICA> -N
```

Y en tu navegador: **http://localhost:8080**

> Así **nunca expones** el panel a internet. Recuerda que tiene endpoints que
> cierran posiciones/cambian config: no lo publiques abierto.

### Opción: URL cómoda con Cloudflare Tunnel (gratis, con login)

Solo si de verdad quieres una URL sin túnel. **Nunca** lo dejes público sin login:

```bash
# En la VM
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o cloudflared
sudo install -m 755 cloudflared /usr/local/bin/cloudflared
# Túnel con acceso restringido (configura Cloudflare Access con tu email):
cloudflared tunnel login
cloudflared tunnel create aegis
# ...sigue la guía: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/
```

Con **Cloudflare Access** (gratis hasta 50 usuarios) le pones login por email.
Si no quieres configurar eso, **quédate con el túnel SSH** del Paso 7.

---

## Paso 8 — Backups (ya instalado)

El instalador activa `aegis-backup.timer` (diario a las 04:30) que copia la base
de forma consistente a `/opt/aegis-backups/` y rota los últimos 14 días.

```bash
systemctl list-timers aegis-backup.timer
sudo systemctl start aegis-backup.service   # forzar uno ahora
ls -lh /opt/aegis-backups/
```

---

## Paso 9 — Actualizar el bot más adelante

Desde tu PC, repite el `rsync` del Paso 4 (excluyendo `.venv`, `data`, `.env`) y
luego en la VM:

```bash
sudo chown -R aegis:aegis /opt/aegis-trader
sudo -u aegis /opt/aegis-trader/aegis.sh install   # por si cambian dependencias
sudo systemctl restart aegis-trader
```

---

## Paso 10 — Apagar la copia local

Cuando confirmes que la nube va bien, **detén la copia local** para no duplicar
alertas de Discord ni divergir bases:

```bash
# En tu PC
systemctl --user disable --now aegis-trader.service
```

---

## Comandos útiles (chuleta)

| Acción | Comando |
|---|---|
| Estado | `systemctl status aegis-trader` |
| Logs en vivo | `journalctl -u aegis-trader -f` |
| Reiniciar | `sudo systemctl restart aegis-trader` |
| Parar | `sudo systemctl stop aegis-trader` |
| Dashboard | `ssh -i <key> -L 8080:127.0.0.1:8080 ubuntu@<IP> -N` → `http://localhost:8080` |
| Backup manual | `sudo systemctl start aegis-backup.service` |
| Doctor | `sudo -u aegis /opt/aegis-trader/aegis.sh doctor` |

---

## Notas y avisos

- **Región:** fuera de EE.UU. si quieres que la parte de Binance funcione.
- **Oracle "idle reclaim":** Oracle puede reclamar instancias ARM *inactivas*; tu
  bot tiene tráfico constante, así que no está idle → riesgo bajo.
- **Secretos:** `.env` queda en `600` y propiedad de `aegis`. Nunca lo subas a git.
- **Capacidad A1:** si no hay capacidad, reintenta otro día/AD o usa `E2.1.Micro`.
- **Coste:** dentro de *Always Free* no se cobra; la tarjeta es solo verificación.
  Verifica siempre los límites vigentes en la consola de Oracle.
