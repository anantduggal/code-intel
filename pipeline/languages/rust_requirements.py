"""Whether a locked version is one that a Cargo.toml asks for (The Cargo Book, "Specifying Dependencies"): a Cargo.lock from the user's folder can be of
another branch than the commit that it is read for."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import NamedTuple

_NUMBER = r"0|[1-9]\d*"
_PRE = r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?"
_VERSION = re.compile(rf"({_NUMBER})\.({_NUMBER})\.({_NUMBER}){_PRE}")
_ASKED = re.compile(rf"(\^|~|=|>=|<=|>|<)?\s*({_NUMBER}|[*xX])(?:\.({_NUMBER}|[*xX]))?(?:\.({_NUMBER}|[*xX]))?{_PRE}")
_CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"  # so each lock names it, whatever index cargo asks


class _Version(NamedTuple):
    numbers: tuple[int, int, int]
    is_released: bool  # a pre-release comes before its release
    pre: tuple[tuple[bool, int, str], ...]


def _version(numbers: tuple[int, int, int], pre: str | None) -> _Version:
    parts = (pre or "").split(".") if pre else []
    return _Version(numbers, not pre, tuple((not part.isdigit(), int(part) if part.isdigit() else 0, part) for part in parts))


def _next(numbers: tuple[int, ...]) -> tuple[int, int, int]:
    """The first version behind all that begin with these numbers."""
    major, minor, patch = (*numbers[:-1], numbers[-1] + 1, 0, 0)[:3]
    return major, minor, patch


def _holds(asked: re.Match[str], version: _Version) -> bool:
    operator, pre = asked[1] or "^", asked[5]
    written = [part for part in asked.group(2, 3, 4) if part is not None]
    numbers = tuple(int(part) for part in written if part.isdigit())
    if len(numbers) < len(written):  # `1.2.*`
        operator = "=" if asked[1] is None else operator
    if not numbers:
        return True
    major, minor, patch = (*numbers, 0, 0)[:3]
    least, behind = _version((major, minor, patch), pre), _version(_next(numbers), None)
    if operator == ">=":
        return version >= least
    if operator == "<":
        return version < least
    is_whole = len(numbers) == 3
    if operator == ">":
        return version > least if is_whole else version >= behind
    if operator == "<=":
        return version <= least if is_whole else version < behind
    if operator == "=":
        return version == least if is_whole else least <= version < behind
    if operator == "~":
        return least <= version < _version(_next(numbers[:2]), None)
    first = next((i for i, number in enumerate(numbers) if number), len(numbers) - 1)
    return least <= version < _version(_next(numbers[: first + 1]), None)


def _is_written_right(asked: re.Match[str], is_alone: bool) -> bool:
    """`*` stands by itself, no number comes behind a wildcard, and a pre-release has all three numbers before it."""
    parts = [part for part in asked.group(2, 3, 4) if part is not None]
    known = [part.isdigit() for part in parts]
    return (
        known == sorted(known, reverse=True) and (known[0] or (is_alone and asked[1] is None)) and (asked[5] is None or known == [True] * 3)
    )


def fits(asked: str, version: str) -> bool:
    """Whether a version meets a requirement, `>=1.2, <2`, `0.4`, `~1.1`, `1.*`. One that cannot be read is met by none."""
    of = _VERSION.fullmatch(version)
    all_asked = [_ASKED.fullmatch(each.strip()) for each in asked.split(",")]
    if of is None or not all(each is not None and _is_written_right(each, len(all_asked) == 1) for each in all_asked):
        return False
    numbers = int(of[1]), int(of[2]), int(of[3])
    this = _version(numbers, of[4])
    # a pre-release is taken only where one of the same version is asked for
    is_asked = this.is_released or any(each is not None and each[5] and each.group(2, 3, 4) == of.group(1, 2, 3) for each in all_asked)
    return is_asked and all(each is not None and _holds(each, this) for each in all_asked)


def is_of_crates_io(locked: tuple[str, str]) -> bool:
    """Whether a package in a lock, its version and its source, is one of cargo's own registry."""
    return locked[1] == _CRATES_IO


def is_asked_for(said: Mapping[str, object], version: str) -> bool:
    """Whether a locked package of crates.io is the one that a dependency asks for. ``said``: what the Cargo.toml says of it."""
    requirement = said.get("version")
    return (
        isinstance(requirement, str)
        and fits(requirement, version)
        and said.keys().isdisjoint({"git", "path", "registry", "registry-index"})
    )
