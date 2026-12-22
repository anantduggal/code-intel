"""A project between ``git init`` and its first commit: the build's own message sends a new user there, with
``git init && git add -A``. git has files then but no HEAD, so what asks for a commit has to say that there is none."""

from __future__ import annotations

import json
import subprocess

import pytest
from click.testing import CliRunner, Result

from code_intel.cli import cli
from code_intel.gitref import BadRef
from code_intel.mcp.tools.detect_changes import _get_changed_files
from code_intel.tests.conftest import GitRepo
from pipeline.fingerprint import _git_rev_parse
from pipeline.git_head import no_commit_yet

NO_COMMIT = "the current branch has no commit yet"


@pytest.fixture
def new(tmp_path, monkeypatch) -> GitRepo:
    repo = GitRepo(tmp_path / "new")
    repo.write(".gitignore", ".code-intel/\n")
    repo.write("a.py", "def key(x):\n    return x\n\n\ndef use():\n    return key(1)\n")
    monkeypatch.chdir(repo.path)
    return repo


def _run(*args: str) -> Result:
    res = CliRunner().invoke(cli, list(args))
    assert res.exception is None or isinstance(res.exception, SystemExit), (args, res.exception)
    return res


def _callers_of_key() -> list[str]:
    res = _run("callers", "key", "--json")
    assert res.exit_code == 0, res.output
    return [name for name in ("use", "more", "late") if f"{name}" in res.output]


def test_a_project_is_built_and_updated_before_and_after_its_first_commit(new):
    new.git("add", "-A")
    assert _run("build").exit_code == 0 and _callers_of_key() == ["use"]
    with (new.path / "a.py").open("a") as code:  # changed, and not added again
        code.write("\n\ndef more():\n    return key(2)\n")
    assert _run("build", "--incremental").exit_code == 0 and _callers_of_key() == ["use", "more"]
    new.commit("first")
    new.write("b.py", "from a import key\n\n\ndef late():\n    return key(3)\n")
    new.git("add", "-A")
    assert _run("build", "--incremental").exit_code == 0 and _callers_of_key() == ["use", "more", "late"]


def test_status_knows_a_graph_that_no_commit_belongs_to(new):
    """It said that there is no graph, and to build one."""
    new.git("add", "-A")
    assert _run("build").exit_code == 0
    before = _run("status")
    assert before.exit_code == 0 and "none in" not in before.output and NO_COMMIT in before.output
    new.commit("first")
    after = _run("status")
    assert after.exit_code == 0 and "built before the first commit" in after.output and NO_COMMIT not in after.output
    assert _run("build", "--incremental").exit_code == 0 and "up to date" in _run("status").output


@pytest.mark.parametrize(
    "command",
    ["review --no-model", "review-context", "tests-for --diff HEAD", "changes", "diff-impact", "why key", "pr", "prepush"],
)
def test_what_needs_a_commit_says_that_there_is_none(new, command):
    new.git("add", "-A")
    assert _run("build").exit_code == 0
    res = _run(*command.split())
    assert NO_COMMIT in res.output and "fatal:" not in res.output, res.output


def test_a_wrong_name_is_still_a_wrong_name_once_there_is_a_commit(new):
    new.commit("first")
    assert _run("build").exit_code == 0
    res = _run("review", "--no-model", "no-such-branch")
    assert res.exit_code == 2 and "unknown git ref: 'no-such-branch'" in res.output and NO_COMMIT not in res.output


def test_a_project_with_nothing_added_is_told_to_add_its_files(new):
    """It got an empty graph: only files that git tracks are read."""
    res = _run("build")
    assert res.exit_code == 1 and "tracks no file" in res.output and "git add -A" in res.output
    assert "unknown language(s) cobol" in _run("build", "--no-language", "cobol").output
    assert not (new.path / ".code-intel").exists()  # `git add -A` would take it in


@pytest.mark.parametrize("committed", [False, True])
def test_docs_describe_a_folder_that_no_commit_has_touched(new, committed):
    """A new folder, added and not committed, ended `docs`, in a project with commits too."""
    if committed:
        new.commit("first")
    for n in range(3):
        new.write(f"fresh/n{n}.py", f"def n{n}():\n    return {n}\n\n\ndef m{n}():\n    return n{n}()\n")
    new.git("add", "-A")
    assert _run("build").exit_code == 0
    res = _run("docs", "--out", str(new.path.parent / "pages"))
    assert res.exit_code == 0, res.output
    assert any("fresh" in page.read_text() for page in (new.path.parent / "pages").rglob("*.md"))


