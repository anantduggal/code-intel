"""Shared test fixtures.

Hermetic git: tests that shell out to git must not depend on the developer's
global or system git config (signing, hooks, includes, an unreadable
``~/.gitconfig``). Every test runs with the global config ``gitconfig`` beside this file, no system
config and a fixed neutral identity.

No runner's settings: on GitHub, ``GITHUB_*`` describes the run of these tests, and
``code-intel pr`` reads it. A test sees only those it sets itself.

No program that asks a model: GitHub's machines have no ``claude`` and no ``codex``, and a
developer's have both, with a login. A test finds one only when it names it, by
``@pytest.mark.program("codex")``, and is skipped where that program is not installed.

An untouched environment: a test that changes the Python environment the tests
run in (a sync, an install, a rebuild) fails by name.

No forgotten scratch folder: a test that leaves a review's folder behind fails by name.

No watcher of a graph outlives the test that made its server.

No test is given the folder of another.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import sys
import sysconfig
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from code_intel.mcp.graph_state import GraphFollower
from code_intel.tests.hermetic_git import GIT_SETTINGS

HERMETIC_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": GIT_SETTINGS,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_TERMINAL_PROMPT": "0",
}


def _environment_state() -> tuple[bytes, frozenset[str], frozenset[str]] | None:
    """The running virtual environment as files: its interpreter record, its top level and the distributions it
    holds. None outside a virtual environment. A rebuilt or re-synced environment reads differently."""
    if sys.prefix == sys.base_prefix:
        return None
    prefix = Path(sys.prefix)

    def listing(path: Path, suffix: str = "") -> frozenset[str]:
        try:
            return frozenset(name for name in os.listdir(path) if name.endswith(suffix))
        except OSError:  # gone: the environment was rebuilt for another Python
            return frozenset()

    try:
        cfg = (prefix / "pyvenv.cfg").read_bytes()
    except OSError:
        cfg = b""
    return cfg, listing(prefix), listing(Path(sysconfig.get_paths()["purelib"]), ".dist-info")


_ENVIRONMENT = {"start": _environment_state(), "reported": False}


#: The files that this machine runs, in this order, when the tests are divided (.github/workflows/test.yml): all others are left out. Given as
#: arguments, pytest would go through the whole folder once for each of them.
_PART = {Path(__file__).parents[2] / file: n for n, file in enumerate(os.environ.get("TEST_FILES", "").split())}
_REACHED: set[Path] = set()


def pytest_ignore_collect(collection_path: Path) -> bool | None:
    return True if _PART and collection_path.is_file() and collection_path not in _PART else None


def pytest_collect_file(file_path: Path) -> None:
    _REACHED.add(file_path)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if _PART:
        if left := sorted(map(str, _PART.keys() - _REACHED)):  # gone, or where pytest does not look
            raise pytest.UsageError(f"pytest did not come to these files of TEST_FILES: {', '.join(left)}")
        items.sort(key=lambda item: _PART[item.path])


@pytest.fixture(autouse=True)
def _environment_untouched(request: pytest.FixtureRequest) -> Iterator[None]:
    """A test must leave the environment pytest runs in as it found it.

    On CI, three tests started a harness that ran ``uv sync --python 3.12`` in the repository root: under the 3.11
    and 3.13 jobs that rebuilt ``.venv`` mid-run, every module not yet imported (pyarrow, httpcore, ...) vanished,
    and 482 tests failed or errored far from the cause, while the 3.12 jobs stayed green. This fails the test that
    changed the environment, by name, once (later tests on that worker fail on their own imports)."""
    yield
    message = _changed_environment(request.node.nodeid)
    if message:
        pytest.fail(message, pytrace=False)


def _changed_environment(nodeid: str) -> str | None:
    """The failure for *nodeid* when the environment no longer reads as it did when the session started; once.

    It says what changed. With several workers (pytest -n), the test that changed it fails on its own worker; the
    others each fail the test they were running at that moment, so the earliest report names the cause."""
    start = _ENVIRONMENT["start"]
    now = _environment_state()
    if start is None or now is None or _ENVIRONMENT["reported"] or now == start:
        return None
    _ENVIRONMENT["reported"] = True
    what = (["its interpreter record (pyvenv.cfg)"] if now[0] != start[0] else []) + [
        f"{label} {sorted(names)[:5]}" for label, names in (
            ("added at its top level", now[1] - start[1]), ("removed from its top level", start[1] - now[1]),
            ("packages added", now[2] - start[2]), ("packages removed", start[2] - now[2])) if names]
    return (f"{nodeid} ran while the Python environment the tests run in changed ({sys.prefix}: "
            f"{'; '.join(what)}). A test must not sync, install into, write into or rebuild it. With pytest -n, a "
            "test on another worker may have done it: the earliest such report names the cause.")


@pytest.fixture(autouse=True)
def _no_real_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test asks the real codex, or its service, whether a login holds: it holds, unless the test says otherwise."""
    monkeypatch.setattr("code_intel.review.backend._account_is_gone", lambda _env, _cwd: False)


