"""Description vs diff: does the pull request say what it does, and does the code agree with what it says?

A reviewer reads the description first and the diff through it. A description that says "refactor, no behaviour
change" makes a reviewer skim; if the diff also breaks nine callers, the description has done harm. This module
reads the claims in a pull request's title and body (or the range's commit messages) and checks each one against the
diff and both graphs:

- ``description-contradiction``: a claim the change contradicts. "No behaviour change" / "non-breaking" vs broken
  calls, public API breaks, removed-but-used symbols, flipped conditions; the reader checks "docs only" / "tests only" against
  code whose syntax tree changed; "does not change X" vs a change to X.
- ``description-unclaimed-change``: a change with consequences (callers outside the diff, a public symbol, a hub)
  that the description never names. A warning when that change also has a graph finding of its own: that is the
  omission a reviewer most needs to hear about.
- ``description-claim-unmet``: "rename A to B" / "remove X" where the diff does not do it.
- ``description-tests``: "adds tests" with no test file in the diff; a named test that does not exist, or that
  reaches none of the changed code.
- ``description-why``: lines this change removes or rewrites came with a commit that gives a reason (a fix, a
  workaround, an issue number) and that the description does not name (Chesterton's fence). The commit comes from
  ``git blame`` on the base; :func:`why_of_lines` is the one place a richer why layer plugs in. The finding names the
  commit and its subject and quotes nothing else of its message: no word there says which lines a sentence is about.

Claims are extracted with patterns, not a model, so every finding quotes the sentence it comes from and a reader can
see why it fired. Coverage ("does the description name this change?") is deliberately lenient (any word of the text
that equals a symbol's name, its class or its file stem counts), because a false "you did not mention X" costs
trust, while the strict side (a claim the diff contradicts) is where the errors are.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import subprocess
import threading
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from struct import calcsize
from typing import Any, NamedTuple

from code_intel.blame import porcelain_owners
from code_intel.models import Node
from code_intel.review.checks import Context, _external_may_define, is_test_path, qual_of, span
from code_intel.review.listed import DEFS
from code_intel.review.model import Evidence, Finding, Report
from code_intel.review.own_code import drop_docstring
from code_intel.review.py_names import Place
from code_intel.review.snapshot import git
from code_intel.review.sources import as_lines, read_blob
from pipeline.source import parse_python

logger = logging.getLogger(__name__)

# Rules whose findings mean "behaviour changes for callers". A "no behaviour change" claim next to one is false.
BEHAVIOUR_RULES = {"broken-call", "removed-still-referenced", "member-became-value", "public-api-break", "override-drift", "logic-flip"}
# Rules whose findings mean "existing callers can break". A "non-breaking" claim next to one is false.
BREAKING_RULES = {"broken-call", "removed-still-referenced", "member-became-value", "public-api-break", "override-drift"}

MAX_UNCLAIMED = 8  # beyond this the description is not a summary of the change at all; one note says so
MAX_WHY = 5  # five reasons are enough to make the point

_NO_BEHAVIOUR = re.compile(
    r"\b(no|without|zero)\s+(functional|behaviou?ral|behaviou?r|user[- ](facing|visible)|semantic|logic)\s+changes?\b"
    r"|\bpure(ly)?\s+(a\s+)?refactor|\brefactor(ing)?[- ]only\b"
    r"|\bbehaviou?r\s+(is\s+|stays\s+|remains\s+)?(unchanged|the\s+same|identical|preserved)\b"
    r"|\b(should|does|do|will)\s*(not|n't)\s+change\s+(any\s+|the\s+)?behaviou?r\b",
    re.IGNORECASE)
_COMPAT = re.compile(
    r"\bnon[- ]?breaking\b|\bbackwards?[- ]compatible\b|\bno\s+(public\s+)?api\s+changes?\b"
    r"|\bno\s+breaking\s+changes?\b|\bfully\s+compatible\b|\bdoes\s*(not|n't)\s+break\b",
    re.IGNORECASE)
_DOCS_ONLY = re.compile(
    r"\b(docs?|documentation|docstrings?|comments?)[- ]only\b"
    r"|\bonly\s+(changes\s+|touches\s+|updates\s+|edits\s+)?(the\s+)?(docs|documentation|docstrings?|comments)\b",
    re.IGNORECASE)
_TESTS_ONLY = re.compile(r"\btests?[- ]only\b|\bonly\s+(adds\s+|changes\s+|touches\s+|updates\s+)?(the\s+)?tests\b",
                         re.IGNORECASE)
# Conventional-commit titles imply a scope; weaker than a sentence that says it, so lower confidence.
_TITLE_TYPE = re.compile(r"^\s*(?P<type>refactor|style|docs|test|tests|chore)(\([^)]*\))?!?:\s", re.IGNORECASE)
_NEGATIVE = re.compile(
    r"\b(does|do|will|should)\s*(not|n't)\s+(change|touch|modify|affect)\s+(?P<what>[^.;]+)"
    r"|\bno\s+changes?\s+to\s+(?P<what2>[^.;]+)"
    r"|(?P<what3>`[^`]+`)\s+(is|are|stays?|remains?)\s+(unchanged|untouched|as\s+is)",
    re.IGNORECASE)
_RENAME = re.compile(r"\brenam(?:e|es|ed|ing)\s+`?(?P<a>[A-Za-z_][\w.]*)`?\s+(?:to|->|→|as|into)\s+`?(?P<b>[A-Za-z_][\w.]*)`?",
                     re.IGNORECASE)
#: A sentence in which the change itself removes something: "Remove ...", "This change drops ...", "refactor: delete ...". Any other one
#: that has the word tells of something else: what a command does, what a message said, what was so before.
_REMOVE = re.compile(
    r"(?:\w+(?:\([^)]*\))?!?:\s+)?(?:(?:(?:this|the)\s+(?:change|commit|patch|pr|pull request)|this|we)\s+)?(?:(?:also|now)\s+)?"
    r"(?:remove[sd]?|delete[sd]?|drop(?:s|ped)?)\s+",
    re.IGNORECASE,
)
_KIND = r"(?:functions?|methods?|class(?:es)?|constants?|helpers?)"
#: What it removes: a name in code form that is the object, alone or with the kind of thing it is. In "the `strict` option" and "support
#: for `x`" something else is removed, and in "`x` from `__all__`" it goes from one place only.
_REMOVED = re.compile(
    rf"(?:the\s+)?(?:(?:old|unused|dead|deprecated|obsolete|private)\s+)?(?:{_KIND}\s+)?"
    rf"(?P<name>`[^`]+`|[A-Za-z_]\w*(?:\.\w+)*(?:\(\))?)(?:\s+{_KIND})?(?:\s*,\s*(?:and\s+)?|\s+and\s+|(?P<end>\s*(?:$|[.;:])|\s+(?:because|since)\b))",
    re.IGNORECASE,
)
_TESTS = re.compile(
    r"\b(adds?|added|adding|new|with|includes?|included|write|wrote|written)\s+(a\s+|an\s+|unit\s+|regression\s+|more\s+|"
    r"some\s+)?tests?\b|\btested\s+(by|in|with)\b|\bcovered\s+by\s+(a\s+)?tests?\b|\btests?\s+(added|included)\b",
    re.IGNORECASE)
#: A test file with its folders and what is named in it, another file of a test folder, or the name of a test alone. ``*`` can stand in them.
_TEST_NAME = re.compile(
    r"(?<![\w/.*-])(?:\./)?((?:[\w.*-]+/)*(?:test_[\w*]+|[\w*]+_test)\.py\b(?:::\w+)*)|\b(tests?/[\w/.-]+\.py\b(?:::\w+)*)|\b(test_[\w*]+)(?![\w*]|\.py)")
_REF = re.compile(r"(?<![\w&])#(\d{1,6})\b")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_REASON = re.compile(r"\b(fix(es|ed)?|bug|regression|workaround|work around|race|security|cve-\d|crash|leak|deadlock|"
                     r"edge case|compat(ibility)?|hotfix|revert|issue)\b", re.IGNORECASE)


@dataclass
class Claim:
    kind: str  # no-behaviour-change | non-breaking | does-not-change | rename | remove | tests
    sentence: str
    targets: list[str] = field(default_factory=list)  # code names the claim is about
    new_name: str = ""  # rename: the new name
    confidence: float = 0.9


@dataclass
class Description:
    text: str
    source: str  # "pull request" | "commit messages" | a file name
    claims: list[Claim] = field(default_factory=list)
    words: set[str] = field(default_factory=set)  # every identifier-like word, for coverage
    refs: set[str] = field(default_factory=set)  # issue / PR numbers it cites

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "claims": [asdict(c) for c in self.claims], "refs": sorted(self.refs)}


# ── reading a description ────────────────────────────────────────────────────


def _clean(text: str) -> str:
    """Drop what a description carries but does not claim: fenced code, HTML comments (unfilled PR templates), quoted
    replies, and checkbox lists left unticked."""
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">") and not re.match(r"\s*[-*]\s+\[ \]", ln)]
    return "\n".join(lines)


# A claim may appear in a quoted example. Keep the span opaque while matching claims,
# including sentence breaks inside it. An apostrophe in a word is not a quotation mark.
_QUOTATION = re.compile(
    r'"(?:\\.|[^"\\])*"|“[^”]*”'
    r"|(?<!\w)'(?:\\.|[^'\\]|'(?=\w))*'(?!\w)|‘(?:[^’]|’(?=\w))*’(?!\w)"
)


_OPENING = re.compile(r"""\\.|(?<!\w)'|["“‘]""")


