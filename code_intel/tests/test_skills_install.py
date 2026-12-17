"""`code-intel setup --skills`: the skill pack, its always-loaded index, idempotence, removal, foreign files kept."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.skills.install import BLOCK_START, INDEX, MARKER, PREFIX, Skill, front_matter, index_block, install_skills, pack

NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
AGENTS = ["claude", "codex"]
SKILLS = pack()


def skill_text(s: Skill) -> str:
    return (s.folder / "SKILL.md").read_text()


def test_every_skill_has_an_index_line_and_every_index_line_a_skill() -> None:
    assert {s.name for s in SKILLS} == set(INDEX)  # a skill whose front matter is not valid YAML drops out here


def test_front_matter_is_read_as_yaml_so_a_bad_one_is_caught() -> None:
    assert front_matter("---\nname: a\ndescription: x - y\n---\nbody") == {"name": "a", "description": "x - y"}
    assert front_matter("---\nname: a\ndescription: finds X: who calls it\n---\nbody") == {}


@pytest.mark.parametrize("skill", SKILLS, ids=lambda s: s.name)
def test_skill_meets_the_agent_skills_format(skill: Skill) -> None:
    assert NAME.match(skill.name) and len(skill.name) <= 64
    assert 0 < len(skill.description) <= 1024 and "<" not in skill.description and ">" not in skill.description
    assert len(skill_text(skill).splitlines()) <= 500


@pytest.mark.parametrize("skill", SKILLS, ids=lambda s: s.name)
def test_skill_name_says_it_is_code_intel(skill: Skill) -> None:
    assert skill.name.startswith(PREFIX)  # Codex lists skills by name only; the prefix also marks a stale folder as ours


@pytest.mark.parametrize("skill", SKILLS, ids=lambda s: s.name)
def test_skill_ends_with_a_checkable_gate(skill: Skill) -> None:
    assert "## Before you answer (gate)" in skill_text(skill)


@pytest.mark.parametrize("skill", SKILLS, ids=lambda s: s.name)
def test_every_command_a_skill_names_exists(skill: Skill) -> None:
    for command in set(re.findall(r"`code-intel ([a-z-]+)", skill_text(skill))):
        assert command in cli.commands, f"{skill.name} names `code-intel {command}`, which does not exist"


def test_issue_questions_get_a_method_line_not_a_procedure_file() -> None:
    block = index_block(SKILLS, ".claude/skills")
    issue = next(line for line in block.splitlines() if "stack trace" in line)
    assert "Grep" in issue and "code-intel where" in issue and "SKILL.md" not in issue
    assert all("localize" not in s.name for s in SKILLS)


def test_index_is_small_and_points_at_every_skill() -> None:
    block = index_block(SKILLS, ".claude/skills")
    assert len(block) < 1600  # about 400 tokens, loaded on every request
    assert all(f".claude/skills/{s.name}/SKILL.md" in block for s in SKILLS)


def test_install_writes_the_pack_with_a_marker_and_both_indexes(tmp_path: Path) -> None:
    assert {c.action for c in install_skills(tmp_path, AGENTS)} == {"created"}
    skill_md = (tmp_path / ".claude" / "skills" / "code-intel-call-sites" / "SKILL.md").read_text()
    assert front_matter(skill_md)["name"] == "code-intel-call-sites"
    assert skill_md.rstrip().endswith(MARKER)
    assert (tmp_path / ".agents" / "skills" / "code-intel-impact" / "SKILL.md").is_file()
    assert BLOCK_START in (tmp_path / "CLAUDE.md").read_text()
    assert ".agents/skills/code-intel-impact/SKILL.md" in (tmp_path / "AGENTS.md").read_text()


def test_a_second_install_changes_nothing(tmp_path: Path) -> None:
    install_skills(tmp_path, AGENTS)
    assert {c.action for c in install_skills(tmp_path, AGENTS)} == {"unchanged"}


def test_remove_leaves_the_repository_as_it_was(tmp_path: Path) -> None:
    install_skills(tmp_path, AGENTS)
    assert {c.action for c in install_skills(tmp_path, AGENTS, remove=True)} == {"removed"}
    assert not any(tmp_path.iterdir())


def test_a_foreign_file_is_refused_and_kept(tmp_path: Path) -> None:
    mine = tmp_path / ".claude" / "skills" / "code-intel-why" / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("my own skill\n")
    assert any(c.action == "refused" and c.path == mine for c in install_skills(tmp_path, ["claude"]))
    install_skills(tmp_path, ["claude"], remove=True)
    assert mine.read_text() == "my own skill\n"


def test_a_file_that_is_not_utf8_is_refused_and_kept(tmp_path: Path) -> None:
    mine = tmp_path / ".claude" / "skills" / "code-intel-why" / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"\xff\xfe my own skill")
    assert any(c.action == "refused" and c.path == mine for c in install_skills(tmp_path, ["claude"]))
    assert mine.read_bytes() == b"\xff\xfe my own skill"


def test_a_skill_an_older_pack_shipped_is_taken_out_and_a_users_own_is_kept(tmp_path: Path) -> None:
    skills = tmp_path / ".claude" / "skills"
    old, own = skills / "code-intel-renamed" / "SKILL.md", skills / "code-intel-mine" / "SKILL.md"
    for f, text in [(old, "old procedure\n\n" + MARKER + "\n"), (own, "my own skill\n")]:
        f.parent.mkdir(parents=True)
        f.write_text(text)
    changes = install_skills(tmp_path, ["claude"])
    assert any(c.action == "removed" and c.path == old for c in changes)
    assert not old.parent.exists()
    assert own.read_text() == "my own skill\n" and not any(c.path == own for c in changes)


def test_user_text_in_claude_md_survives_install_and_remove(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("# House rules\n\nUse tabs.\n")
    install_skills(tmp_path, ["claude"])
    assert (tmp_path / "CLAUDE.md").read_text().startswith("# House rules\n\nUse tabs.\n")
    install_skills(tmp_path, ["claude"], remove=True)
    assert (tmp_path / "CLAUDE.md").read_text() == "# House rules\n\nUse tabs.\n"


def setup(repo: Path, *extra: str) -> str:
    run = CliRunner().invoke(cli, ["setup", "--repo", str(repo), "--agents", "claude", "--skills", *extra])
    assert run.exit_code == 0, run.output
    return run.output


def test_setup_skills_dry_run_reports_and_writes_nothing(tmp_path: Path) -> None:
    out = setup(tmp_path, "--dry-run")
    assert "[dry-run] created   .claude/skills/code-intel-call-sites/SKILL.md" in out
    assert "CLAUDE.md" in out and ".mcp.json" in out  # the usual setup still runs
    assert not (tmp_path / ".claude").exists()


def test_setup_skills_installs_and_its_remove_cleans_up(tmp_path: Path) -> None:
    setup(tmp_path)
    assert (tmp_path / ".claude" / "skills" / "code-intel-impact" / "SKILL.md").is_file()
    setup(tmp_path, "--remove")
    assert not (tmp_path / ".claude").exists()


def test_setup_with_an_unknown_agent_writes_nothing(tmp_path: Path) -> None:
    run = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path), "--agents", "claud", "--skills"])
    assert run.exit_code == 2 and "unknown agents" in run.output
    assert not any(tmp_path.iterdir())


def test_when_setup_refuses_its_own_file_the_pack_still_goes_in_and_it_exits_1(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text("{not json")
    run = CliRunner().invoke(cli, ["setup", "--repo", str(tmp_path), "--agents", "claude", "--skills"])
    assert run.exit_code == 1 and "refused" in run.output
    assert (tmp_path / ".claude" / "skills" / "code-intel-impact" / "SKILL.md").is_file()
