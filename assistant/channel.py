"""Channel posts: the owner asks, Claude drafts, and only the owner's button publishes.

Nothing is stored here. The draft message holds exactly the text, links and photo that will be
published, and it replies to the owner's /post message, so the buttons keep working after a restart.
"""
from __future__ import annotations

import logging
from typing import Any, List, Optional, Set, Tuple

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError
from aiogram.types import (
    CallbackQuery,
    ChatIdUnion,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MessageEntity,
    ReplyParameters,
)

from .claude_cli import ClaudeError
from .prompts import build_post_system_prompt
from .service import Generator

log = logging.getLogger(__name__)

# Telegram counts UTF-16 units, so an emoji is 2.
MAX_POST_UNITS = 4096
MAX_CAPTION_UNITS = 1024

PUBLISH = "post:publish"
REWRITE = "post:rewrite"
CANCEL = "post:cancel"

# Added by code, never by Claude, so that contacts are always right. (text, link or None)
FOOTER = (
    ("📞 78-888-00-30 | @worlduz_callcenter\n\n", None),
    ("World.uz", "https://world.uz/"),
    (" | ", None),
    ("Telegram", "https://t.me/worlduz"),
    (" | ", None),
    ("Instagram", "https://www.instagram.com/worlduz7"),
    (" | ", None),
    ("YouTube", "https://www.youtube.com/channel/UCn908GdECVV31eePB9CfB2g"),
)
FOOTER_TEXT = "\n\n" + "".join(text for text, _ in FOOTER)

USAGE_TEXT = (
    "Mavzu va aniq ma'lumotlarni ham yozing. Masalan:\n"
    "Daejin University, Koreya, IELTS 5.5, 40% grant, kontrakt $1500\n\n"
    "Rasmli post uchun shu matnni rasm bilan birga, uning izohiga yozing."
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


def _with_footer(body: str) -> Tuple[str, List[MessageEntity]]:
    text, entities = body + "\n\n", []
    for part, url in FOOTER:
        if url:
            entities.append(
                MessageEntity(type="text_link", offset=_units(text), length=_units(part), url=url)
            )
        text += part
    return text, entities


async def _send_post(
    bot: Bot,
    chat_id: ChatIdUnion,
    text: str,
    entities: Optional[List[MessageEntity]],
    photo: Optional[str],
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


def _keyboard(channel: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"✅ Ha, joylash: {channel}", callback_data=PUBLISH)],
            [
                InlineKeyboardButton(text="🔄 Qayta yozish", callback_data=REWRITE),
                InlineKeyboardButton(text="❌ Bekor qilish", callback_data=CANCEL),
            ],
        ]
    )


class ChannelPoster:
    def __init__(self, channel_id: str, generator: Generator) -> None:
        self.channel_id = channel_id
        self.generator = generator
        # Drafts already handled or being handled: a double tap must not publish twice.
        self._handled: Set[int] = set()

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
        await self._draft(bot, message.chat.id, message.message_id, topic, _photo_of(message))

    async def on_button(self, bot: Bot, query: CallbackQuery) -> None:
        draft = query.message
        # Telegram stops sending the content of old messages.
        text = (draft.text or draft.caption) if isinstance(draft, Message) else None
        if not isinstance(draft, Message) or not text:
            await query.answer("Bu qoralama eskirgan. /post bilan yangisini so'rang.")
            return
        if draft.message_id in self._handled:
            await query.answer("Bu tugma allaqachon bosilgan.")
            return
        self._handled.add(draft.message_id)

        if query.data == PUBLISH:
            await self._acknowledge(query)
            await self._publish(bot, draft, text)
        elif query.data == REWRITE:
            source = draft.reply_to_message
            topic = topic_of(source.text or source.caption) if source else ""
            if not source or not topic:
                self._handled.discard(draft.message_id)
                await query.answer("Mavzu topilmadi. /post bilan qaytadan so'rang.")
                return
            await self._acknowledge(query, "Qayta yozyapman…")
            if await self._draft(
                bot, draft.chat.id, source.message_id, topic, _photo_of(draft), text
            ):
                await self._remove_buttons(draft)
            else:
                self._handled.discard(draft.message_id)
        else:
            await self._acknowledge(query, "Bekor qilindi")
            await self._remove_buttons(draft)

    async def _draft(
        self,
        bot: Bot,
        chat_id: int,
        source_id: int,
        topic: str,
        photo: Optional[str] = None,
        previous: str = "",
    ) -> bool:
        limit = (MAX_CAPTION_UNITS if photo else MAX_POST_UNITS) - _units(FOOTER_TEXT)
        system_prompt = build_post_system_prompt(with_photo=bool(photo))
        prompt = f"Write a channel post. The owner's request:\n{topic}"
        if previous:
            prompt += (
                "\n\nThe owner rejected this version. Write a clearly different one:\n"
                + previous.removesuffix(FOOTER_TEXT)
            )
        try:
            post = (await self.generator.generate(system_prompt, prompt)).strip()
            if _units(post) > limit:
                prompt += f"\n\nThis version is too long. Shorten it by half:\n{post}"
                post = (await self.generator.generate(system_prompt, prompt)).strip()
        except ClaudeError as error:
            log.error("Claude could not write a post: %s", error)
            await bot.send_message(chat_id, f"Post yozib bo'lmadi: {error}")
            return False
        if not post or _units(post) > limit:
            await bot.send_message(
                chat_id, "Post bo'sh yoki juda uzun chiqdi. Qisqaroq so'rab ko'ring."
            )
            return False
        await bot.send_message(
            chat_id,
            f"Post tayyor. {self.channel_id} kanaliga joylaymi?\n"
            "Pastdagi «Ha, joylash» tugmasini bosmaguningizcha post chiqmaydi.",
        )
        text, entities = _with_footer(post)
        await _send_post(
            bot,
            chat_id,
            text,
            entities,
            photo,
            reply_markup=_keyboard(self.channel_id),
            reply_parameters=ReplyParameters(
                message_id=source_id, allow_sending_without_reply=True
            ),
        )
        return True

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
        link = ""
        if self.channel_id.startswith("@"):
            link = f"\nhttps://t.me/{self.channel_id[1:]}/{post.message_id}"
        await draft.answer(f"Kanalga joylandi ✅{link}")

    @staticmethod
    async def _acknowledge(query: CallbackQuery, text: Optional[str] = None) -> None:
        """Stops the button's spinner. It expires quickly, and that must not block the action."""
        try:
            await query.answer(text)
        except TelegramAPIError as error:
            log.warning("Cannot answer a button press: %s", error)

    @staticmethod
    async def _remove_buttons(draft: Message) -> None:
        try:
            await draft.edit_reply_markup(reply_markup=None)
        except TelegramAPIError as error:
            log.warning("Cannot remove the buttons of a draft: %s", error)
