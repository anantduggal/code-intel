"""Make a model's answer the JSON it was asked for.

A model's answer is almost JSON. A quoted ``\\x1b`` or ``\\d``, which JSON does not allow, makes a parser refuse the whole
of it, and a review would lose every finding for one bad character.
"""

from __future__ import annotations

import re

#: the escapes JSON knows, one for half a character only beside its other half; or else a backslash
_ESCAPE = re.compile(r'\\(u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u(?![dD][89a-fA-F])[0-9a-fA-F]{4}|["\\/bfnrt])|\\')


def plain_escapes(answer: str) -> str:
    """*answer* with each backslash that JSON does not know made a plain one, so that code quoted with it is read as
    written. So is the escape for half a character (``\\ud83d``): JSON reads it, and then nothing can print or send it."""
    return _ESCAPE.sub(lambda m: m[0] if m[1] else r"\\", answer or "")
