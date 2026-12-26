"""Code that still uses what a diff removed (``code-intel diff-impact`` end to end).

Each case is a two-commit repository. ``broken`` is what the report puts in "will break" because a removed name is
gone from under it; ``unclear`` is what it lists without a verdict.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Mapping
from typing import NamedTuple

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.cli_graph.render import Out, render_report
from code_intel.pr.markdown import render_markdown
from code_intel.pr.removed import removed_impact
from code_intel.review import removed_uses as removed_uses_module
from code_intel.review.engine import review
from code_intel.review.findings import _mark_covered
from code_intel.review.issues import from_graph
from code_intel.review.linemap import Diff
from code_intel.review.removed_uses import Verdict, lines_naming, named_in_code, removed_uses
from code_intel.review.touched import range_diff, touched_symbols
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import assert_none_answers_for_another, git
from code_intel.tests.test_changed_fields import _changed
from code_intel.tests.test_pr_report import _report

LIB = """def keep(x):
    return x


def fetch_rate(x):
    return x


class Rule:
    def apply_rule(self, x):
        return x

    def other(self):
        return 1


class Special(Rule):
    def twice(self, x):
        return x
"""
#: LIB without fetch_rate and without Rule.apply_rule
GONE = LIB.replace("def fetch_rate(x):\n    return x\n\n\n", "").replace("    def apply_rule(self, x):\n        return x\n\n", "")


def _impact(tmp_path, base: dict[str, str], head: Mapping[str, str | None]) -> dict:
    files = {"lib/__init__.py": "", "app/__init__.py": "", "lib/core.py": LIB, **base}
    return _report(tmp_path, files, {**files, "lib/core.py": GONE, **head})


def _broken(report: dict) -> dict[str, list[str]]:
    return {r["name"]: r["reaches"] for r in report["tiers"]["will_break"] if r["via"] == "REMOVED"}


def _unclear(report: dict) -> list[tuple[str, str, int]]:
    return [(x["name"], ref["file_path"], line) for x in report["removed"] for ref in x["unclear"] for line in ref["lines"]]


#: What all cases have in common, files too: a module of one is not to be taken for another's. A case's number behind these names makes them its
#: own, so that many cases stand side by side in one repository. ``_rate`` stands alone where code puts a name together.
SHARED = r"\b(lib|app|core|fetch_rate|_rate|apply_rule)"


class Seen(NamedTuple):
    """What one case's part of the report says: who breaks and by what, which files use what is gone, what is unclear, and who
    stands outside the change."""

    broken: dict[str, list[str]]
    users: list[str]
    unclear: list[tuple[str, str, int]]
    outside: list[str]


def _own(n: int, files: Mapping[str, str | None]) -> dict[str, str | None]:
    return {re.sub(rf"{SHARED}\b", rf"\g<1>{n}", path): text and re.sub(rf"{SHARED}\b", rf"\g<1>{n}", text) for path, text in files.items()}


def _side_by_side(tmp_path, cases: Mapping[str, tuple[dict[str, str], dict[str, str]]]) -> dict[str, Seen]:
    """One report for all *cases*, a base and a head each: what it says about each."""
    base, head, sides = {}, {}, {}
    for n, (case, (before, after)) in enumerate(cases.items()):
        files = {"lib/__init__.py": "", "app/__init__.py": "", "lib/core.py": LIB, **before}
        sides[case] = _own(n, files), _own(n, {**files, "lib/core.py": GONE, **after})
        base |= sides[case][0]
        head |= sides[case][1]
    assert_none_answers_for_another(sides)
    report, said = _report(tmp_path, base, head), [Seen({}, [], [], []) for _ in cases]

    def at(path: str) -> tuple[Seen, re.Pattern[str]]:
        n = path.partition("/")[0].removeprefix("lib").removeprefix("app")
        return said[int(n)], re.compile(rf"{SHARED}{n}\b")

    for r in report["tiers"]["will_break"]:
        if r["via"] == "REMOVED":
            seen, own = at(r["file_path"])
            seen.broken[own.sub(r"\1", r["name"])] = [own.sub(r"\1", name) for name in r["reaches"]]
    for x in report["removed"]:
        for ref in x["referenced_by"]:
            seen, own = at(ref["file_path"])
            seen.users.append(own.sub(r"\1", ref["file_path"]))
        for ref in x["unclear"]:
            seen, own = at(ref["file_path"])
            seen.unclear.extend((own.sub(r"\1", x["name"]), own.sub(r"\1", ref["file_path"]), line) for line in ref["lines"])
    for r in report["outside_callers"]:
        seen, own = at(r["file_path"])
        seen.outside.append(own.sub(r"\1", r["name"]))
    assert (report["counts"]["unclear_uses"], report["counts"]["removed_referenced"]) == (
        sum(len(seen.unclear) for seen in said),
        sum(1 for x in report["removed"] if x["referenced_by"]),
    )
    return dict(zip(cases, said, strict=True))


FUNCTION_USERS = {
    "from import": "from lib.core import fetch_rate\n\n\ndef bill(x):\n    return fetch_rate(x)\n",
    "import as": "from lib.core import fetch_rate as fr\n\n\ndef bill(x):\n    return fr(x)\n",
    "module attribute": "from lib import core\n\n\ndef bill(x):\n    return core.fetch_rate(x)\n",
    "dotted module": "import lib.core\n\n\ndef bill(x):\n    return lib.core.fetch_rate(x)\n",
    "relative import": "from ..lib.core import fetch_rate\n\n\ndef bill(x):\n    return fetch_rate(x)\n",
    "import inside the function": "def bill(x):\n    from lib.core import fetch_rate\n\n    return fetch_rate(x)\n",
    "passed as a value": "from lib.core import fetch_rate\n\n\ndef bill(x):\n    return map(fetch_rate, x)\n",
    "getattr": "from lib import core\n\n\ndef bill(x):\n    return getattr(core, 'fetch_rate')(x)\n",
    "a patched path": "from unittest import mock\n\n\ndef bill(x):\n    with mock.patch('lib.core.fetch_rate'):\n        return x\n",
    "a decorator": "from lib.core import fetch_rate\n\n\n@fetch_rate\ndef bill(x):\n    return x\n",
}


@pytest.mark.parametrize("user", ["from import", "module attribute", "relative import"])
def test_a_user_of_a_module_that_was_deleted_will_break(tmp_path, user):
    base = {"lib/keep.py": "def keep(x):\n    return x\n", "app/bill.py": FUNCTION_USERS[user]}
    assert _broken(_impact(tmp_path, base, {"lib/core.py": None})) == {"bill": ["fetch_rate"]}


def test_a_user_in_the_file_the_function_was_removed_from_will_break(tmp_path):
    extra = "\n\ndef local(x):\n    return fetch_rate(x)\n"
    assert _broken(_impact(tmp_path, {"lib/core.py": LIB + extra}, {"lib/core.py": GONE + extra})) == {"local": ["fetch_rate"]}


def test_a_changed_function_that_still_uses_the_removed_one_will_break(tmp_path):
    user = FUNCTION_USERS["from import"]
    report = _impact(
        tmp_path, {"app/bill.py": user}, {"app/bill.py": user.replace("(x)\n", "(x) + 1\n").replace("def bill(x) + 1", "def bill(x)")}
    )
    assert _broken(report) == {"bill": ["fetch_rate"]}


def test_a_user_reached_through_a_package_that_dropped_the_name_will_break(tmp_path):
    base = {
        "lib/__init__.py": "from lib.core import fetch_rate, keep\n",
        "app/bill.py": "import lib\n\n\ndef bill(x):\n    return lib.fetch_rate(x)\n",
    }
    assert _broken(_impact(tmp_path, base, {"lib/__init__.py": "from lib.core import keep\n"})) == {"bill": ["fetch_rate"]}


STILL_FINE = {
    "the old module imports it from the new one": (
        {"app/bill.py": FUNCTION_USERS["from import"]},
        {"lib/rates.py": "def fetch_rate(x):\n    return x\n", "lib/core.py": "from lib.rates import fetch_rate\n\n\n" + GONE},
    ),
    "an alias keeps the name": ({"app/bill.py": FUNCTION_USERS["from import"]}, {"lib/core.py": GONE + "\n\nfetch_rate = keep\n"}),
    "a local variable of that name": ({"app/bill.py": "def bill(x):\n    fetch_rate = x\n    return fetch_rate\n"}, {}),
    "a parameter of that name": ({"app/bill.py": "def bill(fetch_rate):\n    return fetch_rate(1)\n"}, {}),
    "another library's function": ({"app/bill.py": "from vendor import fetch_rate\n\n\ndef bill(x):\n    return fetch_rate(x)\n"}, {}),
    "a comment and a docstring": ({"app/bill.py": "def bill(x):\n    'like fetch_rate'\n    return x  # fetch_rate\n"}, {}),
}


METHOD_USERS = {
    "self": "from lib.core import Rule\n\n\nclass Mine(Rule):\n    def bill(self, x):\n        return self.apply_rule(x)\n",
    "self, two classes down": "from lib.core import Special\n\n\nclass Mine(Special):\n    def bill(self, x):\n        return self.apply_rule(x)\n",
    "super": "from lib.core import Rule\n\n\nclass Mine(Rule):\n    def bill(self, x):\n        return super().apply_rule(x)\n",
    "cls": "from lib.core import Rule\n\n\nclass Mine(Rule):\n    @classmethod\n    def bill(cls, x):\n        return cls.apply_rule(x)\n",
    "an override that calls super": "from lib.core import Rule\n\n\nclass Mine(Rule):\n    def apply_rule(self, x):\n        return super().apply_rule(x)\n",
    "a new object": "from lib.core import Rule\n\n\ndef bill(x):\n    return Rule().apply_rule(x)\n",
    "a variable": "from lib.core import Rule\n\n\ndef bill(x):\n    rule = Rule()\n    return rule.apply_rule(x)\n",
    "an annotated parameter": "from lib.core import Rule\n\n\ndef bill(rule: Rule | None, x):\n    return rule.apply_rule(x)\n",
    "the class": "from lib.core import Rule\n\n\ndef bill(x):\n    return Rule.apply_rule(None, x)\n",
    "a mixin beside the class": "from lib.core import Rule\n\n\nclass Mix:\n    def bill(self, x):\n        return self.apply_rule(x)\n\n\nclass Mine(Mix, Rule):\n    pass\n",
}
#: Another class with a method of that name, so the name alone proves nothing.
TWIN = {"app/twin.py": "class Twin:\n    def apply_rule(self, x):\n        return x\n"}


METHOD_FINE = {
    "a class that defines it": "from lib.core import Rule\n\n\nclass Mine(Rule):\n    def apply_rule(self, x):\n        return x\n\n    def bill(self, x):\n        return self.apply_rule(x)\n",
    "an attribute set on the object": "from lib.core import Rule\n\n\nclass Mine(Rule):\n    def __init__(self, f):\n        self.apply_rule = f\n\n    def bill(self, x):\n        return self.apply_rule(x)\n",
    "an unrelated class": "class Mine:\n    def bill(self, x):\n        return self.apply_rule(x)\n",
    "an unrelated object": "from app.twin import Twin\n\n\ndef bill(x):\n    return Twin().apply_rule(x)\n",
    "another library's module": "import vendor\n\n\ndef bill(x):\n    return vendor.apply_rule(x)\n",
}


def test_a_receiver_that_now_gets_the_inherited_method_is_likely_affected(tmp_path):
    lib = "class Base:\n    def rate(self):\n        return 1\n\n\nclass Rule(Base):\n    def rate(self):\n        return 2\n\n    def other(self):\n        return 1\n"
    base = {"lib/core.py": lib, "app/bill.py": "from lib.core import Rule\n\n\ndef bill():\n    return Rule().rate()\n"}
    report = _impact(tmp_path, base, {"lib/core.py": lib.replace("    def rate(self):\n        return 2\n\n", "")})
    assert _broken(report) == {}
    assert [(r["name"], r["via"]) for r in report["tiers"]["likely_affected"]] == [("bill", "REMOVED")]


MEMBER_USER = "from lib.core import Rule\n\n\ndef sure(x):\n    return Rule().apply_rule(x)\n"
UNSETTLED = {
    "an object of unknown class": (TWIN, "def bill(rules, x):\n    for rule in rules:\n        rule.apply_rule(x)\n", 3),
    "a base outside the repository": (
        {},
        "from lib.core import Rule\nfrom vendor import Thing\n\n\nclass Mine(Rule, Thing):\n    def bill(self, x):\n        return self.apply_rule(x)\n",
        7,
    ),
    "a hook that subclasses define": (
        {"app/sub.py": "from app.bill import Mine\n\n\nclass Sub(Mine):\n    def apply_rule(self, x):\n        return x\n"},
        METHOD_USERS["self"],
        6,
    ),
}


#: A script's options have a name of their own for each option: no method of a class, unless the object may be another one.
OPTIONS = {
    "a variable": ("import argparse", "    parser = argparse.ArgumentParser()\n    args = parser.parse_args(argv)\n", True),
    "in one line": ("from argparse import ArgumentParser", "    args = ArgumentParser(prog='x').parse_args()\n", True),
    "into an object given": ("import argparse", "    args = argparse.ArgumentParser().parse_args(argv, make())\n", False),
    "into an object given by name": ("import argparse", "    args = argparse.ArgumentParser().parse_args(argv, namespace=make())\n", False),
    "another parser": ("import argparse, own", "    parser = own.Parser()\n    args = parser.parse_args(argv)\n", False),
    "a parser that may be another": (
        "import argparse, own",
        "    parser = argparse.ArgumentParser()\n    if argv:\n        parser = own.Parser()\n    args = parser.parse_args()\n",
        False,
    ),
}


def test_each_use_of_what_is_gone_is_broken_or_unclear_or_none(tmp_path):
    script = "{}\n\n\ndef main(argv, make):\n{}    return args.apply_rule\n"
    cases = {
        **{f"a function: {k}": (({"app/bill.py": user}, {}), {"bill": ["fetch_rate"]}, []) for k, user in FUNCTION_USERS.items()},
        **{f"no use: {k}": (case, {}, []) for k, case in STILL_FINE.items()},
        **{
            f"a method: {k}": (
                ({**TWIN, "app/bill.py": user}, {}),
                {"apply_rule" if k == "an override that calls super" else "bill": ["apply_rule"]},
                [],
            )
            for k, user in METHOD_USERS.items()
        },
        **{f"still there: {k}": (({**TWIN, "app/bill.py": user}, {}), {}, []) for k, user in METHOD_FINE.items()},
        **{
            f"unclear: {k}": (({**extra, "app/bill.py": user}, {}), {}, [("apply_rule", "app/bill.py", line)])
            for k, (extra, user, line) in UNSETTLED.items()
        },
        **{
            f"an option: {k}": (
                ({**TWIN, "app/run.py": script.format(head, made)}, {}),
                {},
                [] if known else [("apply_rule", "app/run.py", script.format(head, made).count("\n"))],
            )
            for k, (head, made, known) in OPTIONS.items()
        },
    }
    new = {"no use: the old module imports it from the new one": ["bill"]}  # it calls the one that the change adds
    assert _side_by_side(tmp_path, {k: files for k, (files, _, _) in cases.items()}) == {
        k: Seen(broken, ["app/bill.py"] if broken else [], unclear, new.get(k, list(broken))) for k, (_, broken, unclear) in cases.items()
    }


def test_a_use_is_counted_once_when_two_classes_lost_a_method_of_its_name(tmp_path):
    lib = LIB.replace("    def twice(self, x):", "    def apply_rule(self, x):\n        return x + 1\n\n    def twice(self, x):")
    user = UNSETTLED["an object of unknown class"][1]
    report = _impact(tmp_path, {**TWIN, "lib/core.py": lib, "app/bill.py": user}, {})
    assert _unclear(report) == [("apply_rule", "app/bill.py", 3)] and report["counts"]["unclear_uses"] == 1


def test_a_common_method_name_says_nothing_once_its_class_is_gone(tmp_path):
    lib = LIB + "\n\nclass Pager:\n    def write(self, x):\n        return x\n"
    report = _impact(tmp_path, {"lib/core.py": lib, "app/bill.py": "def bill(f, x):\n    f.write(x)\n"}, {"lib/core.py": LIB})
    assert _unclear(report) == [] and _broken(report) == {}


def test_a_name_defined_nowhere_else_proves_nothing_about_an_object_of_unknown_class(tmp_path):
    """A library's object can have a method of that name."""
    report = _impact(tmp_path, {"app/bill.py": UNSETTLED["an object of unknown class"][1]}, {})
    assert _broken(report) == {} and _unclear(report) == [("apply_rule", "app/bill.py", 3)]


