"""Deterministic review checks over two graph snapshots and the diff between them.

Every check reads facts, not guesses: the CALLS / IMPORTS / EXTENDS edges of the base and head graphs, the exact
line map of the diff, the parameter lists the parser stored, and the dead-code and test flags of the build.
Each finding carries the location of every site it is about (``path:line``) and the graph fact that put it there.
"""

from __future__ import annotations

import ast
import difflib
import re
import textwrap
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Collection, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache, partial
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import TYPE_CHECKING

from tree_sitter import Parser, Tree

from code_intel.constants import BUILTIN_BLOCKLIST, RUNS, USED_ON_VALUE, EdgeType, NodeKind
from code_intel.graph import CONFIDENT, each_call, places_of, sure_places
from code_intel.models import Edge, Node, is_property
from code_intel.review.async_contracts import check_async_contracts
from code_intel.review.coverage import Coverage
from code_intel.review.go_breaks import removed_from_go, sides
from code_intel.review.go_uses import lost_to, new_signature, refused, type_stays
from code_intel.review.libraries import RULE_PACKS, own_names
from code_intel.review.linemap import Diff, FileDiff
from code_intel.review.model import IN_A_REPORT, ChangedSymbol, Evidence, Finding
from code_intel.review.python_sites import Sources
from code_intel.review.signatures import (
    SIGNATURE_KEEPING_DECORATORS,
    CallSite,
    Signature,
    _FileCalls,
    bind,
    breaking_changes,
    call_sites,
    decorator_base,
    index_calls,
)
from code_intel.review.snapshot import Snapshot
from code_intel.review.written import ONLY_BEHIND, Does, _grammar, declared, does, language_of
from pipeline.languages.of_file import as_text_says, as_written, is_python, suffix
from pipeline.source import parse_python, python_literal
from pipeline.ts_fields import _of_a_body, description_owner
from pipeline.ts_file_walker import is_ts

if TYPE_CHECKING:
    from code_intel.advanced.graphview import MemoryView
    from code_intel.advanced.tests_for import SelectedTest, Selector
    from code_intel.review.describe import Ancestry
    from code_intel.review.drift import SiblingIndex
    from code_intel.review.go_uses import GoUses
    from code_intel.review.names import Names
    from code_intel.review.removed_uses import Use, Verdict, _Head
    from code_intel.review.ways.meant import Meant
    from code_intel.review.ways.relying import Words
    from pipeline.languages.go_surface import Surface

SYMBOL_KINDS = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.COMPONENT, NodeKind.HOOK,
                          NodeKind.INTERFACE, NodeKind.TYPE_ALIAS, NodeKind.ENUM})
HEADER_TYPE_KINDS = (NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS)
REF_EDGES = (EdgeType.CALLS, EdgeType.IMPORTS, EdgeType.EXTENDS, EdgeType.IMPLEMENTS, EdgeType.USES_TYPE)
#: The other edges by which code uses code: it renders a component, uses a hook, hands a function on, asks an address, routes to a handler.
#: They stand apart from :data:`REF_EDGES`, which the checks walk; :meth:`Index.used_by` gives both.
OTHER_USES = (
    EdgeType.RENDERS,
    EdgeType.USES_HOOK,
    EdgeType.REFERENCES,
    EdgeType.CALLS_ENDPOINT,
    EdgeType.ROUTES_TO,
    EdgeType.READS,
    EdgeType.WRITES,
)
#: What a change reaches: along these a break can travel.
REACHES = (*REF_EDGES, EdgeType.RENDERS, EdgeType.USES_HOOK)
# A hub is a function whose change reaches more call sites than most in ITS OWN repository (hub_threshold): its
# fan-in is in the repository's top decile of the functions that have a caller, and more than one. The bar is read
# from the repository under review, so it moves with it: a small library's hubs have a few callers, a large service's
# many. No bar is taken from another repository.
HUB_FLOOR = 2  # callers: a function with one caller is no hub in any repository
# Names too common to search for as text: a textual match says nothing.
_COMMON_NAMES = frozenset({"get", "set", "run", "main", "call", "init", "load", "save", "read", "write", "open",
                           "close", "update", "add", "remove", "delete", "create", "parse", "format", "process",
                           "handle", "execute", "start", "stop", "reset", "clear", "copy", "value", "name", "data",
                           "items", "keys", "values", "append", "extend", "pop", "join", "split", "send", "emit"})
