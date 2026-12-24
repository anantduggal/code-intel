"""The table of commands says what the commands say, and a small question loads nothing that it does not need."""

from __future__ import annotations

import contextlib
import json
import pkgutil
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import click
import pytest
from click.testing import CliRunner
from click.utils import make_default_short_help

from code_intel.commands import _ROWS, cli
from code_intel.repo_top import CodeName, _from_here, as_meant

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
    _type(shop, "build", "--db", str(below / ".code-intel" / "graph.db"), "--exclude", "shop/other.py")
    assert "late" not in _type(below, "callers", "total") and "late" in _type(shop, "callers", "total")


def test_the_graph_of_another_repository_never_takes_the_place_of_this_one(shop, tmp_path) -> None:
    """Two worktrees of one repository, each with a caller of its own, and ``--repo`` names the other one."""
    other = tmp_path / "shop-2"
    subprocess.run(["git", "worktree", "add", "-q", str(other)], cwd=shop, check=True)
    (other / "shop" / "api" / "routes.py").write_text(SHOP["shop/api/routes.py"].replace("quote", "invoice"))
    subprocess.run(["git", "commit", "-qam", "other"], cwd=other, check=True)
    own = {shop: "quote", other: "invoice"}
    for top in own:
        _type(top, "build")
    for top, named in ((shop, other), (other, shop)):
        below = top / "shop" / "api"
        published = (top / ".code-intel" / "CURRENT").read_text()
        _type(below, "setup", "--agents", "claude", "--repo", str(named))
        assert str(top) not in (named / ".mcp.json").read_text() and not (below / ".mcp.json").exists()
        _type(below, "build", "--repo", str(named))
        assert (top / ".code-intel" / "CURRENT").read_text() == published and not (below / ".code-intel").exists()
        for t in own:
            said = _type(t, "callers", "total")
            assert [name for name in own.values() if name in said] == [own[t]]


@pytest.fixture
def other(git_repo):
    """Another project, with a function of the same name."""
    repo = git_repo("other")
    repo.write("app.py", "def total(items):\n    return 0\n\n\ndef elsewhere(items):\n    return total(items)\n")
    repo.commit("other")
    return repo.path


