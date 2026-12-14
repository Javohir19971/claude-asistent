from __future__ import annotations

import io
import json

import pytest
from aiogram import Dispatcher
from aiogram.methods import SendPhoto
from PIL import Image

from assistant.card import Card, CardMaker, _fit, render
from assistant.channel import CREDIT_PREFIX, FOOTER_TEXT, OTHER_PHOTO, PUBLISH, REWRITE
from assistant.claude_cli import ClaudeError
from assistant.handlers import build_router
from assistant.photos import (
    Photo,
    PhotoError,
    PhotoSearch,
    parse_commons,
    parse_openverse,
    parse_pexels,
)

from .conftest import NOW, OWNER, FakeGenerator

CHANNEL = "@test_channel"
PLAN = json.dumps(
    {
        "title": "Daejin Universityda o'qishni boshlang",
        "accent": "o'qishni",
        "tag": "Janubiy Koreya",
        "queries": ["Daejin University", "Seoul"],
    }
)


def photo(name, license="CC0"):
    return Photo(name, "Ali Photo", license, f"https://x.test/{name}", f"https://img.test/{name}")


def jpeg(size=(1600, 1000), color="green"):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, "JPEG")
    return output.getvalue()


class FakePhotos:
    def __init__(self, *found, broken=()):
        self.found, self.broken, self.queries = list(found), set(broken), []

    async def find(self, queries):
        self.queries = list(queries)
        return self.found

    async def download(self, item):
        if item.title in self.broken:
            raise PhotoError("gone")
        return jpeg()


def with_cards(h, photos, *results):
    """Post texts come from the harness generator, card answers from a separate one."""
    generator = FakeGenerator(*results)
    h.dispatcher = Dispatcher()
    h.dispatcher.include_router(build_router(h.assistant, CardMaker(generator, photos)))
    return generator


def drafts(h):
    return [r for r in h.session.requests if isinstance(r, SendPhoto)]


def buttons(draft):
    return [b.callback_data for row in draft.reply_markup.inline_keyboard for b in row]


async def press(h, draft, data, message_id=50):
    chat = {"id": OWNER, "type": "private", "first_name": "X"}
    user = {"id": OWNER, "is_bot": False, "first_name": "X"}
    size = {"file_id": "tg-photo", "file_unique_id": "1", "width": 1080, "height": 1350}
    await h.feed(
        callback_query={
            "id": "1",
            "from": user,
            "chat_instance": "1",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": NOW,
                "chat": chat,
                "photo": [size],
                "caption": draft.caption,
                "caption_entities": [
                    e.model_dump(exclude_none=True) for e in draft.caption_entities
                ],
                "reply_markup": draft.reply_markup.model_dump(exclude_none=True),
                "reply_to_message": {
                    "message_id": draft.reply_parameters.message_id,
                    "date": NOW,
                    "chat": chat,
                    "text": "Daejin",
                },
            },
        }
    )


# --- drawing ----------------------------------------------------------------


@pytest.mark.parametrize("data", [None, jpeg(), jpeg((1000, 2400))])
def test_render_size(data):
    card = Card("Daejin Universityda o‘qishni boshlang", "o‘qishni", "Janubiy Koreya")
    with Image.open(io.BytesIO(render(card, data))) as image:
        assert (image.format, image.size) == ("JPEG", (1080, 1350))
        assert image.getpixel((1000, 1300))[2] > 180  # blue below
        assert (image.getpixel((540, 700))[1] > 90) == bool(data)  # the green photo above


def test_titles_fit_or_are_refused():
    assert len(_fit("Vengriyada o‘qing")[2]) == 1
    assert len(_fit("University of Europe for Applied Sciences bilan tanishing")[2]) <= 3
    with pytest.raises(ValueError):
        _fit("so‘z " * 60)


# --- licences ---------------------------------------------------------------


def commons_page(license, width=2000, url="https://thumb.wikimedia.org/a.jpg"):
    return {
        "title": "File:Gate.jpg",
        "imageinfo": [
            {
                "width": width,
                "height": 1200,
                "thumburl": url,
                "descriptionurl": "https://commons.wikimedia.org/wiki/File:Gate.jpg",
                "extmetadata": {
                    "LicenseShortName": {"value": license},
                    "Artist": {"value": '<a href="x">Kim &amp; Lee</a>'},
                },
            }
        ],
    }


@pytest.mark.parametrize(
    ("license", "accepted"),
    [
        ("CC0", True),
        ("Public domain", True),
        ("CC BY 4.0", True),
        ("CC BY-SA 4.0", False),
        ("CC BY-NC 2.0", False),
        ("GFDL", False),
        ("", False),
    ],
)
def test_commons_licenses(license, accepted):
    found = parse_commons({"query": {"pages": {"1": commons_page(license)}}})
    assert bool(found) == accepted
    if found:
        assert (found[0].title, found[0].author) == ("Gate.jpg", "Kim & Lee")


def test_small_and_foreign_images_are_skipped():
    pages = {
        "1": commons_page("CC0", width=500),
        "2": commons_page("CC0", url="https://evil.test/a.jpg"),
        "3": commons_page("CC0", url="http://thumb.wikimedia.org/a.jpg"),
    }
    assert parse_commons({"query": {"pages": pages}}) == []
    assert parse_commons({"error": {"code": "busy"}}) == []


def test_openverse():
    item = {
        "title": "Budapest",
        "creator": "Anna",
        "license": "by",
        "license_version": "2.0",
        "width": 1024,
        "height": 683,
        "url": "https://live.staticflickr.com/1.jpg",
        "foreign_landing_url": "https://www.flickr.com/1",
        "tags": [{"name": "danube"}],
    }
    results = [item, {**item, "license": "by-sa"}, {**item, "license": "by-nc"}]
    [found] = parse_openverse({"results": results})
    assert (found.license, found.description) == ("CC BY 2.0", "danube")


