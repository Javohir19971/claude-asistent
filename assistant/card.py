"""The picture of a channel post: a photo, the World.uz logo, a country tag and a title.

The look follows the channel's own pictures: the photo fills the card, a dark blue fade rises behind
the title, the key word sits in a white pill, a red line underneath (1080x1350, 84 px margins).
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
from .university import UniversityLookup

log = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent / "assets"

ROYAL_BLUE = (26, 68, 196)
MIDNIGHT_BLUE = (11, 34, 117)
PIN_RED = (217, 45, 67)
WHITE = (255, 255, 255)

SCALE = 2  # drawn and sent at twice the size: Telegram keeps up to 2560 px, so it stays sharp
WIDTH, HEIGHT, MARGIN = 1080, 1350, 84
BOTTOM_SPACE = 115  # below the title: the red line and air
LOGO_TOP = 72
ACCENT_GROWTH = 1.2  # the word in the pill is larger than the rest of the title
PILL_PAD_X, PILL_PAD_Y, PILL_RADIUS, PILL_GAP = 30, 14, 28, 10
TRACKING = -0.02
MIN_BRIGHTNESS = 70  # of 255; the brand book asks for bright daylight photos


@dataclass(frozen=True)
class Card:
    title: str
    accent: str
    tag: str
    photos: Tuple[Photo, ...] = ()
    university: str = ""  # official English name, if the post is about one university
    queries: Tuple[str, ...] = ()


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


Line = Tuple[str, str]  # ("plain" or "pill", text)


def _parts(card: Card) -> Tuple[str, str, str]:
    """The title around its accent word, which goes into a white pill."""
    if card.accent and card.accent in card.title:
        before, _, after = card.title.partition(card.accent)
        return before.strip(), card.accent, after.strip()
    return card.title, "", ""


def _fit(card: Card) -> Tuple[int, List[Line]]:
    """Largest size at which the title takes at most four lines."""
    limit = (WIDTH - 2 * MARGIN) * SCALE
    before, accent, after = _parts(card)
    for size in range(76, 38, -2):
        regular, strong = _font("Bold", size), _font("ExtraBold", size * ACCENT_GROWTH)
        wrapped = [_wrap(before, regular, limit) if before else []]
        if accent:
            if _width(accent, strong, TRACKING) + 2 * PILL_PAD_X * SCALE > limit:
                continue
        wrapped.append(_wrap(after, regular, limit) if after else [])
        if any(part is None for part in wrapped):
            continue
        lines = [("plain", line) for line in wrapped[0] or []]
        lines += [("pill", accent)] if accent else []
        lines += [("plain", line) for line in wrapped[1] or []]
        if len(lines) <= 4:
            return size, lines
    raise ValueError("the title is too long")


def _block(size: int, lines: List[Line]) -> Tuple[List[Tuple[Line, float, float]], float]:
    """Each line with its top and baseline, from 0, and the height of the block."""
    regular, strong = _font("Bold", size), _font("ExtraBold", size * ACCENT_GROWTH)
    placed, y = [], 0.0
    for kind, text in lines:
        if kind == "pill":
            y += PILL_GAP * SCALE
            _, top, _, bottom = strong.getbbox("Hgy", anchor="ls")
            baseline = y + PILL_PAD_Y * SCALE - top
            placed.append(((kind, text), y, baseline))
            y = baseline + bottom + PILL_PAD_Y * SCALE + PILL_GAP * SCALE
        else:
            top = regular.getbbox("H", anchor="ls")[1]
            placed.append(((kind, text), y, y - top))
            y += size * SCALE * 1.24
    return placed, y


def _gradient(height: int, rows: List[float]) -> Image.Image:
    """A vertical mask from opacities per row (0-255), stretched to the card's width."""
    mask = Image.new("L", (1, len(rows)))
    mask.putdata([round(max(0, min(255, value))) for value in rows])
    return mask.resize((WIDTH * SCALE, height), Image.Resampling.BILINEAR)


def _smooth(value: float) -> float:
    value = max(0.0, min(1.0, value))
    return value * value * (3 - 2 * value)


def credit_of(photo: Photo) -> str:
    """CC BY requires the author's name; it is written small on the picture itself."""
    if not photo.license.startswith("CC BY"):  # CC BY and CC BY-SA
        return ""
    return f"Foto: {(photo.author or 'Openverse')[:30]}, {photo.license[:20]}"


