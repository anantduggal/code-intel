"""What a build looked for besides source files: packaging metadata, launch scripts, AGENTS.md, project files.

Such a file decides links or roots without being parsed into the graph, so an update has to notice when one changes,
appears or goes. Every stage therefore asks for it here. What is noted is the *name* looked for, found or not: a
``setup.py`` added later in any folder is then seen, and nothing is stored for the folders that have none.

A folder that no scan lists is noted too: one outside the repository that holds one fixed version of something, such as a
module that Go has downloaded, by whether it was there, and one of vendored sources by what is in it (:func:`look_in`).

A path that a link or a ".." takes out of the repository is answered as if no file were there, whatever its name, and
is not opened. The build names it (:func:`refused`).
"""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import importlib
import io
import json
import os
import stat
import subprocess
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Concatenate, Literal, ParamSpec, TypeVar

from pipeline.file_state import MIXED, UNREAD, FileState, file_state
from pipeline.scan import Scanner, files_named, leads_out, tracked_files
from pipeline.source import is_left, left_beside, read_source, was_there
from pipeline.what_was_read import Reads

P = ParamSpec("P")
R = TypeVar("R")


def folded(name: str) -> str:
    """The same for every spelling of a name by which a Mac finds one file."""
    return unicodedata.normalize("NFC", name).casefold()


@dataclass
class LookedFor:
    """File names (``setup.py``) and endings (``.sh``) looked for in any folder, the paths without an extension
    (``pkg/_speedups``) at which a file or folder was looked for, and the names of source files that a stage reads only
    when git holds them (``held``: ``shop.pyi``). Names are kept folded: a Mac finds ``rows.def`` by ``Rows.def`` too."""

    names: set[str] = field(default_factory=set)
    endings: set[str] = field(default_factory=set)
    modules: set[str] = field(default_factory=set)
    held: set[str] = field(default_factory=set)

    def reads(self, path: str, in_git: bool = True) -> bool:
        """Whether the text of ``path`` was, or would be, read."""
        name = folded(path.rsplit("/", 1)[-1])
        return name in self.names or path.endswith(tuple(self.endings)) or (in_git and name in self.held)

    def asks_whether_exists(self, path: str, in_git: bool = True) -> bool:
        """Whether ``path`` appearing or going changes an answer."""
        if self.reads(path, in_git):
            return True
        parts = path.split("/") if self.modules else []
        return any("/".join([*parts[:i], part.split(".", 1)[0]]) in self.modules for i, part in enumerate(parts))

    def merge(self, other: LookedFor) -> LookedFor:
        return LookedFor(self.names | other.names, self.endings | other.endings, self.modules | other.modules, self.held | other.held)

    def to_json(self) -> dict[str, list[str]]:
        return {"names": sorted(self.names), "endings": sorted(self.endings), "modules": sorted(self.modules), "held": sorted(self.held)}

    @classmethod
    def from_json(cls, stored: Mapping[str, Iterable[str]]) -> LookedFor:
        return cls(*(set(stored.get(kind, ())) for kind in ("names", "endings", "modules", "held")))


