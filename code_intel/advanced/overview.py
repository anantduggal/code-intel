"""overview: the shape of a folder, a file or a community, read from the graph alone (no model, no network).

An agent dropped into an unfamiliar part of a codebase first needs its shape: how big it is, where other code comes
into it, which of its symbols do the work, what it leans on, and what leans on it. The core tools answer for one
symbol at a time; this answers for a whole area in one call. Every line is counted from the graph's edges:

- Entry points: its symbols that code outside it uses, by how many outside files use them; then symbols with no
  caller in the graph that call the most (what a runtime, a framework or a CLI calls).
- Most called: its symbols with the most callers. Test code counts only as a caller of test code, so a well-tested
  function does not outrank a busy one.
- Hubs: its symbols called by many and calling many (callers x callees): where a change spreads both ways.
- Depends on / Used by: the folders outside it that its code uses, and that use it, by edge count. Tests that use
  it are counted apart, or every tested area would list the test folder first.
- External: the packages it imports, by the number of its files that import them.
- Layout and communities: where its symbols are, and the graph's clusters they belong to.

The scope is a condition on the node in each query, never a list of ids: on django, ``s.id IN $ids`` for the
12,808 symbols under ``django/`` takes 1.3 s a query, a path prefix 36 ms.
"""

from __future__ import annotations

import difflib
import json
import os
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.resolve import SYMBOL_KINDS, NodeInfo, matching_nodes
from code_intel.advanced.tests_for import is_test_file
from code_intel.advanced.trace import TRACE_EDGE_TYPES
from code_intel.constants import EdgeType, NodeKind

if TYPE_CHECKING:
    from code_intel.db import KuzuAdapter

#: Most items listed in each section of the answer (``--json`` gives up to ``_JSON_LIMIT``).
DEFAULT_LIMIT = 6
_JSON_LIMIT = 25
_CALLS = EdgeType.CALLS.value
_MEMBER_OF = EdgeType.MEMBER_OF.value
_EXTERNAL = NodeKind.EXTERNAL_MODULE.value
_FILE = NodeKind.FILE.value
_CALLABLE = (NodeKind.FUNCTION.value, NodeKind.METHOD.value)
#: What a scope is made of: its symbols, and its files (a file is what imports a package).
_SCOPE_KINDS = [*SYMBOL_KINDS, _FILE]
_FAR = "o.id, o.name, o.kind, o.file_path, o.is_test"


@dataclass(frozen=True)
class Scope:
    """What an overview covers, as a Cypher condition on the scope's node ``s``.

    A community adds a pattern (``joins``): its members are the nodes with a MEMBER_OF edge to it.
    """

    kind: str  # "repo", "folder", "file" or "community"
    label: str
    where: str
    params: dict[str, Any] = field(default_factory=dict)
    joins: str = ""
    note: str = ""  # how the target was read, when that is not obvious

    def match(self, pattern: str = "(s:CodeNode)") -> str:
        """A MATCH clause for ``pattern`` (which binds ``s``), restricted to the scope."""
        joins = f", {self.joins}" if self.joins else ""
        return f"MATCH {pattern}{joins} WHERE ({self.where}) AND s.kind IN $scope_kinds"

    def place(self, path: str) -> str:
        """The place a file outside the scope is counted under: its folder (its file, next to a file)."""
        return path if self.kind == "file" else (os.path.dirname(path) or ".")

    def part(self, path: str) -> str:
        """The part of the scope a file is in, for the layout: the top folder or file under a folder, a file's
        folder in a community. A file has no parts."""
        if self.kind == "community":
            return os.path.dirname(path) or "."
        rest = path[len(self.params.get("prefix", "")) :]
        top, slash, _ = rest.partition("/")
        return top + slash


@dataclass(frozen=True)
class Ranked:
    """A symbol in the answer, with the count that put it there."""

    node: NodeInfo
    why: str

    def as_dict(self) -> dict[str, Any]:
        """The symbol's fields (see ``NodeInfo.as_dict``) and why it is listed."""
        return {**self.node.as_dict(), "why": self.why}


@dataclass(frozen=True)
class Place:
    """A folder, file, package or community, with how much the scope touches it."""

    name: str
    uses: int  # edges (symbols, for the layout and communities)
    files: int  # distinct files on the scope's side of those edges (or in that part of the scope)

    def as_dict(self) -> dict[str, Any]:
        """The place as JSON."""
        return {"name": self.name, "uses": self.uses, "files": self.files}


