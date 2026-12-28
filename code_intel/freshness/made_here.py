"""Which of the stored graphs were made here, by this user's own builds and reviews.

Everything in ``.code-intel/`` can come with somebody else's branch, and a graph without one link hides what a change breaks. So each graph
that was built whole here, or updated from such a one, is noted in the git folder of the repository, where nothing that is checked out can
write. A review starts from noted graphs alone, and so does a build that updates one. What is not noted is built once more: never a wrong
answer. Where nothing can be noted, builds still update what is there, and only reviews do without.

Whether a graph is still whole is another question: the digests that say so lie beside it too (:func:`keep_sums`), and whoever brings a graph
can bring fitting ones. They say what was damaged, never who made it."""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import io
import json
import os
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path

import click

from code_intel.db import GraphStore
from code_intel.freshness.revisions import DATABASE, SUMS, clone_or_copy
from code_intel.repo_top import git_env

MANIFEST = "manifest.json"
#: In the git folder that all worktrees of a repository share. The note on a review's graph is an empty file, named after what it says; that
#: on a build is named after the build and holds the names and digests of its files.
_NOTES = Path("code-intel", "made-here")
#: So many notes stay, those used last. A build makes one and a review two, so these are the last few hundred of them.
_MOST = 1000


def digest_of(file: Path | io.BufferedReader) -> str:
    if isinstance(file, Path):
        with file.open("rb") as opened:
            return digest_of(opened)
    return hashlib.file_digest(file, "sha256").hexdigest()


def digests_of(folder: Path) -> dict[str, str]:
    """Of all files in the folder of a build that is not published yet, by their names there: nobody else has written in it."""
    return {
        file.relative_to(folder).as_posix(): digest_of(file) for file in sorted(folder.rglob("*")) if file.is_file() and file.name != SUMS
    }


def keep_sums(staging: Path) -> dict[str, str]:
    """:func:`digests_of` the folder of a build, kept beside its files: the last one that is written before it is published."""
    sums = digests_of(staging)
    (staging / SUMS).write_text(json.dumps(sums), encoding="utf-8")
    return sums


def _read_sums(file: Path) -> Mapping[str, str]:
    """Nothing where there are none, or where this file is damaged itself. A branch can bring anything in its place."""
    try:
        sums = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    except (OSError, ValueError, RecursionError):
        return {}
    return sums if isinstance(sums, dict) else {}


def hand_on_what_costs(graph: Path, staging: Path) -> None:
    """The vectors and the answers of services that a build kept, by the names that it gives them: a service is paid for each again. A search
    can rank otherwise by them; no link of the code comes from them. One that cannot be read stops no build, and is said."""
    from code_intel.intent.models import ENRICHMENT_STATE_FILE  # all only where they are needed: a question waits for each import
    from search.embeddings import CACHE_FILES
    from search.local_embed import CACHE_FILE

    for name in (*CACHE_FILES, CACHE_FILE, ENRICHMENT_STATE_FILE):
        if (graph / name).is_file() and not (graph / name).is_symlink() and not (staging / name).exists():
            try:
                clone_or_copy(graph / name, staging / name)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EPERM, errno.EIO):  # no room, for example
                    raise
                (staging / name).unlink(missing_ok=True)
                click.echo(
                    f"{graph / name} cannot be read and is not taken over. A build that needs what it holds makes it again; "
                    "what a service made is paid for again.",
                    err=True,
                )