@dataclass
class RepoReads:
    """One build's notes. ``links``: asked by a stage that an update runs for the changed files only, so a change needs
    a full build. ``whole_graph``: asked by stages that an update can run over the whole graph again, and ``routes`` by the one of them that
    looks for the routes in every file: what the others read moves none. ``ts_imports``: asked
    to find where a TypeScript import leads (``package.json``, ``tsconfig.json``): an update looks all of them up again.
    ``python``: asked to find how Python projects are installed (``pyproject.toml``), of which the graph depends on three
    answers alone: ``python_names``, the import names that they declare, and by project ``python_folders``, what it installs from, and
    ``python_tests``, what pytest takes for a test (``pipeline.package_names``).
    ``languages``: by the id of a language that an update does whole, what its own stages asked for (``go.mod``, a C header): a
    change needs that language again, and nothing else."""

    links: LookedFor = field(default_factory=LookedFor)
    whole_graph: LookedFor = field(default_factory=LookedFor)
    ts_imports: LookedFor = field(default_factory=LookedFor)
    python: LookedFor = field(default_factory=LookedFor)
    python_names: frozenset[str] | None = None
    python_folders: dict[str, frozenset[str]] = field(default_factory=dict)
    languages: dict[str, LookedFor] = field(default_factory=dict)
    states: dict[Path, FileState | None] = field(default_factory=dict)  # taken before the file was read
    scanner: Scanner | None = None  # the build's scan, which knows where the links among its files lead
    since: int = field(default_factory=time.time_ns)  # when the build began
    late: set[Path] = field(default_factory=set)  # of the files in ``states``, those that changed or came after that
    at_start: Mapping[str, FileState] | None = None  # by graph path, what an update found when it looked for changes
    # (language, folder) -> the state of a folder that no scan lists and that the language has looked into, see `look_in`. One in the
    # repository goes by its path there: a review unpacks each side elsewhere, and a project can be moved.
    folders: dict[tuple[str, str], str] = field(default_factory=dict)
    # Folders by the Rust file or macro that asked, or by the Cargo.lock that a review took from the user's folder and judged by them.
    rust_folders: dict[str, list[str]] = field(default_factory=dict)
    # None until a Rust pass can account for every retained lock lookup, including misses.
    rust_locks: dict[str, list[str]] | None = None
    rust_kept: set[str] = field(default_factory=set)  # those of both whose answers this update took over
    root: Path | None = None  # of the repository that is built; None where there are several
    unparsed: set[Path] = field(default_factory=set)  # the Python files that have a syntax error
    as_before: dict[str, FileState] = field(default_factory=dict)  # by graph path, those read as an earlier build read them
    python_tests: dict[str, frozenset[str]] = field(default_factory=dict)
    routes: LookedFor = field(default_factory=LookedFor)
    # by the path of a file, and by the kind of stage: what it took from the text, each by its question with a digest (:class:`Settings`)
    answers: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)
    names: dict[Path, frozenset[str]] = field(default_factory=dict)  # see `names_of`, by repository

    def includes(self, path: str, in_git: bool = True) -> bool:
        return any(notes.asks_whether_exists(path, in_git) for notes in self._all())

    def reads(self, path: str, in_git: bool = True) -> bool:
        return any(notes.reads(path, in_git) for notes in self._all())

    def reads_for_all(self, path: str) -> bool:
        """Whether a stage that is of no one language reads the text: one that an update for a question runs, too."""
        return any(notes.reads(path) for notes in self._by_kind().values())

    def _all(self) -> list[LookedFor]:
        return [*self._by_kind().values(), *self.languages.values()]

    def _by_kind(self) -> dict[Kind, LookedFor]:
        return {
            "links": self.links,
            "whole_graph": self.whole_graph,
            "routes": self.routes,
            "ts_imports": self.ts_imports,
            "python": self.python,
        }

    def to_json(self) -> dict[str, dict[str, list[str]]]:
        """The names by kind, a language's under ``languages/`` and its id, and under ``folders`` those by their state. The answers for
        Python projects have a key each: a project's own is ``python_folders/`` and its path."""
        answers = {f"{_FOLDERS}{project}": {"in": sorted(folders)} for project, folders in self.python_folders.items()}
        if self.rust_folders:
            answers["rust_folders"] = self.rust_folders
        if self.rust_locks is not None:
            answers["rust_locks"] = self.rust_locks
        if self.python_names is not None:
            answers[_NAMES] = {"in": sorted(self.python_names)}
        languages = {f"{_LANGUAGES}{language}": notes.to_json() for language, notes in self.languages.items()}
        folders: dict[str, dict[str, list[str]]] = {}
        for (language, folder), state in sorted(self.folders.items()):
            folders.setdefault(language, {}).setdefault(state, []).append(folder)
        tests = {project: sorted(told) for project, told in sorted(self.python_tests.items())}
        return (
            {kind: notes.to_json() for kind, notes in self._by_kind().items()}
            | languages
            | {"python_tests": tests}
            | {_ANSWERS: {file: _written(answers) for file, answers in sorted(self.answers.items())}}
            | {f"{_LOOKED_IN}{language}": states for language, states in folders.items()}
            | answers
        )

    @classmethod
    def from_json(cls, stored: Mapping[str, Mapping[str, Iterable[str]]]) -> RepoReads:
        links, whole_graph, ts_imports, python = (
            LookedFor.from_json(stored.get(kind, {})) for kind in ("links", "whole_graph", "ts_imports", "python")
        )
        names = frozenset(stored[_NAMES]["in"]) if _NAMES in stored else None
        projects = {key.removeprefix(_FOLDERS): frozenset(answer["in"]) for key, answer in stored.items() if key.startswith(_FOLDERS)}
        languages = {
            key.removeprefix(_LANGUAGES): LookedFor.from_json(notes) for key, notes in stored.items() if key.startswith(_LANGUAGES)
        }
        folders = {
            (key.removeprefix(_LOOKED_IN), folder): state
            for key, states in stored.items()
            if key.startswith(_LOOKED_IN)
            for state, those in states.items()
            for folder in those
        }
        tests = {project: frozenset(told) for project, told in stored.get("python_tests", {}).items()}
        routes = LookedFor.from_json(stored.get("routes", {}))
        answers = {file: _answers_in(written) for file, written in stored.get(_ANSWERS, {}).items()}
        return cls(
            links,
            whole_graph,
            ts_imports,
            python,
            names,
            projects,
            languages,
            folders=folders,
            rust_folders={key: list(paths) for key, paths in stored.get("rust_folders", {}).items()},
            rust_locks={key: list(rows) for key, rows in stored["rust_locks"].items()} if "rust_locks" in stored else None,
            python_tests=tests,
            routes=routes,
            answers=answers,
        )

    def notes(self) -> RepoReads:
        """What was looked for, without what the running build knows of the files: to keep beside a graph in memory."""
        kept = RepoReads(self.links, self.whole_graph, self.ts_imports, self.python, self.python_names, self.python_folders, self.languages)
        return replace(
            kept,
            folders=self.folders,
            rust_folders=self.rust_folders,
            rust_locks=self.rust_locks,
            rust_kept=self.rust_kept,
            python_tests=self.python_tests,
            routes=self.routes,
        )

    def changed_folders(self, root: Path | None, *, external_only: bool = False) -> list[tuple[str, str]]:
        """Those of ``folders`` that are not in the state noted. ``root``: where the repository is now.
        A pinned snapshot checks only external folders. Cargo selects these under the reading process's home.
        """
        changed: list[tuple[str, str]] = []
        for (language, folder), state in self.folders.items():
            if language == "rust" and folder.startswith(CARGO):
                from pipeline.languages.rust_own_methods import check_crate  # the plugins import repo_files

                current = check_crate(folder, state).state
            elif external_only and not Path(folder).is_absolute():
                continue
            else:
                current = _folder_state(_on_disk(root, folder), fixed=state == _THERE)
            if current != state:
                changed.append((language, folder))
        return changed

    def uses_cargo(self) -> bool:
        return any(language == "rust" and folder.startswith(CARGO) for language, folder in self.folders)

    def folders_on_disk(self, root: Path | None, files: list[str] | None = None) -> set[str]:
        paths: set[str] = set()
        for (language, folder), state in self.folders.items():
            if language == "rust" and folder.startswith(CARGO):
                from pipeline.languages.rust_own_methods import check_crate  # the plugins import repo_files

                checked = check_crate(folder, state)
                paths.update(map(str, checked.folders))
                if files is not None:
                    files.extend(map(str, checked.files))
            else:
                paths.add(str(_on_disk(root, folder)))
        return paths

    def merge(self, other: RepoReads) -> RepoReads:
        """These notes, and what ``other`` looked for."""

        # Rust can keep calls without looking up their installed crates again.
        def kept(rows: dict[str, list[str]]) -> dict[str, list[str]]:
            return {key: paths for key, paths in rows.items() if key in self.rust_kept}

        retained = kept(other.rust_folders)
        locks = other.rust_locks
        if "rust" in self.languages:
            locks = None if self.rust_kept and locks is None else self.rust_locks
            if locks is not None and other.rust_locks:
                locks = kept(other.rust_locks) | locks
        watched = {("rust", path) for paths in retained.values() for path in paths}
        return replace(
            self,
            links=self.links.merge(other.links),
            whole_graph=self.whole_graph.merge(other.whole_graph),
            routes=self.routes.merge(other.routes),
            ts_imports=self.ts_imports.merge(other.ts_imports),
            python=self.python.merge(other.python),
            python_names=self.python_names if self.python_names is not None else other.python_names,
            python_folders={**other.python_folders, **self.python_folders},
            languages={
                language: self.languages.get(language, LookedFor()).merge(other.languages.get(language, LookedFor()))
                for language in self.languages.keys() | other.languages.keys()
            },
            states={**other.states, **self.states},
            folders={each: state for each, state in other.folders.items() if each[0] not in self.languages or each in watched}
            | self.folders,
            rust_locks=locks,
            rust_folders=retained | self.rust_folders if "rust" in self.languages else other.rust_folders,
            python_tests={**other.python_tests, **self.python_tests},
            # a stage that ran has asked again all that it needs
            answers={file: other.answers.get(file, {}) | self.answers.get(file, {}) for file in other.answers.keys() | self.answers.keys()},
        )


