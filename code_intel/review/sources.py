"""Read source evidence after a review graph is built.

Changing how a line is retrieved cannot change graph rows. Keep this module
outside the tree cache signature so a reader fix costs no reanalysis.
"""

from __future__ import annotations

import atexit
import os
import subprocess
import threading
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import cached_property
from pathlib import Path
from typing import Self
from weakref import WeakKeyDictionary

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.review.children import Children, current, run_git, start_git
from pipeline.languages.of_file import LANGUAGE
from pipeline.repo_files import RepoReads, RepositoryFiles, folded
from pipeline.scan import _same_file, read_file
from pipeline.source import source_utf8

WORKTREE = "WORKTREE"


def converted_root(root: Path) -> Path:
    """Where a warm snapshot writes the files whose archive bytes differ from Git's blobs."""
    return root.with_name(root.name + ".converted")


class WorkingFiles(frozenset[str]):
    """The files of a working tree that a review reads. ``hidden``: those whose changes the user hides from git
    (:func:`code_intel.review.snapshot.hidden_files`)."""

    hidden: frozenset[str]
    _which: dict[tuple[int, int], str] | None

    def __new__(cls, files: Iterable[str], hidden: Iterable[str] = ()) -> Self:
        made = super().__new__(cls, files)
        made.hidden, made._which = frozenset(hidden), None
        return made

    def is_hidden(self, root: Path, name: str) -> str | None:
        """Which of the hidden files is read by *name*, None where that is none of them. A link leads to one, and a disk that takes ``VEND``
        for ``vend`` knows it by a name that git does not list: there the file itself says it. What git lists as a file of its own is one."""
        if name in self.hidden or not self.hidden:
            return name if name in self.hidden else None
        if name in self and not (root / name).is_symlink():
            return None
        if self._which is None:  # not by a hidden link: what it leads to is another file, which can be an open one
            own = (hidden for hidden in self.hidden if not (root / hidden).is_symlink())
            self._which = {it: hidden for hidden in own if (it := _identity(root / hidden)) is not None}
        it = _identity(root / name)
        return self._which.get(it) if it is not None else None


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_dev, found.st_ino


def stored(repo: Path, rel_path: str) -> bytes | None:
    """The bytes that git holds of a file of the working tree, without the changes of the disk."""
    said = run_git(["git", "cat-file", "blob", f":./{rel_path}"], cwd=repo)
    return said.stdout if said.returncode == 0 else None


def read_listed(root: Path, rel_path: str, files: Collection[str], *, raw: bool = False) -> bytes | None:
    """*rel_path*'s bytes in the working tree at *root*; None unless it is one of *files*, what git holds there or would
    take (:func:`code_intel.review.snapshot.tracked_worktree`), however the path is written. A model, a file of findings
    or a line of the change can name any file, and what is read is shown to a model: one that git ignores may hold a
    password. So may a change that the user hides from git: of such a file it is what git holds. Use *raw* for stored
    bytes instead of the parser's input."""
    name = os.path.relpath(os.path.join(root, rel_path), root)
    if name not in files:
        return None
    if isinstance(files, WorkingFiles) and (hidden := files.is_hidden(root, name)) is not None:
        data = stored(root, hidden)
    else:
        data = read_file(root, name)
    return data if raw or data is None else source_utf8(rel_path, data)


def one_line_end(text: str) -> str:
    """*text* with a line feed, and nothing else, at the end of a line, as git has it. A carriage return by itself is a character inside of a line, and
    is shown as one: taken for an end it puts the rest of a changed line at the left edge of a diff, where it passes for something else than changed
    text."""
    return text.replace("\r\n", "\n").replace("\r", "␍")


def as_lines(text: str) -> list[str]:
    """The lines of a file or a diff as git counts them. ``str.splitlines`` ends one at a form feed and at eight more characters, too."""
    lines = one_line_end(text).split("\n")
    return lines if lines[-1] else lines[:-1]


