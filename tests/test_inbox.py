from __future__ import annotations

import asyncio
import json

import pytest
from aiogram import Dispatcher
from aiogram.types import Update

from assistant.channel import CANCEL, FOOTER_TEXT, QUEUE_ALL
from assistant.claude_cli import ClaudeError
from assistant.handlers import build_router
from assistant.inbox import ANALYZE, CLEAR, MAKE_ALL, MAKE_POST, Item, _parts, hide_private, parse_topics

from .conftest import FRIEND, NOW, OWNER

CHANNEL = "@test_channel"
TOPICS = json.dumps(
    {"topics": [{"title": "Daejin granti", "facts": "- 40% grant"}, {"title": "Vengriya", "facts": "- IELTS"}]}
)


def owner_message(message_id, text=None, sender=FRIEND, **extra):
    user = {"id": OWNER, "is_bot": False, "first_name": "X"}
    message = {
        "message_id": message_id,
        "date": NOW,
        "chat": {"id": OWNER, "type": "private", "first_name": "X"},
        "from": user,
        **extra,
    }
    if text is not None:
        message["text"] = text
    if sender:
        origin = {"id": sender, "is_bot": False, "first_name": "Secret Name"}
        message["forward_origin"] = {"type": "user", "date": NOW, "sender_user": origin}
    return message


async def burst(h, *messages):
    updates = [
        Update.model_validate({"update_id": next(h._ids), "message": m}, context={"bot": h.bot})
        for m in messages
    ]
    await asyncio.gather(*(h.dispatcher.feed_update(h.bot, update) for update in updates))


async def press(h, data, message_id=500, text="x", user=OWNER):
    await h.feed(
        callback_query={
            "id": "1",
            "from": {"id": user, "is_bot": False, "first_name": "X"},
            "chat_instance": "1",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": NOW,
                "chat": {"id": OWNER, "type": "private", "first_name": "X"},
                "text": text,
            },
        }
    )


@pytest.fixture
def make(make_harness):
    def build(*results):
        h = make_harness(*results, CHANNEL_ID=CHANNEL)
        h.dispatcher = Dispatcher()
        h.dispatcher.include_router(build_router(h.assistant, burst_seconds=0.05))
        return h

    return build


def buttons(message):
    rows = message.reply_markup.inline_keyboard if message.reply_markup else []
    return [button.callback_data for row in rows for button in row]


async def test_conversation_becomes_topics_and_then_a_post(make):
    h = make(TOPICS, "Matn")
    await burst(
        h,
        owner_message(3, "Ha, 40%", sender=OWNER),
        owner_message(2, "Daejin grant bormi? +998 90 123 45 67"),
        owner_message(4, voice={"file_id": "1", "file_unique_id": "1", "duration": 1}),
    )
    assert h.generator.calls == []
    [status] = h.session.sent
    assert "2 ta xabar" in status.text and "1 tasida matn yo'q" in status.text
    assert buttons(status) == [ANALYZE, CLEAR]

    await press(h, ANALYZE)
    prompt = h.generator.calls[0][1]
    assert "[other] Daejin grant bormi? [phone]\n[employee] Ha, 40%" in prompt
    assert "Secret Name" not in prompt
    topics = h.session.sent[-3:-1]
    assert [t.text for t in topics] == ["Daejin granti\n\n- 40% grant", "Vengriya\n\n- IELTS"]
    assert buttons(topics[0]) == [MAKE_POST]

    await press(h, MAKE_POST, message_id=600, text=topics[0].text)
    draft = h.session.sent[-1]
    assert (draft.chat_id, draft.text) == (OWNER, "Matn" + FOOTER_TEXT)
    assert draft.reply_parameters.message_id == 600
    assert "40% grant" in h.generator.calls[-1][1]
    calls = len(h.generator.calls)
    await press(h, MAKE_POST, message_id=600, text=topics[0].text)
    assert len(h.generator.calls) == calls
    assert all(request.chat_id == OWNER for request in h.session.sent)


async def test_single_message_is_still_a_post_request(make):
    h = make("Matn")
    await burst(h, owner_message(1, "Daejin"))
    assert h.session.sent[-1].text == "Matn" + FOOTER_TEXT


async def test_later_messages_are_added(make):
    h = make()
    await burst(h, owner_message(1, "a"), owner_message(2, "b"))
    await burst(h, owner_message(3, "c"))
    assert "3 ta xabar" in h.session.sent[-1].text
    assert h.generator.calls == []


@pytest.mark.parametrize("failure", [ClaudeError("x"), "no json", '{"topics": 1}'])
async def test_failed_analysis_keeps_the_messages(make, failure):
    h = make(failure, TOPICS)
    await burst(h, owner_message(1, "a"), owner_message(2, "b"))
    await press(h, ANALYZE)
    assert "saqlanib" in h.session.sent[-1].text
    await press(h, ANALYZE)
    assert buttons(h.session.sent[-2]) == [MAKE_POST]


