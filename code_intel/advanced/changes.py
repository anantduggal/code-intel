"""changes: what changed in and around a symbol, a file or a folder since a date or a ref, from local git history.

"What moved in this area since the release?" and "did something next to this function change last week?" are
questions about a window of history. The graph has no time in it, and ``why`` answers for all time, one symbol at a
time. This reads the window between a point and HEAD:

- the commits in it that touched the target, newest first, read by ``why``'s rules: PR and issue numbers, the
  reasons their messages state, and mechanical ones (formatters, type passes) folded. For a symbol, these are the
  commits that changed its current lines (``git log -L``), not every commit to its file;
- the symbols the window changed, from the net diff (the window's start against HEAD), counted on today's lines so
  they match the graph, ranked by lines changed. A symbol whose every line is new is marked "new";
- for a symbol, its callers and callees that changed in the window: a regression next door is the usual suspect.

``since`` is a ref (a tag, a branch, a sha) or a date ("30 days ago", "2026-11-01"); a date means the last commit
before it, and a calendar date means its local midnight, whatever the hour the question is asked. git reads almost
any text as a date ("garbage" is now, "v8" is eight days ago), so a ref is tried first, a date must fall before now,
and the answer always shows the commit and date the window starts from.
Nothing leaves the machine.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.gitutil import GitError, run_git
from code_intel.advanced.graphview import as_view
from code_intel.advanced.history import History
from code_intel.advanced.losses import losses
from code_intel.advanced.resolve import SYMBOL_KINDS, NodeInfo, not_found_text, resolution_note, resolve
from code_intel.advanced.tests_for import is_test_file
from code_intel.advanced.why import LOG_FORMAT, CommitWhy, parse_log
from code_intel.db import LINKS, GraphStore
from code_intel.gitref import BadRef, check_ref
from code_intel.review.linemap import Diff, FileDiff, LineIndex, parse_unified

DEFAULT_SINCE = "30 days ago"
DEFAULT_MAX_COMMITS = 8
#: Most symbols listed (the JSON has all of them).
DEFAULT_MAX_SYMBOLS = 12
#: git's id for the empty tree: the start of a window that opens before the first commit.
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_GIT_TIMEOUT_S = 60.0
#: What is read as a date when it is not a ref: words ("30 days ago", "last week"), an ISO date, or "yesterday".
#: git reads "8.1.6" as a date too, so a mistyped tag would otherwise open a window nobody asked for.
_DATE = re.compile(r"\s|^\d{4}-\d{2}-\d{2}(?:[T ][\d:]+)?$|^yesterday$", re.IGNORECASE)
_CALENDAR = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?$")  # a date, or a date and a time, no zone
_FILE = "File"


@dataclass(frozen=True)
class Window:
    """Where the window starts: a commit (or the empty tree), and how ``since`` was read."""

    sha: str
    label: str


@dataclass(frozen=True)
class Area:
    """What the target was read as: a symbol (``node``), a file, a folder or the repository, and its paths."""

    kind: str  # "symbol", "file", "folder" or "repo"
    label: str
    paths: tuple[str, ...] = ()  # git pathspecs; none for the repository
    node: NodeInfo | None = None
    note: str = ""


@dataclass(frozen=True)
class Changed:
    """A symbol the window changed: lines added and removed in it (removed lines count where they were)."""

    node: NodeInfo
    added: int
    removed: int
    new: bool
    relation: str = ""  # around a symbol: "caller" or "callee"

    def as_dict(self) -> dict[str, Any]:
        """The symbol's fields (see ``NodeInfo.as_dict``) and its change."""
        return {**self.node.as_dict(), "added": self.added, "removed": self.removed, "new": self.new, "relation": self.relation}


@dataclass
class ChangesResult:
    """The window's changes to the target, or why there are none to give (``error``)."""

    query: str
    since: str
    window: Window | None = None
    area: Area | None = None
    commits: list[CommitWhy] = field(default_factory=list)
    total_commits: int = 0
    changed: list[Changed] = field(default_factory=list)
    around: list[Changed] = field(default_factory=list)
    tests_around: int = 0  # test callers and callees that changed: counted, not listed
    other_files: list[tuple[str, str]] = field(default_factory=list)  # (status, path): changed, no symbol in it
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        """The result as JSON (the CLI's ``--json``)."""
        return {
            "query": self.query,
            "since": self.since,
            "window": {"sha": self.window.sha, "label": self.window.label} if self.window else None,
            "target": {"kind": self.area.kind, "label": self.area.label} if self.area else None,
            "commits": [
                {
                    "sha": c.sha,
                    "date": c.date,
                    "author": c.author,
                    "subject": c.subject,
                    "pr": c.pr,
                    "refs": c.refs,
                    "mechanical": c.mechanical,
                }
                for c in self.commits
            ],
            "total_commits": self.total_commits,
            "changed": [c.as_dict() for c in self.changed],
            "around": [c.as_dict() for c in self.around],
            "tests_around": self.tests_around,
            "other_files": [{"status": s, "path": p} for s, p in self.other_files],
            "error": self.error,
        }


