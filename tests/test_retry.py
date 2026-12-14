from __future__ import annotations

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from assistant import retry

METHOD = SendMessage(chat_id=1, text="x")
NO_CONNECTION = TelegramNetworkError(
    method=METHOD, message="HTTP Client says - ClientConnectorError: Connection reset by peer"
)
TIMEOUT = TelegramNetworkError(method=METHOD, message="Request timeout error")
FLOOD = TelegramRetryAfter(method=METHOD, message="Too Many Requests", retry_after=0)


async def run(monkeypatch, *results):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(retry.asyncio, "sleep", sleep)
    queue = list(results)

    async def make_request(bot, method):
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    return await retry.RetryRequests()(make_request, None, METHOD), waits


async def test_retries_when_nothing_was_delivered(monkeypatch):
    result, waits = await run(monkeypatch, NO_CONNECTION, FLOOD, "sent")
    assert (result, waits) == ("sent", [1, 1])


async def test_a_timeout_is_not_repeated(monkeypatch):
    with pytest.raises(TelegramNetworkError):
        await run(monkeypatch, TIMEOUT, "sent twice")


async def test_gives_up(monkeypatch):
    with pytest.raises(TelegramNetworkError):
        await run(monkeypatch, *[NO_CONNECTION] * 5, "too late")
