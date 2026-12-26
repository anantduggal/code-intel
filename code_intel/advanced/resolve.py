"""Turn what a person or an agent types into graph node ids.

Accepted forms, tried in order:

- a full node id, ``path:name:Kind`` (``shop/cart.py:Cart.total:Method``);
- ``path:name`` (``shop/cart.py:checkout``) or ``path::name``;
- a file path (``shop/cart.py``), which names the File node;
- a qualified name, ``Class.method`` (``Cart.total``), or a Rust path (``Cart::total``, ``cart::Cart::total``);
- a bare name (``checkout``), exact first, then case-insensitive.

A name can match several symbols. The candidates are ranked: production code before tests, functions and methods
before classes and other kinds, shorter paths first. Callers decide what to do with more than one.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from code_intel.constants import NodeKind
from code_intel.db import LINKS, ONLY_A_NAME, GraphStore, among, in_any_letters
from code_intel.graph import places_of
from code_intel.models import is_nested_def, is_unnamed

#: Kinds a person means when they type a symbol name (not processes, communities, folders or flags).
SYMBOL_KINDS: tuple[str, ...] = (
    NodeKind.FUNCTION.value,
    NodeKind.METHOD.value,
    NodeKind.CLASS.value,
    NodeKind.INTERFACE.value,
    NodeKind.COMPONENT.value,
    NodeKind.HOOK.value,
    NodeKind.ENDPOINT.value,
    NodeKind.CONSTANT.value,
    NodeKind.TYPE_ALIAS.value,
    NodeKind.ENUM.value,
    NodeKind.WORKFLOW.value,
    NodeKind.ACTIVITY.value,
    NodeKind.FILE.value,
)
_KIND_RANK = {k: i for i, k in enumerate(SYMBOL_KINDS)}
_KINDS = frozenset(k.value for k in NodeKind)
#: The node fields a NodeInfo is read from, in order.
_FIELDS = ("id", "name", "kind", "file_path", "start_line", "end_line", "is_test")
_NODE_COLUMNS = ", ".join(_FIELDS)
#: Most candidates kept for one name.
MAX_CANDIDATES = 8


@dataclass(frozen=True)
class NodeInfo:
    id: str
    name: str
    kind: str
    file_path: str
    start_line: int | None
    end_line: int | None
    is_test: bool

    @property
    def qualified(self) -> str:
        """``Class.method`` for a method, the plain name otherwise (taken from the id)."""
        return qualified_name(self.id, self.file_path, self.name)

    @property
    def location(self) -> str:
        return f"{self.file_path}:{self.start_line}" if self.start_line else self.file_path

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.qualified, "kind": self.kind, "file": self.file_path,
            "line": self.start_line, "end_line": self.end_line, "is_test": self.is_test,
        }


@dataclass
class Resolution:
    """What a query resolved to: ranked candidates (possibly none)."""

    query: str
    candidates: list[NodeInfo] = field(default_factory=list)
    total: int = 0  # matches before the cut at MAX_CANDIDATES
    how: str = ""  # "id", "path:name", "file", "qualified", "name", "name (case-insensitive)", "nearest: ..."
    suggestions: list[str] = field(default_factory=list)  # near-miss ids when nothing matched

    @property
    def found(self) -> bool:
        return bool(self.candidates)

    @property
    def ambiguous(self) -> bool:
        return self.total > 1

    @property
    def best(self) -> NodeInfo | None:
        return self.candidates[0] if self.candidates else None


def qualified_name(node_id: str, file_path: str | None, name: str) -> str:
    """The middle part of a ``path:qualified:Kind`` id, or ``name`` when the id has another shape or does not hold it."""
    left, _, kind = node_id.rpartition(":")
    if kind in _KINDS and file_path and left.startswith(file_path + ":") and not is_unnamed(node_id, name):
        return left[len(file_path) + 1 :] or name
    return name


def _line(value: Any) -> int | None:
    """A line number (None, or NaN from a pandas load, mean no line)."""
    return int(value) if isinstance(value, (int, float)) and not math.isnan(value) else None


def _row_to_info(row: Sequence[Any]) -> NodeInfo:
    start, end = row[4], row[5]
    return NodeInfo(
        id=row[0],
        name=row[1] or "",
        kind=row[2] or "",
        file_path=row[3] or "",
        start_line=_line(start),
        end_line=_line(end),
        is_test=bool(row[6]),
    )


def node_infos(adapter: GraphStore, ids: list[str]) -> dict[str, NodeInfo]:
    """Node rows for ``ids`` in one query."""
    if not ids:
        return {}
    rows = adapter.query(f"SELECT {_NODE_COLUMNS} FROM CodeNode WHERE id {among('ids')}", {"ids": list(ids)})
    return {r[0]: _row_to_info(r) for r in rows}


def matching_nodes(adapter: GraphStore, source: str, params: dict[str, Any], alias: str) -> list[NodeInfo]:
    """The symbols that a query calls ``alias``, as NodeInfo; ``source`` is the query from its FROM on."""
    columns = ", ".join(f"{alias}.{f}" for f in _FIELDS)
    return [_row_to_info(r) for r in adapter.query(f"SELECT {columns} {source}", params)]


def _rank(info: NodeInfo) -> tuple[Any, ...]:
    kind = _KIND_RANK.get(info.kind, len(_KIND_RANK))
    if is_nested_def(info.id, info.kind):  # after methods and after its own kind at module level (Class ranks 2)
        kind = max(kind, _KIND_RANK[NodeKind.METHOD.value]) + 0.5
    return (info.is_test, kind, len(info.file_path), info.file_path, info.start_line or 0)


def _ranked(query: str, rows: list[tuple[Any, ...]], how: str) -> Resolution:
    infos = sorted({r[0]: _row_to_info(r) for r in rows}.values(), key=_rank)
    return Resolution(query=query, candidates=infos[:MAX_CANDIDATES], total=len(infos), how=how)


_NEAREST = "nearest"


def _match(adapter: GraphStore, where: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
    return adapter.query(
        f"SELECT {_NODE_COLUMNS} FROM CodeNode a WHERE ({where}) AND kind {among('kinds')}",
        {**params, "kinds": list(SYMBOL_KINDS)},
    )


def _match_without_names(adapter: GraphStore, where: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
    return _match(adapter, f"({where}) AND NOT {ONLY_A_NAME}", params)


def resolve(adapter: GraphStore, query: str) -> Resolution:
    """Resolve ``query`` to ranked graph nodes (see the module docstring for the accepted forms). The constants that are only a name for what they
    hold, ``const Bar = lazy(..)``, are looked for where nothing else is found, or only the nearest."""
    found = _resolve(adapter, query, partial(_match_without_names, adapter))
    if found.candidates and not found.how.startswith(_NEAREST):
        return found
    named = _resolve(adapter, query, partial(_match, adapter))
    return named if named.candidates and not named.how.startswith(_NEAREST) else found


def _resolve(adapter: GraphStore, query: str, match: Callable[[str, dict[str, Any]], list[tuple[Any, ...]]]) -> Resolution:
    q = query.strip()
    if not q:
        return Resolution(query=query)

    rows = adapter.query(f"SELECT {_NODE_COLUMNS} FROM CodeNode WHERE id = :id", {"id": q})
    if rows:
        return _ranked(query, rows, "id")

    # path:name or path::name (a path has a slash or an extension; a Kind suffix would have matched as an id)
    if ":" in q:
        path, _, name = q.replace("::", ":").rpartition(":")
        if path and name and ("/" in path or "." in path.rsplit("/", 1)[-1]):
            path = path.rstrip(":")
            rows = match(
                "(file_path = :path OR ends_with(file_path, :slash_path)) AND (name = :name OR instr(id, :qual) > 0)",
                {"path": path, "slash_path": "/" + path, "name": name, "qual": f":{name}:"},
            )
            if rows:
                return _ranked(query, rows, "path:name")

    # a file path
    if "/" in q or "." in q.rsplit("/", 1)[-1]:
        rows = adapter.query(
            f"SELECT {_NODE_COLUMNS} FROM CodeNode WHERE kind = 'File' AND (file_path = :path OR ends_with(file_path, :slash))",
            {"path": q.rstrip("/"), "slash": "/" + q.rstrip("/")},
        )
        if rows:
            return _ranked(query, rows, "file")

    # A Rust path: ids nest with dots in every language (`src/db.rs:Db.get:Method`), so `Db::get` is `Db.get`.
    # Leading module segments are not in the id; drop them one at a time (`db::Db::get` -> `Db.get`).
    if "::" in q and "/" not in q:
        parts = [p for p in q.split("::") if p]
        for i in range(max(len(parts) - 1, 1)):
            rows = match("instr(id, :qual) > 0", {"qual": ":" + ".".join(parts[i:]) + ":"})
            if rows:
                return _ranked(query, rows, "qualified")

    # Class.method (or any dotted qualified name)
    if "." in q:
        rows = match("instr(id, :qual) > 0", {"qual": f":{q}:"})
        if rows:
            return _ranked(query, rows, "qualified")

    rows = match("name = :name", {"name": q})
    if rows:
        return _ranked(query, rows, "name")
    rows = match(in_any_letters("name", q), {"name": q.lower()})
    if rows:
        return _ranked(query, rows, "name (case-insensitive)")

    # Not found. A dotted name whose last part names exactly one method is that method (``Command.main`` when
    # only ``BaseCommand.main`` exists); anything else gets suggestions, never a guess.
    tail = q.rsplit(".", 1)[-1].rsplit(":", 1)[-1]
    if "." in q and tail:
        rows = match("name = :name AND kind = 'Method'", {"name": tail})
        if len(rows) == 1:
            res = _ranked(query, rows, f"{_NEAREST}: the only method named {tail}")
            return res
        if rows:
            return Resolution(query=query, suggestions=sorted({r[0] for r in rows})[:5])
    if len(tail) >= 3:
        rows = match("instr(lower(name), :part) > 0", {"part": tail.lower()})
        return Resolution(query=query, suggestions=[c.id for c in _ranked(query, rows, "").candidates[:5]])
    return Resolution(query=query)


def members(adapter: GraphStore, node: NodeInfo) -> list[str]:
    """What a class or file stands for in a path: a class's methods; a file's symbols and their methods."""
    if node.kind not in (NodeKind.CLASS.value, NodeKind.INTERFACE.value, NodeKind.FILE.value):
        return []
    out: list[str] = []
    frontier = [node.id]
    for _ in range(2 if node.kind == NodeKind.FILE.value else 1):
        rows = adapter.query(
            f"SELECT b.id, b.kind FROM {LINKS} WHERE a.id {among('ids')} AND r.type = 'DEFINES'",
            {"ids": frontier},
        )
        out.extend(r[0] for r in rows)
        frontier = [r[0] for r in rows if r[1] in (NodeKind.CLASS.value, NodeKind.INTERFACE.value)]
        if not frontier:
            break
    return out


def edge_line(metadata: str | Mapping[str, Any] | None) -> int | None:
    """The line of the first call that a link stands for, if any."""
    places = places_of(json.loads(metadata) if isinstance(metadata, str) else metadata)
    return places[0][0] if places else None


def describe_candidates(res: Resolution, limit: int = 5) -> str:
    """One line per candidate, for an ambiguity or a not-found note."""
    return "\n".join(f"- `{c.id}` ({c.kind}, {c.location})" for c in res.candidates[:limit])


def not_found_text(label: str, res: Resolution) -> str:
    """What to say when ``res`` matched nothing: the accepted forms, and near misses when there are any."""
    text = f"No symbol matches {label} `{res.query}`."
    if res.suggestions:
        return text + " Did you mean: " + ", ".join(f"`{s}`" for s in res.suggestions) + "?"
    return text + " Try a name, `Class.method`, `path:name`, a file path or a node id (search finds candidates)."


def resolution_note(label: str, res: Resolution) -> str:
    """A one-line caveat when a query matched several symbols or only a near one; empty otherwise."""
    if not res.found:
        return ""
    if res.how.startswith("nearest"):
        return f"{label} `{res.query}` not found; using `{res.best.qualified}` ({res.how[len('nearest: '):]})."
    if res.ambiguous:
        more = f", first {len(res.candidates)} used" if res.total > len(res.candidates) else ""
        return f"{label} `{res.query}` matched {res.total} symbols{more}; pass an id to pick one."
    return ""