def changes(
    adapter: GraphStore, target: str = "", since: str = DEFAULT_SINCE, *, repo: str | Path, max_commits: int = DEFAULT_MAX_COMMITS
) -> ChangesResult:
    """What changed in ``target`` (a symbol, a file, a folder, or "" for the repository) since ``since``."""
    result = ChangesResult(query=target, since=since)
    root = Path(repo)
    try:
        result.window = read_since(root, since)
    except (BadRef, GitError, ValueError) as exc:
        result.error = str(exc)
        return result
    result.area, result.error = read_target(adapter, target)
    if result.area is None:
        return result
    try:
        _fill(adapter, root, result, max_commits)
    except GitError as exc:
        result.error = str(exc)
    return result


def _fill(adapter: GraphStore, root: Path, result: ChangesResult, max_commits: int) -> None:
    assert result.window is not None and result.area is not None
    window, area = result.window, result.area
    neighbours = _neighbours(adapter, area.node) if area.node else {}
    read = History(root, area.node.file_path, _GIT_TIMEOUT_S).text if area.node else partial(run_git, root)
    diff, moved_from = _diff(read, window.sha, _paths(adapter, area, neighbours))
    touched = _touched(adapter, root, diff)
    result.changed, result.around, result.tests_around = _sort_out(touched, area, neighbours)
    result.other_files = [] if area.node else _other_files(diff, touched, area)
    result.commits, result.total_commits = _commits(read, window, area, max_commits, moved_from)


def _paths(adapter: GraphStore, area: Area, neighbours: dict[str, str]) -> tuple[str, ...]:
    """What the diff reads: the area's paths and the files of a symbol's callers and callees (none: everything)."""
    if not area.paths:
        return ()
    files = {n.file_path for n in as_view(adapter).infos(neighbours).values()}
    return (*area.paths, *sorted(files - set(area.paths)))


def _sort_out(touched: list[Changed], area: Area, neighbours: dict[str, str]) -> tuple[list[Changed], list[Changed], int]:
    """The changed symbols in the area; the changed callers and callees that are not tests; and how many are tests.

    A changed test that calls the symbol is no suspect for a regression in it, and a class's tests would bury its
    callers (on click, all 21 changed callers of Command since 8.0.0 are tests), so tests are counted, not listed.
    """
    inside = sorted((c for c in touched if c.node.id not in neighbours and _in_area(c.node, area)), key=_size)
    near = [replace(c, relation=neighbours[c.node.id]) for c in touched if c.node.id in neighbours]
    around = sorted((c for c in near if not _is_test(c.node)), key=_size)
    return inside, around, len(near) - len(around)


def _is_test(node: NodeInfo) -> bool:
    return node.is_test or is_test_file(node.file_path)


def _size(c: Changed) -> tuple[int, str]:
    return (-(c.added + c.removed), c.node.id)


def _other_files(diff: Diff, touched: list[Changed], area: Area) -> list[tuple[str, str]]:
    """(status, path) of each changed file in the area that no changed symbol accounts for (docs, config, deletions)."""
    covered = {c.node.file_path for c in touched}
    paths = [(f.status, f.new_path or f.old_path or "") for f in diff.files]
    return [(status, path) for status, path in paths if path not in covered and _in_paths(path, area)]


# -- the window -----------------------------------------------------------------------------------------------------


def read_since(repo: Path, since: str) -> Window:
    """The window's start: ``since`` as a ref, else as a date before now (the last commit before it)."""
    text = since.strip() or DEFAULT_SINCE
    if ".." in text:
        raise ValueError(f"since takes one ref or a date, not a range: '{text}'")
    try:
        check_ref(str(repo), text)
    except BadRef as exc:
        if not _DATE.search(text):
            raise ValueError(f"{exc} (a date reads like '30 days ago' or '2026-11-01')") from exc
        return _date_window(repo, text)
    sha = run_git(repo, "rev-parse", "--verify", "--end-of-options", f"{text}^{{commit}}").strip()
    return Window(sha, f"{text} ({sha[:10]}, {_commit_date(repo, sha)})")


