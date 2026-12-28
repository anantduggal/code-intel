"""why(symbol): why the code is the way it is, as a short timeline in which every line cites a commit or a file:line.

Sources are read at query time. There is no build stage, so the build costs nothing more, and the next
answer already includes a new commit.

1. ``git log -L <start>,<end>:<path>`` lists every commit that changed the symbol's current lines; the oldest one
   introduced them. It is exact (the evaluation's oracle is the same command), so it is the default. Its cost grows
   with the file's history, so it runs under a timeout (``timeout_s``).
2. ``git blame`` of the same lines counts how many of today's lines each commit still owns. That count ranks the
   commits, and blame is the fallback when the history walk runs out of time. Blame runs in parallel with the walk,
   so the answer waits for the slower of the two, not their sum.
3. Commit messages give:
   - the PR: a squash subject "... (#123)", or the merge that brought the change into the first-parent history,
     titled "Merge pull request #123 ..." or "title (#123)";
   - issue and ticket references: "Fixed #12345 --" (Django's Trac convention), "fixes #201", gh-123, issue URLs;
   - the sentences that state a reason or a constraint ("because", "so that", "must not", "to avoid", ...).
4. Comments in and just above the symbol that say why: because / NOTE / HACK / WORKAROUND / XXX / TODO / FIXME.
5. Docs that mention the symbol: ``git grep`` over Markdown, reST, text and AsciiDoc files (ADRs, changelogs,
   guides).

Mechanical commits (formatters, typing passes, typo fixes, and the shas listed in ``.git-blame-ignore-revs``) are
kept, but folded into one line: they change lines without saying why. Blame also skips them (``--ignore-rev``), so
"today's lines" names the commit that last changed a line's meaning.

Git may fetch missing file contents in a partial clone. We do not request PR descriptions or review threads.
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET, Budget
from code_intel.advanced.gitutil import GitError, repo_top, run_git, run_git_bytes
from code_intel.advanced.history import History
from code_intel.advanced.resolve import (
    NodeInfo,
    Resolution,
    not_found_text,
    resolution_note,
    resolve,
)
from code_intel.review.sources import as_lines
from pipeline.doc_paths import DOC_SUFFIXES
from pipeline.languages.of_file import as_text_says
from pipeline.scan import leads_out
from search.text_repr import resolve_source_path

if TYPE_CHECKING:
    from code_intel.db import GraphStore

DEFAULT_TIMEOUT_S = 5.0
DEFAULT_MAX_COMMITS = 8
_MAX_IGNORED_REVS = 50
_MAX_NOTES = 6
_MAX_DOCS = 5
_MAX_REASONS = 2
_MAX_WALKED = 8  # per-commit merge lookups on a detached HEAD
_ABOVE = 6  # comment lines directly above a definition belong to it
_NULL_SHA = "0" * 40
_REC, _SEP = "\x1e", "\x1f"
#: The ``git log --format`` that ``parse_log`` reads: sha, author, author time, subject, body.
LOG_FORMAT = f"{_REC}%H{_SEP}%an{_SEP}%at{_SEP}%s{_SEP}%b"

_SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")
_MERGE_PR = re.compile(r"^Merge pull request #(\d+)")


def _pr_of_merge(subject: str) -> int | None:
    """The PR a merge commit's subject names: GitHub's default "Merge pull request #N from ...", or "title (#N)",
    the message GitHub writes when a repository merges with the pull request's title. On click 8.1.7, 40 of 605
    first-parent merges are of the second kind; before, the commits they brought in got no PR."""
    m = _MERGE_PR.match(subject) or _SQUASH_PR.search(subject)
    return int(m.group(1)) if m else None
_REFS = [
    # "Fixed #12345 --", "fixes #201", "Refs #1, #2", "close #9": the verb says it is an issue or ticket
    re.compile(r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?|refs?|see|ticket)\b:?\s+((?:#\d+(?:\s*,\s*|\s+and\s+)?)+)",
               re.IGNORECASE),
    re.compile(r"\b(gh-\d+)\b", re.IGNORECASE),
    re.compile(r"(https?://[^\s)>\]]+/(?:issues|pull|tickets?)/\d+)"),
]
_REASON = re.compile(
    r"\b(because|since (?:the|it|we|this|there)|so that|in order to|"
    r"to (?:avoid|prevent|allow|support|make sure|ensure|keep|preserve)|otherwise|instead of|rather than|"
    r"must(?: not)?|never|always|(?:does|do|did) not|don't|doesn't|can't|cannot|won't|"
    r"regression|backwards?[- ]compat\w*|workaround|deprecat\w*|security|vulnerab\w*|performance|"
    r"thread[- ]safe\w*|race condition|leak\w*|edge case|compatib\w*)\b",
    re.IGNORECASE,
)
_MECHANICAL = re.compile(
    r"^\s*(?:\[?(?:style|chore|lint|fmt|format)\]?\s*[:(]\s*)?(?:apply(?:ing)?\s+|run(?:ning)?\s+|use\s+)?"
    r"(?:black|isort|ruff|flake8|pyupgrade|prettier|autopep8|yapf|codespell|pre-commit|"
    r"re-?format\w*|formatting\b|lint(?:ing)?\b|"
    r"(?:fix(?:ed|es)?\s+)?typos?\b|(?:fix(?:ed|es)?\s+)?spelling|(?:trailing\s+)?whitespace|"
    r"update(?:d)? copyright|bump(?:ed)? (?:version|copyright)|"
    r"(?:add(?:ed|s)?\s+|improve(?:d)?\s+)?typ(?:e[ -]?hint\w*|e annotations?|ing\b(?: annotations?)?)|"
    r"type hinting|sort(?:ed)? imports|remove(?:d)? unused imports?)",
    re.IGNORECASE,
)
_NOTE = re.compile(
    r"\b(TODO|FIXME|HACK|XXX|NOTE|NB|WORKAROUND|WHY)\b|"
    r"\b(because|so that|otherwise|workaround|we can't|we cannot|don't|do not|must|never)\b",
    re.IGNORECASE,
)
_HASH_COMMENT = frozenset({".py", ".pyi", ".rb", ".sh", ".bash", ".zsh", ".yaml", ".yml", ".toml", ".r", ".pl", ".ex",
                           ".exs", ".cmake", ".mk"})
_DASH_COMMENT = frozenset({".sql", ".lua", ".hs", ".elm"})
_DOC_GLOBS = tuple(f"*{suffix}" for suffix in DOC_SUFFIXES)
_DOC_RANK = (("adr", 0), ("decision", 0), ("design", 1), ("rfc", 1), ("change", 2), ("release", 2), ("news", 2),
             ("history", 2), ("docs/", 3))


@dataclass
class CommitWhy:
    sha: str
    author: str
    date: str  # YYYY-MM-DD, author date (UTC)
    subject: str
    body: str = ""
    lines_today: int = 0
    in_history: bool = False  # listed by git log -L
    pr: int | None = None
    pr_via: str = ""  # "subject" (squash) | "merge" (the merge commit that brought it in)
    refs: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    mechanical: bool = False

    @property
    def short(self) -> str:
        return self.sha[:10]

    def as_dict(self) -> dict[str, Any]:
        return {"sha": self.sha, "author": self.author, "date": self.date, "subject": self.subject,
                "lines_today": self.lines_today, "in_history": self.in_history, "pr": self.pr, "pr_via": self.pr_via,
                "refs": self.refs, "reasons": self.reasons, "mechanical": self.mechanical}


@dataclass(frozen=True)
class CodeNote:
    path: str
    line: int
    tag: str  # TODO / HACK / NOTE / ... or "why" for a reason stated in prose
    text: str


@dataclass(frozen=True)
class DocMention:
    path: str
    line: int
    text: str


@dataclass
class WhyResult:
    query: str
    resolution: Resolution
    node: NodeInfo | None = None
    path: str = ""  # path inside the git repository
    start: int = 0
    end: int = 0
    mode: str = "none"  # history (git log -L) | blame (fallback) | file (file history) | none
    note: str = ""  # why the mode is not "history", or what failed
    commits: list[CommitWhy] = field(default_factory=list)  # newest first
    shown: list[CommitWhy] = field(default_factory=list)  # the ones the answer lists (PRs looked up for these)
    introduced: CommitWhy | None = None
    history_total: int = 0
    uncommitted_lines: int = 0
    code_notes: list[CodeNote] = field(default_factory=list)
    docs: list[DocMention] = field(default_factory=list)
    elapsed_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "symbol": self.node.as_dict() if self.node else None,
            "path": self.path, "lines": [self.start, self.end], "mode": self.mode, "note": self.note,
            "introduced": self.introduced.as_dict() if self.introduced else None,
            "commits": [c.as_dict() for c in self.commits], "shown": [c.sha for c in self.shown],
            "history_total": self.history_total,
            "uncommitted_lines": self.uncommitted_lines,
            "code_notes": [n.__dict__ for n in self.code_notes], "docs": [d.__dict__ for d in self.docs],
            "elapsed_ms": round(self.elapsed_ms, 1),
            "candidates": [c.as_dict() for c in self.resolution.candidates[:5]] if self.resolution.ambiguous else [],
        }


# ── message parsing ──────────────────────────────────────────────────────────────────────────────────────


def parse_refs(text: str) -> list[str]:
    """Issue / ticket references in a commit message, in order, without duplicates."""
    out: list[str] = []
    for rx in _REFS:
        for m in rx.finditer(text):
            for ref in re.findall(r"#\d+", m.group(1)) if m.group(1).startswith("#") else [m.group(1)]:
                if ref not in out:
                    out.append(ref)
    return out


def reasons(subject: str, body: str, limit: int = _MAX_REASONS) -> list[str]:
    """The sentences of a commit message that state a reason, a constraint or a decision (at most ``limit``)."""
    text = f"{subject}.\n\n{body}" if body.strip() else subject
    text = re.sub(r"(?m)^\s*(?:Signed-off-by|Co-authored-by|Co-Authored-By|Reviewed-by|Change-Id):.*$", "", text)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z`\"'(])|\n\s*\n|\n\s*[-*] ", text)
    out: list[str] = []
    for part in parts:
        sentence = " ".join(part.split()).strip(" -*")
        if len(sentence) < 12 or not _REASON.search(sentence) or sentence.rstrip(".") == subject.rstrip("."):
            continue
        out.append(sentence if len(sentence) <= 220 else sentence[:217].rstrip() + "...")
        if len(out) >= limit:
            break
    return out


# A Conventional Commits "style" type, with or without a scope or "!": the spec defines it as a change that does not
# affect the meaning of the code. Subjects such as "style(mcp): sort imports ..." or "style: format ratchet over ..."
# name no tool the keyword rule knows, so the type alone decides.
_STYLE_TYPE = re.compile(r"^\s*style(?:\([^)]*\))?!?\s*:", re.IGNORECASE)


def is_mechanical(subject: str) -> bool:
    return bool(_STYLE_TYPE.match(subject) or _MECHANICAL.match(subject))


def _date(epoch: str) -> str:
    try:
        return datetime.fromtimestamp(int(epoch), tz=UTC).strftime("%Y-%m-%d")
    except (ValueError, OverflowError, OSError):
        return ""


def _commit(sha: str, author: str, epoch: str, subject: str, body: str) -> CommitWhy:
    c = CommitWhy(sha=sha, author=author, date=_date(epoch), subject=subject.strip(), body=body.strip())
    m = _SQUASH_PR.search(c.subject) or _MERGE_PR.match(c.subject)
    if m:
        c.pr, c.pr_via = int(m.group(1)), "subject"
    c.refs = [r for r in parse_refs(f"{c.subject}\n{c.body}") if not (c.pr and r == f"#{c.pr}")]
    c.reasons = reasons(c.subject, c.body)
    c.mechanical = is_mechanical(c.subject)
    return c


def parse_log(out: str) -> list[CommitWhy]:
    """The commits in ``git log --format=LOG_FORMAT`` output, each with its PR, issue refs, reasons and whether it is
    mechanical (one reading of a commit for every tool that lists commits)."""
    commits = []
    for rec in out.split(_REC):
        fields = rec.split(_SEP)
        if len(fields) < 5 or len(fields[0].strip()) != 40:
            continue
        # git log -L prints the diff after the format unless -s; drop anything after a "diff --git" line anyway
        body = fields[4].split("\ndiff --git ", 1)[0]
        commits.append(_commit(fields[0].strip(), fields[1], fields[2], fields[3], body))
    return commits


def _parse_blame(lines: list[str]) -> tuple[dict[str, int], dict[str, tuple[str, str, str]], int]:
    """Lines owned per sha, (author, epoch, summary) per sha, and the number of uncommitted lines."""
    counts: dict[str, int] = {}
    info: dict[str, tuple[str, str, str]] = {}
    meta: dict[str, dict[str, str]] = {}
    current = ""
    for line in lines:
        if line.startswith("\t"):
            continue
        head = line.split(" ", 1)[0]
        if len(head) == 40 and all(ch in "0123456789abcdef" for ch in head) and line.count(" ") >= 2:
            current = head
            counts[current] = counts.get(current, 0) + 1
            meta.setdefault(current, {})
        elif current and " " in line:
            key, value = line.split(" ", 1)
            if key in ("author", "author-time", "summary") and key not in meta[current]:
                meta[current][key] = value
    uncommitted = counts.pop(_NULL_SHA, 0)
    meta.pop(_NULL_SHA, None)
    for sha, m in meta.items():
        info[sha] = (m.get("author", ""), m.get("author-time", ""), m.get("summary", ""))
    return counts, info, uncommitted


# ── git queries ──────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class _Repo:
    cwd: Path
    git_dir: Path | None = None  # a bare mirror (evaluation); then ``rev`` names the revision read
    rev: str | None = None
    reader: History | None = None

    def git(self, *args: str, timeout: float = 30.0) -> str:
        if self.reader:
            return self.reader.text(*args, timeout=timeout)
        return run_git(self.cwd, *args, timeout=timeout, git_dir=self.git_dir)

    def lines(self, *args: str, timeout: float = 30.0) -> list[str]:
        if self.reader:
            return as_lines(self.reader.read(*args, timeout=timeout).decode(errors="replace"))
        return as_lines(run_git_bytes(self.cwd, *args, timeout=timeout, git_dir=self.git_dir).decode(errors="replace"))

    @property
    def at(self) -> list[str]:
        return [self.rev] if self.rev else []


def _ignored_revs(repo: _Repo) -> set[str]:
    """Shas a project lists in .git-blame-ignore-revs (formatter passes): skipped by blame, folded in the timeline."""
    try:
        lines = repo.lines("show", f"{repo.rev or 'HEAD'}:.git-blame-ignore-revs", timeout=5)
    except GitError:
        return set()
    shas = {ln.split("#", 1)[0].strip() for ln in lines}
    return {s for s in shas if len(s) == 40 and all(ch in "0123456789abcdef" for ch in s)}


def _history(repo: _Repo, path: str, start: int, end: int, timeout: float) -> list[CommitWhy]:
    out = repo.git("log", f"-L{start},{end}:{path}", "-s", f"--format={LOG_FORMAT}", *(repo.at or ["HEAD"]),
                   timeout=timeout)
    return parse_log(out)


def _file_history(repo: _Repo, path: str, timeout: float, limit: int = 200) -> list[CommitWhy]:
    out = repo.git("log", "--follow", f"-n{limit}", f"--format={LOG_FORMAT}", *(repo.at or ["HEAD"]), "--", path,
                   timeout=timeout)
    return parse_log(out)


def _blame(repo: _Repo, path: str, start: int, end: int, ignored: set[str], timeout: float):
    args = ["blame", "--porcelain", f"-L{start},{end}"]
    for sha in sorted(ignored)[:_MAX_IGNORED_REVS]:
        args += ["--ignore-rev", sha]
    return _parse_blame(repo.lines(*args, *repo.at, "--", path, timeout=timeout))


def _bodies(repo: _Repo, shas: list[str]) -> dict[str, CommitWhy]:
    if not shas:
        return {}
    out = repo.git("log", "--no-walk=unsorted", f"--format={LOG_FORMAT}", *shas, timeout=15)
    return {c.sha: c for c in parse_log(out)}


def _uses_merge_prs(repo: _Repo) -> bool:
    try:
        out = repo.git("log", "--first-parent", "--merges", "-n1", "--format=%s", "-E", "--grep=^Merge pull request #",
                       r"--grep=\(#[0-9]+\)[[:space:]]*$", *(repo.at or ["HEAD"]), timeout=5)
    except GitError:
        return False
    return bool(out.strip())


@dataclass(frozen=True)
class _Facts:
    """What a call needs to know about the repository that changes only when HEAD moves."""

    ref: str | None  # the branch whose first-parent history PR merges are read from (None: detached, no fallback)
    ignored: frozenset[str]
    merge_prs: bool
    shallow: bool = False  # a shallow clone (the CI default) has no history before its depth


_FACTS: dict[tuple[str, str], _Facts] = {}


def _branch_ref(repo: _Repo) -> str | None:
    for args in (("symbolic-ref", "-q", repo.rev or "HEAD"), ("symbolic-ref", "-q", "refs/remotes/origin/HEAD")):
        try:
            ref = repo.git(*args, timeout=5).strip()
        except GitError:
            continue
        if ref.startswith("refs/"):
            return ref
    return None  # a detached HEAD with no origin/HEAD: PR numbers then come from squash subjects only


def _facts(repo: _Repo) -> _Facts:
    """Cached per process and per HEAD commit. Each fact costs a git call, and on click they cost more than the
    history walk itself (measured: 59 ms of a 215 ms call), so they are read once per HEAD rather than per call."""
    try:
        head = repo.git("rev-parse", "--verify", "-q", f"{repo.rev or 'HEAD'}^{{commit}}", timeout=5).strip()
    except GitError:
        head = ""
    key = (str(repo.git_dir or repo.cwd), head)
    facts = _FACTS.get(key)
    if facts is None:
        try:
            shallow = repo.git("rev-parse", "--is-shallow-repository", timeout=5).strip() == "true"
        except GitError:
            shallow = False
        facts = _Facts(_branch_ref(repo), frozenset(_ignored_revs(repo)), _uses_merge_prs(repo), shallow)
        _FACTS[key] = facts
    return facts


def _merge_prs(repo: _Repo, facts: _Facts, shas: list[str]) -> dict[str, int]:
    """sha -> the PR whose merge ("Merge pull request #N ..." or "title (#N)") brought it into the branch's
    first-parent history.

    One ``git name-rev`` names every sha relative to the branch, e.g. ``main~12^2~3``. name-rev prefers names
    with fewer merge steps, so the part before the first ``^`` (``main~12``) is the first-parent merge that brought
    the commit in. A name without ``^`` is on the first-parent chain itself: committed directly or squashed (its
    PR, if any, is in its own subject). This replaced a per-commit ``rev-list --ancestry-path`` + ``merge-base``
    pair that cost 103 ms per call on click; the answers are the same on the test history.
    """
    if not facts.merge_prs or not shas:
        return {}
    if not facts.ref:  # detached HEAD (a CI checkout): no branch to name from, so walk per commit (exact, slower)
        out = {}
        for sha in shas[:_MAX_WALKED]:
            pr = _merge_pr_walk(repo, sha)
            if pr:
                out[sha] = pr
        return out
    try:
        names = repo.git("name-rev", "--name-only", f"--refs={facts.ref}", *shas, timeout=10).split()
    except GitError:
        return {}
    via: dict[str, str] = {}
    for sha, name in zip(shas, names):
        if "^" in name and name != "undefined":
            via[sha] = name.split("^", 1)[0]
    merges = sorted(set(via.values()))
    if not merges:
        return {}
    try:
        subjects = repo.git("log", "--no-walk=unsorted", "--format=%s", *merges, timeout=10).splitlines()
    except GitError:
        return {}
    pr_of = {}
    for merge, subject in zip(merges, subjects):
        pr = _pr_of_merge(subject)
        if pr:
            pr_of[merge] = pr
    return {sha: pr_of[merge] for sha, merge in via.items() if merge in pr_of}


def merge_prs(cwd: str | Path, shas: list[str]) -> dict[str, int]:
    """sha -> the PR of the first-parent merge that brought it in, for many commits in one call.

    The rule is ``_merge_prs``'s, so the generated module pages (``code-intel docs``) and ``code-intel why`` give a
    commit the same PR, and a change to the rule reaches both. Commits not in ``cwd``'s history, or brought in by no
    PR merge, are left out of the answer."""
    repo = _Repo(Path(cwd))
    return _merge_prs(repo, _facts(repo), list(shas))


def _merge_pr_walk(repo: _Repo, sha: str) -> int | None:
    """The PR merge that brought ``sha`` into HEAD's first-parent history, without a branch ref to name from.

    It is the oldest first-parent merge that descends from ``sha``. ``--ancestry-path`` and ``--first-parent``
    cannot be combined for this: together they keep only first-parent descendants, and miss every commit that came
    in through a merge's second parent (84 of 405 shown commits on click). So the two sets are read separately and
    intersected.
    """
    head = repo.rev or "HEAD"
    try:
        desc = set(repo.git("rev-list", "--ancestry-path", "--merges", f"{sha}..{head}", timeout=5).split())
        chain = repo.git("rev-list", "--first-parent", "--merges", "--format=%s", f"{sha}..{head}", timeout=5)
    except GitError:
        return None
    lines = chain.splitlines()
    merges = [(lines[i].split()[1], lines[i + 1] if i + 1 < len(lines) else "")
              for i in range(len(lines)) if lines[i].startswith("commit ")]
    oldest = next((m for m in reversed(merges) if m[0] in desc), None)
    if oldest is None:
        return None
    pr = _pr_of_merge(oldest[1])
    if not pr:
        return None
    try:
        repo.git("merge-base", "--is-ancestor", sha, f"{oldest[0]}^1", timeout=5)
        return None  # the mainline had it before this merge: it was committed there directly
    except GitError:
        return pr


def _read_lines(repo: _Repo, disk: Path | None, path: str) -> list[str]:
    try:
        if repo.git_dir is not None or disk is None or not disk.is_file():
            return repo.lines("show", f"{repo.rev or 'HEAD'}:{path}", timeout=10)
        return as_lines(disk.read_bytes().decode(errors="replace"))
    except (OSError, GitError):
        return []


def _comment(line: str, ext: str) -> tuple[str, bool] | None:
    """(comment text, whole line?) for a source line, or None. The markers depend on the language, so that
    ``a * b`` or ``**kwargs`` in Python is not read as a comment."""
    s = line.strip()
    if ext in _HASH_COMMENT:
        markers: tuple[str, ...] = ("#",)
    elif ext in _DASH_COMMENT:
        markers = ("--",)
    else:
        markers = ("//", "#") if ext in ("", ".txt") else ("//",)
        if s.startswith(("/*", "*")) and not s.startswith("*/"):
            return s.lstrip("/*").removesuffix("*/").strip(), True
    for mk in markers:
        if s.startswith(mk):
            return s[len(mk):].lstrip(mk[0]).strip(), True
        at = s.find(f" {mk} ")  # a trailing comment: code  # text
        if at > 0:
            return s[at + len(mk) + 2:].strip(), False
    return None


def code_notes(lines: list[str], path: str, start: int, end: int) -> list[CodeNote]:
    """Comments that say why, inside lines ``start..end`` (1-based) or in the comment block right above them.

    Consecutive whole-line comments are read as one note (up to 4 lines), because a reason is often wrapped.
    """
    ext = Path(as_text_says(path, "\n".join(lines[:1]))).suffix.lower()
    lo = start
    while lo > 1 and start - lo < _ABOVE and (c := _comment(lines[lo - 2], ext)) and c[1]:
        lo -= 1
    out: list[CodeNote] = []
    i = lo
    last = min(end, len(lines))
    while i <= last:
        c = _comment(lines[i - 1], ext)
        if not c or not c[0]:
            i += 1
            continue
        first, parts = i, [c[0]]
        while c[1] and i < last and len(parts) < 4:
            nxt = _comment(lines[i], ext)
            if not nxt or not nxt[1] or not nxt[0]:
                break
            parts.append(nxt[0])
            i += 1
        joined = " ".join(parts)
        hit = _NOTE.search(joined)
        if hit:
            tag = hit.group(1).upper() if hit.group(1) else "why"
            out.append(CodeNote(path, first, tag, joined if len(joined) <= 200 else joined[:197] + "..."))
        i += 1
    return out[:_MAX_NOTES]


def _doc_term(node: NodeInfo) -> str | None:
    q = node.qualified
    if "." in q:
        return q
    return q if len(q) >= 8 else None  # a short bare name ("total") would match prose everywhere


def doc_mentions(repo: _Repo, node: NodeInfo, timeout: float = 5.0) -> list[DocMention]:
    term = _doc_term(node)
    if not term:
        return []
    try:
        lines = repo.lines("grep", "-n", "-I", "-F", "-w", "-e", term, *repo.at, "--", *_DOC_GLOBS, timeout=timeout)
    except GitError:
        return []  # git grep exits 1 when nothing matches
    hits = []
    for line in lines:
        if repo.rev and line.startswith(f"{repo.rev}:"):
            line = line[len(repo.rev) + 1:]
        parts = line.split(":", 2)
        if len(parts) < 3 or not parts[1].isdigit():
            continue
        text = " ".join(parts[2].split())
        hits.append(DocMention(parts[0], int(parts[1]), text if len(text) <= 160 else text[:157] + "..."))
    if not repo.at:  # git searches the work tree through a link to a folder
        outside = set(leads_out(repo.cwd, {d.path for d in hits}))
        hits = [d for d in hits if d.path not in outside]

    def rank(d: DocMention) -> tuple[int, str, int]:
        low = d.path.lower()
        return (min((r for key, r in _DOC_RANK if key in low), default=4), d.path, d.line)

    seen: dict[str, int] = {}
    out_hits = []
    for d in sorted(hits, key=rank):
        if seen.get(d.path, 0) >= 2:  # two mentions per file at most, so one long changelog does not fill the list
            continue
        seen[d.path] = seen.get(d.path, 0) + 1
        out_hits.append(d)
        if len(out_hits) >= _MAX_DOCS:
            break
    return out_hits


# ── the tool ─────────────────────────────────────────────────────────────────────────────────────────────


def _locate(node: NodeInfo, roots: dict[str, Path], git_dir: Path | None) -> tuple[Path, str, Path | None] | None:
    """(cwd for git, path inside the repository, file on disk) for the node's file."""
    disk = resolve_source_path(node.file_path, roots)
    if git_dir is not None:
        root = roots.get("", Path("."))
        return root, node.file_path, disk
    if disk is None:
        return None
    top = repo_top(disk if disk.exists() else disk.parent)
    if top is None:
        return None
    try:
        rel = disk.resolve().relative_to(top.resolve()).as_posix()
    except ValueError:
        return None
    return top, rel, disk


