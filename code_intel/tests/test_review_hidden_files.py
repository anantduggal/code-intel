"""A change that the user hides from git (``git update-index --skip-worktree`` or ``--assume-unchanged``: a password of this machine in a
settings file) stays on this machine. The command runs with every switch that it has, so a new one is asked, too: neither a model nor the
report gets a word of such a file."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import click
import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.test_review_issues import CALLER, _codex_and_claude

CALL = "from shop.cart import total\n\n\ndef start():\n    return total([1], '{}')\n"
FILES = {
    "shop/cart.py": "def total(items, key=None):\n    return sum(items)\n",
    "settings.py": CALL.format("as git has it"),
    "tests/test_cart.py": "from shop.cart import total\n\n\ndef test_total():\n    assert total([1]) == 1\n",
    "docs/total.md": "# total\n\n`total` adds up a cart.\n",
}
#: What the user has in three of them: in a line that calls the changed function, in a function that is there alone, in a test, in the docs.
MINE = {
    "settings.py": CALL.format("MINE-CALL") + "\n\ndef only_here():\n    return total([2], 'MINE-FUNCTION')\n",
    "tests/test_cart.py": FILES["tests/test_cart.py"].replace("== 1", "== 1, 'MINE-TEST'"),
    "docs/total.md": FILES["docs/total.md"] + "\nThe password of `total` is MINE-DOC.\n",
}
WAYS = {
    "no option": [],
    "codex": ["--backend", "codex"],
    "codex, claude checks": ["--backend", "codex", "--checker", "claude"],
    "claude": ["--backend", "claude", "--checker", "none"],
    "claude, codex checks": ["--backend", "claude", "--checker", "codex"],
    "claude reads the files": ["--backend", "claude-agent"],
    "no code-intel": ["--backend", "claude", "--plain"],
    "no model": ["--no-model", "--format", "json", "--context", "--reach", "--reach-sections", "history,cochange,tests"],
}
#: --llm asks the API, for which the tests have no key; the others make no question of their own.
NOT_ASKED = {"--llm", "--no-model", "--plain", "--cache"}
SWITCHES = [p.opts[0] for p in cli.commands["review"].params if isinstance(p, click.Option) and p.is_flag and p.opts[0] not in NOT_ASKED]


def _said(repo, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> tuple[int, int, str]:
    """The exit code, how often a model was asked, and all that left the program: question, folder and settings of each call, and the report."""
    calls: list[dict[str, Any]] = []
    with monkeypatch.context() as m:
        _codex_and_claude(m, calls, issues=[CALLER | {"path": "shop/cart.py", "line": 2, "evidence": []}])
        done = CliRunner().invoke(cli, ["review", "--repo", str(repo.path), *args])
    return done.exit_code, len(calls), json.dumps(calls, default=str) + done.output


def _edited(git_repo: Callable[[str], Any], flag: str | None):
    repo = git_repo("shop")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    if flag is not None:
        repo.git("update-index", flag, *MINE)
    for path, text in MINE.items():
        repo.write(path, text)
    repo.write("shop/cart.py", "def total(items):\n    return sum(items) + 1\n")
    return repo


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_no_way_of_asking_sends_what_the_user_hides(git_repo, monkeypatch, flag):
    repo = _edited(git_repo, flag)
    for name, args in WAYS.items():
        code, asked, out = _said(repo, monkeypatch, args)
        assert (code, bool(asked)) == (0, name != "no model"), (name, out[-400:])
        assert not re.findall(r"MINE-\w+", out), name
        assert "as git has it" in out, name  # git's version of the file calls the function, and that is said


@pytest.mark.parametrize("switch", SWITCHES)
def test_no_switch_sends_what_the_user_hides(git_repo, monkeypatch, switch):
    repo, ran = _edited(git_repo, "--skip-worktree"), 0
    for args in (["--backend", "claude", "--checker", "none"], ["--backend", "codex"]):
        for more in ([], ["--units"]):  # some switches need it
            code, _, out = _said(repo, monkeypatch, [*args, switch, *more])
            assert not re.findall(r"MINE-\w+", out), (args, more)
            ran += code == 0
    assert ran, f"{switch} ran in no way: name it in NOT_ASKED with the reason, or say here what it needs"


def test_the_same_edits_are_sent_where_nothing_is_hidden(git_repo, monkeypatch):
    """Else the tests above would pass for a review that shows no caller at all."""
    repo = _edited(git_repo, None)
    for args in (WAYS["codex"], WAYS["claude"]):
        assert {"MINE-CALL", "MINE-FUNCTION", "MINE-TEST"} <= set(re.findall(r"MINE-\w+", _said(repo, monkeypatch, args)[2]))
