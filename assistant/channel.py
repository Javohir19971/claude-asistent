"""Channel posts: the owner asks, Claude drafts, and only the owner's button publishes.

The draft message holds exactly the text, links and photo that will be published, and it replies to
the owner's request, so the buttons keep working after a restart. Only the list of other photos is
kept in memory; if it is lost, it is made again from the request.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatIdUnion,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MessageEntity,
    ReplyParameters,
)

from .card import Card, CardMaker
from .claude_cli import ClaudeError
from .markup import parse as parse_markup
from .prompts import build_post_system_prompt
from .schedule import PostQueue, QueuedPost, describe_slot, find_deadline
from .service import Generator

log = logging.getLogger(__name__)

# Telegram counts UTF-16 units, so an emoji is 2.
MAX_POST_UNITS = 4096
MAX_CAPTION_UNITS = 1024

PUBLISH = "post:publish"
REWRITE = "post:rewrite"
CANCEL = "post:cancel"
QUEUE = "post:queue"
QUEUE_ALL = "post:queueall"
UNQUEUE = "post:unqueue"
OTHER_PHOTO = "post:photo:"  # followed by the index of the next photo

MAX_CARDS_IN_MEMORY = 50
MAX_BATCHES_IN_MEMORY = 20
POSTS_AT_ONCE = 2  # the others wait; each one takes several Claude calls

# Added by code, never by Claude, so that contacts are always right. (text, link or None)
FOOTER = (
    ("📌 Saqlab qo‘ying va obuna bo‘ling!\n\n📞 788880030 | @worlduz_callcenter\n\n🌐 ", None),
    ("World.uz", "https://world.uz/"),
    (" | ✈️ ", None),
    ("Telegram", "https://t.me/worlduz"),
    (" | 📸 ", None),
    ("Instagram", "https://www.instagram.com/worlduz7"),
    (" | ▶️ ", None),
    ("Youtube", "https://www.youtube.com/channel/UCn908GdECVV31eePB9CfB2g"),
)
FOOTER_TEXT = "\n\n" + "".join(text for text, _ in FOOTER)

Body = Tuple[str, List[MessageEntity]]  # the text above the footer, with bold and quotations

USAGE_TEXT = (
    "Mavzu va aniq ma'lumotlarni ham yozing. Masalan:\n"
    "Daejin University, Koreya, IELTS 5.5, 40% grant, kontrakt $1500\n\n"
    "Rasmni o'zim topib, World.uz uslubida tayyorlayman. O'zingizning rasmingiz bo'lsa, "
    "shu matnni rasm izohiga yozib yuboring.\n\n"
    "PDF, Word yoki Excel fayl yuborsangiz, undan post mavzularini topib beraman."
)
PHOTO_ONLY_TEXT = "Faqat bitta rasm bilan ishlay olaman. Uni fayl qilib emas, rasm qilib yuboring."
NO_CHANNEL_TEXT = "Kanal sozlanmagan. Sozlamalarga CHANNEL_ID=@kanal_nomi qo'shing."


def topic_of(text: Optional[str]) -> str:
    """The request without the optional /post in front. Other commands are not requests."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return text
    parts = text.split(maxsplit=1)
    if len(parts) < 2 or parts[0].split("@")[0].lower() != "/post":
        return ""
    return parts[1].strip()


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _photo_of(message: Message) -> Optional[str]:
    """File id of the largest size; Telegram lets a bot resend it without a download."""
    return message.photo[-1].file_id if message.photo else None


def _compose(body: Body) -> Tuple[str, List[MessageEntity]]:
    text, entities = body[0] + "\n\n", list(body[1])
    for part, url in FOOTER:
        if url:
            entities.append(
                MessageEntity(type="text_link", offset=_units(text), length=_units(part), url=url)
            )
        text += part
    return text, entities