def _outside_quotes(line: str) -> str:
    # Successful matches consume disjoint spans. A failed match has searched the
    # remaining line for that kind of closing mark, so never search for it again.
    exhausted: set[str] = set()
    parts: list[str] = []
    end = 0
    for token in _OPENING.finditer(line):
        mark = token[0]
        if token.start() < end or len(mark) > 1 or mark in exhausted:
            continue
        quote = _QUOTATION.match(line, token.start())
        if quote is None:
            exhausted.add(mark)
            continue
        # A quoted code name can be the target of an unquoted claim or a pytest selector.
        # Keep its marks, but leave compatibility wording such as “nonBreaking” opaque.
        inner = quote[0][1:-1]
        name = _WORD.fullmatch(inner.removesuffix("()")) and mentions(inner) and not _COMPAT.search(inner)
        parts.extend((line[end:quote.start()], quote[0] if name else "\ufffc" * len(quote[0])))
        end = quote.end()
    parts.append(line[end:])
    return "".join(parts)


def _sentences(text: str) -> Iterator[tuple[str, str]]:
    """Original sentence for evidence and the same positions outside quotations for automatic checks."""
    for line in _clean(text).splitlines():
        line = re.sub(r"^\s*([-*+]|\d+[.)])\s+", "", line).strip()
        if not line:
            continue
        plain = _outside_quotes(line)
        start = 0
        for boundary in re.finditer(r"(?<=[.!?])\s+(?=[A-Z`])", plain):
            yield line[start:boundary.start()], plain[start:boundary.start()]
            start = boundary.end()
        yield line[start:], plain[start:]


def sentences(text: str) -> list[str]:
    return [sentence for sentence, _ in _sentences(text)]


