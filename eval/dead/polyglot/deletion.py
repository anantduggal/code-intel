"""Grade deletions with a clean compiler and test run per mutation, never the tool under test."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from eval.dead.polyglot.declarations import Claim, locate, mentions

_SKIP = shutil.ignore_patterns(".git", "node_modules", "target", "dist", ".next", "*.tsbuildinfo", "coverage", ".code-intel")
Command = tuple[str, ...]


@dataclass(frozen=True)
class Verdict:
    """An unmatched declaration or failed baseline never counts as a safe deletion."""

    claim: Claim
    label: Literal["dead", "alive", "unsure", "unused_export"]
    reason: str


@dataclass(frozen=True)
class Checks:
    """Compiler and test commands run in order in a fresh checkout."""

    compile: tuple[Command, ...]
    tests: Command
    timeout: int = 120
    library: bool = False

    def __post_init__(self) -> None:
        if not self.compile or not all(self.compile) or not self.tests:
            raise ValueError("Both compile and test commands are required")

    def failure(self, root: Path) -> str | None:
        """Return the first failed command and its output tail for the audit log."""
        for command in (*self.compile, self.tests):
            result = subprocess.run(command, cwd=root, capture_output=True, timeout=self.timeout)
            if result.returncode:
                output = (result.stdout + result.stderr)[-1600:].decode(errors="replace")
                return f"{command[0]} exited {result.returncode}: {output}"
        return None


@contextmanager
def _workspace(repo: Path) -> Iterator[Path]:
    with TemporaryDirectory(prefix="delete-") as tmp:
        # Resolved once, like every path checked against it: a temporary folder can sit behind a symlink (macOS's
        # /var/folders is /private/var/folders), and an unresolved root makes every file look external.
        root = Path(shutil.copytree(repo, Path(tmp) / "repo", ignore=_SKIP, symlinks=True)).resolve()
        # Reject external source links before editing. Installed dependencies are shared read-only inputs.
        for path in root.rglob("*"):
            if path.is_symlink() and not path.resolve().is_relative_to(root):
                raise ValueError(f"External symlink: {path.relative_to(root)}")
        if (repo / "node_modules").is_dir():
            (root / "node_modules").symlink_to((repo / "node_modules").resolve(), target_is_directory=True)
        yield root


def _grade(root: Path, claim: Claim, checks: Checks) -> Verdict:
    path = (root / claim.file).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return Verdict(claim, "unsure", "missing or external source")
    source = path.read_bytes()
    symbol = locate(claim, source)
    if symbol is None:
        return Verdict(claim, "unsure", "unmapped declaration")
    path.write_bytes(source[: symbol.start] + source[symbol.end :])
    try:
        failure = checks.failure(root)
    except subprocess.TimeoutExpired:
        return Verdict(symbol.key, "unsure", "timeout")
    if failure:
        return Verdict(symbol.key, "alive", failure)
    if checks.library and symbol.public:
        return Verdict(symbol.key, "unused_export", "public library declaration")
    return _check_strings(root, symbol.key)


def _check_strings(root: Path, claim: Claim) -> Verdict:
    for candidate in root.rglob("*"):
        if candidate.is_file() and not candidate.is_symlink() and mentions(candidate, claim.name):
            return Verdict(claim, "unsure", f"string reference in {candidate.relative_to(root)}")
    return Verdict(claim, "dead", "compile and tests passed, no string references")


def _compiler_covers(repo: Path, file: str, checks: Checks) -> bool:
    """Require a diagnostic in this file after inserting a syntax error in a separate control."""
    with _workspace(repo) as root:
        path = (root / file).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return False
        # Preserve Go build constraints and package declarations. An extra closing brace is
        # invalid at top level in all three languages, even after a trailing line comment.
        with path.open("ab") as handle:
            handle.write(b"\n}\n")
        for command in checks.compile:
            try:
                result = subprocess.run(command, cwd=root, capture_output=True, timeout=checks.timeout)
            except subprocess.TimeoutExpired:
                return False
            if result.returncode:
                diagnostic = (result.stdout + b"\n" + result.stderr).decode(errors="replace")
                relative = re.escape(path.relative_to(root).as_posix())
                location = rf"^(?:\./|{re.escape(root.as_posix())}/)?{relative}[:(]"
                return result.returncode > 0 and re.search(location, diagnostic, re.MULTILINE) is not None
    return False


def grade(repo: Path, claims: list[Claim], checks: Checks) -> Iterator[Verdict]:
    """Require a green baseline, then isolate each deletion including all compiler outputs."""
    with _workspace(repo) as baseline:
        failure = checks.failure(baseline)
        if failure:
            raise RuntimeError(f"Baseline failed: {failure}")
    covered: dict[str, bool] = {}
    for claim in sorted(set(claims)):
        with _workspace(repo) as root:
            verdict = _grade(root, claim, checks)
        if verdict.label in {"dead", "unused_export"}:
            if claim.file not in covered:
                covered[claim.file] = _compiler_covers(repo, claim.file, checks)
            if not covered[claim.file]:
                verdict = Verdict(verdict.claim, "unsure", "compiler coverage unconfirmed for this file")
        yield verdict
