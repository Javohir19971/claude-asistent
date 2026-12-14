"""Rough Uzbek / Russian / English detection. Only a hint for Claude."""
from __future__ import annotations

import re
from typing import Optional

_CYRILLIC = re.compile(r"[Ѐ-ӿ]")
_LATIN = re.compile(r"[A-Za-zÀ-ɏ]")
_APOSTROPHES = "'ʻʼ’‘`´"

_UZ_CYRILLIC_WORDS = frozenset(
    """
    салом ассалому алайкум рахмат раҳмат яхши яхшимисиз яхшимисан нима нега қалесан қалайсиз
    калесан калайсиз йўқ йук бугун эртага кеча керак керакми хоп хўп бопти зўр зор ҳозир хозир
    кейин мен сен сиз биз каерда қаерда качон қачон бор борми булди бўлди майли ака опа укам
    """.split()
)

_UZ_LATIN_WORDS = frozenset(
    """
    salom assalomu alaykum rahmat raxmat yaxshi yaxshimisan yaxshimisiz nima nega qalesan qalaysan
    qalaysiz qayerda qayerdasan qayerga qachon bugun ertaga kecha kerak kerakmi xop hop bopti zor
    hozir keyin men sen siz biz yoq ha bor bormi boldi boladi bolmaydi mayli aka opa ukam uka
    nechchi necha qancha kim qanday qanaqa shu bilan uchun lekin ammo endi hali albatta
    """.split()
)

# Question and tense endings that English words do not have.
_UZ_SUFFIXES = (
    "misan", "misiz", "mizmi", "yapsan", "yapman", "yapti", "yapmiz", "asizmi", "ganman", "dingmi",
)

# o' / g' inside a word, but not the English dog's, who'd, who'll, o'clock.
_UZ_LETTER = re.compile(
    rf"o[{_APOSTROPHES}](?!(?:s|d|ll|re|ve|clock)\b)[a-z]"
    rf"|g[{_APOSTROPHES}](?!(?:s|d|ll|re|ve)\b)[a-z]"
    rf"|(?<![{_APOSTROPHES}a-z])[a-z]+g[{_APOSTROPHES}](?![a-z])",
    re.IGNORECASE,
)


def detect_language(text: str) -> Optional[str]:
    """Return "uz", "ru", "en", or None when there are no Latin or Cyrillic letters."""
    cyrillic = len(_CYRILLIC.findall(text))
    latin = len(_LATIN.findall(text))
    if not cyrillic and not latin:
        return None
    lowered = text.lower()

    if cyrillic > latin:
        if re.search("[ўқғҳ]", lowered):
            return "uz"
        words = re.findall(r"[Ѐ-ӿ]+", lowered)
        return "uz" if any(word in _UZ_CYRILLIC_WORDS for word in words) else "ru"

    if _UZ_LETTER.search(lowered):
        return "uz"
    words = re.findall(r"[a-z]+", re.sub(f"[{_APOSTROPHES}]", "", lowered))
    for word in words:
        if word in _UZ_LATIN_WORDS or word.endswith(_UZ_SUFFIXES):
            return "uz"
    return "en"