def mentions(sentence: str) -> list[str]:
    """Code names in a sentence: backticked spans first, then words shaped like code (``a_b``, ``a.b``, ``aB``,
    ``f()``). Plain English words are not claims about code."""
    out = [m.strip("()") for m in re.findall(r"`([^`]+)`", sentence)]
    bare = re.sub(r"`[^`]*`", " ", sentence)
    for m in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)(\(\))?", bare):
        w, call = m.group(1), m.group(2)
        if call or "_" in w.strip("_") or "." in w or re.search(r"[a-z][A-Z]", w):
            out.append(w)
    return [o for o in dict.fromkeys(out) if re.fullmatch(r"[\w./:-]+", o)]


def _removes(sentence: str) -> list[str]:
    """The code names that the sentence says the change removes. It is read as a whole or not at all: where one thing of a list is
    more than a name, what is said of it can be meant for all."""
    thing, out = _REMOVE.match(sentence), []
    while thing is not None:
        thing = _REMOVED.match(sentence, thing.end())
        name = mentions(thing["name"]) if thing is not None else []
        out += name
        if thing is None or not name:
            return []
        if thing["end"] is not None:
            return out
    return []


def _tests_named(sentence: str) -> list[str]:
    """The tests that it names, without the ``**`` of Markdown, which is a folder's name before a slash (``tests/**/test_api.py``); not one
    that breaks off, as ``test_go_<language>.py`` does for us."""
    names = ("".join(found) for found in _TEST_NAME.findall(re.sub(r"\*\*(?!/)", "", sentence)))
    return [name for name in names if not name.endswith("_")]


def _tests_of(ctx: Context, name: str) -> list[str]:
    """The tests of the head that *name* means, by their full names, as pytest reads one (``tests/test_api.py::TestCart::test_total``): the
    file first, then the class in it, then the test in that. A name without a file is looked for in all of them, and a file alone is
    itself. ``*`` stands for any letters, and ``**/`` for any folders or none."""
    file, *inside = name.split("::")
    if not file.endswith(".py"):
        return [_full_name(n) for known, nodes in ctx.hix.by_name.items() if fnmatchcase(known, name) for n in nodes if ctx.hix.is_test(n)]
    files = [path for path in ctx.head.files for way in {file, file.replace("**/", "")} if fnmatchcase(f"/{path}", f"*/{way}")]
    if not inside:
        return files
    if any("*" in part for part in inside):
        nodes = (n for path in files for n in ctx.hix.by_file.get(path, []))
        return [_full_name(n) for n in nodes if fnmatchcase(qual_of(n.id), ".".join(inside))]
    return [found for path in files if (found := _in_module(ctx, path, inside))]


def _full_name(n: Node) -> str:
    """As :func:`code_intel.advanced.tests_for.runner_id` writes it, by which the report lists the tests that reach the change."""
    return f"{n.file_path}::{qual_of(n.id).replace('.', '::') if n.file_path.endswith('.py') else n.name}"


def _in_module(ctx: Context, path: str, inside: list[str]) -> str:
    """The full name of what the file has under these names, "" for nothing: defined there or imported, in a class also from a base. What
    comes from a library, or can, is taken to be there: nobody has read it."""
    head, module = ctx.names, ctx.names.module(path)
    itself = "::".join([path, *inside])
    if module is None:
        return itself
    at = Place((module.tree,))
    read: ast.expr = ast.Name(inside[0], ast.Load())
    if head.is_library(module, read, at):
        return itself
    for name in inside[1:]:
        read = ast.Attribute(read, name, ast.Load())
    if home := head.home_of(module, read, at):
        around = [scope.name for scope in home.inside.scopes if isinstance(scope, DEFS)]
        return "::".join([home.module.path, *around, home.name])
    on = head.type_of(module, read.value, at) if isinstance(read, ast.Attribute) else None
    if on is None or on.what != "class":
        return ""
    bases = (base for c in (on.id, *ctx.hix.ancestors(on.id)) for base in ctx.hix.external_bases(c))
    return itself if any(_external_may_define(base, inside[-1]) for base in bases) else ""


def parse(text: str, source: str) -> Description:
    d = Description(text=text, source=source, words=set(_WORD.findall(_clean(text))), refs=set(_REF.findall(text)))
    for w in list(d.words):
        d.words.update(w.split("."))
    first = text.strip().splitlines()[0] if text.strip() else ""
    t = _TITLE_TYPE.match(first)
    if t:
        kind = {"refactor": "no-behaviour-change", "style": "no-behaviour-change"}.get(t.group("type").lower())
        if kind:
            d.claims.append(Claim(kind, first.strip(), confidence=0.6))
    for s, plain in _sentences(text):
        if _NO_BEHAVIOUR.search(plain):
            d.claims.append(Claim("no-behaviour-change", s))
        if _COMPAT.search(plain):
            d.claims.append(Claim("non-breaking", s))
        for m in _NEGATIVE.finditer(plain):
            what = m.group("what") or m.group("what2") or m.group("what3") or ""
            targets = mentions(what)
            if targets and not _NO_BEHAVIOUR.search(plain):
                d.claims.append(Claim("does-not-change", s, targets))
        for m in _RENAME.finditer(plain):
            d.claims.append(Claim("rename", s, [m.group("a")], new_name=m.group("b")))
        if targets := _removes(plain):
            d.claims.append(Claim("remove", s, targets, confidence=0.7))
        named = _tests_named(plain)
        if named or _TESTS.search(plain):
            d.claims.append(Claim("tests", s, named))
    return d


def from_event(path: str | Path) -> str:
    """Title and body of the pull request in a GitHub event payload ("" if it has none)."""
    try:
        pr = json.loads(Path(path).read_text()).get("pull_request") or {}
    except (OSError, ValueError):
        return ""
    return "\n\n".join(x for x in (pr.get("title") or "", pr.get("body") or "") if x)


def from_commits(repo: str | Path, base: str, head: str) -> str:
    """The commit messages of ``base..head`` (oldest first): the description of a change with no pull request."""
    out = _git_out(repo, "log", "--reverse", "--format=%B%x00", "--end-of-options", f"{base}..{head}")
    return "\n\n".join(m.strip() for m in out.split("\0") if m.strip())


