"""Which fields of a class, a struct, an interface or an enum a diff changed, who sets and reads them, and the code that names them.

Where the graph has the field, its links say who sets it and who reads it. The search answers beside them, and alone for a field that the
graph has not (one that the diff removed, one of a language whose fields are no symbols): every other place where code has the field's
name. A name proves nothing, another class may have a field of that name. None of all these places is in a tier.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import CONFIDENT
from code_intel.mcp.tools.users import users_of
from code_intel.models import Node
from code_intel.pr.diff import symbols_in_files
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


def changed_fields(adapter: Any, repo: Path, diff: Diff, touched: list[TouchedSymbol], in_graph: set[str]) -> list[dict[str, Any]]:
    """The report's ``fields`` section: for each changed field its class, what became of it (``added``, ``removed``,
    ``changed``, ``moved``), ``set_at`` and ``read_at``, the places by file that the graph has links for (None where it does not have the
    field), and ``named_at``, the other places of its name."""
    owners = [t for t in touched if t.fields and t.node.id in in_graph]
    names = sorted({_word(f.name) for t in owners for f in t.fields})
    if not names:
        return []
    hits: dict[str, dict[str, dict[int, str]]] = {}
    with _new_side(repo, diff, names) as root:
        found = find_sites(
            adapter, NAME_MODE_PREFIX + names[0], root, aliases=names[1:], follow_import_aliases=False, mounts=_mounts(adapter, repo)
        )
        for hit in found.hits:
            if hit.cls in _USES:
                hits.setdefault(hit.name, {}).setdefault(hit.path, {})[hit.line] = hit.code
        texts = {hit.path: (read_file(root, hit.path) or b"").decode("utf-8", "replace") for hit in found.hits if not suffix(hit.path)}
    out = []
    for t in owners:
        for f in t.fields:
            at = _related(hits.get(_word(f.name), {}), t.node, texts.__getitem__)
            own = {(t.node.file_path, line) for line in t.field_lines.get(f.name, ())}
            set_at, read_at = _linked(adapter, t.node, f.name)
            own |= {(ref["file_path"], line) for ref in (*(set_at or ()), *(read_at or ())) for line in ref["lines"]}
            places = [{"file_path": p, "lines": sorted(ln for ln in lines if (p, ln) not in own)} for p, lines in sorted(at.items())]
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
                    "named_at": [p for p in places if p["lines"]],
                }
            )
    return out


def _linked(adapter: Any, owner: Node, name: str) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
    """Where the field of *owner* is set and where it is read, by file and by whether that is only possible; None, None where it is no
    symbol of the graph."""
    field = f"{owner.id.rpartition(':')[0]}.{name}:{NodeKind.FIELD}"
    if adapter.find_node(field) is None:
        return None, None
    users, _ = users_of(adapter, field, [])

    def places(via: str) -> list[dict[str, Any]]:
        at: dict[tuple[bool, str], set[int]] = {}
        for user in users:
            if user["via"] == via:
                at.setdefault((user["confidence"] < CONFIDENT, user["file_path"]), set()).update(line for line, *_ in user["places"])
        return [
            {"file_path": path, "lines": sorted(lines), "possible": possible} for (possible, path), lines in sorted(at.items()) if lines
        ]

    return places(EdgeType.WRITES), places(EdgeType.READS)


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
