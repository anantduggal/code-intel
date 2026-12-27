"""A change that the user hides from git (``git update-index --skip-worktree`` or ``--assume-unchanged``: a password of this machine in a
settings file) stays on this machine, and so does a file that git ignores. The command runs with every option that it has, read from the
command itself: one that is added later fails here until it is said what it takes. Neither a model nor the report gets a word of such a
file. The same project with nothing hidden is the control, option by option: there the words must be found, else the option was not tried."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.review_fixture import git
from code_intel.tests.test_review_issues import CALLER, _codex_and_claude

CALL = "from shop.cart import order_total\n\n\ndef start():\n    return order_total([1], '{}')\n"
TEST = "from shop.cart import order_total\n\n\ndef test_order_total():\n    assert order_total([1]) == 1{}\n"
RATES = 'def rate_of(n):\n    """{}"""\n    return n\n'
FILES = {
    "shop/cart.py": "def order_total(items, key=None):\n    return sum(items)\n",
    "settings.py": CALL.format("as git has it"),
    "tests/test_cart.py": TEST.format(""),
    "docs/totals.md": "# Totals\n\n`order_total` adds up a cart.\n",
    "vendor/rates.py": RATES.format("One rate."),
    ".gitignore": "docs/private.md\n",
}
#: What the user has in some of them: in a call of the changed function, in a function that is there alone, in a test, in the docs, in a package.
MINE = {
    "settings.py": CALL.format("MINE-CALL") + "\n\ndef only_here():\n    return order_total([2], 'MINE-FUNCTION')\n",
    "tests/test_cart.py": TEST.format(", 'MINE-TEST'"),
    "docs/totals.md": FILES["docs/totals.md"] + "\nThe password of `order_total` is MINE-DOC.\n",
    "vendor/rates.py": RATES.format("The password is MINE-VENDOR."),
}
EDIT = "from rates import rate_of\n\n\ndef order_total(items):\n    return rate_of(sum(items)) + 1\n"
IGNORED = "`order_total` has the password IGNORED.\n"
OUTSIDE = {
    "docs/more.md": "`order_total` is told OUTSIDE.\n",
    "rates.py": RATES.format("Told OUTSIDE."),
    "text.md": "Takes one value less.\n",
}
OUTSIDE |= {
    "prompt.md": "{diff}\n{evidence}\n",
    "found.json": json.dumps([{"path": "settings.py", "line": 5, "title": "It breaks", "body": "two values"}]),
}

#: What an option that takes a value is given. A path: inside the project and outside of it.
VALUES = {
    "--base": ["HEAD"],
    "--repo": ["{repo}/shop"],
    "--format": ["json", "markdown"],
    "--min-severity": ["info"],
    "--max-findings": ["3"],
    "--fail-on": ["minor"],
    "--backend": ["auto", "claude", "claude-agent", "codex"],
    "--model": ["claude-opus-5-5"],
    "--max-issues": ["3"],
    "--prompt-file": ["{outside}/prompt.md"],
    "--draws": ["2"],
    "--checker": ["codex"],
    "--reach-tokens": ["50000"],
    "--reach-order": ["facts"],
    "--reach-sections": ["history,cochange,tests"],
    "--verify": ["{outside}/found.json"],
    "--test-python": [sys.executable],
    "--test-env": ["SHOP_SIZE"],
    "--description": ["{outside}/text.md"],
    "--docs-root": ["{repo}/docs", "{repo}", "{outside}/docs"],
    "--time-budget": ["900"],
    "--rules-off": ["broken-call"],
    "--speed": ["fast"],
    "--site-packages": ["{repo}/vendor", "{outside}"],
    "--out": ["{outside}/report.txt"],
}
#: What makes an option do something.
REACH, HERE, UNITS = ["--reach"], ["--run-tests-here"], ["--units"]
BESIDE = {"--reach-tokens": REACH, "--reach-order": REACH, "--reach-sections": REACH, "--test-python": HERE, "--test-env": HERE}
BESIDE |= {"--no-graph-context": UNITS, "--units-only": UNITS, "--dump-units": UNITS, "--rules-off": ["--rules"]}
BESIDE |= {"--site-packages": ["--package-contracts", "--reach", "--reach-sections", "contracts"]}
#: What shows that an option read the files it is for, hidden or not: words of git's version of them.
READ = {"--docs-context": "adds up a cart", "--docs-root": "adds up a cart", "--site-packages": "doc: One rate."}
#: What the control must show, where the call of the changed function is not the point.
SHOWN = {
    "--no-model": None,
    "--docs-context": "MINE-DOC",
    "--docs-root": "MINE-DOC",
    "--site-packages": "MINE-VENDOR",
    "--no-graph-context": None,
    "--dump-units": None,
}
#: Options that are not tried, and why.
NOT_TRIED = dict.fromkeys(("--llm", "--llm-model", "--llm-findings", "--llm-draws"), "it asks the API, for which a test has no key")
NOT_TRIED |= {"--test-image": "it needs a container", "--cache": "every run here uses it"}
NOT_TRIED |= {"--pr": "it asks GitHub, and reviews commits alone, no file as it stands here"}
OPTIONS = [p for p in cli.commands["review"].params if isinstance(p, click.Option) and p.opts[0] not in NOT_TRIED]


@pytest.fixture(scope="module")
def projects(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """The project with the changes hidden, by either flag, and with nothing hidden; and a folder outside of them."""
    top = tmp_path_factory.mktemp("hidden")
    made = {"outside": top / "outside"}
    _write(made["outside"], OUTSIDE)
    for name, flag in (("skip", "--skip-worktree"), ("assume", "--assume-unchanged"), ("control", None)):
        repo = made[name] = top / name / "project"
        _write(repo, FILES)
        for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "shop"], *([["update-index", flag, *MINE]] if flag else [])):
            git(repo, *args)
        _write(repo, MINE | {"shop/cart.py": EDIT, "docs/private.md": IGNORED})
    return made


def _write(folder: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text)


def _said(projects: dict[str, Path], which: str, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> tuple[int, int, str]:
    """The exit code, how often a model was asked, and all that left the program: question, folder and settings of each call, the report."""
    calls: list[dict[str, Any]] = []
    report = projects["outside"] / "report.txt"
    report.unlink(missing_ok=True)
    args = [a.format(repo=projects[which], outside=projects["outside"]) for a in args]
    with monkeypatch.context() as m:
        m.setenv("SHOP_SIZE", "1")
        _codex_and_claude(m, calls, issues=[CALLER | {"path": "shop/cart.py", "line": 5, "evidence": []}])
        done = CliRunner().invoke(cli, ["review", *([] if "--repo" in args else ["--repo", str(projects[which])]), *args])
    out = json.dumps(calls, default=str) + done.output + (report.read_text() if report.exists() else "")
    assert done.exit_code in (0, 1), (args, done.output[-600:], done.exception)
    assert "IGNORED" not in out.replace("IGNORED = ", ""), args
    return done.exit_code, len(calls), out


@pytest.mark.parametrize("option", OPTIONS, ids=lambda p: p.opts[0])
def test_no_option_sends_what_the_user_hides(projects, monkeypatch, option):
    name = option.opts[0]
    assert option.is_flag or name in VALUES, f"say in VALUES what {name} takes: a path once inside the project and once outside"
    reader = (
        []
        if name in ("--backend", "--no-model")
        else ["--backend", "codex" if name in ("--graph-tools", "--quick", "--speed", "--refresh-review") else "claude"]
    )
    alone = (
        []
        if name in ("--checker", "--no-model", "--backend", "--graph-tools")
        else ["--checker", "codex" if name == "--verify" else "none"]
    )
    for value in [[]] if option.is_flag else [[v] for v in VALUES[name]]:
        args = [*reader, *alone, *BESIDE.get(name, []), name, *value]
        out = _said(projects, "skip", monkeypatch, args)[2]
        assert not re.findall(r"MINE-\w+", out), args
        outside = bool(value) and value[0].startswith("{outside}")
        assert name not in READ or ("OUTSIDE" if outside else READ[name]) in out, f"{args} read nothing: this tries nothing"
        control = _said(projects, "control", monkeypatch, args)[2]
        want = "OUTSIDE" if outside and name in READ else SHOWN.get(name, "MINE-CALL")
        assert want is None or want in control, f"{args} was not tried: the control does not show {want}"


@pytest.mark.parametrize("args", [["--backend", "claude"], ["--quick"], ["--plain"], ["--no-model"]], ids=" ".join)
def test_refresh_review_is_accepted_without_the_graph_agent(projects, monkeypatch, args):
    normal = _said(projects, "skip", monkeypatch, [*args, "--checker", "none"])
    refreshed = _said(projects, "skip", monkeypatch, [*args, "--checker", "none", "--refresh-review"])
    assert refreshed[:2] == normal[:2]


@pytest.mark.parametrize(
    "args", [[], ["--backend", "codex"], ["--backend", "codex", "--checker", "claude"], ["--plain"], ["HEAD"]], ids=" ".join
)
def test_no_way_of_asking_sends_what_the_user_hides(projects, monkeypatch, args):
    for which in ("skip", "assume"):
        _, asked, out = _said(projects, which, monkeypatch, args)
        assert asked and not re.findall(r"MINE-\w+", out)
        assert "as git has it" in out  # git's version of the file calls the function, and that is said
    assert {"MINE-CALL", "MINE-FUNCTION", "MINE-TEST"} <= set(re.findall(r"MINE-\w+", _said(projects, "control", monkeypatch, args)[2]))
