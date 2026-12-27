"""Which fields of a class, a struct, an interface or an enum a diff changed, and which constants and variables of a file have another value
now; who sets and reads them, and the code that names them.

Where the graph has the field, its links say who sets it and who reads it. The search answers beside them, and alone for a field that the
graph has not (one that the diff removed, one of a language whose fields are no symbols): every other place where code has the field's
name. A name proves nothing, another class may have a field of that name. None of all these places is in a tier.

``TIMEOUT = BASE * 2`` has another value, too, when ``BASE`` has: who reads a constant that is made from a changed one is named through it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import Place
from code_intel.mcp.tools.impact import places_between
from code_intel.mcp.tools.users import users_of
from code_intel.models import Node
from code_intel.pr.diff import symbols_in_files
from code_intel.review.checks import qual_of
from code_intel.review.file_values import VALUE_KINDS, Value, file_values
from code_intel.review.linemap import Diff
from code_intel.review.removed_uses import _related
from code_intel.review.scratch import ScratchDir
from code_intel.review.snapshot import git
from code_intel.review.sources import WORKTREE, read_blob
from code_intel.review.touched import TouchedSymbol
from code_intel.review.word_search import lines_naming
from code_intel.skills.sites import NAME_MODE_PREFIX, Mounts, find_sites
from pipeline.languages.of_file import suffix
from pipeline.scan import read_file

#: The classes of a hit that can be the field: not a definition, an import, prose, or a call that the graph links to another
#: symbol of the name.
_USES = frozenset({"reference", "unresolved-call", "name-string"})
ValuesIn = Callable[
    [str], list[tuple[dict[str, Any], Value]]
]  # by file its constants and variables, each as the graph has it and what it is set to


def changed_fields(
    adapter: Any,
    repo: Path,
    diff: Diff,
    touched: list[TouchedSymbol],
    in_graph: set[str],
    values: list[Node],
    new_values: list[Node],
) -> list[dict[str, Any]]:
    """The report's ``fields`` section: for each changed field its class, what became of it (``added``, ``removed``,
    ``changed``, ``moved``), ``set_at`` and ``read_at``, the places by file that the graph has links for (None where it does not have the
    field), and ``named_at``, the other places of its name. Behind them the *values*, the constants and variables of a file that have
    another one now. These have no ``class``; a place in ``read_at`` can read a constant that is made from one of them, and names it
    (``through``); ``used_by`` has the ids of who reads or sets any of these. Their names are not searched for: the graph has a link from
    who reads one, and another thing of its name says nothing. One of the *new_values* is there only where a line that the diff did not
    bring reads it: that one had another value before, by an import, or from another file of its package."""
    owners = [t for t in touched if t.fields and t.node.id in in_graph]
    source_of = cache(
        lambda path: read_file(repo, path, source=True, fresh=True) if diff.head == WORKTREE else read_blob(repo, diff.head, path)
    )

    @cache
    def values_in(path: str) -> list[tuple[dict[str, Any], Value]]:
        source, rows = source_of(path), symbols_in_files(adapter, [path], VALUE_KINDS)
        own = {qual_of(row["id"]): (row["name"], row["start_line"] or 0) for row in rows}
        found = file_values(path, source, own) if source is not None else {}
        return [(row, found[name]) for row in rows if (name := qual_of(row["id"])) in found]

    of_files = [_changed_value(adapter, n, "changed", values_in) for n in values]
    of_files += [_changed_value(adapter, n, "added", values_in) for n in _read_before(adapter, new_values, diff)]
    names = sorted({_word(f.name) for t in owners for f in t.fields})
    if not names:
        return of_files
    out = []
    hits: dict[str, dict[str, dict[int, str]]] = {}
    with _new_side(repo, diff, names) as root:
        found = find_sites(
            adapter, NAME_MODE_PREFIX + names[0], root, aliases=names[1:], follow_import_aliases=False, mounts=_mounts(adapter, repo)
        )
        for hit in found.hits:
            if hit.cls in _USES:
                hits.setdefault(hit.name, {}).setdefault(hit.path, {})[hit.line] = hit.code
        texts = {hit.path: (read_file(root, hit.path) or b"").decode("utf-8", "replace") for hit in found.hits if not suffix(hit.path)}
    for t in owners:
        for f in t.fields:
            at = _related(hits.get(_word(f.name), {}), t.node, texts.__getitem__)
            own = {(t.node.file_path, line) for line in t.field_lines.get(f.name, ())}
            set_at, read_at = _linked(adapter, t.node, f.name)
            out.append(
                {
                    "name": f.name,
                    "change": f.change,
                    "class": t.node.name,
                    "class_id": t.node.id,
                    "file_path": t.node.file_path,
                    "start_line": t.node.start_line,
                    "set_at": set_at,
                    "read_at": read_at,
                    "named_at": _others(at, own, set_at, read_at),
                }
            )
    return out + of_files


def _others(at: dict[str, Any], own: set[tuple[str, int]], *linked: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Of the places that name it those that are neither its declaration nor *linked* to it."""
    known = own | {(ref["file_path"], line) for refs in linked for ref in refs or () for line in ref["lines"]}
    places = [{"file_path": p, "lines": sorted(ln for ln in lines if (p, ln) not in known)} for p, lines in sorted(at.items())]
    return [p for p in places if p["lines"]]