def test_status_as_json_says_it_too(new):
    new.git("add", "-A")
    assert _run("build").exit_code == 0
    state = json.loads(_run("status", "--json").output)
    assert state["built"] is True and state["graph_sha"] == state["head"] == "" and state["commits_behind"] is None


def test_a_frontend_without_a_commit_is_read_again_when_it_changes(new):
    """The stored id of a tree without a commit is empty, and read as "no frontend" its changes were left out."""
    new.commit("first")
    frontend = GitRepo(new.path.parent / "web")
    code = "export function far() { return 1 }\nexport function near() { return far() }\n"
    frontend.write("src/x.ts", code)
    frontend.git("add", "-A")
    assert _run("build", "--frontend", "../web").exit_code == 0
    frontend.write("src/x.ts", code + "export function late() { return far() }\n")
    assert _run("build", "--incremental", "--frontend", "../web").exit_code == 0
    callers = _run("callers", "far").output
    assert "near" in callers and "late" in callers


def test_a_new_branch_without_a_commit_is_updated(new):
    """`git checkout --orphan`: the graph has a commit, and HEAD has none."""
    new.commit("first")
    assert _run("build").exit_code == 0
    new.git("checkout", "-q", "--orphan", "fresh")
    with (new.path / "a.py").open("a") as code:
        code.write("\n\ndef more():\n    return key(2)\n")
    note = _run("callers", "key").output
    assert "Note: the graph is built at" in note and "HEAD names no commit" in note
    assert _run("build", "--incremental").exit_code == 0 and _callers_of_key() == ["use", "more"]


def test_answers_say_that_the_graph_is_from_before_the_first_commit(new):
    new.git("add", "-A")
    assert _run("build").exit_code == 0
    assert "Note:" not in _run("callers", "key").output
    new.commit("first")
    assert "built before the first commit" in _run("callers", "key").output
    assert _run("build", "--incremental").exit_code == 0
    assert "Note:" not in _run("callers", "key").output


def test_the_tool_for_agents_does_not_answer_that_nothing_changed(new):
    """git's failure on a missing HEAD was read as an empty list of changed files."""
    new.git("add", "-A")
    with pytest.raises(BadRef, match=NO_COMMIT):
        _get_changed_files(str(new.path), None)


def test_a_report_on_a_branch_says_that_the_graph_is_from_before_the_first_commit(new):
    """An empty id was read as "not known", so the report came from the older graph without a word."""
    new.git("add", "-A")
    assert _run("build").exit_code == 0
    new.commit("first")
    new.git("checkout", "-q", "-b", "work")
    new.write("a.py", "def key(x):\n    return x + 1\n\n\ndef use():\n    return key(1)\n")
    new.commit("second")
    report = _run("pr")
    assert report.exit_code == 0 and "Warning: the graph was built before the first commit" in report.output
    assert "graph from before the first commit" in report.output  # the footer, which is all that a comment shows
    for command in (["plan", "key returns the wrong value"], ["pack", "key"], ["prepush"]):
        assert "built before the first commit" in _run(*command).output, command
    assert "Graph revision differs from HEAD" in _run("plan", "key returns the wrong value").output
    assert _run("build", "--incremental").exit_code == 0
    assert "first commit" not in _run("pr").output


@pytest.mark.parametrize("damage", ["", "garbage\n"], ids=["empty", "garbage"])
@pytest.mark.parametrize("packed", [False, True], ids=["loose", "packed"])
def test_a_damaged_branch_is_an_error_and_not_a_project_without_a_commit(new, damage, packed):
    """git answers for HEAD as it does before the first commit, so the file of the branch has to tell."""
    new.commit("first")
    assert _run("build").exit_code == 0
    if packed:
        new.git("pack-refs", "--all")
    (new.path / ".git/refs/heads/main").write_text(damage)
    assert not no_commit_yet(new.path)
    for command in (["build"], ["build", "--incremental"]):
        res = _run(*command)
        assert res.exit_code == 1 and "refs/heads/main" in res.output and "broken" in res.output, res.output
    assert NO_COMMIT not in _run("status").output and NO_COMMIT not in _run("review", "--no-model").output


@pytest.mark.parametrize("state", ["packed", "detached", "worktree"])
def test_a_commit_is_found_wherever_git_keeps_it(new, state):
    sha = new.commit("first")
    path = new.path
    if state == "packed":
        new.git("pack-refs", "--all")
        assert not (path / ".git/refs/heads/main").exists()
    elif state == "detached":
        new.git("checkout", "-q", "--detach")
    else:
        path = path.parent / "tree"
        new.git("worktree", "add", "-q", "-b", "side", str(path))
    assert _git_rev_parse(path) == sha and not no_commit_yet(path)