def test_a_removal_whose_users_were_all_updated_lists_nobody(tmp_path):
    report = _impact(
        tmp_path,
        {"app/bill.py": FUNCTION_USERS["from import"]},
        {"app/bill.py": "from lib.core import keep\n\n\ndef bill(x):\n    return keep(x)\n"},
    )
    assert _broken(report) == {} and report["counts"]["removed_referenced"] == 0


def test_a_module_level_use_is_named_by_file_and_line(tmp_path):
    report = _impact(tmp_path, {"app/bill.py": "from lib.core import fetch_rate\n\nRATE = fetch_rate(1)\n"}, {})
    (gone,) = (x for x in report["removed"] if x["name"] == "fetch_rate")
    assert gone["referenced_by"] == [{"file_path": "app/bill.py", "lines": [1, 3]}]
    assert report["counts"]["removed_referenced"] == 1


GOES = {
    "python": ("shop.py", "def price(n):\n    return n\n\n\ndef total(n):\n    return n\n"),
    "typescript": ("shop.ts", "export function price(n: number) {\n  return n;\n}\n\nexport function total(n: number) {\n  return n;\n}\n"),
    "go": ("shop.go", "package shop\n\nfunc price(n int) int { return n }\n\nfunc total(n int) int { return n }\n"),
}
PY, TS, GO_MOD = "from shop import price\n\n", 'import { price } from "./shop";\n\n', "module example.com/shop\n\ngo 1.21\n"
#: What uses ``price`` and ``total`` when both go, and who is told with which lines
OUTSIDE_OF_FUNCTIONS: dict[str, tuple[dict[str, str], dict[str, list[int]]]] = {
    "python: a call": ({"use.py": PY + "price(1)\n"}, {"use.py": [3]}),
    "python: a value": ({"use.py": PY + "three = price(3)\n"}, {"use.py": [3]}),
    "python: a call and a function": ({"use.py": PY + "price(1)\n\n\ndef f():\n    return price(1)\n"}, {"f": [7], "use.py": [3]}),
    "python: an import alone": ({"use.py": PY}, {"use.py": [1]}),
    "python: an import beside a function": ({"use.py": PY + "\ndef f():\n    return price(1)\n"}, {"f": [5]}),
    "python: another name of the import": (
        {"use.py": "from shop import price, total\n\n\ndef f():\n    return price(1)\n"},
        {"f": [5], "use.py": [1]},
    ),
    "python: an import of an import": ({"use.py": PY, "more.py": "from use import price\n"}, {"use.py": [1], "more.py": [1]}),
    "python: one that is caught": ({"use.py": "try:\n    from shop import price\n\n    price(1)\nexcept ImportError:\n    pass\n"}, {}),
    "python: one that is asked for": ({"use.py": 'import shop\n\nif hasattr(shop, "price"):\n    shop.price(1)\n'}, {}),
    "python: one for the type checker": (
        {"use.py": "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop import price\n"},
        {},
    ),
    "typescript: a call": ({"use.ts": TS + "price(1);\n"}, {"use.ts": [3]}),
    "typescript: a constant": ({"use.ts": TS + "export const three = price(3);\n"}, {"three": [3]}),
    "typescript: a test": ({"use.test.ts": TS + 'it("is one", () => {\n  price(1);\n});\n'}, {"use.test.ts": [4]}),
    "typescript: an import alone": ({"use.ts": TS}, {"use.ts": [1]}),
    "typescript: an import beside a function": ({"use.ts": TS + "export function f() {\n  return price(1);\n}\n"}, {"f": [4]}),
    "typescript: an export of another file's": ({"use.ts": 'export { price } from "./shop";\n'}, {"use.ts": [1]}),
    "go: a variable": ({"go.mod": GO_MOD, "use.go": "package shop\n\nvar three = price(3)\n"}, {"three": [3]}),
    "go: one without a name": ({"go.mod": GO_MOD, "use.go": "package shop\n\nvar _ = price(3)\n"}, {"use.go": [3]}),
}


