"""The picture of a channel post: a photo, the World.uz logo, a country tag and a title.

The look follows the World.uz brand book (1080x1350, 84 px margins, flat Royal Blue).
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

from .claude_cli import ClaudeError
from .photos import Photo, PhotoError, PhotoSearch
from .prompts import CARD_PLAN_PROMPT, PHOTO_CHOICE_PROMPT
from .service import Generator

log = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent / "assets"

ROYAL_BLUE = (26, 68, 196)
MIDNIGHT_BLUE = (11, 34, 117)
PIN_RED = (217, 45, 67)
WHITE = (255, 255, 255)

SCALE = 2  # drawn and sent at twice the size: Telegram keeps up to 2560 px, so it stays sharp
WIDTH, HEIGHT, MARGIN = 1080, 1350, 84
PHOTO_HEIGHT = 900
TRACKING = -0.02
MIN_BRIGHTNESS = 70  # of 255; the brand book asks for bright daylight photos


@dataclass(frozen=True)
class Card:
    title: str
    accent: str
    tag: str
    photos: Tuple[Photo, ...] = ()


# --- drawing -----------------------------------------------------------------


def _font(name: str, size: float) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(ASSETS / f"Montserrat-{name}.ttf"), round(size * SCALE))


def _width(text: str, font: ImageFont.FreeTypeFont, tracking: float = 0) -> float:
    return font.getlength(text) + tracking * font.size * max(len(text) - 1, 0)


def _text(
    draw: ImageDraw.ImageDraw,
    x: float,
    baseline: float,
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: Tuple[int, int, int],
    tracking: float = 0,
) -> None:
    """Letter by letter: Pillow has no letter spacing. Kerning is kept."""
    for index, char in enumerate(text):
        offset = font.getlength(text[: index + 1]) - font.getlength(char)
        position = (x + offset + tracking * font.size * index, baseline)
        draw.text(position, char, font=font, fill=fill, anchor="ls")


def _wrap(title: str, font: ImageFont.FreeTypeFont, limit: float) -> Optional[List[str]]:
    lines = [""]
    for word in title.split():
        candidate = f"{lines[-1]} {word}".strip()
        if _width(candidate, font, TRACKING) <= limit:
            lines[-1] = candidate
        elif _width(word, font, TRACKING) <= limit:
            lines.append(word)
        else:
            return None
    return [line for line in lines if line]


def _fit(title: str) -> Tuple[ImageFont.FreeTypeFont, int, List[str]]:
    """Largest size at which the title takes two lines, or three smaller ones."""
    limit = (WIDTH - 2 * MARGIN) * SCALE
    for size in range(88, 26, -4):
        font = _font("ExtraBold", size)
        lines = _wrap(title, font, limit)
        if lines and (len(lines) <= 2 or (size <= 64 and len(lines) == 3)):
            return font, size, lines
    raise ValueError("the title is too long")


def credit_of(photo: Photo) -> str:
    """CC BY requires the author's name; it is written small on the picture itself."""
    if not photo.license.startswith("CC BY"):
        return ""
    return f"Foto: {(photo.author or 'Openverse')[:30]}, {photo.license[:20]}"