def _select(commits: list[CommitWhy], introduced: CommitWhy | None, limit: int) -> list[CommitWhy]:
    """At most ``limit`` substantive commits: the introducing one, then by today's lines, references and reasons."""
    subst = [c for c in commits if not c.mechanical]

    def score(c: CommitWhy) -> float:
        return c.lines_today + (6 if c.pr or c.refs else 0) + (4 if c.reasons else 0)

    chosen = {introduced.sha} if introduced and not introduced.mechanical else set()
    for c in sorted(subst, key=score, reverse=True):
        if len(chosen) >= limit:
            break
        chosen.add(c.sha)
    return [c for c in commits if c.sha in chosen]


def why(
    adapter: GraphStore,
    symbol: str,
    roots: dict[str, Path],
    *,
    max_commits: int = DEFAULT_MAX_COMMITS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    history: bool = True,
    git_dir: str | Path | None = None,
    rev: str | None = None,
) -> WhyResult:
    """Why ``symbol`` is the way it is: the commits that shaped its current lines, their PRs, issues and stated
    reasons, the why-comments in it and the docs that mention it.

    ``roots`` maps graph path prefixes to directories (``search.build.load_source_roots``). ``history=False`` skips
    the ``git log -L`` walk (blame only). ``git_dir`` / ``rev`` read a bare mirror at a revision instead of the
    work tree.
    """
    t0 = time.perf_counter()
    res = resolve(adapter, symbol)
    result = WhyResult(query=symbol, resolution=res)
    if not res.found or (res.ambiguous and not res.best):
        result.elapsed_ms = (time.perf_counter() - t0) * 1000
        return result
    node = res.best
    result.node = node
    gd = Path(git_dir) if git_dir is not None else None
    loc = _locate(node, roots, gd)
    if loc is None:
        result.note = f"{node.file_path} is not in a git work tree under the source roots"
        result.elapsed_ms = (time.perf_counter() - t0) * 1000
        return result
    cwd, path, disk = loc
    reader = History(cwd, path, max(10.0, timeout_s), gd, rev)
    repo = _Repo(cwd, gd, rev, reader)
    result.path = path
    whole_file = node.kind == "File" or not node.start_line or not node.end_line
    lines = _read_lines(repo, disk, path)
    start = 1 if whole_file else int(node.start_line or 1)
    end = max(1, len(lines)) if whole_file else int(node.end_line or start)
    if lines:
        end = min(end, len(lines))
    result.start, result.end = start, end

    facts = _facts(repo)
    ignored = set(facts.ignored)
    with ThreadPoolExecutor(max_workers=3) as pool:
        if whole_file:
            fut_hist = pool.submit(_file_history, repo, path, timeout_s) if history else None
        else:
            fut_hist = pool.submit(_history, repo, path, start, end, timeout_s) if history else None
        fut_blame = pool.submit(_blame, repo, path, start, end, ignored, max(timeout_s, 10.0))
        fut_docs = pool.submit(doc_mentions, repo, node)
        commits: list[CommitWhy] = []
        if fut_hist is not None:
            try:
                commits = fut_hist.result()
                result.mode = "file" if whole_file else "history"
            except GitError as exc:
                result.note = (f"the history walk stopped after {timeout_s:g} s; showing blame only" if exc.timed_out
                               else f"git log failed ({exc}); showing blame only")
        else:
            result.note = "history walk skipped; showing blame only"
        try:
            counts, info, result.uncommitted_lines = fut_blame.result()
        except GitError as exc:
            counts, info = {}, {}
            if not commits:
                result.note = f"git blame failed: {exc}"
        result.docs = fut_docs.result()
    if reader.failure:
        result.note = reader.failure

    by_sha = {c.sha: c for c in commits}
    for c in commits:
        c.in_history = result.mode == "history"
    missing = [sha for sha in counts if sha not in by_sha]
    if missing:
        try:
            bodies = _bodies(repo, missing)
        except GitError:
            bodies = {}
        for sha in missing:
            author, epoch, summary = info.get(sha, ("", "", ""))
            c = bodies.get(sha) or _commit(sha, author, epoch, summary, "")
            by_sha[sha] = c
            commits.append(c)
    for sha, n in counts.items():
        by_sha[sha].lines_today = n
    for c in commits:
        if c.sha in ignored:
            c.mechanical = True
    if commits and result.mode == "none":
        result.mode = "blame"
    commits.sort(key=lambda c: (c.date, c.in_history), reverse=True)
    result.history_total = len(commits)
    result.introduced = commits[-1] if commits else None

    shown = _select(commits, result.introduced, max_commits)
    found = _merge_prs(repo, facts, [c.sha for c in shown if not c.pr])
    for c in shown:
        if c.sha in found:
            c.pr, c.pr_via = found[c.sha], "merge"
    result.commits = commits
    result.shown = shown
    if facts.shallow:
        shallow_note = "shallow clone: commits older than its depth are missing (git fetch --unshallow)"
        result.note = f"{result.note}; {shallow_note}" if result.note else shallow_note
    result.code_notes = code_notes(lines, path, start, end) if lines else []
    result.elapsed_ms = (time.perf_counter() - t0) * 1000
    return result