def _git_out(repo: str | Path, *args: str, stdin: str | None = None, timeout: float = 30) -> str:
    """git's output, or "" when git fails: a description and the why of a line are best effort, never a reason for
    a review to fail."""
    try:
        return str(git(Path(repo), *args, stdin=stdin, timeout=timeout))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        logger.debug("git %s failed in %s", args[0] if args else "", repo, exc_info=True)
        return ""


# ── the why of touched lines ────────────────────────────────────────────────


class Commit(NamedTuple):
    subject: str
    body: str
    time: float
    day: str  # YYYY-MM-DD


def _argument_size(word: str) -> int:
    return len(os.fsencode(word)) + 1 + calcsize("P")


def _history_arg_budget() -> int:
    if os.name == "nt":
        return 32767  # CreateProcess command line limit
    environment = sum(_argument_size(f"{name}={value}") for name, value in os.environ.items())
    # Leave room for git's process wrapper, alignment, and environment changes.
    return (os.sysconf("SC_ARG_MAX") - environment) // 2


def _history_batches(fixed: tuple[str, ...], groups: Iterable[tuple[str, ...]]) -> Iterator[list[str]]:
    limit = _history_arg_budget() - sum(map(_argument_size, fixed))
    words: list[str] = []
    used = 0
    for group in groups:
        size = sum(map(_argument_size, group))
        if words and used + size > limit:
            yield words
            words = []
            used = 0
        words.extend(group)
        used += size
    if words:
        yield words


class Ancestry:
    """What git says of the history behind one commit, each thing asked once. A review has one, of its base, for all its checks
    (:meth:`code_intel.review.checks.Context.ancestry`); they run side by side, so one asks and the others wait for it."""

    def __init__(self, repo: str | Path, sha: str) -> None:
        self.repo, self.sha = Path(repo), sha
        self._asking = threading.RLock()
        self._commits: dict[str, Commit | None] = {}
        self._blamed: dict[tuple[str, ...], list[tuple[str, int]]] = {}
        self._lines: dict[str, int] = {}
        self._listed: frozenset[str] | None = None
        self._cut: frozenset[str] | None = None

    def commits(self, shas: Collection[str]) -> dict[str, Commit]:
        """Those of these commits that git can show, by their full sha. One without a date is as old as can be."""
        with self._asking:
            if asked := sorted(set(shas) - self._commits.keys()):
                command = ("show", "-s", "--ignore-missing", "--format=%H%x00%ct%x00%cs%x00%s%x00%b%x00")
                for batch in _history_batches(command, ((sha,) for sha in asked)):
                    said = iter(_git_out(self.repo, *command, *batch).split("\0"))
                    for sha, seconds, day, subject, body in zip(said, said, said, said, said, strict=False):
                        self._commits[sha.strip()] = Commit(subject.strip(), body, float(seconds or 0), day)
                    for sha in batch:
                        self._commits.setdefault(sha, None)
            return {sha: said for sha in shas if (said := self._commits[sha]) is not None}

    def blame(self, path: str, blocks: list[tuple[int, int]], ignored: Collection[str]) -> list[tuple[str, int]]:
        """(commit, line) for the lines of *blocks*, past the *ignored* commits. A block that begins behind the end of the file is left out:
        git refuses the others with it."""
        with self._asking:
            if path not in self._lines:
                self._lines[path] = _line_count(read_blob(self.repo, self.sha, path) or b"")
            last = self._lines[path]
            before = ("blame", "--porcelain", *(arg for c in sorted(ignored)[:_MAX_IGNORED] for arg in ("--ignore-rev", c)))
            after = (self.sha, "--", path)
            ranges = (("-L", f"{a},{b}") for a, b in blocks if a <= last)
            owners: list[tuple[str, int]] = []
            for batch in _history_batches(before + after, ranges):
                words = (*before, *batch, *after)
                if words not in self._blamed:
                    # Keep the single-range deadline and cap it at the review git runner's 120 s default.
                    out = _git_out(self.repo, *words, timeout=min(120, 15 * len(batch)))
                    self._blamed[words] = porcelain_owners(out)
                owners.extend(self._blamed[words])
            return owners

    @property
    def listed(self) -> frozenset[str]:
        """The formatting commits that the project itself lists."""
        with self._asking:
            if self._listed is None:
                self._listed = frozenset(_ignore_revs_file(self.repo, self.sha))
            return self._listed

    @property
    def cut(self) -> frozenset[str]:
        with self._asking:
            if self._cut is None:
                self._cut = frozenset(_cut_commits(self.repo))
            return self._cut


def _cut_commits(repo: str | Path) -> set[str]:
    """The commits a shallow clone's history starts at. Their parents are missing, so git blames them for every older
    line too. A repository's own first commit is none of them, though git lists it in a clone as deep as the history: the
    raw format shows the parents a commit was made with, there or not, and it has none."""
    listed = Path(repo, _git_out(repo, "rev-parse", "--git-path", "shallow", timeout=10).strip())
    if not listed.is_file() or not (cut := set(listed.read_text().split())):
        return set()
    raw = _git_out(repo, "log", "--no-walk", "--format=raw", *sorted(cut), timeout=10)
    return cut - {c[:40] for c in re.split(r"^commit ", raw, flags=re.MULTILINE) if c and "\nparent " not in c}


def _ignore_revs_file(repo: str | Path, sha: str) -> set[str]:
    """The commits *sha*'s ``.git-blame-ignore-revs`` lists that this clone has (an unknown one makes blame fail)."""
    text = _git_out(repo, "show", f"{sha}:.git-blame-ignore-revs", timeout=10)
    listed = sorted({s for ln in text.splitlines() if re.fullmatch(r"[0-9a-f]{40}", s := ln.split("#", 1)[0].strip())})
    if not listed:
        return set()
    have = _git_out(repo, "cat-file", "--batch-check", stdin="\n".join(listed) + "\n", timeout=10)
    return {p[0] for ln in have.splitlines() if len(p := ln.split()) == 3 and p[1] == "commit"}  # "<sha> commit <size>"