def _split(text: str, entities: Optional[List[MessageEntity]]) -> Body:
    """The opposite of _compose, for a draft that Telegram sent back."""
    body, footer, _ = text.rpartition(FOOTER_TEXT)
    if not footer:
        body = text
    end = _units(body)
    return body, [e for e in entities or [] if e.offset + e.length <= end and e.type != "text_link"]


async def _send_post(
    bot: Bot,
    chat_id: ChatIdUnion,
    text: str,
    entities: Optional[List[MessageEntity]],
    photo: Union[str, BufferedInputFile, None],
    **kwargs: Any,
) -> Message:
    """The draft and the published post both go through here, so they look the same."""
    if photo:
        return await bot.send_photo(chat_id, photo, caption=text, caption_entities=entities, **kwargs)
    return await bot.send_message(
        chat_id,
        text,
        entities=entities,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        **kwargs,
    )


def _keyboard(
    channel: str, next_photo: Optional[int], with_queue: bool = False
) -> InlineKeyboardMarkup:
    queue = [[InlineKeyboardButton(text="🕒 Navbatga", callback_data=QUEUE)]] if with_queue else []
    other_photo = []
    if next_photo is not None:
        data = f"{OTHER_PHOTO}{next_photo}"
        other_photo = [[InlineKeyboardButton(text="🖼 Boshqa rasm", callback_data=data)]]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"✅ Ha, joylash: {channel}", callback_data=PUBLISH)],
            *queue,
            *other_photo,
            [
                InlineKeyboardButton(text="🔄 Qayta yozish", callback_data=REWRITE),
                InlineKeyboardButton(text="❌ Bekor qilish", callback_data=CANCEL),
            ],
        ]
    )


def _next_photo(draft: Message) -> Optional[int]:
    """From the draft's own button. None if it has no such button."""
    keyboard = draft.reply_markup.inline_keyboard if draft.reply_markup else []
    for button in (button for row in keyboard for button in row):
        data = button.callback_data or ""
        if data.startswith(OTHER_PHOTO):
            return int(data[len(OTHER_PHOTO) :])
    return None