@dataclass
class OverviewResult:
    """An area's overview, or the reason there is none (``error``, with ``suggestions``)."""

    query: str
    scope: Scope | None = None
    files: int = 0
    kinds: dict[str, int] = field(default_factory=dict)
    entry_points: list[Ranked] = field(default_factory=list)
    most_called: list[Ranked] = field(default_factory=list)
    hubs: list[Ranked] = field(default_factory=list)
    depends_on: list[Place] = field(default_factory=list)
    used_by: list[Place] = field(default_factory=list)
    tested_by: Place | None = None
    external: list[Place] = field(default_factory=list)
    layout: list[Place] = field(default_factory=list)
    communities: list[Place] = field(default_factory=list)
    error: str = ""
    suggestions: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """The overview as JSON (the CLI's ``--json``)."""
        places = ("depends_on", "used_by", "external", "layout", "communities")
        return {
            "query": self.query,
            "scope": {"kind": self.scope.kind, "label": self.scope.label} if self.scope else None,
            "files": self.files,
            "kinds": self.kinds,
            **{k: [r.as_dict() for r in getattr(self, k)] for k in ("entry_points", "most_called", "hubs")},
            **{k: [p.as_dict() for p in getattr(self, k)] for k in places},
            "tested_by": self.tested_by.as_dict() if self.tested_by else None,
            "error": self.error,
            "suggestions": self.suggestions,
        }


class _Places:
    """Edge counts and distinct files per place."""

    def __init__(self) -> None:
        self.uses: Counter[str] = Counter()
        self.files: defaultdict[str, set[str]] = defaultdict(set)

    def add(self, place: str, file: str) -> None:
        self.uses[place] += 1
        self.files[place].add(file)

    def top(self, limit: int, *, by_files: bool = False) -> list[Place]:
        """The ``limit`` places with the most uses (or files), ties by name."""
        places = [Place(name, uses, len(self.files[name])) for name, uses in self.uses.items()]
        places.sort(key=lambda p: (-p.files, -p.uses, p.name) if by_files else (-p.uses, -p.files, p.name))
        return places[:limit]


def _is_test(is_test: Any, path: str) -> bool:
    # The graph marks test symbols; a test file's own node carries no mark, so its path decides.
    return bool(is_test) or is_test_file(path or "")


class _Tally:
    """What the edges into and out of the scope add up to, one pass over each."""

    def __init__(self, scope: Scope, nodes: dict[str, NodeInfo]) -> None:
        self.scope = scope
        self.nodes = nodes
        self.callers: defaultdict[str, set[str]] = defaultdict(set)
        self.callees: defaultdict[str, set[str]] = defaultdict(set)
        self.outside_files: defaultdict[str, set[str]] = defaultdict(set)
        self.depends_on, self.used_by, self.external = _Places(), _Places(), _Places()
        self.tests, self.communities = _Places(), _Places()

    def outgoing(self, sid: str, etype: str, oid: str, name: str, kind: str, path: str) -> None:
        """An edge from the scope's ``sid`` to ``oid``."""
        source = self.nodes[sid].file_path
        if etype == _MEMBER_OF:
            self.communities.add(name, source)
            return
        if etype == _CALLS:
            self.callees[sid].add(oid)
        if oid in self.nodes:
            return
        if kind == _EXTERNAL:
            self.external.add(name, source)
        elif not _is_test(False, path):
            self.depends_on.add(self.scope.place(path), source)

    def incoming(self, sid: str, etype: str, oid: str, path: str, is_test: bool) -> None:
        """An edge from ``oid`` (at ``path``) to the scope's ``sid``."""
        inside = oid in self.nodes
        if is_test and not inside:
            self.tests.add("tests", path)
        if etype == _CALLS and (not is_test or self.nodes[sid].is_test):
            self.callers[sid].add(oid)
        if not (inside or is_test):
            self.used_by.add(self.scope.place(path), path)
            self.outside_files[sid].add(path)