@pytest.mark.parametrize("case", OUTSIDE_OF_FUNCTIONS)
def test_a_use_outside_of_every_function_breaks_and_an_import_where_nothing_else_does(tmp_path, case):
    """The import is the line that fails first; beside a use that is told it says nothing new."""
    files, told = OUTSIDE_OF_FUNCTIONS[case]
    path, text = GOES[case.partition(":")[0]]
    _, report = _changed(tmp_path, {path: text, **files}, path, (text, text.replace("price", "one").replace("total", "two")))
    rows = [row for tier in report["tiers"].values() for row in tier]
    assert {row["name"]: [place[0] for place in row["called_at"]] for row in rows} == told and len(rows) == len(told)
    assert {(row["tier"], row["why"].rpartition(": ")[2]) for row in rows} <= {("will_break", "it is gone")} and report["importers"] == []
    gate = [
        "prepush",
        "--db",
        str(tmp_path / "out" / "graph.db"),
        "--repo",
        str(tmp_path / "repo"),
        "--base",
        "HEAD~1",
        "--fail-on",
        "will-break-outside",
    ]
    assert CliRunner().invoke(cli, gate, catch_exceptions=False).exit_code == bool(told)


def test_the_removed_section_lists_what_is_gone_everywhere_or_still_used_most_used_first(tmp_path):
    lib = (
        LIB
        + "\n\ndef unused(x):\n    return x\n\n\ndef moved(x):\n    return x\n\n\nclass Box:\n    def __len__(self):\n        return 1\n"
    )
    head = {"lib/core.py": GONE + "\n\nclass Box:\n    size = 1\n", "lib/new.py": "def moved(x):\n    return x\n"}
    report = _impact(tmp_path, {"lib/core.py": lib, "app/bill.py": FUNCTION_USERS["from import"]}, head)
    # not listed: moved, which is defined elsewhere and used nowhere, and __len__, which code uses without naming it
    assert [(x["name"], x["old_line"]) for x in report["removed"]] == [("fetch_rate", 5), ("apply_rule", 10), ("unused", 22)]


def test_every_file_that_has_the_name_is_read(tmp_path):
    """Past 200 files a use was called unclear from its text alone, also one of another class, written right beside it."""
    lib = (
        LIB
        + "\n\nclass Plan:\n    @classmethod\n    def of(cls):\n        return cls()\n\n\nclass Other:\n    @classmethod\n    def of(cls):\n        return cls()\n"
    )
    head = lib.replace("class Plan:\n    @classmethod\n    def of(cls):\n        return cls()\n", "class Plan:\n    size = 1\n")
    base = {
        "lib/core.py": lib,
        **{f"app/a{i:03}.py": f"# one of {i}\n" for i in range(120)},
        **{f"app/b{i:03}.py": "from lib.core import Other\n\nOther.of()\n" for i in range(120)},
        "app/z.py": "from lib.core import Plan\n\nPlan.of()\nPlan.\\\n    of()\n",
    }
    (gone,) = (x for x in _impact(tmp_path, base, {"lib/core.py": head})["removed"] if x["name"] == "of")
    assert (gone["referenced_by"], gone["unclear"]) == ([{"file_path": "app/z.py", "lines": [3, 5]}], [])


@pytest.mark.parametrize("base", ["", "(argparse.Namespace)"], ids=["a class of its own", "a class of options"])
def test_a_parameter_that_holds_a_scripts_options(tmp_path, base):
    lib = "import argparse\n\n\n" + LIB.replace("class Rule:", f"class Rule{base}:")
    gone_from = "import argparse\n\n\n" + GONE.replace("class Rule:", f"class Rule{base}:")
    assert lib != "import argparse\n\n\n" + LIB or not base
    run = "import argparse\n\n\ndef run(args: argparse.Namespace):\n    return args.apply_rule\n"
    report = _impact(tmp_path, {**TWIN, "lib/core.py": lib, "app/run.py": run}, {"lib/core.py": gone_from})
    assert _unclear(report) == ([("apply_rule", "app/run.py", 5)] if base else [])
    assert _broken(report) == {}


