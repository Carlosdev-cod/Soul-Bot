"""
soul_agent.py
=============
Agente de Telegram (cuenta de usuario, no bot) que aprende tu patrón de
escritura, lo plasma en Soul.md y responde como tú en chats autorizados.

Requisitos:
  - pip install -r requirements.txt   (ver README; tgcrypto es opcional)
  - python soul_agent.py --init       (crea config.json desde el ejemplo)
  - Editar config.json con tus creds de Telegram (my.telegram.org).
  - python soul_agent.py --check      (valida config sin arrancar)
  - La primera vez pide el código de login por consola.

Comandos del dueño (solo él, en cualquier chat):
  /soul_status       — estado del agente
  /soul_now          — forzar refresh de Soul.md
  /soul_pause        — pausar respuestas automáticas
  /soul_resume       — reanudar respuestas automáticas
  /soul_auth_chat    — autorizar el chat actual para auto-respuesta
  /soul_unauth_chat  — quitar autorización del chat actual
  /soul_auth_user    — autorizar al usuario al que respondes (reply) o por ID
  /soul_unauth_user  — quitar autorización de usuario (reply o por ID)
  /soul_set_mode <mention|always>   — modo de respuesta en grupos
  /soul_show         — envía el Soul.md actual (en privado)
  /soul_stats        — estadísticas del almacén y del responder
  /soul_help         — lista de comandos
  /soul_refresh      — alias de /soul_now
  /soul_scan         — backfill de TODOS los chats (grupos+privados), con progreso
  /soul_scan_groups  — backfill solo de grupos
  /soul_scan_private — backfill solo de chats privados
  /soul_scan <id>    — backfill solo del chat indicado (id numérico)
  /soul_learn        — muestra el último "learning summary" generado por la IA
  /soul_tools on|off — activa/desactiva las tools de la IA (function calling)
  /soul_memory       — lista o busca las memorias persistentes de la IA
  /soul_forget <key> — elimina una memoria
  /soul_tasks        — mensajes programados pendientes
  /soul_cancel <id>  — cancela un mensaje programado

Toda la captura de mensajes es local (SQLite en data/), nada se envía fuera
salvo a tu endpoint de IA para análisis/respuestas.
"""
from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import re
import signal
import sys
import time
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.types import Message, User
from pyrogram.enums import ChatAction, ChatType

import config_store
import preflight
from agent_tools import TelegramToolbox
from ai_client import AIClient, AIError
from auth_manager import AuthManager
from backfill import BackfillRunner
from memory_store import MemoryStore
from message_store import MessageStore
from responder import ReplyContext, Responder
from scheduler import MessageScheduler
from soul_manager import SoulManager

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SESSION_DIR = BASE_DIR / "session"

log = logging.getLogger("soul.main")


def session_string_path(cfg: dict) -> Path:
    name = cfg.get("telegram", {}).get("session_name", "soul_agent")
    return SESSION_DIR / f"{name}.session_string"


def build_client(cfg: dict) -> Client:
    """Construye el cliente de Telegram, prefiriendo una session string si hay.

    Orden de precedencia:
      1. `telegram.session_string` en config.json
      2. session/<session_name>.session_string (generado por `--qr`)
      3. session/<session_name>.session (login normal con código)
    """
    t = cfg["telegram"]
    s = (t.get("session_string") or "").strip()
    if not s:
        p = session_string_path(cfg)
        if p.exists():
            s = p.read_text(encoding="utf-8").strip()
    if s:
        log.info("Usando session string (%d caracteres)", len(s))
        return Client(
            name=t.get("session_name", "soul_agent"),
            api_id=int(t["api_id"]),
            api_hash=t["api_hash"],
            phone_number=t.get("phone_number"),
            session_string=s,
            in_memory=False,
        )
    return Client(
        name=t.get("session_name", "soul_agent"),
        api_id=int(t["api_id"]),
        api_hash=t["api_hash"],
        phone_number=t.get("phone_number"),
        workdir=str(SESSION_DIR),
        in_memory=False,
    )


# =====================================================================
#  Logging setup
# =====================================================================
def setup_logging(cfg: dict) -> None:
    lc = cfg.get("logging", {})
    level = getattr(logging, lc.get("level", "INFO").upper(), logging.INFO)
    log_path = BASE_DIR / lc.get("log_file", "logs/soul_agent.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(log_path, maxBytes=2_000_000,
                                              backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.handlers.clear()
    root.addHandler(fh)
    root.addHandler(sh)


# =====================================================================
#  Loader
# =====================================================================
def load_config() -> dict:
    try:
        return config_store.read_config(CONFIG_PATH)
    except FileNotFoundError as e:
        print(f"❌ {e}", file=sys.stderr)
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"❌ config.json tiene JSON inválido: {e}", file=sys.stderr)
        sys.exit(1)


