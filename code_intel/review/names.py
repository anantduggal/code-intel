"""A name as a reviewer writes it, found in the graph of one side of a change as the server finds it (:mod:`code_intel.mcp.resolve`).

A model writes what compilers and our own ids say: ``shop/cart.py:total``, ``Cart.total``, ``shop.cart.total``. The server's rules come first, on
a graph that is held in memory and not in a database. Three are of this file: a name with its module or its Go package in front, a place in a file,
and that ``cart.py:total`` is the function and not a method beside it."""

from __future__ import annotations

import json
import posixpath
import re
from collections import defaultdict
from functools import cached_property
from typing import TYPE_CHECKING, Any

from code_intel.constants import ASIDE_KINDS, DEFINITION_KINDS, GIVES_OUT, SCOPE_KINDS, VARIANTS, NodeKind
from code_intel.mcp.given_out import Given, names_given_out
from code_intel.mcp.resolve import _defined, elsewhere, resolve_symbol, without_number
from code_intel.mcp.serving import METADATA, QUALIFIED_NAME, ServingGraph
from code_intel.review.checks import qual_of, span
from search.symbols import normalize_name_query

if TYPE_CHECKING:
    from code_intel.review.checks import Index

_OF_ITSELF = frozenset({"self", "cls", "this"})
_AT_LINE = re.compile(r"(?P<file>.+?):(?P<line>\d+)")


class _Held(ServingGraph):
    """The graph of an :class:`Index`, as far as the search for a name asks one: the ids of a name, a node's row, a type's links."""

    def __init__(self, ix: Index) -> None:  # not the one above it: that reads a database
        self._ix = ix
        self._ids: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
        for n in ix.nodes.values():
            self._ids[n.name].append((n.id, str(n.kind)))

    def _called(self, name: str) -> list[tuple[str, str]]:
        return sorted(self._ids.get(name, ()))

    def find_node(self, node_id: str) -> list[Any] | None:
        if (node := self._ix.nodes.get(node_id)) is None:
            return None
        row: list[Any] = [node.id, node.name, *[None] * (METADATA - 1)]
        row[QUALIFIED_NAME] = node.qualified_name
        row[METADATA] = json.dumps(node.metadata) if node.metadata and VARIANTS in node.metadata else None  # all that is asked of it
        return row

    @cached_property
    def given_out(self) -> dict[str, list[Given]]:
        """The names that the modules of Rust give out, ``pub use``."""
        files = (n.metadata for n in self._ix.nodes.values() if n.kind == NodeKind.FILE and n.metadata and GIVES_OUT in n.metadata)
        return names_given_out([json.dumps(metadata) for metadata in files])

    def relations(self, sid: str, scope: object = None) -> dict[str, list[dict[str, Any]]]:
        out: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in self._ix.uses(sid):
            if (node := self._ix.nodes.get(e.target_id)) is not None:
                out[str(e.type)].append({"id": node.id, "name": node.name})
        return out


class Names:
    """The names of one side of a change."""

    def __init__(self, ix: Index) -> None:
        self._ix, self._graph = ix, _Held(ix)
        self._files = ix.walked | set(ix.snap.files)

    def find(self, asked: str) -> tuple[list[str], str]:
        """The ids of the definitions or fields that *asked* means, one where it is clear, and what else is to be said of it: where the file
        that it names does not define it, the file that does."""
        q = normalize_name_query(asked)
        if (at := _AT_LINE.fullmatch(q)) and (path := self.file(at["file"])):
            line = int(at["line"])
            around = [n for n in self._ix.by_file.get(path, []) if n.kind in SCOPE_KINDS and span(n)[0] <= line <= span(n)[1]]
            return ([min(around, key=lambda n: (span(n)[1] - span(n)[0], n.id)).id] if around else []), ""
        first, _, member = q.partition(".")
        if first in _OF_ITSELF and member:  # whose it is stands in the code around it and not in the name: all of that name
            of_that_name = [i for i, kind in self._graph._called(member) if kind in DEFINITION_KINDS | ASIDE_KINDS]
            return [
                i for i in of_that_name if "." in qual_of(i) and self._ix.nodes[i].kind != NodeKind.FUNCTION
            ], ""  # a function is no member
        found = resolve_symbol(q, self._graph, None)
        ids = [found.node_id] if found.node_id is not None else found.candidates
        said = found.message.strip() if ids else ""  # of what it found; without that it says that there is no such name
        if not ids and "." in q:  # with its module in front, as Python writes it: ``shop.cart.tax``
            ids = _defined(q, self._graph, None)
        every = len(ids)
        if ids := [i for i in ids if (node := self._ix.nodes.get(i)) is not None and node.kind in DEFINITION_KINDS | ASIDE_KINDS]:
            return self._just_this(q, ids), said if len(ids) == every == 1 else ""
        if there := elsewhere(q, self._graph, None):
            return [], there
        package, _, name = q.partition(".")
        named = [i for i, kind in self._graph._called(name.rpartition(".")[2]) if kind in DEFINITION_KINDS and qual_of(i) == name]
        return [i for i in named if self._package_of(self._ix.file_of(i)) == package], ""

    def _just_this(self, asked: str, ids: list[str]) -> list[str]:
        """``cart.py:total`` is the function of that file, and not a method ``total`` beside it: an id says it so. File by file, so that no file
        takes another's place. In Rust it is each version that the file has of it, whose number nobody asks for."""
        path, _, name = asked.partition(":")
        if not path or not name:
            return ids
        by_file: defaultdict[str, list[str]] = defaultdict(list)
        for i in ids:
            by_file[self._ix.file_of(i)].append(i)
        return [i for some in by_file.values() for i in ([one for one in some if name in (qual_of(one), without_number(one))] or some)]

    def _package_of(self, path: str) -> str:
        """In Go a file says of which package it is, and that name can be another one than its folder's."""
        lines = self._ix.snap.lines(path) if path.endswith(".go") else []
        return next((said[1] for line in lines if (said := re.match(r"package\s+(\w+)", line))), "")

    def defined(self, name: str) -> list[str]:
        """Everything that is defined by just this name."""
        return [i for i, kind in self._graph._called(name) if kind in DEFINITION_KINDS]

    def file(self, path: str) -> str | None:
        """The one file of the project that *path* names, whole or by its end."""
        return there[0] if len(there := self.files(path)) == 1 else None

    @cached_property
    def with_colon(self) -> list[str]:
        """The files that have a colon in their own names, the longest first."""
        return sorted((file for file in self._files if ":" in file), key=len, reverse=True)

    def files(self, path: str) -> list[str]:
        """The files that *path* names, however it is written (``./shop/cart.py``): the one that is called just so, or each that ends so. A bare word that something
        is defined by is none."""
        path = posixpath.normpath(path)
        if path in self._files and ("/" in path or "." in path or not self.defined(path)):
            return [path]
        return sorted(f for f in self._files if f.endswith(f"/{path}")) if "/" in path or "." in path else []
