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

from code_intel.commands import _ROWS, cli
from code_intel.mcp import stdio_server as server
from code_intel.repo_top import CodeName, _from_here, as_meant

ROOT = Path(__file__).resolve().parents[2]
HEAVY: frozenset[str] = frozenset(
    ("bm25s", "code_intel.cli", "fastapi", "httpx", "mcp", "numpy", "pipeline.call_tracer", "tree_sitter", "uvicorn", "yaml")
)


def test_the_installed_command_is_this_one() -> None:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert pkgutil.resolve_name(scripts["code-intel"]) is cli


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


@pytest.mark.parametrize("width", [60, 1000], ids=["cut to fit", "whole"])
def test_the_list_in_help_is_the_one_that_click_writes_of_the_commands(width: int) -> None:
    """It is written from the table, without an import of the commands: each summary is what its command says of itself."""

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


#: What reads the files of the project for a question, too: the parser that says what stands in a line.
READS = frozenset({"tree_sitter"})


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
    for question, needs in (
        (["callers", "price", *repo], READS),
        (["where", "price", *repo], set()),
        (["impact", "price", *repo], READS),
        (["trace", "total", "price"], set()),
        (["status", *repo], set()),
    ):
        assert _loaded(*question, "--db", db) <= needs, question


def test_the_file_of_build_is_a_program_as_before() -> None:
    """Scripts start it so."""
    done = subprocess.run(
        [sys.executable, "-m", "code_intel.cli", "check", "--help"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0 and "Check graph invariants" in done.stdout, done.stderr


def test_a_build_loads_nothing_of_servers_and_of_the_net(git_repo, tmp_path: Path) -> None:
    """Each update after an edit starts a process, and waits for what that loads."""
    repo = git_repo()
    repo.write("shop.py", "def total():\n    return 1\n")
    repo.commit("shop")
    loaded = _loaded("build", "--repo", str(repo.path), "--db", str(tmp_path / "graph.db"))
    assert not loaded & {"fastapi", "httpx", "mcp", "uvicorn"} and "tree_sitter" in loaded


SHOP = {
    "pyproject.toml": '[project]\nname = "shop"\nversion = "0.1"\n',
    "shop/__init__.py": "",
    "shop/cart.py": "def total(items):\n    return sum(items)\n",
    "shop/api/__init__.py": "",
    "shop/api/routes.py": "from shop.cart import total\n\n\ndef quote(items):\n    return total(items)\n",
}


def _said(folder: Path, *words: str, of: click.Command = cli) -> tuple[int, str, str]:
    """Exit code, output and errors of the command as a person types it in *folder*."""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(folder)
        done = CliRunner().invoke(of, words, prog_name="code-intel")
    assert done.exception is None or isinstance(done.exception, SystemExit), done.exc_info
    return done.exit_code, done.stdout, done.stderr


def _type(folder: Path, *words: str) -> str:
    code, said, errors = _said(folder, *words)
    assert code == 0, said + errors
    return said


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    for path, text in SHOP.items():
        repo.write(path, text)
    repo.commit("shop")
    return repo.path


def test_a_graph_that_lies_in_the_folder_itself_is_the_one_that_is_meant(shop) -> None:
    _type(shop, "build")
    below = shop / "shop" / "api"
    (shop / "shop" / "other.py").write_text("from shop.cart import total\n\n\ndef late(items):\n    return total(items)\n")
    subprocess.run(["git", "add", "-A"], cwd=shop, check=True)
    _type(shop, "build", "--db", str(below / ".code-intel" / "graph.db"), "--exclude", "shop/other.py")
    known = [{row["name"] for row in json.loads(_type(folder, "callers", "total", "--json"))["callers"]} for folder in (below, shop)]
    assert "late" not in known[0] and "late" in known[1]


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
    code, said, errors = _said(folder, *words)
    assert code == 1 and not said, said
    return errors


def test_the_graph_of_the_repository_that_is_typed_is_its_own(shop, other, tmp_path) -> None:
    below = shop / "shop" / "api"
    _type(shop, "build")
    published = (shop / ".code-intel" / "CURRENT").read_text()
    _type(below, "build", "--repo", str(other))
    _type(below, "setup", "--repo", str(other), "--agents", "claude")
    assert (shop / ".code-intel" / "CURRENT").read_text() == published and (other / ".code-intel" / "CURRENT").exists()
    assert not (below / ".code-intel").exists() and not (below / ".mcp.json").exists() and (other / ".mcp.json").exists()
    assert "elsewhere" in _type(below, "callers", "total", "--repo", str(other))
    assert "routes.py" in _type(shop, "callers", "total") and "elsewhere" in _type(other, "callers", "total")
    assert "elsewhere" in _type(below, "dead", "app.py", "--repo", str(other))
    typed = tmp_path / "typed" / "graph.db"
    _type(below, "build", "--repo", str(other), "--db", str(typed))  # what is typed counts as it is typed
    assert "elsewhere" in _type(below, "callers", "total", "--db", str(typed))


def _serve(folder: Path, *how: str) -> tuple[int, str, Path | None]:
    """Exit code and errors of the MCP server as an agent starts it, up to where it would serve, and the graph it would answer from."""
    graphs: list[Path] = []

    class Server:
        def __init__(self, db: Path, **_: object) -> None:
            graphs.append(Path(db))

        def run(self, transport: str) -> None:
            assert transport == "stdio"

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(server, "create_mcp_server", Server)
        code, _, errors = _said(folder, *how, of=server.cli)
    return code, errors, graphs[0] if graphs else None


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
    assert _serve(shop) == (0, "", other / ".code-intel" / "graph.db")
    shutil.rmtree(other / ".code-intel")
    assert _reaches("serve")["db"] == str(other / ".code-intel" / "graph.db")  # not this folder's in its place
    assert _serve(shop) == (0, "", other / ".code-intel" / "graph.db")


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
    own = shop / ".code-intel" / "graph.db"
    assert _serve(below) == (0, "", own)  # the first question builds it
    code, errors, _ = _serve(tmp_path)
    assert code == 1 and "no folder of a git repository" in errors
    _type(shop, "build")
    assert _serve(below) == _serve(shop) == (0, "", own)


def test_a_graph_that_says_it_is_of_another_repository_is_not_answered_from(shop, other, tmp_path, monkeypatch) -> None:
    """As ``build --repo OTHER`` wrote it before."""
    _type(shop, "build", "--repo", str(other), "--db", ".code-intel/graph.db")
    for folder, words in ((shop, ["status"]), (shop / "shop", ["callers", "total"])):
        said = _refused(folder, *words)
        assert str(other) in said and f"not of {shop}" in said and "Next: code-intel build, or" in said, words
        typed = shlex.split(said.rpartition("meant: ")[2])
        assert _type(folder, *words, *typed) and typed[0] == "--db"  # what it says can be typed
    assert "elsewhere" in _type(shop, "callers", "total", "--db", ".code-intel/graph.db")  # typed
    typed = ["--db", ".code-intel/graph.db"]  # as `setup` registers it
    for how, code in ((typed, 1), ([*typed, "--repo", str(shop)], 1), ([], 1), ([*typed, "--repo", str(other)], 0)):
        got, errors, _ = _serve(shop, *how)
        assert got == code and (code == 0 or (str(other) in errors and "Next: code-intel build" in errors)), how
    worktree = tmp_path / "shop-2"
    subprocess.run(["git", "worktree", "add", "-q", str(worktree)], cwd=shop, check=True)
    shutil.copytree(shop / ".code-intel", worktree / ".code-intel")
    git_dir = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=worktree, capture_output=True, text=True, check=True).stdout
    monkeypatch.setenv("GIT_DIR", git_dir.strip())  # as git sets it for a hook there
    assert str(other) in _refused(worktree, "callers", "total")
    monkeypatch.delenv("GIT_DIR")
    _type(shop, "build", "--incremental")
    assert "routes.py" in _type(shop / "shop", "callers", "total")


@pytest.mark.parametrize("how", ["moved", "another commit since", "a shallow clone"])
def test_the_same_project_at_another_path_is_answered(shop, tmp_path, how) -> None:
    _type(shop, "build")
    there = tmp_path / "there"
    if how == "moved":
        shop.rename(there)
    else:
        depth = ["--depth", "1"] if how == "a shallow clone" else []
        subprocess.run(["git", "clone", "-q", *depth, f"file://{shop}", str(there)], check=True)
        (shop / "shop" / "late.py").write_text("LATE = 1\n")  # the clone does not hold the commit the graph is built at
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


def test_a_text_that_can_be_no_file_stays_as_it_is(tmp_path) -> None:
    """Too long for a name, or with a character that none can have."""
    for word in ("a/" * 3000 + "b", "x\0y/z", "q" * 5000 + ".py"):
        assert _from_here(tmp_path, tmp_path, word, True) == word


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
    assert {value for _, value in as_typed} == {word} and {"review", "review-context", "plan", "diff-impact", "where"} <= {
        name for name, _ in as_typed
    }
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
        for word in ("api", "./cart.py"):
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


def test_a_build_of_a_folder_is_one_of_the_repository_and_says_so(shop, tmp_path) -> None:
    code, _, errors = _said(shop, "build", "--repo", "shop/api")
    said = f"{shop / 'shop' / 'api'} is a folder of the repository {shop}: all of it is built"
    assert code == 0 and said in errors, errors
    assert "routes.py" in _type(shop, "callers", "total")
    assert "is not a git repository" in _refused(tmp_path, "build")


def test_dead_code_is_asked_for_a_folder_as_one_types_it_and_a_mistyped_one_is_told(shop) -> None:
    _type(shop, "build")
    below = shop / "shop" / "api"
    for here, path in (
        (shop, "."),
        (shop, "./shop"),
        (shop, "shop/"),
        (shop, "shop/cart.py"),
        (below, "."),
        (below, ".."),
        (below, "../cart.py"),
    ):
        assert "confirmed" in _type(here, "dead", path), (here, path)
    code, said, errors = _said(shop, "dead", "shop/crat.py")
    assert code == 1 and "did you mean shop/cart.py?" in errors and "confirmed" not in said
