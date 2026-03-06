from __future__ import annotations

import re

_CAMEL_SPLIT = re.compile(
    r"""
    (?<=[a-z])(?=[A-Z])        # camelCase boundary: aB -> a B
  | (?<=[A-Z])(?=[A-Z][a-z])   # consecutive caps: ABc -> A Bc (HTTPResponse -> HTTP Response)
  | (?<=[a-zA-Z])(?=[0-9])     # letter-to-digit: a1 -> a 1
  | (?<=[0-9])(?=[a-zA-Z])     # digit-to-letter: 1a -> 1 a
""",
    re.VERBOSE,
)


def tokenize(text: str) -> list[str]:
    """Tokenize text for BM25 indexing and querying.

    Splits on whitespace, underscores, dots, slashes, and camelCase boundaries.
    Preserves original unsplit tokens alongside splits. Lowercases everything.
    No stemming, no stop-word removal.
    """
    tokens: list[str] = []
    raw_parts = re.split(r"[\s._/\\]+", text)

    for part in raw_parts:
        if not part:
            continue
        lower_part = part.lower()

        sub_parts = _CAMEL_SPLIT.sub(" ", part).split()
        lower_subs = [s.lower() for s in sub_parts if s]

        if len(lower_subs) > 1:
            tokens.append(lower_part)
            tokens.extend(lower_subs)
        else:
            tokens.append(lower_part)

    return tokens