def _output_of(folder: Path, *words: str) -> str:
    """All that the command says, its notes, too."""
    code = "from code_intel.commands import cli; cli()"
    done = subprocess.run([sys.executable, "-c", code, *words], cwd=folder, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout + done.stderr


def _refused(folder: Path, *words: str) -> str:
    code = "from code_intel.commands import cli; cli()"
    done = subprocess.run([sys.executable, "-c", code, *words], cwd=folder, capture_output=True, text=True)
    assert done.returncode == 1 and not done.stdout, done.stdout
    return done.stderr


@pytest.mark.parametrize("where", ["shop", "shop/shop/api", "nowhere"])
def test_the_graph_of_the_repository_that_is_typed_is_its_own(shop, other, tmp_path, where) -> None:
    folder = tmp_path / where
    folder.mkdir(exist_ok=True)
    _type(shop, "build")
    published = (shop / ".code-intel" / "CURRENT").read_text()
    _type(folder, "build", "--repo", str(other))
    _type(folder, "setup", "--repo", str(other), "--agents", "claude")
    assert (shop / ".code-intel" / "CURRENT").read_text() == published and (other / ".code-intel" / "CURRENT").exists()
    assert not (tmp_path / "nowhere" / ".code-intel").exists() and not (shop / "shop" / "api" / ".code-intel").exists()
    assert "elsewhere" in _type(folder, "callers", "total", "--repo", str(other))
    assert "routes.py" in _type(shop, "callers", "total") and "elsewhere" in _type(other, "callers", "total")
    assert "elsewhere" in _type(folder, "dead", "app.py", "--repo", str(other))
    typed = tmp_path / "typed" / "graph.db"
    _type(folder, "build", "--repo", str(other), "--db", str(typed))  # what is typed counts as it is typed
    assert "elsewhere" in _type(folder, "callers", "total", "--db", str(typed))


def _serve(folder: Path, *how: str) -> subprocess.CompletedProcess[str]:
    """The MCP server as an agent starts it; it ends with its input."""
    server = [sys.executable, "-P", "-m", "code_intel.mcp.server", *how]
    return subprocess.run(server, cwd=folder, capture_output=True, text=True, input="", timeout=60)


def test_only_what_declares_it_reads_the_repository_from_the_environment(shop, other, monkeypatch) -> None:
    """``CODE_INTEL_REPO`` is set for a server. An everyday command, a check before a push above all, stays with the folder it is typed in."""
    _type(shop, "build")
    _type(other, "build")
    monkeypatch.chdir(shop / "shop")
    without = {row.name: _reaches(row.name) for row in _ROWS}
    monkeypatch.setenv("CODE_INTEL_REPO", str(other))
    moved = {name for name, given in without.items() if _reaches(name) != given}
    assert (
        moved == {row.name for row in _ROWS for p in cli.commands[row.name].params if p.name == "repo" and p.envvar} == {"serve", "explore"}
    )
    assert _reaches("serve")["db"] == str(other / ".code-intel" / "graph.db")
    assert "routes.py" in _type(shop, "callers", "total")
    assert _serve(shop).returncode == 0
    shutil.rmtree(other / ".code-intel")
    assert _reaches("serve")["db"] == str(other / ".code-intel" / "graph.db")  # not this folder's in its place
    assert _serve(shop).returncode == 0 and str(shop) not in _serve(shop).stderr


def test_a_typed_graph_says_which_repository_is_meant(shop, other, tmp_path) -> None:
    """Git is asked there, too: a branch that only the other one has, and its own HEAD."""
    _type(shop, "build")
    _type(other, "build")
    subprocess.run(["git", "branch", "only-there"], cwd=other, check=True)
    far = str(other / ".code-intel" / "graph.db")
    below = shop / "shop"
    assert _type(below, "prepush", "--base", "only-there", "--db", far) == _type(other, "prepush", "--base", "only-there")
    assert "HEAD" not in _output_of(below, "callers", "total", "--db", far)  # not behind: it is held against the HEAD of its own repository
    apart = tmp_path / "graphs" / "one.db"  # it lies in no repository, and says whose it is
    _type(shop, "build", "--repo", str(other), "--db", str(apart))
    assert _reaches_from(below, "callers", "total", "--db", str(apart))["repo"] == str(other)
    assert _reaches_from(below, "callers", "total", "--db", str(tmp_path / "none.db"))["repo"] == str(shop)  # nobody says it
    assert _reaches_from(below, "callers", "total", "--db", str(apart), "--repo", ".")["repo"] == "."
    for name in ("build", "setup"):  # there it is where the graph goes
        assert str(_reaches_from(below, name, "--db", str(apart))["repo"]) == str(shop)


def test_docs_of_a_typed_graph_are_about_its_repository_and_stand_where_one_is(shop, other) -> None:
    """The code and the history are read where the graph is of; what is written goes where one stands, as with every other command."""
    _type(shop, "build")
    _type(other, "build")
    far = str(other / ".code-intel" / "graph.db")
    assert json.loads(_type(shop / "shop", "docs", "--db", far, "--dry-run", "--json"))["out_dir"] == str(shop / "docs/code-intel")
    _type(shop / "shop", "docs", "--db", far)
    pages = {p.relative_to(shop).as_posix(): p.read_text() for p in (shop / "docs/code-intel").rglob("*.md")}
    assert pages and not (other / "docs").exists()
    _type(other, "docs")
    assert {name: (other / name).read_text() for name in pages} == pages  # as they are when it is typed there
    with contextlib.chdir(shop):
        late = CliRunner().invoke(cli, ["docs", "--db", far, "--check", "--no-git"])
    assert late.exit_code == 1 and f"code-intel docs --db {far} --out docs/code-intel" in late.output
    assert _type(shop, "docs", "--repo", str(other), "--db", far, "--check").startswith("Up to date")  # typed, it is where they go


def test_a_file_that_lies_here_is_not_meant_in_a_graph_that_is_of_another_repository(shop, other) -> None:
    """``--db`` is typed: only its place says whose graph it is."""
    _type(shop, "build")
    _type(other, "build")
    below = shop / "shop" / "api"
    (below / "app.py").write_text("")
    inside = shop / "vendor" / "other"  # a repository of its own in this one
    shutil.copytree(other, inside)
    assert "elsewhere" in _type(below, "dead", "app.py", "--db", str(inside / ".code-intel" / "graph.db"))
    far = str(other / ".code-intel" / "graph.db")
    assert "app.py" in _type(below, "overview", "app.py", "--db", far) and "elsewhere" in _type(below, "dead", "app.py", "--db", far)
    own = "../../.code-intel/graph.db"
    assert _type(below, "impact", "../cart.py", "--db", own) == _type(shop, "impact", "shop/cart.py")


def test_the_server_finds_the_graph_as_the_commands_do(shop, tmp_path) -> None:
    below = shop / "shop" / "api"
    assert _serve(below).returncode == 0  # the first question builds it
    nowhere = _serve(tmp_path)
    assert nowhere.returncode == 1 and "no folder of a git repository" in nowhere.stderr
    _type(shop, "build")
    assert _serve(below).returncode == 0 and _serve(shop).returncode == 0


def test_a_graph_that_says_it_is_of_another_repository_is_not_answered_from(shop, other, tmp_path, monkeypatch) -> None:
    """As ``build --repo OTHER`` wrote it before."""
    _type(shop, "build", "--repo", str(other), "--db", ".code-intel/graph.db")
    for folder in (shop, shop / "shop"):
        for words in (["callers", "total"], ["overview"], ["status"], ["check"]):
            said = _refused(folder, *words)
            assert str(other) in said and f"not of {shop}" in said and "Next: code-intel build, or" in said, words
            typed = shlex.split(said.rpartition("meant: ")[2])
            assert _type(folder, *words, *typed) and typed[0] == "--db"  # what it says can be typed for each
    assert "elsewhere" in _type(shop, "callers", "total", "--db", ".code-intel/graph.db")  # typed
    typed = ["--db", ".code-intel/graph.db"]  # as `setup` registers it
    for how, code in ((typed, 1), ([*typed, "--repo", str(shop)], 1), ([], 1), ([*typed, "--repo", str(other)], 0)):
        done = _serve(shop, *how)
        assert done.returncode == code and (code == 0 or (str(other) in done.stderr and "Next: code-intel build" in done.stderr)), how
    worktree = tmp_path / "shop-2"
    subprocess.run(["git", "worktree", "add", "-q", str(worktree)], cwd=shop, check=True)
    shutil.copytree(shop / ".code-intel", worktree / ".code-intel")
    git_dir = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=worktree, capture_output=True, text=True, check=True).stdout
    monkeypatch.setenv("GIT_DIR", git_dir.strip())  # as git sets it for a hook there
    assert str(other) in _refused(worktree, "callers", "total")
    monkeypatch.delenv("GIT_DIR")
    _type(shop, "build", "--incremental")
    assert "routes.py" in _type(shop / "shop", "callers", "total")


