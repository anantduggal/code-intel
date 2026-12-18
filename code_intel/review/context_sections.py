"""Context a reviewer fetches beyond the diff and its call graph: why the changed lines exist, which files usually
change with them, and which tests reach them.

Four sections of the reach context (:func:`code_intel.review.reach.reach_context`), each asked for by name
(``code-intel review --reach-sections history,cochange,tests``):

- ``history``: for each changed hunk of code (a file the review's graph indexes; docs and changelogs are not code), the
  newest commits that wrote its base lines, with date and subject. It is ``git blame`` past formatting commits (:func:`code_intel.review.describe.why_of_lines`); a pure insertion blames the
  base line it follows.
- ``cochange``: files the change does not touch that usually change with the code files it does (a changelog or docs
  edit in the change would pull in release files), ranked by Jaccard over the commits that touched them (the measure :mod:`pipeline.coupling` uses), each with its count and last date. A commit
  that touches more than ``BULK_FILES`` files (a rename or formatting sweep) says nothing about coupling and is left
  out; tests are left to the ``tests`` section.
- ``tests``: the tests that reach each changed function or method, by name (the graph's test selection).
- ``contracts``: the contract of each installed package function the change's added lines call (signature, docstring
  head, raise lines), read from the repository's own site-packages (:mod:`code_intel.review.package_contracts`); it
  has nothing to say unless the review was given the repository's packages (``--package-contracts``).

A further one, ``peers``, comes with ``code-intel review --peers`` (off until an A/B measures it) rather than by name,
built before the reach context (:mod:`code_intel.review.peers`): the contracts of the change's callees in the
repository, how other code calls them, and the other code that reads or writes the names it reads or writes. It is
recorded like the others.

Only the base's own history is read (``git log <base>``, its newest ``LOG_COMMITS`` non-merge commits), so nothing
after the base can leak in, and a folder snapshot (no git) gets neither history section. Each section is capped, so
it cannot crowd the code out of the budget it shares, and it records the files it names: the verifier counts a finding
in one of them as placed.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.review.checks import Context, is_test_path, qual_of
from code_intel.review.describe import Reason, why_of_lines
from code_intel.review.package_contracts import Packages, change_text
from code_intel.review.reach import changed_symbols
from code_intel.review.snapshot import WORKTREE, git

SECTIONS = ("history", "cochange", "tests", "contracts")  # the ones --reach-sections names
PEERS = "peers"  # the one --peers adds, built apart (code_intel.review.peers)
LABELS = {"history": "history", "cochange": "co-change", "tests": "tests", "contracts": "package contracts", PEERS: "peers"}
MAX_HUNKS = 8  # blamed hunks per review, in diff order; each is one git blame (more past formatting commits)
COMMITS_PER_HUNK = 3
HISTORY_GUARD_SECONDS = 120.0  # a hard safety only, never a budget (MAX_HUNKS is): past it no new hunk is blamed, logged
LOG_COMMITS = 1_000  # the newest non-merge commits at the base that co-change is read from
BULK_FILES = 50  # pipeline.coupling's cut: a commit touching more files is a sweep, not a coupling
MIN_CO_CHANGES = 2
TOP_PARTNERS = 3
MAX_SYMBOLS = 10  # changed functions listed in the tests section, the most called first
TESTS_PER_SYMBOL = 3
GIT_TIMEOUT = 20.0
_GIT_ERRORS = (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError)


@dataclass
class Section:
    """One section: its name, its text (empty when it has nothing to say), the files it names, whether the reach
    context's budget took it, and the seconds it took to build."""

    name: str
    text: str = ""
    files: set[str] = field(default_factory=set)
    shown: bool = False
    secs: float = 0.0


def parse(spec: str) -> tuple[str, ...]:
    """``"tests,history"`` -> ``("history", "tests")`` (in SECTIONS order); ValueError naming an unknown section."""
    asked = {s.strip() for s in spec.split(",") if s.strip()}
    unknown = sorted(asked - set(SECTIONS))
    if unknown:
        raise ValueError(f"unknown section {', '.join(unknown)}; choose from {', '.join(SECTIONS)}")
    return tuple(s for s in SECTIONS if s in asked)


def build(ctx: Context, names: tuple[str, ...], packages: Packages | None = None) -> list[Section]:
    """Each asked section, in the order asked, timed; one with nothing to say has empty text. *packages*: the
    repository's installed packages, for the ``contracts`` section (None: it has nothing to say)."""
    out = []
    for name in names:
        t0 = time.monotonic()
        section = contracts(ctx, packages) if name == "contracts" else _BUILDERS[name](ctx)
        section.secs = round(time.monotonic() - t0, 3)
        out.append(section)
    return out