_RECEIVER_TIERS = {"receiver_method"}
_TEST_FOLDERS = ("tests", "test", "testing")
_TEST_PREFIX = "test_"
_TEST_SUFFIXES = ("_test.py", "_test.go", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")
_TEST_SUPPORT = "conftest.py"
TEST_SEARCH_EXCLUDES = (
    *(f":(exclude,glob)**/{folder}/**" for folder in _TEST_FOLDERS),
    f":(exclude,glob)**/{_TEST_PREFIX}*",
    *(f":(exclude,glob)**/*{ending}" for ending in _TEST_SUFFIXES),
    f":(exclude,glob)**/{_TEST_SUPPORT}",
)


@lru_cache(maxsize=1 << 16)  # asked of each line that a search finds, and thousands of them stand in one file
def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    return (any(part in _TEST_FOLDERS for part in p.parts[:-1]) or p.name.startswith(_TEST_PREFIX)
            or p.name.endswith(_TEST_SUFFIXES) or p.name == _TEST_SUPPORT)


#: Decorators that make a function an entry point, by what calls it: a framework, not code the graph can see.
_ENTRY_DECORATORS = (
    ("route handler", re.compile(r"\.(route|get|post|put|patch|delete|head|options|websocket|api_route)\b|\bapi_view\b")),
    ("CLI command", re.compile(r"\.(command|group)\b|^(command|group)\b|\bclick\.(command|group)\b")),
    ("task", re.compile(r"\b(task|shared_task|periodic_task|scheduled_job|cron|job)\b")),
    ("event handler", re.compile(r"\b(subscribe|subscriber|listener|consumer|receiver|on_event|on_message)\b")),
)


def entry_point(ix: Index, sid: str) -> str:
    """What kind of entry point *sid* is (``route handler``, ``CLI command``, ``task``, ``event handler``), or "".

    A framework calls an entry point, and its tests reach it through a test client or a wrapper, so the graph's count
    of its callers and tests says nothing: "0 callers" there means unknown, never none."""
    if ix.routes.get(sid):
        return "route handler"
    node = ix.symbols.get(sid)
    for kind, rx in _ENTRY_DECORATORS:
        if node is not None and any(rx.search(d) for d in node.decorators or []):
            return kind
    return ""


def qual_of(node_id: str) -> str:
    parts = node_id.rsplit(":", 2)
    return parts[1] if len(parts) == 3 else node_id


def is_named(node_id: str, name: str) -> bool:
    """Whether *name*, with or without its owners, names the node: ``Cart.total`` is ``shop.Cart.total``, and never
    ``WishCart.total``, which only ends with the same letters."""
    return f".{qual_of(node_id)}".endswith(f".{name}")


def class_id_of(method: Node) -> str | None:
    q = qual_of(method.id)
    if "." not in q:
        return None
    return f"{method.file_path}:{q.rsplit('.', 1)[0]}:{NodeKind.CLASS}"


@dataclass
class Index:
    """Lookups over one snapshot's graph."""

    snap: Snapshot
    nodes: dict[str, Node] = field(default_factory=dict)
    symbols: dict[str, Node] = field(default_factory=dict)
    incoming: dict[str, list[Edge]] = field(default_factory=lambda: defaultdict(list))
    outgoing: dict[str, list[Edge]] = field(default_factory=lambda: defaultdict(list))
    other_in: dict[str, list[Edge]] = field(default_factory=lambda: defaultdict(list))  # of OTHER_USES, by their target
    _other_out: dict[str, list[Edge]] | None = None
    #: called method -> its calls on a value that nothing types: shown as possible, and no finding or count stands on one
    may_call: dict[str, list[Edge]] = field(default_factory=lambda: defaultdict(list))
    by_file: dict[str, list[Node]] = field(default_factory=lambda: defaultdict(list))
    _by_qual: dict[tuple[str, str], list[Node]] | None = None
    _by_name: dict[str, list[Node]] | None = None
    routes: dict[str, list[Node]] = field(default_factory=lambda: defaultdict(list))  # handler -> what routes to it
    siblings: SiblingIndex | None = None
    walked: set[str] = field(default_factory=set)
    frameworks: frozenset[str] = frozenset()
    _hub_min: int | None = None
    _calls_ast: dict[str, _FileCalls] = field(default_factory=dict)
    _fan_in: dict[str, int] = field(default_factory=dict)
    _spans: dict[str, list[tuple[int, int, Node]]] = field(default_factory=dict)
    _made_on: dict[str, dict[str, dict[int, set[str]]]] = field(default_factory=dict)
    _view: MemoryView | None = None
    _selector: Selector | None = None
    _selected: dict[str, list[SelectedTest]] = field(default_factory=dict)
    _pending: list[Edge] = field(default_factory=list)
    _group_lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    @property
    def by_name(self) -> dict[str, list[Node]]:
        if self._by_name is None:
            with self._group_lock:
                if self._by_name is None:
                    names: dict[str, list[Node]] = defaultdict(list)
                    for node in self.symbols.values():
                        names[node.name].append(node)
                    self._by_name = names
        return self._by_name

    @property
    def by_qual(self) -> dict[tuple[str, str], list[Node]]:
        if self._by_qual is None:
            with self._group_lock:
                if self._by_qual is None:
                    qualified: dict[tuple[str, str], list[Node]] = defaultdict(list)
                    for node in self.symbols.values():
                        qualified[qual_of(node.id), str(node.kind)].append(node)
                    self._by_qual = qualified
        return self._by_qual

    @property
    def other_out(self) -> dict[str, list[Edge]]:
        if self._other_out is None:
            with self._group_lock:
                if self._other_out is None:
                    outgoing: dict[str, list[Edge]] = defaultdict(list)
                    for edge in self._pending:
                        outgoing[edge.source_id].append(edge)
                    self._other_out = outgoing
                    self._pending.clear()
        return self._other_out

    def spans_in(self, path: str) -> list[tuple[int, int, Node]]:
        """The first and the last line of each symbol of a file, its decorators with it; kept, for a name can stand in thousands of its lines."""
        if path not in self._spans:
            self._spans[path] = [(own_span(n, self.snap)[0], span(n)[1], n) for n in self.by_file.get(path, []) if n.start_line]
        return self._spans[path]

    @classmethod
    def of(cls, snap: Snapshot, *, defer: bool = False) -> Index:
        ix = cls(snap)
        nodes, symbols, walked, by_file = ix.nodes, ix.symbols, ix.walked, ix.by_file
        incoming, outgoing, may_call = ix.incoming, ix.outgoing, ix.may_call
        other_in, pending, routes = ix.other_in, ix._pending, ix.routes
        refs, others, kinds = frozenset(REF_EDGES), frozenset(OTHER_USES), frozenset(SYMBOL_KINDS)
        imported: set[str] = set()
        for n in snap.graph.iter_nodes():
            nodes[n.id] = n
            if n.kind == NodeKind.FILE:
                walked.add(n.file_path)
            elif n.kind == NodeKind.EXTERNAL_MODULE:
                imported.add(n.name.partition("/")[0].partition(".")[0])
            elif n.kind in kinds:
                symbols[n.id] = n
                by_file[n.file_path].append(n)
        # A framework may also import itself. Only consumers need its checks.
        imported.intersection_update(pack.library for pack in RULE_PACKS)
        if imported:
            ix.frameworks = frozenset(imported.difference(own_names(ix.walked)))
        for e in snap.graph.iter_edges():
            if e.type == EdgeType.CALLS and e.source_id == e.target_id:
                continue
            if (e.metadata or {}).get("resolution_tier") == USED_ON_VALUE:
                may_call[e.target_id].append(e)
            elif e.type in refs:
                incoming[e.target_id].append(e)
                outgoing[e.source_id].append(e)
            elif e.type in others and e.source_id in nodes:
                other_in[e.target_id].append(e)
                pending.append(e)  # grouping other_in again would reorder interleaved targets
                if e.type == EdgeType.ROUTES_TO:
                    routes[e.target_id].append(nodes[e.source_id])
        if not defer:
            # Prepared sides share complete lookups across revisions.
            _ = ix.by_name, ix.by_qual, ix.other_out
        return ix

    def made_on(self, name: str) -> dict[str, dict[int, set[str]]]:
        """Of the calls of a name in Rust that lead to no definition, by file and line, the types that they are made on (`rust_unplaced.MadeOn`)."""
        if name not in self._made_on:
            self._made_on[name] = {}
            for n in self.nodes.values():
                if n.kind == NodeKind.FILE and (types := ((n.metadata or {}).get("made_on") or {}).get(name)):
                    there = self._made_on[name][n.file_path] = defaultdict(set)
                    for each, lines in types.items():
                        for line in lines:
                            there[line].add(each)
        return self._made_on[name]

    @cached_property
    def _ends(self) -> tuple[list[Edge], dict[str, list[int]], dict[str, list[int]]]:
        """Every link of the graph, and by what it goes to and by what it comes from the places where it stands there."""
        links, into, out_of = list(self.snap.graph.iter_edges()), defaultdict[str, list[int]](list), defaultdict[str, list[int]](list)
        for at, e in enumerate(links):
            into[e.target_id].append(at)
            out_of[e.source_id].append(at)
        return links, into, out_of

    def links_into(self, *ids: str) -> list[Edge]:
        """Every link to one of these, of any kind, in the order of the graph."""
        links, into, _ = self._ends
        return [links[at] for at in sorted({at for sid in ids for at in into.get(sid, ())})]

    def links_out_of(self, *ids: str) -> list[Edge]:
        """Every link from one of these, of any kind, in the order of the graph."""
        links, _, out_of = self._ends
        return [links[at] for at in sorted({at for sid in ids for at in out_of.get(sid, ())})]

    def links_of(self, *ids: str) -> list[Edge]:
        """Every link that one of these has, at either end, once, in the order of the graph."""
        links, into, out_of = self._ends
        return [links[at] for at in sorted({at for sid in ids for ends in (into, out_of) for at in ends.get(sid, ())})]

    @cached_property
    def place(self) -> dict[str, int]:
        """The place of each symbol in the graph."""
        return {sid: at for at, sid in enumerate(self.nodes)}

    @cached_property
    def _header_types(self) -> dict[str, tuple[dict[str, list[Node]], tuple[Node, ...]]]:
        """Types named in headers, grouped in graph order once per requested name on this side."""
        return {}

    def types_for_header(self, name: str, path: str) -> Sequence[Node]:
        """All eligible local types, or the single eligible type if the name is unambiguous elsewhere."""
        if name not in self._header_types:
            by_file: defaultdict[str, list[Node]] = defaultdict(list)
            for node in self.by_name.get(name, ()):
                if node.kind in HEADER_TYPE_KINDS and not self.is_test(node):
                    by_file[node.file_path].append(node)
            sole_file = next(iter(by_file.values())) if len(by_file) == 1 else ()
            self._header_types[name] = by_file, tuple(sole_file) if len(sole_file) == 1 else ()
        files, sole_type = self._header_types[name]
        return files.get(path, sole_type)

    @cached_property
    def _in_file(self) -> dict[str, list[Node]]:
        found: defaultdict[str, list[Node]] = defaultdict(list)
        for n in self.nodes.values():
            found[n.file_path].append(n)
        return found

    def in_files(self, paths: Iterable[str]) -> list[Node]:
        """Everything that these files define, their fields and constants and the files with it, in the order of the graph."""
        return sorted((n for path in {*paths} for n in self._in_file.get(path, ())), key=lambda n: self.place[n.id])

    @cached_property
    def named(self) -> dict[str, list[Node]]:
        """Everything by its name, fields, constants and files with it."""
        found: defaultdict[str, list[Node]] = defaultdict(list)
        for n in self.nodes.values():
            found[n.name].append(n)
        return found

    @cached_property
    def defined_in(self) -> dict[str, str]:
        """A definition -> the type, or the file, that has it."""
        return {e.target_id: e.source_id for e in self.snap.graph.get_edges(EdgeType.DEFINES)}

    @cached_property
    def names(self) -> Names:
        """What finds a definition by the name that somebody writes."""
        from code_intel.review.names import Names  # the server's modules, which no check needs

        return Names(self)

    def used_by(self, sid: str) -> list[Edge]:
        """Every edge to *sid*, a component that is rendered and a function that is handed on, too."""
        return [*self.incoming.get(sid, ()), *self.other_in.get(sid, ())]

    def uses(self, sid: str) -> list[Edge]:
        """Every edge from *sid*, as :meth:`used_by`."""
        return [*self.outgoing.get(sid, ()), *self.other_out.get(sid, ())]

    def callers(self, sid: str) -> list[Edge]:
        """The edges of what runs *sid*: a call, a component that renders it, a hook's user. Who only hands it on is none."""
        return [e for e in self.used_by(sid) if e.type in RUNS and e.source_id != sid]

    def fan_in(self, sid: str) -> int:
        if sid not in self._fan_in:
            self._fan_in[sid] = len({e.source_id for e in self.callers(sid)})
        return self._fan_in[sid]

    def caller_files(self, sid: str) -> set[str]:
        return {self.file_of(e.source_id) for e in self.callers(sid)}

    def file_of(self, nid: str) -> str:
        n = self.nodes.get(nid)
        return n.file_path if n is not None else nid.rsplit(":", 2)[0]

    def calls_index(self, path: str) -> _FileCalls:
        if path not in self._calls_ast:
            self._calls_ast[path] = index_calls("\n".join(self.snap.lines(path)))
        return self._calls_ast[path]

    @cached_property
    def fields_by_name(self) -> dict[str, list[Node]]:
        """The fields of the classes and types, which are no symbols: ``by_name`` has none of them."""
        found: dict[str, list[Node]] = defaultdict(list)
        for n in self.nodes.values():
            if n.kind == NodeKind.FIELD:
                found[n.name].append(n)
        return found

    def methods_of(self, class_id: str) -> dict[str, Node]:
        cls = self.nodes.get(class_id)
        if cls is None:
            return {}
        prefix = qual_of(class_id) + "."
        return {n.name: n for n in self.by_file.get(cls.file_path, [])
                if n.kind == NodeKind.METHOD and qual_of(n.id).startswith(prefix) and "." not in qual_of(n.id)[len(prefix):]}

    def parents(self, class_id: str) -> list[str]:
        return [e.target_id for e in self.outgoing.get(class_id, []) if e.type == EdgeType.EXTENDS
                and e.target_id in self.symbols]

    def children(self, class_id: str) -> list[str]:
        return [e.source_id for e in self.incoming.get(class_id, []) if e.type == EdgeType.EXTENDS
                and e.source_id in self.symbols]

    def external_bases(self, class_id: str) -> list[str]:
        """Dotted names of the bases of a class that are not symbols of this graph (stdlib, a dependency)."""
        node = self.nodes.get(class_id)
        if node is None or not any(e.type == EdgeType.EXTENDS and e.target_id not in self.symbols
                                   for e in self.outgoing.get(class_id, [])):
            return []
        return [b for b in class_bases(node) if not any(p.name == b.rsplit(".", 1)[-1]
                                                         for p in map(self.nodes.get, self.parents(class_id)) if p)]

    def ancestors(self, class_id: str, limit: int = 10) -> list[str]:
        out, todo, seen = [], list(self.parents(class_id)), {class_id}
        while todo and len(out) < limit:
            c = todo.pop(0)
            if c in seen:
                continue
            seen.add(c)
            out.append(c)
            todo.extend(self.parents(c))
        return out

    def descendants(self, class_id: str, limit: int = 50) -> list[str]:
        out, todo, seen = [], list(self.children(class_id)), {class_id}
        while todo and len(out) < limit:
            c = todo.pop(0)
            if c in seen:
                continue
            seen.add(c)
            out.append(c)
            todo.extend(self.children(c))
        return out

    @cached_property
    def constants(self) -> dict[str, list[Node]]:
        """Name -> the constants of it. They are not among :attr:`symbols`, which the checks count and compare; a function can live in one all
        the same (``export const save = defineOp({ run: ... })``), so who shows code looks here, too."""
        out: defaultdict[str, list[Node]] = defaultdict(list)
        for n in self.nodes.values():
            if n.kind == NodeKind.CONSTANT:
                out[n.name].append(n)
        return out

    def is_test(self, n: Node | None) -> bool:
        return n is not None and (bool(n.is_test) or is_test_path(n.file_path))

    def selected_tests(self, sid: str) -> list[SelectedTest]:
        """The tests code-intel's test selection (:mod:`code_intel.advanced.tests_for`) finds for *sid*, ranked: call
        paths first (``depth`` hops), then paths through an object of a class (``may``), then tests named after it.

        It follows fixtures, heritage, imports and class names read in code, not only reverse calls, so it finds far
        more of the tests that run a function than reverse calls do (the measurement is in ADR 0036). The view over
        this snapshot's graph is built once; each symbol's answer is cached, and one selector serves them all, so each
        file and each test fact is read once per snapshot, not once per symbol."""
        if sid not in self._selected:
            from code_intel.advanced.graphview import MemoryView
            from code_intel.advanced.tests_for import Selector

            if self._view is None:
                self._view = MemoryView(self.snap.graph)
            if self._selector is None:
                self._selector = Selector(self._view, read_text=self._read)
            targets = list(self._view.infos([sid]).values())
            self._selected[sid] = self._selector.select(targets) if targets else []
        return self._selected[sid]

    def _read(self, path: str) -> str | None:
        lines = self.snap.lines(path)
        return "\n".join(lines) if lines else None

    def tests_reaching(self, sid: str, limit: int = 12) -> list[str]:
        """Test ids (pytest node ids for Python) that exercise *sid*, closest first (:meth:`selected_tests`)."""
        return [h.node_id for h in self.selected_tests(sid)[:limit]]

    def hub_threshold(self) -> int:
        """The fan-in a hub of this repository has: the top decile of its own fan-in, and at least ``HUB_FLOOR``. Components and hooks are
        measured against the bar and do not set it: a few of them stand on every page, and functions would lose the mark for it."""
        if self._hub_min is None:
            aside = (NodeKind.COMPONENT, NodeKind.HOOK)
            fans = sorted(fan for sid, n in self.symbols.items() if n.kind not in aside and (fan := self.fan_in(sid)) > 0)
            self._hub_min = max(HUB_FLOOR, fans[int(len(fans) * 0.9)]) if fans else HUB_FLOOR
        return self._hub_min

    def is_public(self, n: Node) -> bool:
        reason = str((n.metadata or {}).get("alive_reason") or "")
        return reason.startswith(("alive_public_api", "alive_exported"))


def class_bases(node: Node) -> list[str]:
    """Dotted base-class names from a class's stored source header (``class C(a.B, Generic[T]):`` → a.B, Generic)."""
    src = node.source or ""
    header = src.split("\n", 1)[0] if src.lstrip().startswith("class ") else ""
    if not header:
        return []
    try:
        cls = parse_python(header.strip().rstrip(":") + ": pass").body[0]
    except (SyntaxError, IndexError):
        return ["?"]
    out = []
    for b in getattr(cls, "bases", []):
        while isinstance(b, ast.Subscript):
            b = b.value
        out.append(ast.unparse(b) if isinstance(b, (ast.Name, ast.Attribute)) else "?")
    return out


# External bases that define no methods a subclass's own method could have been hiding (besides object's).
_EMPTY_BASES = frozenset({"object", "ABC", "abc.ABC", "Generic", "typing.Generic", "t.Generic", "Protocol",
                          "typing.Protocol", "t.Protocol", "te.Protocol", "typing_extensions.Protocol",
                          "NamedTuple", "typing.NamedTuple", "t.NamedTuple", "TypedDict", "typing.TypedDict"})


def _external_may_define(base: str, name: str) -> bool:
    """An external base *base* could define a method *name* (unknown bases: assume it could)."""
    import builtins

    if base in _EMPTY_BASES:
        return hasattr(object, name)
    short = base.rsplit(".", 1)[-1]
    builtin = getattr(builtins, short, None) if base == short or base.startswith("builtins.") else None
    if isinstance(builtin, type):
        return hasattr(builtin, name)
    return True


def span(n: Node) -> tuple[int, int]:
    """(first line, last line) of a symbol; a symbol with no end line spans its first line."""
    a = n.start_line or 0
    return a, max(a, n.end_line or a)


def own_span(n: Node, snap: Snapshot) -> tuple[int, int]:
    """:func:`span` widened to the symbol's decorators: they are its lines too (a node starts at its def line)."""
    a, b = span(n)
    k = sum(d.count("\n") + 1 for d in (n.decorators or []))
    if k and a > k and snap.line(n.file_path, a - k).lstrip().startswith("@"):
        return a - k, b
    return a, b


def _touches(n: Node, lines: set[int], snap: Snapshot) -> bool:
    a, b = own_span(n, snap)
    return any(a <= ln <= b for ln in lines)


def _word(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")


def by_name_alone(e: Edge) -> bool:
    """A link that only an equal name makes: nothing in the code says that the name means that definition, so no finding that says
    "this line fails" rests on it."""
    return (e.metadata or {}).get("resolution_tier") == "global_fuzzy"


def _ev_fact(e: Edge) -> str:
    tier = (e.metadata or {}).get("resolution_tier")
    t = str(e.type)
    return f"{t} edge" + (f" ({tier}, conf {e.confidence:.2f})" if tier else f" (conf {e.confidence:.2f})")


def _signature_checkable(n: Node, ix: Index) -> bool:
    if not is_python(n) or n.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
        return False
    for d in n.decorators or []:
        if decorator_base(d) not in SIGNATURE_KEEPING_DECORATORS:
            return False
    # an overloaded name has several signatures; binding a call to one of them would report calls that match another
    return not any(decorator_base(d) in ("overload", "typing.overload") for m in ix.by_file.get(n.file_path, [])
                   if m.name == n.name for d in (m.decorators or []))


def _kind_of_method(n: Node) -> str:
    bases = {decorator_base(d) for d in (n.decorators or [])}
    if "staticmethod" in bases:
        return "static"
    if "classmethod" in bases:
        return "class"
    return "instance" if n.kind == NodeKind.METHOD else "function"


_CTOR_SKIP_BASES = ("BaseModel", "NamedTuple", "TypedDict", "Enum", "IntEnum", "StrEnum", "Flag", "Protocol")
_CTOR_SKIP_DECOS = ("dataclass", "dataclasses.dataclass", "attr.s", "attrs.define", "define", "frozen",
                    "attr.attrs", "attrs.frozen", "pydantic.dataclasses.dataclass")


def constructor_of(cls: Node, ix: Index) -> Node | None:
    """The ``__init__`` that a call of *cls* binds to, when the class's own source makes that certain."""
    if not is_python(cls) or cls.kind != NodeKind.CLASS:
        return None
    if any(decorator_base(d) in _CTOR_SKIP_DECOS for d in (cls.decorators or [])):
        return None
    src = cls.source or ""
    head = src.split(":", 1)[0] if src else ""
    if any(b in head for b in _CTOR_SKIP_BASES) or "metaclass" in head:
        return None
    meths = ix.methods_of(cls.id)
    if "__new__" in meths:
        return None
    return meths.get("__init__")


@dataclass
class Context:
    base: Snapshot
    head: Snapshot
    diff: Diff
    bix: Index
    hix: Index
    removed_by_file: dict[str, set[int]]  # base path -> removed lines
    added_by_file: dict[str, set[int]]  # head path -> added lines
    added_ids: set[str]
    removed_ids: set[str]
    modified_ids: set[str]  # in both, body touched
    moved: dict[str, str]  # base id -> head id (same qualified name, another file)
    renamed: dict[str, str]  # base id -> head id (same file and kind, different name, similar body)
    hub_min: int
    unknown_authors: set[tuple[str, int]] = field(default_factory=set)  # removed lines that the history check looked at and
    # that are older than a shallow clone's history: (base path, line)
    go_sides: tuple[Surface, Surface] | None = None  # see go_breaks.sides
    go_uses: GoUses | None = None  # see go_uses.kept
    unsettled_in_go: dict[str, int] = field(default_factory=dict)  # why -> of how many removed names it cannot be said that others lose them
    parsed: Coverage = field(default_factory=lambda: Coverage(set(), set(), [], []))  # the changed files that a side's graph lacks
    told: dict[str, dict[str, list[tuple[str, int]]]] = field(default_factory=dict)  # name -> id of what is gone -> each place found that uses it, or may
    had: set[tuple[str, str, int]] = field(default_factory=set)  # (id, path, line) of those in `told` that only a link of before the change leads from
    constants: set[str] = field(default_factory=set)  # the ids in `told` of constants: no link leads from some of their uses, so `told` is not all
    ignored_uses: dict[str, set[tuple[str, int]]] = field(default_factory=dict)  # ignored source path -> remaining uses
    ts_member_leads: list[tuple[str, str, int]] = field(default_factory=list)  # removed member, path, line
    ts_member_breaks: list[tuple[str, str, int]] = field(default_factory=list)
    omitted_ts_member_leads: int = 0
    ts_described_field_leads: list[tuple[str, str, int]] = field(default_factory=list)
    omitted_ts_described_field_leads: int = 0
    _ancestry: dict[Path, Ancestry] = field(default_factory=dict, repr=False)
    _old_lines: dict[str, tuple[int, dict[int, int]]] = field(default_factory=dict, init=False, repr=False, compare=False)

    def line_before(self, path: str, line: int) -> tuple[str | None, int]:
        """Where a line stood before the change. Share the inverse across removed names, reading only as far as needed."""
        file = self.diff.by_new().get(path)
        if file is None:
            return path, line
        was = file.old_path
        if was is None:
            return None, 0
        last, before = self._old_lines.get(path, (0, {}))
        if line not in before:
            for old in range(last + 1, len(self.base.lines(was)) + 1):
                last = old
                if (now := file.map_line(old)) is not None:
                    before.setdefault(now, old)
                    if now == line:
                        break
            self._old_lines[path] = last, before
        return was, before.get(line, 0)

    def ignored_use_notes(self, without: Collection[str] = ()) -> list[str]:
        """Where the remaining callers may depend on a source file generated outside Git."""
        notes = []
        for path, uses in sorted(self.ignored_uses.items()):
            if path in without:
                continue
            places = [f"{file}:{line}" for file, line in sorted(uses)]
            more = f" and {len(places) - IN_A_REPORT} more" if len(places) > IN_A_REPORT else ""
            notes.append(
                f"Unclear use: `{path}` left Git and is ignored by the head's .gitignore. "
                f"Check whether it is generated for these remaining uses: {', '.join(places[:IN_A_REPORT])}{more}."
            )
        return notes

    def ancestry(self, repo: str | Path) -> Ancestry:
        """The history behind the base in *repo*: one for all checks of this review, so that git is asked each thing once."""
        from code_intel.review.describe import Ancestry  # here: that module reads this one

        return self._ancestry.setdefault(Path(repo), Ancestry(repo, self.base.sha))

    @cached_property
    def names(self) -> _Head:
        """What the names in the head's code lead to."""
        from code_intel.review.removed_uses import head_of  # here: that module reads this one

        return head_of(self.hix, self.bix, self.diff, self.removed_ids, partial(sides, self))

    @cached_property
    def said_elsewhere(self) -> Words:
        """What the change takes away or renames and somebody else still says. Three ways ask for it, and the whole project is searched for it."""
        from code_intel.review.ways.relying import said_elsewhere  # here: that module reads this one

        return said_elsewhere(self)

    @cached_property
    def names_before(self) -> _Head:
        """What the names in the base's code lead to, in the base."""
        from code_intel.review.removed_uses import head_of  # here: that module reads this one

        return head_of(self.bix, self.hix, self.diff, set())

    @cached_property
    def member_values(self) -> dict[str, tuple[Node, Node]]:
        """The named fields that take the place of a removed member on its class or a base."""
        out = {}
        for sid in sorted(self.removed_ids):
            was = self.bix.symbols[sid]
            if was.kind != NodeKind.METHOD or language_of(as_written(was)) not in ("python", "typescript"):
                continue
            if (cls := self.bix.nodes.get(class_id_of(was) or "")) is None or (owner := _now(self, cls)) is None:
                continue
            for cid in (owner, *self.hix.ancestors(owner)):
                if was.name in self.hix.methods_of(cid):
                    break
                if (field := self.hix.nodes.get(f"{cid.rsplit(':', 1)[0]}.{was.name}:{NodeKind.FIELD}")) is not None:
                    out[sid] = field, self.hix.nodes[owner]
                    break
        return out

    @cached_property
    def python_head(self) -> Sources:
        return Sources(self.head)

    @cached_property
    def python_base(self) -> Sources:
        return Sources(self.base)

    def in_diff(self, path: str, line: int | None, side: str = "RIGHT") -> bool:
        lines = self.added_by_file.get(path) if side == "RIGHT" else self.removed_by_file.get(path)
        return bool(lines) and line in lines

    def changed_file(self, path: str) -> bool:
        return path in self.added_by_file or path in self.removed_by_file

    def anchor_head(self, n: Node) -> int | None:
        """The def line if it changed, else the first changed line inside the symbol, else the def line."""
        lines = self.added_by_file.get(n.file_path, set())
        if n.start_line in lines:
            return n.start_line
        a, b = span(n)
        inside = sorted(ln for ln in lines if a <= ln <= b)
        return inside[0] if inside else n.start_line


def _every_line(snap: Snapshot, path: str) -> set[int]:
    """The lines of a file a change adds or deletes whole: each one is changed, and there are no others."""
    return set(range(1, len(snap.lines(path)) + 1))


def _touched(index: Index, changed: dict[str, set[int]]) -> set[str]:
    """Unchanged files cannot overlap any hunk. Avoid reading their decorator lines."""
    return {
        node.id
        for path, lines in changed.items()
        if lines
        for node in index.by_file.get(path, [])
        if _touches(node, lines, index.snap)
    }


def build_context(bix: Index, hix: Index, diff: Diff, parsed: Coverage) -> Context:
    base, head = bix.snap, hix.snap
    removed_by_file: dict[str, set[int]] = {}
    added_by_file: dict[str, set[int]] = {}
    for fd in diff.files:
        if fd.old_path:
            removed_by_file[fd.old_path] = fd.removed_lines if fd.new_path else _every_line(base, fd.old_path)
        if fd.new_path:
            added_by_file[fd.new_path] = fd.added_lines if fd.old_path else _every_line(head, fd.new_path)
    # A parser failure hides symbols on one side. It cannot make them new, removed or modified.
    by_old, by_new = diff.by_old(), diff.by_new()
    added = {sid for sid in hix.symbols.keys() - bix.symbols.keys()
             if (by_new[p].old_path if (p := hix.symbols[sid].file_path) in by_new else p) not in parsed.unread_base}
    removed = {sid for sid in bix.symbols.keys() - hix.symbols.keys()
               if (by_old[p].new_path if (p := bix.symbols[sid].file_path) in by_old else p) not in parsed.unread_head}
    touched = _touched(hix, added_by_file) | _touched(bix, removed_by_file)
    modified = {sid for sid in touched if sid in bix.symbols and sid in hix.symbols}
    moved: dict[str, str] = {}
    for sid in removed:
        bn = bix.symbols[sid]
        cands = [n for n in hix.by_qual.get((qual_of(sid), str(bn.kind)), []) if n.id in added]
        if len(cands) == 1:
            moved[sid] = cands[0].id
    renamed: dict[str, str] = {}
    taken = set(moved.values())
    for sid in sorted(removed - set(moved)):
        bn = bix.symbols[sid]
        best, best_r = None, 0.0
        b_src = base.lines(bn.file_path)[(bn.start_line or 1) - 1:(bn.end_line or 0)]
        new_path = diff.by_old().get(bn.file_path).new_path if bn.file_path in diff.by_old() else bn.file_path
        b_parent = qual_of(sid).rsplit(".", 1)[0] if "." in qual_of(sid) else ""
        for hn in hix.by_file.get(new_path or "", []):
            if hn.id not in added or hn.id in taken or hn.kind != bn.kind:
                continue
            h_parent = qual_of(hn.id).rsplit(".", 1)[0] if "." in qual_of(hn.id) else ""
            if h_parent != b_parent:
                continue
            h_src = head.lines(hn.file_path)[(hn.start_line or 1) - 1:(hn.end_line or 0)]
            a = [ln.replace(bn.name, "\0") for ln in b_src[1:]] or [""]
            b = [ln.replace(hn.name, "\0") for ln in h_src[1:]] or [""]
            r = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
            if (bn.parameters or "") == (hn.parameters or ""):
                r += 0.1
            if r > best_r:
                best, best_r = hn.id, r
        # 0.8 with the name blanked out: a rename keeps the body, so the bodies match almost line for line; two
        # different short functions in one file (getters, small wrappers) score 0.4-0.7. Pairing a removal with an
        # unrelated addition would report the wrong "renamed to", so the bar is high and unmatched removals are
        # treated as plain removals (still checked for references).
        if best is not None and best_r >= 0.8:
            renamed[sid] = best
            taken.add(best)
    return Context(base, head, diff, bix, hix, removed_by_file, added_by_file, added, removed, modified, moved,
                   renamed, hix.hub_threshold(), parsed=parsed)


# ---------------------------------------------------------------------------
# Changed-symbol summary (blast radius per symbol)
# ---------------------------------------------------------------------------


def _class_level_change(ctx: Context, cls: Node) -> bool:
    """A changed line of *cls* lies outside all its members (an attribute, a base, a decorator): the class itself
    changed, not only its methods. Checked on both sides, so a removed attribute counts too; blank lines (the gap before
    a new method) and Python lines that are only a comment change nothing."""
    sides = ((ctx.hix, ctx.head, ctx.added_by_file, cls), (ctx.bix, ctx.base, ctx.removed_by_file, ctx.bix.symbols.get(cls.id)))
    for ix, snap, by_file, n in sides:
        if n is None:
            continue
        a, b = own_span(n, snap)
        members = [own_span(m, snap) for m in ix.by_file.get(n.file_path, []) if m is not n and a < span(m)[0] and span(m)[1] <= b]
        comment = "#" if is_python(n) else None  # in JS, "#count = 0" is a field
        for ln in lines_outside(by_file.get(n.file_path, set()), [(a, b)], members):
            text = snap.line(n.file_path, ln).strip()
            if text and not (comment and text.startswith(comment)):
                return True
    return False


def lines_outside(lines: set[int], spans: list[tuple[int, int]], members: list[tuple[int, int]]) -> list[int]:
    """The *lines* in one of *spans* and in none of *members*."""
    return [ln for ln in sorted(lines) if any(a <= ln <= b for a, b in spans) and not any(a <= ln <= b for a, b in members)]


def changed_ids(ctx: Context) -> Iterator[tuple[str, str]]:
    """Each symbol that the change touched, with what became of it: modified, added, moved, renamed (both by the old id) or removed. A class
    of which only members changed is none: they are."""
    for sid in sorted(ctx.modified_ids):
        n = ctx.hix.symbols[sid]
        if n.kind != NodeKind.CLASS or _class_level_change(ctx, n):
            yield sid, "modified"
    for sid in sorted(ctx.added_ids - set(ctx.moved.values()) - set(ctx.renamed.values())):
        yield sid, "added"
    for sid in sorted(ctx.removed_ids):
        yield sid, "moved" if sid in ctx.moved else "renamed" if sid in ctx.renamed else "removed"


def changed_symbols(ctx: Context) -> list[ChangedSymbol]:
    out: list[ChangedSymbol] = []
    diff_files = ctx.diff.changed_paths()

    def summarize(n: Node, ix: Index, change: str) -> ChangedSymbol:
        sid = n.id
        callers = ix.callers(sid)
        files = {ix.file_of(e.source_id) for e in callers}
        outside = {e.source_id for e in callers if ix.file_of(e.source_id) not in diff_files}
        return ChangedSymbol(n.id, n.name, str(n.kind), n.file_path, n.start_line, change,
                             callers=len({e.source_id for e in callers}), caller_files=len(files),
                             callers_outside_diff=len(outside), tests=ix.tests_reaching(sid, limit=5),
                             tests_selected=len(ix.selected_tests(sid)),
                             public=ix.is_public(n), hub=ix.fan_in(sid) >= ctx.hub_min)

    for sid, change in changed_ids(ctx):
        ix = ctx.hix if sid in ctx.hix.symbols else ctx.bix
        out.append(summarize(ix.symbols[sid], ix, change))
    return [c for c in out if not is_test_path(c.path)] + [c for c in out if is_test_path(c.path)]


# ---------------------------------------------------------------------------
# Check 1: removed / renamed symbols that are still referenced
# ---------------------------------------------------------------------------


def _resolves_in_head(
    ctx: Context, src_id: str, name: str, etype: EdgeType, line: int | None, home: Node | None = None
) -> bool:
    """The head graph resolves a reference of *name* from *src_id* (to a moved, re-exported or inherited symbol).

    *home*: the removed base symbol. When it and the head target are module-level, a head symbol of the same name
    resolves the reference only from where the referencing file can reach it: *home*'s own module, the referencing
    file itself, or a module that file imports. A graph that falls back by name to an unrelated module's symbol of
    that name (a vendored ``any``, say) leaves the reference broken, and it is reported."""
    src_path = ctx.hix.file_of(src_id) if src_id in ctx.hix.nodes else ""
    module_level = home is not None and home.kind != NodeKind.METHOD and bool(src_path)
    source = import_source(ctx, src_path, name) if module_level else None
    if source is not None and _file_binds(ctx, source, name):
        return True  # the module the file imports it from still binds it (or re-exports it)
    for e in ctx.hix.outgoing.get(src_id, []):
        if e.type != etype:
            continue
        tgt = ctx.hix.nodes.get(e.target_id)
        if tgt is None:
            continue
        if tgt.name == name or (etype == EdgeType.IMPORTS and tgt.kind == NodeKind.FILE):
            if etype == EdgeType.CALLS and line is not None and (e.metadata or {}).get("call_line") not in (line, None):
                continue
            if source is not None and tgt.file_path != source:
                continue  # the file says where it gets the name: another module's (a sibling's stale import too) is not it
            # ``from pkg import name`` resolved to pkg's file: fine only if pkg's head file still binds name
            if etype == EdgeType.IMPORTS and tgt.kind == NodeKind.FILE and not _file_binds(ctx, tgt.file_path, name):
                continue
            if tgt.kind != NodeKind.FILE and not _reachable_from(ctx, src_path, tgt, home):
                continue
            return True
    return False


def _led_elsewhere(ctx: Context, e: Edge, src_id: str, now: int, name: str) -> bool:
    """Whether the uses of *name* on a line that nobody touched lead to new definitions of that name, as many as they lost: it moved, and
    the old place still gives it. The links know the line and not the use, so one that found nothing is not covered by another beside it."""
    def led(ix: Index, sid: str, line: int) -> set[str]:
        links = (x for x in ix.outgoing.get(sid, []) if x.type == e.type and (x.metadata or {}).get("call_line") == line)
        return {x.target_id for x in links if (tgt := ix.nodes.get(x.target_id)) is not None and tgt.name == name}

    was = _base_ref_line(ctx, e, name)
    before, after = led(ctx.bix, e.source_id, was) if was is not None else set(), led(ctx.hix, src_id, now)
    return bool(before) and len(after - before) >= len(before - after)


def _reachable_from(ctx: Context, src_path: str, tgt: Node, home: Node | None) -> bool:
    """*tgt* (a head symbol named like the removed *home*) is one the file *src_path* can mean.

    A method always is: a call on an object may reach any class's method of that name. Otherwise, when the file
    imports the name (``from M import name``), only M's own file is, unless M still binds the name (a re-export);
    else *tgt* in *home*'s module, in the file itself, or in a module the file imports."""
    if home is None or NodeKind.METHOD in (home.kind, tgt.kind):
        return True
    source = import_source(ctx, src_path, home.name)
    if source is not None:
        return tgt.file_path == source or _file_binds(ctx, source, home.name)
    if tgt.file_path in (home.file_path, ctx.names.found_now_at(home.file_path, src_path), src_path):
        return True
    path = PurePosixPath(tgt.file_path)
    module = path.parent.name if path.stem == "__init__" else path.stem
    word = re.compile(rf"(?<![\w]){re.escape(module)}(?![\w])")
    return any(_IMPORT_LINE.match(ln) and word.search(ln) for ln in ctx.head.lines(src_path))


_IMPORT_LINE = re.compile(r"^\s*(?:from\s+\S+\s+import\b|import\b)")
_FROM_IMPORT = re.compile(r"^\s*from\s+(\.*[\w.]*)\s+import\s+(.*)$")


def import_source(ctx: Context, path: str, name: str) -> str | None:
    """The head file that the file *path* imports *name* from (``from M import name``, relative or absolute, a
    parenthesised list too), or None: no such import, or M is not a file of this repository. ``from shop import rate`` that means the
    module ``shop/rate.py`` brings nothing of that name out of it."""
    lines = ctx.head.lines(path)
    for i, ln in enumerate(lines):
        m = _FROM_IMPORT.match(ln)
        if not m:
            continue
        names = m.group(2)
        if names.lstrip().startswith("("):
            j = i
            while ")" not in names and j + 1 < len(lines):
                j += 1
                names += " " + lines[j]
        local = {ways[-1].strip(" ()\\"): ways[0].strip(" ()\\") for part in names.split("#")[0].split(",") if (ways := part.split(" as "))}
        if name in local:
            source = _module_file(ctx, path, m.group(1))
            inside = f"{m.group(1)}{'' if m.group(1).endswith('.') else '.'}{local[name]}"
            if source is None or _file_binds(ctx, source, local[name]) or _module_file(ctx, path, inside) is None:
                return source
    return None


def _module_file(ctx: Context, path: str, module: str) -> str | None:
    """:func:`module_file` in the head tree."""
    return module_file(lambda candidate: bool(ctx.head.lines(candidate)), path, module)


def module_file(exists: Callable[[str], bool], path: str, module: str) -> str | None:
    """The file of *module* as imported from *path* (``.core``, ``..pkg.mod``, ``pkg.mod``), or None."""
    dots = len(module) - len(module.lstrip("."))
    parts = [p for p in module.lstrip(".").split(".") if p]
    if dots:
        base = PurePosixPath(path).parent
        for _ in range(dots - 1):
            base = base.parent
        stems = [str(base.joinpath(*parts))] if parts else [str(base)]
    else:
        stems = ["/".join(parts), *(f"{root}/{'/'.join(parts)}" for root in ("src", "lib"))]
    for stem in stems:
        for candidate in (f"{stem}.py", f"{stem}/__init__.py"):
            if exists(candidate.removeprefix("./")):
                return candidate.removeprefix("./")
    return None


def _file_binds(ctx: Context, path: str, name: str) -> bool:
    """The head version of *path* still binds *name* (defines, imports or assigns it)."""
    if any(n.name == name for n in ctx.hix.by_file.get(path, [])):
        return True
    w = re.escape(name)
    rx = re.compile(rf"^\s*(?:from\s+\S+\s+import\b.*(?<![\w.]){w}\b|import\b.*(?<![\w.]){w}\b|{w}\s*(?::[^=]*)?=|(?:async\s+)?def\s+{w}\b|class\s+{w}\b)")
    return any(rx.search(ln) for ln in ctx.head.lines(path))


#: Words that say who may call a member and through what, and those that say nothing to who calls it.
_REACHED_BY = frozenset({"private", "protected", "static"})
_NOTHING_TO_A_CALLER = _REACHED_BY | {"public", "override", "function"}


def _declared(snap: Snapshot, n: Node) -> tuple[frozenset[str], str] | None:
    """:func:`code_intel.review.written.declared` of a node; the graph itself knows it of Python."""
    if not is_python(n):
        return declared(n.file_path, "\n".join(snap.lines(n.file_path)), n.start_line or 1, n.name)
    gives = (n.metadata or {}).get("return_type") or ""
    return frozenset([*(n.decorators or ()), *(["async"] if n.is_async else [])]), "".join(f"{n.parameters or ''}{gives}".split())


def _gives_by_a_field(ctx: Context, class_id: str, gone: Node, of: str) -> bool:
    """Whether a class of TypeScript or Python has a field with the name of the method *gone* that is called like it: it is another method of the
    class *of*, ``create = this.define``, or a function of the file, that is declared as the method was, and whoever could reach the method
    can reach the field. (A field whose type is a function's is a method of the graph.) In Python ``create = staticmethod(define)`` is what
    ``@staticmethod`` above it is (https://docs.python.org/3/library/functions.html#staticmethod)."""
    ix = ctx.hix
    field = ix.nodes.get(f"{class_id.rsplit(':', 1)[0]}.{gone.name}:{NodeKind.FIELD}")
    if field is None:
        return False
    value = str((field.metadata or {}).get("default", ""))
    wrapped = re.fullmatch(r"(staticmethod|classmethod)\((\w+)\)", value) if is_python(field) else None
    before, this, given = (wrapped[2] if wrapped else value).rpartition("this.")
    methods = {name: one for sid in reversed((of, *ix.ancestors(of))) for name, one in ix.methods_of(sid).items()}
    functions = {n.name: n for n in ix.by_file.get(ix.file_of(class_id), ()) if n.kind == NodeKind.FUNCTION}
    now = None if before else methods.get(given) if this or (is_python(field) and given in methods) else functions.get(given)
    if now is None or (was := _declared(ctx.base, gone)) is None or (by := _declared(ctx.head, field)) is None or (does_it := _declared(ctx.head, now)) is None:
        return False
    does_it = (does_it[0] | {f"@{wrapped[1]}"}, does_it[1]) if wrapped else does_it
    narrower = (by[0] - was[0]) | (was[0] - by[0]) & {"static"}  # who had it only below the class can have it anywhere now
    return was[1] == does_it[1] and (was[0] ^ does_it[0]) <= _NOTHING_TO_A_CALLER and not narrower & _REACHED_BY


def _is_derived_now(ctx: Context, bn: Node) -> bool:
    """`impl Default for Hint` of Rust became `#[derive(Default)]`, which gives the same methods. Not for a type with parameters: what a derive writes
    for `Pair<T>` asks the trait of `T` too (Rust Reference, derive), so a call on a `Pair<Cart>` can have lost it."""
    of = bn.metadata or {}
    owner = ctx.bix.defined_in.get(bn.id, "")
    now = ctx.hix.nodes.get(ctx.moved.get(owner) or ctx.renamed.get(owner) or owner)
    if not bn.file_path.endswith(".rs") or "trait" not in of or "<" in of["trait"] or now is None:
        return False
    parameters = re.search(rf"\b{re.escape(now.name)}\s*<([^({{;]*)", now.source or "")
    if parameters is not None and any(not re.match(r"\s*(?:'|const\b|>|$)", one) for one in parameters[1].split(",")):
        return False
    derived = [name for each in now.decorators or () if (m := re.match(r"derive\s*\((.*)\)", each, re.DOTALL)) for name in m[1].split(",")]
    return of["trait"].rpartition(".")[2] in {name.rpartition("::")[2].strip() for name in derived}


def answers_every_name(ix: Index, class_id: str) -> bool:
    """Whether the class says what a name is that nobody defines: ``__getattr__`` of Python."""
    meths = ix.methods_of(class_id)
    return "__getattr__" in meths or "__getattribute__" in meths


def _inherited_in_head(ctx: Context, bn: Node) -> bool:
    if bn.kind != NodeKind.METHOD:
        return False
    if _is_derived_now(ctx, bn):
        return True
    cid = class_id_of(bn)
    if cid is None or cid not in ctx.hix.symbols:
        return False
    for anc in [cid, *ctx.hix.ancestors(cid)]:
        if (anc != cid and bn.name in ctx.hix.methods_of(anc)) or _gives_by_a_field(ctx, anc, bn, cid):
            return True
        if any(_external_may_define(b, bn.name) for b in ctx.hix.external_bases(anc)):
            return True  # a base outside the graph (stdlib, a dependency) may define it
    return answers_every_name(ctx.hix, cid)


def _base_ref_line(ctx: Context, e: Edge, name: str) -> int | None:
    if e.type == EdgeType.CALLS:
        return (e.metadata or {}).get("call_line")
    src = ctx.bix.nodes.get(e.source_id)
    if src is None:
        return None
    lines = ctx.base.lines(src.file_path)
    a, b = (1, len(lines)) if src.kind == NodeKind.FILE else span(src)
    rx = _word(name)
    if (own := next((at[0] for at in places_of(e.metadata) if 0 < at[0] <= len(lines) and rx.search(lines[at[0] - 1])), None)) is not None:
        return own  # another use of the name can stand above it
    for i in range(max(a, 1), min(b, len(lines)) + 1):
        if rx.search(_without_a_path(lines[i - 1])):
            return i
    return None


def _now(ctx: Context, n: Node) -> str | None:
    """The head node that a base node is: itself, what it was renamed or moved to, or what has its name in what the class or
    the function around it became. None: it is gone."""
    if n.id in ctx.hix.nodes:
        return n.id
    if n.kind == NodeKind.FILE:
        new_path = ctx.diff.map_line(n.file_path, 1)[0]
        found = f"{new_path}:{PurePosixPath(new_path).name}:{NodeKind.FILE}" if new_path else None
    else:
        found = ctx.moved.get(n.id) or ctx.renamed.get(n.id)
        around = _defined_in(ctx.bix, n) if found is None else None
        if around is not None and (became := _now(ctx, ctx.bix.nodes[around])) is not None:
            found = f"{became.rsplit(':', 1)[0]}.{qual_of(n.id).rsplit('.', 1)[1]}:{n.kind}"
    return found if found in ctx.hix.nodes else None


def _around(ctx: Context, now: str, line: int) -> str:
    """What a line of the head stands in: *now*, or the innermost symbol there if that has only taken the old name over."""
    node = ctx.hix.nodes[now]
    inside = [n for n in ctx.hix.by_file.get(node.file_path, []) if n.start_line and span(n)[0] <= line <= span(n)[1]]
    if node.kind == NodeKind.FILE or node in inside or not inside:
        return now
    return max(inside, key=lambda n: (span(n)[0], -span(n)[1])).id


def _means_it(ctx: Context, e: Edge, bn: Node, path: str, line: int) -> bool:
    """Whether the line where :func:`_still_written` finds the name means what is gone: it is the line that had the link, it is what the change put in
    the place of that one, or it reads the name as that one did, alone or from the same object. On any other line of the function the same word can
    stand for another thing."""
    was, before = ctx.bix.file_of(e.source_id), _base_ref_line(ctx, e, bn.name)
    is_member = class_id_of(bn) is not None
    if is_member and _a_class_below_has_it(ctx, bn):
        return False
    old, now = ctx.base.line(was, before or 0), ctx.head.line(path, line)
    if ctx.diff.map_line(was, before or 0) == (path, line) or old.strip() == now.strip():
        return True
    file = ctx.diff.by_old().get(was)
    hunk = file.hunk_for_old(before or 0) if file is not None and file.new_path == path else None
    if hunk is not None and line in hunk.added:
        return not is_member or any(_stands_whole(now, *m.span()) for m in _word(bn.name).finditer(now))
    read, there = (_read_from(bn.name, text, in_texts=not is_member) for text in (old, now))
    return bool(read & there) or ("" in there and any(re.search(rf"(?<![\w$]){re.escape(of)}(?![\w$])", now) for of in read if of))


def _a_class_below_has_it(ctx: Context, gone: Node) -> bool:
    """In Python an object with the type of a class can be one of a class below it, which can have the member that this class lost."""
    owner = class_id_of(gone)
    now = ctx.moved.get(owner or "") or ctx.renamed.get(owner or "") or owner
    others = ctx.hix.by_name.get(gone.name, ()) if is_python(gone) else ()
    return any((below := class_id_of(n)) is not None and now in ctx.hix.ancestors(below) for n in others)


def _is_certain(ctx: Context, meant: Meant, e: Edge, bn: Node, path: str, line: int, user: str, *, is_a_value: bool) -> bool:
    """Whether the line surely means what is gone, for the list that is told without anybody who looks: its link was sure, and nothing that the object can
    be has the member. It is the line that had the link, it reads the name as that one did, or from one that *user*, the head node around it, takes with
    that type, or the code says so. *is_a_value*: a value took the member's place, so an object has it still, and not as it was."""
    was, before = ctx.bix.file_of(e.source_id), _base_ref_line(ctx, e, bn.name)
    is_member = class_id_of(bn) is not None
    old, now = ctx.base.line(was, before or 0), ctx.head.line(path, line)
    is_the_line = ctx.diff.map_line(was, before or 0) == (path, line) or old.strip() == now.strip()
    is_open = by_name_alone(e) or (e.confidence < CONFIDENT and not _each_went(ctx, e, bn.name, before))
    if is_member and (is_open or (not is_a_value and meant.can_have_it and not path.endswith(".go"))):
        return bool(meant.at(path, line, by_link=False))  # of Go its own rules have been asked
    if is_the_line:
        return True
    read, there = (_read_from(bn.name, text, in_texts=not is_member) for text in (old, now))
    if read & there or meant.at(path, line) or ("" in there and any(re.search(rf"(?<![\w$]){re.escape(of)}(?![\w$])", now) for of in read if of)):
        return True
    return is_member and any(_is_taken_with_its_type(ctx, bn, user, of) for of in there if of)


def _each_went(ctx: Context, e: Edge, name: str, line: int | None) -> bool:
    """Whether a line of the base can only mean one of several, ``x.total()`` of an ``x: Cart | Basket``, and all of them are gone: whichever it is,
    it is no longer there. Of a single one that is only possible nothing says what else the object can be."""
    there = (x for x in ctx.bix.outgoing.get(e.source_id, ()) if x.type == e.type and not by_name_alone(x))
    each = {x.target_id for x in there if any(at[0] == line for at in places_of(x.metadata))}
    each = {sid for sid in each if (n := ctx.bix.nodes.get(sid)) is not None and n.name == name}
    return len(each) > 1 and each <= ctx.removed_ids


def _is_taken_with_its_type(ctx: Context, member: Node, user: str, name: str) -> bool:
    """Whether a function takes the object *name* with the type that had the member, ``c *Cart``, ``c: &mut Cart``, ``c: Cart``: that and no more, since
    of a ``Vec<Cart>`` or a ``Cart | None`` it is not the member."""
    owner = re.split(r"\W+", qual_of(member.id).removesuffix(f".{member.name}").lstrip("<").partition(" as ")[0].partition("<")[0])[-1]
    takes = getattr(ctx.hix.nodes.get(user), "parameters", None) or ""
    return re.search(rf"(?<![\w$.]){re.escape(name)}\s*:?\s*(?:[&*]|mut\b|'\w+|\s)*{re.escape(owner)}\s*(?=[,)=]|$)", takes) is not None


def _read_from(name: str, text: str, *, in_texts: bool) -> set[str]:
    """What a text reads the name from, ``shop.desk`` of ``shop.desk.name`` and ``kit`` of ``kit::Name``: "" where it stands alone, or in quotes. Not where
    that is what a call gives, ``desk().name``, which says nothing of the object. ``in_texts``: also in a part of a text, ``"list[Rate]"``."""
    found = set[str]()
    for m in re.finditer(rf"([\w$]+(?:(?:[?!]?\.|::|->)[\w$]+)*)(?:[?!]?\.|::|->){re.escape(name)}(?![\w$])|(?<![\w$]){re.escape(name)}(?![\w$])", text):
        if m[1] is not None:
            found.add(m[1])
        elif not text[: m.start()].rstrip().endswith((".", "::", "->")) and (in_texts or _stands_whole(text, *m.span())):
            found.add("")
    return found


def _stands_whole(text: str, start: int, end: int) -> bool:
    """Whether a word is one of the code or all that its quotes hold, and no part of a longer text, ``"/path/to"``."""
    quote = next((q for q in "\"'`" if text.count(q, 0, start) % 2), "")
    return not quote or (text[start - 1] == quote and text[end : end + 1] == quote)


def _still_written(ctx: Context, e: Edge, bn: Node, now: str, names_it: _Names) -> tuple[str, int, float] | None:
    """Where the code of a base reference has the name of *bn* today, and how sure it is that this is the same reference: on
    the line that it was, on what that line was edited to, or in the body of *now*, the head node of its source, where
    that went elsewhere. None: the name is no longer there, or is another thing's."""
    old_path, line = ctx.bix.file_of(e.source_id), _base_ref_line(ctx, e, bn.name)
    if line is None:
        return None
    path = ctx.hix.file_of(now)
    hpath, hline = ctx.diff.map_line(old_path, line)
    if hpath == path and hline is not None and e.source_id != bn.id:  # a link of the graph, on a line that nobody touched
        # what is defined inside a function has its name only there, and no other: ``package.kinds`` is another thing
        written = re.compile(rf"(?<![\w$.]){re.escape(bn.name)}(?![\w$])") if _function_around(ctx.bix, bn) else _word(bn.name)
        there = written.search(ctx.head.line(path, hline)) and not ctx.names.is_anothers(path, hline, bn)
        return (path, hline, 0.95) if there else None
    uses = [ln for ln in _uses_now(ctx, bn, path, now, ctx.base.line(old_path, line)) if names_it.at(path, ln)]
    if hpath == path:
        fd = ctx.diff.by_old().get(old_path)
        h = fd.hunk_for_old(line) if fd else None
        hit = next((ln for ln in uses if ln in (h.added if h else ()) or ln == hline), None)
        if hit is not None or hline is not None:
            return (path, hit, 0.8 if hline is None else 0.95) if hit is not None else None
    node = ctx.hix.nodes[now]
    first, last = span(node) if node.kind != NodeKind.FILE else (1, 0)
    uses = [ln for ln in uses if first <= ln <= last]
    was = ctx.base.line(old_path, line).strip()
    same = next((ln for ln in uses if ctx.head.line(path, ln).strip() == was), None)
    if same is not None:
        return path, same, 0.95
    if bn.kind == NodeKind.METHOD and hpath != path and not path.endswith(".go") and (read := _as_read(bn.name, was)):
        # another file can have a new function of that name: without types only the same object says that it is the old one
        uses = [ln for ln in uses if read & _as_read(bn.name, ctx.head.line(path, ln))]
    return (path, uses[0], 0.8) if uses else None


def _uses_now(ctx: Context, bn: Node, path: str, user: str, before: str) -> list[int]:
    """The lines of a file of the head that can use the removed symbol *bn*: its name is there as code and can be that one, or the code does not
    say, and it is read as in *before*, the line of the reference in the base, or the whole file: alone, or from the same object."""
    in_go = path.endswith(".go")
    if in_go or (bn.kind == NodeKind.METHOD and ctx.names.knows_lines(path)):
        there = [ln for ln, text in enumerate(ctx.head.lines(path), 1) if _word(bn.name).search(text)]
        # a method can be called by a text or taken out of its object, so there :class:`_Names` alone says what is no use of it
        return [ln for ln in there if not in_go or lost_to(ctx, bn, path, ln, user) is not None]
    was = _as_read(bn.name, before)
    return sorted(
        ln
        for ln, can_be in ctx.names.named(path, bn).items()
        if can_be or (can_be is None and was.intersection(_as_read(bn.name, ctx.head.line(path, ln))))
    )


def _as_read(name: str, text: str) -> set[str]:
    """How a text reads the name: alone, or from which object, ``shop.desk.name``."""
    return set(re.findall(rf"(?:[\w$.\])?!]*\.|(?<![\w$.])){re.escape(name)}(?![\w$])", text))


def _uses_within(snap: Snapshot, n: Node, name: str) -> list[int]:
    """The lines of a symbol that use *name* as code, see :func:`code_uses`."""
    first, last = span(n)
    body = textwrap.dedent("\n".join(snap.lines(n.file_path)[first - 1 : last])).split("\n")
    return [first + i - 1 for i in code_uses(body, name, python=is_python(n))]


def _calls_of_itself(ctx: Context, bn: Node) -> list[Edge]:
    """The calls by which a renamed function called itself: the graph has no link from a symbol to itself. Not of a method,
    whose name says nothing without what it is called on."""
    if bn.id not in ctx.renamed or bn.kind == NodeKind.METHOD:
        return []
    alone = re.compile(rf"(?<![\w.$]){re.escape(bn.name)}\s*\(")
    lines = (ln for ln in _uses_within(ctx.base, bn, bn.name) if alone.search(ctx.base.line(bn.file_path, ln)))
    return [Edge(bn.id, bn.id, EdgeType.CALLS, metadata={"call_line": ln}) for ln in lines]


def _overridden_base(ctx: Context, bn: Node) -> Node | None:
    """The in-graph ancestor method that a removed method *bn* used to override (it now takes the calls)."""
    if bn.kind != NodeKind.METHOD:
        return None
    cid = class_id_of(bn)
    if cid is None or cid not in ctx.hix.symbols:
        return None
    for anc in ctx.hix.ancestors(cid):
        m = ctx.hix.methods_of(anc).get(bn.name)
        if m is not None:
            return m
    return None


def check_removed_overrides(ctx: Context) -> list[Finding]:
    """A removed or renamed override: calls through the base type silently run the base implementation now."""
    out: list[Finding] = []
    for sid in sorted(ctx.removed_ids):
        bn = ctx.bix.symbols[sid]
        if ctx.bix.is_test(bn) or (bn.name.startswith("__") and bn.name.endswith("__")):
            continue
        base_m = _overridden_base(ctx, bn)
        if base_m is None or not (sid in ctx.renamed or ctx.bix.callers(base_m.id) or ctx.bix.callers(sid)):
            continue
        if (value := ctx.member_values.get(sid)) is not None:
            if not (is_property(bn.decorators) or (bn.metadata or {}).get("accessor")):
                field = value[0]
                evidence = Evidence(
                    base_m.file_path,
                    base_m.start_line,
                    "the base method it formerly overrode",
                    ctx.head.line(base_m.file_path, base_m.start_line).strip()[:160],
                    "RIGHT",
                    "EXTENDS chain + same method name",
                    ctx.in_diff(base_m.file_path, base_m.start_line),
                )
                out.append(
                    Finding(
                        rule="member-became-value",
                        severity="warning",
                        confidence=0.7,
                        title=f"`{qual_of(sid)}` is a value now",
                        message=f"Check the calls that reach it through `{qual_of(base_m.id)}`.",
                        path=field.file_path,
                        line=field.start_line,
                        symbol=field.id,
                        evidence=[evidence],
                    )
                )
            continue
        renamed = sid in ctx.renamed
        new_name = ctx.hix.symbols[ctx.renamed[sid]].name if renamed else ""
        cls = qual_of(class_id_of(bn) or "")
        # The base hierarchy renamed the hook too: the override still overrides, under its new name, so calls through
        # the base type reach it as before. No override was lost, so this is a note, not a warning; only code that
        # still calls the old name on this class needs a look (the base may keep the old name as a shim).
        retargeted = None
        if renamed and class_id_of(bn) in ctx.hix.symbols:
            retargeted = next((m for anc in ctx.hix.ancestors(class_id_of(bn))
                               if (m := ctx.hix.methods_of(anc).get(new_name)) is not None), None)
        if retargeted is not None:
            anchor = ctx.hix.symbols[ctx.renamed[sid]]
            out.append(Finding(
                rule="override-drift", severity="info", confidence=0.6,
                title=(f"`{qual_of(sid)}` was renamed to `{new_name}` together with the base: it now overrides "
                       f"`{qual_of(retargeted.id)}`"),
                message=(f"Code that still calls `{bn.name}` on a `{cls}` reaches `{qual_of(base_m.id)}`; check that "
                         f"it forwards to `{new_name}`."),
                path=anchor.file_path, line=anchor.start_line, side="RIGHT", symbol=sid,
                evidence=[Evidence(retargeted.file_path, retargeted.start_line, "the base method it overrides now",
                                   ctx.head.line(retargeted.file_path, retargeted.start_line).strip()[:160], "RIGHT",
                                   "EXTENDS chain + same method name",
                                   ctx.in_diff(retargeted.file_path, retargeted.start_line))],
                facts={"base": retargeted.id, "old_base": base_m.id},
                tests=ctx.bix.tests_reaching(sid, limit=8),
            ))
            continue
        src = ctx.hix.symbols.get(base_m.id, base_m)
        body = " ".join(ctx.head.lines(src.file_path)[(src.start_line or 1):(src.end_line or 0)])
        abstract = "NotImplementedError" in body or any("abstractmethod" in d for d in (src.decorators or []))
        anchor = ctx.hix.symbols[ctx.renamed[sid]] if renamed else None
        out.append(Finding(
            rule="override-drift", severity="error" if abstract else "warning",
            confidence=0.85 if renamed else 0.7,
            title=(f"`{qual_of(sid)}` was renamed to `{new_name}`: it no longer overrides `{qual_of(base_m.id)}`"
                   if renamed else f"override `{qual_of(sid)}` was removed: `{cls}` now uses `{qual_of(base_m.id)}`"),
            message=(f"Calls of `{bn.name}` on a `{cls}` now run `{qual_of(base_m.id)}`"
                     + (" which raises NotImplementedError / is abstract." if abstract else ".")),
            path=anchor.file_path if anchor else bn.file_path, line=anchor.start_line if anchor else bn.start_line,
            side="RIGHT" if anchor else "LEFT", symbol=sid,
            evidence=[Evidence(src.file_path, src.start_line, "the base method that takes the calls now",
                               ctx.head.line(src.file_path, src.start_line).strip()[:160], "RIGHT",
                               "EXTENDS chain + same method name", ctx.in_diff(src.file_path, src.start_line))],
            facts={"callers": ctx.bix.fan_in(base_m.id) + ctx.bix.fan_in(sid), "base": base_m.id},
            suggestion=f"Keep the method name `{bn.name}` (or rename the base method and every override together).",
            tests=ctx.bix.tests_reaching(sid, limit=8),
        ))
    return out


def _member_syntax(ctx: Context, path: str, parsed: dict[str, tuple[Tree | None, list[bytes]]]) -> tuple[Tree | None, list[bytes]]:
    if path not in parsed:
        raw = ctx.head.source(path)
        grammar = _grammar(as_text_says(path, raw.decode("utf-8", "replace")))
        parsed[path] = (Parser(grammar).parse(raw) if grammar else None, raw.split(b"\n"))
    return parsed[path]


def _plain_member_value(ctx: Context, field: Node, owner: Node, parsed: dict[str, tuple[Tree | None, list[bytes]]]) -> bool:
    meta = field.metadata or {}
    if owner.id != meta.get("owner") or (owner.metadata or {}).get("has_base"):
        return False
    value = meta.get("default")
    if is_python(field):
        if not isinstance(value, str) or (said := ctx.names._statement(owner.id)) is None:
            return False
        module, cls = said
        if len(module.bound_in(cls).get(field.name, ())) != 1 or any(
            not isinstance(b, ast.Name) or b.id != "object" or module.binding(b.id, module.place[id(cls)]) is not None for b in cls.bases
        ):
            return False
        try:
            return isinstance(python_literal(value), (int, float, complex, str, bytes, list, dict, tuple))
        except (ValueError, SyntaxError, RecursionError):
            return False
    from code_intel.review.call_fits import named_at  # this module is imported by ts_names

    tree, rows = _member_syntax(ctx, field.file_path, parsed)
    bodies = set()
    for leaf in named_at(tree, rows, field.name, field.start_line, None) if tree and field.start_line is not None else ():
        at = leaf.parent
        while at is not None and at.type != "class_body":
            at = at.parent
        if at is not None:
            bodies.add(at)
    written = [n.default for b in bodies for n in _of_a_body(b, typed=False) if n.name == field.name]
    if len(written) != 1 or (node := written[0]) is None:
        return False
    while node.type == "parenthesized_expression" and len(node.named_children) == 1:
        node = node.named_children[0]
    if node.type == "unary_expression" and (operator := node.child_by_field_name("operator")) is not None and operator.type in ("+", "-"):
        argument = node.child_by_field_name("argument")
        return not node.has_error and argument is not None and argument.type == "number"
    return not node.has_error and node.type in {"number", "string", "template_string", "true", "false", "array", "object"}


def _value_findings(
    ctx: Context, was: Node, field: Node, owner: Node, uses: list[Evidence], has_error: bool,
    parsed: dict[str, tuple[Tree | None, list[bytes]]], may_be: Sequence[Evidence] = (),
) -> Iterator[Finding]:
    """Keep only errors the existing removal check found. A warning carries the remaining sites for review, and those that only may use it."""
    from code_intel.review.call_fits import calls_at  # call_fits reaches checks through ts_names

    prop = is_property(was.decorators) or bool((was.metadata or {}).get("accessor"))
    certain = has_error and not prop and _plain_member_value(ctx, field, owner, parsed) and not any(
        e.type == EdgeType.WRITES and (ctx.hix.file_of(e.source_id) != field.file_path
                                      or {at[0] for at in places_of(e.metadata)} != {field.start_line})
        for e in ctx.hix.other_in.get(field.id, ())
    )
    remaining = []
    for site in uses:
        path, line = site.path, site.line
        if certain and line is not None and not site.fact.startswith("text"):
            if (calls := calls_at(*_member_syntax(ctx, path, parsed), was.name, line, None)) and all(calls):
                where, _ = ctx.hix.names.find(f"{path}:{line}")
                location = f" in `{qual_of(where[0])}`" if where else ""
                yield Finding("member-became-value", "error", 0.95, f"`{qual_of(was.id)}` is a plain value now (line {line})",
                              f"This call fails{location}.", path, line,
                              evidence=[replace(site, note=f"calls `{was.name}`", fact="remaining call of the member replaced by a literal")],
                              facts={"member": was.id})
                continue
        remaining.append(replace(site, note=f"uses `{was.name}`", fact="remaining use found by the review"))
    remaining += [replace(site, note=f"may use `{was.name}`", fact="the name stands here, and the code does not say of what") for site in may_be]
    if remaining:
        yield Finding("member-became-value", "warning", 0.95, f"`{qual_of(was.id)}` is a value now",
                      "Check the remaining uses of this member.", field.file_path, field.start_line, symbol=field.id, evidence=remaining)


def check_removed_references(ctx: Context) -> list[Finding]:
    """What the head still names although it is gone. A name is looked up where it is used, in Python, TypeScript and JavaScript: one
    that an import, a re-export or an alias leads to a definition is not gone. Other languages go by the links of the graph, which know
    their line and not which use on it is theirs (:func:`_led_elsewhere`). What a line means by the name is one question for the errors and for what
    a model is asked (:class:`code_intel.review.ways.meant.Meant`): where the code does not say it, the line may use it, and is no error."""
    from code_intel.review.removed_uses import Verdict, passed_on, uses_left  # here: that module reads this one
    from code_intel.review.ts_member_uses import (  # uses the review snapshot and TypeScript call tracer
        member_recheck,
        recheck_member_declarations,
        recheck_members,
    )
    from code_intel.review.ways.meant import Meant  # and that one, too

    findings: list[Finding] = []
    # Python and Go have rules of their own for them (passed_on), and no graph has a link to one in Java, Kotlin, C or C++
    of_these = (*ctx.names.ts.extensions, ".rs")
    constants = {
        n.id: n for had in ctx.bix.constants.values() for n in had if as_written(n).endswith(of_these)
        # one whose file has another name now and still has it is not gone
        and not {n.id, ctx.names.moved.get(n.file_path, n.file_path) + n.id.removeprefix(n.file_path)} & ctx.hix.nodes.keys()
    }
    went = {sid: ctx.bix.symbols[sid] for sid in sorted(ctx.removed_ids)} | constants
    parsed: dict[str, tuple[Tree | None, list[bytes]]] = {}
    looked_up = (".py", *ctx.names.ts.extensions)
    ts_members: dict[str, tuple[str, str]] = {}
    contracts: dict[str, tuple[str, str]] = {}
    removed_fields = {
        sid for sid, node in ctx.bix.nodes.items()
        if sid not in ctx.hix.nodes and node.kind == NodeKind.FIELD
        and ctx.changed_file(node.file_path) and is_ts(node)
        and ctx.diff.map_line(node.file_path, node.start_line or 1)[0] not in ctx.parsed.unread_head
    }
    for sid in sorted(ctx.removed_ids | removed_fields):
        node = ctx.bix.nodes[sid]
        if (node.kind not in (NodeKind.FIELD, NodeKind.METHOD) or not is_ts(node)
                or node.file_path in ctx.names.ignored_removed or sid in ctx.member_values):
            continue
        if (owner := _defined_in(ctx.bix, node, (NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS))) is None:
            continue
        if (current := _now(ctx, ctx.bix.nodes[owner])) is not None:
            contracts[sid] = owner, current
            if sid in ctx.removed_ids or sid in ctx.bix.other_in:
                ts_members[sid] = owner, current
    new_requirements: dict[str, tuple[str, str]] = {}
    former = {current: previous for previous, current in (ctx.moved | ctx.renamed).items()}
    for node in ctx.hix.nodes.values():
        if node.kind not in (NodeKind.METHOD, NodeKind.FIELD) or not ctx.changed_file(node.file_path):
            continue
        previous = ctx.bix.nodes.get(node.id)
        if previous is not None and previous.source == node.source:
            continue
        if not is_ts(node) or node.file_path in ctx.parsed.unread_head:
            continue
        if (owner := _defined_in(ctx.hix, node, (NodeKind.INTERFACE,))) is not None:
            old_owner = former.get(owner, owner)
            if old_owner in ctx.bix.nodes:
                new_requirements[node.id] = old_owner, owner
    legacy: dict[str, dict[tuple[str, int], Evidence]] = {}
    for sid in ts_members:
        bn = ctx.bix.nodes[sid]
        if bn.kind != NodeKind.METHOD or ctx.bix.is_test(bn) or _inherited_in_head(ctx, bn):
            continue
        names_it = _Names(ctx, bn, None)
        legacy[sid] = {
            (site.path, site.line): site for site in _text_references(ctx, bn, set(), limit=None)
            if site.line is not None and names_it.at(site.path, site.line)
        }
    with member_recheck(ctx) as read:
        checked = recheck_members(ctx, ts_members, {sid: set(sites) for sid, sites in legacy.items()}, read)
        declaration_errors, uncertain_declarations = recheck_member_declarations(ctx, contracts, new_requirements, read)
    findings.extend(declaration_errors)
    if checked:
        ctx.ts_member_breaks.clear()
    open_members = [
        place
        for sid in sorted(removed_fields)
        if description_owner(node := ctx.bix.nodes[sid]) is not None
        and node.file_path not in ctx.names.ignored_removed
        for place in _described_field_leads(ctx, node)
    ]
    left = uses_left(ctx.names, [bn for sid, bn in went.items() if sid not in checked and as_written(bn).endswith(looked_up)])
    for sid, bn in (went | {sid: ctx.bix.nodes[sid] for sid in sorted(checked.keys() - went.keys())}).items():
        member = checked.get(sid)
        if (ctx.bix.is_test(bn) and sid not in constants) or (bn.name.startswith("__") and bn.name.endswith("__")):
            continue  # a constant is no test: others can use it
        value = ctx.member_values.get(sid)
        if member is None and _inherited_in_head(ctx, bn):
            continue
        in_go = bn.file_path.endswith(".go") and "#" not in qual_of(sid)  # with one it has no name of its own that others could write
        if class_id_of(bn) in ctx.removed_ids and sid not in left and not (in_go and type_stays(ctx, bn)):
            continue  # its class is gone too: a use of the class has its own finding, and its bare name is someone else's
        lost_where: set[str] = set()  # in Go: "" for every build
        new_id = ctx.moved.get(sid) or ctx.renamed.get(sid)
        new_name = ctx.hix.symbols[new_id].name if new_id else None
        said: dict[tuple[str, int], set[Verdict]] = defaultdict(set)
        for u in left.get(sid, []):
            said[u.path, u.line].add(u.verdict)
        # who imports a default gives it any name, so no link of the graph and no word has to name it; one that is still there, in another file or
        # by another name, is not what they miss: that is told below
        default = _is_a_default(bn) and new_id is None
        broken = {at for at, verdicts in said.items() if Verdict.BROKEN in verdicts and (default or sid in constants or ctx.head.is_python(at[0]))}
        found = {at for at, verdicts in said.items() if verdicts == {Verdict.FOUND}}  # not REBOUND: what takes the use over may not fit
        if sid in constants and sid in left and _is_a_type_now(ctx, bn):  # who imports it finds that, and who reads its value nothing
            home = ctx.names.moved.get(bn.file_path, bn.file_path)
            broken |= {(path, line) for path in {at[0] for at in found} for line in ctx.names.ts.as_a_value(path, bn.name, home)}
        names_it = _Names(ctx, bn, said if sid in left else None)
        meant = Meant(ctx, [bn], left.get(sid)) if _function_around(ctx.bix, bn) is None else None  # else its name is nobody else's
        may_be: list[Evidence] = []
        doubtful: list[str] = []  # an error, and yet not certain: the link was only possible
        sites = [_broken_use(ctx, bn, path, line) for path, line in sorted(broken)]
        site_conf = [0.95] * len(sites)
        sites += _handed_on(ctx, bn, left.get(sid, [])) if default else []
        seen_sites = {(s.path, s.line or 0) for s in sites}
        for e in _each_use(ctx.bix, sid) if sid in constants else [*ctx.bix.incoming.get(sid, []), *_calls_of_itself(ctx, bn)]:
            if sid in ctx.moved and (e.source_id == sid or e.source_id.startswith(sid.rsplit(":", 1)[0] + ".")):
                continue  # itself and its members: its name went along
            if member is not None and e.type == EdgeType.IMPLEMENTS:
                src = ctx.bix.nodes.get(e.source_id)
                if src is None or (sid, class_id_of(src)) not in uncertain_declarations:
                    continue  # retained declarations are checked against the head contract above
            if (e.metadata or {}).get("by_shape"):
                continue  # its type fits by the methods it has, without a word about the interface: it needs none
            src_b = ctx.bix.nodes.get(e.source_id)
            hline_owner = _now(ctx, src_b) if src_b is not None else None
            if hline_owner is None:
                continue  # the referencing code is gone too
            as_ = _as_written_there(ctx, e, bn) if sid in constants else bn  # the graph has the place of each use of one
            has_it = names_it if as_ is bn else _Names(ctx, as_, None)
            written = _still_written(ctx, e, as_, hline_owner, has_it)
            if written is None:
                continue
            hpath, hline, conf = written
            hline_owner = _around(ctx, hline_owner, hline)
            text = ctx.head.line(hpath, hline)
            if (hpath, hline) in found or not has_it.at(hpath, hline):
                continue
            if in_go:
                where = lost_to(ctx, bn, hpath, hline, hline_owner)
                if where is None:
                    continue
                lost_where.add(where)
            elif sid in constants:  # of a function the links say it without the place
                if _leads_on(ctx, e, as_.name, hline_owner, hline):
                    continue
            elif _resolves_in_head(ctx, hline_owner, bn.name, e.type, hline if e.type == EdgeType.CALLS else None, bn):
                continue
            by_links = conf == 0.95 and not (sid in constants or hpath.endswith(".go") or ctx.head.is_python(hpath))
            if by_links and _led_elsewhere(ctx, e, hline_owner, hline, bn.name):
                continue  # Python and Go have been asked by their own rules: a use can lead to what moved and no longer compile
            tier = (e.metadata or {}).get("resolution_tier")
            if tier in _RECEIVER_TIERS:
                conf -= 0.1
                if len(ctx.hix.by_name.get(bn.name, [])) > 0:
                    conf -= 0.15  # another symbol of that name may now take the call
            key = (hpath, hline)
            if key in seen_sites:
                continue
            seen_sites.add(key)
            imported = _FROM_IMPORT.match(text) if e.type == EdgeType.IMPORTS else None
            note = f"ImportError: `{imported.group(1)}` no longer defines `{bn.name}`" if imported else f"still references `{bn.name}`"
            site = Evidence(hpath, hline, note, text.strip()[:160], "RIGHT", f"base {_ev_fact(e)} from {qual_of(e.source_id)}", ctx.in_diff(hpath, hline))
            if meant is None or _means_it(ctx, e, as_, hpath, hline):
                sites.append(site)
                site_conf.append(conf)
                if meant is not None and not _is_certain(ctx, meant, e, bn, hpath, hline, hline_owner, is_a_value=value is not None):
                    doubtful.append(f"{hpath}:{hline}")
            else:
                may_be.append(site)
        # what a pattern takes out of the object there fails where it is used
        with_it = {(s.path, n) for s in sites if meant is not None and s.line is not None for n in meant.further(s.path, s.line)}
        # The model sees a capped sample of these member leads, but the finding keeps all of them.
        written = [] if sid in constants else _text_references(ctx, bn, seen_sites, limit=None if member else 10)
        for site in (s for s in written if (s.path, s.line or 0) not in found and names_it.at(s.path, s.line or 0)):
            where = "" if not in_go else lost_to(ctx, bn, site.path, site.line) if site.line is not None else None
            if where is not None:
                asked = meant if class_id_of(bn) is not None and (site.path, site.line) not in with_it else None
                (sites if asked is None or site.line is None or asked.at(site.path, site.line) else may_be).append(site)
                lost_where.update([where] if in_go else [])
        if bn.file_path in ctx.names.ignored_removed:
            may_be.extend(
                _broken_use(ctx, bn, use.path, use.line)
                for use in left.get(sid, ())
                if use.verdict is Verdict.UNCLEAR and (use.path, use.line) not in seen_sites
            )
        if member is not None:
            was_method = bn.kind == NodeKind.METHOD
            old_sites = [s for s in sites if was_method and (s.path, s.line) not in member.settled | member.broken]
            old_places = {(s.path, s.line): s for s in may_be if was_method and s.line is not None}
            old_places.update(legacy.get(sid, {}))
            unresolved = (
                (old_places.keys() | member.open)
                - member.broken - member.settled - {(s.path, s.line) for s in old_sites}
            )
            may_be = [
                replace(old_places[path, line], note=f"may still use `{bn.name}`")
                if (path, line) in old_places else
                Evidence(path, line, f"may still use `{bn.name}`", ctx.head.line(path, line).strip()[:160],
                         "RIGHT", "the type at the linked use could not be verified", ctx.in_diff(path, line))
                for path, line in sorted(unresolved)
            ]
            sites = old_sites + [
                Evidence(path, line, f"`{bn.name}` is missing from this type", ctx.head.line(path, line).strip()[:160],
                         "RIGHT", f"the base resolved `{qual_of(sid)}` here and the head type has no such member", ctx.in_diff(path, line))
                for path, line in sorted(member.broken)
            ]
            retained = {f"{site.path}:{site.line}" for site in old_sites}
            doubtful = [place for place in doubtful if place in retained]
            site_conf = (site_conf if old_sites else []) + [0.95] * len(member.broken)
            ctx.ts_member_breaks.extend((sid, path, line) for path, line in sorted(member.broken))
            open_members.extend((sid, path, line) for path, line in unresolved)
        if not sites and not may_be:
            continue
        places = [(s.path, s.line) for s in (*sites, *may_be) if s.line is not None]
        if bn.file_path in ctx.names.ignored_removed:
            ctx.ignored_uses.setdefault(bn.file_path, set()).update(places)
            continue
        ctx.told.setdefault(bn.name, {}).setdefault(sid, []).extend(places)
        if sid in constants:  # for who asks for them. A crate, a macro or a package can give the name there now, and no link says so
            ctx.constants.add(sid)
            ctx.had |= {(sid, path, line) for path, line in places if (path, line) not in broken}
            if not broken:
                continue  # a constant's use is an error only when name resolution proves it
            sites, may_be, doubtful = [s for s in sites if (s.path, s.line) in broken], [], []
        graph_sites = [s for s in sites if not s.fact.startswith("text")]
        if value is not None:
            of_a_value = _value_findings(ctx, bn, *value, sites, bool(graph_sites), parsed, may_be)
            findings.extend(replace(f, doubtful=doubtful) for f in of_a_value)
            continue
        conf = max(site_conf) if site_conf else 0.55 if sites else 0.5
        can = f"{len(may_be)} line(s) may still use `{bn.name}`"
        where_it_can = [f"{s.path}:{s.line}" for s in (may_be if member else may_be[:IN_A_REPORT])]
        outside = [s for s in sites if not ctx.changed_file(s.path)]
        what = f"renamed to `{new_name}`" if sid in ctx.renamed else ("moved" if sid in ctx.moved else "removed")
        if lost_where and "" not in lost_where:
            what = f"removed{min(lost_where)}"
        title = f"`{qual_of(sid)}` was {what} but " + (f"{len(sites)} reference(s) still use `{bn.name}`" if sites else can)
        anchor_path, anchor_line, side = bn.file_path, bn.start_line, "LEFT"
        if new_id:
            hn = ctx.hix.symbols[new_id]
            anchor_path, anchor_line, side = hn.file_path, hn.start_line, "RIGHT"
        f = Finding(
            rule="removed-still-referenced",
            severity="error" if graph_sites else "warning",
            confidence=conf,
            title=title,
            message=(f"{len(sites)} site(s) still use `{bn.name}`"
                     + (f", {len(outside)} of them in files this change does not touch" if outside else "")
                     + (". The receiver type no longer has this member." if member is not None else ". They will fail at import or call time.")
                     + (f" {can}: {', '.join(where_it_can[:5])}." if may_be else "")
                     if sites else f"{can}: the code does not say what object it is read from there."),
            path=anchor_path, line=anchor_line, side=side, symbol=sid,
            evidence=(sites or may_be)[:IN_A_REPORT], more=(sites or may_be)[IN_A_REPORT:], doubtful=doubtful,
            facts={"callers": ctx.bix.fan_in(sid), "sites": len(sites), "sites_outside_diff": len(outside),
                   "change": what, **({"may_be": where_it_can} if may_be else {}), **({"new_symbol": new_id} if new_id else {})},
            suggestion=(f"Update the remaining references to `{new_name}`, or keep `{bn.name} = {new_name}` as an alias."
                        if sid in ctx.renamed else
                        f"Update the remaining references, or keep `{bn.name}` (a deprecated alias) until they move."),
            tests=ctx.bix.tests_reaching(sid, limit=8),
        )
        findings.append(f)
    def distance(use: tuple[str, str, int]) -> tuple[bool, int, int, str, int, str]:
        sid, path, line = use
        member = ctx.bix.nodes[sid]
        source, target = PurePosixPath(path).parts, PurePosixPath(member.file_path).parts
        shared = next((i for i, (a, b) in enumerate(zip(source, target)) if a != b), min(len(source), len(target)))
        same_file = path == member.file_path
        return not same_file, len(source) + len(target) - 2 * shared, (
            abs(line - (member.start_line or 1)) if same_file else 0
        ), path, line, sid

    if open_members:
        open_members.sort(key=distance)
        described = [use for use in open_members if description_owner(ctx.bix.nodes[use[0]]) is not None]
        ctx.ts_described_field_leads = described[:10]
        ctx.omitted_ts_described_field_leads = len(described) - len(ctx.ts_described_field_leads)
        ctx.ts_member_leads = open_members[:10]
        ctx.omitted_ts_member_leads = max(0, len(open_members) - len(ctx.ts_member_leads))
    told = {(ctx.bix.nodes[f.symbol].name, e.path, e.line) for f in findings if f.rule == "removed-still-referenced" and f.symbol for e in f.places}
    lines = {(path, line) for _, path, line in told if line is not None}
    stays = {*ctx.moved, *ctx.renamed}
    files = {ctx.bix.nodes[f.symbol].file_path for f in findings if f.rule == "removed-still-referenced" and f.symbol
             and _is_a_default(ctx.bix.nodes[f.symbol]) and f.symbol not in stays}
    # of a definition that is gone, the look-up is asked above for Python alone: elsewhere its links have told who calls it
    for gone, uses in passed_on(ctx.names, [n for sid in sorted(ctx.removed_ids - ctx.member_values.keys()) if is_python(n := ctx.bix.symbols[sid])]):
        if gone.file_path in ctx.names.ignored_removed:
            places = [(u.path, u.line) for u in uses if u.verdict is Verdict.UNCLEAR]
            if places:
                ctx.ignored_uses.setdefault(gone.file_path, set()).update(places)
            continue
        ctx.told.setdefault(gone.name, {}).setdefault(gone.id, []).extend((u.path, u.line) for u in uses if u.verdict is Verdict.BROKEN)
        if _is_a_default(gone) and gone.file_path in files:
            continue  # told with the definition that was it
        at = {(u.path, u.line) for u in uses if u.verdict is Verdict.BROKEN and (gone.name, u.path, u.line) not in told}
        at = sorted(at - lines if _is_a_default(gone) else at)
        builds = {(u.path, u.line): u.where for u in uses}
        sites = [_broken_use(ctx, gone, path, line, builds[path, line]) for path, line in at] + (_handed_on(ctx, gone, uses) if _is_a_default(gone) else [])
        if sites:
            left = {builds[path, line] for path, line in at} or {""}
            findings.append(_passed_on_no_more(ctx, gone, sites, left.pop() if len(left) == 1 else " in some builds"))
    return findings


def _each_use(ix: Index, sid: str) -> list[Edge]:
    """The links to a constant, one for each place: a function has one link to it, whatever it does with it."""
    return [replace(link, metadata={**(link.metadata or {}), "places": [at]}) for link in ix.used_by(sid) for at in places_of(link.metadata)]


def _place_of(use: Edge) -> tuple[int, int | None]:
    """The line of the one place of *use* (:func:`_each_use`) and its column there; in the body of a macro the graph has the line alone."""
    [at] = places_of(use.metadata)
    return at[0], at[1] if len(at) > 1 else None


def _as_written_there(ctx: Context, use: Edge, gone: Node) -> Node:
    """*gone* by the name that the line of a use has for it: after ``use crate::core::LIMIT as CAP`` that is ``CAP``."""
    line, column = _place_of(use)
    said = re.match(r"(?:r#)?(\w+)", ctx.base.line(ctx.bix.file_of(use.source_id), line)[column:]) if column is not None else None
    return replace(gone, name=said[1]) if said is not None and said[1] != gone.name else gone


def _leads_on(ctx: Context, use: Edge, name: str, src_id: str, now: int) -> bool:
    """Whether what stands in the place of *use* on the line *now* leads to something: another link on that line, or in that function, says nothing of it. On a
    line that was edited each place that has the *name* is asked, and without a column whether the line leads to a thing of that name."""
    links = [(at, link.target_id) for link in ctx.hix.uses(src_id) for at in places_of(link.metadata) if at[0] == now]
    before, column = _place_of(use)
    if column is None:
        return any((to := ctx.hix.nodes.get(target)) is not None and to.name == name for _, target in links)
    was, line = ctx.base.line(ctx.bix.file_of(use.source_id), before), ctx.head.line(ctx.hix.file_of(src_id), now)
    if was.strip() == line.strip():
        places = {column + len(line.rstrip()) - len(was.rstrip())}  # it can stand further in now
    else:
        places = {found.start() for found in _word(name).finditer(line)}
    return places <= {at[1] for at, _ in links if len(at) > 1}


def _is_a_type_now(ctx: Context, was: Node) -> bool:
    """Whether of a constant and a type of one name in one file the type alone is left: ``const Kind = ..`` and ``type Kind = ..``."""
    same = {n.kind for n in ctx.hix.by_file.get(ctx.diff.map_line(was.file_path, 1)[0] or was.file_path, []) if n.name == was.name}
    return bool(same) and same <= {NodeKind.TYPE_ALIAS, NodeKind.INTERFACE}


def _handed_on(ctx: Context, gone: Node, uses: Iterable[Use]) -> list[Evidence]:
    """The lines that give the whole module of the default *gone* to somebody else: ``lazy(() => import("./Card"))``. What gets it can only
    read the default, but the file does not say that it does."""
    lines = sorted({(u.path, u.line) for u in uses if u.verdict == "unclear" and u.line in ctx.names.ts.hands_on(u.path)})
    note, fact = f"hands on the module of {gone.file_path}, whose default is gone", "text: an `import()` that somebody else gets, whole"
    return [Evidence(path, ln, note, ctx.head.line(path, ln).strip()[:160], "RIGHT", fact, ctx.in_diff(path, ln)) for path, ln in lines]


def _is_a_default(gone: Node) -> bool:
    return bool((gone.metadata or {}).get("default_export"))


def _passed_on_no_more(ctx: Context, gone: Node, sites: list[Evidence], where: str = "") -> Finding:
    """*where*: the builds that lose it, in words; "" for all."""
    from code_intel.review.removed_uses import was_defined_there  # here: that module reads this one

    was, advice = "there by an import", f"Take `{gone.name}` from where it is defined, or keep the import in {gone.file_path}."
    if was_defined_there(gone):
        was, advice = "defined there", f"Update the remaining references, or keep `{gone.name}` in {gone.file_path} until they move."
    fails = "They do not compile any more." if suffix(gone.file_path) == ".go" else "They will fail at import or call time."
    outside, default = sum(not ctx.changed_file(s.path) for s in sites), _is_a_default(gone)
    in_vain = default and ctx.names.ts.gives_a_default(ctx.names.moved.get(gone.file_path, gone.file_path))
    now, still = ("gives nothing that can be called as its default", "call it") if in_vain else ("has no default export any more", "still use it")
    sure = any(not s.fact.startswith("text") for s in sites)
    still = still if sure else "can still take it"
    return Finding(
        rule="removed-still-referenced",
        severity="error" if sure else "warning",
        confidence=0.95 if sure else 0.55,
        title=f"{gone.file_path} {now} but {len(sites)} reference(s) {still}"
        if default
        else f"{gone.file_path} does not give `{gone.name}` any more{where} but {len(sites)} reference(s) still take it from there",
        message=(
            (f"{len(sites)} site(s) {'can still take' if not sure else 'call' if in_vain else 'still import or use'} its default" if default else f"`{gone.name}` was {was}. {len(sites)} site(s) still use it")
            + (f", {outside} of them in files this change does not touch" if outside else "")
            + (f". {fails}" if sure else ": they hand the whole module on, and what takes it finds no default there.")
        ),
        path=gone.file_path,
        line=gone.start_line,
        side="LEFT",
        symbol=f"{gone.file_path}:{PurePosixPath(gone.file_path).name}:{NodeKind.FILE}" if default else gone.id,
        evidence=sites[:IN_A_REPORT],
        more=sites[IN_A_REPORT:],
        facts={"sites": len(sites), "sites_outside_diff": outside, "change": "passed on no more"},
        suggestion=f"{'Call it another way' if in_vain else 'Import it by its name'}, or keep the function as the `export default` of {gone.file_path}."
        if default
        else advice,
    )


def _broken_use(ctx: Context, bn: Node, path: str, line: int, where: str = "") -> Evidence:
    text = ctx.head.line(path, line).strip()
    imported = _FROM_IMPORT.match(text)
    note = f"ImportError: `{imported.group(1)}` no longer defines `{bn.name}`" if imported else f"still references `{bn.name}`{where}"
    if _is_a_default(bn):
        note = f"still uses the default of {bn.file_path}"
    return Evidence(path, line, note, text[:160], "RIGHT", f"`{bn.name}` leads to no definition there", ctx.in_diff(path, line))


class _Names:
    """Whether a line of the head that has the name of the removed definition *gone* can mean it. It cannot where every place of the name on
    the line is certainly something else: a variable of that name, which is set and read, and no method is used by it. Any other form can.
    *said*: what the look-up by name says of a Python project."""

    def __init__(self, ctx: Context, gone: Node, said: Mapping[tuple[str, int], set[Verdict]] | None) -> None:
        self._ctx, self._gone, self._said = ctx, gone, said
        self._does: dict[str, tuple[str, dict[int, set[Does]] | None]] = {}  # file -> its language, and what the name does on its lines
        self._takes: dict[str, bool] = {}

    def at(self, path: str, line: int) -> bool:
        if self._ctx.head.is_python(path):
            module = self._ctx.names.module(path)
            if self._said is None or module is None:
                return True  # not looked for, or a file that cannot be parsed
            if path not in self._takes:
                self._takes[path] = self._ctx.names.surely_takes(path, self._gone.file_path)
            if not self._takes[path]:
                return False  # the build links an import to the file beside it, and it can be a library's
            there = self._said.get((path, line), set())  # what is loaded, read behind a dot or imported there, and no name that is set
            looked_up = there - {"unseen"} if class_id_of(self._gone) is not None else there
            return bool(looked_up) or line in module.said_otherwise(self._gone.name)
        if path not in self._does:
            text = "\n".join(self._ctx.head.lines(path))
            written = as_text_says(path, text)
            self._does[path] = language_of(written), does(written, text, self._gone.name)
        language, lines = self._does[path]
        if lines is None or line not in lines:
            return True
        another = {Does.BOUND, Does.NOTED, Does.FIELD}
        if self._gone.kind != NodeKind.METHOD:
            another.add(Does.CALLED)
        elif language in ONLY_BEHIND:
            another.add(Does.READ)
        return not lines[line] <= another


def _described_field_leads(ctx: Context, field: Node) -> Iterator[tuple[str, str, int]]:
    """An unchanged name that may still read or set a field of an opaque described object."""
    moved = ctx.names.moved.get(field.file_path)
    if moved is not None and moved + field.id.removeprefix(field.file_path) in ctx.hix.nodes:
        return
    places: set[tuple[str, int]] = set()
    for edge in ctx.bix.used_by(field.id):
        if edge.type not in (EdgeType.READS, EdgeType.WRITES):
            continue
        path = ctx.bix.file_of(edge.source_id)
        for line, *_ in places_of(edge.metadata):
            home, where = ctx.diff.map_line(path, line)
            if home is not None and where is not None:
                places.add((home, where))
    for path, line in sorted(places):
        yield field.id, path, line


def _text_references(
    ctx: Context, bn: Node, seen: set[tuple[str, int]], *, limit: int | None = 10,
) -> list[Evidence]:
    """References the graph did not resolve: the name used as code (a call, an attribute, an import) in files that
    imported its module in the base graph, when no head symbol of that name could satisfy it."""
    name = bn.name
    if (around := _function_around(ctx.bix, bn)) is not None:
        return _left_inside(ctx, bn, around, seen)
    if len(name) < 4 or name in _COMMON_NAMES or name in BUILTIN_BLOCKLIST or ctx.hix.by_name.get(name):
        return []
    importers: set[str] = {bn.file_path}
    file_id = f"{bn.file_path}:{PurePosixPath(bn.file_path).name}:{NodeKind.FILE}"
    for e in ctx.bix.incoming.get(file_id, []) + ctx.bix.incoming.get(bn.id, []):
        if e.type == EdgeType.IMPORTS:
            importers.add(ctx.bix.file_of(e.source_id))
    out: list[Evidence] = []
    lost = file_id not in ctx.hix.nodes
    for path in sorted(importers):
        hpath = ctx.diff.by_old()[path].new_path if path in ctx.diff.by_old() else path
        if not hpath:
            continue
        lines = ctx.head.lines(hpath)
        there = code_uses(lines, name, python=ctx.head.is_python(hpath), dead=_led_there(ctx, path, hpath, bn.file_path) if lost else frozenset())
        if path in ctx.diff.by_old():  # in a file that nobody touched each line means what it meant
            left = set(_uses_now(ctx, bn, hpath, "", "\n".join(ctx.base.lines(path))))
            there = [i for i in there if i in left]
        known = {ctx.diff.map_line(path, line)[1] for line in _of_another_definition(ctx, bn, path)} | _made_on_another(ctx, bn, path, hpath)
        for i in there:
            if (hpath, i) in seen or i in known:
                continue
            out.append(Evidence(hpath, i, f"still uses `{name}`", lines[i - 1].strip()[:160], "RIGHT",
                                "text: identifier in a file that imported its module (the graph did not resolve it)",
                                ctx.in_diff(hpath, i)))
            seen.add((hpath, i))
            if limit is not None and len(out) >= limit:
                return out
    return out


def _led_there(ctx: Context, path: str, now: str, lost: str) -> frozenset[str]:
    """What the file at *path* writes in an import that led to *lost*, a file that is no more, and leads nowhere now."""
    def imports(ix: Index, at: str) -> Iterator[tuple[str, str]]:
        for e in ix.outgoing.get(f"{at}:{PurePosixPath(at).name}:{NodeKind.FILE}", []):
            if e.type == EdgeType.IMPORTS and (written := (e.metadata or {}).get("source_specifier")):
                yield written, ix.file_of(e.target_id)

    return frozenset({written for written, to in imports(ctx.bix, path) if to == lost} - {written for written, _ in imports(ctx.hix, now)})


def _of_another_definition(ctx: Context, bn: Node, path: str) -> set[int]:
    """The lines of a file of the base that have the name of *bn* once, for another definition of that name: a link leads there."""
    others = (other.id for other in ctx.bix.by_name.get(bn.name, ()) if other.id != bn.id)
    links = [e for sid in others for e in ctx.bix.used_by(sid) if ctx.bix.file_of(e.source_id) == path and not by_name_alone(e)]
    at = {place[0] for e in links for place in places_of(e.metadata)}
    at |= {_base_ref_line(ctx, e, bn.name) for e in links if e.type == EdgeType.IMPORTS and not places_of(e.metadata)}  # the import line
    return {line for line in at if line is not None and len(_word(bn.name).findall(ctx.base.line(path, line))) == 1}


def _made_on_another(ctx: Context, bn: Node, path: str, now: str) -> set[int]:
    """The lines of a file of Rust, *path* in the base and *now* in the head, that call the name of *bn*, a method that is gone, on a type which
    the one that lost it has no part in, and which was called so before: on that line, or for a new line on any. They never were calls of *bn*."""
    parent = ctx.bix.nodes.get(ctx.bix.defined_in.get(bn.id, ""))
    of = bn.metadata or {}
    if not now.endswith(".rs") or parent is None or parent.kind not in (NodeKind.CLASS, NodeKind.ENUM) or of.get("associated"):
        return set()  # of a trait, or of a type that nobody knows: which calls can mean it, their types do not say
    if parent.name != str(of.get("owner")).split("<", 1)[0].rpartition(".")[2]:
        return set()  # an alias, which can be another type under another `cfg`
    calls, had = ctx.hix.made_on(bn.name).get(now, {}), ctx.bix.made_on(bn.name)
    before = {ctx.diff.map_line(path, line)[1]: types for line, types in had.get(path, {}).items()}
    return {
        line
        for line, types in calls.items()
        if not any(_has_a_part_in(parent.name, each, by_a_trait="trait" in of) for each in types)
        and len(_word(bn.name).findall(text := ctx.head.line(now, line))) == len(re.findall(rf"\.\s*{re.escape(bn.name)}\b", text))  # and no `Cart::len`
        and (types == before.get(line) or (ctx.in_diff(now, line) and any(types in there.values() for there in had.values())))
    }


def _has_a_part_in(owner: str, written: str, *, by_a_trait: bool) -> bool:
    """Whether a call on `Rc<shop::Cart>/shop::Cart` can lead to a method of ``owner``: where it is that type or derefs to it, and for a method of a
    trait also where it is among the arguments, for a `Vec<Cart>` has a `clone` if a `Cart` has one. ``?`` can be each type."""
    if not by_a_trait:
        while (outer := re.sub(r"<[^<>]*>", "", written)) != written:
            written = outer
    return bool({owner, "?"} & set(re.findall(r"\w+|\?", written)))


def _left_inside(ctx: Context, bn: Node, around: str, seen: set[tuple[str, int]]) -> list[Evidence]:
    """The same for what was defined inside a function: its bare name in that function, where nothing else gives it now."""
    now = _now(ctx, ctx.bix.nodes[around])
    path = ctx.hix.file_of(now) if now is not None else ""
    if now is None or not ctx.names.knows_lines(path):
        return []
    first, last = span(ctx.hix.nodes[now])
    left = [ln for ln, can_be in sorted(ctx.names.named(path, bn).items()) if can_be and first <= ln <= last and (path, ln) not in seen]
    fact = "text: its name, in the function that it was defined in (the graph had no link for it)"
    return [Evidence(path, ln, f"still uses `{bn.name}`", ctx.head.line(path, ln).strip()[:160], "RIGHT", fact, ctx.in_diff(path, ln)) for ln in left]


def _function_around(ix: Index, n: Node) -> str | None:
    """The function or method that *n* is defined in: its name stands for it only there."""
    return _defined_in(ix, n, (NodeKind.FUNCTION, NodeKind.METHOD))


def _defined_in(ix: Index, n: Node, kinds: Iterable[NodeKind] = (NodeKind.CLASS, NodeKind.FUNCTION, NodeKind.METHOD)) -> str | None:
    """The symbol around *n*, where it is one of these *kinds*."""
    around = qual_of(n.id).rpartition(".")[0]
    return next((i for kind in kinds if (i := f"{n.file_path}:{around}:{kind}") in ix.nodes), None)


#: The beginning of a line that defines something, up to its name; a Go method has its receiver before that.
_DEFINED = re.compile(r"^(?:(?:function|def|class)\s+|func\s+(?:\([^)]*\)\s*)?)[\w$]+")


#: The path of another file in a line that takes something from it: ``from './Card'``, ``import('./Card')``, ``require("./Card")``.
_FROM_A_PATH = re.compile(r"""\b((?:from|import|require)\b\s*\(?\s*)(['"`])([^'"`]*)\2""")


def _without_a_path(line: str, dead: Container[str] = ()) -> str:
    """The *line* without the path it takes something from. Not where that is *dead*, the path of a file that is no more: it fails whatever it takes."""
    return _FROM_A_PATH.sub(lambda m: m[0] if m[3] in dead else m[1], line)


def code_uses(lines: list[str], name: str, python: bool, dead: Container[str] = ()) -> list[int]:
    """Lines where *name* is used as code: called, read as an attribute, or imported (not defined, not in a string
    or comment). Python is tokenized; other languages use a line regex that skips comment lines."""
    hits: list[int] = []
    if python:
        import io
        import tokenize

        try:
            toks = list(tokenize.generate_tokens(io.StringIO("\n".join(lines) + "\n").readline))
        except (tokenize.TokenError, SyntaxError, IndentationError):
            toks = []
        for k, t in enumerate(toks):
            if t.type != tokenize.NAME or t.string != name:
                continue
            j = k - 1
            while j >= 0 and toks[j].type in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT):
                j -= 1
            prev = toks[j] if j >= 0 else None
            nxt = toks[k + 1] if k + 1 < len(toks) else None
            line_text = lines[t.start[0] - 1].lstrip() if t.start[0] <= len(lines) else ""
            if prev is not None and prev.type == tokenize.NAME and prev.string in ("def", "class"):
                continue
            called = nxt is not None and nxt.string == "("
            attr = prev is not None and prev.string == "."
            imported = line_text.startswith(("from ", "import ")) or (
                prev is not None and prev.string in (",", "(") and _in_import(toks, k))
            if (called or attr or imported) and t.start[0] not in hits:
                hits.append(t.start[0])
        return hits
    rx = re.compile(rf"(?:\.{re.escape(name)}\b|(?<![\w.$]){re.escape(name)}\s*\(|\bimport\b.*(?<![\w.$]){re.escape(name)}\b)")
    for i, text in enumerate(lines, 1):
        s = text.lstrip()
        if s.startswith(("//", "#", "*", "/*")):  # comments
            continue
        # what a line defines is no use, what stands behind it can be one; nor is the name of a file, which often is that of what it holds
        if rx.search(_without_a_path(_DEFINED.sub("", s), dead)):
            hits.append(i)
    return hits


def _in_import(toks: list, k: int) -> bool:
    """Token *k* sits inside a parenthesised ``from x import (a, b)`` list."""
    import tokenize

    depth = 0
    for j in range(k - 1, max(-1, k - 400), -1):
        t = toks[j]
        if t.string == ")":
            depth += 1
        elif t.string == "(":
            if depth == 0:
                return any(toks[x].type == tokenize.NAME and toks[x].string == "import" for x in range(max(0, j - 3), j))
            depth -= 1
        elif t.type == tokenize.NEWLINE:
            return False
    return False


# ---------------------------------------------------------------------------
# Check 2: call sites that no longer bind to the signature they call
# ---------------------------------------------------------------------------


def _target_signature(ix: Index, tgt: Node) -> tuple[Signature | None, Node | None, str]:
    """(signature as called, the def it comes from, mode) for a CALLS target on the side of *ix*."""
    if tgt.kind == NodeKind.CLASS:
        init = constructor_of(tgt, ix)
        if init is None or not _signature_checkable(init, ix):
            return None, None, ""
        sig = Signature.parse(init.parameters)
        return (sig.drop_first() if sig else None), init, "ctor"
    if not _signature_checkable(tgt, ix):
        return None, None, ""
    sig = Signature.parse(tgt.parameters)
    if sig is None:
        return None, None, ""
    return sig, tgt, _kind_of_method(tgt)


def _misfit(ix: Index, names: _Head, tgt: Node, path: str, site: CallSite, call: ast.Call, by_an_object: bool) -> list[str] | None:
    """Why the *call* cannot bind to *tgt*, of the side of *ix*; None where nobody can say how that is called. *by_an_object*: the graph
    has linked it as a call on an object of the class."""
    sig, def_node, mode = _target_signature(ix, tgt)
    if sig is None or def_node is None:
        return None
    if mode != "instance":
        return bind(sig.drop_first() if mode == "class" else sig, site)
    from_class = names.from_class(path, call, by_an_object=by_an_object)
    problems = bind(sig if from_class else sig.drop_first(), site)
    return [] if from_class is None and not bind(sig, site) else problems  # it may be either: told when neither fits


def _place(e: Edge) -> tuple[int, int] | None:
    """Where the name of a link's call begins: line and column. None where the link does not say it."""
    at = (e.metadata or {}).get("call_at")
    return (at[0], at[1]) if at else None


def _call_occurrences(edges: Iterable[Edge]) -> Iterator[Edge]:
    """Recover each recorded occurrence before asking what this argument list gives."""
    for edge in edges:
        for call in each_call(edge):
            if call.type != EdgeType.CALLS or (first := _place(call)) is None:
                continue
            for line, column, confidence in sure_places(call.confidence, places_of(call.metadata)):
                if column is not None:
                    start = call.metadata.get("call_line", line) if first == (line, column) else line
                    yield replace(call, confidence=confidence, metadata=call.metadata | {"call_line": start, "call_at": [line, column]})


def _reached(edges: list[Edge], line_now: Callable[[int], int | None]) -> dict[tuple[int, int], set[str]]:
    """The place of each call -> the definitions that it reaches (not :func:`by_name_alone`)."""
    out: dict[tuple[int, int], set[str]] = defaultdict(set)
    for e in _call_occurrences(edges):
        at = _place(e)
        if at is None or by_name_alone(e):
            continue
        if (line := line_now(at[0])) is not None:
            out[line, at[1]].add(e.target_id)
    return out


def _handed_over(ctx: Context) -> Iterator[tuple[Edge, str]]:
    """The calls on lines that nobody touched which reach another definition than before, with the one before: an import leads
    elsewhere, or a method went from a class whose base has one of that name."""
    for sid, edges in ctx.hix.outgoing.items():
        before = ctx.bix.outgoing.get(sid, [])
        if not ctx.head.is_python(ctx.hix.file_of(sid)) or [e.target_id for e in before] == [e.target_id for e in edges]:
            continue
        was = _reached(before, partial(_line_now, ctx.diff, ctx.bix.file_of(sid)))
        now = _reached(edges, lambda line: line)
        for e in _call_occurrences(edges):
            at = _place(e)
            if at in was and e.target_id in now.get(at, ()) and not now[at] & was[at]:
                yield e, min(was[at])


def _line_now(diff: Diff, path: str, line: int) -> int | None:
    return diff.map_line(path, line)[1]


def _touched_calls(ctx: Context, path: str) -> set[tuple[int, int]]:
    """The places of the calls whose text the change touches, on any of its lines. What changes inside one of the arguments does not
    change the call."""
    calls, fd = ctx.hix.calls_index(path), ctx.diff.by_new().get(path)
    # where lines went and none came: between two lines
    gaps = [h.new_start + 0.5 for h in fd.hunks if not h.new_len] if fd is not None else []
    changed = sorted([*ctx.added_by_file[path], *gaps])
    out: set[tuple[int, int]] = set()
    for node, name in (c for on_line in calls.calls.values() for c in on_line) if calls.ok else ():
        end = node.end_lineno or node.lineno
        inside = [(a.lineno, a.end_lineno or a.lineno) for a in (*node.args, *(k.value for k in node.keywords))]
        for at in changed[bisect_left(changed, node.lineno) : bisect_right(changed, end)]:
            if not any(first < at < last for first, last in inside):
                out.add(calls.name_at(node, name))
                break
    return out


def check_call_bindings(ctx: Context) -> list[Finding]:
    """Bind every call that might have changed: calls of a symbol whose signature changed, calls whose text changed, and calls that
    reach another definition than before (:func:`_handed_over`). One finding per called symbol, listing every site that would raise ``TypeError``."""
    ix = ctx.hix
    sig_changed: set[str] = set()
    for sid in ctx.modified_ids:
        hn, bn = ix.symbols[sid], ctx.bix.symbols[sid]
        if (hn.parameters or "") != (bn.parameters or ""):
            sig_changed.add(sid)
            if hn.name == "__init__":
                cid = class_id_of(hn)
                if cid:
                    sig_changed.add(cid)
    candidates: dict[str, list[Edge]] = defaultdict(list)
    for sid in sig_changed:
        candidates[sid].extend(_call_occurrences(ix.callers(sid)))
    for path in ctx.added_by_file:
        if not ctx.head.is_python(path) or not (touched := _touched_calls(ctx, path)):
            continue
        for sid in (*(n.id for n in ix.by_file.get(path, [])), f"{path}:{PurePosixPath(path).name}:{NodeKind.FILE}"):
            for e in _call_occurrences(ix.outgoing.get(sid, ())):
                if e.type == EdgeType.CALLS and _place(e) in touched:
                    candidates[e.target_id].append(e)
    reached_before: dict[str, set[str]] = defaultdict(set)
    handed_over: dict[tuple[str, tuple[int, int] | None], Node] = {}
    for e, before in _handed_over(ctx):
        candidates[e.target_id].append(e)
        reached_before[e.target_id].add(before)
        handed_over[ix.file_of(e.source_id), _place(e)] = ctx.bix.nodes[before]
    findings: list[Finding] = []
    for tid, edges in sorted(candidates.items()):
        tgt = ix.nodes.get(tid)
        if tgt is None or tgt.kind not in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS):
            continue
        sig, def_node, mode = _target_signature(ix, tgt)
        if sig is None or def_node is None:
            continue
        bad: list[Evidence] = []
        seen: set[tuple[str, tuple[int, int]]] = set()
        for e in edges:
            said = e.metadata or {}
            line, path, at = said.get("call_line"), ix.file_of(e.source_id), _place(e)
            if not line or not ix.snap.is_python(path) or at is None or by_name_alone(e):
                continue  # nothing is written there that calls it (a route that a test client asks for), or not for certain
            if (path, at) in seen:
                continue
            seen.add((path, at))
            # an import can give it another name there; what a variable or `cls` stands for at that point is not certain
            by_name = None if said.get("resolution_tier") == "import_resolved" and not said.get("via_alias") else tgt.name
            cix = ix.calls_index(path)
            if not getattr(cix, "ok", False):
                continue
            for site, node in call_sites(cix, line, by_name, ctx.head.lines(path), at):
                by_an_object = said.get("resolution_tier") in _RECEIVER_TIERS
                problems = _misfit(ix, ctx.names, tgt, path, site, node, by_an_object)
                before = handed_over.get((path, at))
                if problems and before is not None and _misfit(ctx.bix, ctx.names, before, path, site, node, by_an_object):
                    continue  # it failed before, too
                if problems:
                    bad.append(Evidence(path, line, "; ".join(problems), site.text, "RIGHT",
                                        f"{_ev_fact(e)} from {qual_of(e.source_id)}", ctx.in_diff(path, line),
                                        column=at[1], occurrence_line=at[0] if at[0] != line else None))
        if not bad:
            continue
        bad.sort(key=lambda site: (site.path, site.line or 0, site.column or 0))
        outside = [b for b in bad if not ctx.changed_file(b.path)]
        changed_sig = def_node.id in sig_changed or tid in sig_changed
        bsig = ctx.bix.symbols.get(def_node.id)
        old = Signature.parse(bsig.parameters) if bsig is not None else None
        previous = (old.drop_first() if mode in ("instance", "class", "ctor") else old).render() if old and changed_sig else ""
        what = f"`{qual_of(tid)}`" + (" (constructor)" if mode == "ctor" else "")
        anchor = def_node if changed_sig else None
        if anchor is not None:
            path, line = anchor.file_path, ctx.anchor_head(anchor)
        else:
            first_in = next((b for b in bad if b.in_diff), bad[0])
            path, line = first_in.path, first_in.line
        conf = 0.95
        if all("receiver_method" in b.fact for b in bad):
            conf = 0.8
        findings.append(Finding(
            rule="broken-call",
            severity="error",
            confidence=conf,
            title=f"{len(bad)} call(s) of {what} no longer match its signature",
            message=(f"{what} takes `{sig.render()}`"
                     + (f" (was `{previous}`)" if previous else "")
                     + f"; {len(bad)} call site(s) would raise TypeError"
                     + (f", {len(outside)} in files this change does not touch." if outside else ".")
                     + (f" Before this change such calls reached {', '.join(f'`{b}`' for b in sorted(reached_before[tid]))}."
                        if reached_before[tid] and not changed_sig else "")),
            path=path, line=line, side="RIGHT", symbol=tid,
            evidence=bad[:IN_A_REPORT], more=bad[IN_A_REPORT:],
            facts={"callers": ix.fan_in(tid), "broken_sites": len(bad), "sites_outside_diff": len(outside),
                   "signature": sig.render(), "previous_signature": previous, "signature_changed": changed_sig},
            suggestion=("Update the call sites listed, or give the new parameter a default so existing calls keep "
                        "working." if changed_sig else "Fix the call to match the signature."),
            tests=ix.tests_reaching(tid, limit=8),
        ))
    return findings