@dataclass
class Reason:
    sha: str
    subject: str
    refs: list[str]
    lines: list[int]
    stated: list[str] = field(default_factory=list)  # sentences of the message that give a reason
    mechanical: bool = False  # a formatter / typo / lint commit: it moved the lines, it does not say why
    past: list[str] = field(default_factory=list)  # formatting commits blame looked past to reach this one
    time: float = 0.0  # of the commit, in seconds
    day: str = ""  # YYYY-MM-DD

    @property
    def blame_fact(self) -> str:
        """How the owner was found: plain ``git blame`` names the formatting commits, so say which ones were looked
        past, and the claim can be checked."""
        return f"git blame: {self.sha[:8]}" + (f", past formatting {', '.join(p[:8] for p in self.past[:3])}" if self.past else "")

    @property
    def gives_a_reason(self) -> bool:
        """The commit says why: an issue it cites, a sentence that states a reason, or a fix-style subject."""
        return not self.mechanical and bool(self.refs or self.stated or _REASON.search(self.subject))


def why_of_lines(ancestry: Ancestry, path: str, lines: list[int], look_past_formatting: bool = True,
                 unknown: set[tuple[str, int]] | None = None) -> list[Reason]:
    """Which commits added these lines of *path* at the commit of *ancestry*, with their subjects and the issues they cite.

    ``git blame`` on the base side. With *look_past_formatting*, blame skips the shas in ``.git-blame-ignore-revs``
    and looks again past each commit that only reformats, so a line reaches the commit that wrote it. Each commit's
    message is read with the why layer's readers (:mod:`code_intel.advanced.why`), the ones ``code-intel why``
    uses: issue references, the sentences that state a reason, and whether the commit only reformats. (*path*, line) of
    those older than a shallow clone's history, which have no known commit, go into *unknown*."""
    return next(why_of_ranges(ancestry, [(path, lines)], look_past_formatting, unknown))


def why_of_ranges(
    ancestry: Ancestry,
    requests: list[tuple[str, list[int]]],
    look_past_formatting: bool = True,
    unknown: set[tuple[str, int]] | None = None,
) -> Iterator[list[Reason]]:
    """Group each file's blame, while handing each caller its own answer in the original order."""
    grouped: dict[str, list[tuple[int, list[int]]]] = defaultdict(list)
    for i, (path, lines) in enumerate(requests):
        if lines:
            grouped[path].append((i, lines))
    decided: dict[int, _LineOwners] = {}
    for i, (path, lines) in enumerate(requests):
        if not lines:
            yield []
            continue
        if pending := grouped.pop(path, None):
            blamed = _blame_file(ancestry, path, [ls for _, ls in pending], look_past_formatting)
            decided.update((key, owned) for (key, _), owned in zip(pending, blamed, strict=True))
        owned = decided.pop(i)
        if unknown is not None:
            unknown.update((path, line) for line in owned.unknown)
        yield _commit_reasons(ancestry, owned)


def _commit_reasons(ancestry: Ancestry, blame: _LineOwners) -> list[Reason]:
    # The why layer's own readers: ticket styles beyond "#N" (gh-N, "Fixed #N --", issue URLs), the sentences that
    # state a reason, and the commits that only reformat. Imported here, so a review that never reaches this check
    # does not load it.
    from code_intel.advanced.why import is_mechanical, parse_refs, reasons

    out = []
    said = ancestry.commits(blame.owners)
    for c, lns in blame.owners.items():
        if c not in said:
            continue  # git could not show the commit: there is no message to read a reason from
        subject, body, seconds, day = said[c]
        text = subject + "\n" + body
        refs = set(_REF.findall(text)) | {m.group(1) for r in parse_refs(text) if (m := re.search(r"(\d+)$", r))}
        out.append(
            Reason(
                c,
                subject,
                sorted(refs),
                sorted(lns),
                stated=reasons(subject, body),
                mechanical=is_mechanical(subject),
                past=sorted(blame.past.get(c, ())),
                time=seconds,
                day=day,
            )
        )
    return out


_MAX_REBLAME = 3  # formatting passes to look past (black, then ruff, then a typo sweep is already a deep case)
_MAX_IGNORED = 50  # --ignore-rev arguments per blame call


@dataclass
class _LineOwners:
    """Who wrote each line of one file at one commit.

    A formatter pass owns every line it touched, so plain blame answers "black" for much of a formatted file (a large share
    of a formatted repository's lines), and a reformat says nothing about why a line exists. So blame looks again past each
    commit that only reformats, and :attr:`past` records the ones it looked past: plain ``git blame`` names them,
    and the finding must say why it names another commit."""

    ignored: set[str]
    owners: dict[str, set[int]] = field(default_factory=dict)
    past: dict[str, set[str]] = field(default_factory=dict)  # commit -> the formatting commits looked past
    unknown: set[int] = field(default_factory=set)  # lines older than a shallow clone's history

    def look_past(self, fmt: set[str], lines: set[int], found: dict[int, str], cut: Collection[str]) -> bool:
        """Apply a batched reblame to this scope, preserving its own formatting provenance."""
        again = self.read(lines, found, cut)
        older = lines & self.unknown  # behind the formatting commit is where a shallow clone was cut
        if not again and not older:
            return False  # keep the formatting commits as owners
        through = fmt.union(*(self.past.get(c, ()) for c in fmt))  # black, then ruff: both were looked past
        reached = older.union(*again.values())
        for c in fmt:  # A line the second blame did not reach keeps its owner.
            self.owners[c] -= reached
            if not self.owners[c]:
                del self.owners[c]
        for c, lns in again.items():
            self.owners.setdefault(c, set()).update(lns)
            if c not in fmt:
                self.past.setdefault(c, set()).update(through)
        return True

    def read(self, lines: Iterable[int], found: dict[int, str], cut: Collection[str]) -> dict[str, set[int]]:
        """Give this scope only the lines it asked for, in the order of the file."""
        owners: dict[str, set[int]] = {}
        for line in sorted(lines):
            if (commit := found.get(line)) is None:
                continue
            if commit in cut:
                self.unknown.add(line)
            else:
                owners.setdefault(commit, set()).add(line)
        return owners


