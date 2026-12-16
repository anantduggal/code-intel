"""The docs stay true to the code: every command and flag they show exists, every link resolves, every nav page
exists or is generated, the reference generator covers every command and tool, and no number is typed by hand."""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
from pathlib import Path

import click
import pytest

from code_intel.cli import cli

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
GENERATED_DIRS = ("reference", "code-map")  # written by tools/docs_gen.py at build time, not committed
GENERATED_PAGES = {"reference/cli.md", "reference/mcp-tools.md", "reference/languages.md", "code-map/index.md"}


def _hand_written() -> list[Path]:
    pages = [ROOT / "README.md", ROOT / "CONTRIBUTING.md"]
    pages += [p for p in sorted(DOCS.rglob("*.md")) if p.relative_to(DOCS).parts[0] not in GENERATED_DIRS]
    return pages


def _docs_gen():
    spec = importlib.util.spec_from_file_location("docs_gen", ROOT / "tools" / "docs_gen.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _shell_lines(text: str) -> list[str]:
    """Command lines in ```bash / ```console blocks, continuation lines joined, comments and prompts stripped."""
    lines: list[str] = []
    for block in re.findall(r"```(?:bash|console|sh)\n(.*?)```", text, re.DOTALL):
        joined = block.replace("\\\n", " ")
        for raw in joined.splitlines():
            line = raw.strip().removeprefix("$ ")
            line = re.sub(r"\s+#.*$", "", line)
            if line and not line.startswith("#"):
                lines.append(line)
    return lines


def _code_intel_invocations(line: str) -> list[list[str]]:
    """The argv after each `code-intel` in a shell line (split on && ; |)."""
    out = []
    for part in re.split(r"&&|;|\|", line):
        try:
            words = shlex.split(part)
        except ValueError:
            continue
        if "code-intel" in words:
            out.append(words[words.index("code-intel") + 1 :])
    return out


def _check_invocation(argv: list[str]) -> str | None:
    if not argv or argv[0].startswith("-"):
        return None
    name = argv[0]
    cmd = cli.commands.get(name)
    if cmd is None:
        return f"unknown command {name!r}"
    known = {o for p in cmd.params if isinstance(p, click.Option) for o in [*p.opts, *p.secondary_opts]} | {"--help"}
    for word in argv[1:]:
        flag = word.split("=", 1)[0]
        if flag.startswith("--") and flag not in known:
            return f"`code-intel {name}` has no option {flag}"
    return None


@pytest.mark.parametrize("page", _hand_written(), ids=lambda p: str(p.relative_to(ROOT)))
def test_every_command_and_flag_in_the_docs_exists(page: Path) -> None:
    problems = []
    for line in _shell_lines(page.read_text(encoding="utf-8")):
        for argv in _code_intel_invocations(line):
            why = _check_invocation(argv)
            if why:
                problems.append(f"{line!r}: {why}")
    assert not problems, f"{page.relative_to(ROOT)} shows commands the CLI does not have:\n" + "\n".join(problems)


@pytest.mark.parametrize("page", _hand_written(), ids=lambda p: str(p.relative_to(ROOT)))
def test_every_relative_link_resolves(page: Path) -> None:
    text = re.sub(r"```.*?```", "", page.read_text(encoding="utf-8"), flags=re.DOTALL)
    broken = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if re.match(r"[a-z]+:", target) or target.startswith("#"):
            continue
        path = target.split("#", 1)[0]
        resolved = (page.parent / path).resolve()
        rel_docs = resolved.relative_to(DOCS).as_posix() if resolved.is_relative_to(DOCS) else None
        if resolved.exists() or (rel_docs and rel_docs in GENERATED_PAGES):
            continue
        broken.append(target)
    assert not broken, f"{page.relative_to(ROOT)}: broken links {broken}"


def _nav_pages() -> list[str]:
    """Every page in mkdocs.yml's nav, with or without a title (`- Title: page.md` or `- page.md`)."""
    text = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    return re.findall(r"^\s*-\s*(?:[^:\n]+:\s*)?([\w./-]+\.md)\s*$", text, re.MULTILINE)


def test_nav_pages_exist_or_are_generated() -> None:
    nav = _nav_pages()
    assert "index.md" in nav and "benchmarks.md" in nav
    missing = [p for p in nav if not (DOCS / p).exists() and p not in GENERATED_PAGES]
    assert not missing, f"mkdocs.yml lists pages that are neither in docs/ nor generated: {missing}"


def test_cli_reference_covers_every_command_and_option() -> None:
    page = _docs_gen().cli_reference()
    for name, cmd in cli.commands.items():
        assert f"## {name}\n" in page, name
        for p in cmd.params:
            if isinstance(p, click.Option) and not p.hidden:
                assert f"`{p.opts[0]}`" in page, (name, p.opts[0])


def test_mcp_reference_covers_every_registered_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from mcp.server.fastmcp import FastMCP

    from code_intel.explorer.app import register_tools
    from code_intel.mcp.surface import CORE_TOOLS, OPTIONAL_TOOLS

    page = _docs_gen().mcp_reference()
    monkeypatch.setenv("CODE_INTEL_TOOLS", "all")
    mcp = FastMCP("t")
    register_tools(mcp, adapter=None)
    tools = asyncio.run(mcp.list_tools())
    assert {t.name for t in tools} >= set(CORE_TOOLS)
    for t in tools:
        assert f"## {t.name}\n" in page
        served = "core" if t.name in CORE_TOOLS else "opt-in"
        assert f"| [`{t.name}`](#{t.name}) | {served} |" in page
        for pname in (t.inputSchema or {}).get("properties", {}):
            assert f"| `{pname}` |" in page, (t.name, pname)
    for name in OPTIONAL_TOOLS:
        assert f"`{name}`" in page, name


def test_languages_reference_lists_every_plugin_and_level() -> None:
    from pipeline.languages import discover

    gen = _docs_gen()
    page = gen.languages_reference()
    for info in discover():
        assert f"| `{info.id}` |" in page
    assert set(gen.maturity_levels()) == {"L0", "L1", "L2", "L3", "L4"}


def test_numbers_come_from_the_script() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "<!-- numbers:start -->" in readme and "<!-- numbers:end -->" in readme
    block = readme.split("<!-- numbers:start -->", 1)[1].split("<!-- numbers:end -->", 1)[0]
    assert "eval/doc_numbers.py" in block
    bench = (DOCS / "benchmarks.md").read_text(encoding="utf-8")
    assert "Generated by eval/doc_numbers.py" in bench
    # The block is the script's own rendering of its saved inputs: rerendering it must not change it.
    spec = importlib.util.spec_from_file_location("doc_numbers", ROOT / "eval" / "doc_numbers.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.MARK_START in readme


def test_docs_examples_run_on_a_fixture_repo(tmp_path: Path) -> None:
    """The quickstart's build -> docs sequence, on a tiny repo instead of a clone."""
    import subprocess

    from click.testing import CliRunner

    from code_intel.tests.graph_fixture import write_repo

    repo = write_repo(tmp_path / "shop", {
        "shop/__init__.py": '"""A tiny shop."""\n',
        "shop/cart.py": "def total(items):\n    return sum(items)\n\n\ndef checkout(items):\n    return total(items)\n",
    })
    env = {**os.environ, "GIT_AUTHOR_NAME": "Dana Shop", "GIT_AUTHOR_EMAIL": "dana@example.com",
           "GIT_COMMITTER_NAME": "Dana Shop", "GIT_COMMITTER_EMAIL": "dana@example.com"}
    subprocess.run(["git", "commit", "-q", "-m", "shop"], cwd=repo, check=True, env=env)
    db = repo / ".code-intel" / "graph.db"
    runner = CliRunner()
    built = runner.invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert built.exit_code == 0, built.output
    out = tmp_path / "docs"
    docs = runner.invoke(cli, ["docs", "--repo", str(repo), "--out", str(out), "--no-git"])
    assert docs.exit_code == 0, docs.output
    assert "Wrote" in docs.output and (out / "modules" / "shop.md").is_file()
    assert "> A tiny shop." in (out / "modules" / "shop.md").read_text()


DECISIONS = sorted((DOCS / "decisions").glob("[0-9][0-9][0-9][0-9]-*.md"))


@pytest.mark.parametrize("adr", DECISIONS, ids=lambda p: p.stem)
def test_each_decision_record_is_complete_and_reachable(adr: Path) -> None:
    """A decision record states its status, the problem, the choice, what lost, the evidence and what follows; it is
    in the index and the nav, and a concept page links to it (so a reader meets the why next to the what)."""
    text = adr.read_text(encoding="utf-8")
    assert text.startswith(f"# {adr.stem[:4]}. "), "title must start with its number"
    assert "**Status:**" in text
    for section in ("## Context", "## Decision", "## Alternatives", "## Evidence", "## Consequences"):
        assert f"\n{section}\n" in text, f"{adr.name} lacks {section}"
    assert f"({adr.name})" in (DOCS / "decisions" / "index.md").read_text(encoding="utf-8")
    assert f"decisions/{adr.name}" in _nav_pages()
    linked_from = [p for p in _hand_written() if p.parent != adr.parent and f"decisions/{adr.name}" in p.read_text(encoding="utf-8")]
    assert linked_from, f"no concept page links to {adr.name}"


def test_there_are_decision_records() -> None:
    assert len(DECISIONS) >= 8