def check_go_calls(ctx: Context) -> list[Finding]:
    """The calls of a Go function or method that its new signature does not take any more, one finding for each function. Only those
    that Go surely refuses: a constant takes the type that is asked for, and what an interface takes the text does not say."""
    findings: list[Finding] = []
    for sid in sorted(ctx.modified_ids):
        hn, bn = ctx.hix.symbols[sid], ctx.bix.symbols[sid]
        if not hn.file_path.endswith(".go") or hn.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or (change := new_signature(ctx, bn, hn)) is None:
            continue
        bad: dict[tuple[str, int, int], Evidence] = {}
        for e in _call_occurrences(ctx.hix.callers(sid)):
            path, at = ctx.hix.file_of(e.source_id), (e.metadata or {}).get("call_at")
            if at is None or e.confidence < 0.7 or (path, *at) in bad or not refused(ctx, change, hn, path, at):
                continue
            line, column = at
            bad[path, line, column] = Evidence(path, line, "does not fit it", ctx.head.line(path, line).strip()[:160], "RIGHT",
                                               f"{_ev_fact(e)} from {qual_of(e.source_id)}", ctx.in_diff(path, line), column=column)
        if not bad:
            continue
        sites = [bad[place] for place in sorted(bad)]
        outside = sum(not ctx.changed_file(path) for path, *_ in bad)
        findings.append(Finding(
            rule="broken-call", severity="error", confidence=0.9,
            title=f"{len(bad)} call(s) of `{qual_of(sid)}` no longer match its signature",
            message=(f"`{qual_of(sid)}` is `{change.written[1]}` (was `{change.written[0]}`); Go refuses {len(bad)} call(s)"
                     + (f", {outside} in files this change does not touch." if outside else ".")),
            path=hn.file_path, line=ctx.anchor_head(hn), side="RIGHT", symbol=sid, evidence=sites[:IN_A_REPORT], more=sites[IN_A_REPORT:],
            facts={"callers": ctx.hix.fan_in(sid), "broken_sites": len(bad), "sites_outside_diff": outside, "signature": change.written[1],
                   "previous_signature": change.written[0], "signature_changed": True},
            suggestion="Update the calls listed, or keep the old function beside one with a new name.",
            tests=ctx.hix.tests_reaching(sid, limit=8),
        ))
    return findings


