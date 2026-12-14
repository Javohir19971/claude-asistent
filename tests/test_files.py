from __future__ import annotations

import io
import json
import zipfile
from datetime import date

import openpyxl
import pytest
from aiogram.types import Document
from PIL import Image

from assistant import files
from assistant.files import FileProblem, read_document
from assistant.inbox import ANALYZE, FILE_PIECE_CHARS, _pieces

from .test_inbox import buttons, burst, make, owner_message, press  # noqa: F401

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def word(body, prefix=""):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        xml = f"{prefix}<w:document {W}><w:body>{body}</w:body></w:document>"
        archive.writestr("word/document.xml", xml)
    return output.getvalue()


def paragraph(*runs):
    return "<w:p>" + "".join(f"<w:r><w:t>{run}</w:t></w:r>" for run in runs) + "</w:p>"


def excel():
    book = openpyxl.Workbook()
    book.active.title = "Koreya"
    book.active.append(["Universitet", "IELTS", "Kontrakt", "Muddat", None])
    book.active.append(["Daejin", 5.5, 1500.0, date(2027, 1, 15)])
    hidden = book.create_sheet("Maxfiy")
    hidden.append(["yashirin"])
    hidden.sheet_state = "hidden"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def pdf(text):
    stream = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    data, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return data + (
        b"xref\n0 6\n0000000000 65535 f \n%strailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF"
        % (table, len(data))
    )


def scan():
    output = io.BytesIO()
    Image.new("RGB", (50, 50)).save(output, "PDF")
    return output.getvalue()


class FakeBot:
    def __init__(self, data, failures=0):
        self.data, self.failures = data, failures

    async def download(self, document):
        if self.failures:
            self.failures -= 1
            raise ConnectionResetError
        return io.BytesIO(self.data)


async def read(name, data, size=None, failures=0):
    document = Document(file_id="1", file_unique_id="1", file_name=name, file_size=size)
    return await read_document(FakeBot(data, failures), document)


async def test_formats():
    cell = "<w:tc>" + paragraph("IELTS") + "</w:tc><w:tc>" + paragraph("5.5") + "</w:tc>"
    body = paragraph("Daejin ", "granti") + f"<w:tbl><w:tr>{cell}</w:tr></w:tbl>" + paragraph()
    assert await read("a.docx", word(body)) == "Daejin granti\nIELTS | 5.5"
    assert await read("a.XLSX", excel()) == (
        "# Koreya\nUniversitet | IELTS | Kontrakt | Muddat\nDaejin | 5.5 | 1500 | 2027-01-15"
    )
    assert await read("a.pdf", pdf("Daejin 40% grant")) == "Daejin 40% grant"
    assert await read("a.txt", "Салом".encode("cp1251")) == "Салом"


@pytest.mark.parametrize(
    ("name", "data", "size", "reason"),
    [
        ("a.doc", b"", None, ".docx"),
        ("a.pdf", b"", 30 * 1024 * 1024, "20 MB"),
        ("a.pdf", b"not a pdf", None, "ochib bo'lmadi"),
        ("a.docx", b"not a zip", None, "ochib bo'lmadi"),
        ("a.xlsx", word(""), None, "ochib bo'lmadi"),
        ("a.pdf", scan(), None, "skaner"),
        ("a.docx", word(paragraph("x"), "<!DOCTYPE x>"), None, "tuzilishi"),
    ],
)
async def test_problems(name, data, size, reason):
    with pytest.raises(FileProblem, match=reason):
        await read(name, data, size)


async def test_zip_bomb(monkeypatch):
    monkeypatch.setattr(files, "MAX_UNPACKED_BYTES", 100)
    with pytest.raises(FileProblem, match="katta"):
        await read("a.docx", word(paragraph("x" * 1000)))


async def test_download_is_repeated(monkeypatch):
    async def sleep(_):
        return None

    monkeypatch.setattr(files.asyncio, "sleep", sleep)
    assert await read("a.txt", b"ok", failures=2) == "ok"
    with pytest.raises(FileProblem, match="yuklab"):
        await read("a.txt", b"ok", failures=3)


def test_pieces():
    text = "\n".join(f"qator {number}" for number in range(3000))
    pieces = _pieces(text)
    assert "\n".join(pieces) == text
    assert max(map(len, pieces)) <= FILE_PIECE_CHARS
    assert "".join(_pieces("x" * 20_000)) == "x" * 20_000


async def test_a_document_is_collected_and_analyzed(make, monkeypatch):  # noqa: F811
    async def fake(bot, document):
        if document.file_name == "b.pdf":
            raise FileProblem("parol bilan himoyalangan")
        return "Daejin | 5.5\n+998 90 123 45 67"

    monkeypatch.setattr("assistant.inbox.read_document", fake)
    h = make(json.dumps({"topics": [{"title": "Daejin", "facts": "- IELTS 5.5"}]}))
    first = {"file_id": "1", "file_unique_id": "1", "file_name": "a.xlsx"}
    second = {"file_id": "2", "file_unique_id": "2", "file_name": "b.pdf"}
    await burst(
        h,
        owner_message(1, sender=None, document=first, caption="Yangi narxlar"),
        owner_message(2, sender=None, document=second),
    )
    status = h.session.sent[-1]
    assert "1 ta fayl o'qildi" in status.text and "b.pdf: parol" in status.text
    await press(h, ANALYZE)
    prompt = h.generator.calls[0][1]
    assert "[employee] Yangi narxlar\n[file] Daejin | 5.5\n[phone]" in prompt
    assert buttons(h.session.sent[-1]) == ["inbox:post"]


async def test_one_document_alone(make, monkeypatch):  # noqa: F811
    async def fake(bot, document):
        return "Daejin"

    monkeypatch.setattr("assistant.inbox.read_document", fake)
    h = make()
    document = {"file_id": "1", "file_unique_id": "1", "file_name": "a.pdf"}
    await burst(h, owner_message(1, sender=None, document=document))
    assert "1 ta xabar yig'ildi" in h.session.sent[-1].text
    assert h.generator.calls == []