@dataclass
class Snapshot:
    """One side of a review: its graph plus the source text the checks quote."""

    ref: str
    sha: str  # commit sha, or WORKTREE
    # folder holding the files of this side: the repo for WORKTREE, or a copy of its files; for a ref a scratch folder, which is not
    # there where the graph came from the cache (:func:`code_intel.review.snapshot.laid_out` writes it)
    root: Path
    graph: KnowledgeGraph
    files: list[str] = field(default_factory=list)
    repo: Path | None = None  # the git repository, to read a file back once the scratch copy is gone
    copied: Path | None = None  # for WORKTREE: the repository, where the root is a copy, since the user hides changes from git
    hidden: frozenset[str] = frozenset()  # ... in these files
    kept: bool = False  # for WORKTREE: the root is a copy that stays as long as it is asked, and what is edited meanwhile is not in it
    asked: RepoReads = field(default_factory=RepoReads, repr=False)  # the files besides its source that decided links
    languages: frozenset[str] | None = None  # the language plug-ins that read it, where the build has noted them
    refused: tuple[str, ...] = ()  # files that are not in it, for the disk cannot hold their names
    # None means the regular root holds the files. A cached side writes these paths beside that root instead.
    converted: frozenset[str] | None = None
    judged: bool = False  # its graph says who is dead: see :meth:`code_intel.review.snapshot.SnapshotBuilder.at`
    _lines: dict[str, list[str]] = field(default_factory=dict, repr=False)
    _known: frozenset[str] | None = field(default=None, repr=False, compare=False)  # self.files, to test membership

    def lines(self, rel_path: str) -> list[str]:
        """Source lines of a file of this side ([] when it is absent or unreadable)."""
        if rel_path not in self._lines:
            self._lines[rel_path] = as_lines(self.source(rel_path).decode("utf-8", errors="replace"))
        return self._lines[rel_path]

    def language(self, path: str | None) -> str | None:
        """What a file of this side without an ending is written in, as the build read its first line."""
        node = self.graph.get_node(f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}") if path else None
        return (node.metadata or {}).get(LANGUAGE) if node is not None else None

    def is_python(self, path: str | None) -> bool:
        return path is not None and (path.endswith(".py") or self.language(path) == "python")

    @property
    def home(self) -> Path:
        """The folder of a working tree itself."""
        return self.copied or self.root

    @property
    def where_git_looks(self) -> tuple[Path, str | None]:
        """For ``git grep`` (:mod:`code_intel.review.word_search`): the folder and what to look through in it. The copy that a graph was built from
        can be gone, the folder of the user stays; a kept copy is no repository."""
        if self.repo is not None:
            return self.repo, self.sha
        return (self.root, None) if self.kept else (self.home, self.sha if self.sha == WORKTREE else None)

    def source(self, rel_path: str) -> bytes:
        """A file of this side in the same encoding as the parser (empty when it is absent or unreadable)."""
        if self.sha == WORKTREE:
            return read_listed(self.home, rel_path, self._held()) or b""
        if self.converted is not None and rel_path not in self.converted:
            return self._from_git(rel_path)
        root = converted_root(self.root) if self.converted is not None else self.root
        data = read_file(root, rel_path)
        return self._from_git(rel_path) if data is None else source_utf8(rel_path, data)

    def _held(self) -> frozenset[str]:
        known = getattr(self, "_known", None)  # a snapshot pickled before the field has none
        if known is None:
            known = self._known = WorkingFiles(self.files, self.hidden)
        return known

    def _from_git(self, rel_path: str) -> bytes:
        if self.repo is None or self.sha in (WORKTREE, "") or len(self.sha) < 40 or rel_path not in self._held():
            return b""
        return read_blob(self.repo, self.sha, rel_path) or b""

    def line(self, rel_path: str, lineno: int | None) -> str:
        ls = self.lines(rel_path)
        if lineno is None or not (1 <= lineno <= len(ls)):
            return ""
        return ls[lineno - 1]