# ---------------------------------------------------------------------------
# Check 3: public API changes
# ---------------------------------------------------------------------------


def _base_with_same_break(ctx: Context, hn: Node, breaking: dict[str, list[str]]) -> str | None:
    """The furthest ancestor method that *hn* overrides and that breaks the same way, if any."""
    cid = class_id_of(hn)
    if hn.kind != NodeKind.METHOD or cid is None or cid not in ctx.hix.symbols:
        return None
    same = [m for anc in ctx.hix.ancestors(cid)
            if breaking.get(m := f"{anc.rsplit(':', 1)[0]}.{hn.name}:{NodeKind.METHOD}") == breaking[hn.id]]
    return same[-1] if same else None


def missing_tags_note(ctx: Context) -> str:
    """What :func:`removed_from_go` could not tell; "" when it could."""
    return "; ".join(
        f"for {n} removed Go definition(s) that another module could import it is not known whether that breaks others: {why}"
        for why, n in ctx.unsettled_in_go.items()
    )


def check_public_api(ctx: Context) -> list[Finding]:
    """One finding per break: a removed class carries the members removed with it, and a base method carries the
    overrides that change the same way."""
    out = removed_from_go(ctx)
    removed = []
    for sid in sorted(ctx.removed_ids):
        bn = ctx.bix.symbols[sid]
        if not ctx.bix.is_public(bn) or bn.kind not in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS):
            continue
        if bn.file_path.endswith(".go"):
            continue
        if sid in ctx.moved and ctx.hix.is_public(ctx.hix.symbols[ctx.moved[sid]]):
            continue
        if _inherited_in_head(ctx, bn):
            continue
        removed.append(bn)
    classes = {bn.id for bn in removed if bn.kind == NodeKind.CLASS}
    members: dict[str, int] = defaultdict(int)
    for bn in removed:
        cid = class_id_of(bn)
        if cid is not None and cid in classes:
            members[cid] += 1
    for bn in removed:
        sid = bn.id
        if class_id_of(bn) in classes:
            continue  # it goes with its class
        what = f"renamed to `{ctx.hix.symbols[ctx.renamed[sid]].name}`" if sid in ctx.renamed else "removed"
        if sid in ctx.member_values:
            what = "replaced by a value"
        with_it = f" Its {members[sid]} public member(s) go with it." if members[sid] else ""
        out.append(Finding(
            rule="public-api-break", severity="warning", confidence=0.8,
            title=f"public `{qual_of(sid)}` was {what}",
            message=(f"`{qual_of(sid)}` is public API ({(bn.metadata or {}).get('alive_reason', '')}); code outside this "
                     f"repository {'may need to change' if sid in ctx.member_values else 'that uses it breaks'}.{with_it}"),
            path=bn.file_path, line=bn.start_line, side="LEFT", symbol=sid,
            facts={"callers": ctx.bix.fan_in(sid), "public_reason": (bn.metadata or {}).get("alive_reason"),
                   "members": members[sid]},
            suggestion="Keep a deprecated alias for a release, and note the break in the changelog.",
            tags=["breaking"],
        ))
    sigs: dict[str, tuple[Signature, Signature]] = {}
    breaking: dict[str, list[str]] = {}
    for sid in sorted(ctx.modified_ids):
        hn, bn = ctx.hix.symbols[sid], ctx.bix.symbols[sid]
        if not (ctx.bix.is_public(bn) or ctx.hix.is_public(hn)) or (hn.parameters or "") == (bn.parameters or ""):
            continue
        if not is_python(hn) or hn.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
            continue
        old, new = Signature.parse(bn.parameters), Signature.parse(hn.parameters)
        if old is None or new is None:
            continue
        if breaks := breaking_changes(old, new):
            sigs[sid], breaking[sid] = (old, new), breaks
    overrides: dict[str, list[str]] = defaultdict(list)
    for sid in breaking:
        if base := _base_with_same_break(ctx, ctx.hix.symbols[sid], breaking):
            overrides[base].append(sid)
    folded = {sid for ids in overrides.values() for sid in ids}
    for sid, breaks in breaking.items():
        if sid in folded:
            continue  # its base method's finding names it
        hn, (old, new) = ctx.hix.symbols[sid], sigs[sid]
        same = overrides.get(sid, [])
        also = (f" {len(same)} override(s) change the same way: " + ", ".join(f"`{qual_of(o)}`" for o in same[:5])
                + ("…" if len(same) > 5 else "") + ".") if same else ""
        out.append(Finding(
            rule="public-api-break", severity="warning", confidence=0.85,
            title=f"public `{qual_of(sid)}` changed incompatibly: {breaks[0]}",
            message=f"`{qual_of(sid)}{old.render()}` → `{new.render()}`: " + "; ".join(breaks) + "." + also,
            path=hn.file_path, line=ctx.anchor_head(hn), side="RIGHT", symbol=sid,
            facts={"callers": ctx.hix.fan_in(sid), "breaks": breaks, "old": old.render(), "new": new.render(),
                   "overrides": same},
            suggestion="Give new parameters defaults and keep old names working (accept and warn), or note the break.",
            tags=["breaking"],
        ))
    return out


