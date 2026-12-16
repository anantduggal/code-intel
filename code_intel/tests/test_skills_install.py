"""`code-intel setup --skills`: the skill pack, its always-loaded index, idempotence, removal, foreign files kept."""

from __future__ import annotations

import re

from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.skills.install import BLOCK_START, MARKER, WHEN, front_matter, index_block, install_skills, pack

NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def test_every_skill_meets_the_agent_skills_format():
    skills = pack()
    assert {s.name for s in skills} == set(WHEN), "every skill needs a WHEN line for the index, and only skills do"
    for s in skills:
        text = (s.folder / "SKILL.md").read_text()
        assert NAME.match(s.name) and len(s.name) <= 64
        assert s.name.startswith("code-intel-")  # Codex lists skills by name only: the name must say what it is
        assert 0 < len(s.description) <= 1024 and "<" not in s.description and ">" not in s.description
        assert len(text.splitlines()) <= 500
        assert "## Before you answer (gate)" in text  # the checkable gate sits at the end of every procedure
        # every command a skill tells the agent to run exists
        for cmd in set(re.findall(r"`code-intel ([a-z-]+)", text)):
            assert cmd in cli.commands, f"{s.name} names `code-intel {cmd}`, which does not exist"


def test_index_is_small_and_points_at_every_skill():
    skills = pack()
    block = index_block(skills, ".claude/skills")
    assert len(block) < 1600  # about 400 tokens, loaded on every request
    for s in skills:
        assert f".claude/skills/{s.name}/SKILL.md" in block


def test_install_is_idempotent_and_removable(tmp_path):
    first = install_skills(tmp_path, ["claude", "codex"])
    assert {c.action for c in first} == {"write"}
    skill_md = tmp_path / ".claude" / "skills" / "code-intel-call-sites" / "SKILL.md"
    assert skill_md.read_text().startswith("---\nname: code-intel-call-sites")
    assert front_matter(skill_md.read_text())["name"] == "code-intel-call-sites"
    assert skill_md.read_text().rstrip().endswith(MARKER)
    assert (tmp_path / ".agents" / "skills" / "code-intel-impact" / "SKILL.md").is_file()
    assert BLOCK_START in (tmp_path / "CLAUDE.md").read_text()
    assert ".agents/skills/code-intel-impact/SKILL.md" in (tmp_path / "AGENTS.md").read_text()
    assert {c.action for c in install_skills(tmp_path, ["claude", "codex"])} == {"unchanged"}
    gone = install_skills(tmp_path, ["claude", "codex"], remove=True)
    assert {c.action for c in gone} == {"remove"}
    assert not any(tmp_path.iterdir())


def test_user_text_and_foreign_files_are_kept(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("# House rules\n\nUse tabs.\n")
    mine = tmp_path / ".claude" / "skills" / "code-intel-why" / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("my own skill\n")
    changes = install_skills(tmp_path, ["claude"])
    assert any(c.action == "refused" and c.path == mine for c in changes)
    assert mine.read_text() == "my own skill\n"
    assert (tmp_path / "CLAUDE.md").read_text().startswith("# House rules\n\nUse tabs.\n")
    install_skills(tmp_path, ["claude"], remove=True)
    assert mine.read_text() == "my own skill\n"
    assert (tmp_path / "CLAUDE.md").read_text() == "# House rules\n\nUse tabs.\n"


def test_setup_skills_option_runs_with_setup(tmp_path):
    res = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path), "--agents", "claude", "--skills", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "[dry-run] write     .claude/skills/code-intel-call-sites/SKILL.md" in res.output
    assert "CLAUDE.md" in res.output and ".mcp.json" in res.output  # the usual setup still runs
    assert not (tmp_path / ".claude").exists()
    res = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path), "--agents", "claude", "--skills"])
    assert res.exit_code == 0 and (tmp_path / ".claude" / "skills" / "code-intel-impact" / "SKILL.md").is_file()
    res = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path), "--agents", "claude", "--skills", "--remove"])
    assert res.exit_code == 0 and not (tmp_path / ".claude").exists()
