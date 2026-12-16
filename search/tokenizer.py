"""Identifier-aware tokenizer for BM25, used the same way on documents and queries.

Text is split into words at anything that is not a letter, digit or underscore, so punctuation never sticks to a
word (``file,`` and ``file`` are the same token).  Each word yields, lowercased:

- the whole word (``get_user_name``, ``httpresponse``), so exact identifiers match exactly;
- its snake_case parts (``get``, ``user``, ``name``);
- the camelCase parts of each of those (``HTTPResponse`` -> ``http``, ``response``; ``utf8`` -> ``utf``, ``8``).

No stemming and no stop words.
"""

from __future__ import annotations

import re
from functools import lru_cache

#: Recorded with every BM25 index; an index built with another version is flagged for a rebuild.
TOKENIZER_VERSION = "ident-v1"

_WORD_SPLIT = re.compile(r"\W+")

_CAMEL_SPLIT = re.compile(
    r"""
    (?<=[a-z])(?=[A-Z])        # camelCase boundary: aB -> a B
  | (?<=[A-Z])(?=[A-Z][a-z])   # consecutive caps: ABc -> A Bc (HTTPResponse -> HTTP Response)
  | (?<=[a-zA-Z])(?=[0-9])     # letter-to-digit: a1 -> a 1
  | (?<=[0-9])(?=[a-zA-Z])     # digit-to-letter: 1a -> 1 a
""",
    re.VERBOSE,
)


def _split_word(word: str) -> tuple[str, ...]:
    whole = word.lower()
    parts = []
    for piece in word.split("_"):
        if piece:
            parts.append(piece.lower())
            camel = _CAMEL_SPLIT.sub(" ", piece).split()
            if len(camel) > 1:
                parts.extend(p.lower() for p in camel)
    if not parts:  # only underscores
        return ()
    return (whole, *(part for part in parts if part != whole))


# Keep large literals out of the bounded identifier cache.
_identifier = lru_cache(maxsize=65_536)(_split_word)


def tokenize(text: str) -> list[str]:
    """Emit whole words and their snake_case and camelCase parts, in order."""
    tokens: list[str] = []
    for word in _WORD_SPLIT.split(text):
        if word:
            tokens.extend(_identifier(word) if len(word) <= 96 else _split_word(word))
    return tokens
