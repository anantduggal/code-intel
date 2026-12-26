"""Make a model's answer the JSON it was asked for.

A model's answer is almost JSON. A quoted ``\\x1b`` or ``\\d``, which JSON does not allow, makes a parser refuse the whole
of it, and a review would lose every finding for one bad character. So it would for the last bracket of a long answer, which a
model leaves out now and then. Whoever reads an answer reads it with :func:`object_of`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any, NamedTuple

#: the escapes JSON knows, one for half a character only beside its other half; or else a backslash
_ESCAPE = re.compile(r'\\(u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u(?![dD][89a-fA-F])[0-9a-fA-F]{4}|["\\/bfnrt])|\\')

#: Where an object or a list of them begins: prose can have brackets of its own.
_BEGINS = re.compile(r'\{\s*["}]|\[\s*\{')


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


def closes_a_row(answer: str) -> bool:
    """Whether :func:`object_of` reads an answer only because it ends with a bracket inside of a row of a list: nobody knows what that row lacks."""
    text = plain_escapes(answer).rstrip()
    return len(with_its_end(text)) - len(text) > 2 and object_of(answer) is not None


def repaired(answer: str) -> tuple[str, bool]:
    """What can be read, as JSON, of an answer that :func:`object_of` makes nothing of, and whether that is all of it. A closing bracket that is missing is put in where one
    around it closes, or at the end. Of one that is cut off it is all up to the last row that is closed; "" where there is none. No word is added."""
    one = _walked(plain_escapes(answer))
    if one.text and not one.is_broken and _loaded(one.text) is not None:
        return one.text, True
    return next((text for text in one.finished if _loaded(text) is not None), ""), False


def _loaded(text: str) -> object:
    try:
        return json.loads(text)
    except ValueError:
        return None


class _Walked(NamedTuple):
    """An answer that cannot be read as it is."""

    text: str = ""  # with each closing bracket that it lacks; "" where that is not enough, or not known
    finished: Sequence[str] = ()  # up to each row of its lists and to the end of each list, the longest first
    is_broken: bool = False


def _walked(text: str) -> _Walked:
    """The first object, or list of objects, in *text* that is not right as it stands. One that is right stands in the prose before the answer, or is one that nobody
    has to repair."""
    begins = _BEGINS.search(text)
    while begins is not None:
        one = _closed(text[begins.start() :])
        if one is not None:
            return one
        data, end = json.JSONDecoder().raw_decode(text, begins.start())
        if isinstance(data, list) or any(isinstance(value, list) for value in data.values()):
            break
        begins = _BEGINS.search(text, end)
    return _Walked()


def _closed(text: str) -> _Walked | None:
    """The object or the list that *text* begins with. A bracket that is still open is closed where one around it is, and at the end; None where none is missing."""
    out, open_, ends = list[str](), list[str](), list[tuple[int, str]]()
    is_text, skip, lacks, behind = False, False, False, ""
    of_a_row = 2 if text[0] == "{" else 1  # so many are open behind a row of a list of the answer
    for at, c in enumerate(text, 1):
        if is_text:
            skip, is_text = c == "\\" and not skip, skip or c != '"'
        elif c == '"':
            is_text = True
        elif c in "{[":
            open_.append("}" if c == "{" else "]")
        elif c in "}]":
            if c not in open_:
                break  # it closes nothing: what comes before it is all that is sure
            while open_[-1] != c:
                lacks = True
                out.append(open_.pop())
            open_.pop()
            out.append(c)
            if len(open_) <= of_a_row:
                ends.append((len(out), "".join(reversed(open_))))
            if not open_:
                behind = text[at:].lstrip()
                break
            continue
        out.append(c)
    whole = "".join(out)
    finished = [whole[:at] + rest for at, rest in reversed(ends)]
    if open_:
        is_bracket = at == len(text) and not is_text and whole.rstrip().endswith(("}", "]"))
        return _Walked(whole.rstrip() + "".join(reversed(open_)) if is_bracket else "", finished, not is_bracket or len(open_) > of_a_row)
    if lacks:
        goes_on = behind.startswith(("}", "]", ","))  # then one bracket closed more than it should have
        return _Walked("" if goes_on else whole, finished, goes_on)
    return _Walked(whole, finished) if _loaded(whole) is None else None