@pytest.mark.parametrize("sets", ["other.rate = 2", "setattr(other, 'rate', 2)"])
@pytest.mark.parametrize(
    "gone", ["def rate():\n    return 1\n", "class Cart:\n    def rate(self):\n        return 1\n"], ids=["a function", "a method"]
)
def test_a_file_that_sets_the_name_on_another_module(tmp_path, gone, sets):
    """That gives nothing back to who uses the one that is gone."""
    of_class = gone.startswith("class")
    use = "from shop.tax import Cart\n\nk = Cart().rate()\n" if of_class else "from shop import tax\n\nk = tax.rate()\n"
    base = {"shop/__init__.py": "", "shop/tax.py": gone, "shop/other.py": "y = 1\n", "use.py": f"{use}\nfrom shop import other\n\n{sets}\n"}
    (told,) = _report(tmp_path, base, {**base, "shop/tax.py": "class Cart:\n    x = 1\n" if of_class else "x = 1\n"})["removed"]
    assert (told["referenced_by"], told["unclear"]) == ([{"file_path": "use.py", "lines": [3]}], [])
    assert _is_reviewed(tmp_path, "use.py", 3)


def test_a_file_that_sets_the_name_on_one_of_two_modules_makes_it_unclear(tmp_path):
    """Which of them ``import tax`` means depends on where the program is started."""
    base = {
        "one/tax.py": "def rate():\n    return 1\n",
        "two/tax.py": "x = 1\n",
        "one/main.py": "from tax import rate\n\nk = rate()\n",
        "start.py": "import tax\n\n\ndef fake():\n    tax.rate = 2\n    return tax.rate\n",
    }
    (told,) = _report(tmp_path, base, {**base, "one/tax.py": "x = 1\n"})["removed"]
    assert not told["referenced_by"] and {"file_path": "one/main.py", "lines": [1, 3]} in told["unclear"]


def test_the_repository_is_searched_once_for_all_variables_that_may_be_set(tmp_path, monkeypatch):
    """One search for each file's variable made the report slower with each file."""
    searches: dict[int, int] = {}
    for n in (2, 6):
        base = {
            f"app/m{i}.py": f"from lib.core import Rule\n\nrule{i} = Rule()\n\n\ndef use{i}():\n    return rule{i}.apply_rule(1)\n"
            for i in range(n)
        }
        asked: list[list[str]] = []
        with monkeypatch.context() as patch:
            patch.setattr(
                removed_uses_module, "lines_naming", lambda *a, asked=asked: asked.extend([a[2]] if a[2] else []) or lines_naming(*a)
            )
            assert len(_broken(_impact(tmp_path / str(n), base, {}))) == n
        searches[n] = len(asked)
    assert searches[2] == searches[6]


def test_a_search_that_git_cannot_run_is_an_error_and_not_no_use(tmp_path):
    with pytest.raises(RuntimeError, match="git grep"):
        named_in_code(NoFiles(), tmp_path, "no-such-commit", {"fetch_rate"})


class NoFiles:
    def query(self, sql, params=None):
        return []


def test_the_comment_shows_an_unclear_use_of_a_name_that_a_check_reports(tmp_path):
    base = {**TWIN, "app/sure.py": MEMBER_USER, "app/bill.py": UNSETTLED["an object of unknown class"][1]}
    report = _impact(tmp_path, base, {})
    report["findings"] = [{"rule": "removed-still-referenced", "symbol": "lib/core.py:Rule.apply_rule:Method"}]
    _mark_covered(report)
    text = render_markdown({k: v for k, v in report.items() if k != "findings"})
    assert "app/bill.py:3" in text


def test_nothing_removed_queries_nothing():
    class NoQueries:
        def query(self, *_):
            raise AssertionError("no query expected")

    assert removed_impact(NoQueries(), ".", Diff("a", "b"), []).listed == []


def test_the_terminal_and_the_comment_say_where_an_unclear_use_is(tmp_path, capsys):
    report = _impact(tmp_path, {**TWIN, "app/bill.py": UNSETTLED["an object of unknown class"][1]}, {})
    render_report(Out(color=False), report, 15)
    for text in (capsys.readouterr().out, render_markdown(report)):
        assert "nclear uses of removed names" in text and "apply_rule" in text and "app/bill.py:3" in text


# -- what a class loses ------------------------------------------------------------------------------------------

STORE = """class Store:
    FLAGS = 1
    limit: int = 5

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def save(self):
        return 1
"""
STORE_USER = {"app/use.py": "from lib.store import Store\n\n\ndef use():\n    return Store().save()\n"}


@pytest.mark.parametrize(
    ("old", "extra", "affected"),
    [
        ("    FLAGS = 1\n", {}, False),
        ("    FLAGS = 1\n", {"app/flags.py": "def flags(s):\n    return s.FLAGS\n"}, True),
        ("    limit: int = 5\n", {}, True),
        ("    def __enter__(self):\n        return self\n\n", {}, True),
    ],
    ids=["an attribute nobody reads", "an attribute somebody reads", "an annotated field", "a dunder method"],
)
def test_what_a_class_loses_reaches_its_users_unless_nobody_can_notice(tmp_path, old, extra, affected):
    base = {"lib/store.py": STORE, **STORE_USER, **extra}
    assert STORE.count(old) == 1
    report = _impact(tmp_path, base, {"lib/store.py": STORE.replace(old, "")})
    assert ("use" in {r["name"] for rows in report["tiers"].values() for r in rows}) is affected
    assert "Store" in {c["name"] for c in report["changed"]}


def test_an_attribute_a_base_outside_the_repository_may_read_still_counts(tmp_path):
    store = STORE.replace("class Store:", "class Store(View):").replace("class", "from vendor import View\n\n\nclass", 1)
    report = _impact(tmp_path, {"lib/store.py": store, **STORE_USER}, {"lib/store.py": store.replace("    FLAGS = 1\n", "")})
    assert "use" in {r["name"] for rows in report["tiers"].values() for r in rows}


# -- against Python ------------------------------------------------------------------------------------------------

