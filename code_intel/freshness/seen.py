"""What lay on the disk when a graph was last up to date. While nothing of it moves the graph stays so, and the next question starts no
git, loads no language and compares no file with what the build read.

On most disks no name comes into a folder, or leaves it, without a new stamp of the folder. Not on every one (exFAT, the top of a FAT
disk), so it is tried where the graph lies, as git tries it for its untracked cache. A folder for which it is not shown is noted with
its names.

A :class:`Look` is taken before the graph is compared or made, and it has to hold afterwards: only then did the comparison see what is
there now. A stamp as young as a clock can be coarse proves nothing by itself, since another change may leave the same one. So the content
of such a place is noted too, and git has to list the very files that the comparison, or the build, went by.

The same places decide which files git lists at all, docs and settings among them. So while they stand as noted, a question for a word
takes the names from the graph's own directory of words, with what git listed otherwise (:meth:`Seen.differs`), and starts no git either.

Every question comes through here first, so nothing here loads the build or the comparison.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Set
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import code_intel
from pipeline import GRAPH_FORMAT, file_state
from pipeline.cargo_home import cargo_home
from pipeline.file_state import CLOCK_TICK_NS, FOLDER, MISSING, UNREAD, FileState, as_read

NOTE = "seen.json"
#: Of an edit among those that a graph lacks: it is in a settings file, and gives the graph nothing new, so no answer speaks of it
SAYS_THE_SAME = "="  # and the digest of that content


def of_the_same(why: str) -> str:
    """The content with which such a file was compared; "" for every other edit."""
    return why.removeprefix(SAYS_THE_SAME) if why.startswith(SAYS_THE_SAME) else ""


#: What git, or a build, reads of the environment. git's names for people and programs say nothing about files.
_PLACES = ("HOME", "XDG_CONFIG_HOME", "CODE_INTEL_CHECKER")
_OF_PEOPLE = (
    "GIT_AUTHOR_",
    "GIT_COMMITTER_",
    "GIT_EDITOR",
    "GIT_SEQUENCE_EDITOR",
    "GIT_PAGER",
    "GIT_ASKPASS",
    "GIT_SSH",
    "GIT_TERMINAL_",
    "GIT_TRACE",
)

_OWN = "same "  # how `_identity` begins
_LONG_AGO = 1_000_000_000  # in 2001: FAT knows no time before 1980

#: A place on the disk: its stamp, None where nothing is, with its content where the stamp does not tell it (a young one, and a folder's
#: until :func:`_settled`); or, in words, what else it is.
Found = list[int] | tuple[list[int], str] | str | None


class _Moves(Exception):
    """What is on the disk does not hold still, or cannot be told, so nothing is noted."""


@dataclass(frozen=True)
class Seen:
    """What a look at the disk found to stand as it was noted beside a ``graph``. It is true of the moment of that look, so it is for the one
    question that the look was taken for."""

    graph: Path
    left: Mapping[str, str]  # the edits that the graph lacks all the same, for no question waits for them
    #: Of each file that the build read, by its place on the disk, what it was noted with. None where only the names were looked at.
    files: Mapping[str, Found]
    directory: Mapping[str, tuple[Collection[str], Collection[str]]]  # see `Look.note`
    _taken: dict[str, list[int]] = field(default_factory=dict)  # the stamps of other files, each taken once for the question

    def differs(self, root: Path) -> tuple[Collection[str], Collection[str]] | None:
        """By what git's list of the files under ``root`` differs from the directory of words beside the graph: which it has more, and which it
        lacks. None where that is not known: then git has to say it."""
        return self.directory.get(os.path.realpath(root))

    def noted(self, path: str) -> list[int] | None:
        """The stamp of a file that the build read, as `file_state.stamp` takes it; None where it is too young to tell the next change."""
        found = self.files.get(path)
        return found[1:5] if isinstance(found, list) and len(found) > 2 else None

    def stamp(self, path: str) -> list[int]:
        """The stamp of any file: this look has it, or it is taken now; nothing where there is no file."""
        if (stamp := self.noted(path) or self._taken.get(path)) is None:
            stamp = self._taken[path] = [*(file_state.stamp(path) or ())]
        return stamp


def _note(graph: Path) -> Mapping[str, Any]:
    """What was noted beside the graph. A server reads the same note for each question, so the last one is kept, by its stamp."""
    path, now = str(graph / NOTE), time.time_ns()
    stamp = file_state.stamp(path)
    if stamp is None or max(stamp[2:]) > now - CLOCK_TICK_NS:  # the next one can have the same stamp
        return _read(path)
    return _read_at(path, stamp)


def _read(path: str) -> Mapping[str, Any]:
    return json.loads(Path(path).read_bytes())


@functools.lru_cache(maxsize=1)
def _read_at(path: str, stamp: tuple[int, ...]) -> Mapping[str, Any]:
    return _read(path)


def as_noted(graph: Path, repo: str | Path | None = None, *, names_alone: bool = False) -> Seen | None:
    """None where anything moved since the graph in the folder ``graph`` was found up to date. ``repo`` is where the user says that the project
    is, which counts for a graph whose own project is not found. ``names_alone``: only what decides which files there are is looked at."""
    try:
        note = _note(graph)
        if note["of"] != _of(graph, note["cargo"]) or not (names_alone or note["given"] in (None, _given(repo))):
            return None
        files = {} if names_alone else note["files"]
        if all(_as_noted(path, found) for part in (note["disk"], files) for path, found in part.items()):
            return Seen(graph, dict(note["left"]), files, note["directory"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def is_untouched(graph: Path) -> bool:
    """Whether nobody has written in the graph's own files since it was noted as up to date, by whomever: then it is whole, and none of them is
    read. The note in a copy of the graph is of the files in the first one."""
    here = f"{graph.absolute()}{os.sep}"
    try:
        own = {path: found for path, found in _note(graph)["files"].items() if isinstance(found, str) and found.startswith(_OWN)}
        return bool(own) and all(path.startswith(here) and _as_noted(path, found) for path, found in own.items())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def what_is_left(graph: Path, repo: str | Path | None = None) -> dict[str, str] | None:
    """The edits that the graph lacks where nothing moved, and None where anything did."""
    seen = as_noted(graph, repo)
    return dict(seen.left) if seen is not None else None


@dataclass(frozen=True)
class Look:
    """What decides which files a build reads, as it lies on the disk now: the folders with their names, git's index, branch and
    settings, what it ignores, and the settings of the build."""

    roots: tuple[Path, ...]
    beside: tuple[Path, ...]
    own: Path
    disk: Mapping[str, Found]
    indexes: Set[str]  # git's own, that change and bring no other place: the index, also by ``git status``, and the branch by each commit
    ignored: Set[str]  # the folders into which git does not look
    begun: int  # when, before the first place was looked at

    @classmethod
    def at(
        cls, roots: Iterable[Path], beside: Iterable[Path], own: Path, last: Path | None = None, shut: Collection[Path] = ()
    ) -> Look | None:
        """Of the repositories at ``roots`` and the files ``beside`` them, without the graph's ``own`` folder, which every build
        changes. None where git does not say all of it. ``last``: a graph whose note may have all these places already. ``shut``: those
        beside them that no build opens, for a link takes them out of the project: where they lead is all that counts."""
        look = cls(tuple(roots), tuple(beside), own, disk := {}, indexes := set(), ignored := {os.path.realpath(own)}, time.time_ns())
        if last is not None and (again := look._with_the_note_of(last)) is not None:
            return again
        try:
            for path in (*(os.path.abspath(path) for path in look.beside), *_installed()):
                disk[path] = _found(path) if Path(path) not in shut else _kind(path)
            for root in {os.path.realpath(root) for root in look.roots}:
                written_again, places, ruled_out = _of_git(root, os.path.realpath(own))
                indexes |= written_again
                disk.update(places)
                ignored |= ruled_out
            return look
        except (OSError, ValueError, subprocess.SubprocessError, _Moves):
            return None

    def _with_the_note_of(self, graph: Path) -> Look | None:
        try:
            note = _note(graph)
            if note["of"] != _of(graph, note["cargo"]) or note["around"] != self._around():
                return None
            return replace(self, disk=note["disk"], indexes=set(note["indexes"]), ignored=set(note["ignored"])).again()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _is_alone(self) -> bool:
        """Whether no other repository lies in one of these, a submodule or not: into such a one no look goes."""
        roots = {os.path.realpath(root) for root in self.roots}
        return not any(folder not in roots and os.path.isdir(folder) and _is_repository(folder) for folder in self.disk)

    def _around(self) -> list[list[str]]:
        return [[str(path) for path in paths] for paths in (self.roots, self.beside, [self.own])]

    def again(self) -> Look | None:
        """The same places as they are now. None where there may be others: git's settings, what it ignores or its branch changed, or a
        folder came. A name that comes or goes in a folder makes none."""
        disk, begun = dict(self.disk), time.time_ns()
        try:
            for path, found in self.disk.items():
                if isinstance(found, str):  # what no look opens
                    if not _as_noted(path, found):
                        return None
                    continue
                stamp, is_folder = _stamp(path), os.path.join(path, ".gitignore") in disk  # into which git looks
                if stamp == found:  # noted without its content, for the stamp says enough
                    continue
                if stamp != _parts(found)[0] and not (is_folder or path in self.indexes):
                    return None  # before it is opened: it can be a link by now
                now = _found(path)  # before it is compared, so what comes in between is seen
                if _as_noted(path, found) or path in self.indexes:
                    disk[path] = now
                elif not is_folder:
                    return None
                else:
                    disk[path], folders = _listed(path, stamp) if (stamp := _stamp(path)) is not None else (None, [])
                    if any(folder not in disk and folder not in self.ignored for folder in folders):
                        return None
        except OSError:
            return None
        return replace(self, disk=disk, begun=begun)

    def note(
        self,
        graph: Path,
        read: Mapping[Path, FileState],
        folders: Iterable[str],
        given: str | Path | None,
        went_by: Callable[[bool], bool],
        left: Mapping[str, str],
        edited: Set[Path],
        others: Iterable[str] = (),
        counts: Callable[[str], bool] = lambda path: False,
        directory: Callable[[], Mapping[str, tuple[list[str], list[str]]]] = dict,
        *,
        cargo: bool = False,
    ) -> None:
        """Write beside the ``graph``, which is up to date, what makes it so: this look, if it still holds, and the files that the
        graph was made of, if they are as it ``read`` them, with the ``folders`` that no list of git's has. ``given``: see
        :func:`what_is_left`, None where the graph finds its project. ``left``: the edits that it lacks, with their places on the disk. ``went_by``: whether these folders are as the graph knows them and,
        unless that is ``certain``, whether git lists the files, and there are the settings and the commit, that it is up to date with. ``others``: files that the graph has nothing of,
        and would have with other content: with what one has now, if it ``counts``. ``directory``: by repository, how git's list of its
        files differs now from the graph's directory of words."""
        try:
            files = {
                os.path.abspath(path): (_as_edited if path in edited else _as_read)(os.path.abspath(path), as_read(state))
                for path, state in read.items()
            } | {str(path): _found(str(path)) for path in edited - read.keys()}  # a new one can be mended where it lies
            for folder in folders:
                files[folder] = _found(folder)
                there = [path for path in map(os.path.abspath, _entries(folder)) if os.path.isfile(path)]
                files.update((path, _stamp(path) if os.path.islink(path) else _found(path)) for path in there)
            for path in others:
                files.setdefault(path, _found(path))
                if (stamp := _stamp(path)) is not None and _is_young(stamp, self.begun) and counts(path):
                    return  # it was not like that when it was compared
            tells = _where_a_folder_tells(graph)
            disk, files = ({path: _settled(path, found, self.begun, tells) for path, found in part.items()} for part in (self.disk, files))
            certain = not any(isinstance(found, tuple) for found in disk.values()) and all(
                _as_noted(path, disk[path]) for path in self.indexes
            )
            if not certain:  # only a whole look tells what became of a young place, and only git which names an index has
                again = self.again()
                if again is None:
                    return
                disk |= {path: again.disk[path] for path in self.indexes}
            if not went_by(certain):
                return
            differs = directory() if self._is_alone() else {}
            if not all(_as_noted(path, found) for path, found in disk.items()):  # after all that was asked for the note
                return
            own = (file for top in graph.iterdir() if not top.name.startswith(NOTE) for file in (top, *top.rglob("*")))
            made = {str(file): _identity(str(file)) for file in own if file.is_file()}
            with tempfile.NamedTemporaryFile("w", dir=graph, prefix=NOTE, delete=False) as f:
                note = {
                    "of": _of(graph, cargo),
                    "cargo": cargo,
                    "given": _given(given),
                    "disk": disk,
                    "files": {**files, **made},
                    "left": dict(left),
                    "directory": differs,
                }
                json.dump({**note, "around": self._around(), "indexes": [*self.indexes], "ignored": [*self.ignored]}, f)
            os.replace(f.name, graph / NOTE)
        except (OSError, ValueError, subprocess.SubprocessError, _Moves):
            return


