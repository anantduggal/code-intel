"""The repository's own rules for contributors, read from the BASE side of a change, and the ones a diff can be
checked against (``repo-rule-unmet``).

Maintainers write their review policy down: AGENTS.md / CLAUDE.md / .cursorrules / copilot instructions for agents,
CONTRIBUTING and the pull-request template for people. :func:`rule_files` finds them on one side of a review (the
base: a change cannot rewrite the rules it is judged by) with a hash per file, so every reviewer, model or not, can be
given the same text and a run can record what it was given. Most of that text needs a reader; three requirements
are common and checkable against the diff, and :func:`check_rule_requirements` checks them:

- tests: "add tests that fail without the change" -> the change edits code and adds or edits no test file;
- changelog: "add an entry in CHANGES" -> the change edits code and no changelog / news file;
- versionchanged: "add ``versionchanged`` entries" -> a public function is added or its parameters change and no
  added line says ``versionadded`` / ``versionchanged``.
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
from dataclasses import dataclass

from code_intel.models import NodeKind
from code_intel.review.checks import Context, is_test_path
from code_intel.review.model import Evidence, Finding
from code_intel.review.snapshot import Snapshot, tracked_at
from code_intel.review.sources import as_lines, read_text
from pipeline.doc_paths import is_docs

RULE = "repo-rule-unmet"
# Where repositories keep rules for contributors and agents (case-insensitive globs on repository paths)
RULE_FILES = (
    "agents.md",
    "claude.md",
    "rule.md",
    "rules.md",
    ".cursorrules",
    ".cursor/rules/*",
    "rules/*.md",
    "contributing*",
    "docs/contributing*",
    ".github/contributing*",
    ".github/copilot-instructions.md",
    ".github/instructions/*.md",
    ".github/pull_request_template.md",
    "pull_request_template.md",
    "docs/pull_request_template.md",
)
_REQUIREMENTS = {
    "tests": re.compile(r"\b(add|include|write)s?\b[^.\n]{0,40}\btests?\b", re.IGNORECASE),
    "changelog": re.compile(
        r"\b(CHANGES|CHANGELOG|HISTORY|NEWS)(\.\w+)?\b|\bchange ?log (entry|note)|\bnews (fragment|entry)",
    ),
    "versionchanged": re.compile(r"\bversion(changed|added)\b"),
}
_CHANGELOG = re.compile(r"^(changes|changelog|history|news)(\.\w+)?$|(^|/)(changelog\.d|changes|newsfragments)/", re.IGNORECASE)
_ITEM_START = re.compile(r"^\s*([-*+]|\d+[.)]|#+|<!--|-->)\s")


@dataclass(frozen=True)
class RuleFile:
    path: str
    sha256: str
    text: str


@dataclass(frozen=True)
class Requirement:
    kind: str  # tests | changelog | versionchanged
    path: str
    line: int
    sentence: str


def rule_files(snap: Snapshot) -> list[RuleFile]:
    """The rule files of one side of a review, in path order, each with the sha256 of its text.

    For a commit they are read from git, not from the snapshot's extracted files: ``export-ignore`` keeps paths
    such as ``.github/`` out of a source archive, not out of the repository's rules."""
    repo = snap.repo  # None for uncommitted work and for a folder: then the snapshot's own files are all there is
    paths = tracked_at(repo, snap.sha) if repo is not None else snap.files
    out = []
    for path in sorted(p for p in paths if any(fnmatch.fnmatch(p.lower(), g) for g in RULE_FILES)):
        text = (read_text(repo, snap.sha, path) or "") if repo is not None else "\n".join(snap.lines(path))
        out.append(RuleFile(path, hashlib.sha256(text.encode()).hexdigest(), text))
    return out