def _date_window(repo: Path, text: str) -> Window:
    epoch = _epoch(repo, text)
    if epoch >= int(datetime.now(UTC).timestamp()) - 1:
        raise ValueError(f"cannot read '{text}' as a ref or a past date (try '30 days ago', '2026-11-01' or a tag)")
    day = datetime.fromtimestamp(epoch).strftime("%Y-%m-%d")  # local, as git read the date
    sha = run_git(repo, "rev-list", "-1", f"--before={epoch}", "HEAD").strip()
    if not sha:
        return Window(_EMPTY_TREE, f"{text} ({day}, before the first commit)")
    return Window(sha, f"{text} ({day}: from {sha[:10]}, the last commit before it)")


def _epoch(repo: Path, text: str) -> int:
    """When *text* begins. A calendar date (or a date and a time) is read here, as local wall time on that date at
    that date's own UTC offset (daylight saving included), a bare date at its midnight. git reads "2024-03-15" as
    that day at the current time of day with today's offset, so the window, and the day its label names, would move
    with the hour the question is asked. Anything else ("30 days ago", "yesterday") is git's reading."""
    if _CALENDAR.match(text):
        try:
            return int(datetime.fromisoformat(text).timestamp())
        except ValueError:  # not a real date ("2024-02-30"): git's reading, and its error, decide
            pass
    out = run_git(repo, "rev-parse", f"--since={text}").strip()  # "--max-age=<epoch>"
    return int(out.rpartition("=")[2])


def _commit_date(repo: Path, sha: str) -> str:
    return run_git(repo, "log", "-1", "--format=%as", sha).strip()


# -- the target -----------------------------------------------------------------------------------------------------


def read_target(adapter: GraphStore, target: str) -> tuple[Area | None, str]:
    """The area ``target`` names: "" the repository, a folder, a file or a symbol; or None and what to say."""
    text = target.strip().removeprefix("./")
    if not text.strip("/"):
        return Area("repo", "the repository"), ""
    folder = text.rstrip("/")
    if _is_folder(adapter, folder):  # a path with code under it
        return Area("folder", folder + "/", (folder + "/",)), ""
    res = resolve(adapter, text)
    node = res.best
    # a trailing "/" names a folder, unless it ends a node's id (a route: "endpoint:ANY:/people/{param}/")
    if text.endswith("/") and res.how != "id":
        return None, f"no folder '{folder}/' in the graph"
    if node is None:
        return None, not_found_text("target", res)
    if node.kind == _FILE:
        return Area("file", node.file_path, (node.file_path,)), ""
    label = f"{node.qualified}  {node.file_path}:{node.start_line}-{node.end_line or node.start_line}"
    return Area("symbol", label, (node.file_path,), node, resolution_note("target", res)), ""


def _is_folder(adapter: GraphStore, folder: str) -> bool:
    rows = adapter.query("SELECT id FROM CodeNode WHERE starts_with(file_path, :prefix) LIMIT 1", {"prefix": folder + "/"})
    return bool(rows)


def _in_paths(path: str | None, area: Area) -> bool:
    return bool(path) and (not area.paths or any(path == p or path.startswith(p) for p in area.paths if p))


def _in_area(node: NodeInfo, area: Area) -> bool:
    """Whether a changed symbol is in the area: under its paths, or for a symbol, the symbol or one nested in it
    (a class's methods: changes count in the innermost symbol)."""
    target = area.node
    if target is None:
        return _in_paths(node.file_path, area)
    start, end = _span(target)
    return node.file_path == target.file_path and start <= _span(node)[0] <= end


def _neighbours(adapter: GraphStore, node: NodeInfo) -> dict[str, str]:
    """The symbol's direct callers and callees: id -> "caller" / "callee" (a recursive call is neither)."""
    rows = adapter.query(
        # two questions, not an OR: that would read every link
        f"SELECT a.id, b.id FROM {LINKS} WHERE r.type = 'CALLS' AND a.id = :id "
        f"UNION SELECT a.id, b.id FROM {LINKS} WHERE r.type = 'CALLS' AND b.id = :id",
        {"id": node.id},
    )
    out: dict[str, str] = {}
    for caller, callee in rows:
        if caller != callee:
            out[caller if callee == node.id else callee] = "caller" if callee == node.id else "callee"
    return out


