"""The head of an `impl` that gives a type methods of its own, `impl<T: Copy> Cell<T>`: what its parameters have to be, and the arguments of the type."""

from __future__ import annotations

import re
from typing import NamedTuple

STD = ("std", "core", "alloc")
#: The `;` of `[u8; 4]`, which ends nothing: the text of a file has this in its place (rust_crate_source.py).
WITHIN = "\x00"
#: What an impl can ask of a parameter that nearly each type meets, or that stable Rust lets nobody choose (an allocator).
_MET = frozenset({"Sized", "Send", "Sync", "Unpin", "UnwindSafe", "RefUnwindSafe", "Any", "Allocator", "AllocatorClone"})


class Method(NamedTuple):
    has_self: bool  # False: only a path calls it, `Arc::strong_count(&a)`
    takes: tuple[bool, ...] | None
    since: tuple[int, ...] = ()
    is_sure: bool = True  # False: a `cfg` or a macro decides whether it is there


class Head(NamedTuple):
    """`impl<K: Hash, V> HashMap<K, V, RandomState>`"""

    params: dict[str, tuple[str, ...]]  # what each type parameter has to be
    args: tuple  # what is written for each argument of the type, as `parse_type` gives it
    is_open: bool = False  # it asks for more than for a parameter to be something


class Impl(NamedTuple):
    head: Head
    methods: dict[str, Method]


def head_of(text: str) -> Head:
    from pipeline.languages.rust_calls import parse_type  # a cycle: that module asks this one

    rest = re.sub(r"\s*(<|::)\s*", r"\1", " ".join(text.replace(WITHIN, ";").split())).removeprefix("impl").strip()
    generics = ""
    if rest.startswith("<"):
        end = closing(rest)
        generics, rest = rest[1:end], rest[end + 1 :].strip()
    of, *conditions = re.split(r"\bwhere\b", rest, maxsplit=1)
    of = of.strip()
    params, is_open = dict[str, tuple[str, ...]](), False
    for part in parts_of(generics):
        name, _is, asked = part.partition(":")
        params[name.split("=")[0].strip().removeprefix("const ")] = () if name.startswith("const ") else _bounds(asked)
    for part in parts_of("".join(conditions)):
        name, _is, asked = part.partition(":") if "::" not in part.split(": ")[0] else part.partition(": ")
        if name.strip() in params:
            params[name.strip()] += _bounds(asked)
        else:
            is_open |= bool(_bounds(asked))
    if of.startswith("["):
        return Head(params, (parse_type(of[1:-1].split(";")[0]),), is_open)
    begin = of.find("<")
    if not re.match(r"[\w:]+<", of):
        return Head(params, (), is_open)
    return Head(params, tuple(_argument(text) for text in parts_of(of[begin + 1 : begin + closing(of[begin:])])), is_open)


def _bounds(text: str) -> tuple[str, ...]:
    """`Eq + std::hash::Hash + ?Sized`: the traits that somebody has to have, by their last name."""
    names = (re.match(r"(?:\w*::)*(\w+)", part.strip()) for part in re.split(r"\+(?![^<(]*[>)])", text))
    return tuple(name[1] for name in names if name is not None and name[1] not in _MET)


def _argument(text: str):
    """What a head writes for an argument; `&T` keeps its `&`, which `parse_type` leaves out."""
    from pipeline.languages.rust_calls import parse_type  # a cycle: that module asks this one

    return ("behind", parse_type(text)) if text.startswith(("&", "*")) else parse_type(text)


def parts_of(text: str) -> list[str]:
    """What stands between the commas, without a lifetime."""
    found, depth, begin = [], 0, 0
    for at, letter in enumerate(text + ","):
        depth += (letter in "<([") - (letter in ")]" or (letter == ">" and text[at - 1] != "-"))
        if letter == "," and depth == 0:
            found.append(text[begin:at].strip())
            begin = at + 1
    return [part for part in found if part and not part.startswith("'")]


def closing(text: str) -> int:
    """Where the `<` that a text begins with is closed."""
    depth = 0
    for at, letter in enumerate(text):
        depth += (letter == "<") - (letter == ">" and text[at - 1] != "-")
        if depth == 0:
            return at
    return len(text) - 1
