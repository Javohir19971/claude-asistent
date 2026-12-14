from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetBusinessConnection, SendMessage, SendPhoto
from aiogram.types import BusinessConnection, Message, Update

from assistant.config import load_settings
from assistant.handlers import build_router
from assistant.service import Assistant, Outcome, Preview

OWNER = 1000
FRIEND = 2000
BOT_TOKEN = "123456:TEST-token"
NOW = 1_800_000_000


class RecordingSession(BaseSession):
    """Answers Telegram requests from memory and records them."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: List[Any] = []
        self.connections: Dict[str, BusinessConnection] = {}
        self.fail: Any = None  # exception class for messages to a channel

    async def close(self) -> None:
        pass

    async def make_request(self, bot: Bot, method: Any, timeout: Optional[int] = None) -> Any:
        self.requests.append(method)
        posting = isinstance(method, (SendMessage, SendPhoto))
        if self.fail and posting and isinstance(method.chat_id, str):
            raise self.fail(method=method, message="refused")
        if isinstance(method, GetBusinessConnection):
            connection = self.connections.get(method.business_connection_id)
            if connection is None:
                raise TelegramBadRequest(method=method, message="connection not found")
            return connection
        if posting:
            return Message.model_validate(
                {
                    "message_id": 900_000 + len(self.requests),
                    "date": NOW,
                    "chat": (
                        {"id": -1001, "type": "channel"}
                        if isinstance(method.chat_id, str)
                        else {"id": method.chat_id, "type": "private"}
                    ),
                    "text": method.text if isinstance(method, SendMessage) else None,
                },
                context={"bot": bot},
            )
        return True

    async def stream_content(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no downloads expected")
        yield b""  # pragma: no cover

    @property
    def sent(self) -> List[SendMessage]:
        return [request for request in self.requests if isinstance(request, SendMessage)]


class FakeGenerator:
    """Returns the queued replies or raises the queued exceptions; then repeats "ok!"."""

    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls: List[Tuple[str, str]] = []
        self.hook: Optional[Callable[[], Awaitable[None]]] = None

    async def generate(self, system_prompt: str, user_prompt: str) -> str:
        self.calls.append((system_prompt, user_prompt))
        if self.hook:
            hook, self.hook = self.hook, None
            await hook()
        result = self.results.pop(0) if self.results else "ok!"
        if isinstance(result, Exception):
            raise result
        return result


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, *, minutes: float) -> None:
        self.now += minutes * 60


class Harness:
    def __init__(self, tmp_path: Path, *results: Any, **overrides: str) -> None:
        self.profile = tmp_path / "profile.md"
        self.profile.write_text("# Me\nSECRET-PROFILE-FACT <!-- hidden note -->", encoding="utf-8")
        self.settings = load_settings(
            tmp_path / ".env",
            source={},
            overrides={
                "TELEGRAM_BOT_TOKEN": BOT_TOKEN,
                "OWNER_ID": str(OWNER),
                "DATA_DIR": str(tmp_path / "data"),
                "PROFILE_PATH": str(self.profile),
                **overrides,
            },
        )
        self.clock = Clock()
        self.generator = FakeGenerator(*results)
        self.previews: List[Preview] = []
        self.session = RecordingSession()
        self.bot = Bot(BOT_TOKEN, session=self.session)
        self._ids = itertools.count(1)
        self.restart()

    def restart(self) -> None:
        """A new process with the same data directory."""
        self.assistant = Assistant(
            self.settings,
            self.generator,
            clock=self.clock,
            preview_sink=self.previews.append,
        )
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(build_router(self.assistant))

    @property
    def outcomes(self) -> List[Outcome]:
        return list(self.assistant.outcomes)

    @property
    def last(self) -> Outcome:
        return self.assistant.outcomes[-1]

    async def feed(self, **payload: Any) -> None:
        update = Update.model_validate(
            {"update_id": next(self._ids), **payload}, context={"bot": self.bot}
        )
        await self.dispatcher.feed_update(self.bot, update)

    # --- connections ---

    def set_connection(
        self,
        connection_id: str = "conn",
        *,
        user_id: int = OWNER,
        enabled: bool = True,
        can_reply: bool = True,
    ) -> Dict[str, Any]:
        """Change what Telegram answers, without an update."""
        payload = {
            "id": connection_id,
            "user": {"id": user_id, "is_bot": False, "first_name": "Owner"},
            "user_chat_id": user_id,
            "date": NOW,
            "is_enabled": enabled,
            "can_reply": can_reply,
            "rights": {"can_reply": can_reply},
        }
        self.session.connections[connection_id] = BusinessConnection.model_validate(payload)
        return payload

    async def connect(self, connection_id: str = "conn", **kwargs: Any) -> None:
        await self.feed(business_connection=self.set_connection(connection_id, **kwargs))

    # --- messages ---

    async def business_message(
        self,
        text: Optional[str] = "Salom, qalesan?",
        *,
        from_id: int = FRIEND,
        chat_id: int = FRIEND,
        message_id: Optional[int] = None,
        connection_id: str = "conn",
        is_bot: bool = False,
        via_business_bot: bool = False,
        name: str = "Ali",
        **extra: Any,
    ) -> None:
        message: Dict[str, Any] = {
            "message_id": message_id if message_id is not None else next(self._ids),
            "date": NOW,
            "business_connection_id": connection_id,
            "chat": {"id": chat_id, "type": "private", "first_name": "Ali"},
            "from": {"id": from_id, "is_bot": is_bot, "first_name": name},
            **extra,
        }
        if text is not None:
            message["text"] = text
        if via_business_bot:
            message["sender_business_bot"] = {"id": 77, "is_bot": True, "first_name": "Bot"}
        await self.feed(business_message=message)

    async def direct_message(self, text: str, *, from_id: int = OWNER) -> None:
        message: Dict[str, Any] = {
            "message_id": next(self._ids),
            "date": NOW,
            "chat": {"id": from_id, "type": "private", "first_name": "X"},
            "from": {"id": from_id, "is_bot": False, "first_name": "X"},
            "text": text,
        }
        if text.startswith("/"):
            length = len(text.split()[0])
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": length}]
        await self.feed(message=message)


@pytest.fixture
def make_harness(tmp_path: Path) -> Callable[..., Harness]:
    def make(*results: Any, **overrides: str) -> Harness:
        return Harness(tmp_path, *results, **overrides)

    return make