# -- the diff -------------------------------------------------------------------------------------------------------


def _diff(read: Callable[..., str], base: str, paths: tuple[str, ...]) -> tuple[Diff, list[str]]:
    """The net diff from the window's start to HEAD, with no context, renames followed, over ``paths``; and the old
    paths of the files the window moved into ``paths``.

    git pairs a rename only when both of its paths are in the pathspec. Under ``paths`` alone, a file moved in from
    elsewhere reads as added (every symbol in it "new"), and a file moved out reads as deleted. When the diff shows
    either, the other side of each such move (from a names-only diff of the whole tree) joins the pathspec.
    """
    diff = _read_diff(read, base, paths)
    lone = _unpaired(diff) if paths else set()
    moves = _renames(read, base, lone) if lone else []
    if not moves:
        return diff, []
    others = sorted({new if old in lone else old for old, new in moves})
    return _read_diff(read, base, (*paths, *others)), sorted(old for old, new in moves if new in lone)


def _unpaired(diff: Diff) -> set[str | None]:
    """The files a diff shows as added or deleted: each may be one side of a move whose other side is outside."""
    return {f.new_path or f.old_path for f in diff.files if f.status in ("added", "deleted")}


def _read_diff(read: Callable[..., str], base: str, paths: tuple[str, ...]) -> Diff:
    args = ("diff", "--no-color", "--no-ext-diff", "-U0", "-M", "--end-of-options", base, "HEAD", "--", *(paths or (".",)))
    return parse_unified(read(*args, timeout=_GIT_TIMEOUT_S), base, "HEAD")


def _renames(read: Callable[..., str], base: str, paths: set[str | None]) -> list[tuple[str, str]]:
    """(old path, new path) of each file the window renamed from or to one of ``paths``, read across the whole tree
    (names only, no patches)."""
    out = read("diff", "--name-status", "-z", "-M", "--diff-filter=R", "--end-of-options", base, "HEAD", timeout=_GIT_TIMEOUT_S)
    fields = out.split("\0")  # R<score>, old, new, R<score>, old, new, ...
    return [(old, new) for old, new in zip(fields[1::3], fields[2::3], strict=False) if old in paths or new in paths]


def _touched(adapter: GraphStore, root: Path, diff: Diff) -> list[Changed]:
    """Each symbol the diff touches: the added lines in it, and the lines it lost."""
    files = [f for f in diff.files if f.new_path]
    by_file, infos = _symbols_by_file(adapter, [f.new_path or "" for f in files])
    counts: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    added: dict[str, set[int]] = {}
    for f in files:
        path = f.new_path or ""
        _count(f, LineIndex([(*_span(n), n.id) for n in by_file[path]]), counts)
        added[path] = f.added_lines
    for sid, n in losses(root, diff, by_file).items():
        counts[sid][1] = n
    return [Changed(infos[i], a, r, _is_new(infos[i], added)) for i, (a, r) in counts.items()]


def _symbols_by_file(adapter: GraphStore, paths: list[str]) -> tuple[dict[str, list[NodeInfo]], dict[str, NodeInfo]]:
    """The symbols with a line span in ``paths``, by file, and by id."""
    view = as_view(adapter)
    infos = view.infos(view.in_files(paths, SYMBOL_KINDS))
    by_file: defaultdict[str, list[NodeInfo]] = defaultdict(list)
    for n in infos.values():
        if n.start_line:
            by_file[n.file_path].append(n)
    return by_file, infos


def _span(n: NodeInfo) -> tuple[int, int]:
    start = n.start_line or 0
    return start, n.end_line or start


def _count(f: FileDiff, index: LineIndex, counts: defaultdict[str, list[int]]) -> None:
    """Count each added line in the innermost symbol around it."""
    for line in f.added_lines:
        if owners := index.owners(line):
            counts[owners[-1]][0] += 1  # the last span that contains the line is the innermost


def _is_new(node: NodeInfo, added_by_file: dict[str, set[int]]) -> bool:
    added = added_by_file.get(node.file_path, set())
    start, end = _span(node)
    return start > 0 and all(line in added for line in range(start, end + 1))


# -- the commits ----------------------------------------------------------------------------------------------------