def _read_before(adapter: Any, new_values: list[Node], diff: Diff) -> Iterator[Node]:
    """Of the constants that are new in their file those that a line reads or sets which the diff did not bring."""
    brought = {f.new_path: f.added_lines for f in diff.files if f.new_path}
    at: dict[str, set[tuple[str, int]]] = {n.id: set() for n in new_values}
    for (user, target, via), places in places_between(adapter, at).items():
        at[target] |= {(user.partition(":")[0], line) for line, *_ in places if via != EdgeType.IMPORTS}
    for n in new_values:
        if any(line not in brought.get(path, ()) for path, line in at[n.id]):
            yield n


def _changed_value(adapter: Any, node: Node, change: str, values_in: ValuesIn) -> dict[str, Any]:
    set_at: list[dict[str, Any]] | None = None  # a graph from before does not have it
    read_at: list[dict[str, Any]] | None = None
    used_by: set[str] = set()
    level = {node.id: node.name} if adapter.find_node(node.id) is not None else {}
    seen = set(level)
    while level:
        made: dict[str, str] = {}
        for one, name in level.items():
            rows = [row for part in users_of(adapter, one, []) for row in part if row["via"] != EdgeType.IMPORTS]
            reading = [row for row in rows if row["via"] != EdgeType.WRITES]
            used_by |= {row["id"] for row in rows if row["kind"] != NodeKind.FILE}
            made |= {row["id"]: row["name"] for row in _made_there(reading, name, values_in) if row["id"] not in seen}
            if one == node.id:
                set_at, read_at = _places([row for row in rows if row["via"] == EdgeType.WRITES]), []
            read_at = [*(read_at or ()), *(ref if one == node.id else {**ref, "through": name} for ref in _places(reading))]
        seen |= made.keys()
        level = dict(sorted(made.items()))
    return {
        "name": ".".join([*qual_of(node.id).split(".")[:-1], node.name]),  # ``Order.MAX`` of a constant that belongs to a type
        "change": change,
        "class": "",
        "class_id": None,
        "file_path": node.file_path,
        "start_line": node.start_line,
        "set_at": set_at,
        "read_at": read_at,
        "named_at": [],
        "used_by": sorted(used_by),
    }


def _made_there(reading: list[dict[str, Any]], name: str, values_in: ValuesIn) -> Iterator[dict[str, Any]]:
    """The constants and variables of a file whose value has one of these uses of *name* in it. The link comes from them or from their
    file, and its place has a column where the language gives one."""
    at: dict[str, list[Place]] = {}
    for row in reading:
        if row["kind"] == NodeKind.FILE or row["kind"] in VALUE_KINDS:
            at.setdefault(row["file_path"], []).extend(row["places"])
    for path, places in sorted(at.items()):
        exact = {(line, column) for line, *more in places for column in more[:1]}
        by_line = {line for line, *more in places if not more or more[0] is None}
        for row, value in values_in(path):
            if any((line, column) in exact or (line in by_line and text == name) for line, column, text in value.made_from):
                yield row