@pytest.mark.parametrize("how", ["moved", "copied", "cloned", "a worktree", "another commit since", "a shallow clone"])
def test_the_same_project_at_another_path_is_answered(shop, tmp_path, how) -> None:
    _type(shop, "build")
    there = tmp_path / "there"
    if how == "moved":
        shop.rename(there)
    elif how == "copied":
        shutil.copytree(shop, there)
    elif how == "a worktree":
        subprocess.run(["git", "worktree", "add", "-q", str(there)], cwd=shop, check=True)
        shutil.copytree(shop / ".code-intel", there / ".code-intel")
    else:
        depth = ["--depth", "1"] if how == "a shallow clone" else []
        subprocess.run(["git", "clone", "-q", *depth, f"file://{shop}", str(there)], check=True)
        if how != "cloned":  # the clone does not hold the commit the graph is built at
            (shop / "shop" / "late.py").write_text("LATE = 1\n")
            subprocess.run(["git", "add", "-A"], cwd=shop, check=True)
            subprocess.run(["git", "commit", "-qm", "late"], cwd=shop, check=True)
            _type(shop, "build")
        shutil.copytree(shop / ".code-intel", there / ".code-intel")
    assert "routes.py" in _type(there, "callers", "total")


def test_a_config_that_lists_no_repositories_is_not_where_one_begins(shop) -> None:
    (shop / "shop" / ".code-intel.toml").write_text('[exclude]\npatterns = ["vendor/"]\n')
    below = shop / "shop" / "api"
    _type(below, "build")
    assert (shop / ".code-intel" / "CURRENT").exists() and "routes.py" in _type(below, "callers", "total")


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


