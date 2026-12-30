"""Completed agent answers, bound to the local inputs that produced them."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from importlib.metadata import distributions
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from code_intel.freshness.made_here import MadeHere, digest_of
from code_intel.freshness.revisions import LinkedState, make_state_dir
from code_intel.review import backend
from code_intel.review.llm import diff_text
from code_intel.review.scratch import ScratchDir
from code_intel.review.snapshot import (
    KEPT_GRAPHS,
    WORKTREE,
    git,
    lent_locks,
    links_of,
    read_listed,
    review_cache,
    tracked_at,
    working_files,
)
from code_intel.review.too_large import SCOPE_EXCLUSION, most_lines
from code_intel.review.whole import patch_attributes, patches, unread_notices
from pipeline.repo_files import RepoReads

if TYPE_CHECKING:
    from code_intel.review.model import Report

_NAME = re.compile(r"answer-[0-9a-f]{64}\.json")


def _version() -> str:
    """Fingerprint the installed program, including source installations and review data such as prices."""
    root = Path(__file__).resolve().parents[2]
    contents = hashlib.sha256()
    for package in ("code_intel", "pipeline"):
        for source in sorted((root / package).rglob("*")):
            if source.suffix in (".py", ".toml", ".json", ".yaml", ".yml", ".md", ".scm") and source.is_file():
                if "tests" not in source.relative_to(root).parts:
                    contents.update(os.fsencode(source.relative_to(root)) + b"\0" + bytes.fromhex(digest_of(source)))
    versions = sorted((dist.name or "", dist.version) for dist in distributions())
    contents.update(json.dumps(versions).encode())
    return contents.hexdigest()


def _codex() -> tuple[object, ...]:
    executable = shutil.which("codex")
    if executable is None:
        raise OSError("codex is unavailable")
    version = subprocess.run(
        [executable, "--version"],
        capture_output=True,
        timeout=5,
        check=True,
    ).stdout
    binary = Path(executable).stat()
    return (
        executable,
        hashlib.sha256(version).hexdigest(),
        (binary.st_dev, binary.st_ino, binary.st_mtime_ns, binary.st_size),
        backend._speed(),
        backend._codex_service(),
        str(backend._codex_home().resolve()),
        os.environ.get("OPENAI_BASE_URL"),
        os.environ.get("CODEX_OSS_BASE_URL"),
        os.environ.get("CODEX_OSS_PORT"),
    )


def _program(command: Sequence[str]) -> list[tuple[object, ...]]:
    """The words of a *command*, and each file or folder that one names by its whole path, also as ``--model=/path``, with all that it holds, as it is now: a program or a model that was
    exchanged gives other answers."""
    out = list[tuple[object, ...]]()
    for word in command:
        files = list[Path]()
        for path in map(Path, (word, word.partition("=")[2])):
            if path.is_absolute():
                files += [path] if path.is_file() else sorted(one for one in path.rglob("*") if one.is_file())
        out.append((word, [(str(one), (at := one.stat()).st_size, at.st_mtime_ns) for one in files]))
    return out


class Key(NamedTuple):
    name: str
    observed: str


def observed(diff: str, files: str = "") -> str:
    """Digest of the inputs the child can attest to from its actual snapshots."""
    return hashlib.sha256(json.dumps([diff, files]).encode()).hexdigest()


def _add_file(update: Callable[[bytes], None], name: str, digest: bytes) -> None:
    update(os.fsencode(name) + b"\0" + digest)


def observed_files(root: Path, files: list[str]) -> str:
    state = hashlib.sha256()
    for name in sorted(files):
        _add_file(state.update, name, bytes.fromhex(digest_of(root / name)))
    return state.hexdigest()


def key(
    repo: Path,
    report: Report,
    model: str,
    says: str,
    *,
    rules_off: Sequence[str] = (),
    decider: Sequence[str] = (),
) -> Key | None:
    """Identity of what the public agent can see. Nothing from provider config or source is stored in the answer filename."""
    try:
        text = diff_text(repo, report.base_sha, report.head_sha)
        attributes = patch_attributes(repo, report.base_sha, report.head_sha, patches(text))
        work = hashlib.sha256()
        modes = []
        if report.head_sha == WORKTREE:
            files = working_files(repo)
            for name in sorted(files):
                data = read_listed(repo, name, files, raw=True)
                if data is None:
                    return None
                file = repo / name
                mode = file.lstat().st_mode & 0o170111
                _add_file(work.update, name, hashlib.sha256(data).digest())
                modes.append((name, mode))
        tree = (report.base_sha, report.head_sha, modes)
        # git says nothing of these, and they decide which version of another crate a side has
        lent = [(sha, lent_locks(repo, set(tracked_at(repo, sha)))) for sha in (report.base_sha, report.head_sha)]
        locks = [
            ([(name, hashlib.sha256(data).hexdigest()) for name, data in found.items()], links_of(repo, sha) if found else [])
            for sha, found in lent
        ]
        seen = observed(text, work.hexdigest() if report.head_sha == WORKTREE else "")
        git_config = git(repo, "config", "--null", "--list", binary=True)
        assert isinstance(git_config, bytes)
        settings = {
            name: value for name, value in os.environ.items() if name.startswith(("CODE_INTEL_", "GIT_ATTR", "GIT_CONFIG", "GIT_DIFF"))
        }
        inputs = (
            str(repo),
            tree,
            locks,
            seen,
            attributes,
            most_lines(repo),
            tuple(sorted(set(rules_off))),
            says,
            model,
            _version(),
            _codex(),
            hashlib.sha256(git_config).hexdigest(),
            settings,
            _program(decider),
        )
        return Key(hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest(), seen)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def read(repo: Path, cache: Path, at: str) -> tuple[dict[str, Any], str] | None:
    path = cache / f"answer-{at}.json"
    try:
        if not _local(repo, cache) or path.is_symlink() or not path.is_file():
            return None
        data = path.read_bytes()
        if not MadeHere(repo).holds(str(path), hashlib.sha256(data).hexdigest()):
            return None
        stored = json.loads(data)
        answer, when = stored["answer"], stored["when"]
        datetime.fromisoformat(when)
        if not isinstance(answer, dict) or not _complete(answer) or not _inputs_still_hold(answer):
            return None
        with suppress(OSError):
            os.utime(path, follow_symlinks=False)
        return answer, when
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write(repo: Path, cache: Path, at: str, answer: dict[str, Any]) -> None:
    try:
        if not _complete(answer) or not _inputs_still_hold(answer):
            return
        if not _local(repo, cache):
            return
        make_state_dir(cache.parent)
        cache.mkdir(exist_ok=True)
        if not _local(repo, cache):
            return
        path = cache / f"answer-{at}.json"
        data = json.dumps({"when": datetime.now(UTC).isoformat(timespec="seconds"), "answer": answer}).encode()
        scratch = ScratchDir.create(cache)
        try:
            tmp = scratch.path / "answer"
            with tmp.open("xb") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write(data)
            MadeHere(repo).note(str(path), hashlib.sha256(data).hexdigest())
            tmp.replace(path)
        finally:
            scratch.remove()
        with os.scandir(cache) as entries:
            answers = sorted(
                (entry.stat(follow_symlinks=False).st_mtime_ns, entry.path)
                for entry in entries
                if _NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
            )
        for _, old in answers[:-KEPT_GRAPHS]:
            if old != str(path):
                with suppress(FileNotFoundError):
                    os.unlink(old)
    except (OSError, ValueError, KeyError, TypeError, LinkedState):
        pass


def _local(repo: Path, cache: Path) -> bool:
    return cache == review_cache(repo) and not cache.parent.is_symlink() and not cache.is_symlink()


def _complete(answer: dict[str, Any]) -> bool:
    advisory = answer.get("first") or []
    open_ = set(answer.get("open") or [])
    unread = answer.get("unread") or {}
    exclusions = unread_notices({path: why for path, why in unread.items() if not why.startswith(SCOPE_EXCLUSION)})
    return (
        isinstance(answer.get("cacheable"), str)
        and len(answer["cacheable"]) == 64
        and type(answer.get("steps")) is int
        and answer["steps"] > 0
        and all(isinstance(answer.get(field), list) for field in ("issues", "certain", "uses"))
        and all(not answer.get(field) for field in ("left", "problems"))
        and (bool(advisory) or open_.issuperset(exclusions))
        and not open_.difference(advisory, exclusions)
    )


def _inputs_still_hold(answer: dict[str, Any]) -> bool:
    notes = answer.get("cache_inputs")
    return (
        isinstance(notes, list)
        and len(notes) == 2
        and all(isinstance(side, dict) and not RepoReads.from_json(side).changed_folders(None, external_only=True) for side in notes)
    )
