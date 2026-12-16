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


def _camel_parts(part: str) -> list[str]:
    return [p.lower() for p in _CAMEL_SPLIT.sub(" ", part).split()]


def tokenize(text: str) -> list[str]:
    """Tokens of ``text``: each word whole, then its snake_case and camelCase parts (see the module docstring)."""
    tokens: list[str] = []
    for word in _WORD_SPLIT.split(text):
        if not word:
            continue
        whole = word.lower()
        snake = [p for p in word.split("_") if p]
        if not snake:  # only underscores
            continue
        parts: list[str] = []
        for piece in snake:
            parts.append(piece.lower())  # __init__ -> init
            camel = _camel_parts(piece)
            if len(camel) > 1:
                parts.extend(camel)
        tokens.append(whole)
        tokens.extend(p for p in parts if p != whole)
    return tokens
