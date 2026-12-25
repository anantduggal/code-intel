"""Make a model's answer the JSON it was asked for.

A model's answer is almost JSON. A quoted ``\\x1b`` or ``\\d``, which JSON does not allow, makes a parser refuse the whole
of it, and a review would lose every finding for one bad character. So it would for the last bracket of a long answer, which a
model leaves out now and then. Whoever reads an answer reads it with :func:`object_of`.
"""

from __future__ import annotations

import json
import re
from typing import Any

#: the escapes JSON knows, one for half a character only beside its other half; or else a backslash
_ESCAPE = re.compile(r'\\(u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u(?![dD][89a-fA-F])[0-9a-fA-F]{4}|["\\/bfnrt])|\\')


def plain_escapes(answer: str) -> str:
    """*answer* with each backslash that JSON does not know made a plain one, so that code quoted with it is read as
    written. So is the escape for half a character (``\\ud83d``): JSON reads it, and then nothing can print or send it."""
    return _ESCAPE.sub(lambda m: m[0] if m[1] else r"\\", answer or "")


def object_of(answer: str) -> dict[str, Any] | None:
    """The JSON object that an answer holds, from its first "{" to its last "}": prose around it is allowed. None where there is none."""
    text = plain_escapes(answer)
    for said in (text, with_its_end(text)):
        found = re.search(r"\{.*\}", said, re.DOTALL)
        try:
            data = json.loads(found[0]) if found else None
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def with_its_end(answer: str) -> str:
    """*answer* with the brackets that are still open where it ends, if it ends with one that is closed. One that breaks off anywhere else, in a text,
    in a number or behind a comma, stays what it is, a cut one: nobody knows what it lacks."""
    open_, text, skip = list[str](), False, False
    for c in answer[max(answer.find("{"), 0) :]:
        if skip:
            skip = False
        elif text:
            skip, text = c == "\\", c != '"'
        elif c == '"':
            text = True
        elif c in "{[":
            open_.append("}" if c == "{" else "]")
        elif c in "}]" and open_:
            open_.pop()
    whole = answer.rstrip()
    return answer if text or not whole.endswith(("}", "]")) else whole + "".join(reversed(open_))