# =====================================================================
#  SoulAgent — orquestador principal
# =====================================================================
class SoulAgent:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.store = MessageStore(str(BASE_DIR / "data" / "messages.db"))
        self.ai = AIClient(cfg)
        self.auth = AuthManager(str(CONFIG_PATH))
        self.soul = SoulManager(self.store, self.ai, cfg.get("soul", {}))
        # Memoria persistente + scheduler de mensajes programados + toolbox
        # de function calling (Kurigram <-> IA)
        tools_cfg = cfg.get("tools", {})
        self.typing_indicator = bool(tools_cfg.get("typing_indicator", True))
        self.memory = MemoryStore(str(BASE_DIR / "data" / "memories.db"))
        self.scheduler = MessageScheduler(
            str(BASE_DIR / "data" / "scheduled_messages.json"),
            send_fn=self._scheduled_send,
        )
        self.auto_reply_enabled = bool(cfg.get("responder", {}).get(
            "auto_reply_enabled", True))
        # Privacidad: por defecto solo se guardan mensajes ENTRANTES de chats
        # autorizados (los salientes del dueño siempre se guardan para Soul.md).
        self.capture_incoming_authorized_only = bool(
            cfg.get("capture", {}).get("only_authorized_incoming", True))
        self.paused = False
        self._refresh_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        # Escaneo en curso (para poder detenerlo con /soul_scan_stop)
        self._scan_runner: BackfillRunner | None = None
        # Telegram client
        self.app = build_client(cfg)
        self.me: User | None = None
        self.toolbox = TelegramToolbox(
            client=self.app,
            store=self.store,
            memory=self.memory,
            scheduler=self.scheduler,
            auth=self.auth,
            soul_provider=self.soul.get_soul,
            owner_id=self.auth.owner_id,
            cfg=tools_cfg,
        )
        self.responder = Responder(
            self.store, self.ai, self.soul,
            cfg.get("responder", {}),
            cfg.get("safety", {}),
            self.auth.owner_id,
            toolbox=self.toolbox,
        )

    # -------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        log.info("Soul Agent starting...")
        await self.app.start()
        self.me = await self.app.get_me()
        log.info("Logged in as: id=%s name=%s username=%s",
                 self.me.id, self.me.first_name, self.me.username)
        if not self.auth.owner_id:
            self.auth.set_owner(self.me.id)
            log.info("Owner auto-set to %s", self.me.id)
        self._register_handlers()
        # Scheduler de mensajes programados (tools de la IA)
        self.scheduler.start()
        # Intentar construir Soul.md inicial si ya hay mensajes previos
        await self.soul.maybe_initial_build()
        # Lanzar refresh loop
        self._refresh_task = asyncio.create_task(self._refresh_loop())
        # Probe de visión
        vok = await self.ai.is_vision_enabled()
        log.info("Vision enabled: %s", vok)
        tstats = self.toolbox.stats()
        log.info("Agent tools: enabled=%s (%d tools, budget=%d/reply)",
                 tstats["enabled"], tstats["tools_count"],
                 tstats["max_executions_per_reply"])
        log.info("Soul Agent ready. Owner=%s. Groups=%s Users=%s",
                 self.auth.owner_id, len(self.auth.group_ids),
                 len(self.auth.user_ids))

    async def stop(self) -> None:
        log.info("Stopping Soul Agent...")
        self._stop_event.set()
        if self._refresh_task:
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass
        await self.scheduler.stop()
        await self.ai.aclose()
        try:
            await self.app.stop()
        except Exception:
            pass
        log.info("Stopped.")

    # -------------------------------------------------------------- loop
    async def _refresh_loop(self) -> None:
        log.info("Soul refresh loop started (interval=%ss)",
                 self.soul.refresh_interval)
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(60)  # check cada minuto
                await self.soul.maybe_initial_build()
                await self.soul.refresh_if_due()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.exception("Refresh loop error: %s", e)
                await asyncio.sleep(60)

    # -------------------------------------------------------------- handlers
    def _register_handlers(self) -> None:
        app = self.app
        me_id = self.me.id if self.me else 0

        # 1) Comandos del dueño (PRIORIDAD MÁXIMA) - filtro manual para cuentas de usuario
        @app.on_message(
            (filters.outgoing | filters.incoming) & ~filters.channel
        )
        async def _on_admin_cmd(client: Client, message: Message):
            text = (message.text or "").strip()
            # Normalizar comando: soporta sufijos tipo /soul_status@otro_usuario
            first = text.split(maxsplit=1)[0].lower() if text else ""
            command = first.split("@")[0] if first else ""
            if command.startswith("/soul_") or command == "/models":
                log.info("Admin command detected: %s", text)
                try:
                    await self._handle_admin_command(client, message)
                except Exception as e:  # noqa: BLE001
                    # Sin esto el comando moría en el dispatcher y el usuario
                    # no recibía nada: fallo invisible en el chat.
                    log.exception("Admin command failed: %s", text)
                    try:
                        await message.reply(
                            f"❌ Error en {command}: {type(e).__name__}: {e}")
                    except Exception:
                        pass
                return  # No procesar más handlers para este mensaje
            # Si no es comando, procesar normalmente
            await self._maybe_capture(message)
            if not message.outgoing:
                await self._maybe_reply(client, message)

        # 2) Captura de mensajes editados
        @app.on_edited_message(filters.outgoing)
        async def _on_edit_outgoing(client: Client, message: Message):
            await self._capture_message(message, is_out=True, is_edit=True)

        log.info("Handlers registered.")

    # -------------------------------------------------------------- capture
    async def _maybe_capture(self, message: Message) -> None:
        """Decide si un mensaje debe guardarse en la base local.

        - Los mensajes SALIENTES del dueño siempre se guardan (corpus Soul.md).
        - Los ENTRANTES solo se guardan si vienen de un chat autorizado
          (config `capture.only_authorized_incoming`, por defecto true).
          Esto evita acumular en SQLite conversaciones privadas ajenas que
          el agente nunca va a usar.
        """
        is_out = bool(message.outgoing)
        if not is_out and self.capture_incoming_authorized_only:
            chat = message.chat
            ctype = (chat.type.value if isinstance(chat.type, ChatType)
                     else str(chat.type))
            if ctype in ("group", "supergroup"):
                if not self.auth.is_group_authorized(chat.id):
                    return
            elif ctype == "private":
                uid = message.from_user.id if message.from_user else chat.id
                if not self.auth.is_user_authorized(uid):
                    return
        await self._capture_message(message, is_out=is_out)

    async def _capture_message(self, message: Message, *, is_out: bool,
                                is_edit: bool = False) -> None:
        try:
            chat = message.chat
            chat_type = (chat.type.value if isinstance(chat.type, ChatType)
                         else str(chat.type))
            text = (message.text or message.caption or "").strip()
            has_media = bool(message.photo or message.video or message.voice
                              or message.sticker or message.animation
                              or message.document or message.audio)
            media_kind = ("photo" if message.photo
                          else "video" if message.video
                          else "voice" if message.voice
                          else "sticker" if message.sticker
                          else "animation" if message.animation
                          else "document" if message.document
                          else "audio" if message.audio
                          else None)
            caption = (message.caption or "").strip() if message.caption else None
            from_user = message.from_user
            from_id = from_user.id if from_user else 0
            from_name = (from_user.first_name if from_user else "") or ""
            if from_user and from_user.last_name:
                from_name = f"{from_name} {from_user.last_name}".strip()
            reply_to = message.reply_to_message
            reply_to_message_id = reply_to.id if reply_to else None
            reply_to_text = None
            if reply_to and (reply_to.text or reply_to.caption):
                rn = reply_to.from_user
                rn_name = (rn.first_name if rn else "?") or "?"
                reply_to_text = (reply_to.text or reply_to.caption or "").strip()
                reply_to_text = f"[{rn_name}] {reply_to_text}"
            await self.store.add_message(
                ts=message.date.timestamp() if message.date else time.time(),
                chat_id=chat.id,
                chat_type=chat_type,
                chat_title=chat.title or chat.first_name or chat.username or "",
                message_id=message.id,
                from_id=from_id,
                from_name=from_name,
                is_out=1 if is_out else 0,
                text=text,
                has_media=1 if has_media else 0,
                media_kind=media_kind,
                caption=caption,
                reply_to_message_id=reply_to_message_id,
                reply_to_text=reply_to_text,
                raw={"edit": is_edit},
            )
        except Exception as e:
            log.exception("Capture error: %s", e)

    # -------------------------------------------------------------- reply
    async def _maybe_reply(self, client: Client, message: Message) -> None:
        if self.paused or not self.auto_reply_enabled:
            return
        if not message.from_user:
            return
        chat = message.chat
        chat_type = (chat.type.value if isinstance(chat.type, ChatType)
                     else str(chat.type))
        is_group = chat_type in ("group", "supergroup")
        is_private = chat_type == "private"

        # Determinar autorización
        authorized = False
        if is_private and self.auth.is_user_authorized(message.from_user.id):
            authorized = True
        elif is_group and self.auth.is_group_authorized(chat.id):
            authorized = True
        if not authorized:
            return

        # Es reply a mí o mention?
        is_reply_to_me = False
        if message.reply_to_message and message.reply_to_message.from_user:
            is_reply_to_me = message.reply_to_message.from_user.id == self.me.id
        is_mention = self._is_mention_of_me(message)

        text = (message.text or message.caption or "").strip()
        # Capturar foto si la hay (para visión)
        photo_bytes = None
        photo_mime = None
        if message.photo and self.ai.vision_enabled:
            try:
                buf = await client.download_media(message, in_memory=True,
                                                   file_size_limit=2_000_000)
                if buf is not None:
                    photo_bytes = bytes(buf.getbuffer())
                    photo_mime = "image/jpeg"
            except Exception as e:
                log.warning("Could not download photo: %s", e)

        ctx = ReplyContext(
            chat_id=chat.id,
            chat_type=chat_type,
            chat_title=chat.title or chat.first_name or chat.username or "",
            incoming_text=text,
            incoming_from_id=message.from_user.id,
            incoming_from_name=(message.from_user.first_name or "") +
                               (message.from_user.last_name or ""),
            is_reply_to_me=is_reply_to_me,
            is_mention=is_mention,
            has_photo=bool(photo_bytes),
            photo_bytes=photo_bytes,
            photo_mime=photo_mime,
            caption=(message.caption or "").strip(),
            incoming_is_bot=bool(getattr(message.from_user, "is_bot", False)),
            incoming_message_id=message.id,
        )
        ok, reason = self.responder.should_reply(ctx, is_group=is_group,
                                                    is_private=is_private)
        if not ok:
            log.debug("Skip reply in chat %s: %s", chat.id, reason)
            return
        log.info("Generating reply in chat=%s reason=ok mention=%s reply_to_me=%s",
                 chat.id, is_mention, is_reply_to_me)
        # Indicador "escribiendo…" mientras la IA genera (más natural)
        typing_task = None
        if self.typing_indicator:
            typing_task = asyncio.create_task(self._typing_loop(chat.id))
        try:
            reply_text = await self.responder.generate_reply(ctx)
        except Exception as e:
            log.exception("Reply generation error: %s", e)
            reply_text = None
        finally:
            if typing_task is not None:
                typing_task.cancel()
                try:
                    await typing_task
                except (asyncio.CancelledError, Exception):
                    pass
        if not reply_text:
            return
        await self._safe_reply(message, reply_text)

    async def _safe_reply(self, message: Message, text: str) -> None:
        """Envía un reply partiéndolo si supera el límite de Telegram (4096)."""
        LIMIT = 4000
        chunks = [text[i:i + LIMIT] for i in range(0, len(text), LIMIT)] or [""]
        sent = False
        for chunk in chunks:
            try:
                await message.reply(chunk, disable_notification=True)
                sent = True
            except Exception as e:
                log.error("Failed to send reply chunk: %s", e)
                return
        if sent:
            log.info("Replied in chat=%s: %r", message.chat.id, text[:80])

    async def _typing_loop(self, chat_id: int) -> None:
        """Mantiene el estado 'escribiendo…' renovándolo cada 4s (dura ~5s)."""
        try:
            while True:
                try:
                    await self.app.send_chat_action(chat_id, ChatAction.TYPING)
                except Exception as e:
                    log.debug("Chat action failed: %s", e)
                    return
                await asyncio.sleep(4.0)
        except asyncio.CancelledError:
            pass

    async def _scheduled_send(self, chat_id: int, text: str,
                              reply_to_message_id: int | None) -> None:
        """Callback del MessageScheduler: envía un mensaje programado.

        Al ser un mensaje saliente de la cuenta, el handler de captura lo
        guardará automáticamente en el store (corpus Soul.md).
        """
        await self.app.send_message(chat_id, text,
                                    reply_to_message_id=reply_to_message_id)

    def _is_mention_of_me(self, message: Message) -> bool:
        text = (message.text or message.caption or "")
        if not text:
            return False
        me = self.me
        if me.username:
            if f"@{me.username.lower()}" in text.lower():
                return True
        # mención por nombre
        if me.first_name and me.first_name.lower() in text.lower():
            return True
        # entities mention
        for ent in (message.entities or []):
            if ent.type and ent.type.value == "mention":
                mentioned = _utf16_slice(text, ent.offset or 0, ent.length or 0)
                if me.username and mentioned.lstrip("@").lower() == me.username.lower():
                    return True
        return False

    # -------------------------------------------------------------- admin
    async def _handle_admin_command(self, client: Client, message: Message) -> None:
        if not message.from_user or not self.auth.is_owner(message.from_user.id):
            return
        raw_cmd = (message.text or "").split()[0] if (message.text or "").split() else ""
        cmd = raw_cmd.lstrip("/").lower().split("@")[0]
        args = (message.text or "").split(maxsplit=1)[1] if " " in (message.text or "") else ""

        async def reply(text: str):
            try:
                await message.reply(text)
            except Exception:
                pass

        if cmd in ("soul_help",):
            await reply(_HELP_TEXT)
        elif cmd in ("soul_status",):
            await reply(await self._format_status())
        elif cmd in ("soul_now", "soul_refresh"):
            await reply("🔄 Refrescando Soul.md ahora… (puede tardar 20-40s)")
            result = await self.soul.refresh_if_due(force=True)
            if result.ok:
                lines = [
                    "✅ Soul.md actualizado.",
                    f"📥 Mensajes analizados en este ciclo: {result.messages_analyzed}",
                ]
                if result.chat_types:
                    parts = [f"{k}={v}" for k, v in result.chat_types.items()]
                    lines.append(f"📊 Por tipo de chat: {', '.join(parts)}")
                if result.sample_first_ts and result.sample_last_ts:
                    lines.append(
                        "📅 Muestra: " +
                        time.strftime("%Y-%m-%d", time.gmtime(result.sample_first_ts)) +
                        " → " +
                        time.strftime("%Y-%m-%d", time.gmtime(result.sample_last_ts))
                    )
                if result.learning_summary:
                    lines.append("")
                    lines.append("🧠 Aprendido este ciclo:")
                    for ln in result.learning_summary.splitlines():
                        ln = ln.strip().lstrip("-•* ")
                        if ln:
                            lines.append(f"  • {ln}")
                await reply("\n".join(lines))
            else:
                await reply(f"⚠️ No se pudo refrescar: {result.error}")
        elif cmd == "soul_pause":
            self.paused = True
            await reply("⏸️ Respuestas automáticas pausadas.")
        elif cmd == "soul_resume":
            self.paused = False
            await reply("▶️ Respuestas automáticas reanudadas.")
        elif cmd == "soul_auth_chat":
            chat = message.chat
            ctype = (chat.type.value if isinstance(chat.type, ChatType) else "")
            if ctype in ("group", "supergroup"):
                added = self.auth.authorize_group(chat.id)
                await reply(
                    f"✅ Grupo '{chat.title}' (id={chat.id}) autorizado." if added
                    else f"ℹ️ El grupo '{chat.title}' (id={chat.id}) ya estaba autorizado."
                )
            elif ctype == "private":
                target = message.chat.id
                added = self.auth.authorize_user(target)
                await reply(
                    f"✅ Usuario {target} autorizado para auto-respuesta en privado." if added
                    else f"ℹ️ El usuario {target} ya estaba autorizado."
                )
            else:
                await reply("⚠️ Este comando solo aplica en grupos o privados.")
        elif cmd == "soul_unauth_chat":
            chat = message.chat
            ctype = (chat.type.value if isinstance(chat.type, ChatType) else "")
            if ctype in ("group", "supergroup"):
                removed = self.auth.revoke_group(chat.id)
                await reply(
                    f"✅ Grupo '{chat.title}' (id={chat.id}) desautorizado." if removed
                    else f"ℹ️ El grupo '{chat.title}' no estaba autorizado."
                )
            elif ctype == "private":
                target = message.chat.id
                removed = self.auth.revoke_user(target)
                await reply(
                    f"✅ Usuario {target} desautorizado." if removed
                    else f"ℹ️ El usuario {target} no estaba autorizado."
                )
        elif cmd == "soul_auth_user":
            target = None
            if args.strip().isdigit():
                target = int(args.strip())
            elif message.reply_to_message and message.reply_to_message.from_user:
                target = message.reply_to_message.from_user.id
            if not target:
                await reply("Uso: /soul_auth_user <user_id> o responde a un mensaje "
                            "del usuario con este comando.")
                return
            added = self.auth.authorize_user(target)
            await reply(
                f"✅ Usuario {target} autorizado." if added
                else f"ℹ️ El usuario {target} ya estaba autorizado."
            )
        elif cmd == "soul_unauth_user":
            target = None
            if args.strip().isdigit():
                target = int(args.strip())
            elif message.reply_to_message and message.reply_to_message.from_user:
                target = message.reply_to_message.from_user.id
            if not target:
                await reply("Uso: /soul_unauth_user <user_id> o responde a un mensaje "
                            "del usuario con este comando.")
                return
            removed = self.auth.revoke_user(target)
            await reply(
                f"✅ Usuario {target} desautorizado." if removed
                else f"ℹ️ El usuario {target} no estaba autorizado."
            )
        elif cmd == "soul_set_mode":
            mode = args.strip().lower()
            if mode not in ("mention", "always"):
                await reply("Uso: /soul_set_mode mention|always")
                return
            self.responder.set_group_mode(mode)
            self._update_config(lambda cfg: cfg.setdefault(
                "responder", {}).__setitem__("group_reply_mode", mode))
            await reply(f"✅ Modo de respuesta en grupos: {mode}")
        elif cmd == "soul_show":
            soul = self.soul.get_soul() or "(Soul.md aún no generado)"
            if len(soul) > 4000:
                soul = soul[:4000] + "\n\n... (truncado)"
            try:
                await message.reply(soul)
            except Exception as e:
                log.error("Failed to send Soul.md: %s", e)
                await message.reply("⚠️ No se pudo enviar Soul.md (revisa el log).")
        elif cmd == "soul_stats":
            await reply(await self._format_stats())
        elif cmd == "soul_learn":
            summary = self.soul.last_learning_summary()
            await reply(summary if summary else
                        "⚠️ Aún no hay learning summary. Ejecuta /soul_now primero.")
        elif cmd == "models":
            await self._handle_models_command(message)
        elif cmd in ("soul_scan", "soul_scan_groups", "soul_scan_private"):
            await self._handle_scan(client, message, cmd, args)
        elif cmd in ("soul_scan_stop", "soul_stop"):
            await self._handle_scan_stop(message)
        elif cmd == "soul_exclude":
            await self._handle_exclude(message, args, add=True)
        elif cmd == "soul_unexclude":
            await self._handle_exclude(message, args, add=False)
        elif cmd == "soul_excluded":
            await self._handle_list_excluded(message)
        elif cmd == "soul_delete":
            await self._handle_delete(message, args)
        elif cmd == "soul_delete_analyzed":
            await self._handle_delete_analyzed(message)
        elif cmd == "soul_delete_unanalyzed":
            await self._handle_delete_unanalyzed(message)
        elif cmd == "soul_tools":
            await self._handle_tools_toggle(message, args)
        elif cmd == "soul_memory":
            await self._handle_memory(message, args)
        elif cmd == "soul_forget":
            await self._handle_forget(message, args)
        elif cmd == "soul_tasks":
            await self._handle_tasks(message)
        elif cmd == "soul_cancel":
            await self._handle_cancel_task(message, args)

    async def _handle_models_command(self, message: Message) -> None:
        """Lista modelos o activa uno con `/models <model_id>`."""
        try:
            models = await self.ai.list_models()
        except AIError as e:
            await message.reply(f"❌ No pude consultar los modelos de la API: {e}")
            return
        if not models:
            await message.reply("⚠️ El endpoint no publicó modelos disponibles.")
            return
        args = (message.text or "").split(maxsplit=1)
        requested = args[1].strip() if len(args) == 2 else ""
        configured = self.cfg.get("ai", {}).get("chat_model", "")
        override = self.cfg.get("ai", {}).get("selected_model")
        active = override or configured

        if requested:
            if requested.lower() in ("config", "default", "json"):
                self._update_config(lambda cfg: cfg.setdefault(
                    "ai", {}).pop("selected_model", None))
                active = configured
                self.ai.set_model(active)
                source = "config.json (por defecto)"
                prefix = f"✅ Volviendo al modelo de config.json: `{active}`.\n\n"
            else:
                # Aceptar coincidencia exacta o insensible a mayúsculas
                match = next((m for m in models if m == requested), None) or \
                        next((m for m in models if m.lower() == requested.lower()), None)
                if not match:
                    await message.reply(
                        f"❌ Modelo no disponible: `{requested}`\n\n" +
                        "Usa exactamente uno de los IDs listados abajo."
                    )
                    return
                self._update_config(lambda cfg: cfg.setdefault(
                    "ai", {}).__setitem__("selected_model", match))
                self.ai.set_model(match)
                active = match
                source = "seleccionado por /models"
                prefix = f"✅ Modelo cambiado a `{match}`.\n\n"
        else:
            source = "config.json (por defecto)" if not override else "seleccionado por /models"
            prefix = ""

        model_lines = "\n".join(
            f"{'✅ ' if model == active else '• '}`{model}`" for model in models
        )
        await message.reply(
            prefix +
            "🤖 **Modelos disponibles en la API**\n\n"
            f"Activo: `{active}`\n"
            f"Origen: {source}\n\n"
            "Para seleccionar uno, escribe:\n"
            "`/models <model_id>`\n\n" + model_lines,
        )

    # -------------------------------------------------------------- config
    def _update_config(self, mutator) -> None:
        """Modifica config.json de forma segura (read-modify-write atómico)
        y refresca la copia en memoria del agente."""
        try:
            self.cfg = config_store.update_config(CONFIG_PATH, mutator)
        except Exception as e:
            log.error("No se pudo persistir config.json: %s", e)

    # -------------------------------------------------------------- scan
    async def _handle_scan(self, client: Client, message: Message,
                             cmd: str, args: str) -> None:
        """Ejecuta un backfill con reporte de progreso en consola + Telegram.
        
        Uso:
          /soul_scan                  — escanea TODOS los chats
          /soul_scan 123456           — solo el chat con id 123456
          /soul_scan 123,456,789      — solo esos 3 chats específicos
          /soul_scan_groups           — solo grupos
          /soul_scan_private          — solo privados
        """
        # Determinar scope
        scan_cfg = dict(self.cfg.get("scan", {}))
        if cmd == "soul_scan_groups":
            scan_cfg["scan_private"] = False
            scan_cfg["scan_groups"] = True
            scan_cfg["scan_channels"] = False
        elif cmd == "soul_scan_private":
            scan_cfg["scan_private"] = True
            scan_cfg["scan_groups"] = False
            scan_cfg["scan_channels"] = False
        
        # Parsear IDs: separados por comas o espacios
        only_chat_ids: list[int] = []
        invalid_args: list[str] = []
        if cmd == "soul_scan" and args.strip():
            # Limpiar y separar por comas o espacios
            raw = args.strip().replace(" ", ",")
            parts = [p.strip() for p in raw.split(",") if p.strip()]
            for part in parts:
                clean = part.lstrip("-")
                if clean.isdigit():
                    only_chat_ids.append(int(part))
                else:
                    invalid_args.append(part)
            if invalid_args:
                muestra = ", ".join(invalid_args[:5])
                await message.reply(
                    f"⚠️ Ignoré {len(invalid_args)} argumento(s) no numérico(s): "
                    f"{muestra}. Usa IDs numéricos, ej: /soul_scan -100123,456"
                )

        if not only_chat_ids:
            # Lista persistente de chats permitidos (config.scan.only_chat_ids).
            # Si está vacía, el escaneo sin argumentos recorre todos los chats.
            cfg_ids = scan_cfg.get("only_chat_ids") or []
            try:
                only_chat_ids = [int(x) for x in cfg_ids]
            except (TypeError, ValueError):
                log.warning("scan.only_chat_ids contiene valores no numéricos: %s",
                            cfg_ids)
                only_chat_ids = []

        if only_chat_ids:
            log.info("Scanning specific chats: %s", only_chat_ids)

        if self._scan_runner is not None:
            await message.reply(
                "⏳ Ya hay un escaneo en curso. Espera a que termine "
                "o deténlo con /soul_scan_stop."
            )
            return
        
        # Reporter de Telegram
        sent_msg = None

        async def send_fn(text: str):
            nonlocal sent_msg
            try:
                sent_msg = await message.reply(text)
                return sent_msg
            except Exception as e:
                log.warning("progress send error: %s", e)
                return None

        async def edit_fn(msg_id: str, text: str):
            try:
                if sent_msg:
                    await sent_msg.edit_text(text)
            except Exception as e:
                log.debug("progress edit error: %s", e)

        count_text = f"{len(only_chat_ids)} chats específicos" if only_chat_ids else "todos los chats"
        await message.reply(f"🔍 Iniciando backfill de {count_text}…")
        runner = BackfillRunner(
            app=client, store=self.store, owner_id=self.me.id,
            scan_cfg=scan_cfg,
            ai_chat_send=send_fn,
            ai_chat_edit=edit_fn,
        )
        self._scan_runner = runner
        try:
            stats = await runner.run(only_chat_ids=only_chat_ids or None)
        except Exception as e:
            log.exception("Backfill failed: %s", e)
            await message.reply(f"❌ Backfill falló: {e}")
            return
        finally:
            self._scan_runner = None
        # Mensaje final detallado en Telegram
        report = "\n".join([
            "⏹ **Backfill detenido**" if stats.cancelled
            else "✅ **Backfill completado**",
            *stats.summary_lines(),
        ])
        try:
            await message.reply(report)
        except Exception:
            pass
        # Tras backfill, sugerir refresh del Soul.md
        my_count = await self.store.count_my_messages()
        unan = await self.store.count_unanalyzed()
        await message.reply(
            f"📈 Tienes {my_count} mensajes míos capturados ({unan} sin analizar).\n"
            f"Ejecuta /soul_now para que la IA regenere el Soul.md con estos datos."
        )
        # Actualizar memoria contextual de los chats principales sin bloquear el
        # resultado del escaneo. Los demás chats se resumen bajo demanda.
        asyncio.create_task(self._refresh_contexts_after_scan())

    async def _refresh_contexts_after_scan(self) -> None:
        try:
            limit = int(self.cfg.get("scan", {}).get("context_refresh_limit", 50))
            updated = await self.soul.refresh_contexts_for_top_chats(limit=limit)
            log.info("Context memory refreshed after scan: %d chats", updated)
        except Exception as e:
            log.warning("Post-scan context refresh failed: %s", e)

    # -------------------------------------------------------------- exclusiones
    async def _handle_scan_stop(self, message: Message) -> None:
        """Detiene el escaneo en curso (corta en el siguiente mensaje)."""
        runner = self._scan_runner
        if runner is None:
            await message.reply("ℹ️ No hay ningún escaneo en curso.")
            return
        runner.cancel()
        log.info("Scan stop requested by owner")
        await message.reply(
            "⏹ Deteniendo el escaneo… se corta en el mensaje actual y "
            "te mando el resumen de lo que alcanzó a guardar."
        )

    async def _handle_exclude(self, message: Message, args: str, add: bool) -> None:
        """Agrega o quita un chat de la lista de exclusiones."""
        if not args.strip():
            await message.reply(
                "Uso: /soul_exclude <chat_id> o /soul_unexclude <chat_id>"
            )
            return
        
        try:
            chat_id = int(args.strip())
        except ValueError:
            await message.reply("⚠️ ID inválido. Debe ser un número.")
            return
        
        excluded = set(self.cfg.get("scan", {}).get("excluded_chat_ids", []))
        
        if add:
            if chat_id in excluded:
                await message.reply(f"ℹ️ El chat {chat_id} ya estaba excluido.")
                return
            excluded.add(chat_id)
            action = "excluido"
        else:
            if chat_id not in excluded:
                await message.reply(f"ℹ️ El chat {chat_id} no estaba excluido.")
                return
            excluded.discard(chat_id)
            action = "incluido"
        
        # Guardar en config (read-modify-write seguro)
        def _mutate(cfg: dict) -> None:
            cfg.setdefault("scan", {})["excluded_chat_ids"] = sorted(excluded)
        self._update_config(_mutate)

        # Actualizar runner si existe
        await message.reply(f"✅ Chat {chat_id} {action} del escaneo.")

    async def _handle_list_excluded(self, message: Message) -> None:
        """Muestra la lista de chats excluidos."""
        excluded = self.cfg.get("scan", {}).get("excluded_chat_ids", [])
        if not excluded:
            await message.reply("📋 No hay chats excluidos del escaneo.")
            return
        
        lines = ["📋 **Chats excluidos del escaneo:**\n"]
        for cid in excluded:
            lines.append(f"  • `{cid}`")
        lines.append(f"\nTotal: {len(excluded)} chats")
        lines.append("\nPara quitar: /soul_unexclude <chat_id>")
        await message.reply("\n".join(lines))

    # -------------------------------------------------------------- delete
    async def _handle_delete(self, message: Message, args: str) -> None:
        """Elimina mensajes del dueño de la DB. No toca Soul.md."""
        arg = args.strip().lower()

        # Si tiene un chat_id numérico, borrar solo ese chat
        clean = args.strip().lstrip("-")
        if clean.isdigit():
            chat_id = int(args.strip())
            count_before = await self.store.count_owner_messages()
            deleted = await self.store.delete_owner_chat(chat_id)
            remaining = count_before - deleted
            if deleted == 0:
                await message.reply(
                    f"ℹ️ No se encontraron mensajes tuyos en el chat `{chat_id}`."
                )
            else:
                await message.reply(
                    f"🗑️ Eliminados **{deleted}** mensajes tuyos del chat `{chat_id}`.\n"
                    f"📈 Total restante en DB: {remaining} mensajes.\n"
                    f"ℹ️ Soul.md no fue modificado."
                )
            return

        # /soul_delete --confirm → borrar TODO
        if arg == "--confirm":
            total = await self.store.count_owner_messages()
            if total == 0:
                await message.reply("ℹ️ No hay mensajes tuyos en la base de datos.")
                return
            deleted = await self.store.delete_owner_messages()
            await message.reply(
                f"🗑️ Eliminados **{deleted}** mensajes tuyos de la base de datos.\n"
                f"ℹ️ Soul.md no fue modificado."
            )
        else:
            total = await self.store.count_owner_messages()
            await message.reply(
                f"⚠️ Estás a punto de eliminar **{total}** mensajes tuyos de la DB.\n\n"
                f"**Opciones:**\n"
                f"  • `/soul_delete --confirm` — borrar todos tus mensajes\n"
                f"  • `/soul_delete <chat_id>` — borrar solo de un chat específico\n\n"
                f"ℹ️ Soul.md **no** será modificado."
            )

    async def _handle_delete_analyzed(self, message: Message) -> None:
        """Elimina mensajes ya analizados (incorporados a Soul.md)."""
        count = await self.store.count_analyzed()
        if count == 0:
            await message.reply(
                "ℹ️ No hay mensajes analizados para eliminar."
            )
            return
        deleted = await self.store.delete_owner_by_analysis(analyzed=True)
        await message.reply(
            f"🗑️ Eliminados **{deleted}** mensajes analizados de la DB.\n"
            f"ℹ️ Soul.md no fue modificado (el perfil generado se mantiene intacto)."
        )

    async def _handle_delete_unanalyzed(self, message: Message) -> None:
        """Elimina mensajes pendientes de análisis (aún no en Soul.md)."""
        unan = await self.store.count_unanalyzed()
        if unan == 0:
            await message.reply(
                "ℹ️ No hay mensajes sin analizar para eliminar."
            )
            return
        deleted = await self.store.delete_owner_by_analysis(analyzed=False)
        await message.reply(
            f"🗑️ Eliminados **{deleted}** mensajes sin analizar de la DB.\n"
            f"ℹ️ Soul.md no fue modificado."
        )

    # -------------------------------------------------------------- tools IA
    async def _handle_tools_toggle(self, message: Message, args: str) -> None:
        """Activa/desactiva el sistema de tools (function calling) de la IA."""
        val = args.strip().lower()
        if val in ("on", "1", "true", "si", "sí"):
            enable = True
        elif val in ("off", "0", "false", "no"):
            enable = False
        else:
            state = "✅ activadas" if self.toolbox.enabled else "⏸️ desactivadas"
            await message.reply(
                f"Uso: /soul_tools on|off\n\nEstado actual: {state}\n\n"
                "Con las tools activas la IA puede ejecutar acciones reales "
                "en Telegram: reaccionar, guardar recuerdos, programar "
                "mensajes, buscar en tu historial…"
            )
            return
        self.toolbox.enabled = enable
        self._update_config(lambda cfg: cfg.setdefault(
            "tools", {}).__setitem__("enabled", enable))
        if enable:
            await message.reply(
                "✅ Tools de la IA **activadas**.\n\n"
                "Ahora puede: reaccionar con emojis, guardar/recuperar "
                "recuerdos, programar mensajes, buscar en tu historial y más "
                f"({self.toolbox.stats()['tools_count']} tools)."
            )
        else:
            await message.reply(
                "⏸️ Tools de la IA **desactivadas**. Seguirá respondiendo "
                "solo texto."
            )

    async def _handle_memory(self, message: Message, args: str) -> None:
        """Lista o busca las memorias persistentes guardadas por la IA."""
        query = args.strip()
        if query:
            rows = await self.memory.recall(query, limit=10)
            title = f"🔎 Memorias que coinciden con «{query}»:"
        else:
            rows = await self.memory.list_recent(limit=20)
            title = "🧠 Últimas memorias del agente:"
        total = await self.memory.count()
        if not rows:
            await message.reply(
                "📭 No hay memorias que mostrar.\n\n"
                "La IA crea recuerdos automáticamente con la tool "
                "`save_memory` cuando le pides recordar algo."
            )
            return
        lines = [title, ""]
        for r in rows:
            content = (r["content"] or "").replace("\n", " ")[:100]
            lines.append(f"• `{r['key']}`: {content}")
        lines.append("")
        lines.append(f"Total: {total} | Borrar: /soul_forget <key>")
        await message.reply("\n".join(lines))

    async def _handle_forget(self, message: Message, args: str) -> None:
        """Elimina una memoria por su key exacta."""
        key = args.strip()
        if not key:
            await message.reply(
                "Uso: /soul_forget <key>\n\n"
                "Ver memorias: /soul_memory"
            )
            return
        removed = await self.memory.forget(key)
        if removed:
            await message.reply(f"🗑️ Memoria `{key}` eliminada.")
        else:
            await message.reply(
                f"ℹ️ No existe una memoria con la key `{key}`.")

    async def _handle_tasks(self, message: Message) -> None:
        """Lista los mensajes programados pendientes."""
        tasks = await self.scheduler.pending()
        if not tasks:
            await message.reply(
                "📭 No hay mensajes programados pendientes.\n\n"
                "La IA puede programarlos con la tool `schedule_message` "
                "(ej: «recuérdame en 2 horas…»)."
            )
            return
        now = time.time()
        lines = ["⏰ Mensajes programados:", ""]
        for t in tasks:
            secs = t["send_at"] - now
            if secs >= 3600:
                when = f"en {secs / 3600:.1f} h"
            elif secs >= 60:
                when = f"en {secs / 60:.0f} min"
            else:
                when = f"en {max(0, secs):.0f} s"
            text = (t["text"] or "").replace("\n", " ")[:80]
            lines.append(f"• `{t['id']}` → chat {t['chat_id']} ({when}): {text}")
        lines.append("")
        lines.append(f"Total: {len(tasks)} | Cancelar: /soul_cancel <id>")
        await message.reply("\n".join(lines))

    async def _handle_cancel_task(self, message: Message, args: str) -> None:
        """Cancela un mensaje programado pendiente por su id."""
        task_id = args.strip()
        if not task_id:
            await message.reply(
                "Uso: /soul_cancel <task_id>\n\nVer pendientes: /soul_tasks"
            )
            return
        ok = await self.scheduler.cancel(task_id)
        if ok:
            await message.reply(f"✅ Tarea `{task_id}` cancelada.")
        else:
            await message.reply(
                f"ℹ️ La tarea `{task_id}` no existe o ya no está pendiente.")

    # -------------------------------------------------------------- status
    async def _format_status(self) -> str:
        s = self.soul.stats()
        r = self.responder.stats()
        snap = self.auth.snapshot()
        try:
            my_count = await self.store.count_my_messages()
            metrics = await self.store.my_metrics()
        except Exception:
            my_count = -1
            metrics = {}
        lines = [
            f"🪪 Soul Agent — estado",
            f"Owner: {snap['owner_user_id']}",
            f"Soul.md: {'✅ generado' if s['soul_md_exists'] else '⏳ pendiente'} "
            f"({s['soul_md_size']} bytes)",
            f"Mensajes míos capturados: {my_count}",
        ]
        if metrics:
            lines.append(
                f"📊 Grupos donde he escrito: {metrics.get('in_groups', 0)} | "
                f"Privados: {metrics.get('in_private', 0)} | "
                f"Total chats: {metrics.get('chats_touched', 0)}"
            )
            if metrics.get("first_ts") and metrics.get("last_ts"):
                first = time.strftime("%Y-%m-%d", time.gmtime(metrics["first_ts"]))
                last = time.strftime("%Y-%m-%d", time.gmtime(metrics["last_ts"]))
                lines.append(f"📅 Periodo cubierto: {first} → {last}")
            lines.append(
                f"✏️ Longitud media: {metrics.get('avg_length', 0):.1f} chars | "
                f"Máx: {metrics.get('max_length', 0)} | Mín: {metrics.get('min_length', 0)}"
            )
            lines.append(f"🖼️ Mensajes con media: {metrics.get('with_media', 0)}")
        lines.append(
            f"Último refresh: "
            f"{time.ctime(s['last_refresh_at']) if s['last_refresh_at'] else 'nunca'}"
        )
        lines.append(f"Intervalo refresh: {s['refresh_interval_seconds']/60:.0f} min")
        lines.append(
            f"Grupos autorizados: {len(snap['authorized_group_ids'])} -> "
            f"{snap['authorized_group_ids']}"
        )
        lines.append(
            f"Usuarios autorizados (privado): {len(snap['authorized_user_ids'])} -> "
            f"{snap['authorized_user_ids']}"
        )
        lines.append(f"Modo de respuesta en grupo: {r['group_reply_mode']}")
        lines.append(
            f"Cooldown grupo: {r['group_cooldown']}s | privado: {r['private_cooldown']}s"
        )
        lines.append(
            f"Replies en últimos 60s: {r['replies_last_60s']}/{r['max_replies_per_minute']}"
        )
        lines.append(f"Pausado: {'sí' if self.paused else 'no'}")
        # Tools / memoria / scheduler
        try:
            ts = self.toolbox.stats()
            lines.append(
                f"Tools IA: {'✅ activas' if ts['enabled'] else '⏸️ desactivadas'} "
                f"({ts['tools_count']} tools | {ts['total_executions']} ejecuciones "
                f"| {ts['total_errors']} errores)"
            )
            lines.append(f"Memorias guardadas: {await self.memory.count()}")
            lines.append(
                f"Mensajes programados: {await self.scheduler.pending_count()}")
        except Exception:
            pass
        lines.append(
            f"Visión: {'✅' if getattr(self.ai, '_vision_supported', False) else '❌'} "
            f"(probe en {time.ctime(getattr(self.ai, '_vision_checked_at', 0)) or 'nunca'})"
        )
        lines.append(
            f"Learning summary: "
            f"{'✅ disponible (/soul_learn)' if s.get('has_learning_summary') else '❌ sin generar'}"
        )
        return "\n".join(lines)

    async def _format_stats(self) -> str:
        try:
            my_count = await self.store.count_my_messages()
            unan = await self.store.count_unanalyzed()
            metrics = await self.store.my_metrics()
            top = await self.store.top_chats(limit=10)
        except Exception as e:
            return f"⚠️ Error obteniendo stats: {e}"
        lines = [
            "📊 Stats",
            f"Mensajes del dueño capturados: {my_count}",
            f"Mensajes sin analizar para Soul.md: {unan}",
            f"Mínimos para Soul.md inicial: {self.soul.initial_min_messages}",
            f"Sample size para análisis: {self.soul.sample_size}",
        ]
        if metrics:
            lines.append("")
            lines.append("📈 Cobertura de tu historial:")
            lines.append(f"  • Total chats donde he escrito: {metrics.get('chats_touched', 0)}")
            lines.append(f"  • Grupos: {metrics.get('in_groups', 0)}")
            lines.append(f"  • Privados: {metrics.get('in_private', 0)}")
            if metrics.get("first_ts") and metrics.get("last_ts"):
                first = time.strftime("%Y-%m-%d", time.gmtime(metrics["first_ts"]))
                last = time.strftime("%Y-%m-%d", time.gmtime(metrics["last_ts"]))
                lines.append(f"  • Periodo: {first} → {last}")
            lines.append(
                f"  • Longitud media: {metrics.get('avg_length', 0):.1f} chars "
                f"(mín {metrics.get('min_length', 0)} / máx {metrics.get('max_length', 0)})"
            )
            lines.append(f"  • Mensajes con media: {metrics.get('with_media', 0)}")
        if top:
            lines.append("")
            lines.append("🔥 Top 10 chats con más mensajes míos:")
            for i, t in enumerate(top, 1):
                title = (t.get("chat_title") or "?")[:40]
                ctype = (t.get("chat_type") or "?")
                lines.append(f"  {i}. [{ctype}] {title} — {t.get('count', 0)} msgs")
        return "\n".join(lines)


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Extrae el substring apuntado por una entidad de Telegram.

    Telegram expresa offsets/lengths en unidades UTF-16, mientras que Python
    indexa por code points: si hay emojis antes de la mención, un slice
    directo devuelve texto desplazado. Se convierte explícitamente.
    """
    try:
        raw = text.encode("utf-16-le")
        chunk = raw[offset * 2:(offset + length) * 2]
        return chunk.decode("utf-16-le")
    except Exception:
        return text[offset:offset + length]


_HELP_TEXT = """🪪 **Soul Agent** — comandos del dueño

