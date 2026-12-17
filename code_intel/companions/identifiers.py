"""Find files in a fixed Git tree that share uncommon words with a visible edit."""

from __future__ import annotations

import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path

from code_intel.advanced.gitutil import DEFAULT_TIMEOUT_S, GitError, git_env, run_git

_WORD = re.compile(rb"\b[A-Za-z_][A-Za-z_0-9]{4,}\b")
_MAX_BYTES = 1_000_000
_BATCH_BYTES = 4 * _MAX_BYTES
_MAX_FILES = 32


def _edited_words(patch: str) -> set[bytes]:
    # Hunk headers often name the enclosing function. Diff headers can leak filenames.
    words: set[bytes] = set()
    in_hunk = False
    for line in patch.encode().splitlines():
        if line.startswith(b"diff --git "):
            in_hunk = False
        if line.startswith(b"@@ "):
            in_hunk = True
        if in_hunk and line.startswith((b"@@ ", b"+", b"-")):
            words.update(_WORD.findall(line))
    return words


def _batch(repo: Path, blobs: list[tuple[str, str, int]]) -> Iterator[tuple[str, bytes]]:
    request = "".join(oid + "\n" for _, oid, _ in blobs).encode()
    try:
        result = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=repo,
            env={**git_env(), "GIT_NO_LAZY_FETCH": "1"},
            input=request,
            capture_output=True,
            timeout=DEFAULT_TIMEOUT_S,
            check=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError("git cat-file timed out", timed_out=True) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git cat-file failed: {exc}") from exc
    stream = BytesIO(result.stdout)
    for path, oid, size in blobs:
        if stream.readline() != f"{oid} blob {size}\n".encode():
            raise GitError(f"Missing or unexpected Git blob {oid}")
        data = stream.read(size)
        if stream.read(1) != b"\n":
            raise GitError(f"Incomplete Git blob {oid}")
        if b"\0" not in data:
            yield path, data


def _contents(repo: Path, head: str, candidates: set[str]) -> Iterator[tuple[str, bytes]]:
    # Bound each cat-file response before asking Git to decompress the blobs.
    tree = run_git(repo, "ls-tree", "-lrz", "--full-tree", head, "--")
    blobs: list[tuple[str, str, int]] = []
    total = 0
    for item in tree.removesuffix("\0").split("\0"):
        info, _, path = item.partition("\t")
        if path not in candidates:
            continue
        mode, _, oid, length = info.split()
        if not mode.startswith("100") or int(length) > _MAX_BYTES:
            continue
        if total + int(length) > _BATCH_BYTES:
            yield from _batch(repo, blobs)
            blobs, total = [], 0
        blobs.append((path, oid, int(length)))
        total += int(length)
    if blobs:
        yield from _batch(repo, blobs)


def identifier_matches(repo: Path, head: str, candidates: set[str], *, edit: tuple[str, list[str]] | None = None) -> dict[str, int]:
    """Rank candidates by shared words in staged hunks or a replay's visible edits. Return counts in score order."""
    # A replay must restrict the diff to the visible files before inspecting any hunks.
    if edit is not None and not edit[1]:
        return {}
    revisions = ["--cached", head, "--"] if edit is None else [head, edit[0], "--", *edit[1]]
    patch = run_git(
        repo,
        "--literal-pathspecs",
        "diff",
        "--no-relative",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "-U0",
        *revisions,
    )
    words = _edited_words(patch)
    if not words:
        return {}
    files: dict[bytes, list[str]] = defaultdict(list)
    for path, data in _contents(repo, head, candidates):
        for word in words.intersection(_WORD.findall(data)):
            # Retain one extra path to mark this word as too common to count.
            if len(files[word]) <= _MAX_FILES:
                files[word].append(path)
    return _score(files)


def _score(files: dict[bytes, list[str]]) -> dict[str, int]:
    scores: dict[str, float] = defaultdict(float)
    counts: Counter[str] = Counter()
    for _, paths in sorted(files.items()):
        if len(paths) <= _MAX_FILES:
            counts.update(paths)
            for path in paths:
                scores[path] += 1 / len(paths)
    return {path: counts[path] for path in sorted(scores, key=lambda p: (-scores[p], p))}


def combine(baseline: list[str], tokens: list[str]) -> list[str]:
    """Keep the first two slots and any third choice both shortlists support."""
    baseline, tokens = baseline[:3], tokens[:3]
    if len(baseline) == 3 and baseline[2] in tokens:
        return baseline
    return list(dict.fromkeys(baseline[:2] + tokens + baseline[2:]))[:3]
