"""Decides what happens to each Telegram Business update."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Optional, Protocol

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BusinessConnection, Message

from .claude_cli import ClaudeCLI, ClaudeError, ClaudeLimitError
from .config import Settings
from .language import detect_language
from .prompts import SKIP_TOKEN, build_system_prompt, build_user_prompt
from .store import (
    HistoryStore,
    RuntimeState,
    SeenMessages,
    append_private_line,
    ensure_private_dir,
)

log = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 4000
ERROR_NOTICE_INTERVAL = 10 * 60

_MEDIA = (
    ("animation", "GIF"),  # Telegram also fills `document` for GIFs, so this goes first.
    ("voice", "voice message"),
    ("video_note", "video message"),
    ("photo", "photo"),
    ("video", "video"),
    ("audio", "audio"),
    ("document", "document"),
    ("paid_media", "paid media"),
    ("story", "story"),
    ("contact", "contact"),
    ("venue", "venue"),
    ("location", "location"),
    ("poll", "poll"),
    ("dice", "dice"),
    ("game", "game"),
)


class Outcome(str, Enum):
    PREVIEWED = "previewed"
    SENT = "sent"
    DUPLICATE = "duplicate"
    IGNORED_BOT = "ignored_bot"
    NO_CONNECTION = "no_connection"
    FOREIGN_CONNECTION = "foreign_connection"
    CONNECTION_DISABLED = "connection_disabled"
    UNSUPPORTED = "unsupported"
    OWNER_MESSAGE = "owner_message"
    OWNER_ACTIVE = "owner_active"
    PAUSED = "paused"
    LIMITED = "limited"
    SKIPPED = "skipped"
    PERMISSION_DENIED = "permission_denied"
    ERROR = "error"


@dataclass
class Preview:
    connection_id: str
    chat_id: int
    chat_name: str
    language: Optional[str]
    incoming: str
    reply: str
    note: str = ""


class Generator(Protocol):
    async def generate(self, system_prompt: str, user_prompt: str) -> str: ...


def print_preview(preview: Preview) -> None:
    lines = [
        "PREVIEW, not sent",
        f"  Chat:     {preview.chat_name} ({preview.chat_id})",
        f"  Language: {preview.language or 'unknown'}",
        f"  Message:  {preview.incoming}",
        f"  Reply:    {preview.reply}",
    ]
    if preview.note:
        lines.append(f"  Note:     {preview.note}")
    log.info("\n".join(lines))


def describe(message: Message) -> Optional[str]:
    """Text form of a message, or None for service messages."""
    if message.text:
        return message.text
    if message.sticker:
        return f"[sticker] {message.sticker.emoji or ''}".strip()
    for attribute, label in _MEDIA:
        if getattr(message, attribute, None):
            return f"[{label}] {message.caption or ''}".strip()
    return None


def can_reply(connection: BusinessConnection) -> bool:
    rights = getattr(connection, "rights", None)
    if rights is not None:
        if isinstance(rights, dict):  # aiogram versions that do not know `rights` yet
            return bool(rights.get("can_reply"))
        return bool(rights.can_reply)
    return bool(getattr(connection, "can_reply", False))


def read_profile(path: Path) -> str:
    """Read on every reply, so local edits apply without a restart."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError:
        log.warning("Cannot read %s; replying without a profile", path)
        return ""
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).strip()


def make_claude_cli(settings: Settings) -> ClaudeCLI:
    return ClaudeCLI(
        settings.claude_bin,
        workdir=settings.claude_workdir,
        model=settings.claude_model,
        effort=settings.claude_effort,
        timeout=settings.claude_timeout,
        oauth_token=settings.claude_oauth_token,
        auth_label=settings.claude_auth_mode,
    )


def build_assistant(settings: Settings, **kwargs: Any) -> "Assistant":
    return Assistant(settings, make_claude_cli(settings), **kwargs)


