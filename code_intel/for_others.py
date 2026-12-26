"""The project and its graph as others may see them, for a command whose result leaves this machine.

A user can hide an edit from git (``git update-index --skip-worktree``, ``--assume-unchanged``): a password of this machine in a settings
file, say. The stored graph has that edit, on purpose: the user's own agent works in this folder and needs the lines that are there. What
is handed on must not have it: a page that is committed, a comment on GitHub, a question to a model, an upload, a server that other
machines ask. A filter for each of them would be forgotten in the next one, and a caller or a count would still tell of the edit.

So such a command works on a second folder for that run (:func:`for_others`): the files with git's version of the hidden ones, beside a git
folder that reads the user's own history and writes nothing there, and a graph of these files, brought up to date from the stored one.
Where nothing is hidden, it works on the project itself and nothing is made.

The graph can outlive the hiding. It keeps a file that cannot be read in the middle of an edit as it was read last, and an edit of a language
whose update takes long waits for the next build. If that last text was read while its changes were hidden, it is hidden from others for as
long as it stands in for the file (:func:`_still_told`), whatever git says of the file by then.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

import click

from code_intel.db import GraphStore
from code_intel.freshness.ask import Saw, Tell, UpdateFailed, is_gone, up_to_date
from code_intel.freshness.made_here import MadeHere, digests_of
from code_intel.freshness.options import BuildOptions
from code_intel.freshness.revisions import DATABASE, RevisionStore, graph_dir, resolve_graph
from code_intel.freshness.unreadable import last_text, not_readable_now, place
from code_intel.repo_config import CONFIG_FILENAME, find_config
from code_intel.repo_top import git_env, top_of
from code_intel.review.scratch import ScratchDir
from code_intel.review.snapshot import OWN_DIR, git, hidden_files, lay_out
from code_intel.review.sources import stored
from code_intel.workspace import Workspace
from pipeline.file_state import FOLDER, MISSING, UNREAD, FileState, as_read, file_state, is_unparsed, stamp
from pipeline.fingerprint import BuildManifest

#: Keys with which a build sends text of the project to somebody. The build of the second graph has none of them.
UPLOAD_KEYS = frozenset({"PINECONE_API_KEY", "GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"})
FRONTEND_MOUNT = "frontend/"


class Now(Protocol):
    """:func:`~code_intel.freshness.ask.up_to_date`, or what a server for others asks in its place."""

    def __call__(
        self, db: str | Path, repo: str | Path | None = None, *, apart: bool = False, tell: Tell = ..., saw: Saw = ...
    ) -> Path: ...


@dataclass(frozen=True)
class Handed:
    """What a command that hands something on works with. ``hidden``: the files with a hidden edit, by their paths in the graph.
    ``now``: the graph as the code is at a later moment, for a server."""

    repo: Path
    db: Path
    now: Now
    frontend: Path | None = None
    hidden: frozenset[str] = frozenset()

    @contextlib.contextmanager
    def graph(self, stored_one: GraphStore) -> Iterator[GraphStore]:
        """The graph, opened: the stored one, which the command has open, where nothing is hidden."""
        if not self.hidden:
            yield stored_one
            return
        second = GraphStore(self.db)
        second.init_db(read_only=True)
        try:
            yield second
        finally:
            second.close()


def hidden_edits(repo: Path) -> frozenset[str]:
    """The files with an edit that the user hides from git; one that is as git holds it has none. A graph can lie where there is no
    repository, or no git: nothing is hidden from it there."""
    if shutil.which("git") is None or not any((folder / ".git").exists() for folder in (repo, *repo.parents)):
        return frozenset()
    hidden = hidden_files(repo)
    try:
        return frozenset(name for name in hidden if _bytes(repo / name) != stored(repo, name))
    except RuntimeError as exc:  # git says whose the folder is, and what to type
        said = f"{len(hidden)} file(s) in {repo} can have changes that you hide from git, and git does not say what it holds"
        raise click.ClickException(f"{said}: {exc}") from exc


def _bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


@contextlib.contextmanager
def for_others(
    repo: Path,
    db: str | Path,
    what: str,
    *,
    frontend: Path | None = None,
    asked: BuildOptions | None = None,
    search: bool = False,
    named: str | Path | None = None,
) -> Iterator[Handed]:
    """The *repo* and the graph at *db* for a command that hands on *what*: themselves, or where the user hides an edit from git a
    second folder and its graph, for as long as this lasts. *frontend*: one that the command is told of. *asked*: the options of a build
    that is not finished, else the graph says them. *search*: with the local search by meaning. *named*: what the user calls the graph,
    for a server, which asks for the newest one of that name at each question."""
    repo, db = Path(repo).resolve(), Path(db)
    named = db if named is None else Path(named)
    mounts = (_mounts(repo, db) if asked is None else {"": repo}) | ({FRONTEND_MOUNT: frontend.resolve()} if frontend is not None else {})
    if not (hidden := _hidden_in(mounts) | (_still_told(BuildManifest.load(graph_dir(db)), mounts) if asked is None else frozenset())):
        yield Handed(repo, db, _while_nothing_is_hidden(mounts, _newest_of(named)), mounts.get(FRONTEND_MOUNT))
        return
    click.echo(
        f"Note: {len(hidden)} file(s) have changes that you hide from git: {what} from git's version of them, on a second graph "
        "made for this run",
        err=True,
    )
    # a Mac's temp folder lies behind a link, and the second folders are held against this one by their real paths
    scratch = ScratchDir.create(Path(tempfile.gettempdir()).resolve())
    try:
        try:
            second = _Second(repo, db, mounts, scratch.path, asked, search, named)
            second.make()
        except (OSError, RuntimeError, subprocess.CalledProcessError) as why:
            raise click.ClickException(
                f"your changes that you hide from git could not be left out, so nothing is handed on: {why}"
            ) from why
        yield Handed(second.of(repo), second.db, second.now, second.frontend, hidden)
    finally:
        scratch.remove()


def _hidden_in(mounts: Mapping[str, Path]) -> frozenset[str]:
    return frozenset(f"{mount}{name}" for mount, root in mounts.items() for name in hidden_edits(root))


def _still_told(manifest: BuildManifest | None, mounts: Mapping[str, Path]) -> frozenset[str]:
    """The files that the graph has as they were read while their changes were hidden, though something else is on the disk now."""
    if manifest is None or manifest.read_files is None:
        return frozenset()

    def is_on_the_disk(path: str, state: FileState) -> bool:
        now = file_state(place(path, mounts), state)
        return now is not None and now.sha256 == state.sha256

    of_then = manifest.read_files.keys() if manifest.read_hidden is None else manifest.read_hidden
    read = {path: as_read(state) for path in of_then if (state := manifest.read_files.get(path)) is not None}
    return frozenset(p for p, state in read.items() if state not in (MISSING, FOLDER, UNREAD) and not is_on_the_disk(p, state))


def _newest_of(named: Path) -> Now:
    """:func:`up_to_date` for a server. Where the graph of that name was built with options, no first one takes its place: who deletes it gets
    no answer until it is built again, for the options went with it. Without any, or with those of the project's own file, a new one is the
    same."""

    def has_options(db: str | Path) -> bool:
        return replace(BuildOptions.of(graph_dir(db)), repo="") != BuildOptions()  # which project it is of leaves nothing out

    had_options = has_options(named)

    def newest(
        db: str | Path, repo: str | Path | None = None, *, apart: bool = False, tell: Tell = click.echo, saw: Saw = lambda seen: None
    ) -> Path:
        nonlocal had_options
        had_options = had_options or has_options(db)
        return up_to_date(db, repo, apart=apart, tell=tell, saw=saw, first=not had_options)

    return newest


def _while_nothing_is_hidden(mounts: Mapping[str, Path], newest: Now) -> Now:
    """For a server that began on the project itself: it reads the files there, so it cannot go on once an edit in them is hidden."""

    def look() -> None:
        if hidden := _hidden_in(mounts):
            raise UpdateFailed(
                f"{min(hidden)} has changes that are hidden from git since this server began. Start it again: it then leaves them out."
            )

    def now(
        db: str | Path, repo: str | Path | None = None, *, apart: bool = False, tell: Tell = click.echo, saw: Saw = lambda seen: None
    ) -> Path:
        look()
        graph = newest(db, repo, apart=apart, tell=tell, saw=saw)
        look()  # an update takes its time, and one can be hidden meanwhile
        if told := _still_told(BuildManifest.load(graph_dir(graph)), mounts):
            raise UpdateFailed(
                f"{min(told)} was hidden from git when it was read last, and the graph still has it so. Start the server again: it then "
                "leaves that out."
            )
        return graph

    return now


def _mounts(repo: Path, db: Path) -> dict[str, Path]:
    """The folders that the graph is of, by where they stand in it."""
    beside = graph_dir(db)
    if (several := Workspace.load_sidecar(beside)) is not None:
        return {r.mount: r.root for r in several.repos}
    manifest = BuildManifest.load(beside)
    frontend = {FRONTEND_MOUNT: Path(manifest.frontend_root)} if manifest is not None and manifest.frontend_root else {}
    return {"": repo} | frontend


class _Second:
    """The second folder and its graph. Each folder has the same place under *scratch* as it has on the disk, so a path that leads from
    one to another still does."""

    def __init__(
        self, repo: Path, db: Path, mounts: dict[str, Path], scratch: Path, asked: BuildOptions | None, search: bool, named: Path
    ) -> None:
        self.repo, self.named, self.mounts, self.asked, self.search = repo, named, mounts, asked, search
        self._newest = _newest_of(named)
        self._take(resolve_graph(db))
        self.files, self.gits = scratch / "files", scratch / "git"
        self.db = scratch / "graph" / DATABASE
        self.frontend = self.of(mounts[FRONTEND_MOUNT]) if FRONTEND_MOUNT in mounts else None
        self._made_from: object = None

    def _take(self, stored: Path) -> None:
        """The user's graph to make this one of, with what it says of itself. Builds delete old revisions, also while this one is made: so its
        options are read here once, and :meth:`_build` holds them against its notes. Without these nobody knows what it leaves out."""
        self.stored, self.options = stored, self.asked or BuildOptions.of(graph_dir(stored))
        self.manifest = BuildManifest.load(graph_dir(stored)) if stored.is_file() else None
        if self.manifest is None and self.asked is None:
            raise is_gone(stored)

    def of(self, folder: Path) -> Path:
        return self.files / folder.resolve().relative_to(folder.resolve().anchor)

    def now(
        self, db: str | Path, repo: str | Path | None = None, *, apart: bool = False, tell: Tell = click.echo, saw: Saw = lambda seen: None
    ) -> Path:
        """This graph as the code is now: the user's own is brought up to date, as for any question, and this one made again where that
        one, any file or what is hidden changed. Who asks names this one, and means the user's. ``saw`` gets nothing: a look at the
        user's own folder says nothing of this one."""
        del db, repo, saw
        self._take(self._newest(self.named, self.repo, apart=apart, tell=tell))  # a revision that is named by its own path stays that one
        if (self.stored, self._hidden(), self._files()) != self._made_from:
            self.make()
        return resolve_graph(self.db)

    def _hidden(self) -> frozenset[str]:
        return _hidden_in(self.mounts) | (_still_told(self.manifest, self.mounts) if self.asked is None else frozenset())

    def _files(self) -> frozenset[tuple[str, object]]:
        """The user's own files as they lie there: an answer names a place in a text, too, of which no graph knows. Asked at every question,
        so git lists them once and each is looked at once."""
        listed = ((root, str(git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))) for root in self.mounts.values())
        names = (f"{root}/{name}" for root, said in listed for name in said.split("\0") if name and not name.startswith(OWN_DIR))
        return frozenset((name, stamp(name)) for name in names)

    def make(self) -> None:
        """Writes the folder and its graph. That takes its time, and one more edit can be hidden meanwhile: then once more."""
        for _ in range(3):
            hidden = self._hidden()
            self._make_without(hidden)
            if self._hidden() == hidden:
                return
        raise UpdateFailed("Which changes are hidden from git changed again and again while the answer was made. Ask once more.")

    def _make_without(self, hidden: frozenset[str]) -> None:
        beside, files = graph_dir(self.stored), self._files()
        shutil.rmtree(self.files, ignore_errors=True)
        shutil.rmtree(self.gits, ignore_errors=True)
        for root in self.mounts.values():
            self.of(root).mkdir(parents=True, exist_ok=True)
            lay_out(root, self.of(root))
        if self.asked is None:
            self._as_the_answers_have_them(beside, hidden)
        for n, top in enumerate(sorted({top_of(root) for root in self.mounts.values()})):
            _read_history_of(top, self.of(top), self.gits / str(n))
        asked = self._options(self.options)
        store = RevisionStore(self.db.parent)
        if store.input_dir() is None:
            made_here = MadeHere(self.repo)
            of_our_own = made_here.files_of(beside)
            staging = store.stage(seed_from=beside, seed_db=True, only=of_our_own)  # so that only the hidden files are read again
            written = digests_of(staging) if of_our_own is not None else {}
            made_here.note_build(store.publish(staging).rev, written)
        self._build(asked)
        self._made_from = self.stored, hidden, files

    def _as_the_answers_have_them(self, beside: Path, hidden: frozenset[str]) -> None:
        """A file in the middle of an edit cannot be read: here it lies as the stored graph read it last, and as the answers from that one
        have it. Of the *hidden* ones what git holds: what was read of those is the hidden edit."""
        manifest = self.manifest
        if manifest is None or manifest.read_files is None:
            return
        here = {mount: self.of(root) for mount, root in self.mounts.items()}
        for path in not_readable_now(manifest, beside, manifest.read_files, self.mounts):
            state, file, to = manifest.read_files.get(path), place(path, self.mounts), place(path, here)
            if state is None or is_unparsed(state) or not to.is_file():
                continue
            text = stored(file.parent, file.name) if path in hidden else last_text(beside, file, manifest, state)
            if text is not None:
                to.write_bytes(text)

    def _options(self, asked: BuildOptions) -> BuildOptions:
        """Those with which the stored graph was built, for these folders."""
        config = Path(asked.config) if asked.config else find_config(self.repo)
        to = self.of(config.parent) / (config.name if asked.config else CONFIG_FILENAME) if config is not None else None
        if config is not None and to is not None:
            self._config(config, to)  # it says what is read, and is no text that is handed on: as it stands
        return replace(asked, config=str(to) if asked.config else "", frontend=str(self.frontend or ""))

    def _config(self, config: Path, to: Path) -> None:
        """The repositories that it names by their full path are here, too."""
        text = config.read_text()
        for entry in tomllib.loads(text).get("repos", []):
            named = str(entry.get("path", ""))
            if Path(named).is_absolute():
                text = text.replace(named, str(self.of(Path(named))))
        to.parent.mkdir(parents=True, exist_ok=True)
        to.write_text(text)

    def _build(self, asked: BuildOptions) -> None:
        argv = [
            sys.executable,
            "-P",
            "-m",
            "code_intel.cli",
            "build",
            "--repo",
            str(self.of(self.repo)),
            "--db",
            str(self.db),
            "--incremental",
            *asked.arguments(),
        ]
        env = {k: v for k, v in git_env().items() if k not in UPLOAD_KEYS}
        if not self.search:
            env["CODE_INTEL_EMBED_MODEL"] = "off"
        done = subprocess.run(argv, env=env, capture_output=True, text=True, errors="replace", check=False)
        if done.returncode:
            said = (done.stderr or done.stdout).strip().splitlines()[-3:]
            raise click.ClickException(
                "the graph without your hidden changes could not be built, so nothing is handed on: " + " ".join(said)
            )
        if beyond := [str(root) for root in _mounts(self.of(self.repo), self.db).values() if not root.is_relative_to(self.files)]:
            raise click.ClickException(f"nothing is handed on: {', '.join(beyond)} would be read as it stands on the disk")
        before, now = self.manifest, BuildManifest.load(graph_dir(self.db))
        if (
            self.asked is None
            and before is not None
            and now is not None
            and (before.path_filter, before.languages_off) != (now.path_filter, now.languages_off)
        ):
            raise click.ClickException(
                "the stored graph was built with options that it does not name, so nothing is handed on.\n  Next: build "
                "it again with the same options, then run this again"
            )


