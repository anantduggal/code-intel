"""The Claude Code Grep hook: setup wiring, the sidecar index, and what the hook says (and refuses to say)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.agent import grep_hook as gh
from code_intel.agent import setup as st
from code_intel.agent.grep_index import build_index, index_is_fresh
from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.tests.differential import Repo, build
from code_intel.tests.graph_fixture import store

HOOK = Path(gh.__file__)
TYPES = (
    "class ParamType:\n"  # 1
    "    def fail(self, msg):\n"  # 2
    "        raise ValueError(msg)\n"  # 3
    "\n"  # 4
    "class Choice(ParamType):\n"  # 5
    "    def convert(self, v):\n"  # 6
    "        self.fail('bad')\n"  # 7
    "\n"  # 8
    "class Context:\n"  # 9
    "    def fail(self, msg):\n"  # 10
    "        raise SystemExit(msg)\n"  # 11
)


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    """A one-file repo and a hand-made graph of it: Choice.convert calls ParamType.fail (line 7)."""
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "types.py").write_text(TYPES)
    g = KnowledgeGraph()
    f = "pkg/types.py"

    def node(qual, kind, a, b):
        g.add_node(Node(id=f"{f}:{qual}:{kind}", name=qual.split(".")[-1], kind=kind, file_path=f, start_line=a, end_line=b))

    g.add_node(Node(id=f"{f}:types.py:File", name="types.py", kind=NodeKind.FILE, file_path=f))
    node("ParamType", NodeKind.CLASS, 1, 3)
    node("ParamType.fail", NodeKind.METHOD, 2, 3)
    node("Choice", NodeKind.CLASS, 5, 7)
    node("Choice.convert", NodeKind.METHOD, 6, 7)
    node("Context", NodeKind.CLASS, 9, 11)
    node("Context.fail", NodeKind.METHOD, 10, 11)
    g.add_edge(Edge(f"{f}:Choice.convert:Method", f"{f}:ParamType.fail:Method", EdgeType.CALLS, metadata={"call_line": 7}))
    db = repo / ".code-intel" / "graph.db"
    db.parent.mkdir()
    db.write_text("")
    store(g, db.parent / "graph.db")
    return repo, db


def _hook(
    repo: Path,
    index: Path,
    content: str,
    pattern: str = "fail",
    tool: str = "Grep",
    raw: str | None = None,
    log: Path | None = None,
    wait_s: float = 300,
) -> str:
    """What the hook says, as a program of its own. It waits for an update until that is done, however slow the machine is."""
    payload = (
        raw
        if raw is not None
        else json.dumps(
            {
                "tool_name": tool,
                "cwd": str(repo),
                "tool_input": {"pattern": pattern, "output_mode": "content"},
                "tool_response": {"mode": "content", "content": content},
            }
        )
    )
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(repo)}
    if log:
        env["CODE_INTEL_HOOK_LOG"] = str(log)
    p = subprocess.run(
        [sys.executable, "-I", "-S", str(HOOK), "--index", str(index), "--wait", str(wait_s)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=330,
        check=False,
    )
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout.strip() else ""


def test_hook_resolves_the_call_and_lists_callers_per_definition(tmp_path):
    repo, db = _repo(tmp_path)
    info = build_index(db, repo)
    assert info["defs"] == 6 and info["calls"] == 1 and index_is_fresh(Path(info["index"]), db)
    log = tmp_path / "hook.log"
    text = _hook(
        repo,
        Path(info["index"]),
        "pkg/types.py:7:        self.fail('bad')\npkg/types.py:10:    def fail(self, msg):\n",
        r"\.fail\(",
        log=log,
    )
    assert "7: in Choice.convert -> calls ParamType.fail" in text
    assert "10: def Context.fail (0 resolved callers)" in text
    assert "`fail`: 2 definition(s)" in text
    assert "pkg/types.py:ParamType.fail (Method, line 2): 1 resolved caller(s): Choice.convert (pkg/types.py:7)" in text
    rec = json.loads(log.read_text())
    assert rec["hits"] == 2 and rec["annotated"] == 2 and rec["resolved"] == 1 and rec["chars"] == len(text)


REV1, REV2 = "20260101T000000000001Z-r1", "20260101T000000000002Z-r2"


@pytest.mark.parametrize(
    ("current", "db_rel", "expect_rel"),
    [
        (None, "graph.db", "graph.db"),  # legacy: the graph beside its db
        (f'{{"rev": "{REV2}", "sha": "abc"}}', "graph.db", f"graphs/{REV2}/graph.db"),  # published
        (f'{{"rev": "{REV2}"}}', f"graphs/{REV2}/graph.db", f"graphs/{REV2}/graph.db"),  # a db inside a revision
        ('{"rev": "r9"}', "graph.db", "graph.db"),  # CURRENT names no folder
        ("{", "graph.db", "graph.db"),  # CURRENT unreadable
    ],
)
def test_hook_finds_the_graph_where_code_intel_does(tmp_path, current, db_rel, expect_rel):
    """The hook cannot import code_intel, so it resolves CURRENT itself: always to resolve_graph's file."""
    from code_intel.freshness.revisions import resolve_graph

    state = tmp_path / ".code-intel"
    (state / "graphs" / REV2).mkdir(parents=True)
    if current is not None:
        (state / "CURRENT").write_text(current)
    db = state / db_rel
    assert gh.graph_file(str(db)) == str(resolve_graph(db)) == str(state / expect_rel)