def _blame_file(ancestry: Ancestry, path: str, requests: list[list[int]], look_past: bool) -> list[_LineOwners]:
    from code_intel.advanced.why import is_mechanical  # Only history checks load the why layer.

    listed = ancestry.listed if look_past else frozenset()
    first = _blame_lines(ancestry, path, (ln for wanted in requests for ln in wanted), listed)
    cut = ancestry.cut if first else frozenset()
    groups = [_LineOwners(set(listed)) for _ in requests]
    for owners, lines in zip(groups, requests, strict=True):
        owners.owners = owners.read(lines, first, cut)
    if not look_past:
        return groups

    active = groups
    for _ in range(_MAX_REBLAME):
        formatting = {
            c
            for c, said in ancestry.commits({sha for group in active for sha in group.owners.keys() - group.ignored}).items()
            if is_mechanical(said.subject)
        }
        again: dict[frozenset[str], list[tuple[_LineOwners, set[str], set[int]]]] = defaultdict(list)
        for group in active:
            if fmt := (group.owners.keys() & formatting) - group.ignored:
                group.ignored.update(fmt)
                lines = {ln for c in fmt for ln in group.owners[c]}
                again[frozenset(group.ignored)].append((group, fmt, lines))
        active = []
        for ignored, batch in again.items():
            found = _blame_lines(ancestry, path, (ln for _, _, lines in batch for ln in lines), ignored)
            active.extend(owners for owners, fmt, lines in batch if owners.look_past(fmt, lines, found, cut))
        if not active:
            break
    return groups


def _blame_lines(ancestry: Ancestry, path: str, lines: Iterable[int], ignored: Collection[str]) -> dict[int, str]:
    return {line: sha for sha, line in ancestry.blame(path, _blocks(lines), ignored)}


def _line_count(data: bytes) -> int:
    """The lines of a file as git counts them: the last one may have no line end."""
    return data.count(b"\n") + (data[-1:] not in (b"", b"\n"))


def _blocks(lines: Iterable[int]) -> list[tuple[int, int]]:
    """Contiguous runs of *lines*, as (first, last)."""
    blocks: list[tuple[int, int]] = []
    for ln in sorted(set(lines)):
        if blocks and ln == blocks[-1][1] + 1:
            blocks[-1] = (blocks[-1][0], ln)
        else:
            blocks.append((ln, ln))
    return blocks


# ── checks ───────────────────────────────────────────────────────────────────


def _quote(c: Claim) -> Evidence:
    # The sentence goes in the note, not the snippet: every renderer shows the note (the GitHub review comment shows
    # only the note), and a description finding without its sentence does not say why it fired.
    return Evidence("(description)", None, f"the description says: \u201c{c.sentence[:200]}\u201d", "", "RIGHT", "description", True)


def _covered(d: Description, ctx, sid: str) -> bool:
    """Does the description name this symbol, its class, its file or its module? (lenient on purpose)."""
    node = ctx.hix.symbols.get(sid) or ctx.bix.symbols.get(sid)
    if node is None:
        return True
    qual = qual_of(sid)
    stem = Path(node.file_path).stem
    names = {node.name, qual, *qual.split("."), stem, node.file_path, Path(node.file_path).name}
    module = node.file_path.removesuffix(".py").replace("/", ".")
    return bool(names & d.words) or any(module.endswith(w) and "." in w for w in d.words)


def _resolve(ctx, name: str) -> list[str]:
    """Graph ids (base or head) whose name, qualified name or file a description's code name refers to."""
    leaf = name.rsplit(".", 1)[-1].removesuffix(".py")
    out = []
    for ix in (ctx.hix, ctx.bix):
        for n in ix.by_name.get(leaf, []):
            sid = n.id
            q = qual_of(sid)
            # `total`, `Cart.total` and `shop.pricing.Cart.total` all name Cart.total; `xtotal` does not
            if name in (leaf, q) or q.endswith("." + name) or name.endswith("." + q):
                out.append(sid)
    return list(dict.fromkeys(out))


def _ast_changed(ctx, path: str) -> bool:
    """Did the code of *path* change, docstrings and comments aside? Python: compare syntax trees without
    docstrings. Other files: any added or removed line that is not blank or a comment."""
    if ctx.head.is_python(path):
        trees = []
        for snap in (ctx.base, ctx.head):
            src = "\n".join(snap.lines(path))
            try:
                tree = parse_python(src)
            except SyntaxError:
                return True
            for n in ast.walk(tree):
                drop_docstring(n)
            trees.append(ast.dump(tree, include_attributes=False))
        return trees[0] != trees[1]
    texts = [ctx.head.line(path, ln) for ln in ctx.added_by_file.get(path, ())]
    texts += [ctx.base.line(path, ln) for ln in ctx.removed_by_file.get(path, ())]
    return any(code_line(t) for t in texts)


def code_line(text: str) -> bool:
    return bool(text.strip()) and not re.match(r"\s*(#|//|/\*|\*|--|<!--)", text)


_DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")


