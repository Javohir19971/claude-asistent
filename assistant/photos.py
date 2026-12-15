"""Finds openly licensed photos with Openverse, which needs no API key.

Openverse collects photos from Flickr, Wikimedia Commons and others. Its own copies are at most
1024 px wide, which looks soft on a 1080 px card, so large photos are searched first. Photos from
Wikimedia Commons are downloaded from Commons at 2160 px; Commons asks clients to name a contact.
Everything else, and a Commons photo that fails, comes from Openverse: other original sites often
refuse automated clients.
"""
from __future__ import annotations

import asyncio
import html
import io
import logging
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

import aiohttp
from PIL import Image

log = logging.getLogger(__name__)

API = "https://api.openverse.org/v1/images/"
HEADERS = {"User-Agent": "telegram-channel-post-bot/1.0"}

MIN_WIDTH, MIN_HEIGHT = 1000, 600
LARGE_ENOUGH = 8  # with fewer large photos for a query, ordinary ones are searched too
MAX_BYTES = 25 * 1024 * 1024
PER_QUERY = 20  # the most that Openverse allows without a key
MAX_CANDIDATES = 60
REST_SECONDS = 10 * 60

# CC BY-SA is left out on purpose: the finished card would have to be published under the same
# licence. NC (no commercial use) and ND (no changes) do not fit at all.
LICENSES = {"cc0": "CC0", "pdm": "Public domain", "by": "CC BY"}

OFFICIAL = "Rasmiy sayt"  # the licence field of a photo from a university's own website

COMMONS_API = "https://commons.wikimedia.org/w/api.php"
COMMONS_FILES = "https://upload.wikimedia.org/"
COMMONS_COPIES = (COMMONS_FILES, "https://thumb.wikimedia.org/")  # where Commons serves sizes
COMMONS_HEADERS = {"User-Agent": "WorldUzPhotoCards/1.0 (https://world.uz) aiohttp"}
# The card's photo is drawn at this size; a copy must cover it after cropping.
COVER_WIDTH, COVER_HEIGHT = 2160, 1800


class PhotoError(Exception):
    pass


@dataclass(frozen=True)
class Photo:
    title: str
    author: str
    license: str
    page_url: str
    image_url: str
    description: str = ""
    width: int = 0
    height: int = 0
    commons_file: str = ""  # file name on Wikimedia Commons, for a larger copy


def _plain(value: Any, limit: int) -> str:
    text = html.unescape(re.sub(r"<[^>]*>", " ", str(value or "")))
    return " ".join(text.split())[:limit].strip()


def parse(data: Mapping[str, Any]) -> List[Photo]:
    photos = []
    for item in data.get("results") or []:
        name = LICENSES.get(item.get("license") or "")
        thumbnail = item.get("thumbnail") or ""
        if (
            not name
            or not thumbnail.startswith(API)
            or (item.get("width") or 0) < MIN_WIDTH
            or (item.get("height") or 0) < MIN_HEIGHT
        ):
            continue
        version = f" {item.get('license_version') or ''}".rstrip() if name == "CC BY" else ""
        tags = ", ".join(str(tag.get("name")) for tag in (item.get("tags") or [])[:10])
        url = str(item.get("url") or "")
        commons_file = ""
        if item.get("source") == "wikimedia" and url.startswith(COMMONS_FILES):
            commons_file = urllib.parse.unquote(url.rsplit("/", 1)[-1])
        photos.append(
            Photo(
                title=_plain(item.get("title"), 100),
                author=_plain(item.get("creator"), 40),
                license=name + version,
                page_url=item.get("foreign_landing_url") or "",
                image_url=thumbnail + "?full_size=true",
                description=_plain(tags, 160),
                width=int(item.get("width") or 0),
                height=int(item.get("height") or 0),
                commons_file=commons_file,
            )
        )
    return photos