@pytest.mark.parametrize("branch", ["lib/x", "routes.py"])
def test_a_branch_that_has_the_name_of_a_folder_or_a_file_stays_a_branch(shop, branch) -> None:
    below = shop / "shop" / "api"
    (below / "lib" / "x").mkdir(parents=True)
    subprocess.run(["git", "branch", branch], cwd=shop, check=True)
    (shop / "shop" / "cart.py").write_text("def total(items, rate):\n    return sum(items) * rate\n")
    for words in (["review", branch, "--no-model"], ["review-context", branch]):
        assert _type(below, *words).count("routes.py") == _type(shop, *words).count("routes.py") > 0, words


def test_a_text_is_no_path(shop) -> None:
    _type(shop, "build")
    below = shop / "shop" / "api"
    for text in ("The total changed after adding another item. " * 30, "routes.py", "lib/x " * 200):
        assert _type(below, "plan", text) == _type(shop, "plan", text), text[:40]
    for word in ("a/" * 3000 + "b", "x\0y/z", "q" * 5000 + ".py"):
        assert _from_here(below, shop, word, True) == word


def _reaches(name: str, *words: str) -> dict[str, object]:
    """What the function of a command is called with. Resilient: an option that a command asks for is not what is tested here."""
    with click.Context(cli, info_name="code-intel") as group:
        cli.resolve_command(group, [name])
        with cli.commands[name].make_context(name, list(words), parent=group, resilient_parsing=True) as ctx:
            return ctx.params | as_meant(ctx)


def _reaches_from(folder: Path, name: str, *words: str) -> dict[str, object]:
    with contextlib.chdir(folder):
        return _reaches(name, *words)


@pytest.mark.parametrize("word", ["routes.py", "lib/x", "routes.py is slow. " * 300])
def test_no_command_changes_what_is_typed_unless_it_says_that_it_names_code(shop, monkeypatch, word) -> None:
    """Every argument of every command, read from the program: only one that is declared as code is taken for a file that lies here."""
    below = shop / "shop" / "api"
    (below / "lib" / "x").mkdir(parents=True)
    monkeypatch.chdir(below)
    as_typed, as_code = set(), set()
    for row in _ROWS:
        arguments = [param for param in cli.commands[row.name].params if isinstance(param, click.Argument)]
        got = _reaches(row.name, *[word] * len(arguments)) if arguments else {}
        for param in arguments:
            value = got[str(param.name)]
            value = value[0] if isinstance(value, tuple) else value
            code = isinstance(param.type, CodeName) and (param.type.folders or word == "routes.py")
            (as_code if code else as_typed).add((row.name, value))
    assert {value for _, value in as_typed} == {word} and {"review", "plan", "diff-impact", "where"} <= {name for name, _ in as_typed}
    assert {value for _, value in as_code} == {word if len(word) > 99 else f"shop/api/{word}"} and len(as_code) > 2


def test_it_does_not_matter_where_the_repository_is_typed(shop, other, monkeypatch) -> None:
    """``--module api --repo OTHER`` names OTHER's folder, as ``--repo OTHER --module api`` does; every command, read from the program."""
    monkeypatch.chdir(shop / "shop")
    seen = set()
    for row in _ROWS:
        params = cli.commands[row.name].params
        code = [p for p in params if isinstance(p.type, CodeName)]
        if not code or not any(p.name == "repo" for p in params):
            continue
        for word in ("api", "cart.py", "./cart.py", "../shop"):
            words = [w for p in code for w in ([word] if isinstance(p, click.Argument) else [p.opts[0], word])]
            before, behind = (_reaches(row.name, *typed) for typed in (["--repo", str(other), *words], [*words, "--repo", str(other)]))
            own = _reaches(row.name, *words, "--repo", str(shop))
            assert before == behind and own == _reaches(row.name, "--repo", str(shop), *words), (row.name, word)
            for p in code:
                assert before[str(p.name)] in (word, (word,)), row.name  # OTHER's, not a file of the folder one stands in
                seen.add((row.name, own[str(p.name)]))
    assert {("dead", "shop/api"), ("docs", ("shop/api",)), ("impact", "shop/cart.py"), ("companions", ("shop/cart.py",))} <= seen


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


