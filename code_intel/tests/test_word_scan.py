"""The optional scanner must preserve the Python token stream and cache policy."""

import pytest

from search import tokenizer


@pytest.mark.parametrize(
    "text",
    [
        "",
        "___ \0 -/+\n",
        "HTTP2Order_42__aB...HTTP2Order_42__aB",
        "café\u0301\u200dİD_١² / 商品１２ 🛒 cart_𐐀x",
        "\ud800_a\udfffZ\0_",
        "a" * 96 + "." + "B" * 97,
    ],
)
def test_dispatch_and_fallback_preserve_order_and_duplicates(text, monkeypatch):
    expected = tokenizer._tokenize_python(text)
    assert tokenizer.tokenize(text) == expected
    monkeypatch.setattr(tokenizer, "_scan", None)
    assert tokenizer.tokenize(text) == expected


def test_long_words_bypass_identifier_cache(monkeypatch):
    cached = []
    monkeypatch.setattr(tokenizer, "_identifier", lambda word: cached.append(word) or (word,))
    tokenizer.tokenize("a" * 96 + " " + "b" * 97)
    assert cached == ["a" * 96]


def test_splitter_error_reaches_caller(monkeypatch):
    def fail(word):
        raise ValueError(word)

    monkeypatch.setattr(tokenizer, "_identifier", fail)
    with pytest.raises(ValueError, match="orders"):
        tokenizer.tokenize("orders")


def test_all_unicode_word_boundaries_match_python():
    for start in range(0, 0x110000, 4096):
        text = "".join(map(chr, range(start, start + 4096)))
        assert tokenizer.tokenize(text) == tokenizer._tokenize_python(text)
