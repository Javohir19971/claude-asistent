"""Routes Telegram updates to the Assistant."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BusinessConnection, CallbackQuery, Message

from .channel import ChannelPoster
from .service import Assistant

ALLOWED_UPDATES = ["message", "business_connection", "business_message", "callback_query"]

STRANGER_START_TEXT = (
    "Salom! Bu shaxsiy yordamchi bot va u faqat egasi uchun ishlaydi. "
    "Bu yerda suhbatlashib bo'lmaydi, iltimos, egasining o'ziga to'g'ridan-to'g'ri yozing."
)


def build_router(assistant: Assistant) -> Router:
    router = Router(name="assistant")
    private = F.chat.type == "private"
    owner = F.from_user.id == assistant.settings.owner_id
    poster = ChannelPoster(assistant.settings.channel_id, assistant.generator)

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

    @router.message(Command("post"), private, owner)
    async def post(message: Message, bot: Bot) -> None:
        await poster.on_post_command(bot, message)

    @router.callback_query(F.data.startswith("post:"), owner)
    async def post_button(query: CallbackQuery, bot: Bot) -> None:
        await poster.on_button(bot, query)

    # Every other direct message matches nothing here and is silently dropped.
    return router