USE = "\n\ndef bill():\n    return fetch_rate(1)\n"
CORE_USE = "from lib import core\n\n\n"
#: What the change leaves (over GONE and an unchanged rest) and the code that uses it, by the answer it must get. Each is
#: also run: what is "broken" fails in Python, and what is "none" does not.
SETTLED = {
    "broken": {
        "the user has a star import": ({}, "from lib.core import *" + USE),
        "a re-export that did not change": ({"lib/__init__.py": "from lib.core import fetch_rate\n"}, "from lib import fetch_rate" + USE),
        "a re-export of a re-export": (
            {"lib/__init__.py": "from .api import fetch_rate\n", "lib/api.py": "from .core import *\n"}, "import lib\n\n\ndef bill():\n    return lib.fetch_rate(1)\n"),
        "an except clause for another error": ({}, "from lib import core\n\n\ndef bill():\n    try:\n        return core.fetch_rate(1)\n    except ValueError:\n        return 0\n"),
        "an except clause for the project's own error": (
            {"lib/errors.py": "class ImportError(Exception):\n    pass\n"},
            "from lib.errors import ImportError\n\n\ndef bill():\n    try:\n        from lib.core import fetch_rate\n    except ImportError:\n        return 0\n    return fetch_rate(1)\n"),
        "a with statement that waits for another error": ({}, "import unittest\n\nfrom lib import core\n\n\ndef bill():\n    with unittest.TestCase().assertRaises(ValueError):\n        core.fetch_rate(1)\n"),
        "a with statement that is handed something else": ({}, "import contextlib\n\nfrom lib import core\n\n\n@contextlib.contextmanager\ndef timed(say):\n    yield\n\n\ndef bill():\n    with timed(print):\n        core.fetch_rate(1)\n"),
        "an annotation that is run": ({}, "from lib import core\n\n\nclass Bill:\n    rate: core.fetch_rate = 1\n\n\nbill = Bill\n"),
        "a default value of the same name": ({}, "from lib.core import fetch_rate\n\n\ndef bill(x=1, fetch_rate=fetch_rate):\n    return fetch_rate(x)\n"),
        "a class with a constant of that name": ({}, "from lib.core import fetch_rate\n\n\nclass Bill:\n    fetch_rate = 5\n\n    def total(self):\n        return fetch_rate(1)\n\n\nbill = Bill().total\n"),
        "a namespace package": ({"nsp/core.py": GONE}, "import nsp.core\n\n\ndef bill():\n    return nsp.core.fetch_rate(1)\n"),
        "typing's Optional by another name": ({}, "import typing as t\n\nfrom lib.core import Rule\n\n\ndef pay(rule: t.Optional[Rule]):\n    return rule.apply_rule(1)\n\n\ndef bill():\n    return pay(Rule())\n"),
        "a receiver that is not called self": ({}, "from lib.core import Rule\n\n\nclass Mine(Rule):\n    def pay(this):\n        return this.apply_rule(1)\n\n\ndef bill():\n    return Mine().pay()\n"),
        "an abstract class": ({}, "import abc\n\nfrom lib.core import Rule\n\n\nclass Mine(Rule, metaclass=abc.ABCMeta):\n    def pay(self):\n        return self.apply_rule(1)\n\n\ndef bill():\n    return Mine().pay()\n"),
        "patch.object": ({}, "from unittest.mock import patch\n\nfrom lib.core import Rule\n\n\ndef bill():\n    with patch.object(Rule, 'apply_rule'):\n        return 1\n"),
        "a variable set twice to the same class": ({}, "from lib.core import Rule\n\nrule = Rule()\nrule = Rule()\n\n\ndef bill():\n    return rule.apply_rule(1)\n"),
        "an object asked for its own class": ({}, "from lib.core import Rule\n\n\ndef pay(rule: Rule):\n    return rule.apply_rule(1) if isinstance(rule, Rule) else 0\n\n\ndef bill():\n    return pay(Rule())\n"),
        "a class body": ({"lib/core.py": GONE.replace("    def other(self):", "    total = property(apply_rule)\n\n    def other(self):")}, "from lib.core import Rule\n\n\ndef bill():\n    return Rule().total\n"),
    },
    "unclear": {
        "a star import of a library in the module that lost it": ({"lib/core.py": "from os.path import *\n\n\n" + GONE}, "from lib.core import fetch_rate" + USE),
        "a module __getattr__": ({"lib/core.py": GONE + "\n\ndef __getattr__(name):\n    return keep\n"}, "from lib.core import fetch_rate" + USE),
        "a module that writes its globals": ({"lib/core.py": GONE + "\n\nglobals()['fetch' + '_rate'] = keep\n"}, "from lib.core import fetch_rate" + USE),
        "an except clause for ImportError": ({}, "try:\n    from lib.core import fetch_rate\nexcept ImportError:\n    fetch_rate = int" + USE),
        "suppressed": ({}, "import contextlib\n\nfrom lib import core\n\n\ndef bill():\n    with contextlib.suppress(AttributeError):\n        return core.fetch_rate(1)\n"),
        "a test that waits for the error": ({}, "import unittest\n\nfrom lib import core\n\n\ndef bill():\n    with unittest.TestCase().assertRaises(AttributeError):\n        core.fetch_rate(1)\n"),
        "an annotation that is never run": ({}, "from __future__ import annotations\n\nfrom lib import core\n\n\ndef pay(x: core.fetch_rate = None):\n    return 1\n\n\ndef bill():\n    return pay()\n"),
        "an annotation of a function's own variable": ({}, "from lib import core\n\n\ndef bill():\n    x: core.fetch_rate = 1\n    return x\n"),
        "asked for first": ({}, "from lib import core\n\n\ndef bill():\n    return core.fetch_rate(1) if hasattr(core, 'fetch_rate') else 0\n"),
        "an import for a type checker": ({}, "from __future__ import annotations\n\nimport typing\n\nif typing.TYPE_CHECKING:\n    from lib.core import fetch_rate\n\n\ndef bill():\n    return 1\n"),
        "a string of that shape": ({}, "SEEN = []\n\n\ndef bill():\n    SEEN.append('core.fetch_rate')\n"),
        "an object a library returns": ({}, "import sqlite3\n\n\ndef bill():\n    return sqlite3.connect(':memory:').apply_rule\n"),
        "a class decorator": ({}, "from lib.core import Rule\n\n\ndef with_rule(cls):\n    cls.apply_rule = lambda self, x: x\n    return cls\n\n\n@with_rule\nclass Mine(Rule):\n    pass\n\n\ndef bill():\n    return Mine().apply_rule(1)\n"),
        "set on the object": ({}, "from lib.core import Rule\n\n\ndef bill():\n    rule = Rule()\n    rule.apply_rule = int\n    return rule.apply_rule(1)\n"),
        "attributes set by a computed name": ({}, "from lib.core import Rule\n\n\nclass Mine(Rule):\n    def __init__(self, **kw):\n        for k in kw:\n            setattr(self, k, kw[k])\n\n\ndef bill():\n    return Mine(apply_rule=int).apply_rule(1)\n"),
        "the project's own Optional": ({}, "from lib.core import Rule\n\n\nclass Optional:\n    def __class_getitem__(cls, item):\n        return cls\n\n    def apply_rule(self, x):\n        return x\n\n\ndef pay(rule: Optional[Rule]):\n    return rule.apply_rule(1)\n\n\ndef bill():\n    return pay(Optional())\n"),
        "a variable that another function sets": ({}, "from lib.core import Rule\n\n\nclass Other:\n    def apply_rule(self, x):\n        return x\n\n\nrule = Rule()\n\n\ndef setup():\n    global rule\n    rule = Other()\n\n\ndef bill():\n    setup()\n    return rule.apply_rule(1)\n"),
        "a variable that an inner function sets": ({}, "from lib.core import Rule\n\n\nclass Other:\n    def apply_rule(self, x):\n        return x\n\n\ndef bill():\n    def deep():\n        def set_it():\n            nonlocal rule\n            rule = Other()\n\n        set_it()\n\n    rule = Rule()\n    deep()\n    return rule.apply_rule(1)\n"),
        "a variable that another file sets": ({"app/setup.py": "from app import bill\n\n\nclass Other:\n    def apply_rule(self, x):\n        return x\n\n\ndef setup():\n    bill.rule = Other()\n"}, "from lib.core import Rule\n\nrule = Rule()\n\n\ndef bill():\n    return rule.apply_rule(1)\n"),
        "an object asked for another class": ({}, "from lib.core import Rule\n\n\nclass Other:\n    def apply_rule(self, x):\n        return x\n\n\nclass Both(Rule, Other):\n    pass\n\n\ndef pay(rule: Rule):\n    if isinstance(rule, Other):\n        return rule.apply_rule(1)\n    return 0\n\n\ndef bill():\n    return pay(Both())\n"),
        "an object asked for its own type": ({}, "from lib.core import Rule\n\n\ndef pay(rule: Rule):\n    if isinstance(rule, type(rule)):\n        return rule.apply_rule(1)\n    return 0\n\n\ndef bill():\n    return pay(Rule())\n"),
        "two objects asked for each other's type": ({}, "from lib.core import Rule\n\n\ndef pay(a: Rule, b: Rule):\n    if isinstance(a, type(b)) and isinstance(b, type(a)):\n        return a.apply_rule(1)\n    return 0\n\n\ndef bill():\n    return pay(Rule(), Rule())\n"),
        "a match on another class": ({}, "from lib.core import Rule\n\n\nclass Other:\n    def apply_rule(self, x):\n        return x\n\n\nclass Both(Rule, Other):\n    pass\n\n\ndef pay(rule: Rule):\n    match rule:\n        case Other():\n            return rule.apply_rule(1)\n    return 0\n\n\ndef bill():\n    return pay(Both())\n"),
        "a file this Python cannot parse": ({"app/new.py": "from lib.core import fetch_rate\n\nfetch_rate(1) = 2\n"}, "def bill():\n    return 1\n"),
    },
    "none": {
        "a local class attribute": ({}, "class Bill:\n    fetch_rate = 5\n    twice = fetch_rate * 2\n\n\ndef bill():\n    return Bill.twice\n"),
        "a match capture": ({}, "def bill(x=(1,)):\n    match x:\n        case [fetch_rate]:\n            return fetch_rate\n"),
        "a comprehension's variable": ({}, "def bill():\n    return [fetch_rate for fetch_rate in (1, 2)]\n"),
        "a builtin object": ({}, "def bill():\n    text = 'a'\n    return hasattr(text, 'x') or text.upper()\n"),
        "set by a receiver that is not called self": ({}, "from lib.core import Rule\n\n\nclass Mine(Rule):\n    def __init__(this):\n        this.apply_rule = int\n\n    def pay(this):\n        return this.apply_rule(1)\n\n\ndef bill():\n    return Mine().pay()\n"),
    },
}  # fmt: skip


