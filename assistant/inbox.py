"""Collects many messages from the owner and turns them into topics for channel posts.

One message is a post request and goes straight to the ChannelPoster. Several messages at once, such
as a forwarded conversation, and documents are collected; a button then asks Claude to sort them into topics.
Each topic is sent as a message with its facts and a button that makes a post from it; one more
button makes posts from all of them, which the owner checks and then queues with one button.

The collected messages are kept only in memory, because they may be conversations with customers.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Dict, List, NamedTuple, Set

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .card import read_json
from .channel import ChannelPoster
from .claude_cli import ClaudeError
from .files import FileProblem, is_document, read_document
from .prompts import build_topics_prompt
from .service import Generator

log = logging.getLogger(__name__)

ANALYZE = "inbox:analyze"
CLEAR = "inbox:clear"
MAKE_POST = "inbox:post"
MAKE_ALL = "inbox:all"

PART_CHARS = 40_000  # for one Claude call
MAX_CHARS = 200_000
FILE_PIECE_CHARS = 8_000  # a long document is split, so that it fits into several calls
MAX_TOPICS = 10
MAX_TITLE, MAX_FACTS = 120, 3000

# Removed before anything is sent to Claude. The prompt forbids the rest, such as names.
_PRIVATE = (
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"(?<!\w)@\w{4,}"), "[username]"),
    (re.compile(r"(?<!\d)(?:\d{4}[ -]?){3}\d{4}(?!\d)"), "[card]"),
    (re.compile(r"\+\d[\d ()-]{8,16}\d"), "[phone]"),
    (re.compile(r"(?<!\d)(?:998[ -]?)?\(?\d{2}\)?[ -]\d{3}[ -]\d{2}[ -]?\d{2}(?!\d)"), "[phone]"),
    (re.compile(r"(?<!\d)998\d{9}(?!\d)"), "[phone]"),
    (re.compile(r"\b[A-Z]{2} ?\d{7}\b"), "[passport]"),
)


class Item(NamedTuple):
    message_id: int
    sender: str
    text: str

    def line(self) -> str:
        return f"[{self.sender}] {self.text}"


class Topic(NamedTuple):
    title: str
    facts: str


def hide_private(text: str) -> str:
    for pattern, label in _PRIVATE:
        text = pattern.sub(label, text)
    return text


def parse_topics(answer: str) -> List[Topic]:
    """Raises ValueError if the answer is not the JSON that was asked for."""
    raw = read_json(answer).get("topics")
    if not isinstance(raw, list):
        raise ValueError("no topics")
    topics = []
    for entry in raw:
        if isinstance(entry, dict):
            title = " ".join(str(entry.get("title") or "").split())[:MAX_TITLE]
            facts = str(entry.get("facts") or "").strip()[:MAX_FACTS]
            if title and facts:
                topics.append(Topic(title.lstrip("/"), facts))
    return topics[:MAX_TOPICS]


def _pieces(text: str) -> List[str]:
    """Splits a long text, at the ends of lines where possible."""
    pieces = []
    while len(text) > FILE_PIECE_CHARS:
        cut = text.rfind("\n", FILE_PIECE_CHARS // 2, FILE_PIECE_CHARS)
        cut = cut if cut > 0 else FILE_PIECE_CHARS
        pieces.append(text[:cut].strip())
        text = text[cut:]
    return [piece for piece in [*pieces, text.strip()] if piece]


def _has_document(message: Message) -> bool:
    return bool(message.document and is_document(message.document))


def _parts(items: List[Item]) -> List[str]:
    parts = [""]
    for item in items:
        line = item.line() + "\n"
        if parts[-1] and len(parts[-1]) + len(line) > PART_CHARS:
            parts.append("")
        parts[-1] += line
    return parts


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


class Inbox:
    def __init__(
        self, poster: ChannelPoster, generator: Generator, owner_id: int, burst_seconds: float = 0
    ) -> None:
        self.poster = poster
        self.generator = generator
        self.owner_id = owner_id
        self.burst_seconds = burst_seconds
        self._burst: List[Message] = []
        self._items: List[Item] = []
        self._analyzing = False
        self._used: Set[int] = set()  # topic messages whose button was pressed
        # Topic messages, by the id of the message with "make all". Memory only.
        self._groups: Dict[int, List[Message]] = {}

    async def on_message(self, bot: Bot, message: Message) -> None:
        """Waits until no more messages arrive; the last one then answers for all of them."""
        self._burst.append(message)
        await asyncio.sleep(self.burst_seconds)
        if not self._burst or self._burst[-1] is not message:
            return
        burst = sorted(self._burst, key=lambda item: item.message_id)
        self._burst = []

        album = message.media_group_id and not message.forward_origin
        documents = any(_has_document(item) for item in burst)
        single = len(burst) == 1 and not (message.forward_origin and self._items)
        if not documents and (
            single or (album and all(m.media_group_id == message.media_group_id for m in burst))
        ):
            for item in burst:
                await self.poster.on_request(bot, item)
            return
        await self._collect(bot, message, burst)

    async def _collect(self, bot: Bot, last: Message, burst: List[Message]) -> None:
        unread = files = 0
        full = False
        note = ""
        if any(_has_document(message) for message in burst):
            await last.answer("📄 Faylni o'qiyapman, biroz kuting…")
        for message in burst:
            text = (message.text or message.caption or "").strip()
            if text:
                full |= not self._add(message, self._sender(message), [text])
            if message.document and _has_document(message):
                try:
                    content = await read_document(bot, message.document)
                except FileProblem as problem:
                    note += f"\n⚠️ {message.document.file_name}: {problem}."
                else:
                    files += 1
                    full |= not self._add(message, "file", _pieces(content))
            elif not text:
                unread += 1
        if files:
            note += f"\n📄 {files} ta fayl o'qildi."
        if unread:
            note += f"\n{unread} tasida matn yo'q (rasm, ovoz yoki boshqa fayl), ularni o'qiy olmayman."
        if full:
            note += "\nJoy to'ldi, qolganlari sig'madi. Avval shularni tahlil qiling."
        if not self._items:
            await last.answer("Bu xabarlarda matn topilmadi." + note)
            return
        await last.answer(
            f"📥 {self._count()} ta xabar yig'ildi.{note}\n\n"
            "Yana yuborishingiz mumkin. Hammasi tayyor bo'lsa, «Tahlil qil» tugmasini bosing.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [_button("🔍 Tahlil qil", ANALYZE)],
                    [_button("🗑 Tozalash", CLEAR)],
                ]
            ),
        )

    def _add(self, message: Message, sender: str, texts: List[str]) -> bool:
        """False if not everything fits."""
        size = sum(len(item.text) for item in self._items)
        for text in texts:
            size += len(text)
            if size > MAX_CHARS:
                return False
            text = hide_private(text).replace("</", "< /")
            self._items.append(Item(message.message_id, sender, text))
        return True

    def _count(self) -> int:
        return len({item.message_id for item in self._items})

    def _sender(self, message: Message) -> str:
        """Who wrote it, without a name: Claude needs to tell answers from questions."""
        origin = message.forward_origin
        if origin is None:
            return "employee"
        if origin.type == "channel":
            return "channel"
        user = getattr(origin, "sender_user", None)
        return "employee" if user and user.id == self.owner_id else "other"

    async def on_button(self, bot: Bot, query: CallbackQuery) -> None:
        message = query.message
        if not isinstance(message, Message):
            await query.answer("Bu xabar eskirgan.")
        elif query.data == MAKE_POST:
            await self._make_post(bot, query, message)
        elif query.data == MAKE_ALL:
            await self._make_all(bot, query, message)
        elif query.data == CLEAR:
            self._items = []
            await query.answer("Tozalandi")
            await self._remove_buttons(message)
        elif self._analyzing:
            await query.answer("Tahlil ketyapti, biroz kuting.")
        elif not self._items:
            await query.answer("Yig'ilgan xabar yo'q. Qaytadan yuboring.", show_alert=True)
        else:
            self._analyzing = True
            try:
                await self._acknowledge(query, "Tahlil qilyapman…")
                await self._analyze(message)
            finally:
                self._analyzing = False

    async def _analyze(self, message: Message) -> None:
        count = self._count()
        items, self._items = self._items, []
        await message.answer(f"{count} ta xabarni o'qiyapman, 1-2 daqiqa kuting…")
        system_prompt = build_topics_prompt(datetime.now().astimezone())
        topics: List[Topic] = []
        try:
            for part in _parts(items):
                prompt = f"<messages>\n{part}</messages>"
                topics += parse_topics(await self.generator.generate(system_prompt, prompt))
        except (ClaudeError, ValueError) as error:
            log.error("Could not sort the messages into topics: %s", error)
            self._items = items + self._items
            await message.answer(
                "Tahlil qilib bo'lmadi. Xabarlar saqlanib turibdi, "
                "birozdan keyin «Tahlil qil» tugmasini qayta bosing."
            )
            return
        await self._remove_buttons(message)
        if not topics:
            await message.answer("Bu xabarlardan kanal uchun mavzu topilmadi.")
            return
        await message.answer(
            f"✅ {len(topics)} ta mavzu topildi. Ma'lumotlarni tekshiring va keraklisida "
            "«Post tayyorla» tugmasini bosing. Kanalga ruxsatingizsiz hech narsa chiqmaydi."
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[_button("📝 Post tayyorla", MAKE_POST)]])
        sent = [
            await message.answer(f"{topic.title}\n\n{topic.facts}", reply_markup=keyboard)
            for topic in topics
        ]
        if len(sent) < 2:
            return
        offer = await message.answer(
            f"Hamma {len(sent)} ta mavzudan birdaniga post tayyorlash uchun pastdagi tugmani "
            "bosing. Tayyor postlarni chiqishidan oldin ko'rib chiqasiz va keraksizini "
            "bekor qilasiz.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[_button(f"📝 Hammasidan post tayyorla ({len(sent)})", MAKE_ALL)]]
            ),
        )
        self._groups[offer.message_id] = sent
        while len(self._groups) > 20:
            self._groups.pop(next(iter(self._groups)))

    async def _make_all(self, bot: Bot, query: CallbackQuery, message: Message) -> None:
        topics = self._groups.pop(message.message_id, None)
        if topics is None:
            await query.answer(
                "Bu ro'yxat eskirgan. Mavzulardagi «Post tayyorla» tugmalarini bosing.",
                show_alert=True,
            )
            await self._remove_buttons(message)
            return
        left = [topic for topic in topics if topic.text and topic.message_id not in self._used]
        await self._remove_buttons(message)
        if not left:
            await self._acknowledge(query, "Hamma mavzudan post tayyorlangan")
            return
        self._used.update(topic.message_id for topic in left)
        await self._acknowledge(query, f"{len(left)} ta post tayyorlanyapti")
        await message.answer(f"{len(left)} ta post tayyorlayapman, bir necha daqiqa kuting…")
        drafts = await self.poster.make_posts(
            bot, message.chat.id, [(topic.message_id, topic.text or "") for topic in left]
        )
        for topic, draft in zip(left, drafts):
            if draft:
                await self._remove_buttons(topic)
            else:  # its own button still works
                self._used.discard(topic.message_id)

    async def _make_post(self, bot: Bot, query: CallbackQuery, message: Message) -> None:
        if not message.text:
            await query.answer("Bu xabar eskirgan.")
            return
        if message.message_id in self._used:
            await query.answer("Bu mavzu allaqachon tayyorlanyapti.")
            return
        self._used.add(message.message_id)
        await self._acknowledge(query, "Navbatga qo'yildi")
        # The topic message holds all the facts, so this also works after a restart.
        if await self.poster.make_post(bot, message.chat.id, message.message_id, message.text):
            await self._remove_buttons(message)
        else:
            self._used.discard(message.message_id)

    @staticmethod
    async def _acknowledge(query: CallbackQuery, text: str) -> None:
        try:
            await query.answer(text)
        except TelegramAPIError as error:  # the tap is too old to be answered
            log.warning("Cannot answer the button: %s", error)

    @staticmethod
    async def _remove_buttons(message: Message) -> None:
        try:
            await message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError as error:
            log.warning("Cannot remove the buttons: %s", error)