def test_index_is_built_from_the_published_revision_and_goes_stale_on_the_next(tmp_path):
    """Since revisions, a build leaves only CURRENT and graphs/<rev>/ in the state directory. The index used to
    look for the graph beside CURRENT and fail; the hook found none there and never refreshed."""
    repo, db = _repo(tmp_path)
    state = db.parent
    for rev in (REV1, REV2):
        (state / "graphs" / rev).mkdir(parents=True)
        (state / "graphs" / rev / "graph.db").write_bytes((state / "graph.db").read_bytes())
    os.utime(state / "graphs" / REV2 / "graph.db", ns=(1, 1))  # a later build's: another stamp
    (state / "graph.db").unlink()
    (state / "CURRENT").write_text(json.dumps({"rev": REV1}))
    info = build_index(db, repo)
    assert info["defs"] == 6 and index_is_fresh(Path(info["index"]), db)
    (state / "CURRENT").write_text(json.dumps({"rev": REV2}))
    assert not index_is_fresh(Path(info["index"]), db)
    assert gh.graph_file(str(db)) == str(state / "graphs" / REV2 / "graph.db")


def test_hook_says_nothing_when_the_graph_cannot_follow_an_edit(tmp_path):
    """No git repository: nothing can bring this graph up to date, and what it says of the file is wrong by two lines."""
    repo, db = _repo(tmp_path)
    idx = Path(build_index(db, repo)["index"])
    hit = "pkg/types.py:9:        self.fail('bad')\n"
    assert _hook(repo, idx, hit, pattern="fail")
    (repo / "pkg" / "types.py").write_text("import os\n\n" + TYPES)
    log = tmp_path / "hook.log"
    assert _hook(repo, idx, hit, pattern="fail", log=log) == ""
    assert json.loads(log.read_text())["behind"] is True


@pytest.fixture
def built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Repo, Path]:
    """A repository with its graph and index, as ``code-intel build`` and ``setup --grep-hook`` leave them."""
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = Repo(tmp_path / "repo")
    repo.write(".gitignore", ".code-intel/\n")
    repo.write("pkg/types.py", TYPES)
    repo.write("notes.json", "{}\n")
    repo.commit("types")
    db = repo.path / ".code-intel" / "graph.db"
    build(repo.path, db, incremental=False)
    return repo, Path(build_index(db, repo.path)["index"])


def _edited(repo: Repo) -> None:
    repo.write("pkg/types.py", "import os\n\n" + TYPES.replace("def convert", "def change"))


def _committed(repo: Repo) -> None:
    _edited(repo)
    repo.commit("change")


def _added(repo: Repo) -> None:
    repo.write("pkg/more.py", "from pkg.types import Choice\n\n\ndef more(c: Choice):\n    c.fail('x')\n")
    repo.git("add", "-A")


def _built(repo: Repo) -> None:
    _edited(repo)
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=True)