def _read_history_of(top: Path, folder: Path, own: Path) -> None:
    """Make *folder* a checkout of the repository at *top*: its commits, branches and remotes, read where they are, with a HEAD and an
    index of its own at *own*, as a linked worktree has them. The repository gets no entry for it, and nothing in it changes."""
    env = git_env()

    def git(*args: str, at: Path = top, said: bytes | None = None) -> bytes:
        return subprocess.run(["git", *args], cwd=at, env=env, input=said, capture_output=True, check=True).stdout

    head, common = (Path(os.fsdecode(git("rev-parse", *ask)).removesuffix("\n")) for ask in (["--absolute-git-dir"], ["--git-common-dir"]))
    own.mkdir(parents=True)
    (own / "HEAD").write_bytes((head / "HEAD").read_bytes())
    (own / "commondir").write_text(f"{(top / common).resolve()}\n")
    (own / "gitdir").write_text(f"{folder / '.git'}\n")
    (folder / ".git").write_text(f"gitdir: {own}\n")
    git("update-index", "-z", "--index-info", at=folder, said=git("ls-files", "-s", "-z"))
    names = git("ls-files", "-z", at=folder).split(b"\0")
    gone = [name for name in names if name and not os.path.lexists(os.path.join(os.fsencode(folder), name))]
    git("update-index", "-z", "--skip-worktree", "--stdin", at=folder, said=b"\0".join(gone))  # as in a sparse checkout