def _linked(adapter: Any, owner: Node, name: str) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
    """Where the field of *owner* is set and where it is read, by file and by whether that is only possible; None, None where it is no
    symbol of the graph."""
    field = f"{owner.id.rpartition(':')[0]}.{name}:{NodeKind.FIELD}"
    if adapter.find_node(field) is None:
        return None, None
    users, _ = users_of(adapter, field, [])
    set_at, read_at = (_places([user for user in users if user["via"] == via]) for via in (EdgeType.WRITES, EdgeType.READS))
    return set_at, read_at


def _places(users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The lines of some users by file, the sure ones apart from those where it is only possible: of one user a line can be sure and another not."""
    at: dict[tuple[bool, str], set[int]] = {}
    for user in users:
        for line, *more in user["places"]:
            at.setdefault((len(more) > 1, user["file_path"]), set()).add(line)
    return [
        {"file_path": path, "lines": left, "possible": possible}
        for (possible, path), lines in sorted(at.items())
        if (left := sorted(lines - at.get((False, path), set()) if possible else lines))
    ]


def members_apart(adapter: Any, touched: list[TouchedSymbol]) -> list[TouchedSymbol]:
    """*touched*, with each changed field that has a symbol of its own as a change of that one: ``onSave: (n: number) => void`` is a
    method of its interface to those who call it, which only the graph of the whole repository knows, not the parsed sides of a diff."""
    owners = [t for t in touched if t.fields]
    rows = symbols_in_files(adapter, sorted({t.node.file_path for t in owners})) if owners else []
    methods = {
        r["id"]: Node(r["id"], r["name"], NodeKind.METHOD, r["file_path"], r["start_line"]) for r in rows if r["kind"] == NodeKind.METHOD
    }
    out = []
    for t in touched:
        own = {f: methods.get(f"{t.node.id.rpartition(':')[0]}.{f.name}:{NodeKind.METHOD}") for f in t.fields}
        out.append(replace(t, fields=tuple(f for f, method in own.items() if method is None)))
        for f, method in own.items():
            if method is not None:
                change = {"added": "added", "moved": "text"}.get(f.change, "modified")
                differs = t.fields_differ.get(f.name)
                before = replace(t.before, id=method.id, name=method.name, kind=NodeKind.METHOD) if t.before is not None else None
                out.append(TouchedSymbol(method, change, len(t.field_lines.get(f.name, ())), differs=differs, before=before))
    return out


def _word(name: str) -> str:
    return name.lstrip("#")  # JavaScript's private ``#total``


def _mounts(adapter: Any, repo: Path) -> Mounts:
    path = getattr(adapter, "path", None)
    return Mounts.of(Path(path), repo) if path else Mounts()


@contextmanager
def _new_side(repo: Path, diff: Diff, names: list[str]) -> Iterator[Path]:
    """The folder to search: the working tree when it is the diff's new side, else the files of that commit that have one of
    the names, whatever is checked out. The search asks git which files there are, so the copy is a repository too."""
    if diff.head == WORKTREE:
        yield repo
        return
    scratch = ScratchDir.create()
    try:
        root = scratch.path / "head"
        root.mkdir()
        git(root, "init", "-q")
        for path in sorted({path for by_path in lines_naming(repo, diff.head, names).values() for path in by_path}):
            source = read_blob(repo, diff.head, path)
            if source is not None:
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes(source)
        # The commit's .gitattributes may name filters for these files: none runs (this file counts before every other).
        (root / ".git" / "info").mkdir(exist_ok=True)
        (root / ".git" / "info" / "attributes").write_text("* -filter -text -working-tree-encoding\n")
        git(root, "add", "-A", "-f")  # a file that .gitignore names is searched too when the commit has it
        yield root
    finally:
        scratch.remove()