@pytest.mark.parametrize(
    ("change", "caller"),
    [
        (_edited, "Choice.change (pkg/types.py:9)"),
        (_committed, "Choice.change (pkg/types.py:9)"),
        (_added, "more (pkg/more.py:5)"),
        (_built, "Choice.change (pkg/types.py:9)"),
    ],
)
def test_hook_answers_for_the_code_as_it_is(built: tuple[Repo, Path], change: Callable[[Repo], None], caller: str) -> None:
    repo, idx = built
    assert "Choice.convert (pkg/types.py:7)" in _hook(repo.path, idx, "")
    change(repo)
    assert caller in _hook(repo.path, idx, "")
    assert not gh.Index(str(idx), str(repo.path)).behind()


@pytest.mark.parametrize("from_before", [False, True], ids=["", "with an index from before"])
@pytest.mark.parametrize("how", ["moved", "copied"])
def test_hook_answers_in_a_project_that_was_moved_or_copied(built: tuple[Repo, Path], how: str, from_before: bool) -> None:
    repo, idx = built
    if from_before:
        with sqlite3.connect(idx) as con:
            con.execute("UPDATE meta SET v = ? WHERE k = 'db'", (str(repo.path / ".code-intel" / "graph.db"),))
            con.execute("UPDATE meta SET v = '1' WHERE k = 'format'")
    there = repo.path.parent / "there"
    shutil.copytree(repo.path, there, symlinks=True) if how == "copied" else shutil.move(repo.path, there)
    moved = there / idx.relative_to(repo.path)
    assert "Choice.convert (pkg/types.py:7)" in _hook(there, moved, "")
    (there / "pkg/types.py").write_text("import os\n\n" + TYPES.replace("def convert", "def change"))
    assert "Choice.change (pkg/types.py:9)" in _hook(there, moved, "")
    if how == "copied":
        assert "Choice.convert (pkg/types.py:7)" in _hook(repo.path, idx, "")


