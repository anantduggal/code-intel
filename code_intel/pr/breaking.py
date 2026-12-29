"""The lines that a change breaks, as ``diff-impact`` judges them, for a review: its graph is in memory, and that judge asks a stored one."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from code_intel.constants import NodeKind
from code_intel.db import _INSERT_LINK, _INSERT_NODE, DEPENDENCY_LINKS, LINKS, GraphStore, _link_rows, _node_row, kept_edges
from code_intel.mcp.tools.impact import _TIER_WILL_BREAK
from code_intel.models import Edge, Node
from code_intel.pr.change_impact import change_of, dependents
from code_intel.review.linemap import Diff
from code_intel.review.removed_uses import ALL_FILES, _Head

if TYPE_CHECKING:
    from code_intel.review.checks import Index


@dataclass(frozen=True)
class Broken:
    path: str
    line: int
    of: str  # the id of what is altered
    why: str
    is_sure: bool = True


#: How a condition of a question says whose rows it needs: a symbol, a name or a file that is given to it; or a kind, of symbols or of links.
_GIVEN = re.compile(r"(?:[ab]\.)?(?:id|name|file_path) (?:= [:$]\w+|IN \(SELECT value FROM json_each\([:$]\w+\)\))")
_IS_ONE_OF = r"(?:= [:$']\w+'?|IN \((?:[^()]*|SELECT value FROM json_each\([:$]\w+\))\))"
_KIND_OF_SYMBOLS, _KIND_OF_LINKS = re.compile(f"kind {_IS_ONE_OF}"), re.compile(rf"r\.type {_IS_ONE_OF}")
_CONDITIONS = re.compile(r"\bWHERE\b(.*?)(?:\b(?:GROUP|ORDER) BY\b|\bLIMIT\b|$)", re.DOTALL)


def _whose_rows(sql: str) -> tuple[bool, bool] | None:
    """Whether a question is for what it is given by name, or else for all of a kind; and whether it is for links. None where it does not say it: one of its
    conditions has to, and as all of them have to hold, the others only leave out some of these rows."""
    of_links, where = LINKS in sql, _CONDITIONS.search(sql)
    tables = re.findall(r"\b(?:CodeNode|Link|CodeRelation)\b", sql.replace(LINKS, "", 1))
    if where is None or tables != ([] if of_links else ["CodeNode"]) or re.search(r"\bOR\b", sql, re.IGNORECASE):
        return None
    conditions = [each.strip() for each in re.split(r"\bAND\b", where[1])]
    if any(each.count("(") != each.count(")") for each in conditions):  # ``NOT (.. AND ..)``
        return None
    if any(map(_GIVEN.fullmatch, conditions)):
        return True, of_links
    return (False, of_links) if any(map((_KIND_OF_LINKS if of_links else _KIND_OF_SYMBOLS).fullmatch, conditions)) else None


class _Asked(GraphStore):
    """The database of a graph that is in memory, with the rows that somebody asks for: those of the symbols, names and files that a question names, with
    the links of these, and of a question by the kind alone all of that kind. Another question, over two links say, is refused. Each row is the one
    that :meth:`GraphStore.bulk_load` writes, with its number."""

    def __init__(self, path: Path, ix: Index) -> None:
        super().__init__(path)
        self._ix, self._words, self._linked, self._there, self._pairs = ix, set[str](), set[str](), set[str](), set[tuple[str, str, str]]()

    def query(self, sql: str, parameters: Mapping[str, Any] | None = None) -> list[tuple[Any, ...]]:
        if sql == ALL_FILES:
            return [(n.file_path,) for n in self._ix.nodes.values() if n.kind == NodeKind.FILE]
        values = (
            value if isinstance(value, Collection) and not isinstance(value, str) else (value,) for value in (parameters or {}).values()
        )
        selection = sql.replace(DEPENDENCY_LINKS, LINKS, 1)
        words = {*re.findall(r"'(\w+)'", selection), *(word for value in values for word in value if isinstance(word, str))}
        if (rows := _whose_rows(selection)) is None:  # half a table would answer it, and nobody would see that
            raise ValueError(
                f"not a question for the symbols, or for one link, of a given name or a kind: nobody knows which rows it needs: {sql}"
            )
        by_name, of_links = rows
        (self._write_named if by_name else self._write_kinds)(words, of_links=of_links)
        return super().query(sql, parameters)

    def _write_named(self, words: set[str], *, of_links: bool) -> None:
        ix, asked = self._ix, self._linked if of_links else self._words
        nodes = [
            n
            for word in words - asked
            for n in (*([ix.nodes[word]] if word in ix.nodes else ()), *ix.named.get(word, ()), *ix.in_files([word]))
        ]
        asked |= words
        self._write(nodes, ix.links_of(*(n.id for n in nodes)) if of_links and nodes else [])

    def _write_kinds(self, kinds: set[str], *, of_links: bool) -> None:
        ix = self._ix
        if of_links:
            self._write([], [e for e in ix.snap.graph.iter_edges() if e.type.value in kinds])
        else:
            self._write([n for n in ix.nodes.values() if n.kind.value in kinds], [])

    def _write(self, nodes: list[Node], edges: list[Edge]) -> None:
        ix = self._ix
        ends = ix.nodes.keys() & {sid for e in edges for sid in (e.source_id, e.target_id)}
        rows = [(key, e) for key, e in kept_edges(edges, ends).items() if key not in self._pairs]
        new = {n.id: n for n in (*nodes, *(ix.nodes[sid] for (a, b, _), _ in rows for sid in (a, b))) if n.id not in self._there}
        if not new and not rows:
            return
        self._there |= new.keys()
        self._pairs |= {key for key, _ in rows}
        with self._transaction(check_links=False) as conn:
            conn.executemany(_INSERT_NODE, ((ix.place[n.id] + 1, *_node_row(n)) for n in new.values()))
            number = {sid: ix.place[sid] + 1 for (a, b, _), _ in rows for sid in (a, b)}
            conn.executemany(_INSERT_LINK, _link_rows([e for _, e in rows], number))


def broken_lines(ix: Index, repo: Path, diff: Diff, own: Path | None = None, read: _Head | None = None) -> list[Broken]:
    """Of what stands and is another thing now. What is gone is asked by its name (:mod:`code_intel.review.ways.relying`). *own*: a folder of the caller's that goes when
    the caller is through, for the database that is made here; who is ended in the middle leaves nothing behind then. *read*: the new side, where the caller has
    read it and it is a commit: files that somebody edits say another thing by now."""
    with TemporaryDirectory(prefix="code-intel-judge-", dir=own) as folder, _Asked(Path(folder) / "graph.db", ix) as store:
        store.init_db()
        change = change_of(store, repo, diff, with_fields_named=False, read=read)
        found = []
        for entry in dependents(store, change, 1).merged.values():
            row = entry["sym"]
            if entry["tier"] != _TIER_WILL_BREAK or not row["file_path"]:
                continue
            for seed, why in entry["why"].get(_TIER_WILL_BREAK, {}).items():
                if seed in change.removed.nodes:
                    continue
                at = change.judge.breaks_at(seed, row) if change.judge is not None else {}
                if not at:
                    at = {place[0]: why for place in row.get("called_at", ()) if place[0]} or {row["start_line"] or 1: why}
                found += [Broken(row["file_path"], line, seed, said) for line, said in at.items()]
    return found
