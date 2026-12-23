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


SHOP = {
    "pyproject.toml": '[project]\nname = "shop"\nversion = "0.1"\n',
    "shop/__init__.py": "",
    "shop/cart.py": "def total(items):\n    return sum(items)\n",
    "shop/api/__init__.py": "",
    "shop/api/routes.py": "from shop.cart import total\n\n\ndef quote(items):\n    return total(items)\n",
}


def _type(folder: Path, *words: str) -> str:
    """What the command as a person types it says in *folder*."""
    done = subprocess.run(
        [sys.executable, "-c", "from code_intel.commands import cli; cli()", *words], cwd=folder, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    for path, text in SHOP.items():
        repo.write(path, text)
    repo.commit("shop")
    return repo.path


def test_a_folder_of_the_repository_is_as_good_as_its_top(shop) -> None:
    below = shop / "shop" / "api"
    _type(below, "build")
    assert (shop / ".code-intel" / "CURRENT").exists() and not (below / ".code-intel").exists()
    for words in (["callers", "total"], ["where", "quote"], ["impact", "total"], ["tests-for", "total"], ["overview"], ["pack", "total"]):
        assert _type(below, *words) == _type(shop, *words), words
    assert "routes.py" in _type(below, "callers", "total")


def test_a_graph_that_lies_in_the_folder_itself_is_the_one_that_is_meant(shop) -> None:
    _type(shop, "build")
    below = shop / "shop" / "api"
    (shop / "shop" / "other.py").write_text("from shop.cart import total\n\n\ndef late(items):\n    return total(items)\n")
    subprocess.run(["git", "add", "-A"], cwd=shop, check=True)
    _type(shop, "build", "--db", str(below / ".code-intel" / "graph.db"))
    assert "late" in _type(below, "callers", "total") and "late" not in _type(shop, "callers", "total")


def test_the_graph_of_another_repository_never_takes_the_place_of_this_one(shop, tmp_path) -> None:
    """Two worktrees of one repository, each with a caller of its own, and ``--repo`` names the other one."""
    other = tmp_path / "shop-2"
    subprocess.run(["git", "worktree", "add", "-q", str(other)], cwd=shop, check=True)
    (other / "shop" / "api" / "routes.py").write_text(SHOP["shop/api/routes.py"].replace("quote", "invoice"))
    subprocess.run(["git", "commit", "-qam", "other"], cwd=other, check=True)
    own = {shop: "quote", other: "invoice"}
    for top in own:
        _type(top, "build")
    published = {top: (top / ".code-intel" / "CURRENT").read_text() for top in own}
    for top, named in ((shop, other), (other, shop)):
        below = top / "shop" / "api"
        _type(below, "setup", "--agents", "claude", "--repo", str(named))
        assert str(top) not in (named / ".mcp.json").read_text() and not (below / ".mcp.json").exists()
        _type(below, "build", "--repo", str(named))
        assert {t: (t / ".code-intel" / "CURRENT").read_text() for t in own} == published
        for t in own:
            said = _type(t, "callers", "total")
            assert [name for name in own.values() if name in said] == [own[t]]


def test_a_file_that_is_typed_is_the_one_that_lies_there(shop, git_repo) -> None:
    """The same names at the top are other files."""
    below = shop / "shop" / "api"
    (below / "routes.py").write_text(SHOP["shop/api/routes.py"] + "\n\ndef _unused():\n    return 3\n")
    (shop / "routes.py").write_text("def _old():\n    return 4\n")
    (shop / "api").mkdir()
    (shop / "api" / "old.py").write_text("def _older():\n    return 5\n")
    subprocess.run(["git", "add", "-A"], cwd=shop, check=True)
    _type(shop, "build")
    for words in ("dead routes.py", "dead ./routes.py", "dead .", "dead ../api", "dead ../api/"):
        assert "_unused" in (said := _type(below, *words.split())) and "_old" not in said, words
    assert "_unused" in (said := _type(shop / "shop", "dead", "api")) and "_older" not in said
    assert all(name in _type(below, "dead", "../..") for name in ("_unused", "_old", "_older"))
    for here, there in (
        ("impact ../cart.py", "impact shop/cart.py"),
        ("callers ../cart.py:1", "callers shop/cart.py:1"),
        ("overview .", "overview shop/api"),
        ("overview ..", "overview shop"),
        ("overview routes.py", "overview shop/api/routes.py"),
        ("impact shop/cart.py", "impact shop/cart.py"),  # as an answer names it
        ("callers shop/cart.py:total:Function", "callers shop/cart.py:total:Function"),
        ("changes ..", "changes shop"),
    ):
        assert _type(below, *here.split()) == _type(shop, *there.split()), here


def test_a_folder_with_a_config_is_the_one_that_is_meant(git_repo) -> None:
    """``[[repos]]`` below the top of another repository (docs/configuration.md)."""
    outer = git_repo("outer")
    outer.write(".gitignore", "work/\n")
    outer.write("top.py", "def total(items):\n    return 0\n")
    outer.commit("outer")
    work = outer.path / "work"
    for name in ("api", "lib"):
        repo = git_repo(f"outer/work/{name}")
        repo.write(
            f"{name}_code.py", f"def total_{name}(items):\n    return items\n\n\ndef quote_{name}(items):\n    return total_{name}(items)\n"
        )
        repo.commit(name)
    (work / ".code-intel.toml").write_text('[[repos]]\nname = "api"\npath = "api"\n\n[[repos]]\nname = "lib"\npath = "lib"\n')
    (work / "notes").mkdir()
    _type(work / "notes", "build")
    assert (work / ".code-intel" / "CURRENT").exists() and not (outer.path / ".code-intel").exists()
    assert "quote_api" in _type(work, "callers", "total_api") and "quote_lib" in _type(work / "notes", "callers", "total_lib")


def test_setup_says_in_which_folder_it_writes(shop) -> None:
    below = shop / "shop" / "api"
    _type(shop, "build")
    assert f"In {shop}:" in _type(below, "setup", "--agents", "claude")
    assert (shop / ".mcp.json").exists() and not (below / ".mcp.json").exists()
    assert ".code-intel/graph.db" in (shop / ".mcp.json").read_text() and str(shop) not in (shop / ".mcp.json").read_text()
    assert "In " not in _type(shop, "setup", "--agents", "claude")


def test_the_repository_that_is_typed_by_its_name_has_its_own_graph(shop) -> None:
    _type(shop, "build")
    below = shop / "shop" / "api"
    for named in ("../..", "..", ".", str(shop)):
        assert _type(below, "callers", "total", "--repo", named) == _type(shop, "callers", "total"), named


@pytest.mark.parametrize("where, how", [(".", ["--repo", "shop/api"]), ("shop/api", [])], ids=["named", "typed there"])
def test_a_build_of_a_folder_is_one_of_the_repository_and_says_so(shop, tmp_path, where, how) -> None:
    code = "from code_intel.commands import cli; cli()"
    build = [sys.executable, "-c", code, "build", *how]
    done = subprocess.run(build, cwd=shop / where, capture_output=True, text=True)
    said = f"{shop / 'shop' / 'api'} is a folder of the repository {shop}: all of it is built"
    assert done.returncode == 0 and said in done.stderr, done.stderr
    assert "routes.py" in _type(shop, "callers", "total")
    outside = subprocess.run([sys.executable, "-c", code, "build"], cwd=tmp_path, capture_output=True, text=True)
    assert outside.returncode == 1 and "is not a git repository" in outside.stderr