def test_hook_asks_for_no_update_when_nothing_changed(built: tuple[Repo, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, idx = built
    os.utime(repo.path / "pkg/types.py")  # the same text, written again
    repo.git("add", "-A")
    monkeypatch.setattr(gh, "bring_up_to_date", lambda *_args: pytest.fail("nothing changed"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo.path))
    grep = {
        "tool_name": "Grep",
        "cwd": str(repo.path),
        "tool_input": {"pattern": "fail"},
        "tool_response": {"mode": "content", "content": ""},
    }
    assert "Choice.convert" in gh.annotate(grep, str(idx))[0]


def test_no_grep_waits_for_a_language_whose_update_takes_long(built: tuple[Repo, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, idx = built
    cart = "use crate::more::tax;\n\npub fn total() -> u32 { 1 }\n\npub fn order() -> u32 { total() + tax() }\n"
    repo.write("Cargo.toml", '[package]\nname = "cart"\nversion = "0.1.0"\nedition = "2021"\n')
    repo.write("src/lib.rs", "mod both;\nmod cart;\nmod more;\n")
    repo.write("src/cart.rs", cart)
    repo.write("src/more.rs", "use crate::cart::total;\n\npub fn more() -> u32 { total() }\n\npub fn tax() -> u32 { 2 }\n")
    repo.write("src/both.rs", "use crate::{cart::total, more::tax};\n\npub fn both() -> u32 { total() + tax() }\n")
    repo.commit("rust")
    db = repo.path / ".code-intel" / "graph.db"
    build(repo.path, db, incremental=False)
    build_index(db, repo.path)
    hits = "src/cart.rs:5:pub fn order\nsrc/more.rs:3:pub fn more\n"
    said = _hook(repo.path, idx, hits, pattern="total")
    assert "5: def order" in said and "3: def more" in said and "src/cart.rs:total (Function, line 3)" in said
    repo.write("src/cart.rs", "// Every line has moved.\n" + cart)
    repo.write("src/new.rs", "// nothing yet\n")
    with monkeypatch.context() as nothing:
        nothing.setattr(gh, "_begin", lambda *_args: pytest.fail("nobody waits for this"))
        assert not gh.Index(str(idx), str(repo.path)).behind()
    said = _hook(repo.path, idx, hits, pattern="total")
    assert "3: def more" in said and "5: " not in said and "src/cart.rs:" not in said  # what stands in its lines now is not known
    said = _hook(repo.path, idx, hits, pattern="tax")
    assert "src/more.rs:tax (Function, line 5)" in said and "both (src/both.rs:3)" in said and "src/cart.rs:" not in said
    _edited(repo)
    assert "Choice.change (pkg/types.py:9)" in _hook(repo.path, idx, "")
    assert not gh.Index(str(idx), str(repo.path)).behind()


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen]:
    """The updates that the hook starts."""
    updates, start = [], subprocess.Popen

    def note(command, **options):
        update = start(command, **options)
        if "code_intel.agent.grep_index" in command:
            updates.append(update)
        return update

    monkeypatch.setattr(subprocess, "Popen", note)
    monkeypatch.setattr(gh, "WAIT_S", 60)
    return updates


def _greps(repo: Repo, idx: Path, count: int = 4) -> tuple[list[threading.Thread], list[bool]]:
    """Several Greps at once, and what each was told."""
    said: list[bool] = []
    index = gh.Index(str(idx), str(repo.path))
    asked = [threading.Thread(target=lambda: said.append(gh.bring_up_to_date(index, str(idx)))) for _ in range(count)]
    for thread in asked:
        thread.start()
    return asked, said


def test_greps_that_run_together_share_one_update(built: tuple[Repo, Path], started: list[subprocess.Popen]) -> None:
    repo, idx = built
    _edited(repo)
    asked, said = _greps(repo, idx)
    for thread in asked:
        thread.join(90)
    assert said == [True] * 4 and len(started) == 1


@pytest.mark.parametrize("dies", [True, False], ids=["it is killed", "it ends without having done anything"])
def test_whoever_waits_for_an_update_that_leaves_shares_the_next_one(
    built: tuple[Repo, Path], started: list[subprocess.Popen], dies: bool
) -> None:
    """While the one before lives nobody starts another, and none that comes after it is taken for it."""
    repo, idx = built
    _edited(repo)
    held = gh.hold(str(idx.with_suffix(".refreshing")))
    assert held is not None
    before = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, pass_fds=(held,))
    os.close(held)
    asked, said = _greps(repo, idx)
    time.sleep(0.5)
    assert not started and not said
    if dies:
        before.kill()
    before.communicate(b"\n")
    for thread in asked:
        thread.join(90)
    assert said == [True] * 4 and len(started) == 1


def test_an_update_that_is_killed_is_begun_again(built: tuple[Repo, Path], started: list[subprocess.Popen]) -> None:
    repo, idx = built
    _edited(repo)
    asked, said = _greps(repo, idx)
    while not started:
        time.sleep(0.01)
    started[0].kill()
    for thread in asked:
        thread.join(90)
    assert said == [True] * 4 and len(started) == 2


def test_an_update_that_fails_is_not_begun_again_by_those_that_waited(built: tuple[Repo, Path], started: list[subprocess.Popen]) -> None:
    repo, idx = built
    _edited(repo)
    (repo.path / ".code-intel.toml").write_text("[exclude]\npatterns = 3\n")
    asked, said = _greps(repo, idx)
    for thread in asked:
        thread.join(90)
    assert said == [False] * 4 and len(started) == 1
    (repo.path / ".code-intel.toml").unlink()
    assert gh.bring_up_to_date(gh.Index(str(idx), str(repo.path)), str(idx)) and len(started) == 2


def test_a_file_that_went_and_came_back(built: tuple[Repo, Path]) -> None:
    """git names it all the time, and an index made meanwhile has no row for what it holds."""
    repo, idx = built
    repo.write("pkg/use.py", "from pkg.types import Choice\n\n\ndef use(c: Choice):\n    c.fail('x')\n")
    repo.commit("use")
    assert "use (pkg/use.py:5)" in _hook(repo.path, idx, "")
    (repo.path / "pkg/use.py").unlink()
    assert "use (pkg/use.py:5)" not in _hook(repo.path, idx, "")
    repo.git("checkout", "-q", "--", "pkg/use.py")
    assert "use (pkg/use.py:5)" in _hook(repo.path, idx, "")


@pytest.mark.parametrize("named", ["1", "2", gh.SCHEMA.replace("sha256", "sha1")], ids=["1", "2", "by its tables"])
def test_an_index_with_other_tables_is_made_again(built: tuple[Repo, Path], named: str) -> None:
    """Whatever number the version that wrote it had counted to."""
    repo, idx = built
    with sqlite3.connect(idx) as con:
        con.execute("ALTER TABLE files RENAME COLUMN sha256 TO sha1")
        con.execute("UPDATE meta SET v = ? WHERE k = 'format'", (named,))
    assert "Choice.convert (pkg/types.py:7)" in _hook(repo.path, idx, "")


def test_a_grep_in_a_folder_beside_the_project(built: tuple[Repo, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An agent can have several folders open: the hook still speaks of its own project, and has nothing to update."""
    repo, idx = built
    monkeypatch.setattr(gh, "bring_up_to_date", lambda *_args: pytest.fail("nothing changed"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo.path))
    grep = {
        "tool_name": "Grep",
        "cwd": str(tmp_path),
        "tool_input": {"pattern": "fail"},
        "tool_response": {"mode": "content", "content": ""},
    }
    assert "Choice.convert" in gh.annotate(grep, str(idx))[0]


def test_hook_gives_up_in_time_and_the_next_grep_has_it(built: tuple[Repo, Path]) -> None:
    repo, idx = built
    _edited(repo)
    assert _hook(repo.path, idx, "", wait_s=0) == ""
    assert "Choice.change (pkg/types.py:9)" in _hook(repo.path, idx, "")


def test_hook_is_silent_when_it_has_nothing_to_say_or_fails(tmp_path):
    repo, db = _repo(tmp_path)
    idx = Path(build_index(db, repo)["index"])
    assert _hook(repo, idx, "pkg/types.py:7: x\n", tool="Read") == ""
    assert _hook(repo, tmp_path / "missing.sqlite", "pkg/types.py:7: x\n") == ""
    assert _hook(repo, idx, "README.md:1: fail\n", pattern="zzz_nothing") == ""
    assert _hook(repo, idx, "", raw="not json") == ""  # bad input: exit 0, no output


def test_hook_reads_identifiers_out_of_regex_patterns():
    assert gh.idents(r"\.fail\(") == ["fail"]
    assert gh.idents(r"def (get_default|resolve_command)\b") == ["get_default", "resolve_command"]
    assert gh.idents(r"self\.ctx") == ["ctx"]
    assert gh.idents("class Foo") == ["Foo"]


def _bash(repo: Path, command: str, stdout: str) -> dict:
    return {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": command}, "tool_response": {"stdout": stdout, "stderr": ""}}


@pytest.mark.parametrize(
    "command, stdout",
    [
        ("rg -n fail", "pkg/types.py:7:        self.fail('bad')"),
        ("cd pkg && grep -rn fail . | head", "other output\n./types.py:7:        self.fail('bad')"),
        ("git grep -n -e 'fail' -- pkg/types.py", "pkg/types.py:7:        self.fail('bad')"),
        ("rg --glob '*.py' -n 'fail' pkg/types.py", "7:        self.fail('bad')"),
        ("echo before\ngrep -n fail pkg/types.py", "before\n7:        self.fail('bad')"),
        ("ls pkg && grep -rn fail pkg | head", "pkg/types.py:10: unrelated\npkg/types.py:7:        self.fail('bad')"),
        ("rg -n -- fail pkg/types.py", "7:        self.fail('bad')"),
        ("grep -n --color fail pkg/types.py", "7:        self.fail('bad')"),
        ("grep -n fail pkg/types.py 2>/dev/null", "7: self.fail('bad')"),
        ("grep -n fail pkg/types.py 2>&1", "7: self.fail('bad')"),
        ("grep -n fail pkg/types.py > out.txt", "7: self.fail('bad')"),
        ("LC_ALL=C grep -n fail pkg/types.py", "7: self.fail('bad')"),
        ("! grep -n fail pkg/types.py", "7: self.fail('bad')"),
        ("time grep -n fail pkg/types.py", "7: self.fail('bad')"),
        ("command grep -n fail pkg/types.py", "7: self.fail('bad')"),
        ("/usr/bin/grep -n fail pkg/types.py", "7: self.fail('bad')"),
        ("egrep -n fail pkg/types.py", "7: self.fail('bad')"),
        ("fgrep -n fail pkg/types.py", "7: self.fail('bad')"),
        ("for f in a b; do grep -rn fail pkg; done", "pkg/types.py:7: self.fail('bad')"),
        ("if true; then rg -n fail pkg; fi", "pkg/types.py:7: self.fail('bad')"),
        ("git -C pkg grep -n fail", "types.py:7: self.fail('bad')"),
        ("cat <<'EOF'\nIt's not code\nEOF\ngrep -rn fail pkg", "pkg/types.py:7: self.fail('bad')"),
        ("grep -rn fail pkg; echo 'truncated", "pkg/types.py:7: self.fail('bad')"),
        ('echo "$(grep -n fail pkg/types.py)"', "7: self.fail('bad')"),
        ("lines=$(grep -n fail pkg/types.py)", "7: self.fail('bad')"),
    ],
)
def test_shell_hits_and_callers(tmp_path, command, stdout):
    repo, db = _repo(tmp_path)
    index = Path(build_index(db, repo)["index"])
    answer = _hook(repo, index, "", raw=json.dumps(_bash(repo, command, stdout)))
    assert "in Choice.convert -> calls ParamType.fail" in answer
    assert "10: def Context.fail" not in answer
    assert "Choice.convert (pkg/types.py:7)" in answer


@pytest.mark.parametrize("command", ["rg -l fail", "grep fail pkg/types.py", "git grep --files-with-matches fail"])
def test_shell_without_line_numbers_still_names_callers(tmp_path, command):
    repo, db = _repo(tmp_path)
    index = Path(build_index(db, repo)["index"])
    text = _hook(repo, index, "", raw=json.dumps(_bash(repo, command, "pkg/types.py\n7:fail\npkg/types.py:7:fail")))
    assert "Choice.convert (pkg/types.py:7)" in text and "per hit" not in text


@pytest.mark.parametrize("command", ["ls", "npm test", "npm test | grep fail", "cat a | rg fail", "cat a | \n grep fail", "echo 'rg fail'"])
def test_shell_filter_does_not_open_index(tmp_path, monkeypatch, command):
    index = tmp_path / "index"
    index.touch()
    monkeypatch.setattr(gh, "Index", lambda *args: pytest.fail("opened the index"))
    assert gh.annotate(_bash(tmp_path, command, "fail"), str(index)) == ("", {})


def test_shell_keeps_names_but_no_relative_hits_in_an_unknown_directory(tmp_path):
    repo, db = _repo(tmp_path)
    index = Path(build_index(db, repo)["index"])
    data = _bash(repo, 'cd "$ROOT" && grep -rn fail .', "pkg/types.py:7: self.fail('bad')")
    text, stats = gh.annotate(data, str(index))
    assert "Choice.convert" in text and stats["hits"] == 0
    assert not gh.annotate(_bash(repo, "cat <<EOF\ngrep fail\nEOF", ""), str(index))[0]
    assert not gh.annotate(_bash(repo, "echo '$(grep fail)'", ""), str(index))[0]


def test_installed_shell_hooks_speak_once_and_only_for_known_names(tmp_path):
    repo, db = _repo(tmp_path)
    build_index(db, repo)
    settings = repo / ".claude/settings.local.json"
    setup = ["setup", "--repo", str(repo), "--agents", "claude", "--grep-hook", "--no-mcp"]
    assert CliRunner().invoke(cli, setup).exit_code == 0
    groups = json.loads(settings.read_text())["hooks"]["PostToolUse"]
    handlers = [h for g in groups if g["matcher"] == "Bash" for h in g["hooks"]]
    assert {h["if"] for h in handlers} == {
        "Bash(rg *)",
        "Bash(grep *)",
        "Bash(git grep *)",
        "Bash(git -C * grep *)",
        "Bash(/usr/bin/grep *)",
        "Bash(egrep *)",
        "Bash(fgrep *)",
    }

    def replies(command, stdout, rules):
        return [
            r.stdout
            for h in handlers
            if h["if"] in rules
            and (
                r := subprocess.run(
                    h["command"],
                    shell=True,
                    cwd=repo,
                    env={**os.environ, "CLAUDE_PROJECT_DIR": str(repo)},
                    input=json.dumps(_bash(repo, command, stdout)),
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=30,
                )
            ).stdout
        ]

    hits = "pkg/types.py:7:        self.fail('bad')"
    [answer] = replies("rg -n fail", hits, ["Bash(rg *)"])
    assert "Choice.convert" in answer
    [answer] = replies("git -C pkg grep -n fail", "types.py:7: self.fail('bad')", ["Bash(git -C * grep *)"])
    assert "in Choice.convert -> calls ParamType.fail" in answer
    [answer] = replies("git grep -n fail; git -C . grep -n Choice", hits, ["Bash(git grep *)", "Bash(git -C * grep *)"])
    assert answer.count("definitions named") == 1
    for program in ("/usr/bin/grep", "egrep", "fgrep"):
        [answer] = replies(f"{program} -rn fail pkg", hits, [f"Bash({program} *)"])
        assert "in Choice.convert -> calls ParamType.fail" in answer
    [answer] = replies("rg -n fail; grep -rn Choice pkg", hits + "\npkg/types.py:5:class Choice", ["Bash(rg *)", "Bash(grep *)"])
    assert answer.count("definitions named") == 1 and "Choice" in answer and "fail" in answer
    assert not replies("rg -n absent", hits, ["Bash(rg *)"])


def test_old_hook_is_announced_and_upgraded(tmp_path, monkeypatch):
    repo, db = _repo(tmp_path)
    monkeypatch.chdir(repo)
    build_index(db, repo)
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir()
    old = st.hook_command(sys.executable, ".code-intel/grep_hook.sqlite", True)
    group = {"matcher": "Grep", "hooks": [{"type": "command", "command": old, "timeout": 10}]}
    settings.write_text(json.dumps({"hooks": {"PostToolUse": [group]}}))
    run = CliRunner().invoke
    args = ["check", "--db", str(db)]
    assert "setup --agents claude --grep-hook" in run(cli, args).stderr
    result = run(cli, ["setup", "--repo", str(repo), "--agents", "claude", "--grep-hook", "--no-mcp"])
    assert "updated   .claude/settings.local.json" in result.output
    assert "setup --agents claude --grep-hook" not in run(cli, args).stderr


def test_setup_grep_hook_keeps_other_settings_and_removes_cleanly(tmp_path):
    repo, _ = _repo(tmp_path)
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    mine = {
        "permissions": {"allow": ["Bash(ls:*)"]},
        "hooks": {"PostToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "fmt"}]}]},
    }
    settings.write_text(json.dumps(mine))
    run = CliRunner().invoke
    args = ["setup", "--repo", str(repo), "--python", sys.executable, "--agents", "claude", "--grep-hook", "--no-mcp"]
    r = run(cli, args)
    assert r.exit_code == 0, r.output
    assert "grep-hook index: 6 defs, 1 calls" in r.output and "updated   .claude/settings.local.json" in r.output
    data = json.loads(settings.read_text())
    assert data["permissions"] == mine["permissions"]
    assert data["hooks"]["PostToolUse"][0] == mine["hooks"]["PostToolUse"][0]
    ours = data["hooks"]["PostToolUse"][1]
    assert ours["matcher"] == "Grep" and "-I -S" in ours["hooks"][0]["command"]
    assert '--index "$CLAUDE_PROJECT_DIR/.code-intel/grep_hook.sqlite"' in ours["hooks"][0]["command"]
    assert not (repo / ".mcp.json").exists() and not (repo / "CLAUDE.md").exists()  # --no-mcp
    r = run(cli, args)
    assert "unchanged .claude/settings.local.json" in r.output and "unchanged .code-intel/grep_hook.sqlite" in r.output
    r = run(cli, ["setup", "--repo", str(repo), "--agents", "claude", "--remove", "--no-mcp"])
    assert r.exit_code == 0, r.output
    assert json.loads(settings.read_text()) == mine and not (repo / ".code-intel" / "grep_hook.sqlite").exists()


def test_setup_grep_hook_refusals(tmp_path):
    repo, _ = _repo(tmp_path)
    with pytest.raises(ValueError, match="include claude"):
        st.run_setup(repo, ".code-intel/graph.db", ["codex"], grep_hook=True)
    with pytest.raises(ValueError, match="--no-mcp with nothing"):
        st.run_setup(repo, ".code-intel/graph.db", ["claude"], no_mcp=True)
    (repo / ".code-intel" / "graph.db").unlink()
    r = CliRunner().invoke(cli, ["setup", "--repo", str(repo), "--agents", "claude", "--grep-hook", "--no-mcp"])
    assert r.exit_code == 1 and "run `code-intel build` first" in r.output
    bad = repo / ".claude" / "settings.local.json"
    bad.parent.mkdir()
    bad.write_text("{nope")
    assert st.apply_claude_hook(bad, "x grep_hook.py --index y", False).action == "refused"
    assert bad.read_text() == "{nope"


def test_rules_block_mentions_the_hook_only_when_it_is_on():
    assert st.HOOK_RULE not in st.rules_block()
    assert st.HOOK_RULE in st.rules_block(grep_hook=True)
