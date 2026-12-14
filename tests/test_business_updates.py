from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest
from aiogram.methods import GetBusinessConnection, SendMessage

from assistant.claude_cli import ClaudeAuthError, ClaudeError, ClaudeLimitError, ClaudeTimeout
from assistant.service import Outcome

from .conftest import FRIEND, NOW, OWNER

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


def history(harness, key=f"conn:{FRIEND}"):
    return [(item["role"], item["text"]) for item in harness.assistant.history.get(key)]


# --- preview mode -----------------------------------------------------------


async def test_preview_shows_the_reply_and_sends_nothing(make_harness):
    h = make_harness("Yaxshi, o'zing-chi?")
    await h.connect()
    await h.business_message("Salom, qalesan?")

    assert h.last == Outcome.PREVIEWED
    preview = h.previews[0]
    assert (preview.reply, preview.incoming, preview.language) == (
        "Yaxshi, o'zing-chi?",
        "Salom, qalesan?",
        "uz",
    )
    assert h.session.requests == []  # a known connection needs no Telegram request at all
    record = json.loads(h.assistant.previews_path.read_text(encoding="utf-8"))
    assert record["reply"] == "Yaxshi, o'zing-chi?"
    assert history(h) == [("other", "Salom, qalesan?")]


@posix_only
async def test_data_files_are_private(make_harness):
    h = make_harness()
    await h.connect()
    await h.business_message()
    data = h.settings.data_dir
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    for name in ("previews.jsonl", "history.json", "seen.json"):
        assert stat.S_IMODE((data / name).stat().st_mode) == 0o600


async def test_profile_is_used_without_comments(make_harness):
    h = make_harness()
    await h.connect()
    await h.business_message()
    system_prompt = h.generator.calls[0][0]
    assert "SECRET-PROFILE-FACT" in system_prompt
    assert "hidden note" not in system_prompt


async def test_unknown_connection_is_looked_up_once(make_harness):
    h = make_harness()
    h.set_connection()
    await h.business_message()
    await h.business_message()
    assert h.outcomes == [Outcome.PREVIEWED] * 2
    assert [type(request) for request in h.session.requests] == [GetBusinessConnection]


async def test_failed_lookup(make_harness):
    h = make_harness()
    await h.business_message()
    assert h.last == Outcome.NO_CONNECTION
    assert h.generator.calls == []


# --- who and what is ignored ------------------------------------------------


async def test_foreign_and_disabled_connections(make_harness):
    h = make_harness()
    await h.connect("foreign", user_id=555)
    await h.connect("off", enabled=False)
    await h.business_message(connection_id="foreign")
    await h.business_message(connection_id="off")
    assert h.outcomes == [Outcome.FOREIGN_CONNECTION, Outcome.CONNECTION_DISABLED]
    assert h.generator.calls == []
    assert h.session.requests == []


async def test_any_chat_gets_a_reply(make_harness):
    h = make_harness()
    await h.connect()
    for chat_id in (1, 22, 333_333_333):
        await h.business_message(chat_id=chat_id, from_id=chat_id)
    assert h.outcomes == [Outcome.PREVIEWED] * 3


async def test_owner_message_starts_takeover(make_harness):
    h = make_harness()
    await h.connect()
    await h.business_message("o'zim yozaman", from_id=OWNER)
    await h.business_message("Qachon?")
    assert h.outcomes == [Outcome.OWNER_MESSAGE, Outcome.OWNER_ACTIVE]
    assert h.generator.calls == []
    assert history(h) == [("owner", "o'zim yozaman"), ("other", "Qachon?")]

    await h.business_message(chat_id=3000, from_id=3000)  # other chats are not affected
    assert h.last == Outcome.PREVIEWED

    h.clock.advance(minutes=15.1)
    await h.business_message("Qachon?")
    assert h.last == Outcome.PREVIEWED
    assert "[You]: o'zim yozaman" in h.generator.calls[-1][1]


async def test_takeover_can_be_disabled(make_harness):
    h = make_harness(OWNER_TAKEOVER_MINUTES="0")
    await h.connect()
    await h.business_message("men", from_id=OWNER)
    await h.business_message()
    assert h.last == Outcome.PREVIEWED


async def test_bot_messages_are_ignored(make_harness):
    h = make_harness()
    await h.connect()
    await h.business_message(from_id=OWNER, via_business_bot=True)
    await h.business_message(is_bot=True)
    assert h.outcomes == [Outcome.IGNORED_BOT] * 2
    assert h.generator.calls == []
    await h.business_message()  # the bot's own message must not start a takeover
    assert h.last == Outcome.PREVIEWED


async def test_duplicates_parallel_sequential_and_after_restart(make_harness):
    h = make_harness()
    h.set_connection()
    await asyncio.gather(*(h.business_message(message_id=500) for _ in range(5)))
    await h.business_message(message_id=500)
    assert sorted(o.value for o in h.outcomes) == ["duplicate"] * 5 + ["previewed"]
    h.restart()
    await h.business_message(message_id=500)
    assert h.last == Outcome.DUPLICATE
    assert len(h.generator.calls) == 1


