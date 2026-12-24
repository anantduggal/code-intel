"""A helper inside a function that becomes a variable, an import, a parameter: told only where Python fails without it."""

from __future__ import annotations

import re
from textwrap import indent
from typing import Any

import pytest

from code_intel.review.bound_again import lines_bound_again
from code_intel.review.engine import review
from code_intel.review.py_names import Module
from code_intel.review.removed_uses import _parsed

TOP = "def name_text(n):\n    return str(n)\n\n\ndef apply(fn, n):\n    return fn(n)\n\n\n"
HELPER = "def text(n):\n    return str(n)\n"
NOTE = "def note(n):\n    return text(n)\n"
STORE = "text = name_text\n"
BOTH = NOTE + "return [text(r) for r in rows] + [note(r) for r in rows]\n"
DIRECT = "return text(rows[0])\n"


def hints(body: str, given: str = "rows", before: str = "") -> str:
    return f"{TOP}{before}def hints({given}):\n{indent(body, '    ')}"


def closure(rest: str) -> tuple[str, str]:
    return hints(HELPER + NOTE + "result = note(1)\nreturn result\n"), hints(rest)


#: What the function was and what it is, by what stands in the helper's place.
CASES = {
    "a variable": (hints(HELPER + BOTH), hints(STORE + BOTH)),
    "an import": (hints(HELPER + BOTH), hints("from builtins import str as text\n" + BOTH)),
    "a lambda": (hints(HELPER + BOTH), hints("text = lambda n: str(n)\n" + BOTH)),
    "a lambda that calls itself": (hints(HELPER + BOTH), hints("text = lambda n: str(n) if n < 2 else text(n - 1)\n" + BOTH)),
    "a parameter": (hints(HELPER + BOTH), hints(BOTH, "rows, text=name_text")),
    "a parameter that is a text": (hints(HELPER + BOTH), hints(BOTH, "rows, text='abc'")),
    "a parameter that is all the others": (hints(HELPER + BOTH), hints(BOTH, "rows, *text")),
    "a name of the file": (hints(HELPER + BOTH), hints(BOTH, before=STORE + "\n\n")),
    "a class": (hints(HELPER + BOTH), hints("class text(str):\n    pass\n" + BOTH)),
    "a name for a name": (hints(HELPER + BOTH), hints("make = name_text\ntext = make\n" + BOTH)),
    "a name of Python's": (hints("def len(items):\n    return 1\nreturn len(rows)\n"), hints("return len(rows)\n")),
    "the same, set later": (hints("def len(items):\n    return 1\nreturn len(rows)\n"), hints("return len(rows)\nlen = name_text\n")),
    "nothing": (hints(HELPER + BOTH), hints(BOTH)),
    "a helper of another function": (hints(HELPER + BOTH), hints(BOTH, before="def other():\n" + indent(HELPER, "    ") + "\n\n")),
    "a module": (hints(HELPER + DIRECT), hints("import string as text\n" + DIRECT)),
    "None": (hints(HELPER + DIRECT), hints("text = None\n" + DIRECT)),
    "a number": (hints(HELPER + DIRECT), hints("text = 3\n" + DIRECT)),
    "a number that is only read": (hints(HELPER + DIRECT), hints("text = 3\nreturn text\n")),
    "only its type": (hints(HELPER + DIRECT), hints("text: object\n" + DIRECT)),
    "a store after the use": (hints(HELPER + DIRECT), hints(DIRECT + STORE)),
    "what a call gives, which is a function": (hints(HELPER + DIRECT), hints("text = apply(lambda f: f, name_text)\n" + DIRECT)),
    "a method of an object": (hints(HELPER + DIRECT), hints("text = '{}'.format\n" + DIRECT)),
    "one of two": (hints(HELPER + DIRECT), hints("text = name_text if rows else str\n" + DIRECT)),
    "a store in each branch": (hints(HELPER + DIRECT), hints("if rows:\n    text = name_text\nelse:\n    text = str\n" + DIRECT)),
    "a branch that ends": (hints(HELPER + DIRECT), hints("if rows:\n    text = name_text\nelse:\n    return 0\n" + DIRECT)),
    "an import with a way back": (
        hints(HELPER + DIRECT),
        hints("try:\n    from nowhere import text\nexcept ImportError:\n    text = str\n" + DIRECT),
    ),
    "an import whose failure is passed over": (
        hints(HELPER + DIRECT),
        hints("try:\n    from nowhere import text\nexcept ImportError:\n    pass\n" + DIRECT),
    ),
    "a store in a with": (hints(HELPER + DIRECT), hints("with open('/dev/null') as f:\n    text = name_text\n" + DIRECT)),
    "a store in a with that goes on": (
        hints(HELPER + DIRECT),
        hints("import contextlib\nwith contextlib.suppress(ValueError):\n    int('a')\n    text = name_text\n" + DIRECT),
    ),
    "a loop over functions": (hints(HELPER + DIRECT), hints("for text in (name_text,):\n    return text(rows[0])\n")),
    "the variable of a loop that never ran": (hints(HELPER + DIRECT), hints("for text in ():\n    pass\n" + DIRECT)),
    "a comprehension over functions": (hints(HELPER + DIRECT), hints("return [text(r) for r in rows for text in (name_text,)]\n")),
    "a number from a library": (hints(HELPER + DIRECT), hints("from math import pi as text\n" + DIRECT)),
    "a module from a library": (hints(HELPER + DIRECT), hints("from os import path as text\n" + DIRECT)),
    "a function from a library": (hints(HELPER + DIRECT), hints("from math import ceil as text\n" + DIRECT)),
    "a name for a name that comes later": (hints(HELPER + DIRECT), hints("text = make\nmake = name_text\n" + DIRECT)),
    "a name of the file that is set at its end": (hints(HELPER + BOTH), hints(BOTH) + "\n\n" + STORE),
    "taken as a default before it is there": (
        hints(HELPER + "def note(x=text):\n    return x(1)\n" + DIRECT),
        hints("def note(x=text):\n    return x(1)\n" + STORE + DIRECT),
    ),
    "a store in a branch": (hints(HELPER + DIRECT), hints("if not rows:\n    text = name_text\n" + DIRECT)),
    "a store that is taken back": (hints(HELPER + DIRECT), hints(STORE + "del text\n" + DIRECT)),
    "a store after the call of what uses it": closure(NOTE + "result = note(1)\n" + STORE + "return result\n"),
    "a store after that was handed on": closure(NOTE + "result = apply(note, 1)\n" + STORE + "return result\n"),
    "a store before the call of what uses it": closure(NOTE + STORE + "result = note(1)\nreturn result\n"),
    "a store before that is handed on": closure(NOTE + STORE + "result = apply(note, 1)\nreturn result\n"),
    "a store before what uses it": closure(STORE + NOTE + "result = note(1)\nreturn result\n"),
}