def test_each_use_gets_the_answer_that_running_the_code_gives(tmp_path):
    cases, answers = {}, {}
    for answer, group in SETTLED.items():
        for name, (extra, user) in group.items():
            before = {path: text.replace(GONE, LIB) for path, text in extra.items()} | (
                {"lib/core.py": LIB} if "lib/core.py" in extra else {}
            )
            cases[name], answers[name] = ({"app/bill.py": user, **before}, extra), answer
    seen = _side_by_side(tmp_path, cases)
    assert {name: (bool(x.users), bool(x.unclear)) for name, x in seen.items()} == {
        name: (answer == "broken", answer == "unclear") for name, answer in answers.items()
    }

    run = """import importlib, json
fails = []
for n in range(%d):
    try:
        importlib.import_module(f"app{n}.bill").bill()
    except Exception:
        fails.append(n)
print(json.dumps(fails))"""
    said = subprocess.run([sys.executable, "-B", "-c", run % len(cases)], cwd=tmp_path / "repo", capture_output=True, text=True, check=True)
    fails = [list(cases)[n] for n in json.loads(said.stdout.splitlines()[-1])]
    assert [name for name in fails if answers[name] != "unclear"] == [name for name, answer in answers.items() if answer == "broken"]


PAPERS = """class Paper:
    def log(self):
        return 1

    def other(self):
        return 1


class Cart(Paper):
    def paint(self):
        return type(self)().log()

    @classmethod
    def make(cls):
        return cls().log()


class Big(Cart):
    def log(self):
        return 2


class Odd(Paper):
    def __new__(cls):
        return object.__new__(Heavy)


class Heavy(Odd):
    def log(self):
        return 3


class Chooses(type):
    def __call__(cls):
        return Big()


class Chosen(Paper, metaclass=Chooses):
    pass


def swapped(cls):
    return Big


@swapped
class Swapped(Paper):
    pass
"""
ON_AN_OBJECT = """import lib.core
from lib.core import Big, Cart, Chosen, Odd, Paper, Swapped

Basket = Cart
one = Cart()


def breaks_made():
    return Cart().log()


def breaks_of_the_class_that_lost_it():
    return Paper().log()


def breaks_by_its_module():
    return lib.core.Cart().log()


def breaks_in_a_variable():
    c = Cart()
    return c.log()


def breaks_by_another_name():
    return Basket().log()


def breaks_under_a_wider_type():
    c: Paper = Cart()
    return c.log()


def fine_under_a_wider_type():
    c: Paper = Big()
    return c.log()


def fine_as_a_default():
    def use(c=Cart()):
        return c.log()

    return use(Big())


def fine_as_an_argument():
    def use(c: Cart):
        return c.log()

    return use(Big())


def fine_by_a_class_that_is_given():
    def use(kind: type[Cart]):
        return kind().log()

    return use(Big)


def fine_set_by_another():
    global one
    one = Big()
    return one.log()


def fine_set_twice():
    c = Cart()
    c = Big()
    return c.log()


def fine_set_from_within():
    c = Cart()

    def change():
        nonlocal c
        c = Big()

    change()
    return c.log()


def fine_either(small=False):
    return (Cart() if small else Big()).log()


def fine_of_the_same_type():
    c = Big()
    return type(c)().log()


def fine_caught():
    try:
        return Cart().log()
    except AttributeError:
        return 0


def fine_new_gives_another():
    return Odd().log()


def fine_metaclass_gives_another():
    return Chosen().log()


def fine_decorator_gives_another():
    return Swapped().log()


def fine_in_the_class():
    return Big().paint() + Big.make()
"""
ASKS_PYTHON = """from app import use

for name, function in list(vars(use).items()):
    if name.startswith(("breaks_", "fine_")):
        try:
            function()
        except AttributeError:
            print(name)
"""


def test_an_object_that_is_made_on_the_spot_is_of_no_class_below(tmp_path):
    """``Cart().log()`` breaks although ``Big(Cart)`` has a ``log``; a parameter ``c: Cart`` may be a ``Big``. Python runs each of them."""
    gone = PAPERS.replace("    def log(self):\n        return 1\n\n", "")
    files = {"lib/__init__.py": "", "app/__init__.py": "", "app/use.py": ON_AN_OBJECT}
    report = _report(tmp_path, {**files, "lib/core.py": PAPERS}, {**files, "lib/core.py": gone})
    here = tmp_path / "run"
    write_repo(here, {**files, "lib/core.py": gone})
    ran = subprocess.run([sys.executable, "-B", "-c", ASKS_PYTHON], cwd=here, capture_output=True, text=True, check=True).stdout.split()
    assert ran == [name for name in re.findall(r"def (\w+)", ON_AN_OBJECT) if name.startswith("breaks_")]
    assert sorted(_broken(report)) == sorted(ran)


RATE, TOTAL = "def rate(x):\n    return x\n\n\n", "def total(x):\n    return x\n"


@pytest.mark.parametrize(
    ("before", "now", "broken"),
    [
        ("lib/tax.py", {"lib/tax/__init__.py": "from .parts import rate\n\n\n" + TOTAL, "lib/tax/parts.py": RATE}, {}),
        ("lib/tax.py", {"lib/tax/__init__.py": "from .parts import total\n", "lib/tax/parts.py": TOTAL}, {"bill": ["rate"]}),
        ("lib/tax/__init__.py", {"lib/tax.py": TOTAL}, {"bill": ["rate"]}),
    ],
    ids=["a package that passes it on", "a package that does not", "a package made a module"],
)
def test_a_module_that_is_in_another_file_now_has_the_names_that_it_gives(tmp_path, before, now, broken):
    """Another ``rate``, of a file that is gone as well, is not told with it."""
    user = "from lib import tax\n\n\ndef bill():\n    return tax.rate(1)\n"
    base = {"app/bill.py": user, before: RATE + TOTAL, "lib/old.py": RATE}
    assert _broken(_impact(tmp_path, base, {before: None, "lib/old.py": None, **now})) == broken


