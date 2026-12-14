"""Routes Telegram updates to the Assistant."""
from __future__ import annotations

from typing import Optional

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BusinessConnection, CallbackQuery, Message

from .card import CardMaker
from .channel import ChannelPoster
from .inbox import Inbox
from .service import Assistant

ALLOWED_UPDATES = ["message", "business_connection", "business_message", "callback_query"]

STRANGER_START_TEXT = (
    "Salom! Bu shaxsiy yordamchi bot va u faqat egasi uchun ishlaydi. "
    "Bu yerda suhbatlashib bo'lmaydi, iltimos, egasining o'ziga to'g'ridan-to'g'ri yozing."
)


def build_router(
    assistant: Assistant, cards: Optional[CardMaker] = None, burst_seconds: float = 0
) -> Router:
    router = Router(name="assistant")
    private = F.chat.type == "private"
    owner = F.from_user.id == assistant.settings.owner_id
    poster = ChannelPoster(assistant.settings.channel_id, assistant.generator, cards)
    inbox = Inbox(poster, assistant.generator, assistant.settings.owner_id, burst_seconds)

    @router.business_connection()
    async def business_connection(connection: BusinessConnection) -> None:
        await assistant.on_business_connection(connection)

    @router.business_message()
    async def business_message(message: Message, bot: Bot) -> None:
        await assistant.on_business_message(bot, message)

    @router.message(CommandStart(), private, owner)
    async def owner_start(message: Message) -> None:
        await message.answer(assistant.start_text())

    @router.message(CommandStart(), private)
    async def stranger_start(message: Message) -> None:
        await message.answer(STRANGER_START_TEXT)

    @router.message(Command("pause"), private, owner)
    async def pause(message: Message) -> None:
        assistant.pause()
        await message.answer("Paused. Use /resume to continue.")

    @router.message(Command("resume"), private, owner)
    async def resume(message: Message) -> None:
        assistant.resume()
        await message.answer("Resumed.\n\n" + assistant.status_text())

    @router.message(Command("status"), private, owner)
    async def status(message: Message) -> None:
        await message.answer(assistant.status_text())

    @router.callback_query(F.data.startswith("post:"), owner)
    async def post_button(query: CallbackQuery, bot: Bot) -> None:
        await poster.on_button(bot, query)

    @router.callback_query(F.data.startswith("inbox:"), owner)
    async def inbox_button(query: CallbackQuery, bot: Bot) -> None:
        await inbox.on_button(bot, query)

    # Last, so that the commands above win. Other people's messages are silently dropped.
    @router.message(private, owner)
    async def owner_message(message: Message, bot: Bot) -> None:
        await inbox.on_message(bot, message)

    return router
