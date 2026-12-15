from __future__ import annotations

import asyncio

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import EditMessageReplyMarkup, SendPhoto

from assistant.channel import (
    CANCEL,
    FOOTER_TEXT,
    NO_CHANNEL_TEXT,
    PHOTO_ONLY_TEXT,
    PUBLISH,
    REWRITE,
    USAGE_TEXT,
    topic_of,
)
from assistant.claude_cli import ClaudeError
from assistant.config import ConfigError
from assistant.handlers import ALLOWED_UPDATES

from .conftest import FRIEND, NOW, OWNER

CHANNEL = "@test_channel"
PHOTO = [
    {"file_id": name, "file_unique_id": name, "width": size, "height": size}
    for name, size in (("small", 90), ("large", 1280))
]


async def press(h, data, *, text="Post matni", from_id=OWNER, message_id=50, photo=False, **extra):
    chat = {"id": OWNER, "type": "private", "first_name": "X"}
    await h.feed(
        callback_query={
            "id": "1",
            "from": {"id": from_id, "is_bot": False, "first_name": "X"},
            "chat_instance": "1",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": NOW,
                "chat": chat,
                **({"photo": PHOTO, "caption": text} if photo else {"text": text}),
                **extra,
                "reply_to_message": {
                    "message_id": 49,
                    "date": NOW,
                    "chat": chat,
                    **(
                        {"photo": PHOTO, "caption": "/post Germaniya"}
                        if photo
                        else {"text": "/post Germaniya"}
                    ),
                },
            },
        }
    )


def published(h):
    return [m.text for m in h.session.sent if m.chat_id == CHANNEL]


def buttons_removed(h):
    return any(isinstance(r, EditMessageReplyMarkup) for r in h.session.requests)


def test_button_presses_are_requested_from_telegram():
    assert "callback_query" in ALLOWED_UPDATES


def test_topic_of():
    assert topic_of("/post Bir\nikki") == "Bir\nikki"
    assert topic_of("/post@some_bot Bir") == "Bir"
    assert topic_of("Bir ikki") == "Bir ikki"
    assert topic_of("/post") == topic_of("/boshqa Bir") == topic_of(None) == ""


async def test_draft_is_shown_only_to_the_owner(make_harness):
    h = make_harness("Tayyor post", CHANNEL_ID=CHANNEL, AUTO_SEND="true")
    await h.direct_message("/post Germaniyada o'qish")
    draft = h.session.sent[-1]
    assert (draft.chat_id, draft.text) == (OWNER, "Tayyor post" + FOOTER_TEXT)
    data = [b.callback_data for row in draft.reply_markup.inline_keyboard for b in row]
    assert data == [PUBLISH, REWRITE, CANCEL]
    assert all(m.chat_id == OWNER for m in h.session.sent)  # asks first, publishes nothing
    assert "joylaymi?" in h.session.sent[-2].text
    system, user = h.generator.calls[0]
    assert "Germaniyada o'qish" in user
    assert "SECRET-PROFILE-FACT" not in system + user