class SnapshotFiles(RepositoryFiles):
    """The side's file names and contents, even if its graph came from the cache."""

    def __init__(self, snapshot: Snapshot) -> None:
        super().__init__(snapshot.root)
        self.snapshot = snapshot
        self.files = frozenset(snapshot.files)

    def _relative(self, path: Path) -> str:
        return os.path.relpath(path, self.root)

    @cached_property
    def _folds_names(self) -> bool:
        # Use the archive's volume semantics without consulting the working tree.
        parent = self.root.parent
        alternative = parent.with_name(parent.name.swapcase())
        return alternative != parent and _same_file(str(parent), str(alternative))

    @cached_property
    def _file_spellings(self) -> dict[str, str]:
        return {folded(name): name for name in sorted(self.files)} if self._folds_names else {}

    @cached_property
    def _folder_spellings(self) -> dict[str, str]:
        return {folded(name): name for name in sorted(self._children)} if self._folds_names else {}

    def _file_name(self, name: str) -> str | None:
        return name if name in self.files else self._file_spellings.get(folded(name))

    def _folder_name(self, name: str) -> str | None:
        return name if name == "." or name in self._children else self._folder_spellings.get(folded(name))

    @cached_property
    def _children(self) -> dict[str, list[str]]:
        children: dict[str, list[str]] = defaultdict(list)
        for path in self.files:
            folder, name = os.path.split(path)
            children[folder or "."].append(name)
            while folder:
                folder = os.path.dirname(folder)
                key = folder or "."
                if key in children:
                    break
                children[key] = []
        return children

    def is_file(self, path: Path) -> bool:
        return self._file_name(self._relative(path)) is not None

    def is_dir(self, path: Path) -> bool:
        return self._folder_name(self._relative(path)) is not None

    def glob(self, folder: Path, pattern: str) -> Iterable[Path]:
        name = self._folder_name(self._relative(folder))
        return () if name is None else (folder / child for child in self._children.get(name, ()) if fnmatchcase(child, pattern))

    def source(self, name: str) -> bytes | None:
        actual = self._file_name(name)
        return self.snapshot.source(actual) if actual is not None else None

    def read_text(self, path: Path, errors: str = "strict") -> str:
        if (raw := self.source(self._relative(path))) is None:
            raise FileNotFoundError(path)
        return raw.decode("utf-8", errors=errors).replace("\r\n", "\n").replace("\r", "\n")


#: blob readers kept open, one per (repository, commit): a review reads two sides, a gate a few reviews at once. Past
#: this many, idle ones close (a long-running server reviews many commits); a reader in use is never closed
MAX_READERS = 8
_READERS: dict[tuple[str, str], _Blobs] = {}
_REVIEW_READERS: WeakKeyDictionary[Children, dict[tuple[str, str], _Blobs]] = WeakKeyDictionary()
_READERS_LOCK = threading.Lock()