def record(stats: dict, sections: list[Section]) -> None:
    """A report's ``stats["context_sections"]``: the sections shown, each one's seconds, and every file a shown section
    names, with that section's label (what the verifier reads)."""
    files: dict[str, str] = {}
    for s in sections:
        if s.shown:
            for path in sorted(s.files):
                files.setdefault(path, LABELS[s.name])
    stats["context_sections"] = {"shown": [s.name for s in sections if s.shown], "secs": {s.name: s.secs for s in sections}, "files": files}


# --- history: why the changed lines exist ------------------------------------------------------------------------


def history(ctx: Context) -> Section:
    """The newest commits that wrote each changed hunk's base lines (blame past formatting), with date and subject."""
    section = Section("history")
    repo = _base_repo(ctx)
    if repo is None:
        return section
    started = time.monotonic()  # the first MAX_HUNKS hunks are blamed whatever the clock says; only the guard stops early
    blamed: list[tuple[str, str, list[Reason]]] = []
    for path, label, lines in list(_hunks(ctx))[:MAX_HUNKS]:
        if time.monotonic() - started > HISTORY_GUARD_SECONDS:
            logging.getLogger(__name__).warning(
                "history: the safety guard stopped the blame after %.0f s, %d hunk(s) blamed", HISTORY_GUARD_SECONDS, len(blamed)
            )
            break
        try:
            blamed.append((path, label, why_of_lines(repo, ctx.base.sha, path, lines)))
        except _GIT_ERRORS:
            continue
    dates = _dates(repo, {r.sha for _, _, rs in blamed for r in rs})
    rows = [_history_row(path, label, rs, dates) for path, label, rs in blamed if rs]
    if rows:
        section.text = (
            "#### Why these lines exist: the newest commits that wrote each changed hunk "
            "(git blame at the base, past formatting commits)\n" + "\n".join(rows) + "\n"
        )
        section.files = {path for path, _, rs in blamed if rs}
    return section


def _hunks(ctx: Context) -> Iterator[tuple[str, str, list[int]]]:
    """(base path, a label, the base lines to blame) per hunk of each changed code file (indexed, not a test) the base
    has. A pure insertion has no base lines of its own: the line it follows stands for it."""
    code = set(ctx.bix.by_file)  # files the base graph holds symbols of
    for fd in ctx.diff.files:
        if fd.old_path is None or fd.old_path not in code or is_test_path(fd.old_path):
            continue
        for h in fd.hunks:
            lines = sorted(h.removed) or ([h.old_start] if h.old_start > 0 else [])
            if lines:
                where = f"base lines {lines[0]}-{lines[-1]}" if h.removed else f"the insertion after base line {lines[0]}"
                yield fd.old_path, where, lines


def _history_row(path: str, label: str, reasons: list[Reason], dates: dict[str, str]) -> str:
    newest = sorted(reasons, key=lambda r: (dates.get(r.sha, ""), r.sha), reverse=True)[:COMMITS_PER_HUNK]
    commits = "; ".join(
        f'{dates.get(r.sha, "?")} {r.sha[:8]} "{r.subject[:100]}"' + (" (formatting)" if r.mechanical else "") for r in newest
    )
    return f"- `{path}` {label}: {commits}"


def _dates(repo: Path, shas: set[str]) -> dict[str, str]:
    """sha -> its commit date (YYYY-MM-DD), in one git call."""
    if not shas:
        return {}
    try:
        out = str(git(repo, "show", "-s", "--format=%H %cs", *sorted(shas), check=False, timeout=GIT_TIMEOUT))
    except _GIT_ERRORS:
        return {}
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)


# --- co-change: files that usually change with these ---------------------------------------------------------------


@dataclass
class _Partner:
    path: str
    together: int  # commits that touched it and a changed file
    jaccard: float
    with_most: str  # the changed file it changed with most often
    last: str  # the newest of those commits' dates


def cochange(ctx: Context) -> Section:
    """The files outside the change that changed most with its code files in the base's recent history."""
    section = Section("cochange")
    repo = _base_repo(ctx)
    changed = set(ctx.diff.changed_paths())
    code = changed & (set(ctx.bix.by_file) | set(ctx.hix.by_file))  # files a graph holds symbols of
    if repo is None or not code:
        return section
    commits = _log(repo, ctx.base.sha)
    partners = _partners(commits, changed, code)
    present = _present(repo, ctx.base.sha, [p.path for p in partners[: TOP_PARTNERS * 4]])
    top = [p for p in partners if p.path in present][:TOP_PARTNERS]
    if top:
        section.text = (
            f"#### Files outside this change that usually change with it (the base's last {len(commits)} "
            "commits)\n"
            + "\n".join(
                f"- `{p.path}`: changed together {p.together} times (Jaccard {p.jaccard:.2f}), most with `{p.with_most}`, last {p.last}"
                for p in top
            )
            + "\n"
        )
        section.files = {p.path for p in top}
    return section