def _installed() -> list[str]:
    """Where a plug-in for another language would come."""
    return [path for path in sys.path if path.endswith(("site-packages", "dist-packages"))]


def _of(graph: Path, cargo: bool) -> str:
    """The very graph, and who asks. Only a digest of the environment is kept: a setting of git can hold a password."""
    environment = sorted(
        (name, value)
        for name, value in os.environ.items()
        if name in _PLACES or (name.startswith("GIT_") and not name.startswith(_OF_PEOPLE))
    )
    if cargo:
        environment.append(("CARGO_HOME", str(cargo_home(os.environ))))
    who = (str(graph.absolute()), code_intel.__version__, GRAPH_FORMAT, sys.prefix, environment)
    return hashlib.sha256(repr(who).encode(errors="surrogateescape")).hexdigest()


def _given(repo: str | Path | None) -> str | None:
    return None if repo is None else str(Path(repo).absolute())


def _stamp(path: str) -> list[int] | None:
    """Of what is there and, for a link, of what it leads to."""
    try:
        own = os.lstat(path)
        there = os.stat(path) if stat.S_ISLNK(own.st_mode) else own
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not (stat.S_ISREG(there.st_mode) or stat.S_ISDIR(there.st_mode)):
        return [there.st_dev, there.st_ino, 0, 0, 0]  # /dev/null for git's settings, which every program touches
    of_link = [own.st_ino, own.st_mtime_ns, own.st_ctime_ns] if there is not own else []
    return [there.st_dev, there.st_ino, there.st_size, there.st_mtime_ns, there.st_ctime_ns, *of_link]


