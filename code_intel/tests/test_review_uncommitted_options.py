"""A review of changes that are not committed yet, with each option that reads them in its own way: git never gets our word for the
working tree, and what the model reads is the code as it stands."""

from __future__ import annotations

import json
import subprocess

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review.snapshot import WORKTREE

OLD = "import shoplib\n\n\ndef price(items):\n    return sum(items)\n\n\ndef total(items):\n    return price(items)\n"
NEW = OLD.replace("sum(items)", "shoplib.charge(sum(items))").replace("    return price(items)", "    return price(items) * 2")
ISSUE = {
    "path": "shop/cart.py",
    "line": 5,
    "symbol": "price",
    "what": "price() charges the card.",
    "confidence": 9,
    "evidence": [],
    "fix": "",
}
CHECK = json.dumps({"wrong_at_this_commit": "no", "proof": "", "at_base": "no", "verdicts": [{"id": 1, "real": "yes", "proof": ""}]})


@pytest.fixture
def shop(git_repo, monkeypatch, tmp_path):
    """An open edit, a new file and a deleted one; an installed package; every call of git, and every question to a model."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", OLD)
    repo.write("shop/gone.py", "def gone():\n    return 1\n")
    repo.write("shop/api.py", "from shop.cart import price\n\n\ndef quote(x):\n    return price(x)\n")
    repo.commit("shop")
    repo.write("shop/cart.py", NEW)
    repo.write("shop/fresh.py", "from shop.cart import price\n\n\ndef fresh(items):\n    return price(items)\n")
    (repo.path / "shop/gone.py").unlink()
    (tmp_path / "site/shoplib").mkdir(parents=True)
    (tmp_path / "site/shoplib/__init__.py").write_text('def charge(amount):\n    """Charge a card."""\n    return amount\n')
    repo.to_git, repo.asked = [], []

    class Popen(subprocess.Popen):
        def __init__(self, args, *more, **kw):
            repo.to_git.extend([str(a) for a in args] if isinstance(args, (list, tuple)) else [str(args)])
            super().__init__(args, *more, **kw)

        def communicate(self, input=None, timeout=None):
            repo.to_git.append(input.decode() if isinstance(input, bytes) else input or "")
            return super().communicate(input, timeout)

    def model(prompt: str, _model: str) -> str:
        repo.asked.append(prompt)
        if "You check one finding" in prompt or "### candidate " in prompt:
            return CHECK
        return json.dumps({"verdict": "bug", "walk": [], "issues": [ISSUE] if "price" in prompt else []})

    monkeypatch.setattr(subprocess, "Popen", Popen)
    monkeypatch.setattr("code_intel.review.backend.pick", lambda _name: ("claude", model))
    monkeypatch.setattr("code_intel.review.backend.checker", lambda _name: ("fake", model, "checker-x"))
    monkeypatch.setattr("code_intel.review.backend.shutil.which", lambda name: f"/bin/{name}" if name == "claude" else None)
    repo.site = str(tmp_path / "site")
    return repo


def _review(shop, *how: str):
    res = CliRunner().invoke(cli, ["review", "--repo", str(shop.path), "--no-cache", *how])
    assert res.exit_code == 0, (res.output, res.exception)
    assert "git" in shop.to_git and not [said for said in shop.to_git if WORKTREE in said]
    return res.stdout


CLAUDE = ["--backend", "claude", "--draws", "1"]
ALONE = ["--units", "--units-only", "--no-graph-context"]
WAYS = {
    "checks alone": ["--no-model"],
    "the graph": [*CLAUDE, "--checker", "none"],
    "the graph and a check": [*CLAUDE, "--checker", "auto"],
    "the graph and packages": [*CLAUDE, "--checker", "none", "--package-contracts", "--site-packages", "{site}"],
    "the rules": [*CLAUDE, "--checker", "none", "--rules"],
    "units": [*CLAUDE, "--checker", "auto", "--units"],
    "units alone": [*CLAUDE, "--checker", "auto", *ALONE],
    "units alone and packages": [*CLAUDE, "--checker", "auto", *ALONE, "--package-contracts", "--site-packages", "{site}"],
    "plain": [*CLAUDE, "--checker", "none", "--plain"],
    "plain and packages": [*CLAUDE, "--checker", "none", "--plain", "--package-contracts", "--site-packages", "{site}"],
}


@pytest.mark.parametrize("way", WAYS)
def test_git_never_gets_our_word_for_the_working_tree(shop, way):
    _review(shop, *(shop.site if arg == "{site}" else arg for arg in WAYS[way]))
    assert way == "checks alone" or any("shoplib.charge(sum(items))" in prompt for prompt in shop.asked)


def test_units_without_the_graph_are_cut_from_the_files_as_they_stand(shop):
    found = json.loads(_review(shop, "--units", "--no-graph-context", "--dump-units", "--package-contracts", "--site-packages", shop.site))
    units = {(u["path"], u["qual"] or u["id"].split(":")[1]): u for u in found["units"]}
    assert {("shop/cart.py", "price"), ("shop/cart.py", "total"), ("shop/fresh.py", "fresh"), ("shop/gone.py", "gone")} <= units.keys()
    assert units["shop/cart.py", "price"]["span"] == [4, 5]
    assert "def charge(amount)" in units["shop/cart.py", "price"]["contracts"]


def test_the_check_of_a_finding_without_the_graph_sees_the_code_as_it_stands(shop):
    _review(shop, *CLAUDE, "--checker", "auto", *ALONE)
    [check] = [prompt for prompt in shop.asked if "You check one finding" in prompt]
    around = check.split("The code around it")[1].split("The whole body")[0]
    assert "    5      return shoplib.charge(sum(items))" in around and "    9      return price(items) * 2" in around


def test_the_plain_control_finds_the_callers_in_the_files_as_they_stand(shop):
    shop.write("shop/api.py", "# one line more\n" + (shop.path / "shop/api.py").read_text())
    _review(shop, *CLAUDE, "--checker", "none", "--plain")
    diff, _, outside = shop.asked[0].partition("CODE OUTSIDE THE DIFF")
    assert "+++ b/shop/fresh.py" in diff and "+    return price(items)\n" in diff  # a new file, which no commit has
    assert "+    return price(items) * 2\n" in diff
    assert [row for row in outside.splitlines() if row.startswith("- ")] == ["- shop/api.py:6: return price(x)"]  # 5 in the last commit
