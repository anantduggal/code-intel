"""Check changes' line counts against a brute-force recomputation from git's diff and every symbol's span.

    python eval/changes/check.py .code-intel/graph.db REPO SINCE [MAX_TARGETS]

Targets: the repository, and every folder, file and symbol the window changed (or MAX_TARGETS of them, evenly
spaced, plus every folder and file on either side of a rename). Each symbol target is named by its node id, so it
resolves to that symbol. For each target, this recomputes from one whole-repository ``git diff -U0 -M SINCE HEAD``
(renames found across the whole tree) and plain loops over the graph's symbols:
- symbols changed: the lines each hunk adds, counted in the innermost symbol around each line; each line it removes,
  counted in the innermost symbol that was around it and is still there, or in the new one that stands in the place of a
  symbol that is gone; "new" when every line of the symbol was added;
- around a symbol: its direct callers and callees (CALLS edges) that changed; tests counted, not listed;
- other files: changed files under the target that no changed symbol accounts for. git pairs identical files
  arbitrarily, and the pairing depends on the pathspec: in django's 2024 window an empty ``.keep`` pairs with an empty
  ``__init__.py`` across the tree, but with an empty ``.gitkeep`` under ``tests/migrations/``. So for a file empty at
  HEAD, "added" and "renamed" are one label (no line count depends on it).
It compares those with ``changes``' answer. The diff is read from the hunk headers alone (``@@ -a,b +c,d @@``), not
with review's line-by-line parser. What a symbol is, now and before the window, and what a test is are shared; the code
that counts is not.
The commits are git's own (``rev-list``, ``log -L``) and are not rechecked.
Exit status 1 when any target differs. ``mutant.py`` runs this check against a wrong ``changes``, to show
that it catches one.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.advanced.changes import changes, read_since
from code_intel.advanced.resolve import SYMBOL_KINDS
from code_intel.advanced.tests_for import is_test_file
from code_intel.db import GraphStore
from code_intel.review import touched

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_EVERYTHING = 10**6
#: Kinds that a parse of one file does not find, so the old side of a file has none.
_NOT_IN_THE_OLD_FILE = ("Constant", "Endpoint")


@dataclass
class FileChange:
    """One file of the diff: its status, and per hunk (added lines, removed lines of the old file, the new-file line it
    starts at)."""

    status: str
    path: str
    hunks: list[tuple[range, range, int]] = field(default_factory=list)
    old: str = ""  # a renamed file's old path


def read_diff(repo: Path, base: str) -> list[FileChange]:
    """The whole repository's diff from ``base`` to HEAD, read from its headers."""
    out = _git(repo, "diff", "--no-color", "--no-ext-diff", "-U0", "-M", base, "HEAD")
    files: list[FileChange] = []
    for line in out.splitlines():
        if line.startswith("diff --git "):
            files.append(FileChange("modified", line.rsplit(" b/", 1)[1]))
        elif files and (m := _HUNK.match(line)):
            gone, removed, start, length = int(m[1]), int(m[2] or 1), int(m[3]), int(m[4] or 1)
            files[-1].hunks.append((range(start, start + length), range(gone, gone + removed), start))
        elif files and not files[-1].hunks:
            _header(files[-1], line)
    return files


def _header(f: FileChange, line: str) -> None:
    if line.startswith("new file mode"):
        f.status = "added"
    elif line.startswith("deleted file mode"):
        f.status = "deleted"
    elif line.startswith("rename from "):
        f.status, f.old = "renamed", line[len("rename from ") :]
    elif line.startswith("rename to "):
        f.path = line[len("rename to ") :]


def empty_files(repo: Path) -> set[str]:
    """The files of size 0 at HEAD."""
    entries = _git(repo, "ls-tree", "-r", "-l", "-z", "HEAD").split("\0")
    return {path for meta, _, path in (e.partition("\t") for e in entries if e) if meta.split()[-1] == "0"}


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env).stdout