def _is_young(stamp: list[int], at: int | None = None) -> bool:
    """Whether another change may leave the same stamp: made within a tick of the coarsest clock, or by a clock that is ahead."""
    return max(stamp[3], stamp[4], *stamp[6:]) > (at or time.time_ns()) - CLOCK_TICK_NS


def _found(path: str) -> Found:
    stamp = _stamp(path)
    return stamp if stamp is None or not (_is_young(stamp) or os.path.isdir(path)) else (stamp, _content(path))


def _of_ignores(path: str) -> Found:
    """Of a ``.gitignore`` in the work tree. One that is a link git does not follow (gitignore(5)), and it can lead to anything."""
    return _kind(path) if os.path.islink(path) else _found(path)


def _settled(path: str, found: Found, begun: int, tells: int | None) -> Found:
    """What to note of a place that was looked at after ``begun``: of a folder the stamp alone where that ``tells`` which names it has."""
    if not isinstance(found, tuple) or _is_young(found[0], begun) or found[0][0] != tells or os.path.ismount(path):
        return found
    return found[0]


def _where_a_folder_tells(graph: Path) -> int | None:
    """The disk on which the ``graph`` lies, if a folder there gets a new stamp with each name that comes, changes or goes."""
    with tempfile.TemporaryDirectory(dir=graph, prefix=NOTE) as folder:
        name, other = Path(folder, "name"), Path(folder, "other")

        def is_told(change: Callable[[], object]) -> bool:
            os.utime(folder, (_LONG_AGO, _LONG_AGO))  # so that the coarsest clock shows another time
            before = _stamp(folder)
            change()
            return _stamp(folder) != before

        told = is_told(name.touch) and is_told(lambda: name.rename(other)) and is_told(other.unlink)
        return os.stat(folder).st_dev if told else None