def scope_words(text: str, *, docs: bool, title: bool = True) -> list[str]:
    """Possible scope statements for the reader. Only the reader can tell what 'only' qualifies."""
    pattern = _DOCS_ONLY if docs else _TESTS_ONLY
    words = [s for s in sentences(text) if pattern.search(s) and s in text]
    if docs and title and (match := _TITLE_TYPE.match(text)) and match["type"].lower() == "docs":
        words.append(as_lines(text.strip())[0].strip())
    return words


def changed_outside_scope(ctx: Context, *, docs: bool) -> list[str]:
    paths = sorted(set(ctx.added_by_file) | set(ctx.removed_by_file))
    return [p for p in paths if not p.endswith(_DOC_SUFFIXES) and (docs or not is_test_path(p)) and _ast_changed(ctx, p)]


def check_description(report: Report, d: Description, repo: str | Path | None = None) -> list[Finding]:
    ctx = report.context
    if ctx is None:
        return []
    out: list[Finding] = []
    graph = [f for f in report.findings if f.source == "graph"]
    changed = [c for c in report.changed if not is_test_path(c.path)]
    paths = sorted(set(ctx.added_by_file) | set(ctx.removed_by_file))

    # 1. contradictions
    for c in d.claims:
        if c.kind in ("no-behaviour-change", "non-breaking"):
            rules = BEHAVIOUR_RULES if c.kind == "no-behaviour-change" else BREAKING_RULES
            against = [f for f in graph if f.rule in rules and f.severity in ("error", "warning")]
            if against:
                worst = "error" if any(f.severity == "error" for f in against) else "warning"
                what = "no behaviour change" if c.kind == "no-behaviour-change" else "nothing breaks"
                out.append(Finding(
                    rule="description-contradiction", severity=worst, confidence=0.9 * c.confidence + 0.05,
                    title=f"The description says {what}, but {len(against)} graph finding(s) say otherwise",
                    message="; ".join(f"`{f.rule}`: {f.title}" for f in against[:3])
                            + ("" if len(against) <= 3 else f"; and {len(against) - 3} more"),
                    path=against[0].path, line=against[0].line, side=against[0].side, symbol=against[0].symbol,
                    evidence=[_quote(c)] + [Evidence(f.path, f.line, f"{f.rule}: {f.title}", "", f.side, f.rule, True)
                                            for f in against[:6]],
                    suggestion="Correct the description (say what changes for callers), or change the code back.",
                    facts={"claim": c.kind},
                ))
        elif c.kind == "does-not-change":
            for t in c.targets:
                hit = [s for s in _resolve(ctx, t) if s in ctx.modified_ids | ctx.removed_ids | ctx.added_ids
                       or s in ctx.renamed or s in ctx.moved]
                files = [p for p in paths if p == t or p.endswith("/" + t)]
                if hit or files:
                    sym = hit[0] if hit else ""
                    node = (ctx.hix.symbols.get(sym) or ctx.bix.symbols.get(sym)) if sym else None
                    out.append(Finding(
                        rule="description-contradiction", severity="warning", confidence=0.85,
                        title=f"The description says `{t}` does not change, but the diff changes it",
                        message="", path=node.file_path if node else files[0],
                        line=(ctx.anchor_head(node) if node and sym in ctx.hix.symbols else None), symbol=sym,
                        evidence=[_quote(c)], suggestion="Correct the description or revert that change.",
                        facts={"claim": c.kind, "target": t},
                    ))

    # 2. claims the diff does not carry out
    for c in d.claims:
        if c.kind == "rename":
            old, new = c.targets[0], c.new_name
            renamed_ok = any(qual_of(b).rsplit(".", 1)[-1] == old.rsplit(".", 1)[-1]
                             and qual_of(h).rsplit(".", 1)[-1] == new.rsplit(".", 1)[-1] for b, h in ctx.renamed.items())
            still = [s for s in _resolve(ctx, old) if s in ctx.hix.symbols]
            added = [s for s in _resolve(ctx, new) if s in ctx.hix.symbols]
            if not renamed_ok and (still or not added):
                out.append(Finding(
                    rule="description-claim-unmet", severity="warning", confidence=0.75,
                    title=f"The description says `{old}` is renamed to `{new}`, but "
                          + (f"`{old}` still exists" if still else f"there is no `{new}`"),
                    message="", path=(ctx.hix.symbols[still[0]].file_path if still else paths[0] if paths else ""),
                    line=(ctx.hix.symbols[still[0]].start_line if still else None), symbol=still[0] if still else "",
                    evidence=[_quote(c)], suggestion="Finish the rename, or correct the description.",
                    facts={"claim": "rename", "old": old, "new": new},
                ))
        elif c.kind == "remove":
            for t in c.targets:
                ids = _resolve(ctx, t)
                if not ids:
                    continue  # not a symbol of this repository (a dependency, an option name, a file)
                kept = [s for s in ids if s in ctx.hix.symbols and s not in ctx.modified_ids]
                gone = [s for s in ids if s in ctx.removed_ids or s in ctx.renamed or s in ctx.moved]
                if kept and not gone:
                    n = ctx.hix.symbols[kept[0]]
                    out.append(Finding(
                        rule="description-claim-unmet", severity="warning", confidence=0.6,
                        title=f"The description says `{t}` is removed, but it is still there, unchanged",
                        message="", path=n.file_path, line=n.start_line, symbol=kept[0],
                        evidence=[_quote(c)], suggestion="Remove it, or correct the description.",
                        facts={"claim": "remove", "target": t},
                    ))

    # 3. tests
    test_files_changed = [p for p in paths if is_test_path(p)]
    reaching = set(report.tests_to_run)
    for c in d.claims:
        if c.kind != "tests":
            continue
        if not c.targets and not test_files_changed:
            out.append(Finding(
                rule="description-tests", severity="warning", confidence=0.7,
                title="The description says tests were added, but the diff changes no test file",
                message="", path=paths[0] if paths else "", line=None,
                evidence=[_quote(c)], suggestion="Add the tests, or correct the description.",
                facts={"claim": "tests"},
            ))
        for t in c.targets:
            named = _tests_of(ctx, t)
            if not named:
                out.append(Finding(
                    rule="description-tests", severity="warning", confidence=0.75,
                    title=f"The description names the test `{t}`, which is not in the repository after this change",
                    message="", path=paths[0] if paths else "", line=None, evidence=[_quote(c)],
                    suggestion="Add the test, or name the test that covers the change.", facts={"test": t},
                ))
            elif reaching and not t.endswith(".py") and not any(f"{r}::".startswith(f"{n}::") for r in reaching for n in named):
                out.append(Finding(
                    rule="description-tests", severity="info", confidence=0.5,
                    title=f"The test `{t}` that the description names does not reach the changed code in the graph",
                    message="Within 4 call hops, the graph finds no path from it to a changed symbol. It may test the "
                            "change indirectly (fixtures, subprocess, dynamic dispatch).",
                    path=paths[0] if paths else "", line=None, evidence=[_quote(c)], facts={"test": t},
                ))

    # 4. unclaimed changes with consequences
    findings_by_sym: dict[str, list[Finding]] = {}
    for f in graph:
        findings_by_sym.setdefault(f.symbol, []).append(f)
    if d.text.strip():
        candidates = []
        for s in changed:
            loud = [f for f in findings_by_sym.get(s.id, []) if f.severity in ("error", "warning")]
            if not (loud or s.public or s.hub or s.callers_outside_diff):
                continue
            if _covered(d, ctx, s.id):
                continue
            candidates.append((0 if loud else 1, -(s.callers or 0), s, loud))
        candidates.sort(key=lambda x: (x[0], x[1], x[2].path))
        for _, _, s, loud in candidates[:MAX_UNCLAIMED]:
            what = {"added": "adds", "removed": "removes", "modified": "modifies", "moved": "moves"}.get(s.change, "modifies")
            facts = [f"{s.callers} caller(s), {s.callers_outside_diff} outside the diff"] if s.callers else []
            facts += ["public"] if s.public else []
            facts += ["hub"] if s.hub else []
            out.append(Finding(
                rule="description-unclaimed-change", severity="warning" if loud else "info",
                confidence=0.8 if loud else 0.55,
                title=f"This change {what} `{qual_of(s.id)}` ({', '.join(facts) or 'has consequences'}); "
                      "the description does not mention it",
                message=("It also has graph findings: " + "; ".join(f"`{f.rule}`" for f in loud)) if loud else "",
                path=s.path, line=s.line, symbol=s.id,
                evidence=[Evidence(s.path, s.line, f"{s.change} here", "", "LEFT" if s.change == "removed" else "RIGHT",
                                   "diff + graph", True)],
                suggestion="Say in the description what changes here and why, so a reviewer looks at it.",
                facts={"callers": s.callers},
            ))
        if len(candidates) > MAX_UNCLAIMED:
            out.append(Finding(
                rule="description-unclaimed-change", severity="info", confidence=0.5,
                title=f"{len(candidates)} changes with callers or public reach are not mentioned in the description",
                message="The description may be describing a different change, or only part of this one.",
                path=paths[0] if paths else "", line=None,
            ))

    # 5. why: lines removed or rewritten here came with a commit that gives a reason and that the description does not name
    if repo is not None:
        out += _why(report, d, Path(repo))
    for f in out:
        f.source = "description"  # not a graph fact on its own: a claim checked against graph facts
    return out