async def test_service_messages_and_media(make_harness):
    h = make_harness()
    await h.connect()
    await h.business_message(None, delete_chat_photo=True)
    assert h.last == Outcome.UNSUPPORTED

    file = {"file_id": "f", "file_unique_id": "u"}
    sticker = {
        **file,
        "type": "regular",
        "width": 1,
        "height": 1,
        "is_animated": False,
        "is_video": False,
        "emoji": "😀",
    }
    await h.business_message(None, sticker=sticker)
    await h.business_message(None, voice={**file, "duration": 3})
    photo = [{**file, "width": 1, "height": 1}]
    await h.business_message(None, photo=photo, caption="Смотри")
    assert [text for _, text in history(h)] == [
        "[sticker] 😀",
        "[voice message]",
        "[photo] Смотри",
    ]


# --- history and language ---------------------------------------------------


async def test_history_is_separate_per_connection_and_chat(make_harness):
    h = make_harness()
    await h.connect("conn")
    await h.connect("conn2")
    await h.business_message("alpha text")
    await h.business_message("beta text", chat_id=3000, from_id=3000)
    await h.business_message("gamma text", connection_id="conn2")
    prompts = [call[1] for call in h.generator.calls]
    for index, word in enumerate(("alpha", "beta", "gamma")):
        assert word in prompts[index]
        assert not any(w in prompts[index] for w in {"alpha", "beta", "gamma"} - {word})


async def test_history_limit(make_harness):
    h = make_harness(HISTORY_LIMIT="2")
    await h.connect()
    for text in ("one", "two", "three"):
        await h.business_message(text)
    assert [text for _, text in history(h)] == ["two", "three"]


@pytest.mark.parametrize(
    "text, language",
    [("Привет, как дела?", "Russian"), ("Are you free?", "English"), ("Nima gap?", "Uzbek")],
)
async def test_language_hint(make_harness, text, language):
    h = make_harness()
    await h.connect()
    await h.business_message(text)
    await h.business_message("👍")  # no letters: the last language of the chat is used
    for _, prompt in h.generator.calls:
        assert f"Their latest message is in {language}." in prompt


@pytest.mark.parametrize("reply", ["[SKIP]", " [SKIP]\n", "", "[SKIP] no reply needed"])
async def test_skip_is_never_shown(make_harness, reply):
    h = make_harness(reply, AUTO_SEND="true")
    await h.connect()
    await h.business_message("ok")
    assert h.last == Outcome.SKIPPED
    assert h.previews == [] and h.session.requests == []


# --- auto-send --------------------------------------------------------------


async def test_auto_send_checks_the_connection_then_sends(make_harness):
    h = make_harness("Yaxshi!", AUTO_SEND="true")
    await h.connect()
    await h.business_message()
    assert h.last == Outcome.SENT
    check, send = h.session.requests
    assert isinstance(check, GetBusinessConnection)
    assert isinstance(send, SendMessage)
    assert (send.chat_id, send.text, send.business_connection_id) == (FRIEND, "Yaxshi!", "conn")
    assert history(h)[-1] == ("owner", "Yaxshi!")


async def test_long_reply_is_split(make_harness):
    reply = "a" * 4000 + "b" * 4000 + "c" * 10
    h = make_harness(reply, AUTO_SEND="true")
    await h.connect()
    await h.business_message()
    assert [len(message.text) for message in h.session.sent] == [4000, 4000, 10]
    assert "".join(message.text for message in h.session.sent) == reply


@pytest.mark.parametrize(
    "change", [{"can_reply": False}, {"enabled": False}, {"user_id": 555}]
)
async def test_auto_send_respects_fresh_permissions(make_harness, change):
    h = make_harness(AUTO_SEND="true")
    await h.connect()
    h.set_connection(**change)  # Telegram's answer changed, the cache is stale
    await h.business_message()
    assert h.last == Outcome.PERMISSION_DENIED
    assert h.session.sent == []
    assert "not sent" in h.previews[0].note


async def test_auto_send_stops_when_the_connection_cannot_be_verified(make_harness):
    h = make_harness(AUTO_SEND="true")
    await h.connect()
    h.session.connections.clear()
    await h.business_message()
    assert h.last == Outcome.PERMISSION_DENIED
    assert h.session.sent == []


async def test_auto_send_stops_when_the_owner_writes_meanwhile(make_harness):
    h = make_harness(AUTO_SEND="true")
    await h.connect()
    h.generator.hook = lambda: h.business_message("men shu yerdaman", from_id=OWNER)
    await h.business_message()
    assert h.outcomes == [Outcome.OWNER_MESSAGE, Outcome.OWNER_ACTIVE]
    assert h.session.sent == []
    assert "owner_active" in h.previews[0].note


