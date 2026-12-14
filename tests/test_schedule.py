from __future__ import annotations

import asyncio
from datetime import date, datetime, time

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import EditMessageReplyMarkup, SendPhoto

from assistant import schedule
from assistant.channel import FOOTER_TEXT, PUBLISH, QUEUE, UNQUEUE, ChannelPoster, _compose
from assistant.config import ConfigError, load_settings
from assistant.handlers import build_router
from assistant.schedule import PostQueue, QueuedPost, describe_slot, find_deadline

from .conftest import NOW, OWNER, Clock

CHANNEL = "@test_channel"
TIMES = (time(18), time(10))


def at(hour, minute=0, day=14):
    return datetime(2026, 12, day, hour, minute).timestamp()


def make_queue(path, hour=9, minute=0, day=14, **kwargs):
    clock = Clock(at(hour, minute, day))
    return PostQueue(path / "queue.json", TIMES, clock=clock, **kwargs), clock


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Ariza 15-yanvargacha", "2027-01-15"),
        ("Ariza 20-dekabrgacha, o'qish 1 Sentabr 2027", "2026-12-20"),
        ("Muddat: 15.02.2027", "2027-02-15"),
        ("Qabul 1-mart 2026 da tugagan", ""),
        ("Muddat: 2027-02-15", "2027-02-15"),
        ("31-fevral", ""),
        ("IELTS 5.5, kontrakt $1500, 40% grant", ""),
    ],
)
def test_find_deadline(text, expected):
    assert find_deadline(text, date(2026, 12, 14)) == expected


def test_one_post_per_slot_in_order(tmp_path):
    queue, clock = make_queue(tmp_path)
    for key in (1, 2, 3):
        queue.add(QueuedPost(key, f"post {key}"))
    assert queue.due() is None
    clock.now = at(10, 1)
    assert queue.due().key == 1
    assert queue.due() is None
    clock.now = at(17, 59)
    assert queue.due() is None
    clock.now = at(18)
    assert queue.due().key == 2
    clock.now = at(10, day=15)
    assert queue.due().key == 3


def test_restart(tmp_path):
    queue, clock = make_queue(tmp_path)
    queue.add(QueuedPost(1, "a", [{"type": "bold", "offset": 0, "length": 1}], "photo"))
    queue.add(QueuedPost(2, "b"))
    again, _ = make_queue(tmp_path, 11)  # 10:00 was missed, but not by much
    assert again.due() == queue.posts[0]
    assert make_queue(tmp_path, 11)[0].due() is None
    late, _ = make_queue(tmp_path, 23)  # 18:00 was missed by 5 hours
    assert late.due() is None
    assert [post.key for post in late.posts] == [2]


def test_a_new_queue_does_not_publish_for_the_past(tmp_path):
    queue, _ = make_queue(tmp_path, 10, 5)
    queue.add(QueuedPost(1, "a"))
    assert queue.due() is None
    slot = next(queue.slots())
    assert describe_slot(slot, date(2026, 12, 14)) == "bugun 18:00"


@pytest.mark.parametrize("value", ["25:00", "10", "10:00;18:00", "10:00,"])
def test_bad_times(tmp_path, value):
    source = {"TELEGRAM_BOT_TOKEN": "1:a", "OWNER_ID": "1", "POST_TIMES": value}
    with pytest.raises(ConfigError, match="POST_TIMES|TELEGRAM"):
        load_settings(tmp_path / ".env", source=source, require_telegram=False)


# --- in the bot -------------------------------------------------------------


def with_queue(h, path, **kwargs):
    queue, clock = make_queue(path, **kwargs)
    h.dispatcher = Dispatcher()
    h.dispatcher.include_router(build_router(h.assistant, queue=queue))
    return queue, clock


async def press(h, data, text, message_id=70, photo=False):
    body, entities = _compose(text, None)
    content = {"text": body, "entities": [e.model_dump(exclude_none=True) for e in entities]}
    if photo:
        size = {"file_id": "tg-photo", "file_unique_id": "1", "width": 10, "height": 10}
        content = {"caption": body, "caption_entities": content["entities"], "photo": [size]}
    await h.feed(
        callback_query={
            "id": "1",
            "from": {"id": OWNER, "is_bot": False, "first_name": "X"},
            "chat_instance": "1",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": NOW,
                "chat": {"id": OWNER, "type": "private", "first_name": "X"},
                **content,
            },
        }
    )