def requirements(files: list[RuleFile]) -> list[Requirement]:
    """The checkable requirements the rule files state: the first sentence of each kind, in file order."""
    found: dict[str, Requirement] = {}
    for f in files:
        lines = as_lines(f.text)
        for n, line in enumerate(lines, 1):
            for kind, rx in _REQUIREMENTS.items():
                if kind not in found and rx.search(line):
                    found[kind] = Requirement(kind, f.path, n, _item(lines, n - 1)[:200])
    return list(found.values())


def _item(lines: list[str], i: int) -> str:
    """The text of the list item or paragraph starting at line *i*, joined over the lines it wraps onto."""
    parts = [lines[i].strip(" -*#<>!")]
    for nxt in lines[i + 1 : i + 4]:
        if not nxt.strip() or _ITEM_START.match(nxt) or parts[-1].endswith((".", "!", "?", ":")):
            break
        parts.append(nxt.strip())
    return " ".join(parts)


def check_rule_requirements(ctx: Context) -> list[Finding]:
    """A finding per requirement of the base side's rule files that the change does not meet."""
    reqs = requirements(rule_files(ctx.base))
    code = _changed_code(ctx)
    if not reqs or not code:
        return []
    paths = set(ctx.added_by_file) | set(ctx.removed_by_file)
    unmet = {
        "tests": not any(is_test_path(p) for p in paths),
        "changelog": not any(_CHANGELOG.search(p) for p in paths),
        "versionchanged": bool(_public_signature_changes(ctx)) and not _says_version(ctx),
    }
    missed = [r for r in reqs if unmet[r.kind]]
    return [_finding(missed, *code[0])] if missed else []


def _changed_code(ctx: Context) -> list[tuple[str, int | None]]:
    """(path, anchor line) of the changed non-test functions, methods and classes on the head side."""
    out = []
    for sid in sorted(ctx.modified_ids | ctx.added_ids):
        n = ctx.hix.symbols[sid]
        if not is_test_path(n.file_path) and not is_docs(n.file_path):
            out.append((n.file_path, ctx.anchor_head(n)))
    return out


def _public_signature_changes(ctx: Context) -> list[str]:
    """Public functions and methods the change adds, or whose parameters it changes."""
    out = []
    for sid in sorted(ctx.added_ids | ctx.modified_ids):
        n = ctx.hix.symbols[sid]
        if n.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or is_test_path(n.file_path) or not ctx.hix.is_public(n):
            continue
        before = ctx.bix.symbols.get(sid)
        if before is None or (before.parameters or "") != (n.parameters or ""):
            out.append(sid)
    return out


def _says_version(ctx: Context) -> bool:
    """An added line mentions versionadded / versionchanged (a docstring or a doc page)."""
    for path, lines in ctx.added_by_file.items():
        text = ctx.head.lines(path)
        added = [t for n, t in enumerate(text, 1) if n in lines]  # a new file's "added lines" is the range 1..10**7
        if any("versionadded" in t or "versionchanged" in t for t in added):
            return True
    return False


_WHAT = {
    "tests": "adds or changes no test file",
    "changelog": "adds no changelog entry",
    "versionchanged": "changes a public signature and no added line says versionadded / versionchanged",
}


def _finding(missed: list[Requirement], path: str, line: int | None) -> Finding:
    """One note for the change: each requirement of the rule files it does not meet, quoted from its file."""
    kinds = [r.kind for r in missed]
    return Finding(
        rule=RULE,
        severity="info",
        confidence=0.5,
        title=f"The repository's rules ask for {', '.join(kinds)}; this change edits code and " + "; ".join(_WHAT[k] for k in kinds),
        message=" ".join(f"{r.path} (base branch) says: \u201c{r.sentence}\u201d" for r in missed),
        path=path,
        line=line,
        evidence=[
            Evidence(r.path, r.line, f"the repository's rule ({r.kind})", r.sentence, "LEFT", "rule file on the base side") for r in missed
        ],
        facts={"requirements": kinds, "rule_files": sorted({r.path for r in missed})},
    )