@pytest.fixture(autouse=True)
def _no_graph_in_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    """A review by Codex looks around the change in a process of its own, which builds a graph and asks a model: nothing that a test of the
    first half looks at. The tests of it (test_review_around.py) have a fixture of this name that does nothing."""
    monkeypatch.setattr("code_intel.review.around.Around.sees", lambda *_: False)


@pytest.fixture(autouse=True)
def _no_forgotten_scratch_folder(request: pytest.FixtureRequest) -> Iterator[None]:
    """A test must close every review it starts (``with SnapshotBuilder(...)``).

    While a review's scratch folder exists, its process handles SIGTERM. One forgotten folder kept the handler, and a
    test of the handler failed in another module, only on the runs where one worker got both."""
    before = _scratch_folders()
    yield
    if (left := _scratch_folders() - before) > 0:
        pytest.fail(f"{request.node.nodeid} left {left} scratch folder(s) of a review behind: close what made them", pytrace=False)


def _scratch_folders() -> int:
    """The scratch folders this process holds; none before the first review is imported."""
    scratch = sys.modules.get("code_intel.review.scratch")
    return scratch._TERM.live if scratch else 0


@contextmanager
def watchers_end() -> Iterator[None]:
    """Each watcher that a server starts in here is stopped at the end, and waited for.

    A server watches its graph on a thread until Python collects the server, at any time later. The folder of the test was
    gone by then, and the watcher said so in the log of whichever test ran at that moment, which failed for it."""
    watch, started = GraphFollower.watch, list[tuple[threading.Event, set[threading.Thread]]]()

    def noted(self: GraphFollower, interval: float = 0.05) -> threading.Event:
        before = set(threading.enumerate())
        stop = watch(self, interval)
        started.append((stop, {t for t in set(threading.enumerate()) - before if t.name.startswith("graph-watch")}))
        return stop

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(GraphFollower, "watch", noted)
        yield
    for stop, _ in started:
        stop.set()
    for _, watchers in started:
        for watcher in watchers:
            watcher.join(30)
            assert not watcher.is_alive(), f"{watcher.name} does not end"


@pytest.fixture(autouse=True, scope="module")
def _watchers_end_with_their_module() -> Iterator[None]:
    with watchers_end():
        yield


@pytest.fixture(autouse=True)
def _watchers_end_with_their_test() -> Iterator[None]:
    with watchers_end():
        yield


@pytest.fixture(autouse=True, scope="session")
def _hermetic_git_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    template = tmp_path_factory.mktemp("git-template")  # git's own puts 14 example hooks into each new repository
    (template / "hooks").mkdir()
    (template / "info").mkdir()
    (template / "info/exclude").touch()
    env = {**HERMETIC_GIT_ENV, "GIT_TEMPLATE_DIR": str(template)}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(autouse=True, scope="session")