class Graph:
    """Every symbol with a span (id -> file, start, end, is a test), every file, and every CALLS edge, loaded once."""

    def __init__(self, adapter: GraphStore) -> None:
        rows = adapter.query(
            "SELECT n.id, n.file_path, n.start_line, n.end_line, n.is_test FROM CodeNode n WHERE n.kind IN (SELECT "
            "value FROM json_each(:kinds)) AND n.start_line > 0",
            {"kinds": list(SYMBOL_KINDS)},
        )
        self.symbols = {r[0]: (r[1], r[2], r[3] or r[2], bool(r[4]) or is_test_file(r[1])) for r in rows}
        self.in_file: defaultdict[str, list[str]] = defaultdict(list)
        for i, (path, *_) in self.symbols.items():
            self.in_file[path].append(i)
        self.files = {r[0] for r in adapter.query("SELECT n.file_path FROM CodeNode n WHERE n.kind = 'File'")}
        rows = adapter.query(
            "SELECT a.id, b.id FROM Link r JOIN CodeNode a ON a.num = r.source JOIN CodeNode b ON b.num = r.target WHERE r.type = 'CALLS'"
        )
        self.calls = [(a, b) for a, b in rows if a != b]

    def innermost(self, path: str, line: int) -> str | None:
        """The symbol around ``line`` that starts last (and of those, ends first): the innermost."""
        around = [i for i in self.in_file.get(path, ()) if self.symbols[i][1] <= line <= self.symbols[i][2]]
        return max(around, key=lambda i: (self.symbols[i][1], -self.symbols[i][2]), default=None)

    def loser(self, path: str, line: int, was: dict[str, tuple[int, int]], start: int, end: int) -> str | None:
        """Today's symbol that lost ``line`` of the old file. ``was``: the old file's symbols (today's id -> old span);
        ``start`` to ``end``: what is around the hunk today."""
        around = [i for i, (a, b) in was.items() if a <= line <= b]
        gone = bool(around) and max(around, key=lambda i: (was[i][0], -was[i][1])) not in self.symbols
        owners = {i for i in around if i in self.symbols}
        for i in self.in_file.get(path, ()):
            if self.symbols[i][1] <= start and end <= self.symbols[i][2]:
                if (gone and i not in was) or i.rsplit(":", 1)[1] in _NOT_IN_THE_OLD_FILE:
                    owners.add(i)
        return min(owners, key=lambda i: self.symbols[i][2] - self.symbols[i][1], default=None)

    def neighbours(self, node: str) -> dict[str, str]:
        out = {a: "caller" for a, b in self.calls if b == node}
        out.update({b: "callee" for a, b in self.calls if a == node})
        return out


@dataclass
class Window:
    """The diff's counts, per symbol, computed once for every target."""

    counts: dict[str, list[int]]
    new: set[str]
    files: list[FileChange]
    empty: set[str] = field(default_factory=set)  # files empty at HEAD: "added" or "renamed" is one label

    def label(self, status: str, path: str) -> str:
        return "added or renamed" if path in self.empty and status in ("added", "renamed") else status


def old_symbols(repo: Path, base: str, files: list[FileChange]) -> dict[str, dict[str, tuple[int, int]]]:
    """Each changed file's symbols as they were: new path -> {the id the symbol has under that path: its old span}."""
    olds = {f.old or f.path: f.path for f in files if f.status in ("modified", "renamed")}
    with tempfile.TemporaryDirectory() as scratch:
        side = touched._side(repo, base, list(olds), Path(scratch) / "base")
    return {
        new: {new + touched._place(n): (n.start_line, n.end_line or n.start_line) for n in side.by_file.get(old, ()) if n.start_line}
        for old, new in olds.items()
    }


def count(graph: Graph, files: list[FileChange], was: dict[str, dict[str, tuple[int, int]]]) -> Window:
    """Lines added and removed per symbol, over every file of the diff, and the symbols all of whose lines are new."""
    counts: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    added: defaultdict[str, set[int]] = defaultdict(set)
    for f in files:
        if f.status != "deleted":
            for lines, removed, start in f.hunks:
                added[f.path].update(lines)
                _tally(counts, [graph.innermost(f.path, line) for line in lines], 0, 1)
                end = max(lines, default=start + 1)  # a pure deletion is between two lines
                _tally(counts, [graph.loser(f.path, line, was.get(f.path, {}), start, end) for line in removed], 1, 1)
    new = {i for i in counts if all(ln in added[graph.symbols[i][0]] for ln in range(graph.symbols[i][1], graph.symbols[i][2] + 1))}
    return Window(dict(counts), new, files)


def _tally(counts: defaultdict[str, list[int]], owners: list[str | None], slot: int, n: int) -> None:
    for owner in owners:
        if owner is not None:
            counts[owner][slot] += n


def expected(graph: Graph, window: Window, target: str) -> dict[str, object]:
    """What ``changes`` should say about ``target`` (a node id, a path, or "" for the repository)."""
    if target in graph.symbols:
        return _expected_symbol(graph, window, target)
    under = (lambda p: p == target or p.startswith(target + "/")) if target else (lambda p: True)
    changed = {_row(window, i) for i in window.counts if under(graph.symbols[i][0])}
    covered = {graph.symbols[i][0] for i in window.counts}
    other = {(window.label(f.status, f.path), f.path) for f in window.files if under(f.path) and f.path not in covered}
    # a deleted file keeps its old path in the diff's header ("diff --git a/x b/x"), as changes reports it
    return {"changed": changed, "around": set(), "tests_around": 0, "other_files": other}