_build: ContextVar[RepoReads | None] = ContextVar("repo_reads", default=None)
_NAMES, _FOLDERS, _LANGUAGES, _LOOKED_IN, _ANSWERS = "python_names", "python_folders/", "languages/", "looked_in/", "answers"
Kind = Literal["links", "whole_graph", "routes", "ts_imports", "python"]
_kind: ContextVar[Kind] = ContextVar("kind_of_stage", default="links")
_language: ContextVar[str | None] = ContextVar("language_done_whole", default=None)
_answered: ContextVar[bool] = ContextVar("answer_is_noted_itself", default=False)  # inside `python_settings`


def noting_reads(build: Callable[P, R]) -> Callable[P, R]:
    """Decorator: note what ``build`` looks for, until the outermost decorated call returns (:func:`noted`)."""

    @functools.wraps(build)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _build.set(_build.get() or RepoReads())
        try:
            return build(*args, **kwargs)
        finally:
            _build.reset(token)

    return wrapper


def _noting_in(kind: Kind) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Decorator: what the function looks for is noted under ``kind``, unless who calls it notes under one already."""

    def decorator(function: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(function)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            if _kind.get() != "links":
                return function(*args, **kwargs)
            token = _kind.set(kind)
            try:
                return function(*args, **kwargs)
            finally:
                _kind.reset(token)

        return wrapper

    return decorator


#: For a stage that an update runs again over the whole graph.
whole_graph_stage = _noting_in("whole_graph")
#: For the one of these that looks for the routes: it reads every file again, so an update runs it only where one can have moved.
route_stage = _noting_in("routes")
#: For a question about TypeScript imports, which an update asks again when a file read for it changes.
ts_import_lookup = _noting_in("ts_imports")
_in_python = _noting_in("python")


def python_settings(function: Callable[P, R]) -> Callable[P, R]:
    """For a question about how a Python project is installed, of which the notes keep the answer too, whichever stage asks."""
    noting = _in_python(function)

    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _answered.set(True)
        try:
            return noting(*args, **kwargs)
        finally:
            _answered.reset(token)

    return wrapper


@contextlib.contextmanager
def noting_for(language: str) -> Iterator[None]:
    """What is looked for inside is noted for this language alone, which an update does whole."""
    noted().languages.setdefault(language, LookedFor())
    token = _language.set(language)
    try:
        yield
    finally:
        _language.reset(token)


def noted() -> RepoReads:
    """The running build's notes; empty ones outside a build."""
    return _build.get() or RepoReads()