def test_no_help_shows_the_insides_of_the_program(shop, monkeypatch) -> None:
    monkeypatch.chdir(shop / "shop")
    for row in _ROWS:
        said = CliRunner().invoke(cli, [row.name, "--help"])
        assert said.exit_code == 0 and "Usage:" in said.output, row.name
        assert not re.search(r"bound method|PosixPath|<function|object at 0x|" + re.escape(str(shop)), said.output), row.name


def test_the_first_question_builds_the_graph_of_the_repository_that_is_meant(shop, other) -> None:
    for folder, words, quoted in (
        (shop / "shop", ["callers", "total"], "routes.py"),
        (shop, ["callers", "total", "--repo", str(other)], "elsewhere"),
        (shop, ["why", "total", "--repo", str(other)], "app.py"),
        (shop / "shop", ["docs", "--repo", str(other)], f"to {other}/docs"),
        (shop / "shop", ["docs"], f"to {shop}/docs"),
    ):
        assert quoted in _type(folder, *words), words
    assert not (shop / ".code-intel").exists() and not (other / ".code-intel").exists()  # nobody asked for one there


def test_what_to_type_for_a_graph_is_as_short_as_it_is_true(shop, other) -> None:
    for folder, words, said in (  # a graph that is named and not there: nothing says whose it is to be
        (shop, ["docs", "--db", "far/graph.db"], "Next: build it first: code-intel build --db far/graph.db\n"),
        (shop, ["explore", "--db", "/far/graph.db"], "Next: build it first: code-intel build --repo <repo> --db /far/graph.db\n"),
        (
            shop / "shop",
            ["callers", "total", "--db", "far/graph.db"],
            "Run `code-intel build --repo <repo> --db far/graph.db` first (or pass --db).\n",
        ),
        (
            shop,
            ["why", "total", "--db", "/far/graph.db"],
            "Run `code-intel build --repo <repo> --db /far/graph.db` first (or pass --db).\n",
        ),
    ):
        assert _refused(folder, *words).endswith(said), words
    assert _type(shop, "setup", "--agents", "claude").endswith("build it with: code-intel build\n")
    assert _type(shop, "setup", "--agents", "claude", "--repo", str(other)).endswith(f"build it with: code-intel build --repo {other}\n")
    assert "never rebuild it" in (shop / "CLAUDE.md").read_text()  # each question brings the graph up to date
    said = _type(shop, "setup", "--agents", "claude", "--db", ".code-intel/team.db").strip()
    assert said.endswith(f"build it with: code-intel build --db {shop}/.code-intel/team.db")
    _type(shop, *said.rpartition("code-intel ")[2].split())
    assert "routes.py" in _type(shop, "callers", "total", "--db", ".code-intel/team.db")  # what it says makes the graph that it is about


def test_what_to_type_can_be_typed(shop, git_repo) -> None:
    """With a space in a name, too: a shell reads it as it is meant."""
    bills = git_repo("shop bills")
    bills.write("bill.py", "def total(items):\n    return 0\n\n\ndef quote(items):\n    return total(items)\n")
    bills.commit("bills")
    said = [
        _type(shop, "setup", "--agents", "claude", "--repo", "../shop bills"),
        _refused(shop, "docs", "--db", "../my files/graph.db"),
        _type(shop, "setup", "--dry-run", "--repo", str(bills.path)),
    ]
    typed = [shlex.split(text.rpartition("code-intel ")[2]) for text in said]
    assert typed == [["build", "--repo", str(bills.path)], ["build", "--db", "../my files/graph.db"], ["build", "--repo", str(bills.path)]]
    _type(shop, *typed[0])
    assert "bill.py" in _type(shop, "callers", "total", "--repo", "../shop bills")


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