📊 Estado y stats:
/soul_status — estado completo del agente
/soul_stats — estadísticas del almacén + cobertura + top chats
/soul_learn — muestra el último resumen de aprendizaje de la IA

🧠 Soul.md:
/soul_now — refrescar Soul.md ahora (forzado, muestra resumen aprendido)
/soul_show — mostrar el Soul.md actual
/soul_pause — pausar respuestas automáticas (sigue capturando)
/soul_resume — reanudar respuestas automáticas

🔍 Backfill de historial:
/soul_scan — escanea TODOS los chats (grupos+privados) y guarda tus mensajes antiguos
/soul_scan 123 — solo el chat con id 123
/soul_scan 123,456,789 — esos 3 chats específicos
/soul_scan_groups — solo grupos
/soul_scan_private — solo privados
/soul_scan_stop — detiene el escaneo en curso (guarda lo ya escaneado)

🗑️ Eliminar mensajes de la DB:
/soul_delete — ver opciones para borrar tus mensajes de la DB
/soul_delete --confirm — borrar TODOS tus mensajes de la DB
/soul_delete <chat_id> — borrar tus mensajes de un chat específico
/soul_delete_analyzed — borrar mensajes ya incorporados a Soul.md
/soul_delete_unanalyzed — borrar mensajes pendientes de análisis
ℹ️ Soul.md NO es afectado por estas operaciones