def _notes() -> LookedFor:
    reads, language = noted(), _language.get()
    return reads._by_kind()[_kind.get()] if language is None else reads.languages.setdefault(language, LookedFor())


def look_for(*names: str, endings: Iterable[str] = ()) -> None:
    """Note names a stage finds by listing files; it then reads each one with the functions below."""
    notes = _notes()
    notes.names.update(map(folded, names))
    notes.endings.update(endings)


def all_files(root: Path) -> list[str]:
    """The files of the repository at ``root``, from the build's own list; outside a build git is asked for one."""
    scanner = noted().scanner
    return left_beside(root, scanner.files(root)) if scanner is not None else tracked_files(root)


def named(root: Path, name: str) -> list[Path]:
    """The files called *name* anywhere under *root*, without those that git ignores: from the build's own list of files."""
    scanner = noted().scanner
    if scanner is not None:
        with contextlib.suppress(subprocess.CalledProcessError, OSError):  # no repository
            return [root / path for path in all_files(root) if path.rpartition("/")[2] == name]
    return files_named(name, root)


def ending_with(root: Path, *endings: str) -> list[Path]:
    """The files with one of these endings anywhere under *root*, without those that git ignores; none outside a repository.
    Each is read with the functions below."""
    look_for(endings=endings)
    try:
        listed = all_files(root)
    except (subprocess.CalledProcessError, OSError):
        return []
    return [root / path for path in listed if path.endswith(endings)]


