"""The review skill pack (integrations/claude-code) and `code-intel setup --review`, which installs it."""

from __future__ import annotations

import json

import pytest

from code_intel.tests import test_review_checks as base
from code_intel.tests.test_review_checks import _change


@pytest.fixture
def shop(git_repo):
    return base.shop.__wrapped__(git_repo)


def test_review_pack_install_is_idempotent_and_safe(tmp_path):
    from code_intel.review.install import MARKER, install_review_pack, pack_files

    names = {rel for _, rel in pack_files()}
    assert "skills/code-intel-review/SKILL.md" in names
    assert {"agents/review-area.md", "agents/review-lens.md", "agents/review-crosscheck.md",
            "agents/review-premortem.md", "agents/review-owner.md"} <= names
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


def test_review_agents_have_frontmatter():
    from code_intel.review.install import pack_files

    for src, rel in pack_files():
        if rel.startswith("agents/"):
            head = src.read_text().split("---")[1]
            assert "name: " + src.stem in head and "description: " in head and "tools: " in head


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


def test_review_context_flag_prints_the_graph_context(shop):
    from click.testing import CliRunner

    from code_intel.cli import cli

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    res = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--context"])
    assert "Graph context per changed symbol" in res.output
    assert "shop/orders.py:5 in order_total [outside diff]" in res.output
    data = json.loads(CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache",
                                               "--context", "--format", "json"]).output)
    assert "order_total" in data["context"]


def test_skill_points_at_commands_that_exist():
    from code_intel.cli import cli
    from code_intel.review.install import pack_files

    skill = next(src for src, rel in pack_files() if rel.endswith("SKILL.md")).read_text()
    review = cli.commands["review"]
    flags = {o for p in review.params for o in getattr(p, "opts", [])}
    for flag in ("--format", "--out", "--description", "--context"):
        assert flag in skill and flag in flags