class _Blobs:
    """The files of one commit, read through one ``git cat-file --batch`` process. A side whose scratch copy is gone
    (a cached snapshot) reads back every file a check scans: one ``git show`` each took ~10 ms, minutes on a large
    repository. Not on the snapshot, which is pickled."""

    def __init__(self, repo: Path, sha: str) -> None:
        self.sha = sha
        self.lock = threading.Lock()
        self.proc = start_git(["git", "cat-file", "--batch"], cwd=repo, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read(self, rel_path: str) -> bytes | None:
        """The file's bytes at the commit; None when git says it is absent there or not a file. Raises OSError when
        the process fails or ends mid-object (its stream is then out of step), or no longer finds the commit itself (its
        repository was deleted, and another may be in its place): the reader must go."""
        with self.lock:
            kind, data = self._object(f"{self.sha}:{rel_path}")
            if kind is None and self._object(f"{self.sha}^{{tree}}")[0] is None:
                raise OSError("git cat-file no longer finds the commit")
        return data if kind == b"blob" else None

    def _object(self, name: str) -> tuple[bytes | None, bytes]:
        """The kind and the content of what git calls *name*; no kind when it finds nothing."""
        if self.proc.stdin is None or self.proc.stdout is None:
            raise OSError("git cat-file has no pipes")
        self.proc.stdin.write(f"{name}\n".encode())
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().split()  # "<oid> <type> <size>", or "<name> missing"
        if not header:
            raise OSError("git cat-file ended")
        if len(header) != 3 or not header[2].isdigit():
            return None, b""
        size = int(header[2])
        data = self.proc.stdout.read(size + 1)  # the content, then a newline of the protocol's own
        if len(data) != size + 1:
            raise OSError("git cat-file ended mid-object")
        return header[1], data[:-1]

    def close(self) -> None:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.kill()
        finally:
            if (children := current.get()) is not None:
                children.forget(self.proc)

    def kill(self) -> None:
        if (children := current.get()) is None:
            self.proc.kill()
        else:
            children.kill_git(self.proc)
        self.proc.wait()
        if children is not None:
            children.forget(self.proc)


def read_blob(repo: Path, sha: str, rel_path: str, *, raw: bool = False) -> bytes | None:
    """*rel_path*'s bytes at commit *sha*: None only when git says it is absent there or not a file. A reader that
    fails mid-read is dropped and the read retried once on a fresh one; past that, one ``git cat-file blob`` reads it.
    Use *raw* for stored bytes instead of the parser's input."""
    data = _read_blob(repo, sha, rel_path)
    return data if raw or data is None else source_utf8(rel_path, data)


def _read_blob(repo: Path, sha: str, rel_path: str) -> bytes | None:
    children = current.get()
    for _ in range(2 if "\n" not in rel_path else 0):  # the batch protocol is line-based
        reader = _reader(repo, sha)
        try:
            data = reader.read(rel_path)
            if children is not None:
                children.check()
            return data
        except (OSError, ValueError):
            _drop(repo, sha, reader)
    res = run_git(["git", "cat-file", "blob", f"{sha}:{rel_path}"], cwd=repo, timeout=60)
    return res.stdout if res.returncode == 0 else None


def read_text(repo: Path, sha: str, rel_path: str) -> str | None:
    """:func:`read_blob` as text, with each line end as a newline and what is no UTF-8 replaced, as :func:`code_intel.review.snapshot.git` gives
    its output."""
    data = read_blob(repo, sha, rel_path)
    return None if data is None else data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _readers() -> dict[tuple[str, str], _Blobs]:
    children = current.get()
    if children is None:
        return _READERS
    children.check()
    return _REVIEW_READERS.setdefault(children, {})


def _reader(repo: Path, sha: str) -> _Blobs:
    key = (str(repo), sha)
    with _READERS_LOCK:
        readers = _readers()
        reader = readers.get(key)
        if reader is None or reader.proc.poll() is not None:
            if reader is not None:
                reader.close()
            reader = readers[key] = _Blobs(repo, sha)
            idle = [(k, r) for k, r in readers.items() if r is not reader and r.lock.acquire(blocking=False)]
            for k, r in idle[: max(0, len(readers) - MAX_READERS)]:  # the oldest idle ones
                del readers[k]
                r.close()
            for _, r in idle:  # a thread that took a closed one before this fails its write, and retries afresh
                r.lock.release()
        return reader


def _drop(repo: Path, sha: str, reader: _Blobs) -> None:
    with _READERS_LOCK:
        children = current.get()
        readers = _READERS if children is None else _REVIEW_READERS.get(children, {})
        if readers.get((str(repo), sha)) is reader:
            del readers[(str(repo), sha)]
    reader.kill()


def close_process_readers() -> None:
    """Close readers owned by the process, outside a single review's Children context."""
    with _READERS_LOCK:
        readers = tuple(_READERS.values())
        _READERS.clear()
    for reader in readers:
        reader.close()


atexit.register(close_process_readers)