🚫 Chats excluidos del escaneo:
/soul_exclude <id> — excluir un chat del escaneo (nunca se escaneará)
/soul_unexclude <id> — quitar chat de exclusiones
/soul_excluded — ver lista de chats excluidos

🔐 Autorización:
/soul_auth_chat — autorizar el chat actual (grupo) o al usuario respondido (privado)
/soul_unauth_chat — quitar autorización del chat actual
/soul_auth_user <id> — autorizar un usuario (o responde a su mensaje con el comando)
/soul_unauth_user <id> — desautorizar un usuario

⚙️ Configuración:
/soul_set_mode mention — responder solo si te @mencionan o responden a ti (default)
/soul_set_mode always — responder a una fracción de mensajes en grupos autorizados

🤖 Modelo de IA:
/models — listar los modelos disponibles de la API
/models <model_id> — activar un modelo (ej: /models gemini-2.0-flash)
/models config — volver al modelo por defecto de config.json

🛠️ Tools de la IA (function calling):
/soul_tools on|off — activa/desactiva que la IA ejecute acciones reales
/soul_memory [texto] — lista o busca los recuerdos persistentes de la IA
/soul_forget <key> — elimina un recuerdo
/soul_tasks — mensajes programados pendientes
/soul_cancel <id> — cancela un mensaje programado

