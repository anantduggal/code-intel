"""The project's own docs on a change, as ``doc`` facts a model review cites (``review --docs-context``).

A change can be correct code and still go against what the project says its code is for: a contract a guide states,
a design an ADR records, an API a docstring promises. A reviewer who sees only the code cannot tell, so these facts
give the model the passages that name what the change touches, to judge its design as well as its behaviour.

- **Terms:** each changed symbol's qualified name, and its bare name when it is long enough not to match prose
  everywhere (the rule ``code-intel why`` uses for docs).
- **Where:** the repository's docs (Markdown, reST, text, AsciiDoc: README, guides, ADRs, changelogs) and the
  docstrings of the changed public Python functions and classes and of their modules, all read at the BASE. That is
  what the project said before the change, so a change cannot justify itself with its own doc edits (the diff shows
  those). Then any folder given as a docs root, searched the same way, for docs kept outside the repository.
- **What:** each mention widens to its paragraph, at most ``PASSAGE_LINES`` lines. Passages rank by how many terms
  they name, then by kind (design records first, changelogs last), at most ``PER_FILE`` from one file, ``MAX_DOCS``
  and ``CAP_CHARS`` in all.

Each passage is a :class:`~code_intel.review.facts.Fact` of kind ``doc`` with an id ``doc:path:line`` (the mention's
line) and the passage itself, so a verifier sees what was cited without re-reading. A doc shows intent, not a defect.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator, Sequence
from pathlib import Path

from code_intel.advanced.why import _DOC_GLOBS
from code_intel.review.checks import qual_of
from code_intel.review.facts import Fact
from code_intel.review.model import Report
from code_intel.review.snapshot import WORKTREE, git, working_files
from code_intel.review.sources import WorkingFiles, read_listed
from code_intel.review.word_search import lines_with

MAX_DOCS = 10  # doc facts kept; the block shows the first few (facts.DOC_ENTRIES)
CAP_CHARS = 6_000  # all passages together: about 1,500 tokens
PER_FILE = 2  # passages from one file, so one long guide or changelog does not fill the list
PASSAGE_LINES = 8  # lines of one passage, around its mention, within its paragraph
DOCSTRING_LINES = 12  # lines of one docstring: its summary and the contract that follows it
MAX_TERMS = 40  # names searched, the first changed symbols first
MIN_BARE = 8  # characters: a shorter bare name ("total") would match prose everywhere
MAX_DOC_BYTES = 1_000_000  # a file in a docs root larger than this is not read
_SUFFIXES = tuple(g.removeprefix("*") for g in _DOC_GLOBS)
_KIND_RANK = ((("adr", "decision", "design", "rfc"), 0), (("docs/", "guide", "readme"), 2), (("change", "release", "news", "history"), 3))
_DOCSTRING_RANK = 1  # after design records: a docstring is the contract of one symbol
_OTHER_RANK = 4
Ranked = tuple[tuple[int, int], Fact]  # ((-terms named, kind rank), the fact): sorts best first


def doc_facts(repo: Path, report: Report, roots: Sequence[Path] = ()) -> list[Fact]:
    """The passages of the project's docs, at the base, that name what *report*'s change touches, best first."""
    terms = search_terms(report)
    if not terms:
        return []
    rx = _words(terms)
    rev = report.base_sha if report.base_sha != WORKTREE else ""
    found = [
        *_repo_passages(repo, rev, terms, rx),
        *(p for root in roots for p in _root_passages(root, rx)),
        *_docstrings(report),
    ]
    return _select(found)


def search_terms(report: Report) -> list[str]:
    """The names to search docs for: each changed symbol's qualified name, and its bare name when that is specific."""
    out: dict[str, None] = {}
    for c in report.changed:
        qual, bare = qual_of(c.id), c.name
        for term in (qual if "." in qual else "", bare if len(bare) >= MIN_BARE else ""):
            if term:
                out[term] = None
    return list(out)[:MAX_TERMS]


def _repo_passages(repo: Path, rev: str, terms: list[str], rx: re.Pattern[str]) -> Iterator[Ranked]:
    """Passages of the repository's docs at *rev* (the working tree when empty) that name a term."""
    hits: dict[str, list[int]] = {}
    for path, line, _ in lines_with(repo, rev or WORKTREE, terms, *_DOC_GLOBS):
        hits.setdefault(path, []).append(line)
    files = working_files(repo) if hits and not rev else frozenset[str]()
    for path, found in hits.items():
        text = str(git(repo, "show", f"{rev}:{path}")) if rev else (read_listed(repo, path, files) or b"").decode(errors="replace")
        lines = text.splitlines()  # none of a file a link leads out to, though git searched it
        yield from _passages(path, lines, [n for n in found if n <= len(lines)], rx)