def _no_settings_of_the_runner() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        for name in [n for n in os.environ if n.startswith("GITHUB_") or n == "TEST_FILES"]:
            patch.delenv(name)
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_cache_of_the_user(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """A question in a project without a graph builds one in the user's cache."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("cache")))
        yield


_FOLDERS = itertools.count()


@pytest.fixture
def tmp_path(tmp_path: Path) -> Path:
    """A folder that no test before had. pytest removes that of a test that passed, and the next one whose name begins with the same 30
    characters gets it anew. What is kept by the path of a project, as the user's cache keeps its graph, was the earlier test's: a
    question found that graph and built none, when the commits of both had fallen into one second."""
    (own := tmp_path / str(next(_FOLDERS))).mkdir()
    return own


MODEL_PROGRAMS = ("claude", "codex")
FULL_PATH = os.environ.get("PATH", os.defpath)


def path_without(programs: tuple[str, ...], path: str, scratch: Path) -> str:
    """*path*, on which *programs* are not found: links to all the rest stand in for a folder that has one of them, since
    git or node can lie beside it."""
    places = path.split(os.pathsep)
    linked: dict[str, str] = {}  # by place: a PATH can name one more than once
    for n, place in enumerate(places):
        if place not in linked and any(os.path.lexists(os.path.join(place, name)) for name in programs):
            linked[place] = str(links := scratch / str(n))
            links.mkdir()
            for entry in Path(place).resolve().iterdir():
                if entry.name not in programs:
                    (links / entry.name).symlink_to(entry)
        places[n] = linked.get(place, place)
    return os.pathsep.join(places)


@pytest.fixture(autouse=True, scope="session")
def _no_program_that_asks_a_model(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", path_without(MODEL_PROGRAMS, FULL_PATH, tmp_path_factory.mktemp("programs")))
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_login_of_this_machine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """A test finds no login or settings of the person's own codex, also when it puts a stand-in for the program there."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CODEX_HOME", str(tmp_path_factory.mktemp("codex-home")))
        for name in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
            patch.delenv(name, raising=False)
        yield


@pytest.fixture(autouse=True)
def _the_programs_a_test_names(request: pytest.FixtureRequest) -> Iterator[None]:
    named = [name for mark in request.node.iter_markers("program") for name in mark.args]
    with pytest.MonkeyPatch.context() as patch:
        if named:
            if missing := [name for name in named if shutil.which(name, path=FULL_PATH) is None]:
                pytest.skip(f"needs the {' and '.join(missing)} CLI")
            patch.setenv("PATH", FULL_PATH)
        yield


class GitRepo:
    """A throwaway git repository for tests: write files, commit, read HEAD."""

    def __init__(self, path: Path, *, template: GitRepo | None = None) -> None:
        self.path = path
        if template is None:
            path.mkdir(parents=True, exist_ok=True)
            self.git("init", "-q", "-b", "main")
        else:
            shutil.copytree(template.path, path, symlinks=True)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.path, check=True, capture_output=True, text=True
        ).stdout.strip()

    def write(self, rel: str, text: str) -> Path:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def remove(self, rel: str) -> None:
        self.git("rm", "-q", rel)

    def move(self, src: str, dst: str) -> None:
        (self.path / dst).parent.mkdir(parents=True, exist_ok=True)
        self.git("mv", src, dst)

    def commit(self, message: str, date: str | None = None) -> str:
        """Commit every change; ``date`` (ISO 8601) sets the author and committer dates, for history tests."""
        self.git("add", "-A")
        dated = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", message], cwd=self.path, check=True,
                       capture_output=True, env={**os.environ, **dated})
        return self.head()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")


@pytest.fixture(scope="module")
def git_template(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], GitRepo]:
    """Build each distinct starting history once. Tests work on copies made by git_repo."""

    def make(name: str) -> GitRepo:
        return GitRepo(tmp_path_factory.mktemp("template") / name)

    return make


@pytest.fixture
def git_repo(tmp_path: Path) -> Callable[[str | GitRepo], GitRepo]:
    """Initialize a named checkout or copy a prepared history into this test's own directory."""

    def make(name: str | GitRepo = "repo") -> GitRepo:
        if isinstance(name, str):
            return GitRepo(tmp_path / name)
        return GitRepo(tmp_path / name.path.name, template=name)

    return make


_Commit = tuple[str, tuple[tuple[str, str], ...]]


@pytest.fixture(scope="module")
def _histories() -> dict[tuple[str, tuple[_Commit, ...]], GitRepo]:
    return {}


@pytest.fixture
def committed_repo(git_template, git_repo, _histories):
    """Copy a small history, built once per module for each sequence of commits and file contents."""

    def make(name: str, *commits: tuple[str, dict[str, str]]) -> GitRepo:
        key = name, tuple((message, tuple(files.items())) for message, files in commits)
        if key not in _histories:
            repo = git_template(name)
            for message, files in commits:
                for path, text in files.items():
                    repo.write(path, text)
                repo.commit(message)
            _histories[key] = repo
        return git_repo(_histories[key])

    return make
