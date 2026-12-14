"""Repeats Telegram requests that certainly did not arrive."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import GetUpdates

log = logging.getLogger(__name__)

DELAYS = (1, 3, 8, 15)
MAX_FLOOD_WAIT = 60


class RetryRequests(BaseRequestMiddleware):
    """Retries only when no connection was made or Telegram refused because of its rate limit.

    After any other network error, such as a timeout, the message may have been delivered, and a
    second attempt could publish a post twice.
    """

    async def __call__(self, make_request: Any, bot: Bot, method: Any) -> Any:
        if isinstance(method, GetUpdates):  # the dispatcher has its own retries
            return await make_request(bot, method)
        for delay in DELAYS:
            try:
                return await make_request(bot, method)
            except TelegramNetworkError as error:
                if "ClientConnectorError" not in str(error):
                    raise
                log.warning("No connection to Telegram, trying again in %s s", delay)
            except TelegramRetryAfter as error:
                if error.retry_after > MAX_FLOOD_WAIT:
                    raise
                delay = error.retry_after + 1
                log.warning("Telegram asks to wait %s s", delay)
            await asyncio.sleep(delay)
        return await make_request(bot, method)