class PhotoSearch:
    def __init__(self) -> None:
        self._resting_until = 0.0
        self._commons_resting_until = 0.0

    async def find(self, queries: Sequence[str]) -> List[Photo]:
        """Candidates for all queries, no duplicates. Network trouble gives fewer, not errors."""
        found: Dict[str, Photo] = {}
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
            for query in queries:
                large = parse(await self._search(session, query, large=True) or {})
                if len(large) < LARGE_ENOUGH:
                    large += parse(await self._search(session, query) or {})
                for photo in large:
                    found.setdefault(photo.page_url, photo)
        return list(found.values())[:MAX_CANDIDATES]

    async def _search(
        self, session: aiohttp.ClientSession, query: str, large: bool = False
    ) -> Optional[Dict[str, Any]]:
        if self._resting_until > time.monotonic():
            return None
        params = {"q": query, "license": ",".join(LICENSES), "page_size": str(PER_QUERY)}
        if large:
            params["size"] = "large"
        try:
            async with session.get(API, params=params) as response:
                if response.status != 200:
                    log.warning("Photo search: HTTP %s", response.status)
                    self._rest_if_refused(response.status)
                    return None
                data = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            log.warning("Photo search failed: %s", type(error).__name__)
            return None
        return data if isinstance(data, dict) else None

    async def download(self, photo: Photo) -> bytes:
        if photo.license == OFFICIAL:
            return await self._download_official(photo.image_url)
        if photo.commons_file and self._commons_resting_until <= time.monotonic():
            try:
                return await self._download_from_commons(photo.commons_file, _copy_width(photo))
            except PhotoError as error:
                log.warning("Commons copy of %s failed, using Openverse: %s", photo.page_url, error)
        return await self._download_from_openverse(photo)

    async def _download_from_commons(self, name: str, width: int) -> bytes:
        params = {
            "action": "query",
            "format": "json",
            "prop": "imageinfo",
            "iiprop": "url",
            "iiurlwidth": str(width),
            "titles": f"File:{name}",
        }
        timeout = aiohttp.ClientTimeout(total=40)
        try:
            async with aiohttp.ClientSession(headers=COMMONS_HEADERS, timeout=timeout) as session:
                async with session.get(COMMONS_API, params=params) as response:
                    if response.status != 200:
                        self._rest_commons_if_refused(response.status)
                        raise PhotoError(f"HTTP {response.status}")
                    data = await response.json(content_type=None)
                pages = (data.get("query") or {}).get("pages") or {}
                info = next(iter(pages.values()), {}).get("imageinfo") or [{}]
                url = str(info[0].get("thumburl") or "")
                if not url.startswith(COMMONS_COPIES):
                    raise PhotoError("no copy of this size")
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        self._rest_commons_if_refused(response.status)
                        raise PhotoError(f"HTTP {response.status}")
                    return await _read_limited(response)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError) as error:
            raise PhotoError(str(error) or type(error).__name__) from error

    @staticmethod
    async def _download_official(url: str) -> bytes:
        """The share picture of a university's site. Logos and small banners are refused."""
        timeout = aiohttp.ClientTimeout(total=40)
        try:
            async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        raise PhotoError(f"HTTP {response.status}")
                    data = await _read_limited(response)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise PhotoError(str(error) or type(error).__name__) from error
        try:
            with Image.open(io.BytesIO(data)) as image:
                kind, (width, height) = image.format, image.size
        except (OSError, Image.DecompressionBombError) as error:
            raise PhotoError("not a picture") from error
        if kind not in ("JPEG", "WEBP") or width < MIN_WIDTH or height < MIN_HEIGHT:
            raise PhotoError(f"{kind} {width}x{height} is not a photo for a card")
        return data

    async def _download_from_openverse(self, photo: Photo) -> bytes:
        if not photo.image_url.startswith(API):
            raise PhotoError("unexpected image address")
        if self._resting_until > time.monotonic():
            raise PhotoError("Openverse refused an earlier request")
        timeout = aiohttp.ClientTimeout(total=40)
        try:
            async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
                async with session.get(photo.image_url, allow_redirects=False) as response:
                    if response.status != 200:
                        self._rest_if_refused(response.status)
                        raise PhotoError(f"HTTP {response.status}")
                    return await _read_limited(response)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise PhotoError(str(error) or type(error).__name__) from error

    def _rest_if_refused(self, status: int) -> None:
        if status in (401, 403, 429):
            self._resting_until = time.monotonic() + REST_SECONDS

    def _rest_commons_if_refused(self, status: int) -> None:
        if status in (403, 429):
            self._commons_resting_until = time.monotonic() + REST_SECONDS


def _copy_width(photo: Photo) -> int:
    """The width at which the photo still covers the card's photo after cropping."""
    width = COVER_WIDTH
    if photo.width and photo.height:
        width = max(width, -(-COVER_HEIGHT * photo.width // photo.height))
        width = min(width, photo.width)
    return min(width, 6000)


async def _read_limited(response: aiohttp.ClientResponse) -> bytes:
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        data += chunk
        if len(data) > MAX_BYTES:
            raise PhotoError("the image is too large")
    return bytes(data)