def overview(adapter: KuzuAdapter, target: str = "", *, limit: int = DEFAULT_LIMIT) -> OverviewResult:
    """The overview of ``target``: a folder or file path, a community (its id or name), or "" for the repository."""
    scope, suggestions = resolve_scope(adapter, target)
    if scope is None:
        return OverviewResult(query=target, error=f"no single folder, file or community matches '{target}'", suggestions=suggestions)
    params = {**scope.params, "scope_kinds": _SCOPE_KINDS}
    nodes = {n.id: n for n in matching_nodes(adapter, scope.match(), params, alias="s")}
    if not nodes:
        return OverviewResult(query=target, scope=scope, error=f"{scope.label} holds no code the graph knows")
    tally = _Tally(scope, nodes)
    _count_edges(adapter, scope, params, tally)
    return _result(target, scope, tally, limit)


def _count_edges(adapter: KuzuAdapter, scope: Scope, params: dict[str, Any], tally: _Tally) -> None:
    """One query each way: the edges out of the scope, then the edges into it (``s`` is the end in the scope)."""
    edge = {**params, "types": [*TRACE_EDGE_TYPES, _MEMBER_OF]}
    returns = f" AND r.type IN $types RETURN s.id, r.type, {_FAR}"
    for row in adapter.query(scope.match("(s:CodeNode)-[r:CodeRelation]->(o:CodeNode)") + returns, edge):
        sid, etype, oid, name, kind, path, _ = _filled(row)
        tally.outgoing(sid, etype, oid, name, kind, path)
    for row in adapter.query(scope.match("(o:CodeNode)-[r:CodeRelation]->(s:CodeNode)") + returns, edge):
        sid, etype, oid, _, _, path, is_test = _filled(row)
        tally.incoming(sid, etype, oid, path, _is_test(is_test, path))


def _filled(row: list[Any]) -> list[Any]:
    """An edge row with an empty string for each missing name, kind or path (Kuzu gives None)."""
    return [*row[:3], *(v or "" for v in row[3:6]), row[6]]


def _result(target: str, scope: Scope, tally: _Tally, limit: int) -> OverviewResult:
    nodes = list(tally.nodes.values())
    symbols = [n for n in nodes if n.kind != _FILE]
    listed = _listable(symbols)
    entry = _entry_points(listed, tally, limit)
    shown = {r.node.id for r in entry}
    most = _most_called(listed, tally, limit, shown)
    shown |= {r.node.id for r in most}
    tests = tally.tests.top(1)
    return OverviewResult(
        query=target,
        scope=scope,
        files=len({n.file_path for n in nodes}),
        kinds=dict(sorted(Counter(n.kind for n in symbols).items(), key=lambda kind: (-kind[1], kind[0]))),
        entry_points=entry,
        most_called=most,
        hubs=_hubs(listed, tally, limit, shown),
        depends_on=tally.depends_on.top(limit),
        used_by=tally.used_by.top(limit),
        tested_by=tests[0] if tests else None,
        external=tally.external.top(limit + 2, by_files=True),
        layout=_layout(scope, nodes, limit + 2),
        communities=[] if scope.kind == "community" else tally.communities.top(limit - 2),
    )


def _listable(symbols: list[NodeInfo]) -> list[NodeInfo]:
    """The symbols an answer may list: not test code, unless the scope is all tests."""
    code = [n for n in symbols if not n.is_test]
    return code or symbols


def _ranked(
    nodes: Iterable[NodeInfo], score: Callable[[NodeInfo], tuple[int, ...]], why: Callable[[NodeInfo], str], limit: int
) -> list[Ranked]:
    """The ``limit`` nodes with the highest score (ties by id, so the answer is stable)."""
    best = sorted((n for n in nodes if score(n)[0] > 0), key=lambda n: (tuple(-s for s in score(n)), n.id))
    return [Ranked(n, why(n)) for n in best[:limit]]


def _entry_points(symbols: list[NodeInfo], t: _Tally, limit: int) -> list[Ranked]:
    used = _ranked(
        symbols,
        lambda n: (len(t.outside_files[n.id]), len(t.callers[n.id])),
        lambda n: f"used from {_count(len(t.outside_files[n.id]), 'file')} outside",
        limit,
    )
    roots = _ranked(
        (n for n in symbols if n.kind in _CALLABLE and not t.callers[n.id] and not t.outside_files[n.id]),
        lambda n: (len(t.callees[n.id]),),
        lambda n: f"no caller in the graph; calls {len(t.callees[n.id])}",
        limit - len(used),
    )
    return used + roots


