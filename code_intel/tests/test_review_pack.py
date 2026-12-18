"""The review skill pack (integrations/claude-code) and `code-intel setup --review`, which installs it."""

from __future__ import annotations

import json
import re

import pytest

from code_intel.tests import test_review_checks as base
from code_intel.tests.test_review_checks import _change


@pytest.fixture
def shop(git_repo):
    return base.shop.__wrapped__(git_repo)  # type: ignore[attr-defined]  # pytest keeps the plain function there


def test_review_pack_install_is_idempotent_and_safe(tmp_path):
    from code_intel.review.install import MARKER, install_review_pack, pack_files

    names = {rel for _, rel in pack_files()}
    assert {"skills/code-intel-review/SKILL.md", "skills/review-with-code-intel/SKILL.md"} <= names
    assert {
        "agents/review-area.md",
        "agents/review-lens.md",
        "agents/review-crosscheck.md",
        "agents/review-premortem.md",
        "agents/review-owner.md",
    } <= names
    first = install_review_pack(tmp_path)
    assert {c.action for c in first} == {"write"}
    skill = (tmp_path / ".claude/skills/code-intel-review/SKILL.md").read_text()
    assert skill.startswith("---\nname: code-intel-review") and MARKER in skill
    assert {c.action for c in install_review_pack(tmp_path)} == {"unchanged"}
    own = tmp_path / ".claude/agents/review-owner.md"
    own.write_text("my own agent\n")  # a user file without the marker is never touched
    again = {c.path.name: c.action for c in install_review_pack(tmp_path)}
    assert again["review-owner.md"] == "refused" and own.read_text() == "my own agent\n"
    gone = install_review_pack(tmp_path, remove=True)
    assert {c.action for c in gone} == {"remove", "refused"}
    assert own.exists() and not (tmp_path / ".claude/skills/code-intel-review/SKILL.md").exists()


# What a reviewer may run: reading tools, git's read commands, code-intel's review and why, and code-intel's MCP tools.
# The docs and the skill promise read-only reviewers; this is the check that keeps the promise.
_READ_ONLY = {"Read", "Grep", "Glob"}
_READ_ONLY_BASH = {"git diff", "git show", "git log", "code-intel review", "code-intel why"}


def test_review_agents_have_frontmatter_and_read_only_tools():
    import re

    from code_intel.review.install import pack_files

    agents = [src for src, rel in pack_files() if rel.startswith("agents/")]
    assert len(agents) == 5
    for src in agents:
        head = src.read_text().split("---")[1]
        assert "name: " + src.stem in head and "description: " in head and "tools: " in head
        line = re.search(r"^tools: (.*)$", head, re.MULTILINE)
        assert line, f"{src.name}: no tools line"
        tools = [t.strip() for t in line.group(1).split(",")]
        for tool in tools:
            bash = re.fullmatch(r"Bash\((.+?):\*\)", tool)
            ok = tool in _READ_ONLY or tool.startswith("mcp__codeintel__") or (bash and bash.group(1) in _READ_ONLY_BASH)
            assert ok, f"{src.name}: {tool!r} is not a read-only tool"


def test_setup_review_installs_the_pack_next_to_the_mcp_setup(tmp_path):
    from click.testing import CliRunner

    from code_intel.cli import cli

    setup = cli.commands["setup"]
    assert any(p.name == "review" for p in setup.params)
    res = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path), "--agents", "claude", "--review"])
    assert res.exit_code == 0, res.output
    assert (tmp_path / ".claude/skills/code-intel-review/SKILL.md").is_file()
    assert (tmp_path / ".claude/agents/review-crosscheck.md").is_file()
    assert (tmp_path / ".mcp.json").is_file()  # the plain setup still ran
    res = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path), "--agents", "claude", "--review", "--remove"])
    assert res.exit_code == 0, res.output
    assert not (tmp_path / ".claude/skills/code-intel-review/SKILL.md").exists()
    plain = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path / "other"), "--agents", "claude", "--dry-run"])
    assert "code-intel-review" not in plain.output  # without --review nothing of the pack is touched


def test_setup_review_serves_every_tool_the_pack_calls(tmp_path):
    from click.testing import CliRunner

    from code_intel.cli import cli
    from code_intel.mcp.surface import CORE_TOOLS, ENV_VAR, OPTIONAL_TOOLS, enabled_tools
    from code_intel.review.install import REVIEW_TOOLS, pack_files

    server_tools = set(CORE_TOOLS) | set(OPTIONAL_TOOLS)
    called: set[str] = set()
    for src, _ in pack_files():
        text = src.read_text(encoding="utf-8")
        called |= set(re.findall(r"mcp__codeintel__([a-z_]+)", text)) | (set(re.findall(r"`([a-z_]+)`", text)) & server_tools)

    def registered_env(*extra):
        res = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path), "--agents", "claude", *extra])
        assert res.exit_code == 0, res.output
        return json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]["codeintel"]["env"]

    assert called <= enabled_tools({ENV_VAR: REVIEW_TOOLS})  # a tool the server does not serve is skipped silently
    assert registered_env("--review") == {ENV_VAR: REVIEW_TOOLS}
    assert registered_env("--review", "--tools", "core") == {ENV_VAR: "core"}  # an explicit choice wins
    assert registered_env() == {}  # plain setup: the server's own default


