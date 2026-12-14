"""Text of documents that the owner sends: PDF, Word, Excel and plain text.

The files may come from anyone, so sizes are limited and nothing in them is executed.
"""
from __future__ import annotations

import asyncio
import io
import logging
import zipfile
from datetime import date, datetime
from pathlib import PurePath
from typing import Any, Callable, Dict, List
from xml.etree import ElementTree

import openpyxl
import pypdf
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Document

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 20 * 1024 * 1024  # what Telegram lets a bot download
MAX_UNPACKED_BYTES = 150 * 1024 * 1024
MAX_TEXT = 200_000
MAX_PDF_PAGES = 300
READ_SECONDS = 60
DOWNLOAD_ATTEMPTS = 3

_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class FileProblem(Exception):
    """The message is shown to the owner, in Uzbek."""


def extension(document: Document) -> str:
    return PurePath(document.file_name or "").suffix.lower()


def is_document(document: Document) -> bool:
    """False for pictures, archives and the like, which are not worth an explanation."""
    return extension(document) in _READERS or extension(document) in _OLD_FORMATS


async def read_document(bot: Bot, document: Document) -> str:
    kind = extension(document)
    if kind in _OLD_FORMATS:
        raise FileProblem(f"eski format, uni {_OLD_FORMATS[kind]} qilib saqlab yuboring")
    if (document.file_size or 0) > MAX_FILE_BYTES:
        raise FileProblem("20 MB dan katta")
    data = await _download(bot, document)
    try:
        text = await asyncio.wait_for(asyncio.to_thread(_READERS[kind], data), READ_SECONDS)
    except FileProblem:
        raise
    except asyncio.TimeoutError:
        raise FileProblem("o'qish juda uzoq davom etdi") from None
    except Exception as error:  # damaged files fail in many different ways
        log.warning("Cannot read a %s file: %s", kind, type(error).__name__)
        raise FileProblem("ochib bo'lmadi, fayl buzilgan yoki parolli bo'lishi mumkin") from error
    text = text.replace("\x00", "").strip()
    if not text:
        raise FileProblem("ichida matn topilmadi (skaner qilingan rasm bo'lishi mumkin)")
    return text[:MAX_TEXT]


async def _download(bot: Bot, document: Document) -> bytes:
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            stream = await bot.download(document)
            return stream.read() if stream else b""
        except (TelegramAPIError, OSError, asyncio.TimeoutError) as error:
            log.warning("Download attempt %s failed: %s", attempt, type(error).__name__)
            if attempt < DOWNLOAD_ATTEMPTS:
                await asyncio.sleep(2 * attempt)
    raise FileProblem("Telegramdan yuklab bo'lmadi, qaytadan yuboring")


def _check_archive(data: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_BYTES:
            raise FileProblem("juda katta")


def _read_pdf(data: bytes) -> str:
    reader = pypdf.PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise FileProblem("parol bilan himoyalangan")
    parts: List[str] = []
    size = 0
    for page in reader.pages[:MAX_PDF_PAGES]:
        parts.append(page.extract_text() or "")
        size += len(parts[-1])
        if size > MAX_TEXT:
            break
    return "\n".join(parts)


def _read_word(data: bytes) -> str:
    _check_archive(data)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        xml = archive.read("word/document.xml")
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:  # never in real files; used for attacks
        raise FileProblem("fayl tuzilishi noto'g'ri")
    body = ElementTree.fromstring(xml).find(f"{_WORD}body")
    return "\n".join(_word_blocks(body)) if body is not None else ""


def _word_blocks(parent: ElementTree.Element) -> List[str]:
    lines = []
    for child in parent:
        if child.tag == f"{_WORD}p":
            lines.append(_word_text(child))
        elif child.tag == f"{_WORD}tbl":
            for row in child.iter(f"{_WORD}tr"):
                cells = [" ".join(_word_text(c).split()) for c in row.findall(f"{_WORD}tc")]
                lines.append(" | ".join(cells))
        elif child.tag in (f"{_WORD}sdt", f"{_WORD}sdtContent"):
            lines += _word_blocks(child)
    return [line for line in lines if line.strip(" |")]


def _word_text(element: ElementTree.Element) -> str:
    parts = []
    for node in element.iter():
        if node.tag == f"{_WORD}t":
            parts.append(node.text or "")
        elif node.tag in (f"{_WORD}tab", f"{_WORD}br", f"{_WORD}p"):
            parts.append(" ")
    return "".join(parts).strip()


def _read_excel(data: bytes) -> str:
    _check_archive(data)
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    lines: List[str] = []
    size = 0
    try:
        for sheet in book.worksheets:
            if sheet.sheet_state != "visible":
                continue
            lines.append(f"# {sheet.title}")
            for row in sheet.iter_rows(values_only=True):
                cells = [_cell(value) for value in row]
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    lines.append(" | ".join(cells))
                    size += len(lines[-1])
                if size > MAX_TEXT:
                    return "\n".join(lines)
    finally:
        book.close()
    return "\n".join(lines) if size else ""


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        value = value.date() if value.time() == datetime.min.time() else value
    if isinstance(value, date):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).split())


def _read_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


_READERS: Dict[str, Callable[[bytes], str]] = {
    ".pdf": _read_pdf,
    ".docx": _read_word,
    ".xlsx": _read_excel,
    ".xlsm": _read_excel,
    ".txt": _read_text,
    ".csv": _read_text,
}
_OLD_FORMATS = {".doc": ".docx", ".rtf": ".docx", ".odt": ".docx", ".xls": ".xlsx", ".ods": ".xlsx"}