class MadeHere:
    """The notes of one repository. Each binds a name to a content: an own graph under the name of another commit is honest and wrong."""

    def __init__(self, repo: Path) -> None:
        self._repo = repo

    @functools.cached_property
    def _place(self) -> tuple[Path | None, str]:
        """The folder of the notes, and where in its repository the project lies: two in one have graphs of one name, but not of one content."""
        folder, within = _git_folder(self._repo.resolve())
        return folder / _NOTES if folder is not None else None, within

    @property
    def _notes(self) -> Path | None:
        return self._place[0]

    def can_note(self) -> bool:
        """Found out by writing: a sandbox can refuse what the rights of the folder allow."""
        if self._notes is None:
            return False
        try:
            self._notes.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=self._notes):
                return True
        except OSError:
            return False

    def _note_of(self, name: str, digest: str) -> Path | None:
        return (
            self._notes / hashlib.sha256(os.fsencode("\0".join((self._place[1], name, digest)))).hexdigest()
            if self._notes is not None
            else None
        )

    def note(self, name: str, digest: str) -> None:
        if (note := self._note_of(name, digest)) is None:
            return
        with contextlib.suppress(OSError):  # a folder that can only be read: the next review builds
            note.parent.mkdir(parents=True, exist_ok=True)
            note.touch()
            _end_old(note.parent)

    def holds(self, name: str, digest: str) -> bool:
        if (note := self._note_of(name, digest)) is None or not note.is_file():
            return False
        _is_used(note)
        return True

    def note_build(self, revision: str, digests: Mapping[str, str]) -> None:
        """The build published as *revision* wrote these files."""
        if (note := self._note_of(revision, "a build")) is None:
            return
        with contextlib.suppress(OSError):
            note.parent.mkdir(parents=True, exist_ok=True)
            written = note.with_name(f"{os.getpid()}-{note.name}")
            written.write_text(json.dumps(digests), encoding="utf-8")
            os.replace(written, note)
            _end_old(note.parent)

    def _digests_of(self, revision: str) -> Mapping[str, str]:
        if (note := self._note_of(revision, "a build")) is None:
            return {}
        digests = _read_sums(note)
        _is_used(note)
        return digests

    def files_of(self, folder: Path) -> list[str] | None:
        """The files that the build in *folder* wrote: what a build may take over. Not what else lies there, under any
        name: SQLite applies a journal beside a database, and a disk can take ``Graph.db-wal`` for one. None for a build that is not noted, or
        of which a file is another one: an update takes the others for all that there was."""
        digests = self._digests_of(folder.name)
        return [*digests] if _fit(folder, digests) else None

    def sums_of(self, folder: Path) -> Mapping[str, str]:
        """The digests of the files that the build in *folder* wrote, whoever made it: those beside them, else those of its note."""
        return _read_sums(folder / SUMS) or self._digests_of(folder.name)

    def is_whole(self, folder: Path) -> bool:
        """Whether every file is known to be as the build in *folder* wrote it."""
        return _fit(folder, self.sums_of(folder))

    def is_damaged(self, folder: Path) -> bool:
        """Whether a file is known to be another one. Of a graph from before the sums only a database that cannot be read is; that of another
        format is none that this version could."""
        from pipeline import GRAPH_FORMAT  # read at call time, as `inputs_digest` does
        from pipeline.fingerprint import BuildManifest  # here: a question whose graph is untouched does without

        if sums := self.sums_of(folder):
            return not _fit(folder, sums)
        manifest = BuildManifest.load(folder)
        if manifest is None or manifest.keeps_sums:
            return True
        return manifest.graph_format == GRAPH_FORMAT and not GraphStore(folder / DATABASE).is_readable()

    def holds_file(self, file: Path) -> bool:
        """Whether *file* in the folder of a build is as that build wrote it."""
        digest = self._digests_of(file.parent.name).get(file.name)
        return digest is not None and _is(file, digest)

    def newest_of(self, folders: Iterable[Path]) -> Path | None:
        """The first of these builds that is noted and whole."""
        return next((folder for folder in folders if self.files_of(folder) is not None), None)


def _fit(folder: Path, digests: Mapping[str, str]) -> bool:
    return {MANIFEST, DATABASE} <= digests.keys() and all(_is(folder / name, digest) for name, digest in digests.items())


def _is_used(note: Path) -> None:
    """By its time those used last are known. Who may only read the notes reads them all the same."""
    with contextlib.suppress(OSError):
        os.utime(note)


def _is(file: Path, digest: str) -> bool:
    try:
        return file.is_file() and digest_of(file) == digest  # a branch can name a device here
    except OSError:  # gone
        return False


def _git_folder(repo: Path) -> tuple[Path | None, str]:
    """The git folder that all worktrees of the repository share, and where *repo* lies in the repository. Read as gitrepository-layout(5) has it, for each update asks, and git takes
    longer to start than all else here. No commit can hold a path with ``.git`` in it, so none of these files comes from a branch."""
    try:
        for folder in (repo, *repo.parents):
            own = folder / ".git"
            if own.is_file():  # in a linked worktree and in a submodule
                own = folder / own.read_text(encoding="utf-8", errors="surrogateescape").removeprefix("gitdir: ").removesuffix("\n")
            if (own / "HEAD").is_file():
                shared = own / "commondir"
                of_all = own / shared.read_text(encoding="utf-8", errors="surrogateescape").removesuffix("\n") if shared.is_file() else own
                return of_all, repo.relative_to(folder).as_posix()
        said = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"], cwd=repo, env=git_env(), capture_output=True, timeout=60
        )  # a bare one
    except (OSError, subprocess.SubprocessError):
        return None, ""
    return Path(os.fsdecode(said.stdout.removesuffix(b"\n"))) if said.returncode == 0 else None, ""


def _end_old(notes: Path) -> None:
    if len(os.listdir(notes)) <= _MOST:
        return
    with os.scandir(notes) as entries:
        by_use = sorted(entries, key=lambda each: each.stat(follow_symlinks=False).st_mtime_ns)
    for old in by_use[: -_MOST // 2]:  # half of them, so that not every build looks through all
        with contextlib.suppress(FileNotFoundError):  # another build did it
            os.unlink(old)
