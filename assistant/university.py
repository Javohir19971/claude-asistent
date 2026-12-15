"""What is known about a university by its name: its own photos, and the company's page about it.

Wikidata gives the official website and a free photo on Wikimedia Commons. The Commons photo comes
first: it shows the university's building or campus. The website's share picture (og:image), which
the owner allowed, comes next: it is often a banner or a screenshot with text, which nobody sees
before the draft. World.uz is the company's own site; its page
about the university is passed to Claude as background, and Claude decides whether it is the same
university.

Wikimedia asks clients for a contact, so its requests carry COMMONS_HEADERS. Other sites get the
generic HEADERS and nothing about the owner.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import urllib.parse
from typing import Any, Dict, List, Optional

import aiohttp

from .photos import COMMONS_HEADERS, HEADERS, OFFICIAL, Photo

log = logging.getLogger(__name__)

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WORLDUZ = "https://world.uz"
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_BACKGROUND_CHARS = 3000
MAX_CACHE = 200

# Free licences. Share-alike is accepted here, unlike in the archive search: the university's own
# photo is worth it, and the credit on the card names the licence.
_FREE = re.compile(r"^(CC0|Public domain|PD|CC BY \d|CC BY-SA \d)", re.IGNORECASE)
_SHARE_PICTURE = re.compile(
    r"<meta[^>]+(?:property|name)\s*=\s*[\"'](?:og:image|twitter:image)[\"'][^>]*>", re.IGNORECASE
)
_CONTENT = re.compile(r"content\s*=\s*[\"']([^\"']+)", re.IGNORECASE)
_GENERIC = {
    "university", "universitet", "universiteti", "of", "the", "and", "for", "in", "technical",
    "technology", "applied", "sciences", "science", "college", "institute", "national", "state",
    "international", "school", "academy", "polytechnic", "de", "di", "der", "la",
}  # fmt: skip


def _text(value: Any, limit: int) -> str:
    plain = html.unescape(re.sub(r"<[^>]*>", " ", str(value or "")))
    return " ".join(plain.split())[:limit]


def _claim(claims: Dict[str, Any], prop: str) -> str:
    try:
        return str(claims[prop][0]["mainsnak"]["datavalue"]["value"])
    except (KeyError, IndexError, TypeError):
        return ""


def search_word(name: str) -> str:
    """The most telling word of a university name, for world.uz's name filter."""
    words = [w for w in re.findall(r"[^\W\d_]+", name) if w.lower() not in _GENERIC]
    return max(words, key=len) if words else ""


def page_text(page: str) -> str:
    """The readable text of a world.uz page, from its heading on."""
    page = re.sub(r"(?is)<(script|style|header|footer|nav|form)\b.*?</\1>", " ", page)
    start = re.search(r"(?i)<h1\b", page)
    return _text(page[start.start() :] if start else page, MAX_BACKGROUND_CHARS)