async def test_usage_and_missing_channel(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    await h.direct_message("/post")
    assert h.session.sent[-1].text == USAGE_TEXT
    h = make_harness()
    await h.direct_message("/post mavzu")
    assert h.session.sent[-1].text == NO_CHANNEL_TEXT
    assert h.generator.calls == []


async def test_publish_sends_the_shown_text_once(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    await asyncio.gather(press(h, PUBLISH), press(h, PUBLISH))
    await press(h, PUBLISH)
    assert published(h) == ["Post matni"]
    assert buttons_removed(h)
    assert "https://t.me/test_channel/" in h.session.sent[-1].text


async def test_strangers_can_neither_draft_nor_publish(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    await h.direct_message("/post mavzu", from_id=FRIEND)
    await press(h, PUBLISH, from_id=FRIEND)
    assert h.session.requests == []
    assert h.generator.calls == []


async def test_cancel(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    await press(h, CANCEL)
    await press(h, PUBLISH)
    assert published(h) == []
    assert buttons_removed(h)


async def test_rewrite(make_harness):
    h = make_harness("Boshqa variant", CHANNEL_ID=CHANNEL)
    await press(h, REWRITE)
    assert h.session.sent[-1].text == "Boshqa variant" + FOOTER_TEXT
    assert "Germaniya" in h.generator.calls[0][1] and "Post matni" in h.generator.calls[0][1]
    assert published(h) == []


async def test_refused_post_can_be_retried(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    h.session.fail = TelegramBadRequest
    await press(h, PUBLISH)
    assert "joylab bo'lmadi" in h.session.sent[-1].text
    assert not buttons_removed(h)
    h.session.fail = None
    await press(h, PUBLISH)
    assert published(h) == ["Post matni"] * 2  # one refused, one accepted


async def test_unclear_network_failure_is_not_retried(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    h.session.fail = TelegramNetworkError
    await press(h, PUBLISH)
    await press(h, PUBLISH)
    assert len(published(h)) == 1
    assert buttons_removed(h)


@pytest.mark.parametrize("result", [ClaudeError("boom"), "🎓" * 2049])
async def test_failed_draft_has_no_buttons(make_harness, result):
    h = make_harness(result, result, CHANNEL_ID=CHANNEL)
    await h.direct_message("/post mavzu")
    assert h.session.sent[-1].reply_markup is None


@pytest.mark.parametrize("value", ["worlduz", "https://t.me/worlduz", "12345", "@a b"])
def test_invalid_channel_id(make_harness, value):
    with pytest.raises(ConfigError, match="CHANNEL_ID"):
        make_harness(CHANNEL_ID=value)


# --- photos -----------------------------------------------------------------


async def send_with_caption(h, caption="/post Germaniya", **media):
    user = {"id": OWNER, "is_bot": False, "first_name": "X"}
    await h.feed(
        message={
            "message_id": 49,
            "date": NOW,
            "chat": {"id": OWNER, "type": "private", "first_name": "X"},
            "from": user,
            "caption": caption,
            **media,
        }
    )


def photos(h):
    return [r for r in h.session.requests if isinstance(r, SendPhoto)]


async def test_photo_draft(make_harness):
    h = make_harness("Qisqa matn", CHANNEL_ID=CHANNEL)
    await send_with_caption(h, photo=PHOTO)
    [draft] = photos(h)
    assert (draft.chat_id, draft.photo, draft.caption) == (OWNER, "large", "Qisqa matn" + FOOTER_TEXT)
    assert draft.reply_markup.inline_keyboard
    assert "never more than 750" in h.generator.calls[0][0]


async def test_photo_publish_once(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    await press(h, PUBLISH, photo=True)
    await press(h, PUBLISH, photo=True)
    [post] = photos(h)
    assert (post.chat_id, post.photo, post.caption) == (CHANNEL, "large", "Post matni")
    assert published(h) == []


async def test_photo_rewrite_keeps_the_photo(make_harness):
    h = make_harness("Yangi", CHANNEL_ID=CHANNEL)
    await press(h, REWRITE, photo=True)
    [draft] = photos(h)
    assert (draft.chat_id, draft.photo, draft.caption) == (OWNER, "large", "Yangi" + FOOTER_TEXT)


async def test_long_caption_is_shortened_once(make_harness):
    h = make_harness("a" * 1000, "qisqa", CHANNEL_ID=CHANNEL)
    await send_with_caption(h, photo=PHOTO)
    assert photos(h)[0].caption == "qisqa" + FOOTER_TEXT
    h = make_harness("a" * 1000, "a" * 1000, CHANNEL_ID=CHANNEL)
    await send_with_caption(h, photo=PHOTO)
    assert photos(h) == []
    assert len(h.generator.calls) == 2


@pytest.mark.parametrize(
    "media",
    [
        {"photo": PHOTO, "media_group_id": "1"},
        {"document": {"file_id": "d", "file_unique_id": "d"}},
    ],
)
async def test_albums_and_files_are_refused(make_harness, media):
    h = make_harness(CHANNEL_ID=CHANNEL)
    await send_with_caption(h, **media)
    assert h.session.sent[-1].text == PHOTO_ONLY_TEXT
    assert h.generator.calls == []


async def test_footer_links_survive_publishing(make_harness):
    h = make_harness("🎓 Post", CHANNEL_ID=CHANNEL)
    await h.direct_message("/post mavzu")
    draft = h.session.sent[-1]
    raw = draft.text.encode("utf-16-le")
    links = {
        raw[e.offset * 2 : (e.offset + e.length) * 2].decode("utf-16-le"): e.url
        for e in draft.entities
    }
    assert list(links) == ["World.uz", "Telegram", "Instagram", "Youtube"]
    assert links["Telegram"] == "https://t.me/worlduz"

    entities = [e.model_dump(exclude_none=True) for e in draft.entities]
    await press(h, PUBLISH, text=draft.text, entities=entities)
    post = next(m for m in h.session.sent if m.chat_id == CHANNEL)
    assert (post.text, [e.url for e in post.entities]) == (draft.text, list(links.values()))


async def test_bold_and_quotes_reach_the_channel(make_harness):
    h = make_harness("<b>🎓 Post</b>\n<blockquote><b>Narxi:</b> $1500</blockquote>", CHANNEL_ID=CHANNEL)
    await h.direct_message("/post mavzu")
    draft = h.session.sent[-1]
    assert draft.text == "🎓 Post\nNarxi: $1500" + FOOTER_TEXT
    assert [e.type for e in draft.entities][:3] == ["bold", "blockquote", "bold"]

    entities = [e.model_dump(exclude_none=True) for e in draft.entities]
    await press(h, PUBLISH, text=draft.text, entities=entities)
    post = next(m for m in h.session.sent if m.chat_id == CHANNEL)
    assert [e.type for e in post.entities] == [e.type for e in draft.entities]


async def test_the_command_is_optional(make_harness):
    h = make_harness("Matnli", "Rasmli", CHANNEL_ID=CHANNEL)
    await h.direct_message("Koreya, IELTS 5.5")
    assert h.session.sent[-1].text == "Matnli" + FOOTER_TEXT
    await send_with_caption(h, "Koreya, IELTS 5.5", photo=PHOTO)
    assert photos(h)[0].caption == "Rasmli" + FOOTER_TEXT
    assert published(h) == []


async def test_photo_without_a_caption_gets_a_hint(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    await send_with_caption(h, None, photo=PHOTO)
    assert h.session.sent[-1].text == USAGE_TEXT
    count = len(h.session.sent)
    await send_with_caption(h, None, photo=PHOTO, media_group_id="1")
    assert len(h.session.sent) == count
    assert h.generator.calls == []


async def test_plain_messages_of_strangers_are_ignored(make_harness):
    h = make_harness(CHANNEL_ID=CHANNEL)
    await h.direct_message("Koreya", from_id=FRIEND)
    assert h.session.requests == []
    assert h.generator.calls == []