# ---------------------------------------------------------------------------
# Check 4: override drift (cross-file contract)
# ---------------------------------------------------------------------------


def check_override_drift(ctx: Context) -> list[Finding]:
    ix, bix = ctx.hix, ctx.bix
    out: list[Finding] = []
    for sid in sorted(ctx.modified_ids):
        hn, bn = ix.symbols[sid], bix.symbols[sid]
        if hn.kind != NodeKind.METHOD or not is_python(hn) or hn.name.startswith("__"):
            continue
        if (hn.parameters or "") == (bn.parameters or ""):
            continue
        new, old = Signature.parse(hn.parameters), Signature.parse(bn.parameters)
        if new is None or old is None:
            continue
        cid = class_id_of(hn)
        if cid is None or cid not in ix.symbols:
            continue
        related: list[tuple[str, Node]] = []
        for anc in ix.ancestors(cid):
            m = ix.methods_of(anc).get(hn.name)
            if m is not None:
                related.append(("overrides", m))
                break
        for desc in ix.descendants(cid):
            m = ix.methods_of(desc).get(hn.name)
            if m is not None:
                related.append(("overridden by", m))
        drift: list[Evidence] = []
        for rel, m in related:
            if m.id in ctx.modified_ids and (m.parameters or "") != (bix.symbols.get(m.id, m).parameters or ""):
                continue  # updated in the same change
            ms = Signature.parse(m.parameters)
            if ms is None or ms.has_varargs or ms.has_varkw:
                continue
            was = [p.name for p in old.params if p.kind not in ("varargs", "varkw")]
            now = [p.name for p in new.params if p.kind not in ("varargs", "varkw")]
            theirs = [p.name for p in ms.params if p.kind not in ("varargs", "varkw")]
            if was == theirs and now != theirs:
                drift.append(Evidence(m.file_path, m.start_line, f"{rel} `{qual_of(m.id)}{ms.render()}` (unchanged)",
                                      ctx.head.line(m.file_path, m.start_line).strip()[:160], "RIGHT",
                                      "EXTENDS chain + same method name", ctx.in_diff(m.file_path, m.start_line)))
        if drift:
            out.append(Finding(
                rule="override-drift", severity="warning", confidence=0.8,
                title=f"`{qual_of(sid)}` now takes `{new.render()}` but {len(drift)} related override(s) still take `{old.render()}`",
                message="Callers that go through the base type will pass arguments the other implementations do not accept.",
                path=hn.file_path, line=ctx.anchor_head(hn), side="RIGHT", symbol=sid, evidence=drift,
                facts={"callers": ix.fan_in(sid), "related": len(drift)},
                suggestion="Change the overrides in the same change, or keep the old parameters accepted.",
                tests=ix.tests_reaching(sid, limit=8),
            ))
    return out