@pytest.mark.parametrize("state", ["orphan", "worktree", "a folder of its name"])
def test_a_branch_that_git_knows_nothing_of_has_no_commit(new, state):
    new.commit("first")
    path = new.path
    if state == "worktree":
        path = path.parent / "tree"
        new.git("worktree", "add", "-q", "--detach", str(path))
        subprocess.run(["git", "checkout", "-q", "--orphan", "fresh"], cwd=path, check=True)
    elif state == "orphan":
        new.git("checkout", "-q", "--orphan", "fresh")
    else:  # refs/heads/topic is a folder while topic/one is a branch
        new.git("branch", "topic/one")
        new.git("symbolic-ref", "HEAD", "refs/heads/topic")
    assert _git_rev_parse(path) == "" and no_commit_yet(path)


def test_a_damaged_branch_in_a_worktree_is_found(new):
    new.commit("first")
    path = new.path.parent / "tree"
    new.git("worktree", "add", "-q", "-b", "side", str(path))
    (new.path / ".git/refs/heads/side").write_text("")
    assert not no_commit_yet(path) and no_commit_yet(new.path) is False
    with pytest.raises(RuntimeError, match="refs/heads/side"):
        _git_rev_parse(path)


def test_a_frontend_with_nothing_added_is_named(new):
    """The build went on without it, and nothing said that its files are missing."""
    new.commit("first")
    GitRepo(new.path.parent / "web").write("src/x.ts", "export function far() { return 1 }\n")
    res = _run("build", "--frontend", "../web")
    assert res.exit_code == 1 and "tracks no file" in res.output and "web" in res.output
    assert not (new.path / ".code-intel/CURRENT").exists()


@pytest.mark.parametrize("bare", ["one", "two"])
def test_a_listed_repository_with_nothing_added_is_named(tmp_path, monkeypatch, bare):
    for name in ("one", "two"):
        repo = GitRepo(tmp_path / name)
        repo.write(f"{name}.py", f"def {name}():\n    return 1\n")
        if name != bare:
            repo.git("add", "-A")
    (tmp_path / ".code-intel.toml").write_text('[[repos]]\nname = "one"\npath = "one"\n\n[[repos]]\nname = "two"\npath = "two"\n')
    monkeypatch.chdir(tmp_path)
    res = _run("build")
    assert res.exit_code == 1 and "tracks no file" in res.output and str(tmp_path / bare) in res.output


def test_a_wrong_name_is_not_blamed_on_the_missing_commit(new):
    """Beside a branch with commits, an orphan branch has none; `--head` names neither."""
    new.commit("first")
    assert _run("build").exit_code == 0
    new.git("checkout", "-q", "--orphan", "fresh")
    for command in (
        "pr --base main --head no-HEAD-x",
        "diff-impact HEADx",
        "review --no-model nosuch..main",
        "tests-for --diff nosuch..main",
        "changes --since nosuch",
    ):
        wrong = _run(*command.split()).output
        assert command.split()[-1].removesuffix("..main") in wrong and NO_COMMIT not in wrong, (command, wrong)
    assert NO_COMMIT in _run("review", "--no-model", "HEAD~1").output
    for command in ("prepush", "pr", "diff-impact", "diff-impact HEAD~1", "diff-impact main..HEAD", "diff-impact main...HEAD"):
        assert NO_COMMIT in _run(*command.split()).output, command
    both = _run("diff-impact", "nosuch..HEAD").output
    assert "nosuch" in both and NO_COMMIT in both
    (new.path / ".git/refs/heads/other").write_text("")  # git warns first, and says what is wrong after it
    both = _run("diff-impact", "other..HEAD").output
    assert "bad revision 'other..HEAD'" in both and NO_COMMIT in both
    for name in ("HEAD.x", "v1.HEAD"):
        wrong = _run("diff-impact", name).output
        assert name in wrong and NO_COMMIT not in wrong


def test_a_listed_repository_with_a_damaged_branch_is_still_read(tmp_path, monkeypatch):
    """git lists its files all the same, and the graph does not hold the commit of an entry after the first."""
    for name in ("one", "two"):
        repo = GitRepo(tmp_path / name)
        repo.write(f"{name}.py", f"def {name}():\n    return 1\n\n\ndef use_{name}():\n    return {name}()\n")
        repo.commit("first")
    (tmp_path / "two/.git/refs/heads/main").write_text("")
    (tmp_path / ".code-intel.toml").write_text('[[repos]]\nname = "one"\npath = "one"\n\n[[repos]]\nname = "two"\npath = "two"\n')
    monkeypatch.chdir(tmp_path)
    assert _run("build").exit_code == 0
    assert "use_two" in _run("callers", "two").output