def _content(path: str) -> str:
    if not os.path.isdir(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    with os.scandir(path) as entries:
        return _names(entries)


def _entries(folder: str) -> list[str]:
    try:
        return [os.path.join(folder, name) for name in os.listdir(folder)]
    except (FileNotFoundError, NotADirectoryError):
        return []


def _names(entries: Iterable[os.DirEntry[str]]) -> str:
    names = sorted((entry.name, entry.is_dir(follow_symlinks=False), entry.is_symlink()) for entry in entries)
    return hashlib.sha256(repr(names).encode(errors="surrogateescape")).hexdigest()


def _identity(path: str) -> str:
    """Of a file that never changes while it is there: the graph's own."""
    there = os.stat(path)
    return f"{_OWN}{there.st_dev} {there.st_ino} {there.st_size} {there.st_mtime_ns}"


def _kind(path: str) -> str:
    """Of a place that is looked at and not opened."""
    return f"{'folder' if os.path.isdir(path) else 'there' if os.path.lexists(path) else 'nothing'} {os.path.realpath(path)}"


def _as_read(path: str, state: FileState) -> Found:
    """What to note of a file of the graph; it has to be what the build read."""
    if state in (FOLDER, UNREAD):
        if not (os.path.isdir(path) if state == FOLDER else os.path.lexists(path)):
            raise _Moves
        return _kind(path)
    stamp = _stamp(path)
    if (stamp is None) != (state == MISSING):
        raise _Moves
    if stamp is None or (stamp[1:5] == list(state[:4]) and not _is_young(stamp)):
        return stamp
    if _content(path) != state.sha256:
        raise _Moves
    return (stamp, state.sha256) if _is_young(stamp) else stamp


def _as_edited(path: str, state: FileState) -> Found:
    """What to note of a file that is not as the build read it, and may stay so."""
    found = _found(path)
    try:
        _as_read(path, state)
    except _Moves:
        return found
    raise _Moves  # it is again, so the graph lacks nothing of it


def _parts(found: list[int] | tuple[list[int], str] | None) -> tuple[Any, str | None]:
    """The stamp, and the content where it was noted. A pair that was read from a note is a list."""
    return (found[0], str(found[1])) if found is not None and len(found) == 2 else (found, None)


def _as_noted(path: str, found: Found) -> bool:
    if isinstance(found, str):
        return (_identity(path) if found.startswith(_OWN) else _kind(path)) == found
    stamp, content = _parts(found)
    return _stamp(path) == stamp and (content is None or _content(path) == content)


def _of_git(root: str, own: str) -> tuple[set[str], dict[str, Found], set[str]]:
    """What git looks at to say which files of the repository at ``root`` there are, with its index and its branch, which it writes itself,
    and the folders that it ignores. Each place is looked at before it is opened."""
    paths = ("index", "HEAD", "info/exclude", "info/sparse-checkout", "config.worktree", "packed-refs", "reftable/tables.list")
    asked = {
        "paths": ["rev-parse", "--show-toplevel", *(word for path in paths for word in ("--git-path", path))],
        "settings": ["config", "--list", "--show-origin", "--name-only", "-z"],
        "included": ["config", "--type=path", "--show-origin", "-z", "--get-regexp", r"^include(if\..*)?\.path$"],
        "excludes": ["config", "--type=path", "--get", "core.excludesFile"],
        "system": ["var", "GIT_CONFIG_SYSTEM"],
        "ignored": ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
    }
    said, ruled_out = _answers(root, asked)
    top, *names = said["paths"].split("\n")[:-1]
    if len(names) != len(paths) or not said["settings"]:
        raise _Moves
    inside = {path: os.path.join(root, name) for path, name in zip(paths, names, strict=True)}
    places = {path: _found(path) for path in inside.values()}
    with open(inside["HEAD"], encoding="utf-8") as f:
        branch = f.read().strip().removeprefix("ref: ")
    own_settings = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "git")
    others = [
        of_branch := os.path.join(os.path.dirname(inside["packed-refs"]), branch),
        os.path.join(top, ".git"),  # a file in a worktree and in a submodule; a folder changes with every command
        *{name.removeprefix("file:") for name in said["settings"].split("\0") if name.startswith("file:")},
        # and the settings that it would read if they were there
        *(os.path.expanduser("~/.gitconfig"), os.path.join(own_settings, "config")),
        *([os.environ["GIT_CONFIG_GLOBAL"]] if os.environ.get("GIT_CONFIG_GLOBAL") else []),
        *_included(said["included"]),
        *said["system"].splitlines(),
        os.path.expanduser(said["excludes"].removesuffix("\n")) or os.path.join(own_settings, "ignore"),
    ]
    above, ignores = root, list[str]()
    while above != top and above != (above := os.path.dirname(above)):
        ignores.append(os.path.join(above, ".gitignore"))
    places |= {path: _found(path) for path in (os.path.join(root, name) for name in others) if not os.path.isdir(path)}
    places |= {path: _of_ignores(path) for path in ignores}
    places.update(_folders(root, ruled_out | ({own} if own != root else set())))
    if _answers(root, asked) != (said, ruled_out):  # a list or a setting changed after git had read it and before it was looked at
        raise _Moves
    return {inside["index"], os.path.join(root, of_branch)}, places, ruled_out