def _root_passages(root: Path, rx: re.Pattern[str]) -> Iterator[Ranked]:
    """Passages of the docs under a docs root, named ``<root folder>/<relative path>``; paths with a dot in front are skipped."""
    read = _Root(root)
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root)
        if not f.is_file() or f.suffix not in _SUFFIXES or any(p.startswith(".") for p in rel.parts) or f.stat().st_size > MAX_DOC_BYTES:
            continue
        lines = (read.file(rel) or b"").decode(errors="replace").splitlines()
        hits = [n for n, line in enumerate(lines, 1) if rx.search(line)]
        yield from _passages(f"{root.name}/{rel.as_posix()}", lines, hits, rx)


class _Root:
    """The files of a docs root as a review may read them. Whatever repository a file is in, this one or another: none that git ignores,
    and of a change that the user hides from git what git holds."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._listed: dict[Path, WorkingFiles] = {}

    def file(self, rel: Path) -> bytes | None:
        path = self.root / rel
        top = self._top(path.parent)
        if top is None:
            return path.read_bytes()
        if top not in self._listed:
            self._listed[top] = working_files(top)
        return read_listed(top, path.relative_to(top).as_posix(), self._listed[top])

    @staticmethod
    def _top(folder: Path) -> Path | None:
        """The top folder of the repository that *folder* is in."""
        return next((at for at in (folder, *folder.parents) if (at / ".git").exists()), None)


def _passages(path: str, lines: list[str], hits: list[int], rx: re.Pattern[str]) -> Iterator[Ranked]:
    """One passage per paragraph holding a hit, ranked by how many distinct terms it names, then by the file's kind."""
    done: set[tuple[int, int]] = set()
    for hit in hits:
        lo, hi = _paragraph(lines, hit)
        if (lo, hi) in done:
            continue
        done.add((lo, hi))
        passage = tuple((n, lines[n - 1]) for n in range(lo, hi + 1))
        named = sorted(set(rx.findall("\n".join(t for _, t in passage))))
        fact = f"the project's docs on {', '.join(named)}"
        kind = min((r for words, r in _KIND_RANK if any(w in path.lower() for w in words)), default=_OTHER_RANK)
        yield (
            (-len(named), kind),
            Fact(f"doc:{path}:{hit}", "doc", named[0] if named else "", path, hit, lines[hit - 1].strip()[:200], fact, passage=passage),
        )


def _paragraph(lines: list[str], hit: int) -> tuple[int, int]:
    """The 1-based line span of *hit*'s paragraph (between blank lines), at most ``PASSAGE_LINES`` lines around it."""
    lo = hi = hit
    while lo > 1 and lines[lo - 2].strip() and hit - lo + 1 < PASSAGE_LINES // 2:
        lo -= 1
    while hi < len(lines) and lines[hi].strip() and hi - lo + 1 < PASSAGE_LINES:
        hi += 1
    return lo, hi


def _docstrings(report: Report) -> Iterator[Ranked]:
    """The docstrings, at the base, of the changed public Python functions and classes that the base has, and of
    their modules."""
    ctx = report.context
    if ctx is None:
        return
    by_file: dict[str, set[str]] = {}
    for c in report.changed:
        if c.change != "added" and c.path.endswith(".py") and not c.name.startswith("_"):
            by_file.setdefault(c.path, set()).add(c.name)
    for path, names in by_file.items():
        lines = ctx.base.lines(path)
        try:
            tree = ast.parse("\n".join(lines))
        except (SyntaxError, ValueError):
            continue
        defs = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and n.name in names]
        for node, what in [(tree, "the module"), *((n, f"`{n.name}`") for n in defs)]:
            yield from _docstring(path, lines, node, what)


def _docstring(path: str, lines: list[str], node: ast.AST, what: str) -> Iterator[Ranked]:
    body = getattr(node, "body", [])
    first = body[0] if body else None
    if not (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str)):
        return
    lo, hi = first.lineno, min(first.end_lineno or first.lineno, first.lineno + DOCSTRING_LINES - 1)
    passage = tuple((n, lines[n - 1]) for n in range(lo, hi + 1) if n <= len(lines))
    summary = first.value.value.strip().split("\n", 1)[0][:200]
    yield (
        (-1, _DOCSTRING_RANK),
        Fact(f"doc:{path}:{lo}", "doc", what.strip("`"), path, lo, summary, f"the docstring of {what}, at the base", passage=passage),
    )


def _select(found: list[Ranked]) -> list[Fact]:
    """The best passages within the caps: most terms named first, then by kind, then by place; one fact per id."""
    out: dict[str, Fact] = {}
    per_file: dict[str, int] = {}
    used = 0
    for _, f in sorted(found, key=lambda r: (*r[0], r[1].path, r[1].line or 0)):
        size = sum(len(t) for _, t in f.passage)
        if f.id in out or per_file.get(f.path, 0) >= PER_FILE or used + size > CAP_CHARS:
            continue
        per_file[f.path] = per_file.get(f.path, 0) + 1
        used += size
        out[f.id] = f
    return list(out.values())[:MAX_DOCS]


def _words(terms: list[str]) -> re.Pattern[str]:
    """Whole-name matches of *terms*, longest first, not inside a longer dotted name."""
    return re.compile("|".join(rf"(?<![\w.]){re.escape(t)}(?!\w)" for t in sorted(terms, key=len, reverse=True)))