# ---------------------------------------------------------------------------
# Check 5: hub changes with no test, and inverted conditions in used code
# ---------------------------------------------------------------------------

_FLIP_PAIRS = [("==", "!="), ("<=", ">"), (">=", "<"), (" is not ", " is "), (" not in ", " in "), (" and ", " or "),
               ("True", "False"), ("any(", "all("), ("&&", "||"), ("===", "!==")]
_COND_START = re.compile(r"^\s*(if|elif|while|return|assert|and|or|\w+\s*=)\b|\bif\b|\bwhile\b|&&|\|\|")


def _is_flip(old: str, new: str) -> bool:
    """*new* is *old* with its condition inverted: one ``not`` more or less (parentheses aside), or one comparison /
    boolean operator swapped for its opposite."""
    a, b = " ".join(old.split()), " ".join(new.split())
    if a == b or not _COND_START.search(a):
        return False
    n_a, n_b = len(re.findall(r"\bnot\b", a)), len(re.findall(r"\bnot\b", b))

    def bare(x: str) -> str:
        return re.sub(r"[()\s]", "", re.sub(r"\bnot\b", "", x))

    if abs(n_a - n_b) == 1 and bare(a) == bare(b):
        return True
    for x, y in _FLIP_PAIRS:
        if a.replace(x, "\0") == b.replace(y, "\0") or a.replace(y, "\0") == b.replace(x, "\0"):
            return True
    return False