RUNS = '\n\nif __name__ == "__main__":\n    print(fetch_rate(1))\n'
INIT = {"app/tools/__init__.py": ""}
OF_ITS_OWN = "import kit.core\nfrom kit import data\n\ntry:\n    from kit import _speed\nexcept ImportError:\n    _speed = None\n\n\n"
#: Another file of the last name that an import has: where it stood, who takes the name and how, what is told of that line, and what else is
#: there. The file loses the name; where it is not there itself after the change, it is deleted.
LAST_NAMES = {
    "of Python's own library": ("app/tools/enum.py", "app/bill.py", "from enum import fetch_rate\n", None, INIT),
    "of an installed one": ("app/tools/click.py", "app/bill.py", "from click import fetch_rate\n", None, INIT),
    "beside it in a package, as an installed one": (
        "web/pay/redis.py",
        "web/pay/bill.py",
        "from redis import fetch_rate\n",
        "unclear",
        {"web/pay/run.py": 'from web.pay.redis import keep\n\nif __name__ == "__main__":\n    keep(1)\n'},
    ),
    "beside it in a package that says so by a dot": (
        "web/pay/redis.py",
        "web/pay/bill.py",
        "from redis import fetch_rate\n",
        "unclear",
        {"web/pay/run.py": "from .redis import keep\n"},
    ),
    "beside it in a folder of packages that have no file of their own": (
        "web/redis.py",
        "web/bill.py",
        "from redis import fetch_rate\n",
        "unclear",
        {"web/pay/rates.py": "keep = 1\n", "run.py": "from web.pay.rates import keep\n"},
    ),
    "that takes from the library of its name itself": (
        "web/redis.py",
        "web/bill.py",
        "from redis import fetch_rate\n",
        None,
        {"web/redis.py": "from redis import Redis\n\n\n" + LIB},
    ),
    "of the package that the user is in": (
        "backend/store/db.py",
        "backend/store/main.py",
        "from store.db import fetch_rate\n",
        "broken",
        {},
    ),
    "of a folder that no setting names": ("backend/store/db.py", "jobs/run.py", "from store.db import fetch_rate\n", "unclear", {}),
    "beside a script": ("tools/statistics.py", "tools/run.py", "from statistics import fetch_rate\n", "broken", {}),
    "beside a script, as one that Python has before it looks in any folder": (
        "tools/io.py",
        "tools/run.py",
        "from io import fetch_rate\n",
        None,
        {},
    ),
    "beside a script that a test takes from a package": (
        "tools/ab/rates.py",
        "tools/ab/run.py",
        f"from rates import fetch_rate\n{RUNS}",
        "broken",
        {"tests/test_run.py": "from tools.ab import run\n"},
    ),
    "beside a script that a test takes by its folder, as one of Python's own": (
        "tools/statistics.py",
        "tools/run.py",
        "from statistics import fetch_rate\n",
        "unclear",
        {"tests/test_run.py": "from tools import run\n"},
    ),
    "beside a script in a folder that has the name of a library": (
        "examples/click/rates.py",
        "examples/click/run.py",
        "from click import echo\n\nfrom rates import fetch_rate\n",
        "broken",
        {},
    ),
    "beside a script, a package that takes its own parts by its name": (
        "tools/kit/__init__.py",
        "tools/run.py",
        "from kit import fetch_rate\n",
        "broken",
        {"tools/kit/core.py": "", "tools/kit/data/rates.py": "", "tools/kit/__init__.py": OF_ITS_OWN + LIB},
    ),
    "beside a script in a package": ("app/tools/rates.py", "app/tools/run.py", "from rates import fetch_rate\n", "unclear", INIT),
}


@pytest.mark.parametrize(("file", "user", "text", "told", "others"), LAST_NAMES.values(), ids=LAST_NAMES)
def test_an_import_means_the_file_that_python_finds(tmp_path, file, user, text, told, others):
    base = {file: LIB, user: text, **others}
    report = _impact(tmp_path, base, {file: base[file].replace(LIB, GONE)})
    line = text.splitlines().index(next(at for at in text.splitlines() if "import fetch_rate" in at)) + 1
    assert (_said_of(report, file, user, line), _is_reviewed(tmp_path, user, line)) == (told, told == "broken" or user == "jobs/run.py")


#: A file that is deleted, who takes the name from its module, and what stays in its folder.
DELETED = {
    "beside a script": ("tools/statistics.py", "tools/run.py", "statistics", None),
    "at the top": ("statistics.py", "run.py", "statistics", None),
    "out of a folder beside a script": ("backend/store/db.py", "backend/run.py", "store.db", "backend/store/api.py"),
    "out of a package at the top that has a name of Python's": ("platform/rates.py", "run.py", "platform.rates", "platform/__init__.py"),
}


@pytest.mark.parametrize(("file", "user", "module", "stays"), DELETED.values(), ids=DELETED)
def test_a_file_that_is_deleted_leaves_its_name_to_a_library_where_nothing_else_has_it(tmp_path, file, user, module, stays):
    base = {file: LIB, user: f"from {module} import fetch_rate\n", **({stays: "keep = 1\n"} if stays is not None else {})}
    report = _impact(tmp_path, base, {file: None})
    assert _said_of(report, file, user, 1) == ("broken" if stays is not None else "unclear")
    assert _is_reviewed(tmp_path, user, 1) == (stays is not None or "/" not in file)


RUNS_UTIL = "from util import fetch_rate\n\n\ndef run():\n    return fetch_rate(1)\n"
LOOKS_IN = (
    "import sys\nfrom pathlib import Path\n\nsys.path.insert(0, str(Path(__file__).parents[1] / '{}'))\n\nfrom util import fetch_rate\n"
)
MORE = LIB.replace("def keep", "def more")
#: A helper that is deleted: what was there, what the change does, and the lines that break unless something outside gives the module, by its name.
HELPERS = {
    "beside a script": ({"jobs/util.py": LIB, "jobs/run.py": RUNS_UTIL}, {}, {"jobs/run.py": (1, 5)}, "util"),
    "at the top": ({"util.py": LIB, "run.py": RUNS_UTIL}, {}, {"run.py": (1, 5)}, "util"),
    "by its module": ({"jobs/util.py": LIB, "jobs/run.py": "import util\n\nutil.fetch_rate(1)\n"}, {}, {"jobs/run.py": (3,)}, "util"),
    "another folder has one of its own": (
        {"jobs/util.py": LIB, "jobs/run.py": RUNS_UTIL, "desk/util.py": MORE, "desk/run.py": "from util import more\n"}, {}, {"jobs/run.py": (1, 5)}, "util"
    ),
    "a test looks in its folder": ({"jobs/util.py": LIB, "tests/test_util.py": LOOKS_IN.format("jobs")}, {}, {"tests/test_util.py": (6,)}, "util"),
    "a folder goes whole": (
        {"api/kit/util.py": LIB, "api/kit/__init__.py": "", "api/run.py": RUNS_UTIL.replace("util", "kit.util")}, {"api/kit/__init__.py": None}, {"api/run.py": (1, 5)}, "kit.util"
    ),
    "the script looks where another one is": ({"jobs/util.py": LIB, "jobs/run.py": LOOKS_IN.format("vendor"), "vendor/util.py": LIB}, {}, {}, ""),
    "a package takes its place": (
        {"jobs/util.py": LIB, "jobs/run.py": RUNS_UTIL}, {"jobs/util/__init__.py": "from .core import *\n", "jobs/util/core.py": LIB}, {}, ""
    ),
    "a module that is built takes its place": ({"jobs/util.py": LIB, "jobs/run.py": RUNS_UTIL}, {"jobs/util.pyx": LIB}, {}, ""),
}  # fmt: skip


@pytest.mark.parametrize(("before", "change", "lines", "module"), HELPERS.values(), ids=HELPERS)
def test_who_imports_a_helper_that_is_deleted_is_told_what_it_hangs_on(tmp_path, before, change, lines, module):
    """Python can find an installed package of that name now, and nothing in a project says that there is none: a warning with the line, and no error."""
    file = next(iter(before))
    report = _impact(tmp_path, before, {file: None, **change})
    unless = f", unless something outside the repository gives `{module}`"
    unclear = [
        ref for x in report["removed"] if x["file_path"] == file and x["name"] == "fetch_rate" for ref in x["unclear"] if "where" in ref
    ]
    assert {ref["file_path"]: tuple(ref["lines"]) for ref in unclear} == lines and {ref["where"] for ref in unclear} <= {unless}
    found = review(tmp_path / "repo", "HEAD~1..HEAD")
    told = [f for f in found.findings if f.rule == "removed-still-referenced" and any(e.path in ("run.py", *before) for e in f.evidence)]
    assert {f.severity for f in told} == ({"warning"} if lines else set()), [f.title for f in told]
    for path, (first, *_) in lines.items():
        says = f"`fetch_rate` went with {file}: {path}:{first} breaks{unless}"
        assert says in [f.title for f in told] and any(says in note for note in from_graph(found, with_model=True)[1])
        assert f"{path}:" in render_markdown(report) and unless in render_markdown(report)


def _said_of(report: dict, file: str, user: str, line: int) -> str | None:
    """What ``diff-impact`` says of a line of *user* that has the name that *file* lost."""
    of = [x for x in report["removed"] if x["file_path"] == file]
    said = {kind: [x for each in of for x in each[key]] for kind, key in (("broken", "referenced_by"), ("unclear", "unclear"))}
    return next((kind for kind, refs in said.items() if any(x["file_path"] == user and line in x["lines"] for x in refs)), None)