def _expected_symbol(graph: Graph, window: Window, node: str) -> dict[str, object]:
    path, start, end, _ = graph.symbols[node]
    near = graph.neighbours(node)
    inside = {i for i in window.counts if i not in near and graph.symbols[i][0] == path and start <= graph.symbols[i][1] <= end}
    changed_near = [i for i in near if i in window.counts]
    around = {(near[i], *_row(window, i)) for i in changed_near if not graph.symbols[i][3]}
    return {
        "changed": {_row(window, i) for i in inside},
        "around": around,
        "tests_around": len(changed_near) - len(around),
        "other_files": set(),
    }


def _row(window: Window, i: str) -> tuple[str, int, int, bool]:
    added, removed = window.counts[i]
    return (i, added, removed, i in window.new)


def answered(adapter: GraphStore, repo: Path, target: str, since: str, window: Window) -> dict[str, object]:
    r = changes(adapter, target, since, repo=repo)
    if r.error:
        return {"error": r.error}
    return {
        "changed": {(c.node.id, c.added, c.removed, c.new) for c in r.changed},
        "around": {(c.relation, c.node.id, c.added, c.removed, c.new) for c in r.around},
        "tests_around": r.tests_around,
        "other_files": {(window.label(status, path), path) for status, path in r.other_files},
    }


def differences(got: dict[str, object], want: dict[str, object]) -> list[str]:
    out = []
    for key, value in want.items():
        if got.get(key) != value:
            g, w = got.get(key), value
            if isinstance(g, set) and isinstance(w, set):
                out.append(f"{key}: missing {sorted(w - g, key=str)[:4]}, extra {sorted(g - w, key=str)[:4]}")
            else:
                out.append(f"{key}: got {g!r}, want {w!r}")
    return out


def targets(graph: Graph, window: Window) -> list[str]:
    """The repository, then every folder, file and symbol the window changed."""
    paths = sorted({f.path for f in window.files if f.path in graph.files})
    folders = sorted({p.rsplit("/", k)[0] for p in paths for k in range(1, p.count("/") + 1)})
    symbols = sorted(i for p in paths for i in graph.in_file.get(p, ()))
    return ["", *folders, *paths, *symbols]


def moved(graph: Graph, window: Window, every: list[str]) -> set[str]:
    """The folders and files on either side of a rename: compared always, since a narrowed diff pairs moves only when
    both sides are in its pathspec."""
    sides = {p for f in window.files if f.status == "renamed" for p in (f.old, f.path)}
    return {t for t in every if t and t not in graph.symbols and any(p == t or p.startswith(t + "/") for p in sides)}


def main(argv: list[str]) -> int:
    db, repo, since = argv[1], Path(argv[2]), argv[3]
    limit = int(argv[4]) if len(argv) > 4 else _EVERYTHING
    adapter = GraphStore(Path(db))
    adapter.init_db(read_only=True)
    graph = Graph(adapter)
    base = read_since(repo, since).sha
    files = read_diff(repo, base)
    window = count(graph, files, old_symbols(repo, base, files))
    window.empty = empty_files(repo)
    every = targets(graph, window)
    chosen = sorted({*every[:: max(1, len(every) // limit)][:limit], *moved(graph, window, every)})
    failed, entries = compare(adapter, repo, since, graph, window, chosen)
    statuses = Counter(f.status for f in window.files)
    print(f"window: {len(window.files)} files changed ({', '.join(f'{n} {s}' for s, n in sorted(statuses.items()))})")
    print(f"compared {len(chosen)} of {len(every)} targets, {entries} entries: {failed} differ")
    return 1 if failed else 0


def compare(adapter: GraphStore, repo: Path, since: str, graph: Graph, window: Window, chosen: list[str]) -> tuple[int, int]:
    """Each target's expected answer against ``changes``': how many differ (each printed), and how many entries."""
    failed = entries = 0
    for target in chosen:
        want, got = expected(graph, window, target), answered(adapter, repo, target, since, window)
        entries += sum(len(v) for v in want.values() if isinstance(v, set))
        diff = ["error: " + str(got["error"])] if "error" in got else differences(got, want)
        if diff:
            failed += 1
            print(f"DIFF {target or '(repo)'}: " + "; ".join(diff))
    return failed, entries


if __name__ == "__main__":
    sys.exit(main(sys.argv))
