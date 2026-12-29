"""The declarations of Go's standard library across builds. Only the installation supplies these files."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.metadata
import os
import stat
import sys
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.freshness.ask import _user_cache, private_cache
from pipeline.languages.go_kept import Item, as_text, key_of, of_text

if TYPE_CHECKING:
    from pipeline.languages.base import RepoCtx
    from pipeline.languages.go import FolderRead, GoPlugin


def _reader() -> bytes:
    """The same declarations can mean something different after a change to the reader or its grammar."""
    here = Path(__file__).parent
    root = here.parent.parent
    files = [
        *sorted(here.glob("go*.py")),
        here / "go_std.json",
        here / "queries/go.scm",
        here / "engine.py",
        here / "base.py",
        here / "cgo.py",
        root / "pipeline/source.py",
        root / "code_intel/constants.py",
        root / "code_intel/models.py",
    ]
    digest = hashlib.sha256(repr(sys.version_info).encode())
    for name in ("tree-sitter", "tree-sitter-go"):
        digest.update(importlib.metadata.version(name).encode() + b"\0")
    for file in files:
        digest.update(file.name.encode() + b"\0" + hashlib.sha256(file.read_bytes()).digest())
    return digest.digest()


def _publish(path: Path, data: bytes) -> None:
    """Readers see a complete record. Even a killed writer leaves at most one staging file, reclaimed by the next writer."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stage = path.parent / ".writing"
        stage.unlink(missing_ok=True)
        try:
            with os.fdopen(os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                out.write(data)
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)
    finally:
        os.close(directory)


class StandardLibrary:
    """One slot per package, replaced in place on an upgrade. No history of installations or projects."""

    def __init__(self, ctx: RepoCtx) -> None:
        self.roots = {ctx.root}
        if ctx.scan is not None:
            self.roots.update(ctx.scan.scanner.roots)
            if ctx.scan.config is not None:
                self.roots.update(repo.path for repo in ctx.scan.config.repos)

    @cached_property
    def _location(self) -> tuple[Path, bytes] | None:
        with contextlib.suppress(OSError, ValueError, RuntimeError, importlib.metadata.PackageNotFoundError):
            folder = private_cache(_user_cache(), "go-std", self.roots)
            if folder is not None and os.access(folder, os.W_OK | os.X_OK):
                return folder, _reader()
        return None

    def read(self, reader: GoPlugin, items: list[Item]) -> FolderRead:
        if self._location is None:
            return reader._parsed(items)
        folder, version = self._location
        name = items[0].ipath.encode()
        path = folder / hashlib.sha256(name).hexdigest()
        # Include the actual synthetic sources and ranks used for Given offsets, even in a long-lived process.
        key = version + key_of(items, {}).encode()
        with contextlib.suppress(OSError, ValueError, TypeError, LookupError, AttributeError, RecursionError, OverflowError):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077:
                data = path.read_bytes()
                text = data[32:]
                if data[:32] == hashlib.sha256(key + text).digest():
                    found = of_text(text.decode(), {i.path: i for i in items}, reader._same_answers, reader._node_before)
                    if found is not None:
                        return found

        read = reader._parsed(items)
        # Like other external modules, standard packages contribute tables but no graph nodes. Keep declaration order.
        for part in read.files:
            part.nodes.clear()
        with contextlib.suppress(OSError):
            text = as_text(read).encode()
            _publish(path, hashlib.sha256(key + text).digest() + text)
        return read
