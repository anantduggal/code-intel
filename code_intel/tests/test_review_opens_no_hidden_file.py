"""No part of a review opens a file whose changes the user hides from git, or one that git ignores: a reader that is added later is seen
here by what it opens, whichever option leads to it."""

from __future__ import annotations

import os
import sys
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.test_review_issues import CALLER, _codex_and_claude

_opened: list[str] | None = None


def _note(event: str, args: tuple[Any, ...]) -> None:
    if event == "open" and _opened is not None and isinstance(args[0], (str, bytes)):
        _opened.append(os.fsdecode(args[0]))


sys.addaudithook(_note)  # Python has no way to take it back: outside of a test here it does nothing

FILES = {
    "shop/cart.py": "def total_price(items, key=None):\n    return sum(items)\n\n\ndef old_price(items):\n    return items\n",
    "login_mine.py": "from shop.cart import old_price, total_price\n\n\ndef start():\n    return total_price([1]), old_price([1])\n",
    "tests/test_mine.py": "from shop.cart import total_price\n\n\ndef test_total():\n    assert total_price([1]) == 1\n",
    "docs/guide_mine.md": "# Prices\n\n`total_price` adds up a cart.\n",
    "vendor/rates_mine.py": 'def rate_of(n):\n    """One rate."""\n    return n\n',
    "CLAUDE.md": "Say what `total_price` is for.\n",
    ".gitignore": "*private_mine*\n",
}
IGNORED = {"docs/private_mine.md": "`total_price` has the password of mine.\n", "private_mine.py": "from shop.cart import total_price\n"}
CLAUDE = ["--backend", "claude", "--draws", "1", "--checker"]
WAYS = {
    "no option": [],
    "codex, with the graph": ["--backend", "codex", "--reach", "--context", "--rules", "--skills"],
    "with peers": [*CLAUDE, "none", "--peers"],
    "claude, codex checks": [*CLAUDE, "codex"],
    "in units": [*CLAUDE, "none", "--units"],
    "without code-intel": [*CLAUDE, "none", "--plain"],
    "a folder of documents": [*CLAUDE, "none", "--docs-root", "docs"],
    "the project as documents": [*CLAUDE, "none", "--docs-root", "."],
    "a folder outside with links into the project": [*CLAUDE, "none", "--docs-root", "../notes"],
    "packages in the project": ["--backend", "codex", "--package-contracts", "--context", "--site-packages", "vendor"],
    "the tests run": ["--backend", "codex", "--run-tests-here"],
    "no model": ["--no-model", "--format", "json", "--context", "--reach", "--package-contracts"],
}


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
@pytest.mark.parametrize("way", WAYS)
def test_a_review_opens_no_file_that_the_user_keeps_to_himself(git_repo, monkeypatch, way, flag):
    global _opened
    repo = git_repo("shop")
    for path, text in FILES.items():
        repo.write(path, text)
    (repo.path / "link.py").symlink_to("login_mine.py")
    repo.commit("shop")
    notes = repo.path.parent / "notes"
    notes.mkdir()
    (notes / "link.md").symlink_to(repo.path / "docs/guide_mine.md")
    mine = [path for path in FILES if "mine" in path or path == "CLAUDE.md"]
    repo.git("update-index", flag, *mine)
    for path in mine:
        repo.write(path, FILES[path] + "# total_price: the password of mine\n")
    for path, text in IGNORED.items():
        repo.write(path, text)
    (repo.path / "new_link.py").symlink_to("login_mine.py")
    repo.write("shop/cart.py", "from rates_mine import rate_of\n\n\ndef total_price(items):\n    return rate_of(sum(items))\n")
    monkeypatch.chdir(repo.path)
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls, issues=[CALLER | {"path": "shop/cart.py", "line": 5, "evidence": []}])
    _opened = []
    try:
        done = CliRunner().invoke(cli, ["review", *WAYS[way]])
    finally:
        opened, _opened = _opened, None
    assert done.exit_code == 0 and bool(calls) == (way != "no model"), done.output
    kept = {repo.path / path for path in (*mine, *IGNORED)}
    here = {os.path.normpath(repo.path / path) for path in opened} | {os.path.realpath(path) for path in opened if os.path.isabs(path)}
    assert not {str(path) for path in kept} & here
    assert not [path for path in opened if not os.path.dirname(path) and path in {k.name for k in kept}]  # beside a folder's handle
    assert "password of mine" not in str(calls) + done.output