def _log(repo: Path, base: str) -> list[tuple[str, set[str]]]:
    """(date, files) of the base's newest LOG_COMMITS non-merge commits, newest first; sweeps over BULK_FILES left out."""
    try:
        out = str(
            git(
                repo,
                "log",
                "--no-merges",
                "--relative",
                "--format=%x00%cs",
                "--name-only",
                f"-n{LOG_COMMITS}",
                base,
                "--",
                check=False,
                timeout=GIT_TIMEOUT,
            )
        )
    except _GIT_ERRORS:
        return []
    commits = []
    for chunk in out.split("\x00")[1:]:
        lines = [ln.strip() for ln in chunk.splitlines() if ln.strip()]
        if lines and 1 <= len(lines) - 1 <= BULK_FILES:
            commits.append((lines[0], set(lines[1:])))
    return commits


def _partners(commits: list[tuple[str, set[str]]], changed: set[str], code: set[str]) -> list[_Partner]:
    """Files outside *changed* and outside tests that share at least MIN_CO_CHANGES commits with its *code* files, by
    Jaccard (shared commits over the commits that touched either side), then by count."""
    mine = [(date, files) for date, files in commits if files & code]
    total = Counter(f for _, files in commits for f in files)
    together: Counter[str] = Counter()
    pairs: defaultdict[str, Counter[str]] = defaultdict(Counter)
    last: dict[str, str] = {}
    for date, files in mine:
        for f in files - changed:
            if not is_test_path(f):
                together[f] += 1
                pairs[f].update(files & code)
                last.setdefault(f, date)  # newest first
    out = [_Partner(f, n, n / (len(mine) + total[f] - n), _most(pairs[f]), last[f]) for f, n in together.items() if n >= MIN_CO_CHANGES]
    return sorted(out, key=lambda p: (-p.jaccard, -p.together, p.path))


def _most(counts: Counter[str]) -> str:
    """The most counted name; a tie goes to the first by name (never to the order a set gave them)."""
    return min(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]


def _present(repo: Path, base: str, paths: list[str]) -> set[str]:
    """The paths the base still has (a partner deleted since is no context)."""
    if not paths:
        return set()
    try:
        out = str(git(repo, "ls-tree", "--name-only", base, "--", *paths, check=False, timeout=GIT_TIMEOUT))
    except _GIT_ERRORS:
        return set()
    return set(out.splitlines())


# --- tests: what runs the changed code -----------------------------------------------------------------------------


def tests(ctx: Context) -> Section:
    """The tests that reach each changed function or method (the most called first), and the ones no test reaches."""
    section = Section("tests")
    ix = ctx.hix
    funcs = sorted(
        (s for s in changed_symbols(ctx) if ix.symbols[s].kind in (NodeKind.FUNCTION, NodeKind.METHOD)), key=lambda s: (-ix.fan_in(s), s)
    )[:MAX_SYMBOLS]
    rows, untested = [], []
    for sid in funcs:
        found = ix.tests_reaching(sid, limit=TESTS_PER_SYMBOL + 1)
        name = f"`{qual_of(sid)}` ({ix.symbols[sid].file_path})"
        if not found:
            untested.append(name)
            continue
        shown = found[:TESTS_PER_SYMBOL]
        rows.append(f"- {name}: " + ", ".join(shown) + (", …" if len(found) > len(shown) else ""))
        section.files |= {t.split("::", 1)[0] for t in shown}
    if untested:
        rows.append("- no test reaches " + ", ".join(untested))
    if rows:
        section.text = "#### Tests that reach the changed functions\n" + "\n".join(rows) + "\n"
    return section


def contracts(ctx: Context, packages: Packages | None) -> Section:
    """The contracts of the installed package functions the change's added lines call
    (:mod:`code_intel.review.package_contracts`): signature, docstring head, raise lines. It names no file of the
    repository: the functions are not in it."""
    section = Section("contracts")
    text = change_text(ctx, packages) if packages is not None else ""
    if text:
        section.text = "#### The contracts of the installed package functions this change calls\n" + text + "\n"
    return section


def _base_repo(ctx: Context) -> Path | None:
    """The git repository whose history the base can read, or None (a folder snapshot, or no base commit)."""
    sha = ctx.base.sha
    if ctx.base.repo is None or not sha or sha == WORKTREE or sha.startswith("-"):
        return None
    return ctx.base.repo


_BUILDERS: dict[str, Callable[[Context], Section]] = {"history": history, "cochange": cochange, "tests": tests}