async def test_auto_send_stops_when_paused_meanwhile(make_harness):
    h = make_harness(AUTO_SEND="true")
    await h.connect()

    async def pause():
        h.assistant.pause()

    h.generator.hook = pause
    await h.business_message()
    assert h.last == Outcome.PAUSED
    assert h.session.sent == []


# --- commands ---------------------------------------------------------------


async def test_pause_and_resume(make_harness):
    h = make_harness()
    await h.connect()
    await h.direct_message("/pause")
    h.restart()
    h.set_connection()
    await h.business_message()
    assert h.last == Outcome.PAUSED
    await h.direct_message("/status")
    assert "paused" in h.session.sent[-1].text
    await h.direct_message("/resume")
    await h.business_message()
    assert h.last == Outcome.PREVIEWED


async def test_strangers_cannot_control_the_bot(make_harness):
    h = make_harness()
    for text in ("/pause", "/resume", "/status", "hello"):
        await h.direct_message(text, from_id=FRIEND)
    assert h.session.requests == []
    assert not h.assistant.state.paused
    assert h.generator.calls == []


async def test_start_for_the_owner(make_harness):
    h = make_harness()
    h.assistant.bot_username = "my_helper_bot"
    await h.direct_message("/start")
    text = h.session.sent[0].text
    for part in ("PREVIEW", "ishlayapti", "Chatbots", "@my_helper_bot", "/pause", "/resume",
                 "/status", "15 daqiqa", "AUTO_SEND=true", "profile.md"):
        assert part in text


async def test_start_shows_auto_send_and_pause(make_harness):
    h = make_harness(AUTO_SEND="true")
    h.assistant.pause()
    await h.direct_message("/start")
    text = h.session.sent[0].text
    assert "AUTO-SEND" in text and "pauzada" in text
    assert "PREVIEW" not in text and "AUTO_SEND=true" not in text


async def test_start_for_a_stranger(make_harness):
    h = make_harness()
    await h.direct_message("/start", from_id=FRIEND)
    (message,) = h.session.sent
    assert "shaxsiy yordamchi bot" in message.text
    for secret in ("SECRET-PROFILE-FACT", str(OWNER), "/pause", "PREVIEW"):
        assert secret not in message.text
    assert h.generator.calls == []


# --- failures ---------------------------------------------------------------


async def test_limit_waits_for_the_reset_time(make_harness):
    h = make_harness(ClaudeLimitError("limit", resets_at=NOW + 3600))
    await h.connect()
    await h.business_message()
    assert h.last == Outcome.LIMITED
    h.restart()
    h.set_connection()
    h.clock.advance(minutes=59)
    await h.business_message()
    assert h.last == Outcome.LIMITED
    assert len(h.generator.calls) == 1
    h.clock.advance(minutes=2)
    await h.business_message()
    assert h.last == Outcome.PREVIEWED
    assert h.session.sent == []  # no notice in preview mode


@pytest.mark.parametrize("resets_at", [None, NOW - 10])
async def test_limit_without_a_usable_reset_time_uses_the_cooldown(make_harness, resets_at):
    h = make_harness(ClaudeLimitError("limit", resets_at=resets_at))
    await h.connect()
    await h.business_message()
    h.clock.advance(minutes=29)
    await h.business_message()
    assert h.outcomes == [Outcome.LIMITED] * 2
    h.clock.advance(minutes=2)
    await h.business_message()
    assert h.last == Outcome.PREVIEWED


async def test_limit_notifies_the_owner_and_resume_clears_it(make_harness):
    h = make_harness(ClaudeLimitError("limit", resets_at=NOW + 3600), AUTO_SEND="true")
    await h.connect()
    await h.business_message()
    await h.business_message()
    (notice,) = h.session.sent
    assert notice.chat_id == OWNER and notice.business_connection_id is None
    assert "usage limit reached" in notice.text
    await h.direct_message("/resume")
    await h.business_message()
    assert h.last == Outcome.SENT


@pytest.mark.parametrize(
    "error", [ClaudeTimeout("too slow"), ClaudeAuthError("login"), ClaudeError("boom")]
)
async def test_errors_never_reach_the_chat(make_harness, error):
    h = make_harness(error, error, error, AUTO_SEND="true")
    await h.connect()
    await h.business_message()
    await h.business_message()
    assert h.outcomes == [Outcome.ERROR] * 2
    assert [message.chat_id for message in h.session.sent] == [OWNER]  # one notice, not two
    h.clock.advance(minutes=11)
    await h.business_message()
    assert [message.chat_id for message in h.session.sent] == [OWNER, OWNER]


async def test_errors_are_only_logged_in_preview_mode(make_harness):
    h = make_harness(ClaudeError("boom"))
    await h.connect()
    await h.business_message()
    assert h.last == Outcome.ERROR
    assert h.session.requests == []
