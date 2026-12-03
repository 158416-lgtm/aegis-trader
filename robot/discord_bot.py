"""Bot de Discord para controlar el bot de trading.

Se conecta al gateway de Discord (websocket) con el token del bot, escucha
mensajes en los canales donde tiene permisos y responde a comandos:

  !posiciones      -> muestra las posiciones abiertas con su P&L
  !estado          -> estado general (running, capital, señal)
  !cerrar SIMBOLO  -> cierra la posición de ese símbolo
  !cerrar todas    -> cierra todas las posiciones abiertas
  !resumen         -> fuerza un resumen de posiciones ahora
  !ayuda           -> lista los comandos disponibles

El resumen periódico de posiciones se envía cada `interval_seconds` (por defecto
2 horas) al canal configurado (o al primer canal donde el bot tenga acceso).

Para no introducir dependencias nuevas, se usa el cliente websocket que ya está
en requirements (websocket-client) y las llamadas REST de Discord vía urllib.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request

import websocket  # websocket-client

REST_API = "https://discord.com/api/v10"
GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11


class DiscordBot:
    """Escucha comandos y envía resúmenes periódicos a Discord."""

    def __init__(
        self,
        token: str = "",
        *,
        interval_seconds: int = 7200,
        get_positions=None,
        get_state=None,
        close_position=None,
        close_all=None,
        on_event=None,
    ):
        self.token = token.strip()
        self.interval_seconds = max(60, int(interval_seconds))
        # Callbacks que provee la aplicación (app.py) para operar el bot.
        self._get_positions = get_positions
        self._get_state = get_state
        self._close_position = close_position
        self._close_all = close_all
        self._on_event = on_event or (lambda _name, _data: None)
        self.channel_id: str | None = None
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.last_error: str | None = None
        self.connected = False

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def status(self) -> dict:
        return {
            "configured": self.configured,
            "connected": self.connected,
            "channel_id": self.channel_id,
            "last_error": self.last_error,
            "interval_seconds": self.interval_seconds,
        }

    def start(self) -> None:
        if not self.configured or self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True, name="discord-bot")
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    # ------------------------------------------------------------------ API
    def _api(self, method: str, path: str, payload: dict | None = None) -> dict | None:
        url = f"{REST_API}{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bot {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "AegisTrader (discord bot)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as error:
            self.last_error = f"HTTP {error.code}: {error.read()[:200]!r}"
            return None
        except Exception as error:
            self.last_error = str(error)
            return None

    def _send(self, content: str) -> bool:
        if not self.channel_id:
            return False
        result = self._api("POST", f"/channels/{self.channel_id}/messages", {"content": content[:1900]})
        return result is not None

    # ----------------------------------------------------------------- run
    def _run(self) -> None:
        # 1) Descubrir el canal donde el bot puede escribir.
        self._discover_channel()
        # 2) Conexión al gateway para escuchar mensajes.
        self._ensure_periodic_summary_thread()
        while self._running:
            try:
                ws = websocket.create_connection(GATEWAY, timeout=30)
                self.connected = True
                self._gateway_loop(ws)
            except Exception as error:
                self.last_error = str(error)
                self.connected = False
            time.sleep(5)

    def _discover_channel(self) -> None:
        # Busca el primer canal de texto donde el bot pueda enviar mensajes.
        guilds = self._api("GET", "/users/@me/guilds")
        if not isinstance(guilds, list):
            return
        for guild in guilds:
            gid = guild.get("id")
            channels = self._api("GET", f"/guilds/{gid}/channels")
            if not isinstance(channels, list):
                continue
            for channel in channels:
                if channel.get("type") == 0:  # GUILD_TEXT
                    self.channel_id = channel.get("id")
                    return

    def _gateway_loop(self, ws) -> None:
        heartbeat_interval = 41_250  # default, se actualiza con HELLO
        last_beat = 0.0
        while self._running:
            # El timeout corto permite revisar el heartbeat sin que recv() bloquee.
            # Un timeout de recv() NO es un fallo: solo significa que no llegaron
            # datos en ese lapso; se continúa para enviar el heartbeat a tiempo.
            try:
                ws.settimeout(5)
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                raw = None
            except Exception as error:
                self.connected = False
                self.last_error = f"Gateway cerrado: {error}"
                return  # reconexión
            if raw is not None and not raw:
                self.connected = False
                self.last_error = "Gateway: frame vacío / cierre de conexión"
                return
            if raw is not None:
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                op = msg.get("op")
                # OP 8 = Close frame: la conexión se está cerrando -> reconectar.
                if op == 8:
                    self.connected = False
                    self.last_error = f"Gateway close frame: {msg.get('d')}"
                    return
                if op == OP_HELLO:
                    heartbeat_interval = msg.get("d", {}).get("heartbeat_interval", 41_250)
                    self._identify(ws)
                    last_beat = time.time()
                    ws.send(json.dumps({"op": OP_HEARTBEAT, "d": None}))
                elif op == OP_DISPATCH:
                    if msg.get("t") == "READY":
                        self.connected = True
                        self._on_event("DISCORD_READY", {})
                    elif msg.get("t") == "MESSAGE_CREATE":
                        data = msg.get("d", {})
                        self._on_event(
                            "DISCORD_MESSAGE_RECEIVED",
                            {"author": (data.get("author") or {}).get("username"), "content": str(data.get("content") or "")[:60]},
                        )
                        self._handle_message(data)
                elif op == OP_HEARTBEAT:
                    ws.send(json.dumps({"op": OP_HEARTBEAT, "d": None}))
                    last_beat = time.time()
                elif op == OP_HEARTBEAT_ACK:
                    last_beat = time.time()
            # El heartbeat se mantiene SIEMPRE, incluso cuando recv() agota su
            # timeout sin recibir datos. Sin esto, la conexión se cae por inactividad.
            now = time.time()
            if now - last_beat > heartbeat_interval / 1000:
                try:
                    ws.send(json.dumps({"op": OP_HEARTBEAT, "d": None}))
                except Exception:
                    self.connected = False
                    return
                last_beat = now

    def _identify(self, ws) -> None:
        identify = {
            "op": OP_IDENTIFY,
            "d": {
                "token": self.token,
                "intents": 512 | 32768,  # GUILD_MESSAGES + MESSAGE_CONTENT
                "properties": {
                    "os": "linux",
                    "browser": "aegis",
                    "device": "aegis",
                },
            },
        }
        ws.send(json.dumps(identify))

    # ------------------------------------------------------------- commands
    def _handle_message(self, data: dict) -> None:
        content = str(data.get("content", "")).strip()
        author = data.get("author", {})
        if author.get("bot"):
            return
        if not content.startswith("!"):
            return
        parts = content[1:].split()
        command = parts[0].lower()
        args = parts[1:]
        if command == "posiciones" or command == "p":
            self._send(self._positions_text())
        elif command == "estado":
            self._send(self._state_text())
        elif command == "cerrar":
            self._send(self._close_command(args))
        elif command == "resumen":
            self._send(self._positions_text())
        elif command == "ayuda" or command == "help":
            self._send(self._help_text())

    def _help_text(self) -> str:
        return (
            "**Comandos del bot**\n"
            "`!posiciones` / `!p` — posiciones abiertas con su P&L\n"
            "`!estado` — estado general (capital, running, señal)\n"
            "`!cerrar SIMBOLO` — cierra la posición de ese símbolo\n"
            "`!cerrar todas` — cierra todas las posiciones\n"
            "`!resumen` — resumen de posiciones ahora\n"
            "`!ayuda` — esta lista\n"
        )

    def _positions_text(self) -> str:
        positions = self._get_positions() if self._get_positions else []
        if not positions:
            return "📭 **No hay posiciones abiertas**"
        lines = ["📊 **POSICIONES ABIERTAS**"]
        total = 0.0
        for p in positions:
            amt = float(p.get("positionAmt") or 0)
            if amt == 0:
                continue
            side = "LONG" if amt > 0 else "SHORT"
            upnl = float(p.get("unRealizedProfit") or 0)
            total += upnl
            entry = float(p.get("entryPrice") or 0)
            mark = float(p.get("markPrice") or 0)
            move = (mark - entry) / entry * 100 if entry else 0
            lines.append(
                f"• {p.get('symbol')} **{side}** · entrada {entry:.4f} · P&L "
                f"{upnl:+.2f} USDT ({move:+.2f}%)"
            )
        lines.append(f"\n**Total no realizado: {total:+.2f} USDT**")
        return "\n".join(lines)

    def _state_text(self) -> str:
        state = self._get_state() if self._get_state else {}
        if not state:
            return "❓ No hay estado disponible"
        running = state.get("running")
        status = "🟢 EN MARCHA" if running else "⏸️ PAUSADO"
        signal = state.get("signal", {}) or {}
        return (
            f"**Estado del bot**\n"
            f"• {status}\n"
            f"• Capital: {state.get('equity', 0):.2f} USDT\n"
            f"• G&P realizado: {state.get('realized_pnl', 0):+.2f} USDT\n"
            f"• Señal: {signal.get('action', '?')} (score {signal.get('score', 0)})"
        )

    def _close_command(self, args: list[str]) -> str:
        if not args:
            return "Uso: `!cerrar SIMBOLO` o `!cerrar todas`"
        target = args[0].upper()
        if target == "TODAS":
            if self._close_all:
                result = self._close_all()
                return f"✅ Cierre solicitado: {result}"
            return "❌ No hay función de cierre disponible"
        symbol = target if target.endswith("USDT") else f"{target}USDT"
        if self._close_position:
            try:
                result = self._close_position(symbol)
                return f"✅ Cierre de {symbol}: {result}"
            except Exception as error:
                return f"❌ Error cerrando {symbol}: {error}"
        return "❌ No hay función de cierre disponible"

    # ------------------------------------------------ periodic summary
    def _ensure_periodic_summary_thread(self) -> None:
        thread = threading.Thread(target=self._periodic_summary, daemon=True, name="discord-summary")
        thread.start()

    def _periodic_summary(self) -> None:
        while self._running:
            time.sleep(self.interval_seconds)
            if not self._running or not self.channel_id:
                continue
            text = self._positions_text()
            if text and "No hay posiciones" not in text:
                self._send(f"⏰ **Resumen periódico**\n{text}")


def _send_discord_message(webhook_url: str, content: str) -> bool:
    """Envía un mensaje a un webhook de Discord."""
    payload = json.dumps({"content": content[:1900]}).encode()
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 204
    except Exception:
        return False
