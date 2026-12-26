"""Resolve what a person types for a symbol into graph node ids.

Accepted forms, tried in order:

- a full node id: ``code_intel/graph.py:KnowledgeGraph.add_node:Method``
- ``file:line``: the innermost Function / Method / Class whose lines contain ``line`` (the file may be a path suffix)
- a file path: ``code_intel/graph.py`` (or a unique suffix such as ``graph.py``)
- a dotted name: ``KnowledgeGraph.add_node``, ``module.func`` or ``pkg.module.Class.method`` (matched against the
  qualified name; the leading package may be left out). Rust paths work the same way, typed with ``::`` or dots:
  ``Db::get`` and ``Db.get`` both find ``mini_redis::db::Db::get``, a method of a trait is found by the type, and what a
  module gives out by `pub use` by that name (`by_path`)
- a bare name: ``add_node``; case-insensitive if nothing matches exactly
- a name in a file: ``graph.py:add_node``, ``code_intel/graph.py:KnowledgeGraph.add_node``
- where no definition has the name, a field: ``Cart.total``, ``cart.py:Cart.total`` or ``total``

When a name matches several definitions, the best one wins if it is clearly best (the only non-test definition
of the highest kind, classes and functions before methods); otherwise the caller gets the candidates.
Graph-only: it needs no search index, so it works on any built graph.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from code_intel.constants import ASIDE_EDGES, DEFINITION_KINDS, RUNS, SCOPE_KINDS
from code_intel.db import LINKS, ONLY_A_NAME, among, in_any_letters
from code_intel.dispatch import StoredFits, groups_through
from code_intel.mcp.resolve import (
    also_fields,
    are_versions,
    by_path,
    elsewhere,
    fields_beside,
    fields_meant,
    in_file,
    only_names,
    with_versions,
)
from code_intel.models import is_nested_def

_KIND_RANK = {"Method": 1, "Constant": 2, "File": 3}  # any other definition: 0
_NUMBERED = re.compile(r"#\d+$")  # one of several symbols of a name
_FILE_LINE = re.compile(r"^(?P<file>.+?):(?P<line>\d+)$")


@dataclass
class Resolution:
    node_id: str | None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    how: str = ""  # id | file:line | file | qualified | name | name-ci | in-file | field
    message: str = ""
    beside: list[str] = field(default_factory=list)  # the fields with the name of the method that is meant: `Price.rate`


def _rows_to_dicts(rows: list[list[Any]]) -> list[dict[str, Any]]:
    return [
        {"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3], "start_line": r[4], "end_line": r[5],
         "is_test": bool(r[6]), "qualified_name": r[7] or ""}
        for r in rows
    ]


_NODES = "SELECT id, name, kind, file_path, start_line, end_line, is_test, qualified_name FROM CodeNode a WHERE "
_DEFINITIONS = f"{_NODES}kind {among('kinds')} AND "
#: Those that can have a qualified name with a given end. A symbol is found by its name in an index, by the end of a longer text never.
_NAMED = f"{_DEFINITIONS}name {among('own')} AND "


def _file_paths_matching(adapter: Any, path: str) -> list[str]:
    path = path.lstrip("./") if path.startswith("./") else path
    rows = adapter.query("SELECT file_path FROM CodeNode WHERE kind = 'File' AND file_path = :p", {"p": path})
    if rows:
        return [rows[0][0]]
    rows = adapter.query(
        "SELECT file_path FROM CodeNode WHERE kind = 'File' AND ends_with(file_path, :s) ORDER BY file_path",
        {"s": "/" + path},
    )
    return [r[0] for r in rows]


def _innermost_at(adapter: Any, file_path: str, line: int) -> dict[str, Any] | None:
    rows = adapter.query(
        _DEFINITIONS + "file_path = :f AND start_line <= :l AND end_line >= :l",
        {"f": file_path, "l": line, "kinds": sorted(SCOPE_KINDS)},
    )
    syms = _rows_to_dicts(rows)
    if not syms:
        return None
    return min(syms, key=lambda s: ((s["end_line"] or s["start_line"]) - s["start_line"], -s["start_line"], s["id"]))


def caller_counts(adapter: Any, ids: list[str], types: tuple[str, ...] = RUNS) -> dict[str, int]:
    """How many run each of ``ids``, or use it by a link of ``types``: a caller of an interface's method may run each method that
    fits it, and counts once."""
    if not ids:
        return {}
    rows = adapter.query(
        f"SELECT b.id, count(DISTINCT a.id) FROM {LINKS} WHERE b.id {among('ids')} AND r.type {among('types')} GROUP BY b.id",
        {"ids": ids, "types": list(types)},
    )
    counts = {r[0]: r[1] for r in rows}
    group, run, _asks, _sure = groups_through(ids, StoredFits(adapter))
    if run:
        of: dict[str, list[str]] = {}  # method -> each G through which it may run
        for g, methods in run.items():
            for x in methods:
                of.setdefault(x, []).append(g)
        own: dict[str, set[str]] = {x: set() for x in of}
        through: dict[str, set[str]] = {g: set() for g in run}
        for target, caller in adapter.query(
            f"SELECT b.id, a.id FROM {LINKS} WHERE b.id {among('ids')} AND r.type {among('types')}",
            {"ids": sorted({*group, *of}), "types": list(types)},
        ):
            if target in group:
                through[group[target]].add(caller)
            if target in own:
                own[target].add(caller)
        for x, (first, *others) in of.items():
            more = {c for callers in (own[x], *(through[g] for g in others)) for c in callers if c not in through[first]}
            if n := len(through[first]) + len(more):
                counts[x] = n
    return counts


def _own_names(end: str) -> list[str]:
    """What a symbol can be called whose qualified name has this end: a qualified name ends in the symbol's own, and after that at most in the
    ``!`` of a macro and the parameters of a Java method. One with a number at its end (``till::pay#2``) can be of a function without a name,
    ``app.get#1``, which is called by its text: ``app.get('/orders')``."""
    ends = {end, re.sub(r"!?(?:\([^()]*\))?$", "", end)}  # C++ has a name with brackets: ``operator()``
    return sorted(ends | {end[sign.end() :] for end in ends for sign in re.finditer(r"[.:]+", end)})


def find_by_name(adapter: Any, name: str) -> tuple[list[dict[str, Any]], str]:
    """Every definition named ``name`` (exact, then dotted-qualified, then case-insensitive), in Rust in each of its versions. Returns
    (matches, how).

    All of them: which one is best, and whether it is clearly best, can only be said of the whole list. The constants that are only a name for what
    they hold, ``const Bar = lazy(..)``, are looked for where nothing else is found."""
    rows, how = _find_by_name(adapter, name, names=False)
    if not rows:
        rows, how = _find_by_name(adapter, name, names=True)
    found = {row["id"] for row in rows}
    return rows + _with_ids(adapter, [i for i in with_versions(name, sorted(found), adapter) if i not in found]), how


def _find_by_name(adapter: Any, name: str, *, names: bool) -> tuple[list[dict[str, Any]], str]:
    """*names*: with the constants that are only a name."""
    kinds, but = sorted(DEFINITION_KINDS), "" if names else f"NOT {ONLY_A_NAME} AND "

    def without(ids: list[str]) -> list[str]:
        return ids if names else [i for i in ids if i not in only_names(ids, adapter)]

    if "::" in name and not name.endswith(":") and (ids := without(by_path(name, adapter))):
        return _with_ids(adapter, ids), "qualified"
    if "." in name and not name.endswith("."):
        # Class.method or module.func: match the tail of the qualified name ("module.path:Class.method").
        own, those = _own_names(name), (_DEFINITIONS if _NUMBERED.search(name) else _NAMED) + but
        rows = adapter.query(
            those + "(ends_with(qualified_name, :colon) OR ends_with(qualified_name, :dot) OR qualified_name = :q "
            "OR ends_with(qualified_name, :path))",
            # :path: the Rust form (`Db.get` -> `..::Db::get`); Python qualified names never contain `::`
            {"kinds": kinds, "own": own, "colon": ":" + name, "dot": "." + name, "q": name, "path": "::" + name.replace(".", "::")},
        )
        # Dots all the way: the graph stores "pkg.mod:Class.method", but people type "pkg.mod.Class.method", and
        # nothing in the text says where the module ends. Try each split, rightmost first: "pkg.mod:func" is the
        # first split tried (the common case), "pkg.mod:Class.method" the next. Matching ".<split>" as a suffix too
        # lets the leading package be left out ("click.core.Context.invoke" for "src.click.core:Context.invoke").
        # At most one query per dot, and the first split that matches wins.
        parts = name.split(".")
        for i in range(len(parts) - 1, 0, -1):
            if rows:
                break
            split = ".".join(parts[:i]) + ":" + ".".join(parts[i:])
            rows = adapter.query(
                those + "(qualified_name = :q OR ends_with(qualified_name, :dq))",
                {"kinds": kinds, "own": own, "q": split, "dq": "." + split},
            )
        if rows:
            return _rows_to_dicts(rows), "qualified"
    rows = adapter.query(
        _DEFINITIONS + but + "name = :q",
        {"kinds": kinds, "q": name},
    )
    if rows:
        return _rows_to_dicts(rows), "name"
    rows = adapter.query(
        _DEFINITIONS + but + in_any_letters("q", name),
        {"kinds": kinds, "q": name.lower()},
    )
    if not rows and (ids := without(in_file(name, adapter))):
        return _with_ids(adapter, ids), "in-file"
    if not rows and (ids := without(by_path(name, adapter))):  # typed with dots
        return _with_ids(adapter, ids), "qualified"
    return _rows_to_dicts(rows), "name-ci"


def _with_ids(adapter: Any, ids: list[str]) -> list[dict[str, Any]]:
    return _rows_to_dicts(adapter.query(f"{_NODES}id {among('ids')}", {"ids": ids}))


def _kind_rank(c: dict[str, Any]) -> float:
    """Class/function (or another kind of type or function), method, nested def (``outer.inner``), constant, file."""
    if is_nested_def(c.get("id") or "", c["kind"]):
        return _KIND_RANK["Method"] + 0.5
    return _KIND_RANK.get(c["kind"], 0)


def rank_candidates(adapter: Any, cands: list[dict[str, Any]], callers: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """Best first: non-test, then kind (class/function, method, constant), then most callers, then path, line and id.
    *callers*: what :func:`caller_counts` says of them, when the caller knows it already."""
    counts = caller_counts(adapter, [c["id"] for c in cands]) if callers is None else callers
    for c in cands:
        c["callers"] = counts.get(c["id"], 0)
    return sorted(
        cands,
        key=lambda c: (c["is_test"], _kind_rank(c), -c["callers"], c["file_path"], c["start_line"] or 0, c["id"]),
    )


def resolve(adapter: Any, arg: str, pick: int | None = None) -> Resolution:
    """Resolve ``arg`` to one node id, or return the candidates when it is ambiguous.

    ``pick`` (1-based) chooses among ranked candidates explicitly.
    """
    q = arg.strip().strip("`")
    if not q:
        return Resolution(None, message="Give a symbol name, Class.method, file:line, a file path or a node id.")
    if adapter.find_node(q) is not None:
        return Resolution(q, how="id")

    m = _FILE_LINE.match(q)
    if m and not q.endswith(":Function") and not q.endswith(":Method"):
        paths = _file_paths_matching(adapter, m.group("file"))
        if len(paths) == 1:
            sym = _innermost_at(adapter, paths[0], int(m.group("line")))
            if sym is None:
                return Resolution(None, message=f"No definition contains {paths[0]}:{m.group('line')}.")
            return Resolution(sym["id"], [sym], how="file:line")
        if len(paths) > 1:
            return Resolution(
                None, [{"id": f"{p}:{p.rsplit('/', 1)[-1]}:File", "name": p, "kind": "File", "file_path": p,
                        "start_line": None, "is_test": False} for p in paths],
                message=f"`{m.group('file')}` matches {len(paths)} files; give more of the path.",
            )

    if "/" in q or (re.search(r"\.[A-Za-z]{1,5}$", q) and not re.search(r"\.[A-Za-z_]\w*\.[A-Za-z_]", q)):
        paths = _file_paths_matching(adapter, q)
        if len(paths) == 1:
            rows = adapter.query("SELECT id FROM CodeNode WHERE kind = 'File' AND file_path = :p", {"p": paths[0]})
            if rows:
                return Resolution(rows[0][0], how="file")
        elif len(paths) > 1:
            return Resolution(
                None, [{"id": None, "name": p, "kind": "File", "file_path": p, "start_line": None, "is_test": False}
                       for p in paths],
                message=f"`{q}` matches {len(paths)} files; give more of the path.",
            )

    cands, how = find_by_name(adapter, q)
    if cands and not only_names([c["id"] for c in cands], adapter):
        beside = also_fields(q, adapter)
    else:
        fields, beside = fields_meant(q, adapter)
        cands, how = (_with_ids(adapter, fields), "field") if fields else (cands, how)
    if not cands:
        unknown = f"No symbol named `{q}` in the graph. Try `code-intel where {q}` or a search."
        return Resolution(None, message=elsewhere(q, adapter) or unknown)
    ranked = rank_candidates(adapter, cands, caller_counts(adapter, [c["id"] for c in cands], ASIDE_EDGES) if how == "field" else None)
    best = ranked[0]
    versions = [each for each in ranked if each is best or are_versions((best["id"], each["id"]))]
    others = [each for each in ranked if each not in versions]
    clear = bool(others) and not best["is_test"] and (others[0]["is_test"] or _kind_rank(best) < _kind_rank(others[0]))
    if clear:
        ranked = versions + others  # the versions are told, or listed: `--pick` counts in the same order
    if pick is not None:
        if 1 <= pick <= len(ranked):
            return Resolution(ranked[pick - 1]["id"], ranked, how=how, message=beside)
        return Resolution(None, ranked, how=how, message=f"--pick {pick} is out of range (1-{len(ranked)}).")
    if len(ranked) == 1:
        return Resolution(best["id"], ranked, how=how, message=beside, beside=fields_beside(q, adapter) if how != "field" else [])
    if clear and len(versions) == 1:
        return Resolution(best["id"], ranked, how=how, message=beside)
    left = versions if clear else ranked
    return Resolution(
        None, left, how=how,
        message=f"`{q}` names {len(left)} symbols. Re-run with one of the ids below, or --pick N.",
    )
