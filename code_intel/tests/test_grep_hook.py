"""The Claude Code Grep hook: setup wiring, the sidecar index, and what the hook says (and refuses to say)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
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
from pipeline.symbol_table import SymbolTable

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
    KnowledgeGraph.serialize(g, SymbolTable(), db.parent / "graph.pickle")
    return repo, db


def _hook(
    repo: Path, index: Path, content: str, pattern: str = "fail", tool: str = "Grep", raw: str | None = None, log: Path | None = None
) -> str:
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
        [sys.executable, "-I", "-S", str(HOOK), "--index", str(index)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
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
        (None, "graph.db", "graph.pickle"),  # legacy: the graph beside its db
        (f'{{"rev": "{REV2}", "sha": "abc"}}', "graph.db", f"graphs/{REV2}/graph.pickle"),  # published
        (f'{{"rev": "{REV2}"}}', f"graphs/{REV2}/graph.db", f"graphs/{REV2}/graph.pickle"),  # a db inside a revision
        ('{"rev": "r9"}', "graph.db", "graph.pickle"),  # CURRENT names no folder
        ("{", "graph.db", "graph.pickle"),  # CURRENT unreadable
    ],
)
def test_hook_finds_the_pickle_where_code_intel_does(tmp_path, current, db_rel, expect_rel):
    """The hook cannot import code_intel, so it resolves CURRENT itself: always to graph_dir's folder."""
    from code_intel.freshness.revisions import graph_dir

    state = tmp_path / ".code-intel"
    (state / "graphs" / REV2).mkdir(parents=True)
    if current is not None:
        (state / "CURRENT").write_text(current)
    db = state / db_rel
    assert gh.graph_pickle(str(db)) == str(graph_dir(db) / "graph.pickle") == str(state / expect_rel)


def test_index_is_built_from_the_published_revision_and_goes_stale_on_the_next(tmp_path):
    """Since revisions, a build leaves only CURRENT and graphs/<rev>/ in the state directory. The index used to
    look for graph.pickle beside graph.db and fail; the hook found no pickle there and never refreshed."""
    repo, db = _repo(tmp_path)
    state = db.parent
    for rev in (REV1, REV2):
        (state / "graphs" / rev).mkdir(parents=True)
        (state / "graphs" / rev / "graph.pickle").write_bytes((state / "graph.pickle").read_bytes())
    os.utime(state / "graphs" / REV2 / "graph.pickle", ns=(1, 1))  # a later build's pickle: another stamp
    (state / "graph.pickle").unlink()
    (state / "CURRENT").write_text(json.dumps({"rev": REV1}))
    info = build_index(db, repo)
    assert info["defs"] == 6 and index_is_fresh(Path(info["index"]), db)
    (state / "CURRENT").write_text(json.dumps({"rev": REV2}))
    assert not index_is_fresh(Path(info["index"]), db)
    assert gh.graph_pickle(str(db)) == str(state / "graphs" / REV2 / "graph.pickle")


def test_hook_never_uses_the_graph_for_an_edited_file(tmp_path):
    repo, db = _repo(tmp_path)
    idx = Path(build_index(db, repo)["index"])
    # two lines inserted on top: line 9 is now the self.fail call; the graph's line 7 is something else
    (repo / "pkg" / "types.py").write_text("import os\n\n" + TYPES)
    text = _hook(repo, idx, "pkg/types.py:9:        self.fail('bad')\n", pattern="self")
    assert "9: in Choice.convert (file edited since the graph was built; callee not resolved)" in text
    assert "ParamType.fail" not in text


@pytest.mark.parametrize("target", ["../moved.py", "../other/pkg/types.py", "beside/pkg/types.py"])
@pytest.mark.parametrize("folder", [True, False])
def test_hook_names_nothing_of_an_edited_file_behind_a_link(tmp_path, target, folder):
    """The graph can cover several repositories in one folder: a link to the one beside (beside/) leads out too."""
    repo, db = _repo(tmp_path)
    idx = Path(build_index(db, repo)["index"])
    there = repo / target
    there.parent.mkdir(parents=True, exist_ok=True)
    there.write_text("import os\n\n" + TYPES)
    (repo / "pkg" / "types.py").unlink()
    if folder and there.name == "types.py":
        (repo / "pkg").rmdir()
        (repo / "pkg").symlink_to(there.parent)
    else:
        (repo / "pkg" / "types.py").symlink_to(there)
    assert "in Choice.convert" not in _hook(repo, idx, "pkg/types.py:9:        self.fail('bad')\n", pattern="self")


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
    (repo / ".code-intel" / "graph.pickle").unlink()
    r = CliRunner().invoke(cli, ["setup", "--repo", str(repo), "--agents", "claude", "--grep-hook", "--no-mcp"])
    assert r.exit_code == 1 and "run `code-intel build` first" in r.output
    bad = repo / ".claude" / "settings.local.json"
    bad.parent.mkdir()
    bad.write_text("{nope")
    assert st.apply_claude_hook(bad, "x grep_hook.py --index y", False).action == "refused"
    assert bad.read_text() == "{nope"


def test_rules_block_mentions_the_hook_only_when_it_is_on():
    assert st.HOOK_RULE not in st.rules_block(["callers"], "g.db")
    assert st.HOOK_RULE in st.rules_block(["callers"], "g.db", grep_hook=True)