def render(card: Card, photo: Optional[bytes], credit: str = "") -> bytes:
    """JPEG of the card. Without a photo the whole card is blue."""
    image = Image.new("RGB", (WIDTH * SCALE, HEIGHT * SCALE), ROYAL_BLUE)
    if photo:
        size = (WIDTH * SCALE, PHOTO_HEIGHT * SCALE)
        with Image.open(io.BytesIO(photo)) as source:
            source = ImageOps.exif_transpose(source).convert("RGB")
            # How much the cropped photo is enlarged; small photos look soft without sharpening.
            enlarged = max(size[0] / source.width, size[1] / source.height)
            picture = ImageOps.fit(source, size, Image.Resampling.LANCZOS)
        if enlarged > 1.2:
            picture = picture.filter(ImageFilter.UnsharpMask(radius=2 * SCALE, percent=70, threshold=2))
        if ImageStat.Stat(picture.convert("L")).mean[0] < MIN_BRIGHTNESS:
            raise PhotoError("too dark")
        # Darker at the top, so that the white logo can be read on a bright sky.
        shade = Image.new("L", (1, PHOTO_HEIGHT))
        shade.putdata([round(max(0, 1 - y / 330) * 175 + 25) for y in range(PHOTO_HEIGHT)])
        picture.paste(MIDNIGHT_BLUE, (0, 0, *picture.size), shade.resize(picture.size))
        image.paste(picture, (0, 0))
        if credit:
            small = _font("Bold", 15)
            right, bottom = (WIDTH - 24) * SCALE, (PHOTO_HEIGHT - 18) * SCALE
            draw = ImageDraw.Draw(image)
            draw.text((right + SCALE, bottom + SCALE), credit, font=small, fill=(0, 0, 0), anchor="rs")
            draw.text((right, bottom), credit, font=small, fill=(235, 235, 235), anchor="rs")

    with Image.open(ASSETS / "logo-white.png") as file:
        logo = file.convert("RGBA")
    image.paste(logo, (MARGIN * SCALE, MARGIN * SCALE), logo)  # 60 px high

    draw = ImageDraw.Draw(image)
    left = MARGIN * SCALE
    if card.tag:
        font = _font("Bold", 25)
        top = (PHOTO_HEIGHT + 72) * SCALE
        middle = top + 27 * SCALE
        right = left + _width(card.tag, font) + 72 * SCALE
        draw.rounded_rectangle((left, top, right, top + 54 * SCALE), 27 * SCALE, fill=WHITE)
        dot = 5 * SCALE
        center = left + 27 * SCALE
        draw.ellipse((center - dot, middle - dot, center + dot, middle + dot), fill=PIN_RED)
        _text(draw, left + 46 * SCALE, middle + 9 * SCALE, card.tag, font, ROYAL_BLUE)

    font, size, lines = _fit(card.title)
    baseline = PHOTO_HEIGHT + 240 - (92 - size) // 2
    if len(lines) == 3:
        baseline -= 14
    underline = card.accent
    for line in lines:
        if underline and underline in line:
            start = left + _width(line[: line.index(underline)], font, TRACKING)
            end = start + _width(underline, font, TRACKING)
            top = (baseline + 13) * SCALE
            draw.rounded_rectangle((start, top, end, top + 7 * SCALE), 3 * SCALE, fill=PIN_RED)
            underline = ""
        _text(draw, left, baseline * SCALE, line, font, WHITE, TRACKING)
        baseline += round(size * 1.1)

    output = io.BytesIO()
    # 4:4:4, so that the red underline and the text edges stay crisp.
    image.save(output, "JPEG", quality=92, subsampling=0, optimize=True)
    return output.getvalue()


# --- content -----------------------------------------------------------------


def read_json(text: str) -> Dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    data = json.loads(match.group(0)) if match else None
    if not isinstance(data, dict):
        raise ValueError("no JSON object")
    return data


def _typography(text: Any) -> str:
    """One line, with the Uzbek letters o‘ and g‘ written as in the brand book."""
    line = " ".join(str(text or "").split())
    line = re.sub(r"(?<=[oOgG])['`’ʻʼ]", "‘", line)
    return re.sub(r"['`ʻʼ]", "’", line)


class CardMaker:
    def __init__(self, generator: Generator, photos: Optional[PhotoSearch] = None) -> None:
        self.generator = generator
        self.photos = photos or PhotoSearch()

    async def plan(self, topic: str) -> Optional[Card]:
        """The text of the card and its photos, best first. None if Claude gave nothing usable."""
        try:
            data = read_json(await self.generator.generate(CARD_PLAN_PROMPT, topic))
            card = Card(
                title=_typography(data.get("title")),
                accent=_typography(data.get("accent")),
                tag=_typography(data.get("tag"))[:32],
            )
            if not card.title:
                raise ValueError("no title")
            _fit(card.title)  # fails now rather than after the search
        except (ClaudeError, ValueError) as error:
            log.error("No card for this post: %s", error)
            return None
        raw = data.get("queries")
        queries = [" ".join(str(q).split())[:80] for q in raw] if isinstance(raw, list) else []
        found = await self.photos.find([query for query in queries if query][:4])
        return replace(card, photos=tuple(await self._choose(topic, found)))

    async def _choose(self, topic: str, found: Sequence[Photo]) -> List[Photo]:
        """Search results are often about something else, so Claude picks from their captions."""
        if not found:
            return []
        lines = [
            f"{i}. {photo.title} | {photo.description} | {photo.width} px"
            for i, photo in enumerate(found)
        ]
        prompt = f"Post: {topic}\n\n<photos>\n" + "\n".join(lines) + "\n</photos>"
        try:
            order = read_json(await self.generator.generate(PHOTO_CHOICE_PROMPT, prompt)).get("order")
        except (ClaudeError, ValueError) as error:
            log.error("Could not choose a photo: %s", error)
            return []
        if not isinstance(order, list):
            return []
        valid = [i for i in order if type(i) is int and 0 <= i < len(found)]
        return [found[i] for i in dict.fromkeys(valid)]

    async def picture(self, card: Card, start: int) -> Tuple[bytes, Optional[Photo], int]:
        """The card with the first photo from `start` on that works, and the index after it."""
        for index in range(start, len(card.photos)):
            photo = card.photos[index]
            try:
                data = await self.photos.download(photo)
                picture = await asyncio.to_thread(render, card, data, credit_of(photo))
                return picture, photo, index + 1
            except (PhotoError, OSError, ValueError, Image.DecompressionBombError) as error:
                log.warning("Photo %s cannot be used: %s", photo.page_url, error)
        return await asyncio.to_thread(render, card, None), None, len(card.photos)
