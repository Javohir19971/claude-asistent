"""The two tags that Claude may use in a post, turned into Telegram entities.

<b>...</b> becomes bold and <blockquote>...</blockquote> a quotation. Everything else stays text, so a
stray "<" in a post cannot break it. Offsets are in UTF-16 units, as Telegram counts them.
"""
from __future__ import annotations

import re
from typing import List, Tuple

from aiogram.types import MessageEntity

_TAG = re.compile(r"<(/?)(b|blockquote)>", re.IGNORECASE)
_TYPES = {"b": "bold", "blockquote": "blockquote"}


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def parse(markup: str) -> Tuple[str, List[MessageEntity]]:
    """Plain text and its entities. Unclosed tags end with the text; stray closing tags vanish."""
    text = ""
    open_at = {}  # tag -> offset in characters
    spans: List[Tuple[str, int, int]] = []
    position = 0
    for match in _TAG.finditer(markup):
        text += markup[position : match.start()]
        position = match.end()
        closing, tag = match.group(1) == "/", match.group(2).lower()
        if not closing and tag not in open_at:
            open_at[tag] = len(text)
        elif closing and tag in open_at:
            spans.append((tag, open_at.pop(tag), len(text)))
    text += markup[position:]
    spans += [(tag, start, len(text)) for tag, start in open_at.items()]

    # Tags around blank lines leave the empty lines outside, as Telegram would trim them anyway.
    stripped = text.strip()
    shift = len(text) - len(text.lstrip())
    text = stripped
    entities = []
    for tag, start, end in sorted(spans, key=lambda span: (span[1], -span[2])):
        start, end = max(start - shift, 0), min(end - shift, len(text))
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start < end:
            entities.append(
                MessageEntity(
                    type=_TYPES[tag],
                    offset=units(text[:start]),
                    length=units(text[start:end]),
                )
            )
    return text, entities