def _most_called(symbols: list[NodeInfo], t: _Tally, limit: int, shown: set[str]) -> list[Ranked]:
    return _ranked(
        (n for n in symbols if n.id not in shown and len(t.callers[n.id]) > 1),
        lambda n: (len(t.callers[n.id]),),
        lambda n: _count(len(t.callers[n.id]), "caller"),
        limit,
    )


def _hubs(symbols: list[NodeInfo], t: _Tally, limit: int, shown: set[str]) -> list[Ranked]:
    return _ranked(
        (n for n in symbols if n.id not in shown and len(t.callers[n.id]) > 1 and len(t.callees[n.id]) > 1),
        lambda n: (len(t.callers[n.id]) * len(t.callees[n.id]),),
        lambda n: f"called by {len(t.callers[n.id])}, calls {len(t.callees[n.id])}",
        limit,
    )


def _layout(scope: Scope, nodes: list[NodeInfo], limit: int) -> list[Place]:
    """Symbols and files per part of the scope (none for a single file)."""
    if scope.kind == "file":
        return []
    parts = _Places()
    for n in nodes:
        if n.kind != _FILE:
            parts.add(scope.part(n.file_path), n.file_path)
    return parts.top(limit)


def _count(n: int, noun: str) -> str:
    return f"{n} {noun if n == 1 else _plural(noun)}"


def _plural(noun: str) -> str:
    return noun + ("es" if noun.endswith(("s", "x", "ch", "sh")) else "s")


#: How a node kind reads in a sentence, where lower case is not enough.
_NOUNS = {NodeKind.TYPE_ALIAS.value: "type alias"}


# -- what the target names --------------------------------------------------------------------------------------


def resolve_scope(adapter: KuzuAdapter, target: str) -> tuple[Scope | None, list[str]]:
    """The scope ``target`` names, tried in order: the repository, a file, a folder, a community; or None and the
    nearest paths and community names."""
    path = target.strip().removeprefix("./").strip("/")
    if path in ("", "."):
        return Scope("repo", "the repository", "true"), []
    for find in (_file_scope, _folder_scope, _community_scope):
        scope = find(adapter, path)
        if scope is not None:
            return scope, []
    return None, _suggestions(adapter, path)


def _file_scope(adapter: KuzuAdapter, path: str) -> Scope | None:
    # An exact path, or a unique path that ends with it (``click/core.py`` for ``src/click/core.py``).
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.kind = 'File' AND (n.file_path = $path OR ends_with(n.file_path, $slash)) "
        "RETURN n.file_path ORDER BY size(n.file_path) LIMIT 2",
        {"path": path, "slash": "/" + path},
    )
    if not rows or (len(rows) > 1 and rows[0][0] != path):
        return None
    found = rows[0][0]
    note = "" if found == path else f"read as {found}"
    return Scope("file", found, "s.file_path = $path", {"path": found}, note=note)


def _folder_scope(adapter: KuzuAdapter, path: str) -> Scope | None:
    prefix = path + "/"
    rows = adapter.query("MATCH (n:CodeNode) WHERE n.file_path STARTS WITH $prefix RETURN n.id LIMIT 1", {"prefix": prefix})
    return Scope("folder", prefix, "s.file_path STARTS WITH $prefix", {"prefix": prefix}) if rows else None


def _community_scope(adapter: KuzuAdapter, name: str) -> Scope | None:
    # By id ("community:12:Community" or "community:12"), else by name, case-insensitive. Names repeat (the
    # graph labels a cluster by its folders), so the largest of a name is taken, and the note says so.
    rows = adapter.query(
        "MATCH (c:CodeNode) WHERE c.kind = 'Community' AND (c.id = $name OR c.id = $id OR lower(c.name) = $lower) "
        "RETURN c.id, c.name, c.metadata",
        {"name": name, "id": f"{name}:Community", "lower": name.lower()},
    )
    if not rows:
        return None
    rows.sort(key=lambda r: (-_members(r[2]), r[0]))
    cid, label = rows[0][0], rows[0][1]
    note = f"the largest of {len(rows)} communities named '{label}'" if len(rows) > 1 else ""
    joins = "(s)-[m:CodeRelation]->(c:CodeNode)"
    return Scope("community", f"community '{label}' ({cid})", "m.type = 'MEMBER_OF' AND c.id = $cid", {"cid": cid}, joins=joins, note=note)


