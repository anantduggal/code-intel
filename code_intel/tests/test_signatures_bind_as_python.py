"""``bind`` against Python itself: each kind of call of each kind of function is really made."""

from __future__ import annotations

from itertools import chain, combinations, product

import pytest

from code_intel.review.signatures import CallSite, Signature, bind

BY_PLACE_ALONE = ["", "a, /", "a=0, /", "a, b=0, /"]
EITHER_WAY = ["", "c", "c=0", "c, d", "c, d=0"]
MORE = ["", "*", "*rest"]
BY_NAME_ALONE = ["", "k", "k=0"]
OTHERS = ["", "**others"]
NAMES = ["a", "c", "d", "k", "other"]


def _written() -> list[str]:
    found = []
    for parts in product(BY_PLACE_ALONE, EITHER_WAY, MORE, BY_NAME_ALONE, OTHERS):
        first, second, more, by_name, _ = parts
        if (more == "*") != bool(by_name and more != "*rest") or ("=" in first and second and "=" not in second.split(",")[0]):
            continue  # a bare * stands before a name alone; no parameter without a default behind one with
        found.append(f"({', '.join(filter(None, parts))})")
    return found


def _some(names: list[str], most: int) -> list[tuple[str, ...]]:
    return list(chain.from_iterable(combinations(names, n) for n in range(most + 1)))


CALLS = [
    CallSite(by_place, names, star, dstar, line=1)
    for by_place in range(4)
    for names in _some(NAMES, 2)
    for star in (False, True)
    for dstar in (False, True)
]


def _python_can(function, call: CallSite) -> bool:
    """Whether there is anything in the call's spreads with which Python makes it."""
    for more in range(5 if call.star else 1):
        for names in _some([name for name in NAMES if name not in call.keywords], len(NAMES)) if call.dstar else [()]:
            try:
                function(*range(call.n_positional + more), **dict.fromkeys([*call.keywords, *names]))
            except TypeError:
                continue
            return True
    return False


@pytest.mark.parametrize("written", _written())
def test_a_call_binds_where_python_can_make_it(written: str) -> None:
    space: dict = {}
    exec(f"def function{written}: ...", space)
    signature = Signature.parse(written)
    assert signature is not None
    assert [call for call in CALLS if (bind(signature, call) == []) != _python_can(space["function"], call)] == []