def _is_reviewed(tmp_path, user: str, line: int) -> bool:
    return any((e.path, e.line) == (user, line) for f in review(tmp_path / "repo", "HEAD~1..HEAD").findings for e in f.evidence)


PAYS, ADDS = "    def pay(self):\n        return 1\n\n", "    def add(self):\n        return 2\n"
TILL = "from lib.shop import Cart\n\n\nclass Till(Cart):\n    def pay(self):\n        return 3\n"
OF_TWO = "try:\n    from .fast import Cart\nexcept ImportError:\n    from .cart import Cart\n"
#: What stands before the method in lib/shop.py and, without the method, in lib/shop/cart.py; the other new files; whether it surely breaks.
SPLITS = {
    "plain": ("class Cart:\n", {}, True),
    "a class below has one of its own": ("class Cart:\n", {"app/till.py": TILL}, True),
    "a class of a library above": ("from threading import Thread\n\n\nclass Cart(Thread):\n", {}, False),
    "one of two classes": ("class Cart:\n", {"lib/shop/__init__.py": OF_TWO, "lib/shop/fast.py": f"class Cart:\n{ADDS}"}, False),
}


@pytest.mark.parametrize(("head", "others", "sure"), SPLITS.values(), ids=SPLITS)
def test_a_method_that_a_class_lost_on_its_way_to_another_file_breaks_its_users(tmp_path, head, others, sure):
    user = "from lib import shop\n\n\ndef bill():\n    return shop.Cart().pay()\n\n\ndef more():\n    return shop.Cart().add()\n"
    parts = {"lib/shop/__init__.py": "from .cart import Cart\n", "lib/shop/cart.py": f'"""The cart."""\n\n\n{head}{ADDS}', **others}
    _check_split(tmp_path, {"app/bill.py": user, "lib/shop.py": head + PAYS + ADDS}, parts, sure=sure)


def test_a_method_that_a_class_above_lost_on_its_way_to_another_file_breaks_its_users(tmp_path):
    """The package does not give that class itself."""
    user = "from lib import shop\n\n\ndef bill():\n    return shop.Cart().pay()\n"
    cart = f"class Cart(_Base):\n{ADDS}"
    parts = {
        "lib/shop/__init__.py": "from .cart import Cart\n",
        "lib/shop/base.py": "class _Base:\n    size = 1\n",
        "lib/shop/cart.py": f"from .base import _Base\n\n\n{cart}",
    }
    _check_split(tmp_path, {"app/bill.py": user, "lib/shop.py": f"class _Base:\n    size = 1\n\n{PAYS}\n{cart}"}, parts, sure=True)


def _check_split(tmp_path, base: dict[str, str], parts: dict[str, str], *, sure: bool) -> None:
    """Both commands name the call of ``pay`` on line 5, and nothing else."""
    report = _impact(tmp_path, base, {"lib/shop.py": None, **parts})
    broken = [(x["name"], ref["file_path"], line) for x in report["removed"] for ref in x["referenced_by"] for line in ref["lines"]]
    call = [("pay", "app/bill.py", 5)]
    assert (broken, _unclear(report)) == ((call, []) if sure else ([], call))
    findings = [f for f in review(tmp_path / "repo", "HEAD~1..HEAD").findings if f.rule == "removed-still-referenced"]
    assert [(e.path, e.line) for f in findings for e in f.evidence] == [("app/bill.py", 5)]


def test_a_function_removed_from_a_file_that_is_renamed_breaks_its_neighbour(tmp_path):
    rest = "\n\ndef local(x):\n    return fetch_rate(x)\n\n\nclass Mine(Rule):\n    def bill(self, x):\n        return self.apply_rule(x)\n"
    report = _impact(tmp_path, {"lib/core.py": LIB + rest}, {"lib/core.py": None, "lib/kernel.py": GONE + rest})
    assert _broken(report) == {"local": ["fetch_rate"], "bill": ["apply_rule"]}


@pytest.mark.parametrize(
    ("key", "value"), [("color.ui", "always"), ("color.grep", "always"), ("grep.column", "true"), ("diff.noprefix", "true")]
)
def test_the_users_git_settings_change_no_answer(tmp_path, monkeypatch, key, value):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", key)
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", value)
    report = _impact(tmp_path, {"app/bill.py": FUNCTION_USERS["from import"]}, {})
    assert _broken(report) == {"bill": ["fetch_rate"]} and [f["path"] for f in report["files"]] == ["lib/core.py"]


@pytest.mark.parametrize(
    ("core", "note"),
    [
        (GONE + "\n\ndef broken(:\n", "could not read it"),
        (LIB + "\n\nprint(2)\n", "code outside every function and class changed in lib/core.py"),
        (LIB + "\n\nRATE = 2\n", ""),
        (LIB + "\n\n# RATE = 2\n", ""),
        ("import os\n\n\n" + LIB, ""),
    ],
    ids=["a syntax error", "a line that runs on import", "a new constant that nobody reads", "a comment", "an import"],
)
def test_what_the_symbols_do_not_show_is_said(tmp_path, capsys, core, note):
    report = _impact(tmp_path, {}, {"lib/core.py": core})
    text = "".join(report["notes"])
    assert (note in text) if note else not text
    render_report(Out(color=False), report, 5)
    assert ("Note:" in capsys.readouterr().out) is bool(note) and note in render_markdown(report)


# -- TypeScript ----------------------------------------------------------------------------------------------------


def test_a_removed_typescript_function_is_named_where_it_is_still_used(tmp_path):
    class NoGraph:
        def query(self, sql, params=None):
            return [["src/a.ts"], ["src/b.ts"]] if "'File'" in sql else []

    root = tmp_path / "repo"
    write_repo(
        root,
        {
            "src/a.ts": "export function keep() { return 1; }\nexport function legacyRate() { return 1; }\n",
            "src/b.ts": "import {legacyRate} from './a';\n// legacyRate is old\nexport function bill() { return legacyRate(); }\n",
        },
    )
    git(root, "commit", "-q", "-m", "base")
    write_repo(root, {"src/a.ts": "export function keep() { return 1; }\n"})
    git(root, "commit", "-q", "-am", "head")
    diff = range_diff(root, "HEAD~1..HEAD")
    (gone,) = touched_symbols(root, diff).removed
    uses = removed_uses(NoGraph(), root, diff, [gone])[gone.id]
    assert [(u.path, u.line, u.verdict) for u in uses] == [("src/b.ts", 1, Verdict.BROKEN), ("src/b.ts", 3, Verdict.BROKEN)]


@pytest.mark.parametrize("name", ["fetch", "grab"])
def test_a_name_that_no_typescript_file_declares_any_more_may_be_the_platforms(tmp_path, name):
    """``fetch`` has another definition in every browser. That ``grab`` has none, no file of the project says."""

    class Graph:
        def query(self, sql, params=None):
            return [["src/a.ts"]] if "'File'" in sql else []

    root = tmp_path / "repo"
    use = f"export function load() {{ return {name}('x'); }}\n"
    write_repo(root, {"src/a.ts": f"function {name}(u: string) {{ return u; }}\n{use}"})
    git(root, "commit", "-q", "-m", "base")
    write_repo(root, {"src/a.ts": use})
    git(root, "commit", "-q", "-am", "head")
    diff = range_diff(root, "HEAD~1..HEAD")
    (gone,) = touched_symbols(root, diff).removed
    assert [(u.line, u.verdict) for u in removed_uses(Graph(), root, diff, [gone])[gone.id]] == [(1, Verdict.UNCLEAR)]


def test_a_use_of_a_removed_name_is_direct_whatever_surer_path_also_reaches_it(tmp_path):
    bill = "from lib.core import Rule, keep\n\n\ndef mid(x):\n    return keep(x)\n\n\ndef bill(rule: Rule):\n    return rule.apply_rule(mid(1))\n"
    report = _impact(tmp_path, {"app/bill.py": bill}, {"lib/core.py": GONE.replace("return x", "return x + 1", 1)})
    (row,) = (r for r in report["outside_callers"] if r["name"] == "bill")
    assert (row["depth"], row["via"], row["confidence"]) == (1, "REMOVED", 1.0)
    assert set(row["reaches"]) == {"apply_rule", "keep"}