class ChannelPoster:
    def __init__(
        self,
        channel_id: str,
        generator: Generator,
        cards: Optional[CardMaker] = None,
        queue: Optional[PostQueue] = None,
    ) -> None:
        self.queue = queue
        self.channel_id = channel_id
        self.generator = generator
        self.cards = cards  # None: posts without an own photo are text only
        self._slots = asyncio.Semaphore(POSTS_AT_ONCE)
        self._plans: Dict[int, Card] = {}  # by the id of the request message
        # Drafts already handled or being handled: a double tap must not publish twice.
        self._handled: Set[int] = set()
        # Drafts made together, by the id of the message with "queue all". Memory only.
        self._batches: Dict[int, List[Message]] = {}

    async def on_request(self, bot: Bot, message: Message) -> None:
        """Any message of the owner that is not another command, with or without /post."""
        if message.media_group_id and not message.caption:
            return  # the rest of an album; the photo with the caption gets the answer
        if not self.channel_id:
            await message.answer(NO_CHANNEL_TEXT)
            return
        if message.media_group_id or (message.caption and not message.photo):
            await message.answer(PHOTO_ONLY_TEXT)
            return
        topic = topic_of(message.text or message.caption)
        if not topic:
            await message.answer(USAGE_TEXT)
            return
        await message.answer("Post tayyorlayapman, biroz kuting…")
        await self.make_post(
            bot, message.chat.id, message.message_id, topic, _photo_of(message)
        )

    async def make_post(
        self, bot: Bot, chat_id: int, source_id: int, topic: str, own_photo: Optional[str] = None
    ) -> Optional[Message]:
        """Shows a draft as a reply to the source message, which must contain the topic.

        Returns the draft, or None if it failed and the owner was told.
        """
        async with self._slots:
            return await self._make_post(bot, chat_id, source_id, topic, own_photo)

    async def _make_post(
        self, bot: Bot, chat_id: int, source_id: int, topic: str, own_photo: Optional[str]
    ) -> Optional[Message]:
        if not self.cards:
            body = await self._write(bot, chat_id, topic, bool(own_photo))
            return await self._show(bot, chat_id, source_id, body, own_photo) if body else None

        cards = self.cards
        card = await cards.plan_text(topic)

        async def write() -> Optional[Body]:
            background = await cards.university.background(card.university) if card else ""
            return await self._write(bot, chat_id, topic, True, background=background)

        if own_photo:
            body = await write()
            return await self._show(bot, chat_id, source_id, body, own_photo) if body else None

        async def photos() -> Optional[Card]:
            return await cards.add_photos(topic, card) if card else None

        body, card = await asyncio.gather(write(), photos())
        if not body:
            return None
        if not card:
            return await self._show(
                bot, chat_id, source_id, body, None, note="\n\nRasm tayyorlab bo'lmadi."
            )
        self._remember(source_id, card)
        return await self._show_card(bot, chat_id, source_id, body, card, 0)

    async def make_posts(
        self, bot: Bot, chat_id: int, topics: List[Tuple[int, str]]
    ) -> List[Optional[Message]]:
        """Drafts for several topics (source id, topic), then one button that queues them all."""
        results = await asyncio.gather(
            *(self.make_post(bot, chat_id, source_id, topic) for source_id, topic in topics),
            return_exceptions=True,
        )
        drafts: List[Optional[Message]] = []
        for result in results:
            if isinstance(result, BaseException):
                log.error("A draft of a batch failed: %r", result)
                drafts.append(None)
            else:
                drafts.append(result)
        ready = [draft for draft in drafts if draft]
        failed = len(topics) - len(ready)
        note = f"\n⚠️ {failed} tasini tayyorlab bo'lmadi." if failed else ""
        if not ready:
            await bot.send_message(chat_id, "Hech bir post tayyorlanmadi." + note)
            return drafts
        if not self.queue:
            await bot.send_message(chat_id, f"📋 {len(ready)} ta post tayyor.{note}")
            return drafts
        times = ", ".join(f"{moment:%H:%M}" for moment in self.queue.times)
        summary = await bot.send_message(
            chat_id,
            f"📋 {len(ready)} ta post tayyor.{note}\n\n"
            "Har birini tekshiring: keraksizini «Bekor qilish», yoqmaganini «Qayta yozish» yoki "
            "«Boshqa rasm» bilan o'zgartiring.\n"
            f"Keyin «Hammasini navbatga» tugmasini bosing: postlar har kuni {times} da bittadan "
            "chiqadi, sanasi yaqinroq bo'lgani oldinroq.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🕒 Hammasini navbatga", callback_data=QUEUE_ALL)]
                ]
            ),
        )
        self._batches[summary.message_id] = ready
        while len(self._batches) > MAX_BATCHES_IN_MEMORY:
            self._batches.pop(next(iter(self._batches)))
        return drafts

    async def on_button(self, bot: Bot, query: CallbackQuery) -> None:
        draft = query.message
        # Telegram stops sending the content of old messages.
        text = (draft.text or draft.caption) if isinstance(draft, Message) else None
        if not isinstance(draft, Message) or not text:
            await query.answer("Bu qoralama eskirgan. /post bilan yangisini so'rang.")
            return
        if query.data == UNQUEUE:
            await self._unqueue(query, draft)
            return
        if query.data == QUEUE_ALL:
            await self._queue_all(query, draft)
            return
        if draft.message_id in self._handled:
            await query.answer("Bu tugma allaqachon bosilgan.")
            return
        self._handled.add(draft.message_id)

        if query.data == PUBLISH:
            await self._acknowledge(query)
            await self._publish(bot, draft, text)
        elif query.data == QUEUE:
            await self._enqueue(query, draft, text)
        elif query.data == REWRITE or (query.data or "").startswith(OTHER_PHOTO):
            source = draft.reply_to_message
            topic = topic_of(source.text or source.caption) if source else ""
            if not source or not topic:
                self._handled.discard(draft.message_id)
                await query.answer("Mavzu topilmadi. /post bilan qaytadan so'rang.")
                return
            chat_id, source_id = draft.chat.id, source.message_id
            body = _split(text, draft.entities or draft.caption_entities)
            if query.data == REWRITE:
                await self._acknowledge(query, "Qayta yozyapman…")
                photo, following = _photo_of(draft), _next_photo(draft)
                plan = self._plans.get(source_id)
                background = ""
                if plan and self.cards:
                    background = await self.cards.university.background(plan.university)
                new_body = await self._write(
                    bot, chat_id, topic, bool(photo), body[0], background=background
                )
                new_draft = None
                if new_body:
                    new_draft = await self._show(
                        bot, chat_id, source_id, new_body, photo, following
                    )
            else:
                await self._acknowledge(query, "Rasmni almashtiryapman…")
                new_draft = await self._change_photo(bot, draft, source_id, topic, body)
            if new_draft:
                self._replace(draft.message_id, new_draft)
                await self._remove_buttons(draft)
            else:
                self._handled.discard(draft.message_id)
        else:
            await self._acknowledge(query, "Bekor qilindi")
            await self._remove_buttons(draft)

    async def _write(
        self,
        bot: Bot,
        chat_id: int,
        topic: str,
        with_photo: bool,
        previous: str = "",
        background: str = "",
    ) -> Optional[Body]:
        """The text without contacts. None: it failed and the owner was told."""
        limit = (MAX_CAPTION_UNITS if with_photo else MAX_POST_UNITS) - _units(FOOTER_TEXT)
        system_prompt = build_post_system_prompt(with_photo=with_photo)
        prompt = f"Write a channel post. The owner's request:\n{topic}"
        if background:
            prompt += (
                "\n\n<website>\n" + background.replace("</", "< /") + "\n</website>\n"
                "This is the company's own page from world.uz. If it is about the same university "
                "as the request, you may use its facts, for example for a short description; if it "
                "is about another one, ignore it. Where it differs from the request, the request wins."
            )
        if previous:
            prompt += (
                "\n\nThe owner rejected this version. Write a clearly different one:\n" + previous
            )
        try:
            markup = await self.generator.generate(system_prompt, prompt)
            body = parse_markup(markup)
            if _units(body[0]) > limit:
                prompt += f"\n\nThis version is too long. Shorten it by half:\n{markup.strip()}"
                body = parse_markup(await self.generator.generate(system_prompt, prompt))
        except ClaudeError as error:
            log.error("Claude could not write a post: %s", error)
            await bot.send_message(chat_id, f"Post yozib bo'lmadi: {error}")
            return None
        if not body[0] or _units(body[0]) > limit:
            await bot.send_message(
                chat_id, "Post bo'sh yoki juda uzun chiqdi. Qisqaroq so'rab ko'ring."
            )
            return None
        return body

    async def _show(
        self,
        bot: Bot,
        chat_id: int,
        source_id: int,
        body: Body,
        photo: Union[str, BufferedInputFile, None],
        next_photo: Optional[int] = None,
        note: str = "",
    ) -> Message:
        """Asks for permission, then shows the draft with its buttons."""
        await bot.send_message(
            chat_id,
            f"Post tayyor. {self.channel_id} kanaliga joylaymi?\n"
            "Pastdagi «Ha, joylash» tugmasini bosmaguningizcha post chiqmaydi." + note,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        text, entities = _compose(body)
        draft = await _send_post(
            bot,
            chat_id,
            text,
            entities,
            photo,
            reply_markup=_keyboard(self.channel_id, next_photo, self.queue is not None),
            reply_parameters=ReplyParameters(
                message_id=source_id, allow_sending_without_reply=True
            ),
        )
        if draft.photo:
            largest = draft.photo[-1]
            log.info("Draft picture kept by Telegram: %sx%s", largest.width, largest.height)
        return draft

    async def _show_card(
        self, bot: Bot, chat_id: int, source_id: int, body: Body, card: Card, start: int
    ) -> Message:
        assert self.cards is not None
        picture, photo, following = await self.cards.picture(card, start)
        if photo:
            note = (
                f"\n\nRasmdagi foto: {photo.title} ({photo.license})\n{photo.page_url}\n"
                "Foto shu joyniki ekanini tekshiring."
            )
        else:
            note = "\n\nMos foto topilmadi, shuning uchun rasm fotosiz."
        return await self._show(
            bot,
            chat_id,
            source_id,
            body,
            BufferedInputFile(picture, "post.jpg"),
            following if following < len(card.photos) else None,
            note,
        )

    async def _change_photo(
        self, bot: Bot, draft: Message, source_id: int, topic: str, body: Body
    ) -> Optional[Message]:
        start = _next_photo(draft)
        card = self._plans.get(source_id)
        if card is None and self.cards:
            card = await self.cards.plan(topic)
            if card:
                self._remember(source_id, card)
        if card is None or start is None or start >= len(card.photos):
            await bot.send_message(
                draft.chat.id,
                "Boshqa mos foto yo'q. O'zingizning rasmingizni yuborishingiz mumkin.",
            )
            return None
        return await self._show_card(bot, draft.chat.id, source_id, body, card, start)

    def _replace(self, old_id: int, new_draft: Message) -> None:
        """A rewritten draft takes the place of the old one in its batch."""
        for drafts in self._batches.values():
            for index, draft in enumerate(drafts):
                if draft.message_id == old_id:
                    drafts[index] = new_draft

    def _remember(self, source_id: int, card: Card) -> None:
        self._plans[source_id] = card
        while len(self._plans) > MAX_CARDS_IN_MEMORY:
            self._plans.pop(next(iter(self._plans)))

    async def _publish(self, bot: Bot, draft: Message, text: str) -> None:
        if not self.channel_id:
            self._handled.discard(draft.message_id)
            await draft.answer(NO_CHANNEL_TEXT)
            return
        try:
            post = await _send_post(
                bot,
                self.channel_id,
                text,
                draft.entities or draft.caption_entities,
                _photo_of(draft),
            )
        except TelegramNetworkError as error:
            # The request may have arrived, so this draft stays locked.
            log.error("No answer from Telegram while publishing: %s", error)
            await self._remove_buttons(draft)
            await draft.answer(
                "Telegramdan javob kelmadi. Post chiqqan bo'lishi mumkin: avval kanalni "
                "tekshiring, chiqmagan bo'lsa /post bilan qaytadan so'rang."
            )
            return
        except TelegramAPIError as error:
            self._handled.discard(draft.message_id)
            log.error("Telegram refused the post to %s: %s", self.channel_id, error)
            await draft.answer(
                f"Kanalga joylab bo'lmadi: {error.message}\n\n"
                f"Bot {self.channel_id} kanalida admin ekanini va post joylash huquqi borligini "
                "tekshiring, keyin tugmani yana bosing."
            )
            return
        log.info("Published post %s to %s", post.message_id, self.channel_id)
        await self._remove_buttons(draft)
        await draft.answer(f"Kanalga joylandi ✅{self._link(post)}")

    def _link(self, post: Message) -> str:
        if not self.channel_id.startswith("@"):
            return ""
        return f"\nhttps://t.me/{self.channel_id[1:]}/{post.message_id}"

    # --- the queue -------------------------------------------------------

    async def _enqueue(self, query: CallbackQuery, draft: Message, text: str) -> None:
        queue = self.queue
        if not queue or not self.channel_id:
            self._handled.discard(draft.message_id)
            await query.answer("Navbat yoki kanal sozlanmagan.", show_alert=True)
            return
        if any(post.key == draft.message_id for post in queue.posts):
            await query.answer("Bu post allaqachon navbatda.")
            return
        post = await self._put_in_queue(queue, draft, text)
        await self._acknowledge(query, "Navbatga qo'yildi")

        slot = next(slot for item, slot in zip(queue.posts, queue.slots()) if item is post)
        note = f"🕒 Navbatga qo'yildi: {describe_slot(slot, queue.now().date())}."
        if post.expired(slot.date()):
            note += (
                f"\n⚠️ Matnda {post.deadline} sanasi bor, navbati esa undan keyin keladi. "
                "Shoshilinch bo'lsa, navbatdan olib, hozir joylang."
            )
        if not queue.persistent:
            note += (
                "\n⚠️ Doimiy xotira (Volume) ulanmagan: bot yangilansa yoki qayta ishga tushsa, "
                "navbat o'chib ketadi."
            )
        await draft.answer(note + "\nNavbatni ko'rish: /navbat")

    async def _put_in_queue(self, queue: PostQueue, draft: Message, text: str) -> QueuedPost:
        entities = draft.entities or draft.caption_entities or []
        post = QueuedPost(
            key=draft.message_id,
            text=text,
            entities=[entity.model_dump(mode="json", exclude_none=True) for entity in entities],
            photo=_photo_of(draft),
        )
        queue.add(post)
        button = InlineKeyboardButton(text="↩️ Navbatdan olish", callback_data=UNQUEUE)
        await self._set_buttons(draft, InlineKeyboardMarkup(inline_keyboard=[[button]]))
        return post

    async def _queue_all(self, query: CallbackQuery, summary: Message) -> None:
        """Queues every draft of a batch that was not published, cancelled or queued yet."""
        queue = self.queue
        drafts = self._batches.get(summary.message_id)
        if drafts is None:
            await query.answer(
                "Bu ro'yxat eskirgan (bot qayta ishga tushgan bo'lishi mumkin). "
                "Postlarni bittadan «Navbatga» tugmasi bilan qo'ying.",
                show_alert=True,
            )
            await self._remove_buttons(summary)
            return
        if not queue or not self.channel_id:
            await query.answer("Navbat yoki kanal sozlanmagan.", show_alert=True)
            return
        del self._batches[summary.message_id]
        waiting = [draft for draft in drafts if draft.message_id not in self._handled]
        await self._remove_buttons(summary)
        if not waiting:
            await self._acknowledge(query, "Navbatga qo'yadigan post qolmadi")
            return
        await self._acknowledge(query, "Navbatga qo'yilyapti")
        today = queue.now().date()
        # The earliest date first; posts without a date after them, in their order.
        waiting.sort(key=lambda d: find_deadline(d.text or d.caption or "", today) or "9999")
        added = []
        for draft in waiting:
            self._handled.add(draft.message_id)
            added.append(await self._put_in_queue(queue, draft, draft.text or draft.caption or ""))
        lines, late = [], 0
        for post, slot in zip(queue.posts, queue.slots()):
            if any(post is item for item in added):
                expired = post.expired(slot.date())
                late += expired
                mark = " ⚠️" if expired else ""
                lines.append(f"• {describe_slot(slot, today)}: {post.title}{mark}")
        note = ""
        if late:
            note += (
                f"\n\n⚠️ {late} ta postdagi sana navbati kelguncha o'tib ketadi. Ular chiqmaydi, "
                "sizga qaytariladi. Shoshilinch bo'lsa, navbatdan olib, hozir joylang."
            )
        if not queue.persistent:
            note += (
                "\n\n⚠️ Doimiy xotira (Volume) ulanmagan: bot yangilansa yoki qayta ishga tushsa, "
                "navbat o'chib ketadi."
            )
        await summary.answer(
            f"🕒 {len(added)} ta post navbatga qo'yildi:\n\n" + "\n".join(lines) + note
            + "\n\nNavbatni ko'rish: /navbat"
        )

    async def _unqueue(self, query: CallbackQuery, draft: Message) -> None:
        post = self.queue.remove(draft.message_id) if self.queue else None
        if not post:
            await query.answer("Bu post navbatda yo'q: chiqqan yoki o'chirilgan.", show_alert=True)
            await self._remove_buttons(draft)
            return
        self._handled.discard(draft.message_id)
        await self._acknowledge(query, "Navbatdan olindi")
        await self._set_buttons(draft, _keyboard(self.channel_id, None, True))

    def queue_text(self) -> str:
        queue = self.queue
        if not queue:
            return "Navbat sozlanmagan."
        times = ", ".join(f"{moment:%H:%M}" for moment in queue.times)
        if not queue.posts:
            return f"Navbat bo'sh. Postlar har kuni {times} da chiqadi."
        today = queue.now().date()
        lines = [
            f"{number}. {describe_slot(slot, today)}: {post.title}"
            for number, (post, slot) in enumerate(zip(queue.posts, queue.slots()), 1)
        ]
        shown = lines[:40] + ([f"… yana {len(lines) - 40} ta"] if len(lines) > 40 else [])
        return (
            f"🕒 Navbatda {len(lines)} ta post (har kuni {times}):\n\n"
            + "\n".join(shown)
            + "\n\nOlib tashlash uchun post tagidagi «Navbatdan olish» tugmasini bosing."
        )

    async def publish_queued(self, bot: Bot, owner_id: int, post: QueuedPost) -> None:
        """Publishes a post that the owner put in the queue, and reports the result."""
        assert self.queue is not None
        entities = [MessageEntity.model_validate(entity) for entity in post.entities]
        if post.expired(self.queue.now().date()):
            await bot.send_message(
                owner_id,
                f"⚠️ Navbatdagi post chiqarilmadi: matnidagi sana ({post.deadline}) o'tib ketgan. "
                "Baribir kerak bo'lsa, pastdagi tugma bilan joylang.",
            )
            keyboard = _keyboard(self.channel_id, None)
            await _send_post(
                bot, owner_id, post.text, entities, post.photo, reply_markup=keyboard
            )
            return
        try:
            message = await _send_post(bot, self.channel_id, post.text, entities, post.photo)
        except TelegramNetworkError as error:
            # The request may have arrived, so it is not repeated.
            log.error("No answer from Telegram while publishing from the queue: %s", error)
            await bot.send_message(
                owner_id,
                f"⚠️ Navbatdagi post uchun Telegramdan javob kelmadi: {post.title}\n"
                "U chiqqan bo'lishi mumkin, kanalni tekshiring.",
            )
            return
        except TelegramAPIError as error:
            log.error("Telegram refused a post from the queue: %s", error)
            self.queue.put_back(post)
            await bot.send_message(
                owner_id,
                f"⚠️ Navbatdagi post chiqmadi: {post.title}\n{error.message}\n\n"
                "Botning kanaldagi huquqini tekshiring. Keyingi vaqtda yana urinib ko'raman.",
            )
            return
        log.info("Published post %s from the queue", message.message_id)
        left = len(self.queue.posts)
        await bot.send_message(
            owner_id,
            f"✅ Navbatdagi post chiqdi.{self._link(message)}\n"
            + (f"Navbatda yana {left} ta." if left else "Navbat tugadi, yangi post qo'shing."),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    @staticmethod
    async def _acknowledge(query: CallbackQuery, text: Optional[str] = None) -> None:
        """Stops the button's spinner. It expires quickly, and that must not block the action."""
        try:
            await query.answer(text)
        except TelegramAPIError as error:
            log.warning("Cannot answer a button press: %s", error)

    async def _remove_buttons(self, draft: Message) -> None:
        await self._set_buttons(draft, None)

    @staticmethod
    async def _set_buttons(draft: Message, keyboard: Optional[InlineKeyboardMarkup]) -> None:
        try:
            await draft.edit_reply_markup(reply_markup=keyboard)
        except TelegramAPIError as error:
            log.warning("Cannot change the buttons of a draft: %s", error)
