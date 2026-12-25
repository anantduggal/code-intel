"""Calls of Rust that lead to nobody knows where, and the methods of the project that each of them may mean.

`unsafe { node.as_ref().unlink() }`: where the type of a receiver is not known, the call has no link. But it is a call, and as long as one
stands in the project that may mean a method, nobody can say that the method is dead: it is suspected at most (`dead_code_unplaced`), with
the place of such a call as the reason. What a call may mean, by the language's rules:

- a method with its name and with as many arguments. A call by a path, `A::go(&a, 1)`, passes `self` as the first of them;
- where the type is known and has no such method, only a method of a trait: a project's trait can be implemented for `Vec<T>`, but nobody can
  write a method of `Vec` itself, nor can the method of one struct be called on another. Not so on a type that derefs to what is not known,
  such as `LazyLock` or a type of another crate.

What such a call by a dot is made on is kept on its file as far as it is known (`MadeOn`): when a method goes, `review` asks whose it was.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, NamedTuple

from code_intel.constants import NodeKind

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tree_sitter import Node as SyntaxNode

    from code_intel.graph import KnowledgeGraph
    from pipeline.languages.rust import Item

_TAKES_SELF = re.compile(r"\(\s*(?:&\s*(?:'\w+\s+)?)?(?:mut\s+)?self\b")


class UnplacedCall(NamedTuple):
    caller: str
    path: str
    line: int
    arguments: int | None  # None: any number, as `$($x),*` in a macro
    by_path: bool  # `Type::name(..)`, else `value.name(..)`
    of_a_trait: bool  # only a trait's method can be meant

    def may_mean(self, node_id: str, method: Item, *, takes_self: bool) -> bool:
        if node_id == self.caller or (self.of_a_trait and method.trait is None and not _is_declared_by_a_trait(method)):
            return False
        if not self.by_path and not takes_self:
            return False
        own = sum(name != "self" for name, _type in method.params)  # `self: Arc<Self>` stands among them
        return self.arguments is None or self.arguments == own + (self.by_path and takes_self)


@dataclass
class MadeOn:
    """What the calls without a link are made on: by file, name and line the types, written out (`CallTracer._written_out`); None where one is not known."""

    by_place: dict[tuple[str, str, int], set[str] | None] = field(default_factory=dict)

    def add(self, call: UnplacedCall, name: str, on: str | None) -> None:
        """One line can have several calls, and one call another type under another `cfg`: all of them have to be known."""
        place = call.path, name, call.line
        before = self.by_place.get(place, set())
        self.by_place[place] = None if before is None or on is None else before | {on}

    def keep(self, graph: KnowledgeGraph) -> None:
        """Write on each file ``made_on``: name -> type -> lines. A line that is not there has a call on nobody knows what, or none."""
        found: dict[str, dict[str, dict[str, list[int]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
        for (path, name, line), types in sorted(self.by_place.items(), key=lambda one: one[0]):
            for each in sorted(types or ()):
                found[path][name][each].append(line)
        for path, names in found.items():
            node = graph.get_node(f"{path}:{PurePosixPath(path).name}:{NodeKind.FILE}")
            if node is not None:
                node.metadata = {**(node.metadata or {}), "made_on": {name: dict(types) for name, types in names.items()}}


def opening_of(tokens: list[SyntaxNode], closing: int) -> int:
    """The place of the `<` that belongs to the `>` (or to the last of `>>`) at ``closing``; 0 where there is none."""
    depth = 0
    for k in range(closing, -1, -1):
        depth += {b">": 1, b">>": 2, b"<": -1, b"<<": -2}.get(tokens[k].text or b"", 0)
        if depth <= 0:
            return k
    return 0


def calls_in_tokens(unread: SyntaxNode, caller: str, path: str) -> Iterator[tuple[str, UnplacedCall]]:
    """Each `.name(..)`, `::name(..)` and `.name::<T>(..)` in tokens that nobody reads as Rust, by its name. A comment or a string is no call."""
    todo = [unread]
    while todo:
        tokens = todo.pop().children
        todo.extend(tokens)
        for i, token in enumerate(tokens):
            if token.type != "token_tree" or not (token.text or b"").startswith(b"("):
                continue
            k = i - 1
            if k >= 0 and tokens[k].type in (">", ">>"):  # a turbofish: back to its `<`
                k = opening_of(tokens, k) - 1
                k -= tokens[k].type == "::" if k >= 0 else 0
            if k < 1 or tokens[k].type != "identifier" or tokens[k - 1].type not in (".", "::"):
                continue
            name = (tokens[k].text or b"").decode()
            yield name, UnplacedCall(caller, path, tokens[k].start_point[0] + 1, None, tokens[k - 1].type == "::", of_a_trait=False)


def _is_declared_by_a_trait(method: Item) -> bool:
    return method.owner_item is not None and method.owner_item.kind == "trait"


def methods_they_may_mean(graph: KnowledgeGraph, items: dict[str, Item], calls: dict[str, set[UnplacedCall]]) -> dict[str, str]:
    """For each method that one of ``calls`` (by the name called) may mean, the reason why nobody can call it dead."""
    named: dict[str, list[tuple[str, Item]]] = defaultdict(list)
    for node_id, item in items.items():
        if item.kind == "method" and item.name in calls:
            named[item.name].append((node_id, item))
    reasons = {}
    for name, methods in named.items():
        in_order = sorted(calls[name], key=lambda call: (call.path, call.line))
        for node_id, item in methods:
            node = graph.get_node(node_id)
            takes_self = node is not None and _TAKES_SELF.match(node.parameters or "") is not None
            call = next((call for call in in_order if call.may_mean(node_id, item, takes_self=takes_self)), None)
            if call is not None:
                reasons[node_id] = f"{call.path}:{call.line} calls `{name}`, on what is not known: it may be this one"
    return reasons