def poster(h, queue):
    return ChannelPoster(CHANNEL, h.generator, None, queue)


async def test_queue_and_publish(make_harness, tmp_path):
    h = make_harness("Matn", CHANNEL_ID=CHANNEL)
    queue, clock = with_queue(h, tmp_path)
    await h.direct_message("Daejin")
    rows = h.session.sent[-1].reply_markup.inline_keyboard
    assert QUEUE in [button.callback_data for row in rows for button in row]

    await press(h, QUEUE, "Matn", photo=True)
    await press(h, QUEUE, "Matn", photo=True)  # a double tap
    await press(h, PUBLISH, "Matn", photo=True)  # an old button on another device
    assert len(queue.posts) == 1
    assert "bugun 10:00" in h.session.sent[-1].text
    assert all(request.chat_id == OWNER for request in h.session.sent)
    await h.direct_message("/navbat")
    assert "1. bugun 10:00: Matn" in h.session.sent[-1].text

    clock.now = at(10)
    await poster(h, queue).publish_queued(h.bot, OWNER, queue.due())
    [post] = [r for r in h.session.requests if isinstance(r, SendPhoto)]
    assert (post.chat_id, post.photo, post.caption) == (CHANNEL, "tg-photo", "Matn" + FOOTER_TEXT)
    assert post.caption_entities == _compose("Matn", None)[1]
    assert "chiqdi" in h.session.sent[-1].text


async def test_unqueue(make_harness, tmp_path):
    h = make_harness(CHANNEL_ID=CHANNEL)
    queue, _ = with_queue(h, tmp_path)
    await press(h, QUEUE, "Matn")
    await press(h, UNQUEUE, "Matn")
    assert queue.posts == []
    edit = [r for r in h.session.requests if isinstance(r, EditMessageReplyMarkup)][-1]
    assert edit.reply_markup.inline_keyboard[0][0].callback_data == PUBLISH
    await press(h, PUBLISH, "Matn")
    assert CHANNEL in [request.chat_id for request in h.session.sent]


async def test_warnings(make_harness, tmp_path):
    h = make_harness(CHANNEL_ID=CHANNEL)
    queue, _ = with_queue(h, tmp_path, hour=19, persistent=False)
    await press(h, QUEUE, "Ariza 14-dekabrgacha")
    assert "Volume" in h.session.sent[-1].text and "2026-12-14" in h.session.sent[-1].text


async def test_expired_post_goes_back_to_the_owner(make_harness, tmp_path):
    h = make_harness(CHANNEL_ID=CHANNEL)
    queue, clock = with_queue(h, tmp_path)
    queue.add(QueuedPost(1, "Ariza 15-dekabrgacha"))
    clock.now = at(10, day=16)
    await poster(h, queue).publish_queued(h.bot, OWNER, queue.due())
    assert {request.chat_id for request in h.session.sent} == {OWNER}
    assert h.session.sent[-1].reply_markup


@pytest.mark.parametrize(
    ("error", "kept"), [(TelegramForbiddenError, True), (TelegramNetworkError, False)]
)
async def test_failures(make_harness, tmp_path, error, kept):
    h = make_harness(CHANNEL_ID=CHANNEL)
    queue, clock = with_queue(h, tmp_path)
    queue.add(QueuedPost(1, "a"))
    clock.now = at(10)
    h.session.fail = error
    await poster(h, queue).publish_queued(h.bot, OWNER, queue.due())
    assert bool(queue.posts) == kept
    assert h.session.sent[-1].chat_id == OWNER and "⚠️" in h.session.sent[-1].text


async def test_the_schedule_runs_with_the_bot(make_harness, tmp_path, monkeypatch):
    monkeypatch.setattr(schedule, "CHECK_SECONDS", 0.01)
    h = make_harness(CHANNEL_ID=CHANNEL)
    queue, clock = with_queue(h, tmp_path)
    queue.add(QueuedPost(1, "Matn"))
    await h.dispatcher.emit_startup(bot=h.bot)
    await asyncio.sleep(0.05)
    assert h.session.sent == []
    clock.now = at(10)
    await asyncio.sleep(0.1)
    assert [request.chat_id for request in h.session.sent] == [CHANNEL, OWNER]
    await h.dispatcher.emit_shutdown(bot=h.bot)