def _flips(fd: FileDiff, lo: int, hi: int) -> list[tuple[int, str, str]]:
    """Rewritten lines inside [lo, hi] whose only change inverts a condition (hunks that replace line for line)."""
    out = []
    for h in fd.hunks:
        if not h.removed or len(h.removed) != len(h.added):
            continue
        for (_, old), (ln, new) in zip(sorted(h.removed.items()), sorted(h.added.items())):
            if lo <= ln <= hi and _is_flip(old, new):
                out.append((ln, old.strip(), new.strip()))
    return out


def check_hub_changes(ctx: Context) -> list[Finding]:
    """A condition inverted in a function its callers rely on (``logic-flip``), else a changed hub that no test
    reaches (``untested-hub-change``)."""
    tests_in_diff = {p for p in (*ctx.added_by_file, *ctx.removed_by_file) if is_test_path(p)}
    by_new = ctx.diff.by_new()
    out: list[Finding] = []
    for sid in sorted(ctx.modified_ids):
        n = ctx.hix.symbols[sid]
        if n.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or ctx.hix.is_test(n):
            continue
        fd = by_new.get(n.file_path)
        flips = _flips(fd, *span(n)) if fd else []
        found = _logic_flip(ctx, n, flips[0], tests_in_diff) if flips and ctx.hix.fan_in(sid) >= 2 else _untested_hub(ctx, n)
        if found:
            out.append(found)
    return out


