from __future__ import annotations

import io
import json

import pytest
from aiogram import Dispatcher
from aiogram.methods import SendPhoto
from PIL import Image

from assistant.card import Card, CardMaker, _fit, credit_of, render
from assistant.channel import FOOTER_TEXT, OTHER_PHOTO, PUBLISH, REWRITE
from assistant.claude_cli import ClaudeError
from assistant.handlers import build_router
from assistant.photos import API, Photo, PhotoError, PhotoSearch, parse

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
        assert (image.format, image.size) == ("JPEG", (2160, 2700))
        red, green, blue = image.getpixel((2000, 2650))
        assert blue > 90 and blue > red + 40 and blue > green  # dark blue at the bottom
        assert (image.getpixel((1080, 900))[1] > 90) == bool(data)  # the green photo above


def test_titles_fit_or_are_refused():
    assert _fit(Card("Vengriyada o‘qing", "Vengriyada", ""))[1] == [
        ("pill", "Vengriyada"), ("plain", "o‘qing")
    ]
    long = Card("University of Europe for Applied Sciences bilan tanishing", "University", "")
    assert len(_fit(long)[1]) <= 4
    assert _fit(Card("Koreyada o‘qing", "Yaponiya", ""))[1] == [("plain", "Koreyada o‘qing")]
    with pytest.raises(ValueError):
        _fit(Card("so‘z " * 60, "", ""))


# --- search -----------------------------------------------------------------


def item(**changes):
    return {
        "title": "Budapest &amp; Danube",
        "creator": "Anna",
        "license": "by",
        "license_version": "2.0",
        "width": 1024,
        "height": 683,
        "thumbnail": API + "1/thumb/",
        "foreign_landing_url": "https://www.flickr.com/1",
        "tags": [{"name": "danube"}],
        **changes,
    }


def test_parse():
    [found] = parse({"results": [item()]})
    assert (found.title, found.license) == ("Budapest & Danube", "CC BY 2.0")
    assert found.description == "danube"
    assert found.image_url == API + "1/thumb/?full_size=true"


@pytest.mark.parametrize(
    "changes",
    [
        {"license": "by-sa"},
        {"license": "by-nc"},
        {"license": "by-nd"},
        {"license": None},
        {"width": 500},
        {"height": None},
        {"thumbnail": None},
        {"thumbnail": "https://evil.test/1/thumb/"},
    ],
)
def test_unsuitable_results_are_skipped(changes):
    assert parse({"results": [item(**changes)]}) == []


async def test_after_a_refusal_the_service_is_left_alone():
    class Response:
        status = 429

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
    assert await search._search(session, "a") is None
    assert await search._search(session, "b") is None
    assert session.calls == 1
    with pytest.raises(PhotoError):
        await search.download(parse({"results": [item()]})[0])


def test_dark_photos_are_refused():
    with pytest.raises(PhotoError):
        render(Card("Vengriya", "", ""), jpeg(color=(10, 10, 30)))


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


async def test_text_request_becomes_a_card(make_harness):
    h = make_harness("Matn", CHANNEL_ID=CHANNEL)
    photos = FakePhotos(photo("gate", "CC BY 4.0"), photo("city"))
    with_cards(h, photos, PLAN, '{"order": [0, 1]}')
    await h.direct_message("Daejin")

    [draft] = drafts(h)
    assert draft.chat_id == OWNER
    assert draft.caption == "Matn" + FOOTER_TEXT  # the credit is on the picture
    assert "Foto:" not in draft.caption
    assert OTHER_PHOTO + "1" in buttons(draft)
    assert "https://x.test/gate" in h.session.sent[-1].text

    await press(h, draft, OTHER_PHOTO + "1", message_id=51)
    second = drafts(h)[-1]
    assert second.caption == "Matn" + FOOTER_TEXT
    assert not any(data.startswith(OTHER_PHOTO) for data in buttons(second))

    await press(h, draft, PUBLISH, message_id=52)
    post = drafts(h)[-1]
    assert (post.chat_id, post.photo, post.caption) == (CHANNEL, "tg-photo", draft.caption)


async def test_rewrite_keeps_the_picture_and_photo_button(make_harness):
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


def test_commons_photos_know_their_file():
    [found] = parse(
        {
            "results": [
                item(
                    source="wikimedia",
                    url="https://upload.wikimedia.org/wikipedia/commons/a/ab/Budapest%20view.jpg",
                    width=4000,
                )
            ]
        }
    )
    assert (found.commons_file, found.width) == ("Budapest view.jpg", 4000)
    assert parse({"results": [item(source="flickr", url="https://upload.wikimedia.org/x.jpg")]})[
        0
    ].commons_file == ""


async def test_large_photos_are_searched_first(monkeypatch):
    calls = []

    async def fake_search(session, query, large=False):
        calls.append((query, large))
        url = f"https://www.flickr.com/{query}{large}"
        return {"results": [item(foreign_landing_url=url)] * (10 if query == "many" else 1)}

    search = PhotoSearch()
    monkeypatch.setattr(search, "_search", fake_search)
    await search.find(["many", "few"])
    assert calls == [("many", True), ("few", True), ("few", False)]


async def test_commons_copy_is_preferred_and_openverse_is_the_fallback(monkeypatch):
    search = PhotoSearch()
    photo = Photo("a", "b", "CC0", "https://x.test/a", API + "1/thumb/?full_size=true",
                  commons_file="A.jpg")
    answers = [b"large", PhotoError("HTTP 404")]

    async def commons(name, width):
        assert (name, width) == ("A.jpg", 2160)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def openverse(photo):
        return b"small"

    monkeypatch.setattr(search, "_download_from_commons", commons)
    monkeypatch.setattr(search, "_download_from_openverse", openverse)
    assert await search.download(photo) == b"large"
    assert await search.download(photo) == b"small"


def test_small_photos_are_enlarged_without_errors():
    card = Card("Vengriya", "", "")
    with Image.open(io.BytesIO(render(card, jpeg((800, 600))))) as image:
        assert image.size == (2160, 2700)


@pytest.mark.parametrize(
    "size, width",
    [((6000, 4000), 2700), ((6000, 1000), 6000), ((4000, 6000), 2160), ((1500, 1000), 1500),
     ((0, 0), 2160)],
)
def test_commons_copy_covers_the_card(size, width):
    from assistant.photos import _copy_width

    photo = Photo("a", "b", "CC0", "p", "i", width=size[0], height=size[1])
    assert _copy_width(photo) == width


def test_credit_is_only_for_cc_by():
    assert credit_of(photo("a", "CC BY 4.0")) == "Foto: Ali Photo, CC BY 4.0"
    assert credit_of(photo("a", "CC0")) == ""
    card = Card("Vengriya", "", "")
    with Image.open(io.BytesIO(render(card, jpeg(), "Foto: Ali Photo, CC BY 4.0"))) as image:
        assert image.size == (2160, 2700)