class Assistant:
    def __init__(
        self,
        settings: Settings,
        generator: Generator,
        *,
        clock: Callable[[], float] = time.time,
        preview_sink: Callable[[Preview], None] = print_preview,
    ) -> None:
        self.settings = settings
        self.generator = generator
        self.clock = clock
        self.preview_sink = preview_sink
        self.bot_username = ""

        data = ensure_private_dir(settings.data_dir)
        self.history = HistoryStore(data / "history.json", settings.history_limit)
        self.seen = SeenMessages(data / "seen.json")
        self.state = RuntimeState(data / "state.json")
        self.previews_path = data / "previews.jsonl"

        self.outcomes: Deque[Outcome] = deque(maxlen=100)
        self._connections: Dict[str, BusinessConnection] = {}
        self._takeover_until: Dict[str, float] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._last_error_notice: Optional[float] = None

    # --- updates ---------------------------------------------------------

    async def on_business_connection(self, connection: BusinessConnection) -> None:
        self._connections[connection.id] = connection
        if connection.user.id != self.settings.owner_id:
            log.warning(
                "Business connection %s belongs to another account (user=%s); ignoring it",
                connection.id,
                connection.user.id,
            )
            return
        log.info(
            "Business connection %s: user=%s enabled=%s can_reply=%s",
            connection.id,
            connection.user.id,
            connection.is_enabled,
            can_reply(connection),
        )

    async def on_business_message(self, bot: Bot, message: Message) -> Outcome:
        outcome = await self._process(bot, message)
        self.outcomes.append(outcome)
        log.info("Message %s in chat %s: %s", message.message_id, message.chat.id, outcome.value)
        return outcome

    async def _process(self, bot: Bot, message: Message) -> Outcome:
        connection_id = message.business_connection_id
        if not connection_id:
            return Outcome.NO_CONNECTION

        # Marked before the first await, so parallel deliveries cannot both pass.
        key = f"{connection_id}:{message.chat.id}"
        if not self.seen.first_time(f"{key}:{message.message_id}"):
            return Outcome.DUPLICATE

        sender = message.from_user
        if message.sender_business_bot or (sender and sender.is_bot):
            return Outcome.IGNORED_BOT

        connection = self._connections.get(connection_id)
        if connection is None:
            try:
                connection = await bot.get_business_connection(connection_id)
            except TelegramAPIError as error:
                log.warning("Cannot look up business connection %s: %s", connection_id, error)
                return Outcome.NO_CONNECTION
            self._connections[connection_id] = connection
        if connection.user.id != self.settings.owner_id:
            return Outcome.FOREIGN_CONNECTION
        if not connection.is_enabled:
            return Outcome.CONNECTION_DISABLED

        text = describe(message)
        if text is None:
            return Outcome.UNSUPPORTED

        if sender and sender.id == self.settings.owner_id:
            self._remember_owner(key, text)
            self._takeover_until[key] = self.clock() + self.settings.owner_takeover_minutes * 60
            return Outcome.OWNER_MESSAGE

        # Media labels such as "[voice message]" are ours, not the sender's language.
        language = detect_language(message.text or message.caption or "")
        language = language or self.history.last_language(key)
        name = sender.full_name if sender else (message.chat.full_name or "Contact")
        self.history.add(key, role="other", name=name, text=text, lang=language, ts=self.clock())

        preview = Preview(connection_id, message.chat.id, name, language, text, "")
        async with self._locks.setdefault(key, asyncio.Lock()):
            return await self._answer(bot, key, preview)

    # --- replying --------------------------------------------------------

    def _blocked(self, key: str) -> Optional[Outcome]:
        if self.state.paused:
            return Outcome.PAUSED
        if self.state.limit_until > self.clock():
            return Outcome.LIMITED
        if self._takeover_until.get(key, 0) > self.clock():
            return Outcome.OWNER_ACTIVE
        return None

    async def _answer(self, bot: Bot, key: str, preview: Preview) -> Outcome:
        blocked = self._blocked(key)
        if blocked:
            return blocked

        now = datetime.fromtimestamp(self.clock()).astimezone()
        try:
            reply = await self.generator.generate(
                build_system_prompt(read_profile(self.settings.profile_path), now),
                build_user_prompt(self.history.get(key), preview.language),
            )
        except ClaudeLimitError as error:
            await self._on_limit(bot, error)
            return Outcome.LIMITED
        except ClaudeError as error:
            log.error("Claude failed, nothing was sent: %s", error)
            await self._notify_error(bot, str(error))
            return Outcome.ERROR

        reply = reply.strip()
        # A reply that only mentions the marker is malformed and must not reach a person either.
        if not reply or SKIP_TOKEN in reply:
            return Outcome.SKIPPED
        preview.reply = reply

        if not self.settings.auto_send:
            self._show(preview)
            return Outcome.PREVIEWED
        return await self._send(bot, key, preview)

    async def _send(self, bot: Bot, key: str, preview: Preview) -> Outcome:
        # The owner may have written, or used /pause, while Claude was working.
        blocked = self._blocked(key)
        problem = ""
        if not blocked:
            problem = await self._connection_problem(bot, preview.connection_id)
            blocked = self._blocked(key)
        if blocked:
            self._show(preview, f"not sent: {blocked.value} during generation")
            return blocked
        if problem:
            self._show(preview, f"not sent: {problem}")
            return Outcome.PERMISSION_DENIED

        for start in range(0, len(preview.reply), MAX_MESSAGE_LENGTH):
            chunk = preview.reply[start : start + MAX_MESSAGE_LENGTH]
            try:
                await bot.send_message(
                    preview.chat_id, chunk, business_connection_id=preview.connection_id
                )
            except TelegramAPIError as error:
                log.error("Telegram refused the reply to chat %s: %s", preview.chat_id, error)
                return Outcome.ERROR
            self._remember_owner(key, chunk)
        return Outcome.SENT

    async def _connection_problem(self, bot: Bot, connection_id: str) -> str:
        """Ask Telegram again, not the cache. Returns why sending is not allowed, or ""."""
        try:
            connection = await bot.get_business_connection(connection_id)
        except TelegramAPIError as error:
            return f"cannot verify the business connection ({error})"
        self._connections[connection_id] = connection
        if connection.user.id != self.settings.owner_id:
            return "the business connection belongs to another account"
        if not connection.is_enabled:
            return "the business connection is disabled"
        if not can_reply(connection):
            return "the bot has no permission to reply"
        return ""

    def _remember_owner(self, key: str, text: str) -> None:
        self.history.add(
            key, role="owner", name="", text=text, lang=detect_language(text), ts=self.clock()
        )

    def _show(self, preview: Preview, note: str = "") -> None:
        preview.note = note
        self.preview_sink(preview)
        record = {"ts": self.clock(), **asdict(preview)}
        append_private_line(self.previews_path, json.dumps(record, ensure_ascii=False))

    # --- failures --------------------------------------------------------

    async def _on_limit(self, bot: Bot, error: ClaudeLimitError) -> None:
        now = self.clock()
        already_limited = self.state.limit_until > now
        if error.resets_at and error.resets_at > now:
            self.state.limit_until = error.resets_at
        elif not already_limited:
            self.state.limit_until = now + self.settings.limit_cooldown_minutes * 60
        until = _format_time(self.state.limit_until)
        log.warning("%s. No replies until %s. CLI said: %s", error, until, error.detail)
        if not already_limited:
            await self._notify_owner(bot, f"{error}. I will stay silent until {until}.")

    async def _notify_error(self, bot: Bot, text: str) -> None:
        now = self.clock()
        last = self._last_error_notice
        if last is not None and now - last < ERROR_NOTICE_INTERVAL:
            return
        self._last_error_notice = now
        await self._notify_owner(bot, f"Could not write a reply: {text}")

    async def _notify_owner(self, bot: Bot, text: str) -> None:
        """Direct message from the bot to the owner; only in auto-send mode."""
        if not self.settings.auto_send:
            return
        try:
            await bot.send_message(self.settings.owner_id, text[:MAX_MESSAGE_LENGTH])
        except TelegramAPIError as error:
            log.warning("Cannot notify the owner: %s", error)

    # --- owner controls --------------------------------------------------

    def pause(self) -> None:
        self.state.paused = True

    def resume(self) -> None:
        self.state.paused = False
        self.state.limit_until = 0
        self._takeover_until.clear()

    def status_text(self) -> str:
        mode = (
            "AUTO-SEND: replies are sent automatically"
            if self.settings.auto_send
            else "PREVIEW: replies are only shown in the logs"
        )
        limit = "none"
        if self.state.limit_until > self.clock():
            limit = f"silent until {_format_time(self.state.limit_until)}"
        return (
            f"Mode: {mode}\n"
            f"State: {'paused' if self.state.paused else 'running'}\n"
            f"Claude usage limit: {limit}\n"
            f"Chats in history: {self.history.chat_count()}"
        )

    def start_text(self) -> str:
        auto_send = self.settings.auto_send
        username = f"@{self.bot_username}" if self.bot_username else "shu botning username'i"
        mode = (
            "AUTO-SEND (javoblar avtomatik yuboriladi)"
            if auto_send
            else "PREVIEW (javoblar faqat logda ko'rinadi, hech kimga yuborilmaydi)"
        )
        minutes = self.settings.owner_takeover_minutes
        notes = []
        if minutes:
            notes.append(f"• O'zingiz yozsangiz, o'sha chatda {minutes} daqiqa jim turaman.")
        notes.append("• Pul, qarz yoki uchrashuvga sizning nomingizdan rozilik bermayman.")
        notes.append("• Sizga o'xshab yozishim uchun profile.md faylini to'ldiring.")
        if not auto_send:
            notes.append("• Javoblar haqiqatan yuborilishi uchun AUTO_SEND=true qiling.")
        return (
            "Salom! Men sizning shaxsiy yordamchingizman. Sizga Telegramda yozishganda, "
            "sizning nomingizdan va sizning uslubingizda javob tayyorlayman.\n\n"
            f"Rejim: {mode}\n"
            f"Holat: {'pauzada' if self.state.paused else 'ishlayapti'}\n\n"
            "Qanday ulanadi (Telegram Premium kerak):\n"
            "1. Telegram → Settings → Telegram Business → Chatbots\n"
            f"2. Bot nomini kiriting: {username}\n"
            "3. Men ko'radigan chatlarni tanlang\n"
            "4. Xabarlarga javob berish ruxsatini yoqing\n\n"
            "Buyruqlar:\n"
            "/pause — to'xtatib turish\n"
            "/resume — davom ettirish\n"
            "/status — hozirgi holat\n"
            "/post mavzu — kanal uchun post tayyorlash (faqat siz tasdiqlasangiz chiqadi)\n"
            "/navbat — navbatdagi postlar va vaqtlari\n\n"
            "Bilib qo'ying:\n" + "\n".join(notes)
        )


def _format_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()