def test_review_context_flag_prints_the_graph_context(shop):
    from click.testing import CliRunner

    from code_intel.cli import cli

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    res = CliRunner().invoke(cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--context"])
    assert "Graph context per changed symbol" in res.output
    assert "shop/orders.py:5 in order_total [outside diff]" in res.output
    data = json.loads(
        CliRunner()
        .invoke(cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--context", "--format", "json"])
        .output
    )
    assert "order_total" in data["context"]


def test_skill_points_at_commands_that_exist():
    from code_intel.cli import cli
    from code_intel.review.install import pack_files

    skill = next(src for src, rel in pack_files() if rel.endswith("SKILL.md")).read_text()
    review = cli.commands["review"]
    flags = {o for p in review.params for o in getattr(p, "opts", [])}
    for flag in ("--format", "--out", "--description", "--context"):
        assert flag in skill and flag in flags


# ── the optional LLM pass (a fake model; no network) ────────────────────────


def test_llm_pass_keeps_only_findings_the_graph_can_place(shop):
    from code_intel.review.engine import review
    from code_intel.review.llm import llm_pass

    _change(shop, "shop/pricing.py", "    if percent > 0:", "    if percent >= 0:")
    report = review(shop.path, "HEAD~1..HEAD")
    seen = {}

    def fake(prompt: str, model: str) -> str:
        seen["prompt"] = prompt
        return json.dumps(
            {
                "findings": [
                    {
                        "path": "shop/pricing.py",
                        "line": 2,
                        "severity": "warning",
                        "symbol": "apply_discount",
                        "title": "a zero percent discount now takes the discount branch",
                    },
                    {"path": "shop/orders.py", "line": 9, "severity": "error", "symbol": "quote", "title": "made up"},
                    {"path": "nowhere.py", "line": 1, "severity": "error", "symbol": "x", "title": "hallucinated"},
                ]
            }
        )

    kept = llm_pass(shop.path, report, complete=fake)
    assert "## Code graph" in seen["prompt"] and "apply_discount" in seen["prompt"]
    assert [(f.path, f.line, f.source) for f in kept] == [("shop/pricing.py", 2, "llm")]
    assert any(f.rule == "llm" for f in report.findings)
    assert "1 kept after the graph check" in report.notes[-1]


def test_llm_arms_dry_run_builds_both_prompts(tmp_path, shop):
    from eval.review.llm_arms import main as arms
    from eval.review.seeded import main as seeded

    cases = tmp_path / "cases.json"
    assert seeded(["--repo", str(shop.path), "--per-kind", "1", "--clean", "0", "--out", str(cases)]) == 0
    assert (
        arms(["--cases", str(cases), "--arms", "plain,graph+llm", "--dry-run", "--limit", "2", "--out", str(tmp_path / "arms.json")]) == 0
    )


def test_a_graph_finding_on_a_symbol_no_block_lists_still_reaches_the_model(shop):
    from code_intel.review.engine import review
    from code_intel.review.model import Finding
    from code_intel.review.pack import MAX_UNLISTED, pack_context

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    report = review(shop.path, "HEAD~1..HEAD")
    on_class = Finding(
        "field-contract",
        "warning",
        0.7,
        "field `Order.total` retyped; 1 reader elsewhere",
        "",
        "shop/orders.py",
        3,
        symbol="shop/orders.py:Order:class",
    )
    quiet = [Finding("config-key", "info", 0.4, f"key {n} read", "", "shop/settings.py", n, symbol="") for n in range(1, 13)]
    report.findings += [*quiet, on_class]
    text = pack_context(report, report.context)
    assert text.startswith("### graph findings on code not listed below")
    head = text.split("\n\n", 1)[0].splitlines()
    assert head[1] == "graph finding: field-contract (warning, 0.70): field `Order.total` retyped; 1 reader elsewhere"
    assert len(head) == 1 + MAX_UNLISTED  # capped, the most severe first
    assert "### modified: `round_price`" in text  # the changed symbols' blocks follow


def test_a_design_rule_finding_is_never_bug_evidence_and_feeds_only_the_design_notes(shop):
    from code_intel.review.engine import review
    from code_intel.review.model import Finding
    from code_intel.review.pack import pack_context

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    report = review(shop.path, "HEAD~1..HEAD")
    changed = report.changed[0]
    drift = Finding(
        "design-drift",
        "info",
        0.7,
        "`round_price` leaves out the input check 3 of its 4 siblings make",
        "",
        changed.path,
        changed.line,
        symbol=changed.id,
    )
    loose = Finding("design-drift", "info", 0.5, "a module departs from its siblings' logging", "", "shop/orders.py", 1)
    report.findings += [drift, loose]
    plain = pack_context(report, report.context)
    assert "design-drift" not in plain and "siblings" not in plain  # neither in a symbol's block nor the unlisted one
    with_design = pack_context(report, report.context, design=True)
    head, patterns = with_design.rsplit("\n\n", 1)
    assert "design-drift" not in head and patterns.splitlines() == [
        "### the repository's own patterns this change departs from (context for design notes, not bugs)",
        f"- {changed.path}:{changed.line}: {drift.title}",  # most confident first
        f"- shop/orders.py:1: {loose.title}",
    ]
