from __future__ import annotations

from assistant.markup import parse


def spans(markup):
    text, entities = parse(markup)
    return text, [(e.type, text.encode("utf-16-le")[e.offset * 2 : (e.offset + e.length) * 2].decode("utf-16-le")) for e in entities]


def test_bold_and_quotes_become_entities():
    text, found = spans(
        "<b>🇭🇺 Vengriyada o‘qing</b>\n\nMatn.\n\n<blockquote><b>Narxi:</b>\n✅ $1500</blockquote>\n\nOxiri"
    )
    assert text == "🇭🇺 Vengriyada o‘qing\n\nMatn.\n\nNarxi:\n✅ $1500\n\nOxiri"
    assert found == [
        ("bold", "🇭🇺 Vengriyada o‘qing"),
        ("blockquote", "Narxi:\n✅ $1500"),
        ("bold", "Narxi:"),
    ]


def test_odd_markup_stays_safe():
    assert spans("a < b </b> <i>x</i>") == ("a < b  <i>x</i>", [])
    assert spans("<b>open") == ("open", [("bold", "open")])
    assert spans("<blockquote>\n\nq\n</blockquote>") == ("q", [("blockquote", "q")])
    assert spans("<b></b>x") == ("x", [])
