"""code-intel setup: MCP registration + managed rules blocks for Claude Code, Codex and Cursor."""

from __future__ import annotations

import json
import stat
import tomllib

import pytest
from click.testing import CliRunner

from code_intel.agent import setup as st
from code_intel.cli import cli
from code_intel.freshness.revisions import RevisionStore
from code_intel.graph_diff import diff_graphs
from code_intel.skills.install import index_block
from code_intel.tests.differential import Repo, build, load
from pipeline.agent_guides import folder_purposes


def _run(repo, *extra):
    return CliRunner().invoke(cli, ["setup", "--repo", str(repo), "--python", "/opt/py", *extra])


def test_setup_writes_all_agents_and_is_idempotent(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("# Shop\n\nKeep this.\n")
    (tmp_path / "CLAUDE.md").chmod(0o644)
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    r = _run(tmp_path)
    assert r.exit_code == 0, r.output
    mcp = json.loads((tmp_path / ".mcp.json").read_text())
    assert mcp["mcpServers"]["other"] == {"command": "x"}
    srv = mcp["mcpServers"][st.SERVER_NAME]
    assert srv["type"] == "stdio" and srv["command"] == "/opt/py"
    assert srv["args"] == ["-P", "-m", "code_intel.mcp.server", "--db", ".code-intel/graph.db"]
    claude = (tmp_path / "CLAUDE.md").read_text()
    assert claude.startswith("# Shop\n\nKeep this.\n\n" + st.BLOCK_START) and claude.count(st.BLOCK_START) == 1
    assert stat.S_IMODE((tmp_path / "CLAUDE.md").stat().st_mode) == 0o644
    codex = tomllib.loads((tmp_path / ".codex" / "config.toml").read_text())
    assert codex["mcp_servers"][st.SERVER_NAME]["args"][:3] == ["-P", "-m", "code_intel.mcp.server"]
    assert (tmp_path / "AGENTS.md").read_text().startswith(st.BLOCK_START)
    mdc = (tmp_path / ".cursor" / "rules" / "code-intel.mdc").read_text()
    assert mdc.startswith("---\n") and "alwaysApply: true" in mdc and st.BLOCK_START in mdc
    assert "type" not in json.loads((tmp_path / ".cursor" / "mcp.json").read_text())["mcpServers"][st.SERVER_NAME]
    before = {p: p.read_text() for p in tmp_path.rglob("*") if p.is_file()}
    r2 = _run(tmp_path)
    assert r2.exit_code == 0 and r2.output.count("unchanged") == 6, r2.output
    assert before == {p: p.read_text() for p in tmp_path.rglob("*") if p.is_file()}


def test_setup_remove_restores_the_users_files(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("# Shop\n\nKeep this.\n")
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    assert _run(tmp_path).exit_code == 0
    r = _run(tmp_path, "--remove")
    assert r.exit_code == 0, r.output
    assert (tmp_path / "CLAUDE.md").read_text() == "# Shop\n\nKeep this.\n"
    assert json.loads((tmp_path / ".mcp.json").read_text()) == {"mcpServers": {"other": {"command": "x"}}}
    assert not (tmp_path / "AGENTS.md").exists() and not (tmp_path / ".codex").exists()
    assert not (tmp_path / ".cursor").exists()


def test_setup_dry_run_writes_nothing_and_bad_config_is_refused(tmp_path):
    r = _run(tmp_path, "--dry-run")
    assert r.exit_code == 0 and "[dry-run] created   CLAUDE.md" in r.output
    assert list(tmp_path.iterdir()) == []
    (tmp_path / ".mcp.json").write_text("{not json")
    r = _run(tmp_path, "--agents", "claude")
    assert r.exit_code == 1 and "refused" in r.output
    assert (tmp_path / ".mcp.json").read_text() == "{not json"


def test_a_file_in_place_of_a_link_is_not_more_open_than_a_new_one(tmp_path):
    new, link = tmp_path / "new", tmp_path / "link"
    st._write(new, "text", dry_run=False)
    usual = stat.S_IMODE(new.stat().st_mode)
    for there, mode in ((0o777, usual), (0o600, 0o600)):
        target = tmp_path / f"target{there}"
        target.write_text("theirs")
        target.chmod(there)
        link.unlink(missing_ok=True)
        link.symlink_to(target)
        st._write(link, "text", dry_run=False)
        assert not link.is_symlink() and stat.S_IMODE(link.stat().st_mode) == mode
        assert target.read_text() == "theirs" and stat.S_IMODE(target.stat().st_mode) == there


def test_rules_name_only_served_tools_and_stay_short():
    core = st.rules_block(["search", "callers", "impact", "context", "sql"], ".code-intel/graph.db")
    assert "`callers` on X" in core and "`search` with" in core and "dead_code" not in core
    legacy = st.rules_block(st.LEGACY_TOOLS, "g.db")
    assert "`context` on X" in legacy and "`query` with" in legacy and "`dead_code`" in legacy
    for block in (core, legacy):
        assert block.startswith(st.BLOCK_START) and block.rstrip().endswith(st.BLOCK_END)
        assert block.count("\n") <= st.MAX_BLOCK_LINES and "MUST" in block


def test_who_uses_it_has_one_rule_that_asks_one_tool_once():
    """Three rules fitted the question, so an agent asked three tools and then searched the text all the same."""
    core = st.rules_block(["search", "callers", "impact", "context", "sql"], "g.db")
    [rule] = [line for line in core.splitlines() if "MUST" in line]
    assert (
        "`callers` on X (`path:X` where you know its file), once" in rule
        and "every other line in the files that names X" in rule
        and "no second tool" in rule
    )


def test_the_review_rule_starts_from_code_intels_review_context_and_asks_for_citations_when_impact_is_served():
    review = st.rules_block(["search", "callers", "impact", "context", "sql"], "g.db")
    assert "**Reviewing a change" in review and "`impact` on each changed symbol" in review and "UNVERIFIED" in review
    # the MCP server serves no review context, so the rule names the command, in the form a model reads
    assert "`code-intel review-context <base>...HEAD --format markdown`" in review
    assert review.index("review-context") < review.index("`impact` on each changed symbol")
    fmt = next(p for p in cli.commands["review-context"].params if p.name == "fmt")
    assert "markdown" in getattr(fmt.type, "choices", ())  # the command the rule names exists, in that form
    assert "**Reviewing a change" not in st.rules_block(["search", "callers", "context"], "g.db")


@pytest.mark.parametrize("where", ["behind_the_block", "in_the_block", "before_any_setup"])
def test_a_tool_that_the_user_always_allows_in_codex_stays_allowed(tmp_path, where):
    """Codex writes the yes into a table of the tool. A second one for the limit of its answers made a file that nobody can read."""
    path, entry = tmp_path / "config.toml", {"command": "/p", "args": ["-m", "x"], "env": {}}
    yes = '[mcp_servers.codeintel.tools.context]  # asked once\napproval_mode = "approve"\n\n[tui]\ntheme = "dark"\n'
    if where != "before_any_setup":
        assert st.apply_codex(path, entry, dry_run=False).action == "created"
        block = path.read_text().replace(
            "[mcp_servers.codeintel.tools.context]\noutput_token_limit", "[mcp_servers.codeintel.tools.sql]\nx"
        )
        path.write_text(
            block.replace(st.TOML_END, yes[: yes.index("\n[tui]")] + st.TOML_END) if where == "in_the_block" else f"{block}\n{yes}"
        )
    else:
        path.write_text(yes)
    before = path.read_text()
    assert st.apply_codex(path, entry, dry_run=False).action == "updated"
    tools = tomllib.loads(path.read_text())["mcp_servers"][st.SERVER_NAME]["tools"]
    assert tools["context"] == {"approval_mode": "approve", "output_token_limit": st.LIMITS["context"]}
    assert tools["explain"] == {"output_token_limit": st.LIMITS["explain"]}
    assert st.apply_codex(path, entry, dry_run=False).action == "unchanged"
    st.apply_codex(path, None, dry_run=False)
    assert (path.read_text() if path.exists() else "") == (
        before if where == "before_any_setup" else yes if where == "behind_the_block" else ""
    )


@pytest.mark.parametrize(
    "own",
    [
        "[mcp_servers.codeintel.tools.context]\noutput_token_limit = 9000 # mine\n",
        "[mcp_servers.codeintel.tools]\ncontext = { approval_mode = 'approve' }\n",
    ],
    ids=["a_limit_of_their_own", "written_in_one_line"],
)
def test_where_the_users_file_has_less_for_a_tool_the_server_is_not_told_that_it_has_all(tmp_path, own):
    path, entry = tmp_path / "config.toml", {"command": "/p", "args": ["-m", "x"], "env": {}}
    path.write_text(own)
    assert st.apply_codex(path, entry, dry_run=False).action == "updated"
    text = path.read_text()
    server = tomllib.loads(text)["mcp_servers"][st.SERVER_NAME]
    assert text.startswith(own) and st.ENV_LONG_ANSWERS not in server.get("env", {})
    assert st.apply_codex(path, entry, dry_run=False).action == "unchanged"
    st.apply_codex(path, None, dry_run=False)
    assert path.read_text() == own


def test_db_inside_the_repo_is_written_relative(tmp_path):
    changes, _ = st.run_setup(tmp_path, str(tmp_path / ".code-intel" / "graph.db"), ["claude"], python="/p")
    args = json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"][st.SERVER_NAME]["args"]
    assert args[-1] == ".code-intel/graph.db"


def test_the_tools_go_into_every_registration_and_the_rules_follow_them(tmp_path):
    from code_intel.mcp.surface import ENV_VAR

    assert _run(tmp_path, "--tools", "core,detect_changes").exit_code == 0

    want = {ENV_VAR: "core,detect_changes"}  # the agent starts the server: a variable in setup's shell never reaches it
    assert json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"][st.SERVER_NAME]["env"] == want
    assert json.loads((tmp_path / ".cursor" / "mcp.json").read_text())["mcpServers"][st.SERVER_NAME]["env"] == want
    assert tomllib.loads((tmp_path / ".codex" / "config.toml").read_text())["mcp_servers"][st.SERVER_NAME]["env"].items() >= want.items()
    assert "detect_changes" in (tmp_path / "AGENTS.md").read_text()
    assert st.ENV_TOOLS == ENV_VAR


GUIDE = "# Shop\n\nWhat the shop sells.\n"


def test_what_setup_writes_is_no_purpose_of_the_folder(tmp_path):
    for block in (st.rules_block(["callers"], "g.db"), index_block([], ".agents/skills")):
        (tmp_path / "AGENTS.md").write_text(block)
        assert folder_purposes(tmp_path) == {}
        (tmp_path / "AGENTS.md").write_text(f"{GUIDE}\n{block}")
        assert folder_purposes(tmp_path) == {".": "What the shop sells."}


@pytest.mark.parametrize("guide", ["", GUIDE], ids=["no guide", "a guide"])
def test_after_setup_no_answer_calls_the_graph_old(tmp_path, guide):
    """The graph has read AGENTS.md, and each form of setup writes there."""
    repo = Repo(tmp_path / "repo")
    repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n')
    # of Rust a question brings in no change by itself: an update takes longer
    repo.write("src/lib.rs", "pub fn price(n: i32) -> i32 { n }\n\npub fn total(n: i32) -> i32 { price(n) + 1 }\n")
    if guide:
        repo.write("AGENTS.md", guide)
    repo.commit("shop")
    db = repo.path / ".code-intel" / "graph.db"
    build(repo.path, db, incremental=False)

    def told() -> str:
        return CliRunner().invoke(cli, ["callers", "price", "--db", str(db), "--repo", str(repo.path)], catch_exceptions=False).output

    before, graph, guides = told(), load(db), repo.path / "AGENTS.md"
    assert "AGENTS.md" not in before
    for form, blocks in (((), 1), (("--skills",), 2), (("--skills", "--remove"), 0)):
        run = _run(repo.path, *form)
        assert run.exit_code == 0 and "bringing the graph up to date with these files" in run.output
        assert (guides.read_text() if guides.exists() else "").count(":start -->") == blocks
        assert told() == before, form
        now = diff_graphs(graph, load(db), all_columns=True)
        assert not (now.nodes_only_a or now.nodes_changed or now.edges_only_a or now.edges_changed)  # only what setup made is new
    guides.write_text(GUIDE.replace("sells", "buys"))
    assert "AGENTS.md changed since the graph was built" in told()


def test_setup_leaves_the_graph_to_a_build_that_runs(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("go.mod", "module shop\n\ngo 1.22\n")
    repo.write("shop.go", "package shop\n\nfunc price(n int) int { return n }\n")
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    with RevisionStore(repo.path / ".code-intel").lock():
        run = _run(repo.path)
    assert run.exit_code == 0 and "`code-intel build --incremental` does it" in run.output and "another build is running" in run.output
