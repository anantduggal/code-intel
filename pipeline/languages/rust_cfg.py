"""Whether two pieces of Rust code can stand in one build, by the `cfg`s that they stand under.

`#[cfg(feature = "ai")] fn setup()` never calls what is there under `#[cfg(not(feature = "ai"))]`. What the options mean to each other is said by
the Rust Reference, "Conditional compilation": a target has one system, one architecture and so on, `unix` is `target_family = "unix"`, and `windows`
the same for Windows. A feature turns on those that Cargo.toml lists for it. Everything else may hold together with anything.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache

_COMMENT = re.compile(r'("[^"]*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
_TOKEN = re.compile(r'\s*(r?#*"[^"]*"#*|[A-Za-z_]\w*|[(),=])')
_ONE_VALUE = frozenset(
    {"target_os", "target_arch", "target_env", "target_endian", "target_pointer_width", "target_vendor", "target_abi", "panic"}
)
_QUOTES = re.compile(r'^r?#*"|"#*$')
# The systems whose targets are all of the family "unix" (`rustc --print cfg --target` for each of `rustc --print target-list`, Rust 1.100).
UNIX = frozenset(
    """
    aix android cygwin dragonfly emscripten espidf freebsd fuchsia haiku hurd illumos ios l4re linux lynxos178 macos managarm netbsd nto nuttx
    openbsd qnx qurt redox rtems solaris tvos visionos vita vxworks watchos
    """.split()
)
_MOST = 4_000  # steps for one question, after which the answer is "may be": ten options take 2,047 at most

Option = tuple[str, str, str]  # whose it is ("" for the target's), its name, its value ("" for none)
_Holds = Callable[[Mapping[Option, bool]], bool | None]  # None: what the build is known to be does not say
_TEST_OF_ANOTHER: Option = ("another crate", "test", "")
Gates = tuple[str, tuple[str, ...]]  # a package, and the `cfg(..)`s of something in it, all of which hold


def can_hold_together(one: Gates, other: Gates, features: Mapping[str, Mapping[str, frozenset[str]]], *, apart: bool = False) -> bool:
    """Whether some build has both. ``features``: package -> feature -> those that it turns on. ``apart``: the one is of the tests of a crate,
    and the other is of a crate that they use, which is built without `cfg(test)`."""
    if not other[1] or not (one[1] or apart):
        return True
    read = [_read(one[0], gate) for gate in one[1]] + [_read(other[0], gate, apart=apart) for gate in other[1]]
    read.sort(key=lambda each: len(each[1]))
    todo: list[dict[Option, bool]] = [{_TEST_OF_ANOTHER: False} if apart else {}]
    for _step in range(_MOST):
        if not todo:
            return False
        known = todo.pop()
        answers = [holds(known) for holds, _options in read]
        if False in answers or not _is_a_build(known, features):
            continue  # whatever the options that are still open say
        if None not in answers:
            return True
        option = min(read[answers.index(None)][1] - known.keys())
        todo += ({**known, option: False}, {**known, option: True})
    return bool(todo)


def _is_a_build(build: Mapping[Option, bool], features: Mapping[str, Mapping[str, frozenset[str]]]) -> bool:
    on = [option for option, value in build.items() if value]
    named = [name for _package, name, _value in on]
    if any(named.count(name) > 1 for name in _ONE_VALUE):
        return False
    systems = {value for _package, name, value in on if name == "target_os"}
    families = {value for _package, name, value in on if name == "target_family"}
    if {"unix", "windows"} <= families:
        return False
    family = "unix" if systems & UNIX else "windows" if "windows" in systems else None
    if family is not None and (build.get(("", "target_family", family)) is False or families & ({"unix", "windows"} - {family})):
        return False
    return not any(
        build.get((package, "feature", more)) is False
        for package, name, value in on
        if name == "feature"
        for more in features.get(package, {}).get(value, ())
    )


@lru_cache(maxsize=4096)
def _read(package: str, gate: str, *, apart: bool = False) -> tuple[_Holds, frozenset[Option]]:
    """A `cfg(..)` as a question to a build, and the options that it asks for. ``apart``: its `test` is not the one of who asks."""
    tokens = [m[1] for m in _TOKEN.finditer(_COMMENT.sub(lambda m: m[1] or " ", gate))]
    options: set[Option] = set()
    at = 0

    def predicate() -> _Holds:
        nonlocal at
        name = tokens[at] if at < len(tokens) else ""
        at += 1
        if tokens[at : at + 1] == ["("]:
            at += 1
            parts: list[_Holds] = []
            while at < len(tokens) and tokens[at] != ")":
                if tokens[at] == ",":
                    at += 1
                    continue
                parts.append(predicate())
            at += 1
            if name == "any":
                return lambda build: _one_of([part(build) for part in parts], True)
            if name == "not":
                return lambda build: None if (all_of := _one_of([part(build) for part in parts], False)) is None else not all_of
            return lambda build: _one_of([part(build) for part in parts], False)  # `all`, and the `cfg` itself
        value = ""
        if tokens[at : at + 1] == ["="]:
            value = _QUOTES.sub("", tokens[at + 1]) if at + 1 < len(tokens) else ""
            at += 2
        if name in ("unix", "windows") and not value:
            name, value = "target_family", name
        if name in ("true", "false"):
            return lambda _build: name == "true"
        option = ("" if name.startswith("target_") or name == "panic" else package, name, value)
        if apart and option == (package, "test", ""):
            option = _TEST_OF_ANOTHER
        options.add(option)
        return lambda build: build.get(option)

    return predicate(), frozenset(options)


def _one_of(answers: list[bool | None], settles: bool) -> bool | None:
    """What `any` (one that is true settles it) or `all` (one that is false) is, as far as its parts are known."""
    return settles if settles in answers else None if None in answers else not settles


def features_of(table: object) -> dict[str, frozenset[str]]:
    """The `[features]` of a Cargo.toml: each with those of the same package that it turns on, directly or not."""
    if not isinstance(table, dict):
        return {}
    direct = {
        name: {f for f in turns_on if isinstance(f, str) and f in table} for name, turns_on in table.items() if isinstance(turns_on, list)
    }
    out = {}
    for name in direct:
        found: set[str] = set()
        todo = [name]
        while todo:
            for more in _new(direct.get(todo.pop(), ()), found):
                found.add(more)
                todo.append(more)
        out[name] = frozenset(found)
    return out


def _new(names: Iterable[str], known: set[str]) -> list[str]:
    return [name for name in names if name not in known]
