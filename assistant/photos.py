"""Finds openly licensed photos with Openverse, which needs no API key.

Openverse collects photos from Flickr, Wikimedia Commons and others. The images are downloaded from
Openverse too: the original sites often refuse automated clients.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

import aiohttp

log = logging.getLogger(__name__)

API = "https://api.openverse.org/v1/images/"
HEADERS = {"User-Agent": "telegram-channel-post-bot/1.0"}

MIN_WIDTH, MIN_HEIGHT = 1000, 600
MAX_BYTES = 25 * 1024 * 1024
PER_QUERY = 20  # the most that Openverse allows without a key
MAX_CANDIDATES = 60
REST_SECONDS = 10 * 60

# CC BY-SA is left out on purpose: the finished card would have to be published under the same
# licence. NC (no commercial use) and ND (no changes) do not fit at all.
LICENSES = {"cc0": "CC0", "pdm": "Public domain", "by": "CC BY"}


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
        photos.append(
            Photo(
                title=_plain(item.get("title"), 100),
                author=_plain(item.get("creator"), 40),
                license=name + version,
                page_url=item.get("foreign_landing_url") or "",
                image_url=thumbnail + "?full_size=true",
                description=_plain(tags, 160),
            )
        )
    return photos


class PhotoSearch:
    def __init__(self) -> None:
        self._resting_until = 0.0

    async def find(self, queries: Sequence[str]) -> List[Photo]:
        """Candidates for all queries, no duplicates. Network trouble gives fewer, not errors."""
        found: Dict[str, Photo] = {}
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
            for query in queries:
                for photo in parse(await self._search(session, query) or {}):
                    found.setdefault(photo.page_url, photo)
        return list(found.values())[:MAX_CANDIDATES]

    async def _search(
        self, session: aiohttp.ClientSession, query: str
    ) -> Optional[Dict[str, Any]]:
        if self._resting_until > time.monotonic():
            return None
        params = {"q": query, "license": ",".join(LICENSES), "page_size": str(PER_QUERY)}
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
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        data += chunk
                        if len(data) > MAX_BYTES:
                            raise PhotoError("the image is too large")
                    return bytes(data)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise PhotoError(str(error) or type(error).__name__) from error

    def _rest_if_refused(self, status: int) -> None:
        if status in (401, 403, 429):
            self._resting_until = time.monotonic() + REST_SECONDS