class Settings:
    """A file of the repository that is no source, for a stage that an update runs over the whole graph. It hands out no text: the stage
    asks it by functions of the text alone, and the build notes a digest of each answer. So a question can ask the same of an edited file,
    and where all answers are as they were, and nothing else is another, the graph is still right (:func:`says_the_same`). A stage that
    reads a file in any other way has taken all of it (:func:`read_as_noted`)."""

    def __init__(self, root: Path, path: Path, data: bytes, most: int | None) -> None:
        self._root, self._path, self._text, self._most = root, path, _decoded(data), most

    def ask(self, question: Callable[Concatenate[str, P], R], *args: P.args, **named: P.kwargs) -> R:
        """What the *question*, one of :func:`asks`, finds in the text. The arguments are kept beside the graph: numbers, and names of
        the project's own files and folders, never another piece of the text."""
        assert _id(question) in _QUESTIONS and not named
        return self._noted(question, args, lambda: question(self._text, *args, **named))

    def ask_for_update(self, question: Callable[[str], R], context: object) -> R:
        """One answer for a language, including what it depends on outside the file. Only its update can check the context."""
        return self._noted(question, (_digest(context),), lambda: question(self._text))

    def ask_with_names(self, question: Callable[Concatenate[str, frozenset[str], P], R], *args: P.args, **named: P.kwargs) -> R:
        """The same for one of :func:`asks_with_names`."""
        assert _id(question) in _QUESTIONS_WITH_NAMES and not named
        return self._noted(question, (_named(self._root), *args), lambda: question(self._text, names_of(self._root), *args, **named))

    def _noted(self, question: Callable[..., Any], args: tuple[object, ...], answer: Callable[[], R]) -> R:
        asked = _question(self._most, question, args)
        try:
            found = answer()
        except Exception as error:
            _note_answer(self._path, asked, _failed(error))
            raise
        _note_answer(self._path, asked, found)
        return found


_QUESTIONS: dict[str, Callable[..., Any]] = {}
_QUESTIONS_WITH_NAMES: dict[str, Callable[..., Any]] = {}
#: A stage took all of the text; it left the file out, for it is a link; or, with the most bytes that it takes, for its size
_ALL_OF_IT, _IS_A_LINK, _TOO_LARGE = "text", "link", "too large"


def _question(most: int | None, question: Callable[..., object], args: tuple[object, ...]) -> str:
    return json.dumps([most, _id(question), *args])


def _id(question: Callable[..., Any]) -> str:
    return f"{question.__module__}:{question.__qualname__}"


def asks(question: Callable[P, R]) -> Callable[P, R]:
    """Decorator for a function of a module that a file is asked by: it goes by the text and its arguments alone."""
    _QUESTIONS[_id(question)] = question
    return question


def asks_with_names(question: Callable[P, R]) -> Callable[P, R]:
    """The same for one that gets the names of the project's files and folders (:func:`names_of`) behind the text. It says nothing of what
    means none of them. Source files come and go only with an update; with another file more or less an answer can be another one, and is
    then taken for one."""
    _QUESTIONS_WITH_NAMES[_id(question)] = question
    return question