def render(card: Card, photo: Optional[bytes], credit: str = "") -> bytes:
    """JPEG of the card: the photo fills it, the title sits on a dark blue fade at the bottom."""
    full = (WIDTH * SCALE, HEIGHT * SCALE)
    size, lines = _fit(card)
    placed, block_height = _block(size, lines)
    block_bottom = (HEIGHT - BOTTOM_SPACE) * SCALE
    block_top = block_bottom - block_height

    if photo:
        with Image.open(io.BytesIO(photo)) as source:
            source = ImageOps.exif_transpose(source).convert("RGB")
            # How much the cropped photo is enlarged; small photos look soft without sharpening.
            enlarged = max(full[0] / source.width, full[1] / source.height)
            image = ImageOps.fit(source, full, Image.Resampling.LANCZOS)
        if enlarged > 1.2:
            image = image.filter(ImageFilter.UnsharpMask(radius=2 * SCALE, percent=70, threshold=2))
        if ImageStat.Stat(image.convert("L")).mean[0] < MIN_BRIGHTNESS:
            raise PhotoError("too dark")
        # A slight blue tone, as in the channel's own pictures.
        image = Image.blend(image, Image.new("RGB", full, ROYAL_BLUE), 0.10)
    else:
        image = Image.new("RGB", full, ROYAL_BLUE)

    # Dark blue rising from the bottom behind the title, and a little at the top for the logo.
    rows = HEIGHT * SCALE
    fade_start, fade_full = block_top - 320 * SCALE, block_top + 90 * SCALE
    shade = [
        max(
            235 * _smooth((y - fade_start) / (fade_full - fade_start)) + 15 * (y / rows),
            120 * (1 - _smooth(y / (260 * SCALE))),
        )
        for y in range(0, rows, SCALE)
    ]
    image.paste(MIDNIGHT_BLUE, (0, 0, *full), _gradient(rows, shade))

    with Image.open(ASSETS / "logo-white.png") as file:
        logo = file.convert("RGBA")
    image.paste(logo, (full[0] - MARGIN * SCALE - logo.width, LOGO_TOP * SCALE), logo)

    draw = ImageDraw.Draw(image)
    left = MARGIN * SCALE
    regular, strong = _font("Bold", size), _font("ExtraBold", size * ACCENT_GROWTH)
    last_width = 0.0
    for (kind, text), top, baseline in placed:
        top, baseline = block_top + top, block_top + baseline
        if kind == "pill":
            width = _width(text, strong, TRACKING) + 2 * PILL_PAD_X * SCALE
            _, _, _, bottom = strong.getbbox("Hgy", anchor="ls")
            box = (left, top, left + width, baseline + bottom + PILL_PAD_Y * SCALE)
            draw.rounded_rectangle(box, PILL_RADIUS * SCALE, fill=WHITE)
            _text(draw, left + PILL_PAD_X * SCALE, baseline, text, strong, MIDNIGHT_BLUE, TRACKING)
            last_width = width
        else:
            _text(draw, left, baseline, text, regular, WHITE, TRACKING)
            last_width = _width(text, regular, TRACKING)

    # The red line under the title, as in the brand book.
    line_top = block_bottom + 26 * SCALE
    line_end = left + max(180 * SCALE, 0.8 * last_width)
    draw.rounded_rectangle((left, line_top, line_end, line_top + 9 * SCALE), 5 * SCALE, fill=PIN_RED)

    if credit:
        small = _font("Bold", 13)
        position = (full[0] - 24 * SCALE, full[1] - 22 * SCALE)
        draw.text(position, credit, font=small, fill=(205, 212, 235), anchor="rs")

    output = io.BytesIO()
    # 4:4:4, so that the red line and the text edges stay crisp.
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
    def __init__(
        self,
        generator: Generator,
        photos: Optional[PhotoSearch] = None,
        university: Optional[UniversityLookup] = None,
    ) -> None:
        self.generator = generator
        self.photos = photos or PhotoSearch()
        self.university = university or UniversityLookup()

    async def plan(self, topic: str) -> Optional[Card]:
        """The text of the card and its photos, best first. None if Claude gave nothing usable."""
        card = await self.plan_text(topic)
        return await self.add_photos(topic, card) if card else None

    async def plan_text(self, topic: str) -> Optional[Card]:
        """The title and what to search for, without photos yet."""
        try:
            data = read_json(await self.generator.generate(CARD_PLAN_PROMPT, topic))
            raw = data.get("queries")
            queries = [" ".join(str(q).split())[:80] for q in raw] if isinstance(raw, list) else []
            card = Card(
                title=_typography(data.get("title")),
                accent=_typography(data.get("accent")),
                tag=_typography(data.get("tag"))[:32],
                university=" ".join(str(data.get("university") or "").split())[:120],
                queries=tuple(query for query in queries if query)[:4],
            )
            if not card.title:
                raise ValueError("no title")
            _fit(card)  # fails now rather than after the search
        except (ClaudeError, ValueError) as error:
            log.error("No card for this post: %s", error)
            return None
        return card

    async def add_photos(self, topic: str, card: Card) -> Card:
        """The university's own photos first, then the archive's that Claude chose."""
        own, found = await asyncio.gather(
            self.university.photos(card.university), self.photos.find(list(card.queries))
        )
        chosen = await self._choose(topic, found)
        unique: Dict[str, Photo] = {}
        for photo in [*own, *chosen]:
            unique.setdefault(photo.page_url, photo)
        return replace(card, photos=tuple(unique.values()))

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