def _public_url(url: str) -> bool:
    """Only web addresses with a name: a page must not lead the bot to a local address."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    return (
        parts.scheme in ("http", "https")
        and "." in host
        and not re.fullmatch(r"[\d.]+|\[?[0-9a-f:]+\]?", host)
        and host != "localhost"
    )


async def _read_page(response: aiohttp.ClientResponse) -> str:
    """The whole page, up to MAX_PAGE_BYTES; content.read(n) would stop at the first chunk."""
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        data += chunk
        if len(data) >= MAX_PAGE_BYTES:
            break
    return bytes(data[:MAX_PAGE_BYTES]).decode(response.charset or "utf-8", "ignore")


class UniversityLookup:
    def __init__(self) -> None:
        self._photos: Dict[str, List[Photo]] = {}
        self._background: Dict[str, str] = {}

    async def photos(self, name: str) -> List[Photo]:
        """The Commons photo, then the official site's picture. Nothing if not found."""
        name = " ".join(name.split())[:120]
        if not name:
            return []
        if name not in self._photos:
            try:
                found = await self._find_photos(name)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                log.warning("University photos for %r: %s", name, type(error).__name__)
                return []
            self._remember(self._photos, name, found)
        return list(self._photos[name])

    async def background(self, name: str) -> str:
        """Text of world.uz's page about the university, or ""."""
        word = search_word(name)
        if not word:
            return ""
        if word not in self._background:
            try:
                text = await self._find_background(word)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                log.warning("World.uz page for %r: %s", word, type(error).__name__)
                return ""
            self._remember(self._background, word, text)
        return self._background[word]

    @staticmethod
    def _remember(cache: Dict[str, Any], key: str, value: Any) -> None:
        cache[key] = value
        while len(cache) > MAX_CACHE:
            cache.pop(next(iter(cache)))

    # --- photos ------------------------------------------------------------

    async def _find_photos(self, name: str) -> List[Photo]:
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(headers=COMMONS_HEADERS, timeout=timeout) as wikimedia:
            claims = await self._wikidata(wikimedia, name)
            if claims is None:
                return []
            site, image = _claim(claims, "P856"), _claim(claims, "P18")
            commons = await self._commons_photo(wikimedia, image, name) if image else None
        found = [commons] if commons else []
        if site and _public_url(site):
            official = await self._official_photo(site)
            if official:
                found.append(official)
        return found

    @staticmethod
    async def _wikidata(session: aiohttp.ClientSession, name: str) -> Optional[Dict[str, Any]]:
        params = {
            "action": "wbsearchentities", "search": name, "language": "en", "type": "item",
            "limit": "5", "format": "json",
        }  # fmt: skip
        async with session.get(WIKIDATA_API, params=params) as response:
            results = (await response.json(content_type=None)).get("search") or []
        # The first result that calls itself a place of higher education.
        hit = next(
            (
                item
                for item in results
                if re.search(r"universit|college|institut|school|academy", item.get("description") or "", re.I)
            ),
            None,
        )
        if not hit:
            return None
        params = {"action": "wbgetentities", "ids": hit["id"], "props": "claims", "format": "json"}
        async with session.get(WIKIDATA_API, params=params) as response:
            data = await response.json(content_type=None)
        return ((data.get("entities") or {}).get(hit["id"]) or {}).get("claims") or {}

    @staticmethod
    async def _commons_photo(
        session: aiohttp.ClientSession, file: str, university: str
    ) -> Optional[Photo]:
        params = {
            "action": "query", "format": "json", "prop": "imageinfo",
            "iiprop": "size|extmetadata", "titles": f"File:{file}",
        }  # fmt: skip
        async with session.get(COMMONS_API, params=params) as response:
            data = await response.json(content_type=None)
        pages = (data.get("query") or {}).get("pages") or {}
        info = (next(iter(pages.values()), {}).get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        licence = _text((meta.get("LicenseShortName") or {}).get("value"), 30)
        if not _FREE.match(licence) or (info.get("width") or 0) < 1000:
            log.info("Commons photo %s not used: %s", file, licence or "no licence")
            return None
        if licence.upper().startswith("PD"):
            licence = "Public domain"
        return Photo(
            title=f"{university}: {file}",
            author=_text((meta.get("Artist") or {}).get("value"), 40),
            license=licence,
            page_url=f"https://commons.wikimedia.org/wiki/File:{urllib.parse.quote(file)}",
            image_url="",
            width=int(info.get("width") or 0),
            height=int(info.get("height") or 0),
            commons_file=file,
        )

    @staticmethod
    async def _official_photo(site: str) -> Optional[Photo]:
        timeout = aiohttp.ClientTimeout(total=20)
        try:
            async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
                async with session.get(site) as response:
                    if response.status != 200:
                        return None
                    page = await _read_page(response)
                    base = str(response.url)
        except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError) as error:
            log.info("Official site %s: %s", site, type(error).__name__)
            return None
        tag = _SHARE_PICTURE.search(page)
        content = _CONTENT.search(tag.group(0)) if tag else None
        if not content:
            return None
        url = urllib.parse.urljoin(base, html.unescape(content.group(1).strip()))
        if not _public_url(url):
            return None
        host = urllib.parse.urlsplit(base).hostname or site
        return Photo(
            title=f"Rasmiy sayt: {host}",
            author=host,
            license=OFFICIAL,
            page_url=base,
            image_url=url,
        )

    # --- world.uz ----------------------------------------------------------

    @staticmethod
    async def _find_background(word: str) -> str:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
            params = {"UniversityFilter[universityName]": word}
            async with session.get(f"{WORLDUZ}/post/index", params=params) as response:
                listing = await response.text(errors="ignore")
            links = re.findall(r'href="(/post/view/[\w-]+)"', listing)
            if not links:
                return ""
            async with session.get(WORLDUZ + links[0]) as response:
                if response.status != 200:
                    return ""
                page = await _read_page(response)
        return page_text(page)