# ── output ───────────────────────────────────────────────────────────────────────────────────────────────


def _tags(c: CommitWhy, introduced: bool) -> str:
    bits = []
    if c.pr:
        bits.append(f"PR #{c.pr}")
    if c.refs:
        bits.append("refs " + ", ".join(c.refs[:3]))
    if introduced:
        bits.append("introduced")
    if c.lines_today:
        bits.append(f"{c.lines_today} line{'s' if c.lines_today != 1 else ''} today")
    return f"  ({'; '.join(bits)})" if bits else ""


def format_why(result: WhyResult, *, token_budget: int = DEFAULT_TOKEN_BUDGET,
               max_commits: int = DEFAULT_MAX_COMMITS) -> str:
    res = result.resolution
    if not res.found:
        return not_found_text("the name", res)
    node = result.node
    if node is None:
        return not_found_text("the name", res)
    budget = Budget(token_budget)
    head = [f"# why: {node.qualified} [{node.kind}] {result.path or node.file_path}"
            + (f":{result.start}-{result.end}" if result.end and node.kind != "File" else "")]
    note = resolution_note("Symbol", res)
    if note:
        head.append(note)
    if not result.commits:
        head.append(result.note or "No commit touches these lines (new or untracked code).")
        budget.force("\n".join(head))
        return budget.text()
    intro = result.introduced
    if intro:
        verb = "Introduced" if result.mode in ("history", "file") else "Oldest commit that still owns a line"
        head.append(f'{verb} {intro.date} in {intro.short} "{intro.subject}" ({intro.author}).')
    how = {"history": "git log -L", "file": "git log --follow", "blame": "git blame"}.get(result.mode, result.mode)
    owners = sum(1 for c in result.commits if c.lines_today)
    count = f"{result.history_total} commit{'s' if result.history_total != 1 else ''}"
    if result.mode == "blame":
        line = f"{count} own today's lines ({how}; {result.elapsed_ms / 1000:.1f} s)."
    else:
        line = f"{count} changed {'this file' if result.mode == 'file' else 'these lines'} ({how}; " \
               f"{result.elapsed_ms / 1000:.1f} s); today's lines come from {owners} of them."
    head.append(line)
    if result.note:
        head.append(f"Note: {result.note.removesuffix('.')}.")
    if result.uncommitted_lines:
        head.append(f"{result.uncommitted_lines} line(s) are not committed yet.")
    budget.force("\n".join(head))

    shown = result.shown or _select(result.commits, intro, max_commits)
    blocks = ["\nChanges, newest first:"]
    for c in shown:
        block = f"- {c.date} {c.short} {c.subject}{_tags(c, c is intro)}"
        for r in c.reasons:
            block += f'\n    why: "{r}"'
        blocks.append(block)
    mech = [c for c in result.commits if c.mechanical]
    if mech:
        names = ", ".join(f"{c.short} {c.subject[:40]} ({c.date})" for c in mech[:3])
        blocks.append(f"- {len(mech)} mechanical: {names}{' ...' if len(mech) > 3 else ''}")
    rest = len(result.commits) - len(shown) - len(mech)
    if rest > 0:
        cmd = (f"git log --follow -- {result.path}" if result.mode == "file"
               else f"git log -L {result.start},{result.end}:{result.path}")
        blocks.append(f"+ {rest} more: {cmd}")
    for b in blocks:
        if not budget.add(b):
            break
    if result.code_notes:
        budget.add("\nIn the code:")
        for n in result.code_notes:
            if not budget.add(f"- {n.path}:{n.line} {n.tag}: {n.text}"):
                break
    if result.docs:
        budget.add("\nDocs that mention it:")
        for d in result.docs:
            if not budget.add(f"- {d.path}:{d.line} {d.text}"):
                break
    return budget.text()
