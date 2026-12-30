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
from code_intel.review import around
from code_intel.tests.review_fixture import git
from code_intel.tests.test_review_around import PLAYED, _plays_codex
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

SEES = around.Around.sees  # as it is: the tests go without the agent by themselves (code_intel/tests/conftest.py)
#: A small model of the user's, which writes down what it is given. It is asked by the agent with the graph alone, so that one is played, too, with all that it hears: it takes each piece of the
#: author's words for a rule, and finds what the call of the changed function in the settings does.
OUTSIDE["decider.py"] = """import json, sys
for line in sys.stdin:
    open(sys.argv[1], "a").write(line)
    row = json.loads(line)
    said = {name: {one: 1 / len(asked["criteria"]) for one in asked["criteria"]} for name, asked in row["questions"].items()}
    print(json.dumps({"id": row["id"], "p": said, "seconds": 1}))
"""
AGENT = PLAYED.replace('"symbol": "total"', '"symbol": "order_total"').replace("shop/api.py", "settings.py")
AGENT = AGENT.replace('"5 |     return total(items) + 1"', '"settings.py"')
AGENT = AGENT.replace(
    "\nif given:",
    """
import re
heard = open(HEARD, "a")
heard.write(question)
if not given:
    pieces = re.findall(r"^\\[(\\d+)\\] (?:\\(\\S+:\\d+\\) )?(.+)$", question, re.M)
    rule = {"kind": "knows", "seen": ["It is so.", "So it is."], "border": "It is not.", "names_harm": True}
    rules = {"rules": [rule | {"from": int(n), "done": text, "quote": text} for n, text in pieces], "looked_at": [int(n) for n, _ in pieces]}
    open(out, "w").write(json.dumps(rules if pieces else {"answers": dict.fromkeys(re.findall(r"^## (q\\d+)$", question, re.M), "yes")}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1}}))
    sys.exit()
else:""",
)
AGENT = AGENT.replace(
    'return json.loads(tools.stdout.readline())["result"] if number else None',
    """answer = tools.stdout.readline() if number else "{}"
        heard.write(answer)
        return json.loads(answer).get("result")""",
)

#: What an option that takes a value is given. A path: inside the project and outside of it.
VALUES = {
    "--base": ["HEAD"],
    "--decider": [f"{sys.executable} -I {{outside}}/decider.py {{outside}}/rows.jsonl"],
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
BESIDE["--decider"] = ["--description", "{outside}/text.md"]
#: What shows that an option read the files it is for, hidden or not: words of git's version of them.
READ = {"--docs-context": "adds up a cart", "--docs-root": "adds up a cart", "--site-packages": "doc: One rate."}
#: What the control must show, where the call of the changed function is not the point.
SHOWN = {
    "--no-model": None,
    "--docs-context": "MINE-DOC",
    "--docs-root": "MINE-DOC",
    "--site-packages": "MINE-VENDOR",
    "--decider": "MINE-DOC",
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
    """The exit code, how often a model was asked, and all that left the program: question, folder and settings of each call, the report; and what the agent and a decider got."""
    calls: list[dict[str, Any]] = []
    written = report, heard, rows = [projects["outside"] / name for name in ("report.txt", "heard.txt", "rows.jsonl")]
    for path in written:
        path.unlink(missing_ok=True)
    args = [a.format(repo=projects[which], outside=projects["outside"]) for a in args]
    with monkeypatch.context() as m:
        m.setenv("SHOP_SIZE", "1")
        if "--decider" in args:
            m.setattr(around.Around, "sees", SEES)
            _plays_codex(AGENT.replace("HEARD", repr(str(heard))), m, projects[which].parent)
        else:
            _codex_and_claude(m, calls, issues=[CALLER | {"path": "shop/cart.py", "line": 5, "evidence": []}])
        done = CliRunner().invoke(cli, ["review", *([] if "--repo" in args else ["--repo", str(projects[which])]), *args])
    assert ("--decider" in args) == rows.exists() == heard.exists(), f"the decider was not asked: {done.output[-600:]}"
    out = json.dumps(calls, default=str) + done.output + "".join(path.read_text() for path in written if path.exists())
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
        else ["--backend", "codex" if name in ("--graph-tools", "--quick", "--speed", "--refresh-review", "--decider") else "claude"]
    )
    alone = (
        []
        if name in ("--checker", "--no-model", "--backend", "--graph-tools", "--decider")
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
        if name == "--decider":  # the agent hears it as well: here it is what the user's program was given
            control = (projects["outside"] / "rows.jsonl").read_text()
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
