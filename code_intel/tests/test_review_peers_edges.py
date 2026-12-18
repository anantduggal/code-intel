"""Edge cases of the peers block: a contract claims only what its code shows, and every site it lists is the place it
names. The block is put in front of the model as fact, so a wrong row is a wrong fact."""

from __future__ import annotations

import ast
import re
from types import SimpleNamespace
from typing import Any

import pytest

from code_intel.review import peers
from code_intel.review.engine import review
from code_intel.review.model import Report
from code_intel.tests.conftest import GitRepo

FALLS = "may fall off the end: returns None"


def _contract(source: str, name: str) -> list[str]:
    lines = source.splitlines()
    start = next(n for n, text in enumerate(lines, 1) if re.match(rf"\s*def {name}\b", text))
    snap: Any = SimpleNamespace(lines=lambda _p: lines, line=lambda _p, n: lines[n - 1])
    node: Any = SimpleNamespace(name=name, file_path="m.py", start_line=start, end_line=len(lines))
    rows, _ = peers.contract(snap, node, ast.parse(source))
    return rows


@pytest.mark.parametrize(
    "ending",
    [
        "    sys.exit(1)\n",
        "    os._exit(1)\n",
        "    exit(1)\n",
        "    quit()\n",
        "    os.abort()\n",
        "    assert False, 'unreachable'\n",
        "    raise SystemExit(1)\n",
    ],
    ids=["sys.exit", "os._exit", "exit", "quit", "os.abort", "assert False", "raise SystemExit"],
)
def test_a_function_that_ends_by_leaving_the_process_or_asserting_false_does_not_fall_off_the_end(ending):
    source = "import os\nimport sys\n\n\ndef leave(code):\n    if code:\n        return code\n" + ending
    assert FALLS not in _contract(source, "leave")


@pytest.mark.parametrize(
    "source",
    [
        "def pick(xs):\n    for x in xs:\n        if x:\n            return x\n    else:\n        raise LookupError(xs)\n",
        "def wait(q):\n    while q:\n        if q.ready():\n            return q.get()\n    else:\n        return q.default()\n",
    ],
    ids=["for-else raise", "while-else return"],
)
def test_a_loop_whose_else_returns_or_raises_does_not_fall_off_the_end(source):
    name = re.search(r"def (\w+)", source)[1]  # type: ignore[index]
    assert FALLS not in _contract(source, name)


@pytest.mark.parametrize(
    "source",
    [
        "def find(xs):\n    for x in xs:\n        if x:\n            return x\n",
        "def find(xs):\n    for x in xs:\n        if x:\n            return x\n    else:\n        print(xs)\n",
        "import sys\n\n\ndef warn(code):\n    if code:\n        return code\n    sys.stderr.write('no code')\n",
    ],
    ids=["for, no else", "for-else that falls through", "a call that returns"],
)
def test_a_function_that_can_reach_its_end_still_says_so(source):
    name = re.search(r"def (\w+)", source)[1]  # type: ignore[index]
    assert FALLS in _contract(source, name)


# --- a whole change ----------------------------------------------------------------------------------------------------

BASE = {
    "shop/__init__.py": "",
    "shop/models.py": "class Video:\n    status: str = 'new'\n    title = ''\n",
    "shop/pricing.py": (
        "def price(x):\n"
        "    if x < 0:\n"
        "        raise ValueError('negative')\n"
        "    return x * 2\n"
        "\n"
        "\n"
        "def price(x):\n"  # the def a call reaches: the last one
        "    return x * 3\n"
    ),
    "shop/worker.py": (
        "from shop.models import Video\n"
        "\n"
        "\n"
        "def fill(v: Video, row):\n"
        "    v.status = 'ready'\n"
        "    v.title = row['video' '_id']\n"
        "    value = (\n"
        "        v\n"
        "        .status\n"
        "    )\n"
        "    return value\n"
    ),
    "shop/api.py": (
        "from shop.pricing import price\n"
        "\n"
        "\n"
        "def total(items, row):\n"
        "    return sum(items)\n"
        "\n"
        "\n"
        "def other(items):\n"
        "    p = price(len(items))\n"
        "    q = price(len(items))\n"
        "    return p + q\n"
    ),
}
HEAD = BASE | {
    "shop/api.py": (
        "from shop.pricing import price\n"
        "\n"
        "\n"
        "def total(items, row):\n"
        "    if row['video_id'] and row.get('status') == 'ready':\n"
        "        return price(sum(items))\n"
        "    return sum(items)\n"
        "\n"
        "\n"
        "def other(items):\n"
        "    p = price(len(items))\n"
        "    q = price(len(items))\n"
        "    return p + q\n"
    ),
}


@pytest.fixture(scope="module")
def change(tmp_path_factory) -> tuple[Report, peers.Peers]:
    repo = GitRepo(tmp_path_factory.mktemp("peers") / "shop")
    for files, msg in ((BASE, "base"), (HEAD, "head")):
        for rel, text in files.items():
            repo.write(rel, text)
        repo.commit(msg)
    report = review(repo.path, "HEAD~1..HEAD")
    return report, peers.find(report.context)


def test_a_redefined_callee_has_the_contract_of_the_def_a_call_reaches(change):
    _, found = change
    [price] = [c for c in found.callees if c.name.endswith("price")]
    assert price.line == 7 and price.contract == ["def price(x):"]  # not the shadowed def's raise


def test_siblings_are_the_other_call_lines_once_each_never_the_changes_own(change):
    _, found = change
    [price] = [c for c in found.callees if c.name.endswith("price")]
    assert price.calls == [("shop/api.py", 6)]
    assert [(p, n) for _, p, n in price.siblings] == [("shop/api.py", 11), ("shop/api.py", 12)]


def test_every_field_site_is_on_the_line_that_holds_its_name(change):
    report, found = change
    lines = report.context.head.lines
    wrong = [
        (name, u.path, u.line)
        for name, uses in found.sites.listed.items()
        for u in uses
        if not re.search(rf"(?<!\w){re.escape(name)}(?!\w)", lines(u.path)[u.line - 1])
        and "' '" not in lines(u.path)[u.line - 1]  # an implicitly joined key spells the name in parts
    ]
    assert wrong == []


def test_an_attribute_on_a_line_of_its_own_and_a_key_in_joined_parts_are_both_found(change):
    _, found = change
    status = {(u.path, u.line, u.role) for u in found.sites.listed["status"]}
    assert ("shop/worker.py", 9, "read") in status and ("shop/worker.py", 5, "write") in status
    assert [(u.path, u.line) for u in found.sites.listed["video_id"]] == [("shop/worker.py", 6)]


def test_the_block_is_the_same_every_time(change):
    report, found = change
    again = peers.find(report.context)
    assert peers.section(report.context, found) == peers.section(report.context, again)
