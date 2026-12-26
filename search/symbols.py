"""Symbol index: every graph node's identity, location and filter fields, plus exact-name lookup.

Built from the graph at index time and saved as ``symbols.json`` beside ``bm25_index.json``.  It serves:

- exact-name pinning in search (a query that *is* a symbol name returns that symbol first),
- pre-filtering by repo / kind / test-ness before ranking,
- ``path:line`` spans for result rows without a database round trip.

Unlike the BM25 documents, it covers every node kind, so a kind without a text representation is still findable by
its exact name.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, fields
from pathlib import Path

from code_intel.constants import IS_A_NAME, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.models import Node, is_listed, is_nested_def, is_unnamed

logger = logging.getLogger(__name__)

SYMBOLS_FILE = "symbols.json"
_FORMAT = 1

#: Kinds that are definitions an agent can ask for by name.  Communities, processes, folders and external modules
#: have generated or path-like names and are never pinned.
_PIN_PRIORITY: dict[str, int] = {
    NodeKind.CLASS.value: 0,
    NodeKind.INTERFACE.value: 0,
    NodeKind.ENUM.value: 0,
    NodeKind.TYPE_ALIAS.value: 0,
    NodeKind.COMPONENT.value: 0,
    NodeKind.HOOK.value: 0,
    NodeKind.FUNCTION.value: 0,
    NodeKind.METHOD.value: 1,
    NodeKind.ENDPOINT.value: 2,
    NodeKind.WORKFLOW.value: 2,
    NodeKind.ACTIVITY.value: 2,
    NodeKind.RAYSERVE_DEPLOYMENT.value: 2,
    NodeKind.CONSTANT.value: 3,
    NodeKind.FILE.value: 4,
}

#: Nodes that group code. Their ids hold a key, not their name, and their names may hold spaces ("shop (cancel)",
#: "GET /cart/"), so they are looked up by their exact name (:meth:`SymbolIndex.groups_named`), never pinned.
GROUP_KINDS = frozenset({NodeKind.COMMUNITY.value, NodeKind.PROCESS.value})


def pin_priority(node_id: str, kind: str, only_a_name: bool = False) -> float:
    """``_PIN_PRIORITY``, with a nested def (``outer.inner``) after methods: its bare name is in scope only inside its
    owner, so ``query`` should name ``Adapter.query`` before a tool function nested in ``register_tools``. A constant that is
    *only_a_name* comes after the others."""
    if is_nested_def(node_id, kind):
        return _PIN_PRIORITY[NodeKind.METHOD.value] + 0.5
    return _PIN_PRIORITY.get(kind, 9) + 0.5 * only_a_name

_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$")


def looks_like_test_path(file_path: str) -> bool:
    """A test file by its path alone: under a ``test``, ``tests`` or ``__tests__`` folder, named ``test_*``, or ending
    in ``_test.<ext>``, ``.test.<ext>`` or ``.spec.<ext>`` (an extension of lower-case letters only). Case-sensitive."""
    return bool(_TEST_PATH.search(file_path))


@dataclass(frozen=True)
class SymbolEntry:
    """One graph node as the index keeps it; saved as a row of its fields, in this order."""

    id: str
    name: str
    key: str  # "Class.method" for methods, the bare name otherwise (the middle part of the composite id)
    kind: str
    file_path: str
    start_line: int | None
    end_line: int | None
    repo: str
    is_test: bool
    only_a_name: bool = False  # a constant that is a name for what it holds: ``const Bar = lazy(() => import("./bar"))``


def _symbol_key(node: Node) -> str:
    if is_unnamed(node.id, node.name):
        return node.name  # ``app.get("/x")``: its id has the turn among such calls
    parts = node.id.rsplit(":", 2)
    return parts[1] if len(parts) == 3 else node.name


def _repo_of(node: Node) -> str:
    from code_intel.db import _derive_repo  # the same rule that fills the database's repo column

    meta = json.dumps(node.metadata) if node.metadata and "repo" in node.metadata else None  # the rule reads only that key
    return _derive_repo(node.id, node.kind.value, meta)


def normalize_name_query(query: str) -> str:
    """Strip what agents wrap names in: whitespace, backticks, quotes, a trailing call ``()``."""
    q = query.strip().strip("`'\"").strip()
    if q.endswith("()") and "(" not in q[:-2]:  # ``app.route("/x").get()`` is a name as it stands
        q = q[:-2]
    return q


class SymbolIndex:
    """Every node's entry by id, and the definitions (the kinds in ``_PIN_PRIORITY``) by name and by ``Class.method``
    key, both lower-cased, for `exact`."""

    def __init__(self, entries: Iterable[SymbolEntry]):
        self.entries: dict[str, SymbolEntry] = {e.id: e for e in entries}
        self._by_name: dict[str, list[str]] = {}
        self._groups: dict[str, list[str]] = {}
        for e in self.entries.values():
            if e.kind in GROUP_KINDS:
                self._groups.setdefault(e.name, []).append(e.id)
            if e.kind not in _PIN_PRIORITY:
                continue
            keys = {e.name.lower(), e.key.lower()}
            for k in keys:
                self._by_name.setdefault(k, []).append(e.id)

    # -- construction / persistence --
    @classmethod
    def from_graph(cls, graph: KnowledgeGraph) -> SymbolIndex:
        """One entry per graph node that `is_listed`. ``is_test`` is the node's own flag when it has one, else its path's
        (`looks_like_test_path`); ``repo`` follows the rule that fills the database's repo column."""
        entries = []
        for n in filter(is_listed, graph.iter_nodes()):
            is_test = n.is_test if n.is_test is not None else looks_like_test_path(n.file_path)
            entries.append(
                SymbolEntry(
                    id=n.id, name=n.name, key=_symbol_key(n), kind=n.kind.value, file_path=n.file_path,
                    start_line=n.start_line, end_line=n.end_line, repo=_repo_of(n), is_test=bool(is_test),
                    only_a_name=IS_A_NAME in (n.metadata or {}),
                )
            )
        return cls(entries)

    def save(self, path: str | Path) -> None:
        """Write ``path`` (replacing it) as JSON: the format version and one row per entry, its fields in order."""
        # SymbolEntry is flat. Preserve field order without recursive copies.
        from operator import attrgetter

        row = attrgetter(*(f.name for f in fields(SymbolEntry)))
        data = {"format": _FORMAT, "entries": [row(e) for e in self.entries.values()]}
        Path(path).write_text(json.dumps(data))
        logger.info("Saved symbol index (%d entries) to %s", len(self.entries), path)

    @classmethod
    def load(cls, path: str | Path) -> SymbolIndex:
        """Read what `save` wrote. ValueError when the file is not JSON or names another format version; content of
        another shape raises what reading it hits (AttributeError, KeyError, TypeError); a read error propagates."""
        data = json.loads(Path(path).read_text())
        if data.get("format") != _FORMAT:
            raise ValueError(f"unsupported symbol index format {data.get('format')!r} in {path}")
        return cls(SymbolEntry(*row) for row in data["entries"])

    # -- lookups --
    def __len__(self) -> int:
        return len(self.entries)

    def get(self, node_id: str) -> SymbolEntry | None:
        """The entry for ``node_id``, or None."""
        return self.entries.get(node_id)

    def exact(self, query: str) -> list[str]:
        """Ids of the definitions whose name, ``Class.method`` key or id equals the query, best first.

        Order: case-exact before case-insensitive, non-test before test, definitions (classes, functions, ...)
        before methods before constants before files, then shorter path, then id.
        """
        q = normalize_name_query(query)
        if not q or any(c.isspace() for c in q):
            return []
        if q in self.entries and self.entries[q].kind in _PIN_PRIORITY:
            return [q]
        ids = self._by_name.get(q.lower(), [])

        def rank(node_id: str) -> tuple:
            e = self.entries[node_id]
            case_exact = q in (e.name, e.key)
            return (not case_exact, e.is_test, pin_priority(e.id, e.kind, e.only_a_name), len(e.file_path), e.id)

        return sorted(ids, key=rank)

    def groups_named(self, name: str, kind: str | None = None) -> list[str]:
        """Ids of the communities and processes whose name is exactly ``name`` (of ``kind`` when given), by id."""
        return sorted(i for i in self._groups.get(name, ()) if kind is None or self.entries[i].kind == kind)

    def name_counts(self) -> dict[str, int]:
        """Lower-cased definition name -> number of definitions (for cheap "is this a symbol?" gates)."""
        counts: dict[str, int] = {}
        for e in self.entries.values():
            if e.kind in _PIN_PRIORITY and e.kind != NodeKind.FILE.value:
                counts[e.name.lower()] = counts.get(e.name.lower(), 0) + 1
        return counts


def load_symbol_index(index_dir: str | Path) -> SymbolIndex | None:
    """Load ``symbols.json``; fall back to deriving it from the graph for indexes built before it existed."""
    index_dir = Path(index_dir)
    path = index_dir / SYMBOLS_FILE
    try:
        if path.exists():
            return SymbolIndex.load(path)
        if (index_dir / "graph.db").exists():
            logger.info("symbols.json missing -- derived the symbol index from the graph (rebuild to persist it)")
            return SymbolIndex.from_graph(load_graph(index_dir))
    except Exception:
        logger.warning("Failed to load the symbol index from %s", index_dir, exc_info=True)
    return None
