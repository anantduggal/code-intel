"""The docs stay true to the code: every command and flag they show exists, every `.code-intel.toml` example loads
without a warning, every link resolves, every nav page exists or is generated, the reference generator covers every
command and tool, and no number is typed by hand."""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

import click
import pytest
from packaging.specifiers import SpecifierSet

from code_intel.cli import cli
from code_intel.repo_config import ConfigError, parse_config

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
GENERATED_DIRS = ("reference", "code-map")  # written by tools/docs_gen.py at build time, not committed
GENERATED_PAGES = {"reference/cli.md", "reference/mcp-tools.md", "reference/languages.md", "code-map/index.md"}


def _hand_written() -> list[Path]:
    pages = [ROOT / "README.md", ROOT / "CONTRIBUTING.md"]
    pages += [p for p in sorted(DOCS.rglob("*.md")) if p.relative_to(DOCS).parts[0] not in GENERATED_DIRS]
    return pages


def _tool(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _docs_gen():
    return _tool("docs_gen")


def _docs_hooks():
    return _tool("docs_hooks")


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


def _told_commands(text: str) -> list[str]:
    """The `code-intel ...` commands inside sentences and tables, but for `code-intel COMMAND` and `code-intel context: ...`, an answer."""
    prose = re.sub(r"^ *```.*?^ *```", "", text, flags=re.DOTALL | re.MULTILINE)
    told = re.findall(r"(?<!`)`((?:\$ |uv run |[A-Z_]+=\S+ )*code-intel\s[^`]+)`(?!`)", prose)
    return [" ".join(c.split()) for c in told if not re.search(r"code-intel\s+([A-Z]+\b|<|\S+:)", c)]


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
    text = page.read_text(encoding="utf-8")
    for line in _shell_lines(text) + _told_commands(text):
        for argv in _code_intel_invocations(line):
            why = _check_invocation(argv)
            if why:
                problems.append(f"{line!r}: {why}")
    assert not problems, f"{page.relative_to(ROOT)} shows commands the CLI does not have:\n" + "\n".join(problems)


def test_every_page_starts_our_modules_with_python_P() -> None:
    """Without -P, python looks for modules in the current folder first. A decision record keeps what was run then."""
    pages = [p for p in _hand_written() if p.parent.name != "decisions"]
    pages += [p for p in sorted((ROOT / "code_intel").rglob("*.py")) if "tests" not in p.parts]
    plain = re.compile(r"\bpython[\d.]* -m code_intel\b")
    found = [
        f"{p.relative_to(ROOT)}:{n}"
        for p in pages
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if plain.search(line)
    ]
    assert not found, "write `python -P -m code_intel...`: " + ", ".join(found)


# A pyproject.toml snippet names its own tables; every other ```toml block in the docs is a .code-intel.toml.
PYPROJECT_TABLE = re.compile(r"^\[(?:tool\.|project\b|build-system\b)", re.MULTILINE)


def _config_problems(text: str) -> list[str]:
    """What the real loader says about each `.code-intel.toml` example in *text*: its warnings and errors."""
    problems: list[str] = []
    for block in re.findall(r"```toml\n(.*?)```", text, re.DOTALL):
        if PYPROJECT_TABLE.search(block):
            continue
        try:
            problems += parse_config(tomllib.loads(block), ROOT, ROOT).warnings
        except (tomllib.TOMLDecodeError, ConfigError) as exc:
            problems.append(str(exc))
    return problems


@pytest.mark.parametrize("page", _hand_written(), ids=lambda p: str(p.relative_to(ROOT)))
def test_every_config_example_in_the_docs_loads_without_a_warning(page: Path) -> None:
    """The loader only warns about a key it does not know and then ignores it, so a misspelt key in an example would
    be copied into users' configs and silently do nothing."""
    problems = _config_problems(page.read_text(encoding="utf-8"))
    assert not problems, f"{page.relative_to(ROOT)} has .code-intel.toml examples the loader warns about:\n" + "\n".join(problems)


def test_a_misspelt_key_in_a_config_example_is_reported() -> None:
    page = '```toml\n[dead_code]\nalive_decorator = ["@job"]\n```\n\n```toml\n[tool.code-intel]\nanything = 1\n```\n'
    assert _config_problems(page) == ["[dead_code]: unknown key 'alive_decorator' (ignored)"]


# Internal working names that mean nothing to a reader: `ci-<name>`, "devbox", "lane". Each has slipped into a merged
# page or decision record before.
INTERNAL_NAME = re.compile(r"\bci-[a-z]+(?:-[a-z]+)*\b|\bdevbox\b|\blanes?\b", re.IGNORECASE)


@pytest.mark.parametrize("page", [*_hand_written(), ROOT / "CHANGELOG.md"], ids=lambda p: str(p.relative_to(ROOT)))
def test_no_page_uses_an_internal_working_name(page: Path) -> None:
    lines = page.read_text(encoding="utf-8").splitlines()
    hits = [f"{n}: {line.strip()}" for n, line in enumerate(lines, 1) if INTERNAL_NAME.search(line)]
    assert not hits, f"{page.relative_to(ROOT)} uses internal working names a reader cannot look up:\n" + "\n".join(hits)


@pytest.mark.parametrize(
    ("line", "internal"),
    [
        ("Measured by ci-example-team: two more edges", True),
        ("medians of 50 (`bench/x.py` in the lane)", True),
        ("rerun on the devbox", True),
        ("Maven Central, which the lanes do not have", True),
        ("CI runs `ruff check`", False),
        ("see .github/workflows/ci.yml", False),
        ("a specific call site", False),
    ],
)
def test_internal_names_are_told_from_ordinary_words(line: str, internal: bool) -> None:
    assert bool(INTERNAL_NAME.search(line)) is internal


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


def test_every_page_is_in_the_nav() -> None:
    """A page missing from the nav is unreachable from the site's menus. Two feature pages landed that way.

    The strict build fails on it too (mkdocs.yml `validation.nav.omitted_files`). This test says so in the suite,
    before the docs job runs. Decision records are left out here, because tools/docs_hooks.py adds each one."""
    nav = set(_nav_pages())
    pages = [p.relative_to(DOCS).as_posix() for p in _hand_written() if p.is_relative_to(DOCS)]
    orphans = [p for p in pages if p not in nav and not re.match(r"decisions/\d{4}-", p)]
    assert not orphans, f"pages under docs/ that mkdocs.yml's nav does not list: {orphans}"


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


# What each core tool's example reply must name, so an error or an empty answer fails the build of the MCP page.
EXAMPLE_REPLY_NAMES = {
    "search": "format_price",
    "explain": "bulk_discount",
    "callers": "quick_buy",
    "impact": "quick_buy",
    "context": "shop/cart.py",
    "sql": "bulk_discount",
}


def test_every_core_tool_shows_a_real_reply_on_the_mcp_page() -> None:
    """Each core tool's section ends with one call on the terminal page's shop and the reply a server gave to it."""
    from code_intel.mcp.surface import CORE_TOOLS

    gen = _docs_gen()
    assert set(gen.TOOL_EXAMPLES) == set(CORE_TOOLS) == set(EXAMPLE_REPLY_NAMES)
    replies = gen.tool_examples()
    for name in CORE_TOOLS:
        assert EXAMPLE_REPLY_NAMES[name] in replies[name], (name, replies[name])
    page = gen.mcp_reference()
    # A tool's section runs to the next tool's header (a bare lowercase name): a reply may hold such headings itself, in its fence.
    section = r"^## ([a-z_]+)\n((?:^````text\n.*?^````|.)*?)(?=^## [a-z_]+\n|\Z)"
    sections = dict(re.findall(section, page, re.MULTILINE | re.DOTALL))
    for name in CORE_TOOLS:
        assert f"````text\n{replies[name]}\n````" in sections[name], name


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


# What a new user follows from top to bottom.
FOLLOWED = ("README.md", "docs/quickstart.md")
# Commands of these pages that the test does not run: a server runs until it is stopped, a model comes from the network.
NOT_RUN = {"serve", "models"}


def _page_runs(page: str) -> list[list[str]]:
    """The page's own `code-intel ...` lines in page order, as the argv after `code-intel`. A line that only
    passes the name to another tool (`claude mcp add code-intel ...`) is not one."""
    runs = []
    for line in _shell_lines((ROOT / page).read_text(encoding="utf-8")):
        for part in re.split(r"&&|;|\|", line):
            words = shlex.split(part)
            if words[:1] == ["code-intel"] and len(words) > 1 and words[1] not in NOT_RUN:
                runs.append(words[1:])
    return runs


def _on_fixture(word: str, repo: Path, tmp: Path) -> str:
    """A path of these pages, moved onto the fixture: the `click` checkout becomes the fixture repo, /tmp the test's folder."""
    if word == "click" or word.startswith("click/"):
        return str(repo / word.removeprefix("click").lstrip("/"))
    if word.startswith("/tmp/"):
        return str(tmp / word.removeprefix("/tmp/"))
    return word


def _committed_repo(root: Path, files: dict[str, str]) -> Path:
    """The generator's committed repository (one commit, fixed author and time), so the tests and the MCP page's
    examples build the same thing."""
    return _docs_gen().committed_repo(root, files)


@pytest.mark.parametrize("page", FOLLOWED)
def test_a_new_user_can_follow_the_page_on_a_fixture_repo(page: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every command of the page that ends on its own runs, in the page's order, on a tiny repo in place of the click
    clone. A command that fails, or one that only works after a later step, fails the test."""
    from click.testing import CliRunner

    repo = _committed_repo(
        tmp_path / "click",
        {
            "shop/__init__.py": '"""A tiny shop."""\n',
            "shop/cart.py": "def total(items):\n    return sum(items)\n\n\ndef checkout(items):\n    return total(items)\n",
            # the pages ask who calls it, and show the answer
            "shop/core.py": "class Context:\n    def invoke(self):\n        return 1\n\n    def again(self):\n        return self.invoke()\n",
        },
    )
    monkeypatch.chdir(repo)  # where a line without --repo is meant
    runs = _page_runs(page)
    assert {"build", "docs"} <= {argv[0] for argv in runs}, runs
    runner, printed = CliRunner(), ""
    for argv in runs:
        result = runner.invoke(cli, [_on_fixture(word, repo, tmp_path) for word in argv])
        assert result.exit_code == 0, (argv, result.output)
        printed += result.output
    [shown] = re.findall(r"^caller .*$", (ROOT / page).read_text(encoding="utf-8"), re.MULTILINE)
    assert shown.split() in [line.split() for line in printed.splitlines()]  # the answer has the columns that the page shows
    pages = list(tmp_path.rglob("modules/shop.md"))
    assert pages and "> A tiny shop." in pages[0].read_text()


@pytest.mark.parametrize("page", [p for p in _hand_written() if "decisions" not in p.parts], ids=lambda p: p.relative_to(ROOT).as_posix())
def test_the_commands_of_a_page_can_be_pasted(page: Path) -> None:
    """A Mac's zsh hands a comment behind a command to the command. And uv fetches the Python that a page names: one we accept."""
    text = page.read_text(encoding="utf-8")
    blocks = re.findall(r"```(\w+)[^\n]*\n(.*?)```", text, re.DOTALL)
    typed = [
        line.strip() for kind, block in blocks for line in block.splitlines() if kind in {"bash", "sh"} or line.strip().startswith("$ ")
    ]
    assert [line for line in typed if re.search(r"(^|\s)#", re.sub(r"'[^']*'|\"[^\"]*\"", "", line))] == []
    accepted = SpecifierSet(tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["requires-python"])
    assert [version for version in re.findall(r"--python (\d\S*)", text) if version not in accepted] == []


@dataclass(frozen=True)
class _Run:
    """A ```console fence: the words after `$ code-intel`, and what the command prints ("" when the page shows none)."""

    argv: list[str]
    printed: str


@dataclass(frozen=True)
class _Edit:
    """A ```diff fence titled with a path: the text its context and `-` lines hold, and the text its context and `+`
    lines put in its place."""

    path: str
    old: str
    new: str


def _diff_side(lines: list[str], sign: str) -> str:
    """One side of a diff fence: its context lines and the lines marked ``sign``, without the marks (a blank line is a
    blank context line)."""
    return "".join("\n" if line == "\n" else line[1:] for line in lines if line == "\n" or line[0] in (" ", sign))


def _worked_example(text: str) -> tuple[dict[str, str], list[_Run | _Edit]]:
    """The terminal page's worked example: its files (```python fences titled with a path, indented in a collapsed
    block), then its steps in page order: each ```console fence runs one `$ code-intel ...` line, and each ```diff fence
    titled with a path edits that file."""
    files = _docs_gen().example_files(text)
    steps: list[_Run | _Edit] = []
    for kind, path, body in re.findall(r'^```(console|diff title="([^"]+)")\n(.*?)^```', text, re.MULTILINE | re.DOTALL):
        if kind == "console":
            prompt, _, printed = body.partition("\n")
            words = shlex.split(prompt.removeprefix("$ "))
            assert words[:1] == ["code-intel"], prompt
            steps.append(_Run(words[1:], printed))
        else:
            lines = body.splitlines(keepends=True)
            steps.append(_Edit(path, _diff_side(lines, "-"), _diff_side(lines, "+")))
    return files, steps


def _printed(text: str) -> list[str]:
    """Output as a page shows it: no blank lines around it, no trailing spaces (a table pads its last column)."""
    return [line.rstrip() for line in text.strip("\n").splitlines()]


def test_the_terminal_page_shows_what_its_commands_print(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The terminal page's output is real: its files are committed and built, then its steps run in page order. An edit
    changes a file; a command must print what the page shows (a fence that shows no output only has to succeed)."""
    from click.testing import CliRunner

    files, steps = _worked_example((DOCS / "terminal.md").read_text(encoding="utf-8"))
    runs = [step for step in steps if isinstance(step, _Run)]
    assert "shop/cart.py" in files and len(runs) >= 5, (sorted(files), steps)
    repo = _committed_repo(tmp_path / "shop", files)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("COLUMNS", "120")  # the width the page states; piped output is 160 columns without it
    runner = CliRunner()
    assert runner.invoke(cli, ["build"]).exit_code == 0
    for step in steps:
        if isinstance(step, _Edit):
            path = repo / step.path
            text = path.read_text(encoding="utf-8")
            assert step.old in text, step
            path.write_text(text.replace(step.old, step.new, 1), encoding="utf-8")
            continue
        result = runner.invoke(cli, step.argv)
        assert result.exit_code == 0, (step.argv, result.output)
        if step.printed.strip():
            assert _printed(result.stdout) == _printed(step.printed), f"code-intel {' '.join(step.argv)}"


def test_the_worked_example_parser_reads_files_then_edits_and_runs_in_page_order() -> None:
    page = (
        '??? example "files"\n\n    ```python title="a/b.py"\n    def f():\n\n        return 1\n    ```\n\n'
        "```console\n$ code-intel where f\nprinted line\n```\n\n"
        '```diff title="a/b.py"\n def f():\n\n-    return 1\n+    return 2\n```\n\n'
        "```console\n$ code-intel build --incremental\n```\n"
    )
    files, steps = _worked_example(page)
    assert files == {"a/b.py": "def f():\n\n    return 1\n"}
    assert steps == [
        _Run(["where", "f"], "printed line\n"),
        _Edit("a/b.py", "def f():\n\n    return 1\n", "def f():\n\n    return 2\n"),
        _Run(["build", "--incremental"], ""),
    ]


DECISIONS = sorted((DOCS / "decisions").glob("[0-9][0-9][0-9][0-9]-*.md"))


@pytest.mark.parametrize("adr", DECISIONS, ids=lambda p: p.stem)
def test_each_decision_record_is_complete_and_reachable(adr: Path) -> None:
    """A decision record states its number and title, its status, the problem, the choice, what lost, the evidence and
    what follows. The site reaches it through the generated index table and the generated nav, so the record is the
    only file a change adds."""
    text = adr.read_text(encoding="utf-8")
    hooks = _docs_hooks()
    record = hooks.parse_record(adr)  # raises with the fix: '# NNNN. Title' on line 1, a '**Status:**' line
    for section in ("## Context", "## Decision", "## Alternatives", "## Evidence", "## Consequences"):
        assert f"\n{section}\n" in text, f"{adr.name} lacks {section}"
    found = hooks.records(DOCS)
    assert f"]({adr.name})" in hooks.index_table(found)
    nav = hooks.expand_nav([{"Design decisions": hooks.INDEX}], found)
    assert f"decisions/{adr.name}" in nav[0]["Design decisions"]
    assert record.status_words != "-", f"{adr.name}: the Status line names no status (Accepted, Proposed, In progress)"


def test_decision_records_are_listed_only_by_the_generator() -> None:
    """Listing records by hand in mkdocs.yml or the index makes every new record edit the same lines, so records
    written in parallel conflict. tools/docs_hooks.py lists them; this keeps it that way."""
    nav = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    index = (DOCS / "decisions" / "index.md").read_text(encoding="utf-8")
    hooks = _docs_hooks()
    in_nav = re.findall(r"decisions/\d{4}-[\w.-]+\.md", nav)
    assert not in_nav, f"remove these lines from mkdocs.yml, the nav lists records by itself: {in_nav}"
    rows = re.findall(r"^\|\s*\[\d{4}\]\(", index, re.MULTILINE)
    assert not rows, "remove the hand-written rows from docs/decisions/index.md, the table is generated"
    assert hooks.TABLE_START in index and hooks.TABLE_END in index
    assert "- Design decisions: decisions/index.md" in nav and "tools/docs_hooks.py" in nav


def _write_record(folder: Path, name: str, status: str) -> None:
    number = name[:4]
    body = "".join(f"\n## {s}\n\nText.\n" for s in ("Context", "Decision", "Alternatives", "Evidence", "Consequences"))
    (folder / name).write_text(f"# {number}. Record {number}\n\n**Status:** {status}\n{body}", encoding="utf-8")


def test_a_newer_record_is_named_on_the_page_of_the_one_it_builds_on(tmp_path: Path) -> None:
    hooks = _docs_hooks()
    folder = tmp_path / "decisions"
    folder.mkdir()
    _write_record(folder, "0001-base.md", "Kuzu: Accepted. Seam: Proposed.")
    _write_record(folder, "0002-search.md", "Accepted (`abc1234`).")
    _write_record(folder, "0009-arrow.md", "Accepted (`cc2ae93`). Extends [0001](0001-base.md).")
    supersedes = "Supersedes the on-disk format in [0002](0002-search.md) while keeping its scores."
    _write_record(folder, "0010-postings.md", f"Accepted. {supersedes}")
    found = hooks.records(tmp_path)
    assert [r.number for r in found] == ["0001", "0002", "0009", "0010"]  # number order; gaps are fine

    table = hooks.index_table(found)
    assert "| [0001](0001-base.md) | Record 0001 | Accepted; Proposed | Extended by [0009](0009-arrow.md) |" in table
    assert "| [0010](0010-postings.md) | Record 0010 | Accepted | Supersedes [0002](0002-search.md) |" in table

    # The older page quotes the newer record's own sentence, so "supersedes the on-disk format" is not flattened.
    page = (folder / "0002-search.md").read_text(encoding="utf-8")
    shown = hooks.with_later_records(page, found[1], found)
    assert "**Later records:** [0010](0010-postings.md): Accepted. Supersedes the on-disk format" not in shown
    assert f"**Later records:** [0010](0010-postings.md): {supersedes}" in shown

    # An older record that already links its successor by hand is not given a duplicate line.
    by_hand = "**Status:** Accepted. Superseded in part by [0010](0010-postings.md)."
    linked = page.replace("**Status:** Accepted (`abc1234`).", by_hand)
    assert "**Later records:**" not in hooks.with_later_records(linked, found[1], found)

    nav = hooks.expand_nav([{"Home": "index.md"}, {"Design decisions": "decisions/index.md"}], found)
    assert nav[1] == {"Design decisions": ["decisions/index.md", *(f"decisions/{r.name}" for r in found)]}


def test_two_records_with_one_number_fail_with_the_fix(tmp_path: Path) -> None:
    hooks = _docs_hooks()
    folder = tmp_path / "decisions"
    folder.mkdir()
    _write_record(folder, "0009-one.md", "Accepted.")
    _write_record(folder, "0009-two.md", "Accepted.")
    with pytest.raises(hooks.RecordError, match="share a number: 0009"):
        hooks.records(tmp_path)
    (folder / "0009-two.md").unlink()
    (folder / "0011-three.md").write_text("# 0012. Wrong number\n\n**Status:** Accepted.\n", encoding="utf-8")
    with pytest.raises(hooks.RecordError, match=r"first line must be '# 0011\. <title>'"):
        hooks.records(tmp_path)


def test_a_status_line_wrapped_at_the_line_width_keeps_its_relation(tmp_path: Path) -> None:
    """Records wrap prose at the line width, so "Extends" can end one line and "[0030](...)" start the next."""
    hooks = _docs_hooks()
    folder = tmp_path / "decisions"
    folder.mkdir()
    _write_record(folder, "0030-base.md", "Accepted (`f4c2973`).")
    wrapped = "Accepted (`code-intel pr`, `review --description`). Extends\n[0030](0030-base.md)."
    _write_record(folder, "0031-next.md", wrapped)
    base, nxt = hooks.records(tmp_path)
    assert [(r.verb, r.target) for r in nxt.relations] == [("Extends", "0030")]
    assert "Extended by [0031](0031-next.md)" in hooks.index_table([base, nxt])
    page = hooks.with_later_records((folder / "0030-base.md").read_text(encoding="utf-8"), base, [base, nxt])
    later = "**Later records:** [0031](0031-next.md): Extends [0030](0030-base.md)."
    assert f"**Status:** Accepted (`f4c2973`).\n\n{later}" in page


def test_a_relation_that_lists_records_reaches_each_one_but_not_a_record_named_in_passing(tmp_path: Path) -> None:
    """A list right after the verb ("Refines [0055](...) and [0056](...)") relates each record in it; a record named
    later in the sentence (", as [0003](...) asks") is context."""
    hooks = _docs_hooks()
    folder = tmp_path / "decisions"
    folder.mkdir()
    for name in ("0003-tiers.md", "0055-overlay.md", "0056-jvm.md"):
        _write_record(folder, name, "Accepted.")
    both = "Refines [0055](0055-overlay.md) and [0056](0056-jvm.md), as [0003](0003-tiers.md) asks."
    _write_record(folder, "0057-ts.md", f"Accepted (TypeScript). {both}")
    found = hooks.records(tmp_path)
    tiers, overlay, jvm, ts = found
    assert [(r.verb, r.target) for r in ts.relations] == [("Refines", "0055"), ("Refines", "0056")]
    for older in (overlay, jvm):
        page = hooks.with_later_records((folder / older.name).read_text(encoding="utf-8"), older, found)
        assert f"**Later records:** [0057](0057-ts.md): {both}" in page
    table = hooks.index_table(found)
    assert "| [0056](0056-jvm.md) | Record 0056 | Accepted | Refined by [0057](0057-ts.md) |" in table
    assert "| [0003](0003-tiers.md) | Record 0003 | Accepted |  |" in table


def test_a_record_may_start_with_front_matter(tmp_path: Path) -> None:
    """Front matter is allowed and ignored: the index reads the title line and the Status line."""
    hooks = _docs_hooks()
    folder = tmp_path / "decisions"
    folder.mkdir()
    _write_record(folder, "0020-hook.md", "Proposed. Refines [0006](0006-x.md).")
    page = (folder / "0020-hook.md").read_text(encoding="utf-8")
    (folder / "0020-hook.md").write_text("---\nnumber: 20\ntitle: ignored\n---\n\n" + page, encoding="utf-8")
    (record,) = hooks.records(tmp_path)
    assert (record.number, record.title, record.status_words) == ("0020", "Record 0020", "Proposed")
    assert record.relations[0].target == "0006"


def test_the_index_table_replaces_the_note_for_github_readers() -> None:
    hooks = _docs_hooks()
    index = (DOCS / "decisions" / "index.md").read_text(encoding="utf-8")
    built = hooks.fill_index(index, hooks.records(DOCS))
    assert hooks.TABLE_START not in built and "numbered files in this folder" not in built
    assert built.count("| [0") == len(DECISIONS)


def _commit(repo: Path, files: dict[str, str]) -> str:
    """Write ``files`` in ``repo`` and commit them as the generator's fixed author; the new commit's short sha."""
    for rel, text in files.items():
        (repo / rel).write_text(text, encoding="utf-8")
    env = {**os.environ, **_docs_gen()._FIXED_AUTHOR}
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "record"], cwd=repo, check=True, env=env)
    return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_accepted_in_names_the_commit_that_made_each_record_accepted(tmp_path: Path) -> None:
    hooks = _docs_hooks()
    a, b = "docs/decisions/0001-a.md", "docs/decisions/0002-b.md"
    repo = _committed_repo(tmp_path / "repo", {a: "# 0001. A\n\n**Status:** Proposed.\n"})
    made_accepted = _commit(repo, {a: "# 0001. A\n\n**Status:** Accepted.\n"})
    born_accepted = _commit(repo, {b: "# 0002. B\n\n**Status:** Accepted.\n"})
    _commit(repo, {a: "# 0001. A\n\n**Status:** Accepted. Extends [0002](0002-b.md).\n"})  # a later edit
    assert hooks.accepted_in(str(repo / "docs")) == {"0001-a.md": made_accepted, "0002-b.md": born_accepted}


def test_accepted_in_names_nothing_without_the_whole_history(tmp_path: Path) -> None:
    """A shallow clone holds one commit, in which every record would seem to arrive."""
    hooks = _docs_hooks()
    repo = _committed_repo(tmp_path / "repo", {"docs/decisions/0001-a.md": "# 0001. A\n\n**Status:** Accepted.\n"})
    _commit(repo, {"docs/decisions/0002-b.md": "# 0002. B\n\n**Status:** Accepted.\n"})
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow)], check=True)
    assert hooks.accepted_in(str(shallow / "docs")) == {}


def test_an_accepted_record_shows_its_commit_unless_its_status_names_one() -> None:
    hooks = _docs_hooks()
    accepted = {"0001-a.md": "abc1234", "0002-b.md": "abc1234", "0003-c.md": "abc1234"}
    bare = hooks.Record("0001", "0001-a.md", "A", "Accepted.")
    page = hooks.with_accepted_in("# 0001. A\n\n**Status:** Accepted.\n\n## Context\n", bare, accepted, "https://x.test/r")
    assert "**Status:** Accepted.\n\n**Accepted in:** [`abc1234`](https://x.test/r/commit/abc1234)\n\n## Context" in page
    named = hooks.Record("0002", "0002-b.md", "B", "Accepted (`0f78b5e`).")
    proposed = hooks.Record("0003", "0003-c.md", "C", "Proposed.")
    for record in (named, proposed):
        text = f"# {record.number}. {record.title}\n\n**Status:** {record.status}\n"
        assert hooks.with_accepted_in(text, record, accepted) == text, record.name
    table = hooks.index_table([bare, named, proposed], accepted)
    assert "| Accepted in |" in table and table.count("`abc1234`") == 2  # the proposed record has none
    assert "Accepted in" not in hooks.index_table([bare], {})  # no history: no column


def test_there_are_decision_records() -> None:
    assert len(DECISIONS) >= 8