def test_pexels():
    item = {
        "width": 6000,
        "height": 4000,
        "url": "https://www.pexels.com/photo/1/",
        "photographer": "Anna",
        "alt": "Parliament in Budapest",
        "src": {"large2x": "https://images.pexels.com/photos/1/1.jpeg?w=940&dpr=2"},
    }
    [found] = parse_pexels({"photos": [item, {**item, "width": 300}, {**item, "src": {}}]})
    assert (found.title, found.license) == ("Parliament in Budapest", "Pexels")


async def test_a_service_that_refuses_is_left_alone():
    class Response:
        status = 403

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class Session:
        calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            return Response()

    search, session = PhotoSearch(), Session()
    assert await search._commons(session, "a") == []
    assert await search._commons(session, "b") == []
    assert session.calls == 1
    assert await search._pexels(session, "a") == []  # no key, no request
    assert session.calls == 1


# --- planning ---------------------------------------------------------------


async def test_plan_orders_photos_and_fixes_apostrophes():
    photos = FakePhotos(photo("a"), photo("b"), photo("c"))
    order = '```json\n{"order": [2, 9, "0", true, 2, 0]}\n```'
    card = await CardMaker(FakeGenerator(PLAN, order), photos).plan("Daejin")
    assert card.title == "Daejin Universityda o‘qishni boshlang"
    assert card.accent in card.title
    assert [p.title for p in card.photos] == ["c", "a"]
    assert photos.queries == ["Daejin University", "Seoul"]


@pytest.mark.parametrize("answer", [ClaudeError("x"), "no json", "{bad}", '{"title": ""}', "[1]"])
async def test_unusable_plan(answer):
    assert await CardMaker(FakeGenerator(answer), FakePhotos()).plan("x") is None


@pytest.mark.parametrize("answer", [ClaudeError("x"), "no json", '{"order": 1}', '{"order": []}'])
async def test_no_photo_rather_than_a_wrong_one(answer):
    card = await CardMaker(FakeGenerator(PLAN, answer), FakePhotos(photo("a"))).plan("x")
    assert card.photos == ()


# --- in the bot -------------------------------------------------------------


async def test_text_request_becomes_a_card_with_credit(make_harness):
    h = make_harness("Matn", CHANNEL_ID=CHANNEL)
    photos = FakePhotos(photo("gate", "CC BY 4.0"), photo("city"))
    with_cards(h, photos, PLAN, '{"order": [0, 1]}')
    await h.direct_message("Daejin")

    [draft] = drafts(h)
    assert draft.chat_id == OWNER
    credit = CREDIT_PREFIX + "Ali Photo, CC BY 4.0"
    assert draft.caption == "Matn" + FOOTER_TEXT + credit
    assert draft.caption_entities[-1].url == "https://x.test/gate"
    assert OTHER_PHOTO + "1" in buttons(draft)
    assert "https://x.test/gate" in h.session.sent[-1].text

    await press(h, draft, OTHER_PHOTO + "1", message_id=51)
    second = drafts(h)[-1]
    assert second.caption == "Matn" + FOOTER_TEXT  # CC0 needs no credit
    assert not any(data.startswith(OTHER_PHOTO) for data in buttons(second))

    await press(h, draft, PUBLISH, message_id=52)
    post = drafts(h)[-1]
    assert (post.chat_id, post.photo, post.caption) == (CHANNEL, "tg-photo", draft.caption)


async def test_rewrite_keeps_picture_credit_and_photo_button(make_harness):
    h = make_harness("Birinchi", "Ikkinchi", CHANNEL_ID=CHANNEL)
    photos = FakePhotos(photo("gate", "CC BY 4.0"), photo("city"))
    with_cards(h, photos, PLAN, '{"order": [0, 1]}')
    await h.direct_message("Daejin")
    first = drafts(h)[-1]
    await press(h, first, REWRITE)
    second = drafts(h)[-1]
    assert second.photo == "tg-photo"
    assert second.caption == first.caption.replace("Birinchi", "Ikkinchi")
    assert buttons(second) == buttons(first)
    assert FOOTER_TEXT not in h.generator.calls[-1][1]


async def test_other_photo_after_a_restart(make_harness):
    h = make_harness("Matn", CHANNEL_ID=CHANNEL)
    found = [photo("a"), photo("b")]
    with_cards(h, FakePhotos(*found), PLAN, '{"order": [0, 1]}')
    await h.direct_message("Daejin")
    draft = drafts(h)[-1]
    generator = with_cards(h, FakePhotos(*found), PLAN, '{"order": [0, 1]}')
    await press(h, draft, OTHER_PHOTO + "1")
    assert len(generator.calls) == 2
    assert len(drafts(h)) == 2


async def test_broken_photo_is_skipped(make_harness):
    h = make_harness("Matn", CHANNEL_ID=CHANNEL)
    photos = FakePhotos(photo("a"), photo("b"), broken={"a"})
    with_cards(h, photos, PLAN, '{"order": [0, 1]}')
    await h.direct_message("Daejin")
    assert "https://x.test/b" in h.session.sent[-1].text


async def test_without_photos_or_plan_the_post_still_comes(make_harness):
    h = make_harness("Matn", "Matn", CHANNEL_ID=CHANNEL)
    with_cards(h, FakePhotos(), PLAN)
    await h.direct_message("Daejin")
    assert "fotosiz" in h.session.sent[-1].text
    assert len(drafts(h)) == 1

    with_cards(h, FakePhotos(), "no json")
    await h.direct_message("Daejin")
    assert h.session.sent[-1].text == "Matn" + FOOTER_TEXT
    assert len(drafts(h)) == 1