def _commits(read: Callable[..., str], window: Window, area: Area, limit: int, moved_from: list[str]) -> tuple[list[CommitWhy], int]:
    """The window's commits that touched the area (for a symbol, its current lines), newest first, and how many.

    A path's commits include those to the files moved into it, made before they moved (``moved_from``): their lines
    count in the symbols changed, so the commits that made them are listed too.
    """
    span = window.sha + "..HEAD" if window.sha != _EMPTY_TREE else "HEAD"
    if area.node is not None:
        n = area.node
        lines = f"-L{n.start_line},{n.end_line or n.start_line}:{n.file_path}"
        commits = parse_log(read("log", lines, "-s", f"--format={LOG_FORMAT}", span, timeout=_GIT_TIMEOUT_S))
        return commits[:limit], len(commits)
    pathspec = ("--", *area.paths, *moved_from) if area.paths else ()
    total = int(read("rev-list", "--count", span, *pathspec).strip() or 0)
    out = read("log", f"-n{limit * 3}", f"--format={LOG_FORMAT}", span, *pathspec, timeout=_GIT_TIMEOUT_S)
    return parse_log(out), total


# -- the answer -----------------------------------------------------------------------------------------------------


def format_changes(
    result: ChangesResult,
    *,
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    max_commits: int = DEFAULT_MAX_COMMITS,
    max_symbols: int = DEFAULT_MAX_SYMBOLS,
) -> str:
    """The changes as text: a header, the commits, the symbols changed, what changed around a symbol."""
    if result.error or result.window is None or result.area is None:
        return f"changes: {result.error}"
    budget = Budget(token_budget)
    budget.add(_header(result))
    # git lists by commit date; the answer shows author dates, so it sorts by them (stable: ties keep git's order)
    shown = sorted((c for c in result.commits if not c.mechanical), key=lambda c: c.date, reverse=True)[:max_commits]
    blocks = [
        ("commits", _commit_block(result, shown)),
        ("symbols", _changed_block("Symbols changed (lines added / removed, today's lines):", result.changed, max_symbols)),
        (
            "around",
            _changed_block("Changed around it (its callers and callees):", result.around, max_symbols)
            + _tests_line(result.tests_around, bool(result.around)),
        ),
        ("other files", _files_line(result.other_files)),
    ]
    cut = [name for name, block in blocks if block and not budget.add(block)]
    if cut:
        budget.force(f"(cut to fit {token_budget} tokens: {', '.join(cut)}; --json or a larger budget gives all)")
    return budget.text()


def _header(r: ChangesResult) -> str:
    assert r.window is not None and r.area is not None
    lines = [f"changes: {r.area.label}, since {r.window.label}"]
    if r.area.note:
        lines.append(f"({r.area.note})")
    if not (r.total_commits or r.changed or r.around or r.tests_around or r.other_files):
        lines.append("Nothing changed in that window.")
    return "\n".join(lines)


def _commit_block(r: ChangesResult, shown: list[CommitWhy]) -> str:
    if not r.total_commits:
        return ""
    folded = sum(1 for c in r.commits if c.mechanical)
    head = f"{r.total_commits} commit{'' if r.total_commits == 1 else 's'} touched it"
    head += (f" ({folded} mechanical folded)" if folded else "") + (", newest first:" if shown else ".")
    return "\n".join([head, *(line for c in shown for line in _commit_lines(c))])


def _commit_lines(c: CommitWhy) -> list[str]:
    """A commit's line (its PR when the subject does not name it), and the first reason its message gives."""
    pr = f" (#{c.pr})" if c.pr and f"#{c.pr}" not in c.subject else ""
    return [f"  {c.short} {c.date} {c.author}  {c.subject}{pr}", *(f"      {reason}" for reason in c.reasons[:1])]


def _changed_block(head: str, rows: list[Changed], limit: int) -> str:
    if not rows:
        return ""
    lines = [head]
    for c in rows[:limit]:
        what = f"new (+{c.added})" if c.new else f"+{c.added} -{c.removed}"
        rel = f"{c.relation} " if c.relation else ""
        lines.append(f"  {rel}{c.node.qualified}  {c.node.location}  {what}")
    if len(rows) > limit:
        lines.append(f"  ... and {len(rows) - limit} more")
    return "\n".join(lines)


def _tests_line(tests: int, after: bool) -> str:
    if not tests:
        return ""
    return ("\n" if after else "") + f"  ({tests} test{'' if tests == 1 else 's'} calling it changed too)"


def _files_line(files: list[tuple[str, str]]) -> str:
    if not files:
        return ""
    shown = ", ".join(f"{path} ({status})" for status, path in files[:8])
    more = f" and {len(files) - 8} more" if len(files) > 8 else ""
    return f"Other files changed: {shown}{more}"
