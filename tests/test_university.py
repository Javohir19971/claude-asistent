from __future__ import annotations

import json

import pytest
from aiogram import Dispatcher

from assistant.card import CardMaker
from assistant.handlers import build_router
from assistant.photos import OFFICIAL, Photo, PhotoError, PhotoSearch
from assistant.university import UniversityLookup, _public_url, page_text, search_word

from .conftest import FakeGenerator
from .test_card import CHANNEL, FakePhotos, drafts, photo


@pytest.mark.parametrize(
    "name, word",
    [("University of Debrecen", "Debrecen"), ("Technical University of Munich", "Munich"),
     ("Nagoya University", "Nagoya"), ("University of Applied Sciences", ""), ("", "")],
)
def test_search_word(name, word):
    assert search_word(name) == word


def test_page_text_starts_at_the_heading():
    page = "<nav>Menu</nav><script>x()</script><h1>Debretsen Universiteti</h1><p>28,5 ming &amp; talaba</p>"
    assert page_text(page) == "Debretsen Universiteti 28,5 ming & talaba"


@pytest.mark.parametrize(
    "url, ok",
    [("https://www.tum.de/a.jpg", True), ("http://unideb.hu/", True), ("ftp://x.de/a", False),
     ("http://127.0.0.1/a", False), ("http://localhost/a", False), ("http://[::1]/a", False),
     ("file:///etc/passwd", False), ("https://intranet/a", False)],
)
def test_only_public_addresses(url, ok):
    assert _public_url(url) == ok


class FakeLookup:
    def __init__(self, photos=(), background=""):
        self.found, self.text, self.asked = list(photos), background, []

    async def photos(self, name):
        self.asked.append(name)
        return self.found if name else []

    async def background(self, name):
        return self.text if name else ""


PLAN = json.dumps(
    {"title": "Debrecenda o‘qing", "accent": "Debrecenda", "tag": "Vengriya",
     "university": "University of Debrecen", "queries": ["Debrecen"]}
)


async def test_the_university_s_own_photos_come_first():
    own = Photo("Rasmiy sayt: unideb.hu", "unideb.hu", OFFICIAL, "https://unideb.hu/", "https://unideb.hu/a.jpg")
    lookup = FakeLookup([own])
    maker = CardMaker(FakeGenerator(PLAN, '{"order": [0]}'), FakePhotos(photo("city")), lookup)
    card = await maker.plan("Debrecen universiteti")
    assert lookup.asked == ["University of Debrecen"]
    assert [p.title for p in card.photos] == ["Rasmiy sayt: unideb.hu", "city"]


async def test_world_uz_page_goes_into_the_post_prompt(make_harness):
    h = make_harness("Matn", CHANNEL_ID=CHANNEL)
    lookup = FakeLookup([], "Debretsen Universiteti: 28,5 ming talaba")
    h.dispatcher = Dispatcher()
    cards = CardMaker(FakeGenerator(PLAN, '{"order": []}'), FakePhotos(), lookup)
    h.dispatcher.include_router(build_router(h.assistant, cards))
    await h.direct_message("Debrecen universiteti, kontrakt $5000")
    prompt = h.generator.calls[-1][1]
    assert "<website>\nDebretsen Universiteti: 28,5 ming talaba\n</website>" in prompt
    assert "Debrecen universiteti, kontrakt $5000" in prompt
    assert len(drafts(h)) == 1


async def test_official_pictures_must_be_photos(monkeypatch):
    import io

    from PIL import Image

    def picture(kind, size):
        out = io.BytesIO()
        Image.new("RGB", size, "green").save(out, kind)
        return out.getvalue()

    answers = {"logo": picture("PNG", (1600, 1000)), "small": picture("JPEG", (600, 400)),
               "photo": picture("JPEG", (1600, 1000))}

    class Response:
        status = 200

        def __init__(self, data):
            self.data = data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def get(self, url):
            return Response(answers[url.rsplit("/", 1)[1]])

    async def read(response):
        return response.data

    monkeypatch.setattr("assistant.photos.aiohttp.ClientSession", Session)
    monkeypatch.setattr("assistant.photos._read_limited", read)
    search = PhotoSearch()
    for name in ("logo", "small"):
        with pytest.raises(PhotoError):
            await search.download(Photo("a", "b", OFFICIAL, "p", f"https://u.test/{name}"))
    assert await search.download(Photo("a", "b", OFFICIAL, "p", "https://u.test/photo")) == answers["photo"]


async def test_lookups_are_cached_and_failures_are_quiet(monkeypatch):
    lookup, calls = UniversityLookup(), []

    async def find(name):
        calls.append(name)
        return [photo("x")]

    async def broken(word):
        import aiohttp

        raise aiohttp.ClientError("down")

    monkeypatch.setattr(lookup, "_find_photos", find)
    monkeypatch.setattr(lookup, "_find_background", broken)
    assert await lookup.photos("Nagoya University") == await lookup.photos("Nagoya  University")
    assert calls == ["Nagoya University"]
    assert await lookup.photos("") == []
    assert await lookup.background("Nagoya University") == ""