def _members(metadata: Any) -> int:
    try:
        return int(json.loads(metadata or "{}").get("member_count", 0))
    except (ValueError, TypeError, AttributeError):
        return 0


def _suggestions(adapter: KuzuAdapter, path: str) -> list[str]:
    """Paths whose name holds or nearly spells the target's last part (``carts`` finds ``cart.py``), shortest
    first, and communities whose name holds it."""
    part = path.rsplit("/", 1)[-1].lower()
    if len(part) < 2:
        return []
    paths = sorted(
        (r[0] for r in adapter.query("MATCH (n:CodeNode) WHERE n.kind IN ['Folder', 'File'] RETURN n.file_path")), key=lambda p: (len(p), p)
    )
    stems: defaultdict[str, list[str]] = defaultdict(list)
    for p in paths:
        stems[os.path.splitext(os.path.basename(p))[0].lower()].append(p)
    near = [p for stem in difflib.get_close_matches(part, stems, n=5, cutoff=0.75) for p in stems[stem]]
    found = dict.fromkeys([*(p for p in paths if part in p.lower()), *near])
    names = adapter.query(
        "MATCH (c:CodeNode) WHERE c.kind = 'Community' AND lower(c.name) CONTAINS $part RETURN DISTINCT c.name ORDER BY c.name LIMIT 3",
        {"part": part},
    )
    return list(found)[:5] + [f"community '{r[0]}'" for r in names]


# -- the answer ---------------------------------------------------------------------------------------------------


def format_overview(result: OverviewResult, *, token_budget: int = DEFAULT_TOKEN_BUDGET) -> str:
    """The overview as text: a header, then whole sections while they fit in ``token_budget``."""
    if result.scope is None or result.error:
        hint = f"\nDid you mean: {', '.join(result.suggestions)}" if result.suggestions else ""
        return f"overview: {result.error}{hint}"
    budget = Budget(token_budget)
    budget.add(_header(result))
    cut = [title for title, block in _sections(result) if block and not budget.add(block)]
    if cut:
        budget.force(f"(cut to fit {token_budget} tokens: {', '.join(cut)}; --json or a larger budget gives all)")
    return budget.text()


def _header(r: OverviewResult) -> str:
    assert r.scope is not None
    kinds = ", ".join(_count(n, _NOUNS.get(k, k.lower())) for k, n in r.kinds.items())
    note = f"\n({r.scope.note})" if r.scope.note else ""
    return f"Overview of {r.scope.label}: {_count(r.files, 'file')}, {_count(sum(r.kinds.values()), 'symbol')} ({kinds}){note}"


def _sections(r: OverviewResult) -> list[tuple[str, str]]:
    places = [
        ("layout", "Layout", r.layout, "symbol"),
        ("depends on", "Depends on", r.depends_on, "use"),
        ("used by", "Used by", r.used_by + ([r.tested_by] if r.tested_by else []), "use"),
        ("external", "External", r.external, "file"),
        ("communities", "Communities", r.communities, "symbol"),
    ]
    ranked = [
        ("entry points", "Entry points (where other code comes in):", r.entry_points),
        ("most called", "Most called:", r.most_called),
        ("hubs", "Hubs (called by many, calling many):", r.hubs),
    ]
    return [
        *[(t, _ranked_block(head, rows)) for t, head, rows in ranked],
        *[(t, _place_line(head, rows, unit)) for t, head, rows, unit in places],
    ]


def _ranked_block(head: str, rows: list[Ranked]) -> str:
    return "\n".join([head, *(f"  {r.node.qualified}  {r.node.location}  {r.why}" for r in rows)]) if rows else ""


def _place_line(head: str, rows: list[Place], unit: str) -> str:
    """One line: ``Head: a (3 uses in 2 files); b (1 use)``; the external line counts files only."""
    if not rows:
        return ""
    if unit == "file":
        return f"{head}: " + ", ".join(f"{p.name} ({p.files})" for p in rows)
    return f"{head}: " + "; ".join(f"{p.name} ({_count(p.uses, unit)}{_in_files(p.files)})" for p in rows)


def _in_files(n: int) -> str:
    return f" in {n} files" if n > 1 else ""