def _why(report: Report, d: Description, repo: Path) -> list[Finding]:
    """``description-why``: lines this change removes came with a commit that gives a reason and that the description does not name."""
    out: list[Finding] = []
    # a fix that undoes-recent-fix already reports is one comment, not two
    seen: set[str] = {f.facts["commit"] for f in report.findings if f.rule == "undoes-recent-fix"}
    removed = list(_removed_lines(report))
    reasons = why_of_ranges(report.context.ancestry(repo), [(node.file_path, lines) for _, node, lines in removed])
    for (sid, node, _), owners in zip(removed, reasons, strict=True):
        for r in owners:
            if r.sha in seen or not r.gives_a_reason:
                continue  # a reformat says nothing about why; a commit with no reason has none to defend
            seen.add(r.sha)
            if set(r.refs) & d.refs or r.sha[:7] in d.text:
                continue  # the description already talks about that change
            out.append(_why_finding(report.context, sid, node, r))
            if len(out) >= MAX_WHY:
                return out
    return out


def _removed_lines(report: Report) -> Iterator[tuple[str, Node, list[int]]]:
    """(symbol id, its base node, its lines this change removes) for the modified and removed non-test symbols,
    the most called first."""
    ctx = report.context
    changed = [s for s in report.changed if s.change in ("modified", "removed") and not is_test_path(s.path)]
    for s in sorted(changed, key=lambda s: -(s.callers or 0)):
        node = ctx.bix.symbols.get(s.id)
        if node is None:
            continue
        a, b = span(node)
        lines = sorted(ln for ln in ctx.removed_by_file.get(node.file_path, ()) if a <= ln <= b)
        if lines:
            yield s.id, node, lines


def _why_finding(ctx: Context, sid: str, node: Node, r: Reason) -> Finding:
    blame = r.blame_fact
    return Finding(
        rule="description-why", severity="info", confidence=0.5, message="",
        title=f"`{qual_of(sid)}`: lines this change removes were added in {r.sha[:8]} \"{r.subject[:200]}\"",
        path=node.file_path, line=r.lines[0], side="LEFT", symbol=sid,
        evidence=[Evidence(node.file_path, ln, "removed line", ctx.base.line(node.file_path, ln).strip()[:160],
                           "LEFT", blame, True) for ln in r.lines[:3]],
        facts={"commit": r.sha, "refs": r.refs, "past_formatting": r.past},
    )
