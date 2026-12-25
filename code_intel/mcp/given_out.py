"""Follow a Rust path through the names that modules give out, ``pub use inner::Price``: `axum::Router` stands in `axum::routing`. The build says
what each module gives out (``pipeline/languages/rust_given_out.py``); nothing is guessed from the last name of a path."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterator
from typing import Any, NamedTuple

from code_intel.constants import GIVES_OUT, OTHER_CRATES, TO_ALL


class Given(NamedTuple):
    module: list[str]  # the module that gives the name out, from its crate on; for the name that a crate has for another one: nothing
    crate: str  # whose it is
    in_crate: bool  # only code of that crate may use it
    stands: list[str]  # the whole paths of what it is; a module's ends in ``::``


class Way(NamedTuple):
    """How far a path is known, and who asks: a name of ``pub(crate) use`` is one inside its own crate alone."""

    before: int | None  # so many names stand before the first one that is written; None: any
    known: int = 0  # so many of the names, from the first on, are where something stands
    crate: str | None = None  # the code of this crate asks; "" for that of another one, None where the path does not say


def names_given_out(files: list[str]) -> dict[str, list[Given]]:
    """By name, from the metadata of the files."""
    by_name: dict[str, list[Given]] = defaultdict(list)
    for file in files:
        for whom, modules in json.loads(file)[GIVES_OUT].items():
            for module, names in modules.items():
                path = module.split("::")
                for name, stands in names.items():
                    by_name[name].append(Given([] if whom == OTHER_CRATES else path, path[0], whom != TO_ALL, stands))
    return by_name


def standing_for(parts: list[Any], way: Way, given: dict[str, list[Given]]) -> Iterator[tuple[list[str], list[Any], Way]]:
    """Each way to put in the place of the first names of a path what stands under them: these names, the rest, and how to go on."""
    for end in range(len(parts), way.known, -1):
        first = parts[:end]
        if not isinstance(first[-1], str):
            continue
        for one in given.get(first[-1].rstrip("!"), ()):
            whole = [*one.module, first[-1]]
            before = len(whole) - end
            if whole[max(before, 0) :] != first or before < 0 or way.before not in (None, before):
                continue
            asks = way.crate if way.crate is not None else one.crate if before or not one.module else ""
            if one.in_crate and asks != one.crate:
                continue
            for path in one.stands:
                if parts[end:] or not path.endswith("::"):  # of a module only what is in it is a symbol
                    stands = path.removesuffix("::").split("::")
                    yield stands, parts[end:], Way(0, len(stands), asks)