def outcome(source: str) -> object:
    scope: dict[str, Any] = {}
    exec(source, scope)
    try:
        return scope["hints"]([1])
    except (NameError, TypeError) as exc:
        return type(exc)


def test_it_is_told_where_python_fails_and_nowhere_else(git_repo):
    """Each case is a file of one change, with a name of its own for the helper."""
    repo = git_repo("shop")
    named = {case: "len" if "Python" in case or "same" in case else f"text{n}" for n, case in enumerate(CASES)}
    files = {case: f"case_{n}.py" for n, case in enumerate(CASES)}
    for step in (0, 1):
        for case, sources in CASES.items():
            repo.write(files[case], re.sub(r"\btext\b", named[case], sources[step]))
        if not step:
            repo.commit("start")
    fails = {files[case] for case, (_, now) in CASES.items() if isinstance(outcome(now), type)}
    told = {e.path for f in review(repo.path).findings if f.rule == "removed-still-referenced" for e in f.evidence}
    assert all(not isinstance(outcome(was), type) for was, _ in CASES.values())
    assert {c for c in CASES if files[c] in told} == {c for c in CASES if files[c] in fails} and len(fails) == 21


@pytest.mark.parametrize(
    ("body", "all_have"),
    [
        ("text = name_text\nif rows:\n    return text(1)\n", True),
        ("text = other = name_text\nreturn text(1)\n", True),
        ("text, other = name_text, 1\nreturn text(1)\n", True),
        ("text = rows\nreturn text(1)\n", True),  # it fails, and not since the helper went: what a value is, is not asked
        ("text = str(rows)\nreturn text(1)\n", True),
        ("text = [1]\nreturn text(1)\n", False),
        ("return text\ntext = 1\n", False),
        ("text = name_text\nreturn text(1)\ndel text\n", True),
        ("for r in rows:\n    text = name_text\nreturn text(1)\n", False),
        ("for r in rows:\n    if r:\n        text = name_text\n    else:\n        continue\n    text(r)\n", True),
        ("text = name_text\nfor r in rows:\n    text(r)\n    del text\n", False),
        ("while (text := name_text):\n    return text(1)\n", True),
        ("if text := name_text:\n    return text(1)\nreturn text\n", True),
        ("match rows:\n    case [text]:\n        return text(1)\n", True),
        ("match rows:\n    case [text]:\n        pass\nreturn text(1)\n", False),
        ("match rows:\n    case [text]:\n        pass\n    case _:\n        text = str\nreturn text(1)\n", True),
        ("try:\n    text = name_text\nexcept ValueError as text:\n    pass\nreturn text(1)\n", False),
        ("try:\n    text = name_text\nexcept ValueError:\n    raise\nreturn text(1)\n", True),
        ("try:\n    text = name_text\nfinally:\n    text(1)\n", False),
        ("return list(map(lambda r: text(r), rows))\ntext = name_text\n", False),
        ("note = lambda r: text(r)\ntext = name_text\nreturn note(1)\n", True),
        ("def note():\n    return text()\ndef both():\n    return note()\nboth()\ntext = name_text\nreturn note()\n", False),
        ("def note():\n    return text()\ndef both():\n    return note()\ntext = name_text\nreturn both()\n", True),
        ("@apply\ndef note():\n    return text()\ntext = name_text\nreturn note()\n", False),
        ("global text\ntext = name_text\nreturn text(1)\n", False),
        ("def note(text: str):\n    return text(1)\nreturn note\n", False),
        ("def note(text):\n    return text(1)\nreturn note\n", True),
        ("text = make\nmake = 1\nreturn text\n", False),
    ],
)
def test_a_use_has_something_on_every_way_to_it(body, all_have):
    module = _parsed("hints.py", hints(body))
    assert isinstance(module, Module)
    lines = lines_bound_again(module, "hints", "text", lambda _by, _name: False)
    assert lines == (set(range(9, 10 + body.count("\n"))) if all_have else set())


@pytest.mark.parametrize("ring", [["a", "b"], ["a", "b", "c"]], ids=" ".join)
def test_files_that_import_the_name_from_each_other_do_not_end_the_review(git_repo, ring):
    repo = git_repo("shop")
    repo.write("hints.py", hints(HELPER + DIRECT))
    repo.commit("start")
    repo.write("hints.py", hints("from a import text\n" + DIRECT))
    for name, next_one in zip(ring, [*ring[1:], ring[0]], strict=True):
        repo.write(f"{name}.py", f"from {next_one} import text\n")
    assert review(repo.path).findings is not None


def test_a_text_can_name_it():
    module = _parsed("hints.py", hints("text = name_text\nreturn text(1), 'text'\n"))
    assert isinstance(module, Module) and lines_bound_again(module, "hints", "text", lambda _by, _name: False) == {9, 10}