def _logic_flip(ctx: Context, n: Node, flip: tuple[int, str, str], tests_in_diff: set[str]) -> Finding:
    ix, sid = ctx.hix, n.id
    ln, old, new = flip
    fan, files = ix.fan_in(sid), ix.caller_files(sid)
    tests = ix.tests_reaching(sid, limit=12)
    touched = [t for t in tests if t.split("::", 1)[0] in tests_in_diff]  # a test that reaches it changed too
    return Finding(
        rule="logic-flip", severity="info" if touched else "warning", confidence=0.35 if touched else 0.6,
        title=f"condition inverted in `{qual_of(sid)}` ({fan} callers in {len(files)} files)",
        message=(f"`{old}` → `{new}`. {fan} caller(s) depend on the old behaviour"
                 + (f"; {len(touched)} test(s) that reach it changed too." if touched
                    else "; no test that reaches it changed in this diff.")),
        path=n.file_path, line=ln, side="RIGHT", symbol=sid,
        evidence=_caller_evidence(ctx, sid, quote=True),
        facts={"callers": fan, "caller_files": len(files), "tests": len(tests), "tests_changed": len(touched)},
        suggestion=("Run the tests listed; add a case for the branch that changed." if tests
                    else "Confirm the inversion is intended and add a test for the branch that changed."),
        tests=tests,
    )


def _untested_hub(ctx: Context, n: Node) -> Finding | None:
    ix, sid = ctx.hix, n.id
    fan = ix.fan_in(sid)
    if fan < ctx.hub_min or ix.tests_reaching(sid, limit=12):
        return None
    # The test selection (calls, fixtures, heritage, imports, names) found nothing. Still a note, not a warning: a
    # test can run a function through links no static analysis sees (a CLI runner, dynamic dispatch, a plug-in), so
    # "no test found" is often wrong about a single function (eval/review/untested_truth.py measures it).
    files = ix.caller_files(sid)
    return Finding(
        rule="untested-hub-change", severity="info", confidence=0.4,
        title=f"`{qual_of(sid)}` has {fan} callers in {len(files)} files and no test that code-intel can find",
        message=(f"A change here reaches {fan} call sites, and code-intel's test selection (call paths, fixtures, "
                 "class heritage, imports, test names) finds no test for it. A test can still run it in a way no "
                 "static link shows: a CLI runner, dynamic dispatch, a plug-in."),
        path=n.file_path, line=ctx.anchor_head(n), side="RIGHT", symbol=sid,
        evidence=_caller_evidence(ctx, sid, quote=False),
        facts={"callers": fan, "caller_files": len(files), "hub_threshold": ctx.hub_min},
        suggestion=f"Check that a test exercises `{n.name}`; if none does, add one that calls it directly.",
    )


def _caller_evidence(ctx: Context, sid: str, quote: bool, *, name_caller: bool = False) -> list[Evidence]:
    """The first 6 call sites of *sid* on the head side, with the calling line when *quote*."""
    out = []
    for e in ctx.hix.callers(sid)[:6]:
        path, line = ctx.hix.file_of(e.source_id), (e.metadata or {}).get("call_line")
        snippet = ctx.head.line(path, line).strip()[:160] if quote else ""
        caller = qual_of(e.source_id)
        note = f"`{caller}` calls it here" if name_caller else "caller"
        out.append(Evidence(path, line, note, snippet, "RIGHT", f"{_ev_fact(e)} from {caller}",
                            in_diff=name_caller and ctx.in_diff(path, line)))
    return out


# ---------------------------------------------------------------------------
# Check 6: new dead code
# ---------------------------------------------------------------------------


def _dead_candidates(ctx: Context) -> list[str]:
    """An existing symbol can only fire this rule if the diff touched a former caller."""
    targets = {
        edge.target_id
        for source in ctx.removed_ids | ctx.modified_ids
        for edge in ctx.bix.outgoing.get(source, [])
        if edge.type == EdgeType.CALLS and edge.target_id in ctx.hix.symbols
    }
    return sorted(ctx.added_ids | targets)


def check_new_dead_code(ctx: Context) -> list[Finding]:
    ix, bix = ctx.hix, ctx.bix
    out: list[Finding] = []
    renamed_or_moved = set(ctx.renamed.values()) | set(ctx.moved.values())
    dead_classes = {sid for sid in ctx.added_ids - renamed_or_moved if (c := ix.symbols.get(sid)) is not None
                    and c.kind == NodeKind.CLASS and (c.metadata or {}).get("dead_status") == "dead" and not ix.is_test(c)}
    members: dict[str, int] = defaultdict(int)
    for sid in _dead_candidates(ctx):
        n = ix.symbols[sid]
        if ix.is_test(n) or n.kind not in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS):
            continue
        meta = n.metadata or {}
        status = meta.get("dead_status")
        is_new = sid in ctx.added_ids and sid not in renamed_or_moved
        was = (bix.symbols.get(sid).metadata or {}).get("dead_status") if sid in bix.symbols else None
        lost = [e for e in bix.callers(sid) if e.source_id in ctx.removed_ids or e.source_id in ctx.modified_ids]
        newly_dead = status == "dead" and sid in bix.symbols and was != "dead" and bool(lost)
        callers = ix.fan_in(sid)
        if is_new and status == "dead":
            conf, sev = 0.9, "warning"
            why = "is new and has callers but none are reachable" if callers else "is new and has no callers"
        elif newly_dead:
            conf, sev = 0.85, "warning"
            why = "still has callers but none are reachable" if callers else "lost its last caller in this change"
        elif is_new and status == "suspected":
            conf, sev, why = 0.5, "info", f"is new and only suspected live ({meta.get('dead_reason', '')})"
        elif is_new and not ix.incoming.get(sid) and str(meta.get("alive_reason", "")).startswith("alive_public_api") \
                and not n.name.startswith("_") and n.kind != NodeKind.METHOD:
            conf, sev, why = 0.6, "warning", "is new public API with no caller and no test in this repository"
        else:
            continue
        if n.kind == NodeKind.METHOD and sid not in ctx.added_ids and not newly_dead:
            continue
        if (cid := class_id_of(n)) is not None and cid in dead_classes and is_new:
            members[cid] += 1
            continue  # its new class is dead too: that finding carries it
        ev = _caller_evidence(ctx, sid, quote=True, name_caller=True) if status == "dead" and callers else []
        if newly_dead:
            ev.extend(Evidence(bix.file_of(e.source_id), (e.metadata or {}).get("call_line"), "former caller", "", "LEFT",
                               f"base {_ev_fact(e)} from {qual_of(e.source_id)}") for e in lost[:6])
        if status == "dead" and (callers or meta.get("dead_detail") == "orphaned_chain"):
            suggestion = "Make the calling code reachable, or remove the references along with this code."
        elif newly_dead:
            suggestion = "Delete it too, or keep it on purpose (and say why)."
        else:
            suggestion = "Call it from where it is needed, or delete it."
        out.append(Finding(
            rule="new-dead-code", severity=sev, confidence=conf,
            title=f"`{qual_of(sid)}` {why}",
            message=f"Nothing in the graph reaches `{qual_of(sid)}` ({meta.get('dead_reason') or status or 'no callers'}).",
            path=n.file_path, line=n.start_line, side="RIGHT", symbol=sid, evidence=ev,
            facts={"callers": callers, "dead_status": status, "dead_reason": meta.get("dead_reason")},
            suggestion=suggestion,
        ))
    for f in out:
        if members.get(f.symbol or ""):
            f.facts["members"] = members[f.symbol or ""]
            f.message += f" Its {members[f.symbol or '']} new member(s) are unreached with it."
    return out


ALL_CHECKS = (check_call_bindings, check_go_calls, check_async_contracts, check_removed_references, check_removed_overrides, check_public_api,
              check_override_drift, check_hub_changes, check_new_dead_code)


def run_checks(ctx: Context, checks: Iterable = ALL_CHECKS) -> list[Finding]:
    out: list[Finding] = []
    for check in checks:
        out.extend(check(ctx))
    return out
