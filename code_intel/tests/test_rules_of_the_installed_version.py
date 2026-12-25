"""After an upgrade an agent goes by the rules of the version that is installed, whatever an earlier ``code-intel setup`` left in the project."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import InitializeResult, Tool

from code_intel.agent import setup as st
from code_intel.agent.rules import HOLDS, RULES, rules
from code_intel.cli import cli
from code_intel.explorer.app import create_mcp_server
from code_intel.mcp.surface import CORE_TOOLS, enabled_tools, instructions
from code_intel.skills import install as skills
from code_intel.tests.differential import Repo, build

#: As an earlier version wrote them: a tool that is gone, and a procedure in the file.
OLD_RULES = f"{st.BLOCK_START}\n## Code navigation\n\n- **Who calls X**: MUST call `callers` on X, then `coupling`.\n{st.BLOCK_END}\n"
OLD_INDEX = (
    f"{skills.BLOCK_START}\n## Code questions\n\n- who calls X: `.claude/skills/code-intel-call-sites/SKILL.md`\n{skills.BLOCK_END}\n"
)
OLD_SKILL = f"---\nname: code-intel-call-sites\ndescription: Who calls X\n---\n\n1. Run `code-intel query X`.\n\n{skills.MARKER}\n"
SKILL = ".claude/skills/code-intel-call-sites/SKILL.md"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for name in ("CI", "CODE_INTEL_TOOLS"):
        monkeypatch.delenv(name, raising=False)
    repo = Repo(tmp_path / "repo")
    repo.write("shop.py", "def price(n):\n    return n\n\n\ndef total(n):\n    return price(n) + 1\n")
    repo.commit("shop")
    return repo


def _db(repo: Repo) -> Path:
    return repo.path / ".code-intel" / "graph.db"


def _set_up_by_an_earlier_version(repo: Repo) -> None:
    repo.write("CLAUDE.md", f"# House rules\n\nUse tabs.\n\n{OLD_RULES}\n{OLD_INDEX}\nMore of ours.\n")
    repo.write(SKILL, OLD_SKILL)
    repo.commit("set up")


def _run(repo: Repo, *args: str) -> str:
    run = CliRunner().invoke(cli, [args[0], "--repo", str(repo.path), *args[1:]], catch_exceptions=False)
    assert run.exit_code == 0, run.output
    return run.output


async def _first_question(server: FastMCP) -> tuple[InitializeResult, list[Tool], str]:
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        hello, tools = await client.initialize(), (await client.list_tools()).tools
        answer = await client.call_tool("callers", {"symbol": "price"})
    return hello, tools, "".join(getattr(block, "text", "") for block in answer.content)


def test_after_an_upgrade_one_question_is_enough_for_the_new_rules_and_writes_nothing(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    _set_up_by_an_earlier_version(repo)
    hello, tools, answer = asyncio.run(_first_question(create_mcp_server(_db(repo), repo_path=repo.path)))
    assert "total" in answer
    assert hello.instructions and HOLDS in hello.instructions and rules(CORE_TOOLS).strip() in hello.instructions
    [says] = [tool for tool in tools if HOLDS in (tool.description or "")]
    assert (says.meta or {})["anthropic/alwaysLoad"]  # the description of such a tool is all that a subagent of Claude Code gets
    assert repo.git("status", "--porcelain") == ""


def test_what_holds_is_said_early_and_shortly() -> None:
    assert len(HOLDS.split()) <= 25
    for tools in ("core", "all"):
        said = instructions(enabled_tools({"CODE_INTEL_TOOLS": tools}))
        assert rules(enabled_tools({"CODE_INTEL_TOOLS": tools})).strip() in said
        assert len(said) <= 4000 and said.index(HOLDS) + len(HOLDS) <= 512  # Claude Code cuts at 4,096; Codex asks for the point in 512


def test_no_file_that_setup_writes_has_a_rule_or_a_procedure(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    _run(repo, "setup", "--skills", "--grep-hook")
    written = "\n".join(path.read_text() for path in repo.path.rglob("*") if path.suffix in (".md", ".mdc"))
    assert written.count(st.BLOCK_START) == 3 and written.count(skills.MARKER) == 2 * len(skills.pack())
    texts = [text for _, rule in RULES for text in ([rule] if isinstance(rule, str) else rule.values())]
    texts += [line for skill in skills.pack() for line in skills.procedure(skill).splitlines() if len(line) > 40]
    assert len(texts) > 50 and not [text for text in texts if text in written]


def test_the_commands_that_the_files_name_print_the_rules_and_each_procedure(repo: Repo) -> None:
    named = set(re.findall(r"`code-intel ((?:rules|skill)[^`<]*)`", st.rules_block() + skills.index_block(skills.pack())))
    assert named == {"rules", *(f"skill {skill.name.removeprefix(skills.PREFIX)}" for skill in skills.pack())}
    for command in named:
        run = CliRunner().invoke(cli, command.split())
        assert run.exit_code == 0 and ("## Before you answer (gate)" in run.output or rules(CORE_TOOLS) in run.output)
        assert not run.output.startswith("---") and ("## Before" not in run.output or skills.RULES in run.output)
    with_prefix, without = (CliRunner().invoke(cli, ["skill", name]).output for name in ("code-intel-why", "why"))
    assert with_prefix == without and "gate" in without
    assert all(name.removeprefix(skills.PREFIX) in CliRunner().invoke(cli, ["skill"]).output for name in skills.INDEX)
    assert "is none of call-sites, change" in CliRunner().invoke(cli, ["skill", "nope"]).output


def test_the_rules_name_only_tools_that_are_served() -> None:
    core = rules(["search", "callers", "impact", "context", "sql"])
    assert "`callers` on X" in core and "`search` with" in core and "dead_code" not in core
    assert "`context` on X" in rules(["context"]) and "**Reviewing a change" not in rules(["search", "callers", "context"])
    assert "`dead_code`" in CliRunner().invoke(cli, ["rules", "--tools", "core,dead_code"]).output
    assert "`dead_code`" in CliRunner().invoke(cli, ["rules"], env={"CODE_INTEL_TOOLS": "core,dead_code"}).output


def test_who_uses_it_has_one_rule_that_asks_one_tool_once() -> None:
    """Three rules fitted the question, so an agent asked three tools and then searched the text all the same."""
    [rule] = [line for line in rules(["search", "callers", "impact", "context", "sql"]).splitlines() if "MUST" in line]
    assert "`callers` on X (`path:X` where you know its file), once" in rule
    assert "every other line in the files that names X" in rule and "no second tool" in rule


def test_nothing_that_an_agent_reads_orders_a_second_look_at_the_names_of_an_answer(repo: Repo) -> None:
    """`impact` has followed every name that it lists. A rule or a procedure that has each of them looked up again costs a turn a name."""
    _run(repo, "setup", "--skills")
    read = {str(path): path.read_text() for path in repo.path.rglob("*") if path.suffix in (".md", ".mdc")}
    read |= {name: CliRunner().invoke(cli, ["skill", name]).output for name in skills.INDEX}
    read["the rules"] = said = rules(["search", "callers", "impact", "context", "sql"])
    one, look = r"\b(every|each|all)( the)? (level-\d )?(level|caller|user|name)s?\b", r"`(code-intel )?(sites|callers|impact)\b"
    again = re.compile(rf"{one}[^.]*{look} on|{look}[^.]*on {one}|answer lists callers", re.I)
    for where, text in read.items():
        assert not again.search(text), (where, again.search(text))
        for forbidden in re.findall(r"never look up[^.]*", text, re.I):
            assert "`impact`" in forbidden, (where, forbidden)  # `sites` and `callers` list direct users: the next step has to be asked for
    assert all("Never look up the names in an answer of `impact` again" in read[name] for name in skills.INDEX)
    assert (
        "`impact` on X, once" in said and "no call and no Grep for those names" in said and '"Whole" means that no user is missing' in said
    )


def test_the_review_rule_starts_from_code_intels_review_context_and_asks_for_citations() -> None:
    review = rules(["search", "callers", "impact", "context", "sql"])
    assert "**Reviewing a change" in review and "`impact` on each changed symbol" in review and "UNVERIFIED" in review
    # the MCP server serves no review context, so the rule names the command, in the form a model reads
    assert "`code-intel review-context <base>...HEAD --format markdown`" in review
    assert review.index("review-context") < review.index("`impact` on each changed symbol")
    fmt = next(p for p in cli.commands["review-context"].params if p.name == "fmt")
    assert "markdown" in getattr(fmt.type, "choices", ())  # the command the rule names exists, in that form


# -- a build by a person renews what is there


def _older(text: str) -> str:
    """The file as an earlier version wrote it, with the same options."""
    hook = f"{st.HOOK_RULE}\n" if st.HOOK_RULE in text else ""
    hook += "- **Is X dead or unused**: call `dead_code`.\n" if "--tools core,dead_code" in text else ""
    text = re.sub(rf"(?s){st.BLOCK_START}.*?{st.BLOCK_END}\n", OLD_RULES.replace(st.BLOCK_END, hook + st.BLOCK_END), text)
    text = re.sub(rf"(?s){skills.BLOCK_START}.*?{skills.BLOCK_END}\n", OLD_INDEX, text)
    return text.replace("Run `code-intel skill", "1. Run `code-intel query")


@pytest.mark.parametrize(
    "ways",
    [
        [["--skills"]],
        [["--skills", "--grep-hook"]],
        [["--agents", "claude", "--grep-hook"], []],
        [["--agents", "claude", "--tools", "core,dead_code"], ["--agents", "codex"], ["--agents", "cursor"]],
    ],
    ids=["skills", "a hook", "setup again", "tools by agent"],
)
def test_a_build_writes_what_setup_writes(repo: Repo, monkeypatch: pytest.MonkeyPatch, ways: list[list[str]]) -> None:
    build(repo.path, _db(repo), incremental=False)
    with monkeypatch.context() as patch:  # setup alone: it renews, too
        patch.setattr(st, "renew", lambda *_: [])
        for way in ways:
            _run(repo, "setup", *way)
    now = {path: path.read_text() for path in repo.path.rglob("*") if path.suffix in (".md", ".mdc")}
    assert ("--grep-hook" in ways[-1]) == all(st.HOOK_RULE in text for path, text in now.items() if path.name != "SKILL.md")
    for path, text in now.items():
        path.write_text(_older(text))
        assert path.read_text() != text
    said = _run(repo, "build")
    assert {path: path.read_text() for path in now} == now
    assert said.count("updated  ") == len(now)
    assert "updated  " not in _run(repo, "build")
    _run(repo, "setup", *ways[-1])
    assert {path: path.read_text() for path in now} == now


def test_the_tools_of_a_block_that_holds_the_rules_are_read_from_it() -> None:
    old = f"{st.BLOCK_START}\n{rules(enabled_tools({'CODE_INTEL_TOOLS': 'all'}))}{st.BLOCK_END}\n"
    [tools] = re.findall(r"`code-intel rules --tools ([^`]+)`", st._renewed(old))
    assert rules(enabled_tools({"CODE_INTEL_TOOLS": tools})) in old
    assert st._renewed(f"{st.BLOCK_START}\n{rules(CORE_TOOLS)}{st.BLOCK_END}\n") == st.rules_block()
    before_a_choice = rules(["query", "context", "impact", "detect_changes", "dead_code", "cypher"])
    assert st._renewed(f"{st.BLOCK_START}\n{before_a_choice}{st.BLOCK_END}\n") == st.rules_block()


def test_a_build_in_a_checkout_without_the_settings_changes_nothing(repo: Repo) -> None:
    """The settings of a hook and of a server are often not in git, and the block is."""
    build(repo.path, _db(repo), incremental=False)
    _run(repo, "setup", "--grep-hook", "--tools", "core,dead_code")
    written = (repo.path / "CLAUDE.md").read_text()
    assert st.HOOK_RULE in written and "`code-intel rules --tools core,dead_code`" in written
    for name in (".claude/settings.local.json", ".mcp.json", ".codex/config.toml", ".cursor/mcp.json"):
        (repo.path / name).unlink()
    assert "updated  " not in _run(repo, "build")
    assert (repo.path / "CLAUDE.md").read_text() == written


@pytest.mark.parametrize("name", ["CLAUDE.md", "AGENTS.md"])
def test_the_users_text_and_line_ends_stay(repo: Repo, name: str) -> None:
    quoted = f"# Ours\n\nThe block begins with `{st.BLOCK_START}` and ends with {st.BLOCK_END} at the end.\n\n"
    lost = f"{st.BLOCK_START}\nThis mark lost its last one.\n\n"
    for before, after, ends in (
        (quoted, "\nMore of ours, no line end", "\n"),
        (lost, "\nMore.\n", "\n"),
        (f"{st.BLOCK_END}\n", "", "\n"),
        (quoted, "\nMore.\n", "\r\n"),
        ("\ufeff", "\nMore.\n", "\n"),
    ):
        (repo.path / name).write_bytes((before + OLD_RULES + after).replace("\n", ends).encode())
        _run(repo, "build")
        assert (repo.path / name).read_bytes().decode() == (before + st.rules_block() + after).replace("\n", ends)
        assert "updated  " not in _run(repo, "build")
    for alone in (quoted, lost, f"{st.BLOCK_END}\n{st.BLOCK_START}\n"):  # no block of ours
        (repo.path / name).write_text(alone)
        assert "updated  " not in _run(repo, "build") and (repo.path / name).read_text() == alone


@pytest.mark.parametrize(
    ("fence", "inside"),
    [("```", ""), ("~~~~", ""), ("````", "```\n"), ("~~~", "```\n")],
    ids=["backticks", "tildes", "a shorter fence in it", "another fence in it"],
)
def test_a_block_that_the_user_shows_as_an_example_stays(repo: Repo, fence: str, inside: str) -> None:
    shown = f"The block looks so:\n\n{fence}md\n{inside}{OLD_RULES}{fence}\n\n"
    repo.write("CLAUDE.md", shown + OLD_RULES)
    _run(repo, "build")
    assert (repo.path / "CLAUDE.md").read_text() == shown + st.rules_block()
    assert "left  " not in _run(repo, "build")


def _indented(text: str, by: str = "    ") -> str:
    return "".join(f"{by}{line}" if line.strip() else line for line in text.splitlines(keepends=True))


@pytest.mark.parametrize("by", ["    ", "\t"], ids=["four spaces", "a tab"])
def test_an_example_without_a_fence_stays_before_and_behind_the_block(repo: Repo, by: str) -> None:
    shown = f"The block looks so:\n\n{_indented(OLD_RULES, by)}\nOurs.\n\n"
    for before, after in ((shown, ""), ("", shown), (shown, shown)):
        repo.write("CLAUDE.md", before + OLD_RULES + after)
        _run(repo, "build")
        assert (repo.path / "CLAUDE.md").read_text() == before + st.rules_block() + after
        _run(repo, "setup", "--agents", "claude", "--remove")
        text = (repo.path / "CLAUDE.md").read_text()
        assert text.count(st.BLOCK_START) == text.count(f"{by}{st.BLOCK_START}") == (before + after).count(st.BLOCK_START)


def test_an_example_without_a_fence_stays_also_where_there_is_no_block(repo: Repo) -> None:
    shown = f"The block looks so:\n\n{_indented(OLD_RULES)}"
    repo.write("CLAUDE.md", shown)
    _run(repo, "build")
    assert (repo.path / "CLAUDE.md").read_text() == shown
    _run(repo, "setup", "--agents", "claude")
    assert (repo.path / "CLAUDE.md").read_text().startswith(f"{shown}\n{st.BLOCK_START}\n")
    for _ in range(2):
        _run(repo, "setup", "--agents", "claude", "--remove")
        assert (repo.path / "CLAUDE.md").read_text() == shown


FENCES = {
    "a fence in a fence": "```md\nRun it:\n```sh\nmake\n```\n```\n\n",
    "one end for two": "```md\n```sh\nmake\n```\n\n",
}
NONE = {
    "code in a line": "```make``` builds it.\n\n",
    "a shorter fence in a longer one": "````md\n```sh\n````\n\n",
    "a fence without an end": "~~~\nnever closed\n\n",
    "tildes, and none behind the block": "~~~md\n~~~sh\nmake\n~~~\n~~~\n\n",
}


@pytest.mark.parametrize("ends", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("before", [*FENCES, *NONE])
def test_fences_around_the_block_do_not_hide_it(repo: Repo, before: str, ends: str) -> None:
    """Where a fence in a fence leaves open what is an example, the block stays and is named, and `setup` writes one below."""
    path, first = repo.path / "CLAUDE.md", (FENCES | NONE)[before]
    after = "\nTest it:\n\n```sh\nmake test\n```\n\n```\nand so on\n```\n"
    old, now = ((first + block + after).replace("\n", ends) for block in (OLD_RULES, st.rules_block()))
    path.write_bytes(old.encode())
    said = _run(repo, "build")
    assert path.read_bytes().decode() == (old if before in FENCES else now) and ("left      CLAUDE.md" in said) == (before in FENCES)
    said = _run(repo, "setup", "--agents", "claude")
    below = f"\n{st.rules_block()}".replace("\n", ends) if before in FENCES else ""
    assert path.read_bytes().decode() == (old if below else now) + below and ("left      CLAUDE.md" in said) == bool(below)
    assert ("CLAUDE.md" in _run(repo, "build")) == bool(below)
    assert "unchanged CLAUDE.md" in _run(repo, "setup", "--agents", "claude")
    _run(repo, "setup", "--agents", "claude", "--remove")
    assert not below or path.read_bytes().decode() == old


@pytest.mark.parametrize("ends", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("before", ["", *FENCES, *NONE])
@pytest.mark.parametrize(
    "example",
    [f"```\n{OLD_RULES}```\n", f"```md\n```sh\nmake\n```\n{OLD_RULES}```\n", _indented(OLD_RULES)],
    ids=["in a fence", "in two equal fences", "indented"],
)
def test_nothing_changes_an_example(repo: Repo, example: str, before: str, ends: str) -> None:
    path, shown = repo.path / "CLAUDE.md", f"\nThe block looks so:\n\n{example}\nOurs.\n"
    path.write_bytes(((FENCES | NONE | {"": ""})[before] + OLD_RULES + shown).replace("\n", ends).encode())
    for block in (
        None,
        st.rules_block(),
        st.rules_block(),
        None,
        None,
    ):  # `setup --remove`, `setup` twice, and `--remove` twice, each after a build
        st.renew(repo.path)
        assert shown.strip("\n").replace("\n", ends) in path.read_bytes().decode()
        st.apply_text_block(path, block, dry_run=False)
        assert shown.strip("\n").replace("\n", ends) in path.read_bytes().decode()


def test_a_build_takes_no_block_away_and_setup_leaves_one(repo: Repo) -> None:
    """Of two, as a merge of two branches leaves them."""
    repo.write("CLAUDE.md", f"Ours.\n\n{OLD_RULES}\nMore.\n{OLD_RULES}\nEnd.\n")
    _run(repo, "build")
    assert (repo.path / "CLAUDE.md").read_text() == f"Ours.\n\n{st.rules_block()}\nMore.\n{st.rules_block()}\nEnd.\n"
    _run(repo, "setup", "--agents", "claude")
    assert (repo.path / "CLAUDE.md").read_text() == f"Ours.\n\n{st.rules_block()}\nMore.\n\nEnd.\n"
    _run(repo, "setup", "--agents", "claude", "--remove")
    assert st.BLOCK_START not in (repo.path / "CLAUDE.md").read_text()


@pytest.mark.parametrize("behind", ["", " and more\n"], ids=["the end of the file", "text on its last line"])
def test_what_stands_right_behind_the_block_stays(repo: Repo, behind: str) -> None:
    for block in (OLD_RULES, st.rules_block()):
        repo.write("CLAUDE.md", block.rstrip("\n") + behind)
        st.renew(repo.path)
        assert (repo.path / "CLAUDE.md").read_text() == st.rules_block().rstrip("\n") + behind


@pytest.mark.parametrize("block", [st.rules_block(), None], ids=["setup", "setup --remove"])
def test_a_second_block_goes_with_its_indentation(repo: Repo, block: str | None) -> None:
    """Else the line behind it moves to the right, and a fence is none any more."""
    path, shown = repo.path / "CLAUDE.md", f"   ```\n{OLD_RULES}   ```\n"
    path.write_text(f"{OLD_RULES}\nOurs.\n\n  {OLD_RULES}{shown}")
    for _ in range(2):
        st.apply_text_block(path, block, dry_run=False)
        assert path.read_text() == f"{block or ''}{chr(10) if block else ''}Ours.\n\n{shown}"


def test_marks_that_lost_the_other_one_take_no_example_along(repo: Repo) -> None:
    text = f"{st.BLOCK_START}\nOurs.\n\n```\n{OLD_RULES}```\n\nOurs, too.\n{st.BLOCK_END}\n"
    repo.write("CLAUDE.md", text)
    _run(repo, "build")
    assert (repo.path / "CLAUDE.md").read_text() == text
    _run(repo, "setup", "--agents", "claude")
    assert (repo.path / "CLAUDE.md").read_text() == f"{text}\n{st.rules_block()}"


def test_a_block_moved_out_of_the_fences_is_renewed(repo: Repo) -> None:
    """As the line about one that was left says."""
    index = f"{skills.BLOCK_START}\nold\n{skills.BLOCK_END}\n"
    repo.write("CLAUDE.md", f"{FENCES['one end for two']}{OLD_RULES}\n{index}\n```\nand so on\n```\n")
    assert "left      CLAUDE.md" in _run(repo, "build")
    repo.write("CLAUDE.md", OLD_RULES + "\n" + index)
    assert "updated   CLAUDE.md" in _run(repo, "build")
    text = (repo.path / "CLAUDE.md").read_text()
    assert text == f"{st.rules_block()}\n{skills.index_block(skills.pack())}"


def test_an_end_mark_alone_behind_the_block_takes_nothing_along(repo: Repo) -> None:
    after = f"\nOurs.\n{st.BLOCK_END}\nMore of ours.\n"
    repo.write("CLAUDE.md", OLD_RULES + after)
    _run(repo, "build")
    assert (repo.path / "CLAUDE.md").read_text() == st.rules_block() + after


def test_a_build_that_cannot_read_its_configuration_changes_nothing(repo: Repo) -> None:
    _set_up_by_an_earlier_version(repo)
    repo.write(".code-intel.toml", "[exclude\n")
    run = CliRunner().invoke(cli, ["build", "--repo", str(repo.path)])
    assert run.exit_code == 1 and "updated  " not in run.output
    assert (repo.path / SKILL).read_text() == OLD_SKILL and repo.git("status", "--porcelain") == "?? .code-intel.toml"


def test_marks_that_the_user_moved_are_still_the_blocks(repo: Repo) -> None:
    for old in (f"  {OLD_RULES}", OLD_RULES.replace(f"\n{st.BLOCK_END}\n", f"\n  {st.BLOCK_END} and more\n")):
        repo.write("CLAUDE.md", old)
        _run(repo, "setup", "--agents", "claude")
        text = (repo.path / "CLAUDE.md").read_text()
        assert text.count(st.BLOCK_START) == 1 and "`coupling`" not in text and ("and more" in text) == ("and more" in old)


def test_a_build_names_the_files_beside_its_json_and_the_graph_knows_them(repo: Repo) -> None:
    _set_up_by_an_earlier_version(repo)
    repo.write("AGENTS.md", OLD_RULES)  # the graph reads it
    run = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--json"], catch_exceptions=False)
    assert json.loads(run.stdout) and "updated   CLAUDE.md" in run.stderr
    asked = CliRunner().invoke(cli, ["callers", "price", "--db", str(_db(repo)), "--repo", str(repo.path)], catch_exceptions=False)
    assert "total" in asked.output and "AGENTS.md" not in asked.output


def test_the_files_are_renewed_before_the_graph_reads_them(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    graphs: list[bool] = []
    monkeypatch.setattr(st, "renew", lambda _repo: graphs.append((_db(repo).parent / "CURRENT").exists()) or [])
    _run(repo, "build")
    assert graphs == [False] and (_db(repo).parent / "CURRENT").exists()


@pytest.mark.parametrize("tools", ["'core", " ", "''"])
def test_a_value_that_somebody_broke_does_not_stop_the_build(repo: Repo, tools: str) -> None:
    repo.write("CLAUDE.md", st.rules_block(tools="core,dead_code").replace("core,dead_code", tools))
    _run(repo, "build")
    assert _db(repo).parent.is_dir() and st.BLOCK_START in (repo.path / "CLAUDE.md").read_text()


def test_setup_names_a_file_of_which_only_the_index_was_old(repo: Repo) -> None:
    repo.write("CLAUDE.md", f"{st.rules_block()}\n{OLD_INDEX}")
    assert "updated   CLAUDE.md" in _run(repo, "setup", "--agents", "claude")


def test_a_comment_that_quotes_the_marks_costs_no_setting_of_codex(repo: Repo) -> None:
    config = repo.path / ".codex/config.toml"
    _run(repo, "setup", "--agents", "codex")
    allowed = config.read_text().replace("output_token_limit", 'approval_mode = "approve"\noutput_token_limit', 1)
    config.write_text(f"# ours stands between {st.TOML_START} and {st.TOML_END}\n{allowed}")
    _run(repo, "setup", "--agents", "codex")
    assert config.read_text().count('approval_mode = "approve"') == 1


def test_setup_names_each_file_once_and_its_remove_renews_nothing(repo: Repo) -> None:
    _set_up_by_an_earlier_version(repo)
    for more in (["--dry-run"], []):
        said = _run(repo, "setup", "--agents", "claude", "--skills", *more)
        assert said.count("code-intel-call-sites/SKILL.md") == 1 and said.count("updated   CLAUDE.md") == 2  # one for each block
    repo.write("AGENTS.md", OLD_RULES)
    _run(repo, "setup", "--agents", "claude", "--remove")
    assert (repo.path / "AGENTS.md").read_text() == OLD_RULES


def test_setup_renews_what_an_earlier_one_wrote_with_other_options(repo: Repo) -> None:
    _set_up_by_an_earlier_version(repo)
    before = {name: (repo.path / name).read_text() for name in ("CLAUDE.md", SKILL)}
    assert "[dry-run] updated   .claude/skills/code-intel-call-sites/SKILL.md" in _run(repo, "setup", "--agents", "codex", "--dry-run")
    assert {name: (repo.path / name).read_text() for name in before} == before
    assert _run(repo, "setup", "--agents", "codex").count("updated   ") == 2
    assert "`code-intel skill call-sites`" in (repo.path / SKILL).read_text() and "`coupling`" not in (repo.path / "CLAUDE.md").read_text()
    assert not (repo.path / ".mcp.json").exists()


def test_setup_for_one_agent_fails_for_no_file_of_another(repo: Repo) -> None:
    (repo.path / "CLAUDE.md").write_bytes(b"\xff\xfe\n" + OLD_RULES.encode())
    assert "refused   CLAUDE.md" in _run(repo, "setup", "--agents", "codex")


def test_without_the_server_setup_leaves_the_rules_alone(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    _set_up_by_an_earlier_version(repo)
    _run(repo, "setup", "--agents", "claude", "--grep-hook", "--no-mcp")
    assert OLD_RULES in (repo.path / "CLAUDE.md").read_text()


def test_a_build_leaves_the_users_own_text_and_brings_nothing_new(repo: Repo) -> None:
    _set_up_by_an_earlier_version(repo)
    own = ".claude/skills/code-intel-why/SKILL.md"
    repo.write(own, "my own skill\n")
    (repo.path / ".claude/skills/code-intel-mine").mkdir()
    repo.write(".claude/skills/code-intel-localize/SKILL.md", OLD_SKILL)  # the pack ships it no more
    before = {str(path.relative_to(repo.path)) for path in repo.path.rglob("*") if ".git" not in path.parts}
    _run(repo, "build")
    text = (repo.path / "CLAUDE.md").read_text()
    assert text.startswith("# House rules\n\nUse tabs.\n\n") and text.endswith("\nMore of ours.\n") and "`coupling`" not in text
    assert (repo.path / own).read_text() == "my own skill\n"
    after = {str(path.relative_to(repo.path)) for path in repo.path.rglob("*") if not {".git", ".code-intel"} & set(path.parts)}
    assert before - after == {".claude/skills/code-intel-localize", ".claude/skills/code-intel-localize/SKILL.md"} and not after - before


@pytest.mark.parametrize("ci", ["", "0", "False"])
def test_a_build_that_is_not_in_ci_renews(repo: Repo, monkeypatch: pytest.MonkeyPatch, ci: str) -> None:
    _set_up_by_an_earlier_version(repo)
    monkeypatch.setenv("CI", ci)
    assert "updated   CLAUDE.md" in _run(repo, "build")


@pytest.mark.parametrize("how", ["in CI", "for a question"])
def test_no_other_build_writes_into_the_project(repo: Repo, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    _set_up_by_an_earlier_version(repo)
    if how == "in CI":
        monkeypatch.setenv("CI", "true")
    _run(repo, "build", *(["--for-a-question"] if how == "for a question" else []))
    assert repo.git("status", "--porcelain") == ""


def test_what_a_link_leads_to_stays(repo: Repo, tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    for name, text in {"CLAUDE.md": OLD_RULES, "code-intel-call-sites/SKILL.md": OLD_SKILL, "code-intel-gone/SKILL.md": OLD_SKILL}.items():
        (shared / name).parent.mkdir(parents=True, exist_ok=True)
        (shared / name).write_text(text)
    (repo.path / ".claude/skills").mkdir(parents=True)
    for name in ("code-intel-call-sites", "code-intel-gone"):
        (repo.path / ".claude/skills" / name).symlink_to(shared / name)
    (repo.path / "CLAUDE.md").symlink_to(shared / "CLAUDE.md")
    (repo.path / ".agents").symlink_to(shared)
    _run(repo, "build")
    assert (repo.path / "CLAUDE.md").is_symlink() and (shared / "CLAUDE.md").read_text() == OLD_RULES
    assert [(shared / name / "SKILL.md").read_text() for name in ("code-intel-call-sites", "code-intel-gone")] == [OLD_SKILL] * 2


def test_a_read_only_file_that_is_as_it_should_be_is_not_named(repo: Repo) -> None:
    _run(repo, "setup", "--agents", "claude", "--skills")
    for name in ("CLAUDE.md", SKILL):
        (repo.path / name).chmod(0o444)
    assert "refused" not in _run(repo, "build")


@pytest.mark.parametrize("why", ["not UTF-8", "not writable", "read-only"])
def test_a_file_that_cannot_be_renewed_does_not_stop_the_build(repo: Repo, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    _set_up_by_an_earlier_version(repo)
    if why == "not UTF-8":
        (repo.path / "CLAUDE.md").write_bytes(b"\xff\xfe\n" + OLD_RULES.encode())
    elif why == "read-only":
        if os.geteuid() == 0:
            pytest.skip("root may write everything")
        (repo.path / "CLAUDE.md").chmod(0o444)
        (repo.path / SKILL).chmod(0o444)
    else:

        def closed(path: Path, *_: object, **__: object) -> None:
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(st, "_write", closed)
        monkeypatch.setattr(skills, "_write", closed)
    before = (repo.path / "CLAUDE.md").read_bytes()
    said = _run(repo, "build")
    assert "refused   CLAUDE.md" in said and (why == "not UTF-8" or f"refused   {SKILL}" in said)
    assert (repo.path / "CLAUDE.md").read_bytes() == before and _db(repo).parent.is_dir()
    assert json.loads(CliRunner().invoke(cli, ["callers", "price", "--json", "--db", str(_db(repo)), "--repo", str(repo.path)]).output)


def test_indentation_says_nothing_in_the_configuration_of_codex(repo: Repo) -> None:
    """As a program that formats TOML may write it."""
    _run(repo, "setup", "--agents", "codex")
    path = repo.path / ".codex/config.toml"
    written = path.read_text()
    path.write_text(_indented(written))
    _run(repo, "setup", "--agents", "codex")
    assert path.read_text().strip() == written.strip()
    path.write_text(_indented(written))
    _run(repo, "setup", "--agents", "codex", "--remove")
    assert not path.exists() or not path.read_text().strip()


@pytest.mark.parametrize("by", ["", "    "], ids=["as written", "indented"])
def test_what_setup_adds_to_the_users_own_tables_of_codex_goes_again(repo: Repo, by: str) -> None:
    """Also where a text of the user's has the fences of Markdown, which say nothing here."""
    path = repo.path / ".codex/config.toml"
    fence = "```"
    before = f'note = """\n{fence}\n"""\n\n[mcp_servers.codeintel.tools.context]\napproval_mode = "approve"\n'
    after = f'\n[tui]\ntheme = """\n{fence}\n"""\n'
    path.parent.mkdir()
    path.write_text(before)
    _run(repo, "setup", "--agents", "codex")
    path.write_text(_indented(path.read_text() + after, by))
    for _ in range(2):
        _run(repo, "setup", "--agents", "codex")
        assert path.read_text().count(st.TOML_START) == 1
    _run(repo, "setup", "--agents", "codex", "--remove")
    left = tomllib.loads(path.read_text())
    assert left["mcp_servers"]["codeintel"] == {"tools": {"context": {"approval_mode": "approve"}}} and "tui" in left