def _decoded(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def names_of(root: Path) -> frozenset[str]:
    """The names of the files and folders of a repository, each up to its first dot."""
    reads = noted()
    if root not in reads.names:
        try:
            listed = all_files(root)
        except (subprocess.CalledProcessError, OSError):
            listed = []
        reads.names[root] = names_in(listed)
    return reads.names[root]


def names_in(files: Iterable[str]) -> frozenset[str]:
    return frozenset(map(up_to_a_dot, {part for file in files for part in file.split("/")}))


def up_to_a_dot(name: str) -> str:
    return name.lstrip(".").partition(".")[0]


def _named(path: Path) -> str:
    """By its text: pathlib takes many times as long, and an update asks thousands of times."""
    root, name = noted().root, os.fspath(path)
    if root is None or not f"{name}{os.sep}".startswith(top := os.path.join(root, "")):
        return name
    return name[len(top) :].replace(os.sep, "/") or "."


def _digest(answer: Any) -> str:
    return hashlib.sha256(answer if isinstance(answer, bytes) else repr(answer).encode(errors="surrogatepass")).hexdigest()[:16]


def _failed(error: Exception) -> tuple[str, str]:
    """What a question that fails has for an answer."""
    return "failed", type(error).__qualname__


def _note_answer(path: Path, question: str, answer: Any) -> None:
    if (asked := _asked_of(path)) is not None:
        asked[question] = _digest(answer)


def _asked_of(path: Path) -> dict[str, str] | None:
    """The answers of a file to the running stage; from now on the file is one that the stage opened, though it may ask nothing. None for a
    stage whose own answers the notes keep, and for one whose file needs a build of the whole graph."""
    kind = f"{_LANGUAGES}{language}" if (language := _language.get()) is not None else _kind.get()
    if _build.get() is None or _answered.get() or kind == "links":
        return None
    return noted().answers.setdefault(_named(path), {}).setdefault(kind, {})


def asks_nothing(root: Path, *endings: str) -> None:
    """By a stage that would ask the files with one of these endings, and has no question now: no edit of one tells it anything. Where
    another edit gives it a question, it runs again and asks them all."""
    for path in ending_with(root, *endings):
        _asked_of(path)


def _written(answers: Mapping[str, Mapping[str, str]]) -> list[str]:
    return [f"{digest} {kind} {question}" for kind, asked in answers.items() for question, digest in asked.items()]


def _answers_in(written: Iterable[str]) -> dict[str, dict[str, str]]:
    answers: dict[str, dict[str, str]] = {}
    for digest, kind, question in (row.split(" ", 2) for row in written):
        answers.setdefault(kind, {})[question] = digest
    return answers


def says_the_same(reads: RepoReads, name: str, data: bytes, names: Callable[[str], frozenset[str]]) -> bool:
    """Whether a file that stages over the whole graph opened, ``name`` from the top of the repository, answers with this content all that
    they asked it, as it did. ``names``: those (:func:`names_in`) of the repository in this folder."""
    stages = reads.answers.get(name)
    return stages is not None and all(
        _is_answered(each, digest, data, names) for asked in stages.values() for each, digest in asked.items()
    )


def same_for_update(
    reads: RepoReads,
    language: str,
    path: str,
    question: Callable[[str], R],
    context: object,
    data: bytes,
    equivalent: Callable[[R], bool] | None = None,
) -> bool:
    """A second question or a read of the whole text would need checking too."""
    asked = reads.answers.get(path, {}).get(_LANGUAGES + language, {})
    key = _question(None, question, (_digest(context),))
    if key not in asked or len(asked) != 1:
        return False
    answer = question(_decoded(data))
    return asked[key] == _digest(answer) or (equivalent is not None and equivalent(answer))


def _is_answered(question: str, digest: str, data: bytes, names: Callable[[str], frozenset[str]]) -> bool:
    if question in (_ALL_OF_IT, _IS_A_LINK):
        return question == _ALL_OF_IT and _digest(data) == digest
    most, name, *args = json.loads(question)
    if (name == _TOO_LARGE) != (most is not None and len(data) > most):
        return False
    if name == _TOO_LARGE:
        return True
    module = name.partition(":")[0]
    if name not in _QUESTIONS and name not in _QUESTIONS_WITH_NAMES and module.startswith("pipeline."):
        importlib.import_module(module)
    try:
        if name in _QUESTIONS:
            answer = _QUESTIONS[name](_decoded(data), *args)
        elif name in _QUESTIONS_WITH_NAMES:
            answer = _QUESTIONS_WITH_NAMES[name](_decoded(data), names(args[0]), *args[1:])
        else:
            return False
    except (OSError, subprocess.CalledProcessError):  # of the repository, which has no list of its files now
        return False
    except Exception as error:  # noqa: BLE001 -- the stage hides it, too
        answer = _failed(error)
    return _digest(answer) == digest


def settings(root: Path, path: Path, most: int | None = 256 * 1024) -> Settings | None:
    """A file of the repository, to be asked; None where there is none, and for a link and one of more than ``most`` bytes. With no ``most``
    a link inside the repository is followed."""
    if not is_file(root, path):  # noted, also when it is missing
        return None
    try:
        if most is not None and path.is_symlink():
            _note_answer(path, _IS_A_LINK, None)
            return None
        return _asked(root, path, most)
    except OSError:
        return None


def _asked(root: Path, path: Path, most: int | None) -> Settings | None:
    if most is not None and (len(read_source(path)) if is_left(path) else path.stat().st_size) > most:
        _note_answer(path, json.dumps([most, _TOO_LARGE]), None)
        return None
    if not is_left(path):
        _take_state(path)
    _asked_of(path)
    return Settings(root, path, _read_as_noted(path), most)


def settings_ending_with(root: Path, *endings: str, most: int) -> Iterator[tuple[str, Settings]]:
    """(path under *root*, the file to be asked) of each of those files that has at most *most* bytes. The list holds no file that a link
    takes out of the repository, but one may have become such a link since."""
    for path in ending_with(root, *endings):
        name = path.relative_to(root).as_posix()
        try:
            if not is_left(path) and _leads_out(root, name):
                is_file(root, path)  # notes it as refused
            elif (found := _asked(root, path, most)) is not None:
                yield name, found
        except OSError:  # gone since, not to be read, or a folder: another repository that git holds by its name
            is_file(root, path)


def look_for_listed(root: Path, *names: str) -> None:
    """As :func:`look_for`, by a stage that has just listed the folders on disk. A file that an earlier stage read, or that
    was there when the build began, may be gone by now: the list does not say so, and the stage works without it."""
    look_for(*names)
    reads = noted()
    known = {path for path, state in reads.states.items() if state is not None and path.name in names and path.is_relative_to(root)}
    if reads.scanner is not None:
        try:
            listed = [*reads.scanner.files(root), *reads.scanner.ignored(root)]
        except (subprocess.CalledProcessError, OSError):  # no repository
            listed = []
        known.update(root / name for name in listed if name.rsplit("/", 1)[-1] in names)
    for path in known:
        if not path.is_file():
            _note_state(path, None)


def look_for_held(path: Path, there: bool) -> None:
    """Note a source file that a stage reads only when git holds it. ``there``: git does, and the stage reads it next."""
    _notes().held.add(folded(path.name))
    if there:
        _take_state(path)


def _take_state(path: Path) -> None:
    states = noted().states
    if path not in states:
        states[path] = file_state(path)
        if _is_later_than(noted().since, path):
            noted().late.add(path)


def _note_state(path: Path, found: FileState | None) -> None:
    """Note that a stage found the file outside the repository (``UNREAD``) or not at all (None). Where an earlier one
    found something else, the two worked with different files."""
    states = noted().states
    states[path] = found if path not in states or states[path] == found else MIXED


def _is_later_than(moment: int, path: Path) -> bool:
    """Whether the file, or the link that is one, changed or came after ``moment``."""
    try:
        return max(os.stat(path).st_ctime_ns, os.lstat(path).st_ctime_ns) > moment
    except OSError:
        return False


def look_for_module(path: str) -> None:
    """Note that a stage asks whether ``path`` exists as a folder or with any extension."""
    _notes().modules.add(path)


_THERE, _MISSING = "there", "missing"


LOCK_READ = "Cargo.lock read"
FOLDER_READ = "folder read"
CARGO = "cargo://"  # a lookup, distinct from any normalized filesystem path


def note_crate(name: str, state: str, caller: Reads) -> None:
    if _build.get() is not None:
        noted().folders["rust", name] = state
        caller.now.add((FOLDER_READ, name))


def look_in(folder: Path, *, fixed: bool, caller: Reads | None = None) -> bool:
    """Whether a folder that no scan lists is there. ``fixed``: its name says what is in it, as a version does; of any other
    the content of its files is noted, and which folders it has."""
    reads = noted()
    inside = reads.root is not None and folder.is_relative_to(reads.root)
    each = _language.get() or "", folder.relative_to(reads.root).as_posix() if inside and reads.root is not None else str(folder)
    if caller is not None and _build.get() is not None:
        caller.now.add((FOLDER_READ, each[1]))
    if each not in reads.folders:
        reads.folders[each] = _folder_state(folder, fixed=fixed)
    return reads.folders[each] != _MISSING


def _on_disk(root: Path | None, folder: str) -> Path:
    return root / folder if root is not None else Path(folder)  # a whole path stays what it is


def _folder_state(folder: Path, *, fixed: bool) -> str:
    if not folder.is_dir():
        return _MISSING
    if fixed:
        return _THERE
    held = hashlib.sha256()
    for file in sorted(folder.iterdir()):
        if file.is_dir():
            held.update(file.name.encode() + b"/\0")
        elif file.is_file():
            try:
                text = hashlib.sha256(file.read_bytes()).digest()
            except OSError:  # not to be read: it says nothing now, and is another state once it can be
                text = b"unreadable"
            held.update(file.name.encode() + b"\0" + text)
    return held.hexdigest()


def refused() -> list[Path]:
    """The files the running build asked for and did not read, because they are outside the repository."""
    return [path for path, state in noted().states.items() if state == UNREAD]


def is_file(root: Path, path: Path) -> bool:
    """Whether ``path`` is a file of the repository at ``root``."""
    _notes().names.add(folded(path.name))
    if is_left(path):
        return was_there(path)
    there = path.is_file()
    outside = there and _leads_out(root, str(path.relative_to(root) if path.is_relative_to(root) else path))
    if outside or not there:
        _note_state(path, UNREAD if outside else None)
    elif noted().states.get(path, MIXED) in (None, UNREAD):  # it was not there, or not to be read, for an earlier stage
        noted().states[path] = MIXED
    else:
        _take_state(path)
    return there and not outside


def _leads_out(root: Path, name: str) -> bool:
    scanner = noted().scanner
    return scanner.leads_out(root, name) if scanner is not None else bool(leads_out(root, [name]))


def read_text(root: Path, path: Path, errors: str = "strict") -> str:
    """The text of a file of the repository at ``root``; FileNotFoundError for any other."""
    if not is_file(root, path):
        raise FileNotFoundError(errno.ENOENT, "no such file in the repository", str(path))
    return io.TextIOWrapper(io.BytesIO(read_as_noted(path)), encoding="utf-8", errors=errors).read()


class RepositoryFiles:
    """File access for a rooted resolver. Its default view is the build's filesystem."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def is_file(self, path: Path) -> bool:
        return is_file(self.root, path)

    def is_dir(self, path: Path) -> bool:
        return path.is_dir()

    def glob(self, folder: Path, pattern: str) -> Iterable[Path]:
        return folder.glob(pattern)

    def read_text(self, path: Path, errors: str = "strict") -> str:
        return read_text(self.root, path, errors=errors)


def read_small(root: Path, path: Path, most: int = 256 * 1024) -> str:
    """The text of a regular file of at most ``most`` bytes; "" for anything else (missing, a FIFO, a link, a huge file)."""
    if not is_file(root, path):  # noted, also when it is missing
        return ""
    try:
        if is_left(path):
            is_small = not path.is_symlink() and len(read_source(path)) <= most
        else:
            is_small = stat.S_ISREG((found := path.lstat()).st_mode) and found.st_size <= most
        return read_text(root, path, errors="replace") if is_small else ""
    except OSError:
        return ""


def read_as_noted(path: Path) -> bytes:
    """The bytes of a file that :func:`is_file` has just found, for a stage that takes all of it."""
    data = _read_as_noted(path)
    _note_answer(path, _ALL_OF_IT, data)
    return data


def _read_as_noted(path: Path) -> bytes:
    """Another text than at the first question, or a file that was not there then, is noted as ``MIXED``."""
    if is_left(path):
        return read_source(path)
    states = noted().states
    try:
        data = path.read_bytes()
    except FileNotFoundError:  # gone since
        states[path] = MIXED
        raise
    first = states.get(path)
    if first is None or first.sha256 != hashlib.sha256(data).hexdigest():
        states[path] = MIXED
    return data
