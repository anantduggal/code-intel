"""The table of commands says what the commands say, and a small question loads nothing that it does not need."""

from __future__ import annotations

import pkgutil
import subprocess
import sys
import tomllib
from pathlib import Path

import click
import pytest
from click.utils import make_default_short_help

from code_intel.commands import _ROWS, cli

ROOT = Path(__file__).resolve().parents[2]
HEAVY: frozenset[str] = frozenset(
    ("bm25s", "code_intel.cli", "fastapi", "httpx", "mcp", "numpy", "pipeline.call_tracer", "tree_sitter", "uvicorn", "yaml")
)


def test_the_installed_command_is_this_one() -> None:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert pkgutil.resolve_name(scripts["code-intel"]) is cli


@pytest.mark.parametrize("row", _ROWS, ids=lambda row: row.name)
def test_a_row_says_what_its_command_says(row) -> None:
    command = cli.commands[row.name]
    assert command.name == row.name and not command.hidden and not command.deprecated and not command.short_help
    assert row.summary == make_default_short_help(command.help or "", max_length=1000)


def test_every_row_leads_to_its_command_whatever_was_imported_before() -> None:
    """A file of a package covers what the package's ``__init__`` calls by the same name, as soon as anybody imports the file."""
    code = """
import contextlib, importlib, pkgutil
import click, code_intel
from code_intel.commands import _ROWS, cli
for module in pkgutil.walk_packages(code_intel.__path__, "code_intel."):
    if ".tests" not in module.name and not module.name.endswith("__main__"):
        with contextlib.suppress(ImportError):  # of a library that is not installed
            importlib.import_module(module.name)
print([row.name for row in _ROWS if getattr(cli.commands[row.name], "name", None) != row.name])
"""
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.splitlines()[-1] == "[]", done.stdout


@pytest.mark.parametrize("width", [60, 80, 120])
def test_the_list_in_help_is_the_one_that_click_writes_of_the_commands(width: int) -> None:
    def commands_of(group: click.Group) -> str:
        formatter = click.HelpFormatter(width=width)
        group.format_commands(click.Context(group), formatter)
        return formatter.getvalue()

    assert commands_of(cli) == commands_of(click.Group(commands=dict(cli.commands)))


def test_every_command_has_a_row() -> None:
    named = {row.at.partition(":")[0] for row in _ROWS}
    sources = [path for path in (ROOT / "code_intel").rglob("*.py") if "tests" not in path.parts]
    written = {path for path in sources if "\n@click.command(" in (text := path.read_text()) or "\n@click.group(" in text}
    written.remove(ROOT / "code_intel" / "commands.py")
    modules = {".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__") for path in written}
    assert named <= modules
    alone = [module for module in modules - named if "\nif __name__ == " not in Path(pkgutil.resolve_name(module).__file__).read_text()]
    assert not alone, "neither in the table nor a program of its own"
    for module in named:
        found = [it for it in vars(sys.modules.get(module) or pkgutil.resolve_name(module)).values() if isinstance(it, click.Command)]
        below = [command for group in found if isinstance(group, click.Group) and group is not cli for command in group.commands.values()]
        assert {it.name for it in found if it is not cli and it not in below} <= set(cli.commands), module


def _loaded(*args: str) -> frozenset[str]:
    """The heavy modules that a new process has loaded when it has run this command."""
    code = f"import sys\nfrom code_intel.commands import cli\ncli({list(args)!r}, standalone_mode=False)\nprint('LOADED', *sys.modules)"
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    return HEAVY.intersection(done.stdout.rpartition("LOADED")[2].split())


def test_a_small_question_loads_no_library_of_another_command(tmp_path: Path) -> None:
    (tmp_path / "shop.py").write_text("def price():\n    return 1\n\n\ndef total():\n    return price()\n")
    db = str(tmp_path / "out" / "graph.db")
    for git in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "shop"]):
        subprocess.run(["git", *git], cwd=tmp_path, check=True)
    assert "code_intel.cli" in _loaded("build", "--repo", str(tmp_path), "--db", db), "this would not see a library that is loaded"
    assert _loaded("--help") == set()
    repo = ["--repo", str(tmp_path)]
    for question in (
        ["callers", "price", *repo],
        ["where", "price", *repo],
        ["impact", "price", *repo],
        ["trace", "total", "price"],
        ["status", *repo],
    ):
        assert _loaded(*question, "--db", db) == set(), question


ANOTHER_PROGRAM = "import runpy, sys\nsys.argv[1:] = ['check', '--help']\nrunpy.run_module('code_intel.cli', run_name='__main__')"


@pytest.mark.parametrize(
    "how", [["-m", "code_intel.cli", "check", "--help"], ["-c", ANOTHER_PROGRAM]], ids=["itself", "from another program"]
)
def test_the_file_of_build_is_a_program_as_before(how: list[str]) -> None:
    """Scripts start it so. For ``python -m cProfile -m code_intel.cli`` and eval/perf/legacy_build.py ``__main__`` is another program."""
    done = subprocess.run([sys.executable, *how], cwd=ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 0 and "Check graph invariants" in done.stdout, done.stderr