/soul_help — esta ayuda
"""


# =====================================================================
#  Main
# =====================================================================
async def _amain() -> None:
    cfg = load_config()
    setup_logging(cfg)
    log.info("Config loaded from %s", CONFIG_PATH)
    # Preflight: falla rápido y con mensaje claro si faltan credenciales
    checks = preflight.run_checks(CONFIG_PATH, BASE_DIR)
    for c in checks:
        if c.level == preflight.FAIL:
            log.error("%s%s", c.title, f" — {c.detail}" if c.detail else "")
            if c.hint:
                log.error("   ↳ %s", c.hint)
    if any(c.level == preflight.FAIL for c in checks):
        log.error("Arranque abortado. Corrige config.json y reintenta "
                  "(informe completo: python soul_agent.py --check)")
        sys.exit(1)

    agent = SoulAgent(cfg)
    # Capturar Ctrl-C
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, agent._stop_event.set)
        except NotImplementedError:
            pass
    try:
        await agent.start()
        await agent._stop_event.wait()
    finally:
        await agent.stop()


async def _login_only() -> int:
    """Inicia sesión en Telegram y guarda la sesión, sin arrancar el agente.

    Útil para dejar la cuenta autenticada cuando todavía falta la API key de IA:
    la sesión queda en session/<session_name>.session y el agente no volverá a
    pedir el código.
    """
    cfg = load_config()
    setup_logging(cfg)
    checks = preflight.run_checks(CONFIG_PATH, BASE_DIR, scope="telegram")
    for c in checks:
        if c.level == preflight.FAIL:
            log.error("%s%s", c.title, f" — {c.detail}" if c.detail else "")
            if c.hint:
                log.error("   ↳ %s", c.hint)
    if any(c.level == preflight.FAIL for c in checks):
        log.error("Login abortado: corrige lo anterior y reintenta.")
        return 1

    t = cfg["telegram"]
    app = build_client(cfg)
    print("📡 Conectando con Telegram… (si pide el código, escríbelo aquí abajo)")
    await app.start()
    try:
        me = await app.get_me()
        print(f"✅ Sesión iniciada: {me.first_name} (@{me.username}) id={me.id}")
        if not int(cfg.get("auth", {}).get("owner_user_id") or 0):
            def _set_owner(c: dict) -> None:
                c.setdefault("auth", {})["owner_user_id"] = me.id
            cfg = config_store.update_config(CONFIG_PATH, _set_owner)
            print(f"   auth.owner_user_id = {me.id} guardado en config.json")
        print("   Sesión guardada en session/. Ya puedes arrancar: python soul_agent.py")
    finally:
        try:
            await app.stop()
        except Exception:
            pass
    return 0


async def _qr_loop(app: Client) -> User | None:
    """Genera y refresca el QR hasta que se escanee (o se cancele con Ctrl-C).

    Muestra el QR en ASCII y además lo guarda como imagen en session/qr.png,
    porque en algunas fuentes de terminal el ASCII no es escaneable.
    """
    from pyrogram.errors import AuthTokenExpired, SessionPasswordNeeded
    from pyrogram.qrlogin import QRLogin

    try:
        import qrcode
    except ImportError:
        qrcode = None
        log.warning("qrcode no instalado: se mostrará el enlace tg:// en vez del QR "
                    "(pip install \"qrcode[pil]\")")

    png = SESSION_DIR / "qr.png"
    while True:
        q = QRLogin(app)
        try:
            await q.recreate()
        except Exception as e:  # noqa: BLE001
            log.error("No se pudo generar el QR: %s", e)
            return None
        url = q.url
        if qrcode is not None:
            try:
                qrcode.make(url).save(str(png))
                try:
                    os.chmod(png, 0o600)
                except OSError:
                    pass
            except Exception as e:  # noqa: BLE001
                log.warning("No se pudo guardar la imagen del QR: %s", e)
            code = qrcode.QRCode(border=1)
            code.add_data(url)
            code.make(fit=True)
            code.print_ascii(invert=True)
            print(f"   QR también en imagen: {png}", flush=True)
        else:
            print(f"   {url}", flush=True)
        print("   Esperando escaneo… (Ctrl-C para cancelar)", flush=True)

        try:
            return await q.wait()
        except asyncio.TimeoutError:
            continue
        except AuthTokenExpired:
            continue
        except SessionPasswordNeeded:
            pwd = (await asyncio.to_thread(input, "Contraseña 2FA: ")).strip()
            if not pwd:
                return None
            await app.check_password(pwd)
            return await app.get_me()


async def _qr_login() -> int:
    """Login por QR: no necesita código SMS ni de la app.

    Se escanea desde un móvil que ya tenga la cuenta abierta
    (Ajustes → Privacidad y seguridad → Sesiones activas → Vincular dispositivo).
    Al terminar guarda session/<name>.session_string para reutilizarla.
    """
    cfg = load_config()
    setup_logging(cfg)
    checks = preflight.run_checks(CONFIG_PATH, BASE_DIR, scope="telegram")
    for c in checks:
        if c.level == preflight.FAIL:
            log.error("%s%s", c.title, f" — {c.detail}" if c.detail else "")
            if c.hint:
                log.error("   ↳ %s", c.hint)
    if any(c.level == preflight.FAIL for c in checks):
        log.error("Login abortado: corrige lo anterior y reintenta.")
        return 1

    t = cfg["telegram"]
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    app = Client(
        name=t.get("session_name", "soul_agent"),
        api_id=int(t["api_id"]),
        api_hash=t["api_hash"],
        phone_number=t.get("phone_number"),
        workdir=str(SESSION_DIR),
        in_memory=False,
    )
    await app.connect()
    try:
        me = None
        try:
            me = await app.get_me()
        except Exception:
            me = None
        if me is None:
            print("🔗 Escanea el QR con el móvil donde ya tienes la cuenta abierta:\n"
                  "   Telegram → Ajustes → Privacidad y seguridad → Sesiones activas\n"
                  "   → Vincular dispositivo\n", flush=True)
            me = await _qr_loop(app)
            if me is None:
                return 1

        print(f"✅ Login OK: {me.first_name} (@{me.username}) id={me.id}")
        session_str = await app.export_session_string()
        out = session_string_path(cfg)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(session_str, encoding="utf-8")
        try:
            os.chmod(out, 0o600)
        except OSError:
            pass
        print(f"🔑 Session string guardada: {out} ({len(session_str)} caracteres)")
        print(f"SESSION_STRING={session_str}")

        if not int(cfg.get("auth", {}).get("owner_user_id") or 0):
            def _set_owner(c: dict) -> None:
                c.setdefault("auth", {})["owner_user_id"] = me.id
            config_store.update_config(CONFIG_PATH, _set_owner)
            print(f"   auth.owner_user_id = {me.id} guardado en config.json")
    finally:
        try:
            await app.stop()
        except Exception:
            pass
    return 0


def main() -> None:
    args = sys.argv[1:]
    if "--init" in args:
        sys.exit(preflight.init_config(CONFIG_PATH, BASE_DIR))
    if "--login" in args:
        sys.exit(asyncio.run(_login_only()))
    if "--qr" in args:
        sys.exit(asyncio.run(_qr_login()))
    if "--check" in args:
        checks = preflight.run_checks(CONFIG_PATH, BASE_DIR,
                                      check_network="--net" in args,
                                      scope="telegram" if "--telegram" in args else "all")
        print(preflight.format_report(checks))
        sys.exit(1 if any(c.level == preflight.FAIL for c in checks) else 0)
    if args and args[0] in ("-h", "--help"):
        print("Uso: python soul_agent.py [--check [--net] | --login | --qr | --init]\n"
              "  (sin argumentos)  arranca el agente\n"
              "  --check           valida config, dependencias y permisos\n"
              "  --check --net     además prueba la API de IA\n"
              "  --check --telegram  solo credenciales de Telegram\n"
              "  --login           inicia sesión y guarda session/ (pide el código)\n"
              "  --qr              login por QR (sin código) + session string\n"
              "  --init            crea config.json desde config.example.json")
        return
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
