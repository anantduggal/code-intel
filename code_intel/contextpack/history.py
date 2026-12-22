"""Cite past fixes to the candidate files, restricted to the indexed revision's ancestry."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from code_intel.advanced.gitutil import GitError, repo_top, run_git
from code_intel.advanced.why import is_mechanical, reasons


@dataclass(frozen=True)
class Fix:
    """A fix in the same file and the reason its author supplied, if any."""

    sha: str
    subject: str
    file: str
    reason: str
    matched_terms: tuple[str, ...]


def _fixes(log: str, paths: list[str], terms: set[str]) -> list[Fix]:
    fixes = []
    for entry in re.split(r"\x00(?=[0-9a-f]{40,64}\x00)", log):
        fields = entry.strip("\0").split("\x00", 3)
        if len(fields) != 4:
            continue
        sha, subject, body, changed = fields
        files = set(changed.removeprefix("\n").split("\x00"))
        path = next((p for p in paths if p in files), None)
        if path and not is_mechanical(subject) and re.search(r"\b(?:fix(?:ed|es)?|bug|regression|correct(?:ed)?)\b", subject, re.I):
            reason = next(iter(reasons(subject, body, limit=1)), "")
            shared = terms.intersection(re.findall(r"\w+", f"{subject} {reason}".lower()))
            fixes.append(Fix(sha, subject[:180], path, reason, tuple(sorted(shared))))
    # Surface the evidence for similarity. A shared file alone is a weaker match.
    return sorted(fixes, key=lambda f: -len(f.matched_terms))[:3]


def past_fixes(repo: Path, index: Path, paths: list[str], terms: set[str], *, frontend: bool = False) -> tuple[list[Fix], str]:
    """Show fixes touching a top file. Skip absent or mismatched history instead of walking unrelated HEADs."""
    if repo_top(repo) != repo.resolve():
        return [], "Local Git history unavailable."
    try:
        manifest = index / "manifest.json"
        revision = "fe_commit_sha" if frontend else "be_commit_sha"
        record = json.loads(manifest.read_text()) if manifest.exists() else {}
        built = record.get(revision)
        # Empty: built before the first commit, or a [[repos]] entry mounted at frontend/, whose commit is not recorded.
        recorded = built or (built == "" and (not frontend or record.get("frontend_root")))
        head = run_git(repo, "rev-parse", "HEAD").strip()
        if recorded and built != head:
            return [], "Graph revision differs from HEAD. Rebuild before consulting history."
        # Limit the walk even for a file without any fixes. NUL separators preserve spaces and tabs in paths.
        log = run_git(
            repo,
            "-c",
            "protocol.allow=never",
            "--literal-pathspecs",
            "log",
            "--no-merges",
            "-n",
            "40",
            "--format=%x00%H%x00%s%x00%b",
            "--name-only",
            "-z",
            head,
            "--",
            *paths,
            timeout=2,
        )
    except (GitError, OSError, ValueError):
        return [], "History unavailable or timed out."
    fixes = _fixes(log, paths, terms)
    return fixes, "" if fixes else "No fix subject found in recent local file history."
