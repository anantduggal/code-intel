"""A CLI build borrows the interpreter's collection settings, including on failure, and a program does not search all it holds at its end."""

import contextlib
import gc
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

import code_intel.cli
from code_intel.commands import cli
from pipeline.build_memory import build_collection_interval


def test_only_old_graph_scans_are_reduced_and_failure_restores_policy() -> None:
    saved = gc.get_threshold()
    try:
        gc.set_threshold(700, 10, 10)
        with pytest.raises(RuntimeError), build_collection_interval():
            young, middle, old = gc.get_threshold()
            assert (young, middle) == (700, 10)
            if gc.isenabled() and old:
                assert old > 10
            raise RuntimeError("build failed")
        assert gc.get_threshold()[:2] == (700, 10)
        assert gc.get_threshold()[2] in (0, 10)
    finally:
        gc.set_threshold(*saved)


def test_existing_custom_policy_is_respected() -> None:
    saved = gc.get_threshold()
    try:
        gc.set_threshold(900, 15, 20)
        custom = gc.get_threshold()
        with build_collection_interval():
            assert gc.get_threshold() == custom
    finally:
        gc.set_threshold(*saved)


@pytest.fixture
def usual_policy() -> Iterator[None]:
    saved = gc.get_threshold()
    gc.set_threshold(700, 10, 10)
    yield
    gc.set_threshold(*saved)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "shop"
    root.mkdir()
    (root / "cart.py").write_text("def total(a):\n    return len(a)\n")
    for words in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "one"]):
        subprocess.run(["git", *words], cwd=root, check=True)
    return root


def _as_the_program(*words: str) -> object:
    with pytest.raises(SystemExit) as ended:
        cli(words)
    return ended.value.code


def _as_a_host(*words: str) -> int:
    return CliRunner().invoke(cli, words).exit_code


def _as_a_question(*words: str) -> int:
    """In a server, say: it calls the command itself, and goes on."""
    return CliRunner().invoke(code_intel.cli.build, words[1:]).exit_code


@pytest.mark.usefixtures("usual_policy")
@pytest.mark.parametrize("fails", [False, True], ids=["", "the build fails"])
@pytest.mark.parametrize(("run", "until_the_note"), [(_as_the_program, 1000), (_as_a_host, 10), (_as_a_question, 10)])
def test_a_scan_of_everything_comes_after_a_build_only_where_the_process_goes_on(
    project: Path, monkeypatch: pytest.MonkeyPatch, run: Callable[..., object], until_the_note: int, fails: bool
) -> None:
    """The graph is in memory until then. The scan came while the note was written, a tenth of an update of cli/cli; without it a process
    that updates again and again keeps every graph."""
    seen: list[int] = []

    @contextlib.contextmanager
    def leaving_a_note(*_: object) -> Iterator[None]:
        try:
            yield
        finally:
            seen.append(gc.get_threshold()[2])

    def ends(*_: object, **__: object) -> None:
        sys.exit(7)

    monkeypatch.setattr(gc, "freeze", lambda: None)  # these tests go on
    monkeypatch.setattr(code_intel.cli, "leaving_a_note", leaving_a_note)
    if fails:
        monkeypatch.setattr(code_intel.cli, "_build_into", ends)
    assert run("build", "--repo", str(project), "--db", str(project / ".code-intel/graph.db")) == (7 if fails else 0)
    assert seen == [until_the_note]
    assert gc.get_threshold() == (700, 10, 10)


_AT_THE_END = (
    "import atexit, gc; before = gc.get_freeze_count(); atexit.register(lambda: print('set aside:', gc.get_freeze_count() > before))"
)


@pytest.mark.parametrize(("run", "collecting"), [(_as_the_program, False), (_as_a_host, True)])
def test_a_first_question_sets_its_graph_aside_only_in_the_program(project, tmp_path, monkeypatch, run, collecting):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(gc, "freeze", lambda: None)
    assert _as_a_host("build", "--repo", str(project), "--db", str(project / ".code-intel/graph.db")) == 0
    copy = tmp_path / "second"
    subprocess.run(["git", "clone", "-q", str(project), str(copy)], check=True)
    states = []
    publish = code_intel.cli._publish_build

    def check(*args, **kwargs):
        states.append(gc.isenabled())
        return publish(*args, **kwargs)

    monkeypatch.setattr(code_intel.cli, "_publish_build", check)
    assert run("callers", "total", "--repo", str(copy)) == 0
    assert states == [collecting]
    assert gc.isenabled()


@pytest.mark.parametrize(
    ("ends", "set_aside"),
    [("cli()", True), ("cli.main(standalone_mode=False)", False), ("CliRunner().invoke(cli, ['languages'])", False)],
    ids=["the program", "a host", "a test"],
)
def test_only_the_program_itself_makes_no_search_at_its_end(ends: str, set_aside: bool) -> None:
    code = f"{_AT_THE_END}; from click.testing import CliRunner; from code_intel.commands import cli; {ends}"
    done = subprocess.run([sys.executable, "-c", code, "languages"], capture_output=True, text=True, check=True)
    assert f"set aside: {set_aside}" in done.stdout


@pytest.mark.parametrize("fails", [False, True], ids=["", "the last build fails"])
def test_a_program_leaves_no_file_open(project: Path, fails: bool) -> None:
    """What the program set aside at its end is closed by nobody but the system: no database is left half-written, and the next one reads it."""

    def program(*words: str) -> subprocess.CompletedProcess[str]:
        planted = "import code_intel.cli as c; c.record_update = None; " if fails and "--incremental" in words else ""
        code = f"{planted}from code_intel.commands import cli; cli()"
        return subprocess.run(
            [sys.executable, "-c", code, *words, "--db", str(graph)], cwd=project, capture_output=True, text=True, check=False
        )

    graph = project / ".code-intel/graph.db"
    assert program("build").returncode == 0
    with (project / "cart.py").open("a") as cart:
        cart.write("\n\ndef pay(a):\n    return total(a)\n")
    assert (program("build", "--incremental").returncode == 0) != fails
    left = {path.name for path in (project / ".code-intel").rglob("*") if path.is_file()}
    assert "graph.db" in left
    assert not {name for name in left if name.endswith(("-wal", "-shm", "-journal", ".tmp"))}
    asked = program("callers", "total")
    assert asked.returncode == 0
    assert "pay" in asked.stdout


def test_a_command_that_is_none_ends_as_it_did() -> None:
    done = subprocess.run(
        [sys.executable, "-c", "from code_intel.commands import cli; cli()", "bild"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 2
    assert "No such command 'bild'" in done.stderr
