"""Find a build of another checkout. Git identifies candidates, never authenticates their files."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict
from urllib.parse import unquote

from code_intel.freshness.ask import _caches, _is_the_users
from code_intel.freshness.made_here import MANIFEST, _end_old, _git_folder, digests_of
from code_intel.freshness.revisions import DATABASE, GRAPHS_DIR, OLD_HUBS, Revision, RevisionStore, clone_or_copy
from code_intel.repo_top import _first_commits, _git
from pipeline.fingerprint import BuildManifest


def _private(repo: Path) -> Path | None:
    cache = next(iter(_caches()), None)
    if cache is None or not cache.is_absolute() or cache.resolve().is_relative_to(repo):
        return None
    notes = cache / "builds"
    notes.mkdir(mode=0o700, parents=True, exist_ok=True)
    for directory in (cache.parent, cache, notes):
        if not _is_the_users(directory) or directory.stat().st_mode & 0o022:
            return None
    return notes if not notes.stat().st_mode & 0o077 else None


def _keys(repo: Path, settings: str, common: Path, within: str) -> Iterator[str]:
    """Worktrees share one git folder. Clones share an origin, or name the original as theirs.
    For copies of a local repository with no remote, use the roots of its history."""

    def key(name: str) -> str:
        return hashlib.sha256(os.fsencode("\0".join((name, within, settings)))).hexdigest()

    yield key(str(common.resolve()))
    remote = (_git(repo, "config", "--get", "remote.origin.url") or "").strip()
    if remote:
        if remote.startswith("file://"):
            remote = unquote(remote.removeprefix("file://"))
        if os.path.isabs(remote):
            remote = str((Path(remote) / ".git").resolve())
        yield key(remote)
    else:
        for first in _first_commits(repo):
            yield key(first)


def _place(repo: Path) -> str:
    return hashlib.sha256(os.fsencode(repo)).hexdigest()


class _Note(TypedDict):
    path: str
    commit: str
    files: dict[str, str]
    config: str
    names: list[str]


def _names(notes: Path, place: str, config: str, keys: Iterator[str]) -> list[str]:
    """Only discovery needs Git. An ordinary update renews the same names until the remote changes."""
    if not config:
        return list(keys)
    local = next(keys)
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        previous = _read(notes / f"{local}-{place}")
        names = previous["names"]
        if previous["config"] == config and isinstance(names, list) and names[:1] == [local]:
            if all(re.fullmatch("[0-9a-f]{64}", name) for name in names):
                return names
    return [local, *keys]


def remember(repo: Path, settings: str, revision: Revision, files: dict[str, str]) -> None:
    """Publish only the digests taken in staging by the build that just succeeded."""
    if not settings or not revision.sha or not {DATABASE, MANIFEST} <= files.keys():
        return
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        notes = _private(repo)
        if notes is None:
            return
        path = revision.path.resolve()
        common, within = _git_folder(repo)
        if common is None:
            return
        # An include or worktree setting can change the origin without changing this file. Ask Git then.
        raw = (common / "config").read_bytes()
        elsewhere = re.search(rb"\[\s*include(?:if)?[\s.\]]|\bworktreeconfig\b", raw, re.IGNORECASE)
        config = "" if elsewhere else hashlib.sha256(raw).hexdigest()
        place = _place(repo)
        names = _names(notes, place, config, _keys(repo, settings, common, within))
        data = json.dumps(_Note(path=str(path), commit=revision.sha, files=files, config=config, names=names))
        for key in names:
            with tempfile.NamedTemporaryFile(dir=notes, delete=False) as tmp:
                tmp.write(data.encode())
            try:
                os.replace(tmp.name, notes / f"{key}-{place}")
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        _end_old(notes)


def _read(note: Path) -> _Note:
    if note.is_symlink() or not note.is_file() or note.stat().st_uid != os.getuid() or note.stat().st_mode & 0o077:
        raise ValueError("not a private build record")
    record: _Note = json.loads(note.read_bytes())
    if not isinstance(record, dict):
        raise ValueError("invalid build record")
    return record


def _record(note: Path) -> tuple[Path, str, dict[str, str]]:
    record = _read(note)
    source, files = Path(record["path"]), record["files"]
    if source.parent.name != GRAPHS_DIR or source.resolve() != source or not {DATABASE, MANIFEST, "build_options.json"} <= files.keys():
        raise ValueError("incomplete build record")
    return source, record["commit"], files


def _copy(note: Path, repo: Path, staging: Path) -> bool:
    source, commit, files = _record(note)
    # Copy exactly the listed files to an empty folder. Never open a database beside a journal from the checkout.
    for name in files:
        item = source / name
        if Path(name).is_absolute() or ".." in Path(name).parts or item.resolve() != item or not item.is_file():
            return False
        (staging / name).parent.mkdir(parents=True, exist_ok=True)
        clone_or_copy(item, staging / name)
    if digests_of(staging) != files:
        return False
    manifest = BuildManifest.load(staging)
    return manifest is not None and manifest.repo_root != str(repo) and manifest.be_commit_sha == commit


def _candidates(repo: Path, settings: str) -> Iterator[Path]:
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        notes = _private(repo)
        common, within = _git_folder(repo)
        if notes is not None and common is not None:
            for key in _keys(repo, settings, common, within):
                yield from sorted(notes.glob(f"{key}-*"), key=lambda p: p.stat().st_mtime_ns, reverse=True)


def take(repo: Path, settings: str, staging: Path) -> bool:
    """Only a verified bundle may become the starting point for a comparison with this checkout."""
    if not settings or any(staging.iterdir()):
        return False
    for note in _candidates(repo, settings):
        with contextlib.suppress(OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
            if _copy(note, repo, staging):
                # Verify the complete older bundle first. Even an unchanged checkout can publish this copy without rewriting search files.
                (staging / OLD_HUBS).unlink(missing_ok=True)
                return True
        # Keep the store's staging name and permissions. A later build collects the folder even after a crash.
        if any(staging.iterdir()):
            RevisionStore.discard(staging)
            staging.mkdir()  # if any rejected bytes remain, stop before starting another build
    return False