async def test_clear_and_no_topics(make):
    h = make('{"topics": []}')
    await burst(h, owner_message(1, "a"), owner_message(2, "b"))
    await press(h, CLEAR)
    await press(h, ANALYZE)
    assert h.generator.calls == []
    await burst(h, owner_message(3, "a"), owner_message(4, "b"))
    await press(h, ANALYZE)
    assert "topilmadi" in h.session.sent[-1].text


async def test_strangers_cannot_press(make):
    h = make(TOPICS)
    await burst(h, owner_message(1, "a"), owner_message(2, "b"))
    await press(h, ANALYZE, user=FRIEND)
    assert h.generator.calls == []


@pytest.mark.parametrize(
    "text",
    ["+998901234567", "998901234567", "90 123 45 67", "(90) 123-45-67", "8600 1234 5678 9012",
     "AB1234567", "ali@mail.uz", "@ali_uz"],
)
def test_private_data_is_hidden(text):
    hidden = hide_private(f"men {text} yozing")
    assert text not in hidden and hidden.startswith("men ") and hidden.endswith(" yozing")


@pytest.mark.parametrize(
    "text",
    ["kontrakt $1500-2000", "2026-12-15 gacha", "150 000 000 so'm", "12 500 000 so'm", "IELTS 5.5",
     "15.01.2027", "2026-2027 o'quv yili"],
)
def test_facts_are_not_hidden(text):
    assert hide_private(text) == text


def test_parts_and_bad_topics():
    parts = _parts([Item(i, "other", "x" * 30_000) for i in range(3)])
    assert len(parts) == 3
    answer = json.dumps({"topics": ["x", {"title": "a"}, {"title": "/b", "facts": "- c"}]})
    assert parse_topics(answer) == [("b", "- c")]


def message_id_of(h, request):
    """The id that the recording session gave to the message sent by this request."""
    return 900_000 + next(i for i, r in enumerate(h.session.requests) if r is request) + 1


def with_queue(h, tmp_path):
    from datetime import time

    from assistant.schedule import PostQueue

    queue = PostQueue(tmp_path / "queue.json", [time(10), time(18)], clock=h.clock)
    h.dispatcher = Dispatcher()
    h.dispatcher.include_router(build_router(h.assistant, burst_seconds=0.05, queue=queue))
    return queue


async def make_all(h):
    await burst(h, owner_message(1, "a"), owner_message(2, "b"))
    await press(h, ANALYZE)
    offer = h.session.sent[-1]
    assert buttons(offer) == [MAKE_ALL] and "(2)" in offer.reply_markup.inline_keyboard[0][0].text
    await press(h, MAKE_ALL, message_id=message_id_of(h, offer))
    drafts = [r for r in h.session.sent if r.text and r.text.endswith(FOOTER_TEXT)]
    summary = h.session.sent[-1]
    assert "2 ta post tayyor" in summary.text and buttons(summary) == [QUEUE_ALL]
    return [message_id_of(h, d) for d in drafts], message_id_of(h, summary)


async def test_all_topics_become_drafts_and_are_queued_by_date(make, tmp_path):
    h = make(TOPICS, "Daejin posti", "Vengriya posti, hujjatlar 20.02.2027 gacha")
    queue = with_queue(h, tmp_path)
    drafts, summary = await make_all(h)
    assert queue.posts == []  # nothing is queued before the owner checks the drafts
    await press(h, QUEUE_ALL, message_id=summary)
    assert [post.title for post in queue.posts] == [
        "Vengriya posti, hujjatlar 20.02.2027 gacha", "Daejin posti"
    ]
    assert {post.key for post in queue.posts} == set(drafts)
    assert "2 ta post navbatga" in h.session.sent[-1].text
    await press(h, QUEUE_ALL, message_id=summary)
    assert len(queue.posts) == 2


async def test_cancelled_draft_is_not_queued(make, tmp_path):
    h = make(TOPICS, "Daejin posti", "Vengriya posti")
    queue = with_queue(h, tmp_path)
    drafts, summary = await make_all(h)
    await press(h, CANCEL, message_id=drafts[0])
    await press(h, QUEUE_ALL, message_id=summary)
    assert [post.key for post in queue.posts] == [drafts[1]]
    assert "1 ta post navbatga" in h.session.sent[-1].text


async def test_one_topic_has_no_make_all_button(make):
    h = make(json.dumps({"topics": [{"title": "A", "facts": "- b"}]}))
    await burst(h, owner_message(1, "a"), owner_message(2, "b"))
    await press(h, ANALYZE)
    assert buttons(h.session.sent[-1]) == [MAKE_POST]
