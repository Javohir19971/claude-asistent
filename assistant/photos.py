"""Finds photos that a company may use: on Pexels, Wikimedia Commons and Openverse.

Pexels needs a free API key and is asked first. The other two need no key, but they refuse automated
clients at times; a service that refuses is then left alone for an hour.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger(__name__)

PEXELS_API = "https://api.pexels.com/v1/search"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
OPENVERSE_API = "https://api.openverse.org/v1/images/"
HEADERS = {"User-Agent": "telegram-channel-post-bot/1.0"}
IMAGE_HOSTS = (".pexels.com", ".wikimedia.org", ".staticflickr.com")

MIN_WIDTH, MIN_HEIGHT = 1000, 600
MAX_BYTES = 25 * 1024 * 1024
ENOUGH = 8
MAX_CANDIDATES = 40
REST_SECONDS = 60 * 60

# CC BY-SA is left out on purpose: the finished card would have to be published under the same
# licence. NC (no commercial use) and ND (no changes) do not fit at all.
_COMMONS_LICENSE = re.compile(r"CC0|Public domain|CC BY \d", re.IGNORECASE)
_OPENVERSE_LICENSES = {"cc0": "CC0", "pdm": "Public domain", "by": "CC BY"}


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


def _plain(value: Any, limit: int) -> str:
    text = html.unescape(re.sub(r"<[^>]*>", " ", str(value or "")))
    return " ".join(text.split())[:limit].strip()


def _allowed_image(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.hostname or "").endswith(IMAGE_HOSTS)


def _big_enough(item: Mapping[str, Any]) -> bool:
    return (item.get("width") or 0) >= MIN_WIDTH and (item.get("height") or 0) >= MIN_HEIGHT


def parse_commons(data: Mapping[str, Any]) -> List[Photo]:
    pages = (data.get("query") or {}).get("pages") or {}
    photos = []
    for page in sorted(pages.values(), key=lambda page: page.get("index", 0)):
        info = (page.get("imageinfo") or [{}])[0]
        meta = {k: v.get("value") for k, v in (info.get("extmetadata") or {}).items()}
        license_name = _plain(meta.get("LicenseShortName"), 40)
        image_url = info.get("thumburl") or info.get("url") or ""
        if (
            _big_enough(info)
            and _COMMONS_LICENSE.match(license_name)
            and _allowed_image(image_url)
        ):
            photos.append(
                Photo(
                    title=_plain(page.get("title", "").partition(":")[2], 100),
                    author=_plain(meta.get("Artist"), 40),
                    license=license_name,
                    page_url=info.get("descriptionurl") or "",
                    image_url=image_url,
                    description=_plain(meta.get("ImageDescription"), 160),
                )
            )
    return photos


def parse_openverse(data: Mapping[str, Any]) -> List[Photo]:
    photos = []
    for item in data.get("results") or []:
        name = _OPENVERSE_LICENSES.get(item.get("license") or "")
        if name and _big_enough(item) and _allowed_image(item.get("url") or ""):
            version = f" {item.get('license_version') or ''}".rstrip() if name == "CC BY" else ""
            tags = ", ".join(str(tag.get("name")) for tag in (item.get("tags") or [])[:8])
            photos.append(
                Photo(
                    title=_plain(item.get("title"), 100),
                    author=_plain(item.get("creator"), 40),
                    license=name + version,
                    page_url=item.get("foreign_landing_url") or "",
                    image_url=item["url"],
                    description=_plain(tags, 160),
                )
            )
    return photos


def parse_pexels(data: Mapping[str, Any]) -> List[Photo]:
    photos = []
    for item in data.get("photos") or []:
        image_url = (item.get("src") or {}).get("large2x") or ""
        if _big_enough(item) and _allowed_image(image_url):
            photos.append(
                Photo(
                    title=_plain(item.get("alt"), 160) or "Pexels photo",
                    author=_plain(item.get("photographer"), 40),
                    license="Pexels",
                    page_url=item.get("url") or "",
                    image_url=image_url,
                )
            )
    return photos


class PhotoSearch:
    def __init__(self, pexels_key: str = "") -> None:
        self._pexels_key = pexels_key
        self._resting: Dict[str, float] = {}  # API or image host -> when it may be asked again

    async def find(self, queries: Sequence[str]) -> List[Photo]:
        """Candidates for all queries, without duplicates. Network trouble gives fewer, not errors.

        Requests go one after another: both services refuse clients that send many at once.
        """
        found: Dict[str, Photo] = {}
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
            for query in queries:
                photos = await self._pexels(session, query)
                if len(photos) < ENOUGH:
                    photos += await self._commons(session, query)
                if len(photos) < ENOUGH:
                    photos += await self._openverse(session, query)
                for photo in photos[:15]:
                    found.setdefault(photo.page_url, photo)
                if len(found) >= MAX_CANDIDATES:
                    break
        return list(found.values())[:MAX_CANDIDATES]

    async def download(self, photo: Photo) -> bytes:
        if not _allowed_image(photo.image_url):
            raise PhotoError("unexpected image host")
        host = urlsplit(photo.image_url).netloc
        if self._resting.get(host, 0) > time.monotonic():
            raise PhotoError("this site refused an earlier request")
        timeout = aiohttp.ClientTimeout(total=40)
        try:
            async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
                async with session.get(photo.image_url, allow_redirects=False) as response:
                    if response.status in (401, 403, 429):
                        self._resting[host] = time.monotonic() + REST_SECONDS
                    if response.status != 200:
                        raise PhotoError(f"HTTP {response.status}")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        data += chunk
                        if len(data) > MAX_BYTES:
                            raise PhotoError("the image is too large")
                    return bytes(data)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise PhotoError(str(error) or type(error).__name__) from error

    async def _pexels(self, session: aiohttp.ClientSession, query: str) -> List[Photo]:
        if not self._pexels_key:
            return []
        params = {"query": query, "per_page": "15"}
        headers = {"Authorization": self._pexels_key}
        return parse_pexels(await self._get(session, PEXELS_API, params, headers) or {})

    async def _commons(self, session: aiohttp.ClientSession, query: str) -> List[Photo]:
        params = {
            "action": "query",
            "format": "json",
            "generator": "search",
            "gsrsearch": f"{query} filetype:bitmap",
            "gsrnamespace": "6",
            "gsrlimit": "20",
            "prop": "imageinfo",
            "iiprop": "url|size|extmetadata",
            "iiurlwidth": "1920",
            "iiextmetadatafilter": "LicenseShortName|Artist|ImageDescription",
        }
        return parse_commons(await self._get(session, COMMONS_API, params) or {})

    async def _openverse(self, session: aiohttp.ClientSession, query: str) -> List[Photo]:
        params = {"q": query, "license": "cc0,pdm,by", "page_size": "20"}
        return parse_openverse(await self._get(session, OPENVERSE_API, params) or {})

    async def _get(
        self,
        session: aiohttp.ClientSession,
        url: str,
        params: Mapping[str, str],
        headers: Optional[Mapping[str, str]] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._resting.get(url, 0) > time.monotonic():
            return None
        try:
            async with session.get(url, params=params, headers=headers) as response:
                if response.status != 200:
                    log.warning("Photo search: HTTP %s from %s", response.status, url)
                    if response.status in (401, 403, 429):
                        self._resting[url] = time.monotonic() + REST_SECONDS
                    return None
                data = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            log.warning("Photo search failed at %s: %s", url, type(error).__name__)
            return None
        return data if isinstance(data, dict) else None