def _answers(root: str, asked: Mapping[str, list[str]]) -> tuple[dict[str, str], set[str]]:
    """What git says, and the folders that it ignores by a rule."""
    said = _git_says(root, asked)
    return said, _ruled_out(root, [name[:-1] for name in said["ignored"].split("\0") if name.endswith("/")])


def _included(said: str) -> Iterator[str]:
    """The settings files that others name, whether they are there or not."""
    words = said.split("\0")
    for origin, setting in zip(words[::2], words[1::2], strict=False):
        yield os.path.join(os.path.dirname(origin.removeprefix("file:")), setting.partition("\n")[2])


def _git_says(root: str, asked: Mapping[str, list[str]]) -> dict[str, str]:
    """What git prints for each, all asked at once."""
    started = {
        key: subprocess.Popen(["git", *words], cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        for key, words in asked.items()
    }
    return {key: os.fsdecode(git.communicate(timeout=60)[0]) for key, git in started.items()}


def _ruled_out(root: str, folders: list[str]) -> set[str]:
    """Those of the folders that git ignores by a rule. It lists one that holds only ignored files beside them, where a new file can come."""
    if not folders:
        return set()
    names = os.fsencode("\0".join(f"./{folder}" for folder in folders))  # with "./" no name can be a pattern to git
    said = subprocess.run(["git", "check-ignore", "-z", "--stdin"], cwd=root, input=names, capture_output=True, check=False, timeout=60)
    if said.returncode not in (0, 1):
        raise _Moves
    return {os.path.join(root, name.removeprefix("./")) for name in os.fsdecode(said.stdout).split("\0") if name}


def _folders(root: str, ruled_out: set[str]) -> Iterator[tuple[str, Found]]:
    """Every folder in which git would find a new file, with what each of them ignores."""
    left = [root]
    while left:
        folder = left.pop()
        if (stamp := _stamp(folder)) is None:
            raise _Moves
        found, below = _listed(folder, stamp)
        yield folder, found
        yield (ignore := os.path.join(folder, ".gitignore")), _of_ignores(ignore)
        if folder == root or not _is_repository(folder):  # another one is a single entry to git, whatever is in it
            left += [path for path in below if path not in ruled_out]


def _listed(folder: str, stamp: list[int]) -> tuple[Found, list[str]]:
    """What is in the folder, whose stamp was taken before, and the folders in it."""
    with os.scandir(folder) as found:
        entries = list(found)
    below = [entry.path for entry in entries if entry.is_dir(follow_symlinks=False) and entry.name != ".git"]
    return (stamp, _names(entries)), below


def _is_repository(folder: str) -> bool:
    git = os.path.join(folder, ".git")
    return os.path.isfile(git) or all(os.path.exists(os.path.join(git, name)) for name in ("HEAD", "objects", "refs"))
