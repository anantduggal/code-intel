"""Who uses a constant or a static of Rust, and who sets one: one link for a user and a constant, with all its lines."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from typing import Any

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import KnowledgeGraph, joined_places
from code_intel.models import Edge
from pipeline.languages.rust_fields import one_line

#: The kinds of an `Item` that stand for a constant or a static
CONSTANTS = frozenset({"const", "static", "assoc_const"})

# std's macros that take a format string -> the place of the argument that holds it, by their pages in the std documentation
_FORMAT_AT = {
    **dict.fromkeys(("format", "format_args", "print", "println", "eprint", "eprintln", "panic", "todo", "unimplemented", "unreachable"), 0),
    **dict.fromkeys(("write", "writeln", "assert", "debug_assert"), 1),
    **dict.fromkeys(("assert_eq", "assert_ne", "debug_assert_eq", "debug_assert_ne"), 2),
}  # fmt: skip
#: std's macros that take a string and read no names in it, by their pages in the std documentation
NO_FORMAT = frozenset({
    "assert_matches", "cfg", "compile_error", "concat", "concat_idents", "dbg", "debug_assert_matches", "env", "include", "include_bytes",
    "include_str", "matches", "option_env", "stringify", "thread_local", "vec",
})  # fmt: skip
# "format_string := text [ maybe_format text ] *", with width and precision as "count := parameter | integer" (std::fmt, Syntax). Before it
# what is no part of one: a brace that is written twice, and an escape such as \u{1F600}
_IN_TEXT = re.compile(
    r"\\u\{[^}]*\}|\\.|\{\{|\}\}"
    r"|\{\s*(?P<name>\w+)?\s*(?::(?:.?[<^>])?[+-]?\#?0?(?:(?P<width>\w+)\$|\d+)?(?:\.(?:(?P<precision>\w+)\$|\d+|\*))?[^{}]*)?\}",
    re.DOTALL,
)


def named_in_text(text: str) -> Iterator[tuple[str, int]]:
    """The names that a format string, as it is written, takes from the code around it, each with where it begins in the text."""
    raw = text.lstrip("b").startswith("r")
    for found in _IN_TEXT.finditer(text.replace("\\", "\0") if raw else text):
        for part in ("name", "width", "precision"):
            name = found.group(part)
            if name and not name[0].isdigit():
                yield name, found.start(part)


def format_string_at(macro: str) -> int | None:
    """Which argument of one of std's macros is a format string; None for a macro that is not one of them."""
    return _FORMAT_AT.get(macro.rsplit("::", 1)[-1])


class ConstantLinks:
    """The uses of constants, as they are met."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        self.graph = graph
        # (user, constant, kind) -> each place, a line and its column where that is known, and how sure it is
        self.places: dict[tuple[str, str, EdgeType], dict[tuple[int, int | None], float]] = defaultdict(dict)
        self.values: dict[tuple[str, str], set[tuple[int, str]]] = defaultdict(
            set
        )  # (user, constant) -> each line that sets it, and to what

    def add(self, user: str, target: str, at: tuple[int, int | None], *, value: str | None = None, sure: bool = True) -> None:
        """*user* names the constant, or sets it to *value*."""
        if user == target:
            return
        places = self.places[user, target, EdgeType.REFERENCES if value is None else EdgeType.WRITES]
        places[at] = max(places.get(at, 0.0), 1.0 if sure else MAY_RUN)
        if value is not None:
            self.values[user, target].add((at[0], one_line(value)))

    def publish(self) -> int:
        for (user, target, kind), places in self.places.items():
            surest = max(places.values())
            at = joined_places(((*place, sure) for place, sure in places.items()), below=surest)
            meta: dict[str, Any] = {"language": "rust", "call_line": at[0][0], "source_line": at[0][0]}
            if len(at[0]) > 1 and at[0][1] is not None:
                meta["call_at"] = at[0][:2]
            if at[1:]:
                meta["places"] = at
            if kind == EdgeType.WRITES:
                meta["values"] = [list(pair) for pair in sorted(self.values[user, target])]
            self.graph.add_edge(Edge(source_id=user, target_id=target, type=kind, confidence=surest, metadata=meta))
        return len(self.places)
