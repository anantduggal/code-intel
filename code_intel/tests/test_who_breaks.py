"""Who uses a changed function is said to break only where something that they rely on changed, with the reason. Each case is a two-commit
repository with a graph built at its head by the command line."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from code_intel.cli_graph.queries import impact_data
from code_intel.mcp.tools.diff_impact import format_diff_impact
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.pr import bases
from code_intel.pr.commands import failures
from code_intel.pr.markdown import render_markdown
from code_intel.pr.report import build_report
from code_intel.review.made_constructor import brings_nothing
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_changed_fields import SPEC, _changed
from code_intel.tests.test_tier_rule import _built

GO_MOD = {"go.mod": "module shop\n\ngo 1.22\n"}
CARGO = {"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": "pub mod price;\npub mod pay;\n"}
#: By language: the files, the file that changes, and what is written in it for another body, one parameter more, and an ``async`` or another result
LANGUAGES: dict[str, tuple[dict[str, str], str, tuple[str, str], tuple[str, str], tuple[str, str]]] = {
    "python": (
        {
            "price.py": "def price(n, rate=2):\n    return n * rate\n",
            "pay.py": "from price import price\n\n\ndef pay():\n    return price(3)\n\n\ndef gives_all():\n    return price(3, 'eur', rate=4)\n\n\n"
            "def spreads(row):\n    return price(*row)\n\n\ndef hands_on(xs):\n    return map(price, xs)\n",
        },
        "price.py",
        ("n * rate", "n + rate"),
        ("(n, rate=2)", "(n, currency, rate=2)"),
        ("def price", "async def price"),
    ),
    "typescript": (
        {
            "price.ts": "export function price(n: number): number {\n  return n * 2;\n}\n",
            "pay.ts": 'import { price } from "./price";\n\nexport function pay() {\n  return price(3);\n}\n\n'
            "export function handsOn(xs: number[]) {\n  return xs.map(price);\n}\n",
        },
        "price.ts",
        ("n * 2", "n * 3"),
        ("(n: number)", "(n: number, currency: string)"),
        ("export function", "export async function"),
    ),
    "go": (
        {
            **GO_MOD,
            "price/price.go": "package price\n\nfunc Price(n int) int {\n\treturn n * 2\n}\n",
            "pay.go": 'package shop\n\nimport "shop/price"\n\nfunc pay() int { return price.Price(3) }\n\nfunc handsOn() func(int) int { return price.Price }\n',
        },
        "price/price.go",
        ("n * 2", "n * 3"),
        ("(n int)", "(n int, currency string)"),
        (") int {", ") (int, error) {"),
    ),
    "rust": (
        {
            **CARGO,
            "src/price.rs": "pub fn price(n: i32) -> i32 {\n    n * 2\n}\n",
            "src/pay.rs": "use crate::price::price;\n\npub fn pay() -> i32 {\n    price(3)\n}\n",
        },
        "src/price.rs",
        ("n * 2", "n * 3"),
        ("(n: i32)", "(n: i32, currency: &str)"),
        ("pub fn", "pub async fn"),
    ),
}


#: Why ``pay`` breaks where ``price`` takes one parameter more
REASONS = {
    "python": "`price`: missing required argument 'currency'",
    "typescript": "`price`: it takes 2 arguments now, and this gives 1",
    "go": "`Price`: Go refuses this call: it is `(n int, currency string) int` now",
    "rust": "`price`: it takes 2 arguments now, and this gives 1",
}


def _users(report: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """The tier of each direct user, and why."""
    return {row["name"]: (tier, row["why"]) for tier, rows in report["tiers"].items() for row in rows if row["depth"] == 1}


def _red(report: dict[str, Any]) -> list[str]:
    return failures(report, ("will-break-outside",))


@pytest.mark.parametrize("language", LANGUAGES)
def test_nobody_breaks_where_only_the_body_changed(tmp_path: Path, language: str) -> None:
    files, path, body, _, _ = LANGUAGES[language]
    adapter, report = _changed(tmp_path, files, path, body)
    users = _users(report)
    assert users["pay"] == ("uses_it", "") and {tier for tier, _ in users.values()} == {"uses_it"}
    assert _red(report) == []
    reply = format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "", include=["all"])
    assert "WILL BREAK" not in reply and "USE IT DIRECTLY" in reply
    page = render_markdown(report)
    assert "may behave differently" in page and "🔴 0 will break" in page


@pytest.mark.parametrize("language", LANGUAGES)
def test_who_uses_what_has_other_parameters_or_another_result_is_told_what_changed(tmp_path: Path, language: str) -> None:
    files, path, _, parameters, result = LANGUAGES[language]
    _, report = _changed(tmp_path / "parameters", files, path, parameters)
    users = _users(report)
    assert users["pay"] == ("will_break", REASONS[language])
    assert _red(report)[0].startswith("1 callers outside the diff that will break")
    for name in {"hands_on", "handsOn"} & users.keys():
        assert users[name][0] == "may_not_fit" and "its parameters changed" in users[name][1]
    _, report = _changed(tmp_path / "result", files, path, result)
    if language == "go":  # it says itself how many results it takes
        assert _users(report)["pay"] == ("will_break", "`Price`: Go refuses this call: it is `(n int) (int, error)` now")
        assert _users(report)["handsOn"] == ("may_not_fit", "`Price`: its return type changed")
        return
    assert {tier for tier, _ in _users(report).values()} == {"may_not_fit"} and "`async` is new" in _users(report)["pay"][1]
    assert _red(report) == []


@pytest.mark.parametrize("given", ["-1", "!n", "*n"])
def test_a_rust_call_with_a_sign_in_front_of_its_argument_is_judged(tmp_path: Path, given: str) -> None:
    files, path, _, parameters, _ = LANGUAGES["rust"]
    pay = {"src/pay.rs": files["src/pay.rs"].replace("pay()", "pay(n: &i32)").replace("price(3)", f"price({given})")}
    _, report = _changed(tmp_path, files | pay, path, parameters)
    assert _users(report)["pay"] == ("will_break", REASONS["rust"])


def test_python_reads_each_call_and_says_why_it_breaks(tmp_path: Path) -> None:
    files, path, _, parameters, _ = LANGUAGES["python"]
    adapter, report = _changed(tmp_path, files, path, parameters)
    users = _users(report)
    assert users == {
        "pay": ("will_break", "`price`: missing required argument 'currency'"),
        "gives_all": ("may_not_fit", users["gives_all"][1]),  # it was wrong before, too: nobody knows what it wants
        "spreads": ("may_not_fit", "`price`: its parameters changed, and what this call spreads is not known"),
        "hands_on": ("may_not_fit", "`price`: its parameters changed"),
    }
    assert _red(report) == ["1 callers outside the diff that will break, and 3 that nobody can tell to fit"]
    for answer in (format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "", include=["all"]), render_markdown(report)):
        assert "missing required argument 'currency'" in answer


def _python(tmp_path: Path, before: str, after: str, use: str) -> tuple[str, str]:
    files = {"lib.py": f"class Box:\n    {before}\n        return 1\n", "use.py": f"from lib import Box\n\n\ndef use(b: Box):\n    {use}\n"}
    _, report = _changed(tmp_path, files, "lib.py", (f"    {before}\n", f"    {after}\n"))
    return _users(report)["use"]


@pytest.mark.parametrize(
    ("before", "after", "use", "tier", "why"),
    [
        ("def fill(self, n):", "def fill(self, n, m=0):", "return b.fill(1)", "uses_it", ""),
        ("def fill(self, n, m=0):", "def fill(self, n):", "return b.fill(1)", "uses_it", ""),
        ("def fill(self, n, m=0):", "def fill(self, n):", "return b.fill(1, m=2)", "will_break", "unexpected keyword argument 'm'"),
        ("def fill(self, n, m=0):", "def fill(self, n, m=5):", "return b.fill(1)", "uses_it", ""),
        (
            "def fill(self, n, m):",
            "def fill(self, m, n):",
            "return b.fill(1, 2)",
            "may_not_fit",
            "what this call gives for `n` goes to `m` now",
        ),
        ("def fill(self, n, m):", "def fill(self, m, n):", "return b.fill(m=1, n=2)", "uses_it", ""),
        ("def fill(self, n: int):", "def fill(self, n: str):", "return b.fill(1)", "may_not_fit", "its type of a parameter changed"),
        ("def fill(self, n=0):", "def fill(self):", "kept = Box.fill\n    return kept(b)", "may_not_fit", ""),
        (
            "def fill(self):",
            "def fill(self, n):",
            "kept = Box.fill\n    return kept(b)",
            "will_break",
            "missing required argument 'n'",
        ),
        ("def fill(self, n=0):", "def fill(self):", "kept = Box().fill\n    return kept(1)", "will_break", "1 were given"),
        (
            "@classmethod\n    def fill(cls, n=0):",
            "@classmethod\n    def fill(cls):",
            "kept = Box.fill\n    return kept(1)",
            "will_break",
            "1 were given",
        ),
        (
            "@staticmethod\n    def fill(n=0):",
            "@staticmethod\n    def fill():",
            "kept = Box.fill\n    return kept(1)",
            "will_break",
            "1 were given",
        ),
        ("def fill(self):", "@property\n    def fill(self):", "return b.fill()", "will_break", "it is a property now"),
        ("@property\n    def fill(self):", "def fill(self):", "return b.fill", "will_break", "it is no property any more"),
        ("def fill(self):", "@staticmethod\n    def fill():", "return b.fill()", "may_not_fit", "its decorators"),
        ("def fill(self) -> int:", "def fill(self) -> str:", "return b.fill()", "may_not_fit", "its return type changed"),
        ("def fill(self):", "def fill(self):\n        yield 0", "return b.fill()", "may_not_fit", "it is a generator now"),
        ("def fill(self):", "def fill(self):\n        later = lambda: (yield)", "return b.fill()", "uses_it", ""),
    ],
)
def test_a_python_method_and_who_calls_it(tmp_path: Path, before: str, after: str, use: str, tier: str, why: str) -> None:
    said = _python(tmp_path, before, after, use)
    assert said[0] == tier and why in said[1], said


@pytest.mark.parametrize(
    ("use", "caller", "tier"),
    [
        ("kept = lib.Box.fill\n\ndef use(b):\n    return kept(b)\n", "use", "uses_it"),
        (
            "def use(b):\n    kept = lib.Box.fill\n    def inside():\n        return kept(b)\n    return inside()\n",
            "inside",
            "uses_it",
        ),
        (
            "def use(b: lib.Box, choose):\n    kept = lib.Box.fill if choose else b.fill\n    return kept(b)\n",
            "use",
            "may_not_fit",
        ),
        (
            "def use(b: lib.Box, choose):\n    kept = lib.Box.fill\n    if choose:\n        kept = b.fill\n    return kept(b)\n",
            "use",
            "may_not_fit",
        ),
        (
            "def use(b: lib.Box):\n    kept = lib.Box.fill\n    kept = b.fill\n    return kept(1)\n",
            "use",
            "will_break",
        ),
    ],
)
def test_where_a_kept_method_gets_its_receiver(tmp_path: Path, use: str, caller: str, tier: str) -> None:
    files = {
        "lib.py": "class Box:\n    def fill(self, n=0):\n        return 1\n",
        "use.py": f"import lib\n\n{use}",
    }
    _, report = _changed(tmp_path, files, "lib.py", ("fill(self, n=0)", "fill(self)"))
    assert _users(report)[caller][0] == tier


def test_a_kept_method_breaks_when_neither_binding_fits(tmp_path: Path) -> None:
    caller = "def use(b: Box, choose):\n    kept = Box.fill if choose else b.fill\n    return kept(b)\n"
    before = "class Box:\n    def fill(self, n=0):\n        return 1\n"
    old, new = "fill(self, n=0)", "fill(self, n, extra)"
    for choose in (True, False):
        scope: dict[str, Any] = {}
        exec(before + caller, scope)
        assert scope["use"](scope["Box"](), choose) == 1
        exec(before.replace(old, new) + caller, scope)
        with pytest.raises(TypeError, match="extra"):
            scope["use"](scope["Box"](), choose)

    files = {"lib.py": before, "use.py": f"from lib import Box\n\n{caller}"}
    _, report = _changed(tmp_path, files, "lib.py", (old, new))
    assert _users(report)["use"] == ("will_break", "`fill`: missing required argument 'extra'")


@pytest.mark.parametrize(("before", "after", "tier"), [(", n=0", "", "uses_it"), ("", ", n", "will_break")])
def test_a_kept_init_takes_the_receiver_from_the_call(tmp_path: Path, before: str, after: str, tier: str) -> None:
    files = {
        "lib.py": f"class Box:\n    def __init__(self, path{before}):\n        self.path = path\n",
        "use.py": "from lib import Box\n\nkept = Box.__init__\n\ndef use(box):\n    kept(box, 'here')\n",
    }
    _, report = _changed(tmp_path, files, "lib.py", (f"self, path{before})", f"self, path{after})"))
    assert _users(report)["use"][0] == tier


@pytest.mark.parametrize("after", ["self", "self, n, extra"])
def test_a_constructor_kept_in_a_name_still_supplies_the_instance(tmp_path: Path, after: str) -> None:
    files = {
        "lib.py": "class Box:\n    def __init__(self, n=0):\n        self.n = n\n",
        "use.py": (
            "try:\n    from lib import Box\nexcept ImportError:\n    Box = None\n"
            "\ndef imported():\n    return Box(1)\n"
            "\ndef unpacked():\n    first, second = Box, object\n    return first(1)\n"
        ),
    }
    _, report = _changed(tmp_path, files, "lib.py", ("self, n=0", after))
    users = _users(report)
    assert {users[name][0] for name in ("imported", "unpacked")} == {"will_break"}


def test_a_method_from_a_field_or_loop_item_stays_bound(tmp_path: Path) -> None:
    files = {
        "lib.py": "class Box:\n    def fill(self, n=0):\n        return n\n",
        "use.py": (
            "from lib import Box\n\nclass Shelf:\n    def __init__(self):\n        self.box = Box()\n"
            "\n    def from_field(self):\n        kept = self.box.fill\n        return kept(1)\n"
            "\ndef in_loop(boxes: list[Box]):\n    for box in boxes:\n        kept = box.fill\n        kept(1)\n"
        ),
    }
    _, report = _changed(tmp_path, files, "lib.py", ("fill(self, n=0)", "fill(self)"))
    users = _users(report)
    assert {users[name][0] for name in ("from_field", "in_loop")} == {"will_break"}


def test_a_kept_method_binds_only_the_parameter_it_actually_gets(tmp_path: Path) -> None:
    files = {
        "lib.py": "class Box:\n    def fill(self, n: int = 1):\n        return 1\n",
        "use.py": (
            "from lib import Box\n\nkept = Box.fill\n"
            "\ndef leaves_default(box):\n    return kept(box)\n"
            "\ndef gives_parameter(box):\n    return kept(box, 1)\n"
        ),
    }
    _, report = _changed(tmp_path, files, "lib.py", ("n: int", "n: str"))
    users = _users(report)
    assert users["leaves_default"] == ("uses_it", "")
    assert users["gives_parameter"] == ("may_not_fit", "`fill`: its type of a parameter changed")


#: By the form of a call: a file that declares something, and one that uses it. ``PARAMETERS`` and ``CALL`` stand for what a row says.
READ = {
    "ts": (
        "export function pricePARAMETERS: number { return 1; }\n",
        'import { price } from "./lib";\n\nexport function use(...row: number[]) {\n  return CALL;\n}\n',
    ),
    "method.ts": (
        "export class Box { fillPARAMETERS { return 1; } }\n",
        'import { Box } from "./lib";\n\nexport function use(b: Box) {\n  return CALL;\n}\n',
    ),
    "interface.ts": (
        "export interface Box {\n  fillPARAMETERS: number;\n}\n",
        'import { Box } from "./lib";\n\nexport function use(b: Box) {\n  return CALL;\n}\n',
    ),
    "member.ts": (
        "export interface Box {\n  fill: PARAMETERS => number;\n}\n",
        'import { Box } from "./lib";\n\nexport function use(b: Box) {\n  return CALL;\n}\n',
    ),
    "new.ts": (
        "export class Box { constructorPARAMETERS {} }\n",
        'import { Box } from "./lib";\n\nexport function use() {\n  return CALL;\n}\n',
    ),
    "js": (
        "export function pricePARAMETERS { return n; }\n",
        'import { price } from "./lib.js";\n\nexport function use() {\n  return CALL;\n}\n',
    ),
    "rs": (
        "pub struct Cart;\n\nimpl Cart {\n    pub fn fillPARAMETERS -> i32 { 1 }\n}\n",
        "use crate::lib_::Cart;\n\npub fn use_(c: Cart) -> i32 {\n    CALL\n}\n",
    ),
    "new.java": ("class Shop {\n  ShopPARAMETERS {}\n}\n", "class Use {\n  Object use() {\n    return CALL;\n  }\n}\n"),
    "java": ("class Shop {\n  static int pricePARAMETERS { return 1; }\n}\n", "class Use {\n  int use() {\n    return CALL;\n  }\n}\n"),
}
CALLS = [
    ("ts", "(n: number, m: number)", "(n: number)", "price(1, 2)", "will_break", "it takes 1 argument now, and this gives 2"),
    ("ts", "(n: number, m = 2)", "(n: number)", "price(1)", "uses_it", ""),
    ("ts", "(n: number)", "(n: number, m?: number)", "price(1)", "uses_it", ""),
    ("ts", "(n: number, m = 2)", "(n: number, m: number)", "price(1)", "will_break", "it takes 2 arguments now, and this gives 1"),
    ("ts", "(n: number)", "(n: number, ...m: number[])", "price(1)", "uses_it", ""),
    ("ts", "(n: number)", "(n: string)", "price(1)", "may_not_fit", "the type of `n` changed"),
    (
        "ts",
        "(from: number, to: number)",
        "(to: number, from: number)",
        "price(1, 2)",
        "may_not_fit",
        "what this call gives for `from` goes to `to` now",
    ),
    ("ts", "(n: number)", "(n: number, m: void)", "price(1)", "may_not_fit", "may be nothing"),
    ("ts", "(n: number)", "(n: number, m: number)", "price(...row)", "may_not_fit", "what this call spreads"),
    ("ts", "(n: number)", "(n: number, m: number)", "price.call(null, 1)", "may_not_fit", "without calling it"),
    ("method.ts", "(n: number)", "(n: number, m: number)", "b?.fill(1)", "will_break", "takes 2 arguments now"),
    ("interface.ts", "(n: number)", "(n: number, m: number)", "b.fill(1)", "will_break", "takes 2 arguments now"),
    ("new.ts", "(n: number)", "(n: number, m: number)", "new Box(1)", "will_break", "takes 2 arguments now"),
    ("member.ts", "(n: number)", "(n: number, m: number)", "b.fill(1)", "will_break", "takes 2 arguments now"),
    ("js", "(n)", "(n, limit)", "price(1)", "may_not_fit", "JavaScript runs it all the same"),
    ("ts", "()", "(n: number)", "price(1)", "uses_it", ""),
    ("js", "()", "(n)", "price(1)", "may_not_fit", "argument 1 of this call had no parameter before, and goes to `n` now"),
    ("js", "()", "({ n })", "price({ n: 1 })", "may_not_fit", "had no parameter before, and has one now"),
    ("js", "(n)", "(n, limit)", "price(1, 2)", "may_not_fit", "argument 2 of this call had no parameter before"),
    ("rs", "(&self)", "(&self, n: i32)", "c.fill(1)", "uses_it", ""),
    ("rs", "(&self, n: i32)", "(&self, n: i32, m: i32)", "c.fill(1)", "will_break", "it takes 2 arguments now, and this gives 1"),
    ("rs", "(&self, n: i32)", "(&self, n: i32, m: i32)", "Cart::fill(&c, 1)", "will_break", "it takes 2 arguments now, and this gives 1"),
    ("rs", "(&self, n: i32)", "(self, n: i32)", "c.fill(1)", "may_not_fit", "how it takes `self` changed"),
    ("rs", "(&self, n: i32)", "(&mut self, n: i32)", "c.fill(1)", "may_not_fit", "how it takes `self` changed"),
    ("rs", "(self, n: i32)", "(mut self, n: i32)", "c.fill(1)", "uses_it", ""),
    ("rs", "(self: Box<Self>, n: i32)", "(self: Box<Self>, count: i32)", "Box::new(c).fill(1)", "uses_it", ""),
    ("rs", "(self: Box<Self>, n: i32)", "(self: Box<Self>, n: i32, m: i32)", "Box::new(c).fill(1)", "will_break", "this gives 1"),
    ("rs", "(&self, n: i32)", "(&self, n: i64)", "c.fill(1)", "may_not_fit", "the type of `n` changed"),
    ("java", "(int n, String... more)", "(int n)", "Shop.price(1)", "uses_it", ""),
    ("java", "(int n)", "(int count)", "Shop.price(1)", "uses_it", ""),
    ("java", "(int n)", "(int n, String... more)", "Shop.price(1)", "uses_it", ""),
    ("java", "(int n)", "(int n, String more)", "Shop.price(1)", "will_break", "it takes 2 arguments now, and this gives 1"),
    (
        "java",
        "(int n, String... more)",
        "(int n, String[] more)",
        "Shop.price(1)",
        "will_break",
        "it takes 2 arguments now, and this gives 1",
    ),
    ("new.java", "(int n)", "(int n, String more)", "new Shop(1)", "will_break", "it takes 2 arguments now, and this gives 1"),
]


@pytest.mark.parametrize(("form", "before", "after", "call", "tier", "why"), CALLS)
def test_each_call_is_read_as_its_language_reads_it(
    tmp_path: Path, form: str, before: str, after: str, call: str, tier: str, why: str
) -> None:
    lib, use = READ[form]
    ending = form.rpartition(".")[2]
    names = {"rs": ("src/lib_.rs", "src/use_.rs"), "java": ("Shop.java", "Use.java")}.get(ending, (f"lib.{ending}", f"use.{ending}"))
    files = {names[0]: lib.replace("PARAMETERS", before), names[1]: use.replace("CALL", call)}
    files |= {"Cargo.toml": CARGO["Cargo.toml"], "src/lib.rs": "pub mod lib_;\npub mod use_;\n"} if ending == "rs" else {}
    _, report = _changed(tmp_path, files, names[0], (before, after))
    users = _users(report)
    said = users.get("use") or users["use_"]
    assert said[0] == tier and why in said[1], said


def test_a_go_project_that_keeps_its_modules_in_a_folder_is_read_too(tmp_path: Path) -> None:
    files, path, _, parameters, _ = LANGUAGES["go"]
    files = {
        **files,
        "vendor/modules.txt": "# example.com/x v1.0.0\n## explicit\nexample.com/x\n",
        "vendor/example.com/x/x.go": "package x\n",
    }
    _, report = _changed(tmp_path, files, path, parameters)
    assert _users(report)["pay"] == ("will_break", REASONS["go"])


def test_a_caller_that_the_same_diff_edits_breaks_only_where_its_call_was_not_put_right(tmp_path: Path) -> None:
    files, path, _, parameters, _ = LANGUAGES["typescript"]
    for name, edit, users in (
        ("put right", ("price(3)", 'price(\n    3,\n    "eur",\n  )'), {}),
        ("put right in another place", ("price(3)", "price(3, 'eur')"), {}),
        ("forgotten", ("  return price(3)", "  console.log(1);\n  return price(3)"), {"pay": ("will_break", REASONS["typescript"])}),
    ):
        root = tmp_path / name / "repo"
        write_repo(root, files)
        git(root, "commit", "-q", "-m", "base")
        now = {**files, path: files[path].replace(*parameters), "pay.ts": files["pay.ts"].replace(*edit)}
        report = build_report(_built(tmp_path / name, now), str(root), SPEC)
        assert {user: said for user, said in _users(report).items() if user == "pay"} == users


#: What looked like a change of the body alone, or like a call that fits: the files, the edit, the user, its tier and a part of the reason.
#: A row without a file name has ``lib`` and ``use`` in the language of its ending.
QUIET = {
    "py, dropped, given by its place": (
        "class Box:\n    def fill(self, n, m=0):\n        return n\n",
        "def use(b: Box):\n    return b.fill(1, 2)\n",
        ("n, m=0", "n"),
        "will_break",
        "takes 1 positional argument",
    ),
    "py, another one in its place": (
        "class Box:\n    def fill(self, n, m=0):\n        return n\n",
        "def use(b: Box):\n    return b.fill(1, 2)\n",
        ("m=0", "scale=0"),
        "may_not_fit",
        "for `m` goes to `scale` now",
    ),
    "py, called by its class": (
        "class Box:\n    def fill(self, n, m=0):\n        return n\n",
        "def use(b: Box):\n    return Box.fill(b, 1)\n",
        ("n, m=0", "n"),
        "uses_it",
        "",
    ),
    "py, a static method gets self": (
        "class Box:\n    @staticmethod\n    def fill(n):\n        return n\n",
        "def use(b: Box):\n    return b.fill(1)\n",
        ("    @staticmethod\n    def fill(n)", "    def fill(self, n)"),
        "may_not_fit",
        "its decorators",
    ),
    "py, a constructor is added": (
        "class Box:\n    size = 1\n",
        "def use():\n    return Box()\n",
        ("    size = 1\n", "    size = 1\n\n    def __init__(self, n):\n        self.n = n\n"),
        "will_break",
        "missing required argument 'n'",
    ),
    "py, a setter is gone": (
        "class Box:\n    @property\n    def size(self):\n        return 1\n\n    @size.setter\n    def size(self, n):\n        pass\n",
        "def use(b: Box):\n    b.size = b.size + 3\n",
        ("\n    @size.setter\n    def size(self, n):\n        pass\n", ""),
        "will_break",
        "it is a property without a setter now, and this sets it",
    ),
    "ts, a constructor is added": (
        "export class Box {\n  size = 1;\n}\n",
        "export function use() {\n  return new Box();\n}\n",
        ("  size = 1;\n", "  size = 1;\n  constructor(n: number) {}\n"),
        "will_break",
        "takes 1 argument now, and this gives 0",
    ),
    "py, a static method that lost its decorator": (
        "class Box:\n    @staticmethod\n    def fill(n):\n        return n\n",
        "def use(b: Box):\n    return b.fill(1)\n",
        ("    @staticmethod\n    def fill(n)", "    def fill(n)"),
        "will_break",
        "takes 0 positional argument",
    ),
    "py, a decorator that nobody knows": (
        "from app import retry\n\n\nclass Box:\n    @retry\n    def fill(self, n):\n        return n\n",
        "def use(b: Box):\n    return b.fill(1)\n",
        ("(self, n)", "(self, n, m)"),
        "may_not_fit",
        "a decorator says how it is called",
    ),
    "ts, a getter no more": (
        "export class Box {\n  get size() {\n    return 1;\n  }\n}\n",
        "export function use(b: Box) {\n  return b.size;\n}\n",
        ("  get size()", "  size()"),
        "will_break",
        "it is no property any more",
    ),
    "ts, an abstract method": (
        "export abstract class Box {\n  size = 1;\n  abstract fill(n: number): number;\n}\n",
        "export class Small extends Box {\n  fill(n: number) {\n    return n;\n  }\n}\nexport function use(b: Box) {\n  return b.fill(3);\n}\n",
        ("fill(n: number): number;", "fill(n: number, m: number): number;"),
        "may_not_fit",
        "",
    ),
    "ts, a getter": (
        "export class Box {\n  size() {\n    return 1;\n  }\n}\n",
        "export function use(b: Box) {\n  return b.size();\n}\n",
        ("  size()", "  get size()"),
        "will_break",
        "it is a property now",
    ),
    "rs, a tuple struct": (
        "pub struct Meters(pub f64);\n",
        "pub fn use_() -> Meters {\n    Meters(1.0)\n}\n",
        ("(pub f64)", "(pub f64, pub u8)"),
        "may_not_fit",
        "",
    ),
}


def _pair(ending: str, lib: str, use: str) -> tuple[dict[str, str], str]:
    """A file and one that uses it, and the name of the first."""
    if ending == "rs":
        return {
            **CARGO,
            "src/lib.rs": "pub mod lib_;\npub mod use_;\n",
            "src/lib_.rs": lib,
            "src/use_.rs": f"use crate::lib_::*;\n\n{use}",
        }, "src/lib_.rs"
    if ending == "py":
        return {"lib.py": lib, "use.py": f"from lib import Box\n\n\n{use}"}, "lib.py"
    return {"lib.ts": lib, "use.ts": f'import {{ Box }} from "./lib";\n\n{use}'}, "lib.ts"


@pytest.mark.parametrize("case", QUIET)
def test_a_break_is_not_taken_for_a_change_of_the_body(tmp_path: Path, case: str) -> None:
    lib, use, edit, tier, why = QUIET[case]
    files, path = _pair(case.partition(",")[0], lib, use)
    _, report = _changed(tmp_path, files, path, edit)
    users = _users(report)
    said = users.get("use") or users["use_"]
    assert said[0] == tier and why in said[1], said


def test_what_a_file_hands_to_another_one_is_compared_with_what_it_was_there(tmp_path: Path) -> None:
    """In Go a function moves to another file of its package, and nobody has to say so."""
    files = {
        **GO_MOD,
        "a.go": "package shop\n\nfunc price(n int) int { return n }\n",
        "b.go": "package shop\n\nfunc b() {}\n",
        "pay.go": "package shop\n\nfunc pay() int { return price(3) }\n",
    }
    for name, moved, said in (
        ("as it was", "func price(n int) int { return n }\n", ("uses_it", "")),
        (
            "with one more",
            "func price(n int, m int) int { return n }\n",
            ("will_break", "`price`: Go refuses this call: it is `(n int, m int) int` now"),
        ),
    ):
        root = tmp_path / name / "repo"
        write_repo(root, files)
        git(root, "commit", "-q", "-m", "base")
        report = build_report(
            _built(tmp_path / name, {**files, "a.go": "package shop\n", "b.go": f"package shop\n\nfunc b() {{}}\n\n{moved}"}),
            str(root),
            SPEC,
        )
        assert _users(report)["pay"] == said


ROUTES = """import express from "express";

const app = express();

app.get("/orders", (req, res) => {
  res.json({ total: 1 });
});

app.get("/items", (req, res) => {
  res.json({ count: 1 });
});
"""


@pytest.mark.parametrize(
    ("edit", "changed", "gone"),
    [
        (('app.get("/items"', 'app.get("/health", (req) => {\n  req.ok();\n});\n\napp.get("/items"'), 'app.get("/health")', []),
        (('app.get("/orders", (req, res) => {\n  res.json({ total: 1 });\n});\n\n', ""), "", ['app.get("/orders")']),
    ],
    ids=["one comes above", "the first one goes"],
)
def test_another_route_changes_none_of_those_that_stay(tmp_path: Path, edit: tuple[str, str], changed: str, gone: list[str]) -> None:
    page = 'export async function bill() {\n  const r = await fetch("/items");\n  return r.json();\n}\n'
    _, report = _changed(tmp_path, {"app.ts": ROUTES, "page.ts": page}, "app.ts", edit)
    assert [c["name"] for c in report["changed"]] == ([changed] if changed else [])
    assert [r["name"] for r in report["removed"]] == gone
    assert "bill" not in _users(report) and _red(report) == []


APP = """export function createApp(app: any) {
  app.get('/orders', (req, res) => {
    res.send(1);
  });
  return app;
}

export class Box {
  open(events: any) {
    events.on('a', () => {
      console.log(1);
    });
  }
}
"""


@pytest.mark.parametrize(
    ("edit", "holder"),
    [
        (("  return app;", "  app.get('/health', (req, res) => {\n    res.send('ok');\n  });\n  return app;"), "createApp"),
        (("(req, res) =>", "(req, res, next) =>"), "createApp"),
        (("(req, res) =>", "(req: any, res: any) =>"), "createApp"),
        (("(req, res) =>", "async (req, res) =>"), "createApp"),
        (("    events.on(", "    events.on('b', () => {\n      console.log(2);\n    });\n    events.on("), "open"),
    ],
    ids=["a route comes", "it takes next", "it gets types", "it is async", "a listener comes in a method"],
)
def test_who_has_a_function_without_a_name_written_in_it_fits_whatever_that_one_is(
    tmp_path: Path, edit: tuple[str, str], holder: str
) -> None:
    """Nothing else can say it, and the diff wrote it where it stands."""
    server = "import { createApp, Box } from './app';\n\nexport function start(app: any) {\n  createApp(app).listen(3000);\n  new Box().open(app);\n}\n"
    _, report = _changed(tmp_path, {"app.ts": APP, "server.ts": server}, "app.ts", edit)
    assert _users(report)[holder] == ("uses_it", "") and _red(report) == []


def test_who_has_a_value_that_is_made_with_it_sees_nothing_of_its_parameters(tmp_path: Path) -> None:
    """``log("x")`` is no call of ``createLogger``. That one stands at the top of the file, which uses it, and only it can break."""
    lib = "export function createLogger(name: string) {\n  return (text: string) => console.log(name, text);\n}\n"
    use = (
        'import { createLogger } from "./log";\n\nconst log = createLogger("a");\n\nexport function tells() {\n  log("x");\n}\n\n'
        'export const shout = log;\n\nexport const said = log("y");\n'
    )
    broken = ("will_break", "`createLogger`: it takes 2 arguments now, and this gives 1")
    for name, call, told in (("put right", '("a", 1)', ("uses_it", "")), ("forgotten", '("a")', broken)):
        root = tmp_path / name / "repo"
        write_repo(root, {"log.ts": lib, "use.ts": use})
        git(root, "commit", "-q", "-m", "base")
        now = {"log.ts": lib.replace("(name: string)", "(name: string, level: number)"), "use.ts": use.replace('("a")', call)}
        report = build_report(_built(tmp_path / name, now), str(root), SPEC)
        assert _users(report) == {**dict.fromkeys(("tells", "shout", "said"), ("uses_it", "")), "use.ts": told}, name
        assert len(_red(report)) == (told == broken), name


@pytest.mark.parametrize("value_first", [True, False], ids=["value first", "name first"])
@pytest.mark.parametrize(
    ("reads", "names", "told"),
    [
        ("log('x');", "xs.map(createLogger);", "may_not_fit"),  # tsc 5.8.3 takes it: ``map`` hands over the item and its index
        ("log('x');", "createLogger('a');", "will_break"),  # tsc: "Expected 2 arguments, but got 1"
        ("log('x', 1);", "createLogger('a');", "will_break"),  # the two that the other call gives do not count for it
        ("log('x');", "createLogger('b');\n  xs.map(createLogger);", "will_break"),
        ("const all = [...table];", "out.push(createLogger);", "may_not_fit"),
    ],
    ids=["what it gives", "and a call", "and a call that gives less", "a call and a name", "a list that holds it"],
)
def test_who_names_it_is_told_wherever_a_value_that_is_made_with_it_is_read(
    tmp_path: Path, reads: str, names: str, told: str, value_first: bool
) -> None:
    """One link stands for both lines, and it has to speak for the one that says ``createLogger``."""
    lines = (reads, names) if value_first else (names, reads)
    files = {
        "log.ts": "export function createLogger(name: string) {\n  return (text: string) => console.log(name, text);\n}\n",
        "use.ts": 'import { createLogger } from "./log";\n\nconst { log } = { log: createLogger("a") };\nconst table = [createLogger];\n\n'
        "export function tells(xs: string[], out: unknown[]) {\n  " + "\n  ".join(lines) + "\n}\n\n"
        "export function reads() {\n  " + reads + "\n}\n",
    }
    _, report = _changed(tmp_path, files, "log.ts", ("(name: string)", "(name: string, level: number)"))
    assert _users(report)["tells"][0] == told and _users(report)["reads"] == ("uses_it", "")


@pytest.mark.parametrize(
    ("holds", "body", "told"),
    [
        ('createLogger("a")', "return [log('x'), xs.map(createLogger)];", "may_not_fit"),
        ("createLogger", "log('x');\n  return xs.map(createLogger);", "will_break"),  # tsc: "Expected 2 arguments, but got 1"
    ],
    ids=["both on one line", "the value is the function itself"],
)
def test_what_is_called_there_is_what_the_value_holds(tmp_path: Path, holds: str, body: str, told: str) -> None:
    files = {
        "log.ts": "export function createLogger(name: string) {\n  return (text: string) => console.log(name, text);\n}\n",
        "use.ts": f'import {{ createLogger }} from "./log";\n\nconst {{ log }} = {{ log: {holds} }};\n\n'
        f"export function tells(xs: string[]) {{\n  {body}\n}}\n",
    }
    _, report = _changed(tmp_path, files, "log.ts", ("(name: string)", "(name: string, level: number)"))
    assert _users(report)["tells"][0] == told


@pytest.mark.parametrize(
    ("language", "path", "use"),
    [
        ("typescript", "run.ts", 'import { price } from "./price";\n\nconsole.log(price(3));\n'),
        ("typescript", "price.test.ts", 'import { price } from "./price";\n\ntest("two", () => {\n  expect(price(3)).toBe(6);\n});\n'),
        ("python", "run.py", "from price import price\n\nprint(price(3))\n"),
    ],
    ids=["a script", "a test", "python"],
)
def test_a_call_outside_every_function_breaks_as_any_other(tmp_path: Path, language: str, path: str, use: str) -> None:
    files, changed, body, parameters, _ = LANGUAGES[language]
    files = {changed: files[changed], path: use}
    _, report = _changed(tmp_path / "parameters", files, changed, parameters)
    assert _users(report) == {path: ("will_break", REASONS[language])}
    assert _red(report) == ["1 callers outside the diff that will break"] and path in render_markdown(report)
    _, report = _changed(tmp_path / "body", files, changed, body)
    assert _users(report) == {path: ("uses_it", "")} and _red(report) == [] and report["importers"] == []


def test_a_line_outside_every_function_gets_the_word_that_it_gets_inside_one(tmp_path: Path) -> None:
    """Nobody can tell what gets the function there. For the line inside a function the check stops; a file that hands on its functions where it is set
    up is in every project, and the check passes that one."""
    files = {
        "shop.ts": "export function list(req: any, res: any) {\n  res.send(1);\n}\n",
        "app.ts": 'import { list } from "./shop";\n\ndeclare const app: any;\n\napp.get("/orders", list);\n\n'
        'export function setUp() {\n  app.get("/orders", list);\n}\n',
    }
    _, report = _changed(tmp_path, files, "shop.ts", ("(req: any, res: any)", "(req: any, res: any, next: any)"))
    said = ("may_not_fit", "`list`: its parameters changed, and this names it without calling it")
    assert _users(report) == {"app.ts": said, "setUp": said} and report["importers"] == []
    assert _red(report) == ["1 callers outside the diff that nobody can tell to fit (1 more may not fit)"]


#: By language: the files, the file that changes, what is written in it, who may not fit then and in which lines, who uses it through ``total``, and
#: the files that have nothing but the import
OUTSIDE_FUNCTIONS: dict[str, tuple[dict[str, str], str, tuple[str, str], dict[str, list[int]], set[str], set[str]]] = {
    "python": (
        {
            "shop.py": "class Cart:\n    def __init__(self, n):\n        pass\n\n\ndef price(n):\n    return 2\n\n\ndef total(n):\n    return price(n)\n",
            "call.py": "from shop import price\n\nprice(1)\n",
            "script.py": 'from shop import price\n\nif __name__ == "__main__":\n    price(1)\n',
            "cart.py": "from shop import Cart\n\ncart = Cart(1)\n",
            "far.py": "from shop import total\n\ntotal(1)\n",
            "both.py": "from shop import price, total\n\ntotal(1)\n",
            "big.py": "from shop import Cart\n\n\nclass Big(Cart):\n    pass\n",
            "one.py": "from big import Big\nfrom shop import Cart\n\nbig = Big(1)\n",
            "only.py": "from shop import price\n",
        },
        "shop.py",
        ("n):\n        pass\n\n\ndef price(n)", "count):\n        pass\n\n\ndef price(amount)"),
        {"total": [11], "call.py": [3], "script.py": [4], "cart.py": [3], "one.py": [4]},
        {"far.py", "both.py"},
        {"only.py", "big.py"},
    ),
    "typescript": (
        {
            "shop.ts": "export function price(n: number) {\n  return n;\n}\n\nexport function total(n: any) {\n  return price(n);\n}\n",
            "call.ts": 'import { price } from "./shop";\n\nprice(1);\n',
            "shop.test.ts": 'import { price } from "./shop";\n\ndescribe("price", () => {\n  it("is one", () => {\n    price(1);\n  });\n});\n',
            "three.ts": 'import { price } from "./shop";\n\nexport const three = price(3);\n',
            "hand.ts": 'import { price } from "./shop";\n\ndeclare function register(f: unknown): void;\nregister(price);\n',
            "far.ts": 'import { total } from "./shop";\n\ntotal(1);\n',
            "only.ts": 'import { price } from "./shop";\n',
            "again.ts": 'import { price } from "./shop";\n\nexport default price;\n',
            "object.ts": 'import { price } from "./shop";\n\nexport default { price, methods: { price } };\n',
            "type.ts": 'import type { price } from "./shop";\n\nexport let how: typeof price;\n',
            "types.ts": 'export type { price } from "./shop";\n',
            "all.js": 'const { price } = require("./shop");\n\nmodule.exports = { price, cost: price };\nexports.price = price;\n',
        },
        "shop.ts",
        ("(n: number)", "(n: string)"),
        {"total": [6], "call.ts": [3], "shop.test.ts": [5], "three": [3], "hand.ts": [4], "object.ts": [3]},
        {"far.ts"},
        {"three.ts", "only.ts", "again.ts", "type.ts", "types.ts", "all.js"},
    ),
}


@pytest.mark.parametrize("language", OUTSIDE_FUNCTIONS)
def test_what_a_file_does_outside_every_function_counts_and_an_import_or_an_export_alone_does_not(tmp_path: Path, language: str) -> None:
    files, changed, edit, direct, further, apart = OUTSIDE_FUNCTIONS[language]
    _, report = _changed(tmp_path, files, changed, edit)
    rows = {row["name"]: row for row in report["tiers"]["may_not_fit"]}
    assert {name: [place[0] for place in row["called_at"]] for name, row in rows.items()} == direct
    assert {row["name"] for row in report["tiers"]["likely_affected"]} == further
    assert {row["name"] for row in report["outside_callers"] if row["tier"] == "may_not_fit"} == {*direct}
    assert {row["name"] for row in report["importers"]} == apart and "may_not_fit" not in {row["tier"] for row in report["importers"]}


def test_a_constant_and_its_file_are_one_user_also_where_the_call_breaks(tmp_path: Path) -> None:
    files, changed, _, parameters, _ = LANGUAGES["typescript"]
    files = {changed: files[changed], "three.ts": 'import { price } from "./price";\n\nexport const three = price(3);\n'}
    _, report = _changed(tmp_path, files, changed, parameters)
    assert _users(report) == {"three": ("will_break", REASONS["typescript"])}


OVERRIDDEN = (
    "export class Base {\n  total(n: number) {\n    return 1;\n  }\n}\n\nexport class Gift extends Base {\n  total(n: number) {\n    return 2;\n  }\n}\n\n"
    "export function pick(): Base {\n  return new Gift();\n}\n"
)


def test_a_constant_and_its_file_are_one_user_also_where_the_method_of_a_base_is_called(tmp_path: Path) -> None:
    use = 'import { Base, pick } from "./shop";\n\nconst base: Base = pick();\nexport const v = base.total(1);\n'
    _, report = _changed(tmp_path, {"shop.ts": OVERRIDDEN, "use.ts": use}, "shop.ts", ("return 2", "return 3"))
    assert [row["name"] for rows in report["tiers"].values() for row in rows] == ["v"]


@pytest.mark.parametrize(
    ("path", "text", "edit", "users"),
    [
        (
            "shop.py",
            "def retry(n, m=0):\n    return lambda f: f\n\n\n@retry(3)\ndef f():\n    pass\n\n\ndef g(x=retry(1)):\n    return x\n\n\n"
            "@retry(3, 1)\ndef fits():\n    pass\n",
            ("m=0", "m"),
            {**dict.fromkeys(("f", "g"), ("will_break", "`retry`: missing required argument 'm'")), "fits": ("uses_it", "")},
        ),
        (
            "shop.ts",
            "class Base {\n  constructor(n: number) {}\n}\n\nexport class Cart extends Base {}\n\nexport const cart = new Cart(1);\n",
            (" extends Base {}", " {}"),
            {"cart": ("will_break", "`Cart`: it has no constructor any more")},
        ),
        (
            "shop.ts",
            'export class Env {\n  static mode() {\n    return "dev";\n  }\n}\n\nexport const isDev = Env.mode() === "dev";\n',
            ("static mode", "static get mode"),
            {"isDev": ("will_break", "`mode`: it is a property now, and this calls what it gives")},
        ),
        (
            "shop.py",
            "class App:\n    def route(self, path):\n        return lambda f: f\n\n\nclass Site(App):\n    pass\n\n\napp = Site()\n\n\n"
            '@app.route("/")\ndef home():\n    pass\n',
            ("(App):\n    pass", "(App):\n    def route(self, path, name):\n        return lambda f: f"),
            {"home": ("will_break", "`route`: missing required argument 'name'")},
        ),
        (
            "shop.py",
            "def retry(n):\n    return lambda f: f\n\n\ndef outer():\n    @retry(3)\n    def inner():\n        pass\n\n    return inner\n",
            ("retry(n)", "retry(n, m)"),
            {
                "outer": ("will_break", "`retry`: missing required argument 'm'"),
                "inner": ("may_not_fit", "`retry`: its parameters changed"),
            },
        ),
    ],
    ids=[
        "a decorator and a default",
        "a class without its constructor",
        "a method that is a property now",
        "a method that is new",
        "not in a function",
    ],
)
def test_who_has_the_call_that_runs_when_the_file_is_loaded_breaks(
    tmp_path: Path, path: str, text: str, edit: tuple[str, str], users: dict[str, tuple[str, str]]
) -> None:
    """The call stands outside of every function, and its answer is what the symbol is made with: one user, and it has the reason."""
    _, report = _changed(tmp_path, {path: text}, path, edit)
    assert _users(report) == users and {row["name"] for row in report["outside_callers"]} == {*users}


@pytest.mark.parametrize(
    ("text", "edit"),
    [
        ("export enum Color {\n  Red,\n}\n", ("Red", "Blue")),
        (
            "export function price(n: number): number;\nexport function price(n: string): string;\nexport function price(n: any): any {\n  return n;\n}\n",
            ("return n", "return n + 1"),
        ),
    ],
    ids=["an enum", "overloads"],
)
def test_a_file_does_not_use_what_it_declares(tmp_path: Path, text: str, edit: tuple[str, str]) -> None:
    _, report = _changed(tmp_path, {"shop.ts": text}, "shop.ts", edit)
    assert report["outside_callers"] == report["importers"] == [row for rows in report["tiers"].values() for row in rows] == []


def test_a_file_is_judged_by_what_it_does_and_not_by_its_import_or_its_export(tmp_path: Path) -> None:
    """``price`` has one parameter more, ``cost`` and ``Gift.total`` have another body. ``near.ts`` and ``cart.ts`` only import ``price``; in
    ``also.ts`` the call fits, and what gets the function from there is told where it stands."""
    shop = (
        "export function price(n: number) {\n  return n;\n}\n\nexport function cost(n: number) {\n  return 1;\n}\n\n"
        "export class Cart {\n  total() {\n    return 3;\n  }\n}\n\nexport class Gift extends Cart {\n  total() {\n    return 5;\n  }\n}\n\n"
        "export function pick(): Cart {\n  return new Gift();\n}\n"
    )
    files = {
        "shop.ts": shop,
        "near.ts": 'import { cost, price } from "./shop";\n\ncost(1);\n',
        "cart.ts": 'import { Cart, pick, price } from "./shop";\n\nconst cart: Cart = pick();\ncart.total();\n',
        "also.ts": 'import { price } from "./shop";\n\nprice(1);\nexport default price;\n',
    }
    edited = shop.replace("n: number", "n: number, more?: string", 1).replace("return 1", "return 2").replace("return 5", "return 6")
    _, report = _changed(tmp_path, files, "shop.ts", (shop, edited))
    assert {row["name"]: tier for tier, rows in report["tiers"].items() for row in rows if row["kind"] == "File"} == {
        "near.ts": "uses_it",
        "also.ts": "uses_it",
        "cart.ts": "likely_affected",
    }
    assert report["importers"] == []


@pytest.mark.parametrize(
    ("now", "more", "right", "told"),
    [
        ("(n: string)", "", "", ("may_not_fit", "`constructor`: the type of `n` changed")),
        (
            "(n: number, m: number)",
            "new Big(2);\n",
            "new Big(2, 3);\n",
            ("will_break", "`constructor`: it takes 2 arguments now, and this gives 1"),
        ),
    ],
    ids=["another type", "one of two calls is put right"],
)
def test_a_file_that_builds_a_class_is_told_though_its_constant_is_only_likely_affected(
    tmp_path: Path, now: str, more: str, right: str, told: tuple[str, str]
) -> None:
    cart, use = (
        "export class Cart {\n  constructor(n: number) {}\n}\n",
        'import { Big } from "./big";\n\nexport const big = new Big(1);\n',
    )
    root = tmp_path / "repo"
    write_repo(
        root, {"cart.ts": cart, "big.ts": 'import { Cart } from "./cart";\n\nexport class Big extends Cart {}\n', "use.ts": use + more}
    )
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    after = {"cart.ts": cart.replace("(n: number)", now), "use.ts": use + right}
    assert _users(build_report(_built(tmp_path, after), str(root), SPEC))["use.ts"] == told


def test_a_call_that_the_diff_put_right_is_no_caller_outside_it(tmp_path: Path) -> None:
    """A file is outside the diff as long as one of its calls is, wherever else the diff touched it."""
    shop, call = "def price(n):\n    return n\n", "from shop import price\n\nprice(1)\nprice(2)\n"
    edits = {"right": call.replace("(1)", "(1, 'eur')").replace("(2)", "(2, 'eur')"), "half": call.replace("(1)", "(1, 'eur')")}
    outside = {}
    for name, edited in edits.items():
        root = tmp_path / name / "repo"
        write_repo(root, {"shop.py": shop, "call.py": call})
        git(root, "init", "-q")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "base")
        report = build_report(
            _built(tmp_path / name, {"shop.py": shop.replace("(n)", "(n, currency)"), "call.py": edited}), str(root), SPEC
        )
        outside[name] = [(row["name"], row["tier"]) for row in report["outside_callers"]]
    assert outside == {"right": [], "half": [("call.py", "will_break")]}


def test_a_line_that_the_grammar_cannot_read_hides_no_call_beside_it(tmp_path: Path) -> None:
    """``Box<out T>`` is TypeScript since 4.7, and tree-sitter's grammar does not know it."""
    box = "\nexport interface Box<out T> {\n  of: T;\n}\n"
    files, path, _, parameters, _ = LANGUAGES["typescript"]
    files = {path: files[path] + box, "pay.ts": files["pay.ts"] + box}
    _, report = _changed(tmp_path / "breaks", files, path, parameters)
    assert _users(report)["pay"] == ("will_break", REASONS["typescript"])
    _, report = _changed(tmp_path / "fits", files, path, ("(n: number)", "(n: number, currency?: string)"))
    assert _users(report)["pay"] == ("uses_it", "")


@pytest.mark.parametrize("ending", ["py", "ts"])
def test_a_table_that_gets_a_new_function_means_the_new_one(tmp_path: Path, ending: str) -> None:
    """The diff wrote the line that names it. Nobody used another one there before."""
    lib, use, new, entry = {
        "py": (
            "def add(n):\n    return n\n",
            "from lib import add\n\nTABLE = {\n    'add': add,\n}\n",
            "\n\ndef take(n):\n    return -n\n",
            "    'take': take,\n",
        ),
        "ts": (
            "export function add(n: number) {\n  return n;\n}\n",
            'import { add } from "./lib";\n\nexport const TABLE = {\n  add: add,\n};\n',
            "\nexport function take(n: number) {\n  return -n;\n}\n",
            "  take: take,\n",
        ),
    }[ending]
    write_repo(tmp_path / "repo", {f"lib.{ending}": lib, f"use.{ending}": use})
    git(tmp_path / "repo", "commit", "-q", "-m", "base")
    now = (
        use.replace("import add", "import add, take")
        .replace("{ add }", "{ add, take }")
        .replace("}\n" if ending == "py" else "};\n", entry + ("}\n" if ending == "py" else "};\n"))
    )
    report = build_report(_built(tmp_path, {f"lib.{ending}": lib + new, f"use.{ending}": now}), str(tmp_path / "repo"), SPEC)
    assert _users(report) == {"TABLE": ("uses_it", "")} and _red(report) == []


def test_a_call_that_was_wrong_before_is_no_news(tmp_path: Path) -> None:
    """A test of types says so: ``// @ts-expect-error``. Nobody breaks it now."""
    files, path, _, parameters, _ = LANGUAGES["typescript"]
    wrong = 'import { price } from "./price";\n\n// @ts-expect-error it takes a number\nprice();\n\nexport function bad() {\n  return price();\n}\n'
    _, report = _changed(tmp_path, {path: files[path], "types.test.ts": wrong}, path, parameters)
    said = "`price`: its parameters changed, and this call, as it reads, did not fit before"
    assert _users(report) == dict.fromkeys(("bad", "types.test.ts"), ("may_not_fit", said))


@pytest.mark.parametrize(
    ("edit", "tier"),
    [
        (("self.n += rate", "self.n -= rate"), "uses_it"),
        (("(self, rate)", "(self, rate, more=0)"), "uses_it"),
        (
            ("= 1\n\n    def __post_init__(self, rate)", "= 1\n    cur: InitVar[int] = 2\n\n    def __post_init__(self, rate, cur)"),
            "uses_it",
        ),
        (("(self, rate)", "(self, rate, cur)"), "will_break"),
        (("(self, rate)", "(self)"), "will_break"),
    ],
    ids=["its body", "a default more", "a field and its parameter", "no field for it", "a field that it does not take"],
)
def test_a_post_init_gets_the_init_only_fields_whatever_the_call_gives(tmp_path: Path, edit: tuple[str, str], tier: str) -> None:
    lib = "from dataclasses import InitVar, dataclass\n\n\n@dataclass\nclass Box:\n    n: int\n    rate: InitVar[int] = 1\n\n"
    lib += "    def __post_init__(self, rate):\n        self.n += rate\n"
    _, report = _changed(tmp_path, {"lib.py": lib, "use.py": "from lib import Box\n\n\ndef use():\n    return Box(1)\n"}, "lib.py", edit)
    assert _users(report)["use"][0] == tier and len(_red(report)) == (tier == "will_break")


@pytest.mark.parametrize(
    ("before", "after", "tier"),
    [
        ("(n, **more)", "(n, rate=2, **more)", "uses_it"),
        ("(n, *rest)", "(n, *rest, rate=2)", "uses_it"),
        ("(n, *rest)", "(n, rate=2, *rest)", "may_not_fit"),
        ("(n, **more)", "(n, rate=2)", "may_not_fit"),
    ],
    ids=["an option beside **", "an option behind *", "a place before *", "no ** any more"],
)
def test_a_call_that_spreads_fits_what_takes_all_that_it_took(tmp_path: Path, before: str, after: str, tier: str) -> None:
    use = "from price import price\n\n\ndef pay(row, rows):\n    return price(*rows, **row)\n"
    _, report = _changed(tmp_path, {"price.py": f"def price{before}:\n    return n\n", "pay.py": use}, "price.py", (before, after))
    assert _users(report)["pay"][0] == tier and len(_red(report)) == (tier != "uses_it")


def test_who_does_not_say_the_name_of_a_new_type_had_no_other_one(tmp_path: Path) -> None:
    """The field has another type now, and ``self.rdr.read()`` stands as it stood: rustc builds it."""
    lib = "pub struct Old;\n\nimpl Old {\n    pub fn read(&self) -> i32 {\n        1\n    }\n}\n\npub struct Holder {\n    rdr: Result<Old, i32>,\n}\n\n"
    lib += "impl Holder {\n    pub fn reads(&self) -> i32 {\n        match self.rdr {\n            Ok(ref one) => one.read(),\n            Err(n) => n,\n        }\n    }\n}\n"
    new = "pub struct New;\n\nimpl New {\n    pub fn read(&self) -> i32 {\n        2\n    }\n}\n\npub struct Holder"
    root = tmp_path / "repo"
    write_repo(root, {**CARGO, "src/price.rs": lib, "src/pay.rs": ""})
    git(root, "commit", "-q", "-m", "base")
    now = lib.replace("pub struct Holder", new, 1).replace("Result<Old, i32>", "Result<New, i32>")
    report = build_report(_built(tmp_path, {**CARGO, "src/price.rs": now, "src/pay.rs": ""}), str(root), SPEC)
    assert _users(report)["reads"] == ("uses_it", "") and _red(report) == []


LOG = "class Log:\n    def __init__(self, n): ...\n\n    def log(self): ...\n\n    def total(self, n): ...\n\n\n"
USES_CART = (
    "from lib import Cart\n\n\ndef reads(cart: Cart):\n    return cart.log()\n\n\ndef builds():\n    return Cart(1)\n\n\n"
    "def other(cart: Cart):\n    return cart.own()\n"
)
#: What is gone from a class of Python, who no longer fits, and who does
FROM_A_BASE = {
    "a base goes": (
        LOG + "class Cart(Log):\n    def own(self): ...\n",
        ("Cart(Log)", "Cart"),
        USES_CART,
        {
            "reads": ("will_break", "`Cart.log`: it came from `Log`, which is no base of it any more"),
            "builds": ("will_break", "`Cart`: it has no constructor any more: "),
            "other": ("may_not_fit", "`Cart`: its base classes changed"),
        },
    ),
    "a method goes, and the base has another": (
        LOG + "class Cart(Log):\n    def total(self): ...\n",
        ("    def total(self): ...\n", "    pass\n"),
        "from lib import Cart\n\n\ndef adds():\n    return Cart(1).total()\n\n\ndef builds():\n    return Cart(1)\n",
        {"adds": ("will_break", "`total`: `Log.total` answers now: missing required argument 'n'")},
    ),
    "a constructor goes, and the base has another": (
        LOG + "class Cart(Log):\n    def __init__(self): ...\n",
        ("class Cart(Log):\n    def __init__(self): ...\n", "class Cart(Log): ...\n"),
        "from lib import Cart\n\n\ndef builds():\n    return Cart()\n",
        {"builds": ("will_break", "`Cart`: `Log.__init__` builds it now: missing required argument 'n'")},
    ),
    "a base gets another name": (
        LOG + "class Cart(Log):\n    def own(self): ...\n",
        ("class Log:", "class Journal:"),
        USES_CART,
        {"reads": ("may_not_fit", "`Cart`: its base classes changed"), "builds": ("may_not_fit", "`Cart`: its base classes changed")},
    ),
    "a base gets another name and has a field no more": (
        "class Log:\n    limit = 5\n\n    def log(self): ...\n\n\nclass Cart(Log):\n    def own(self): ...\n",
        ("class Log:\n    limit = 5\n\n", "class Journal:\n"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().limit\n",
        {"reads": ("may_not_fit open", "`Cart`: its base classes changed")},
    ),
    "a base from outside goes for one of the project": (
        LOG + "class Cart(Exception):\n    def own(self): ...\n",
        ("Cart(Exception)", "Cart(Log)"),
        "from lib import Cart\n\n\ndef builds():\n    return Cart('it failed')\n\n\ndef forgets():\n    return Cart()\n",
        {
            "builds": ("may_not_fit", "`Cart`: `Log.__init__` builds it now: what this call gives beside its parameters goes to `n` now"),
            "forgets": ("will_break", "`Cart`: `Log.__init__` builds it now: missing required argument 'n'"),
        },
    ),
    "a constant of the base": (
        "class Log:\n    LIMIT = 5\n\n\nclass Cart(Log):\n    def own(self): ...\n",
        ("Cart(Log)", "Cart"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart.LIMIT\n",
        {"reads": ("may_not_fit open", "`Cart`: its base classes changed")},
    ),
    "a base above goes, for one below it": (
        "class Log:\n    def log(self): ...\n\n\nclass Loud(Log): ...\n\n\nclass Cart(Log): ...\n",
        ("Cart(Log)", "Cart(Loud)"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().log()\n",
        {"reads": ("may_not_fit", "`Cart`: its base classes changed")},
    ),
    "a base that brings nothing": (
        "from abc import ABC\n\n\nclass Cart(ABC):\n    def own(self): ...\n",
        ("Cart(ABC)", "Cart"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().own()\n",
        {"reads": ("may_not_fit", "`Cart`: its base classes changed")},
    ),
    "the first of the bases answers": (
        "class A:\n    def log(self): ...\n\n\nclass B(A): ...\n\n\nclass C:\n    def log(self, n): ...\n\n\nclass Cart(B, C):\n    def log(self): ...\n",
        ("class Cart(B, C):\n    def log(self): ...\n", "class Cart(B, C): ...\n"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().log()\n",
        {},
    ),
    "the first of the bases has another name in the text": (
        "class A:\n    def log(self): ...\n\n\nclass C:\n    def log(self, n): ...\n\n\nFirst = A\n\n\nclass Cart({}):\n    {}\n".format(
            "First, C", "def log(self): ..."
        ),
        ("class Cart(First, C):\n    def log(self): ...\n", "class Cart(First, C): ...\n"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().log()\n",
        {},
    ),
    "another base comes before the first": (
        "class A:\n    def log(self): ...\n\n\nclass C:\n    def log(self, n): ...\n\n\nFirst = A\n\n\nclass Cart({}):\n    {}\n".format(
            "First", "def own(self): ..."
        ),
        ("Cart(First)", "Cart(C, First)"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().log()\n",
        {"reads": ("will_break", "`Cart.log`: `C.log` answers now: missing required argument 'n'")},
    ),
    "another base comes behind the first": (
        "class A:\n    def log(self): ...\n\n\nclass C:\n    def log(self, n): ...\n\n\nFirst = A\n\n\nclass Cart({}):\n    {}\n".format(
            "First", "def own(self): ..."
        ),
        ("Cart(First)", "Cart(First, C)"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().log()\n",
        {"reads": ("may_not_fit", "`Cart`: its base classes changed")},
    ),
    "two bases change places": (
        "class A:\n    def log(self): ...\n\n\nclass C:\n    def log(self, n): ...\n\n\nFirst = A\n\n\nclass Cart({}):\n    {}\n".format(
            "A, C", "def own(self): ..."
        ),
        ("Cart(A, C)", "Cart(C, A)"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().log()\n",
        {"reads": ("will_break", "`Cart.log`: `C.log` answers now: missing required argument 'n'")},
    ),
    "two bases change places, and it has one of its own": (
        "class A:\n    def log(self): ...\n\n\nclass C:\n    def log(self, n): ...\n\n\nFirst = A\n\n\nclass Cart({}):\n    {}\n".format(
            "A, C", "def log(self): ..."
        ),
        ("Cart(A, C)", "Cart(C, A)"),
        "from lib import Cart\n\n\ndef reads():\n    return Cart().log()\n",
        {"reads": ("may_not_fit", "`Cart`: its base classes changed")},
    ),
    "a method goes, and the one of the base takes the same": (
        "class Log:\n    def total(self): ...\n\n\nclass Cart(Log):\n    def total(self): ...\n",
        ("class Cart(Log):\n    def total(self): ...\n", "class Cart(Log): ...\n"),
        "from lib import Cart\n\n\ndef adds():\n    return Cart().total()\n",
        {},
    ),
}


@pytest.mark.parametrize("case", FROM_A_BASE)
def test_what_a_class_had_from_a_base_is_asked_for_by_its_name(tmp_path: Path, case: str) -> None:
    lib, edit, use, expected = FROM_A_BASE[case]
    edits = [edit, ("Cart(Log)", "Cart(Journal)")] if edit[1].startswith("class Journal:") else [edit]
    _, report = _changed(tmp_path, {"lib.py": lib, "use.py": use}, "lib.py", *edits)
    users = _users(report)
    for name, (tier, why) in expected.items():
        assert users[name][0] == tier.removesuffix(" open") and why in users[name][1], users
    assert bool(_red(report)) is any(tier != "may_not_fit" for tier, _ in expected.values())


@pytest.mark.parametrize(
    ("use", "why"),
    [
        ("export function use() {\n  const cart = new Cart();\n  cart.log();\n}\n", ("may_not_fit", "`Cart`: its base classes changed")),
        ("export class use extends Cart {\n  log() {}\n}\n", ("may_not_fit", "`Cart`: its base classes changed")),
        ("export function use() {\n  return new Cart(1);\n}\n", ("will_break", "`Cart`: it has no constructor any more")),
    ],
    ids=["who has one", "a class below", "the constructor"],
)
def test_a_base_of_typescript_that_goes_does_not_pass_the_check(tmp_path: Path, use: str, why: tuple[str, str]) -> None:
    lib = "export class Log {\n  constructor(n?: number) {}\n  log() {}\n}\nexport class Cart extends Log {\n  own() {}\n}\n"
    files = {"lib.ts": lib, "use.ts": f'import {{ Cart }} from "./lib";\n\n{use}'}
    _, report = _changed(tmp_path, files, "lib.ts", ("Cart extends Log", "Cart"))
    assert _users(report)["use"] == why and _red(report)


CART = "export class Log {{\n  constructor(n?: number) {{}}\n}}\n\nexport class Cart{base} {{\n{field}  constructor(n: number = 1) {{{body}}}\n\n  total() {{\n    return 1;\n  }}\n}}\n"
BUILDS_A_CART = """import { Cart } from "./lib";

export function gives() {
  return new Cart(1);
}

export function gives_nothing() {
  return new Cart();
}

export function names(cart: Cart): Cart {
  return cart;
}

export function calls(cart: Cart) {
  return cart.total();
}

export class Big extends Cart {
  constructor() {
    super(1);
  }
}

export class Small extends Cart {}

export function gives_to_one_below() {
  return new Small(1);
}

const Another = Cart;

export function gives_by_another_name() {
  return new Another(1);
}

export function gives_by_its_type(kind: typeof Cart) {
  return new kind(1);
}

export async function gives_to_one_that_is_loaded_here() {
  const { Cart } = await import('./lib');
  return new Cart(1);
}

export function gives_to_one_in_brackets() {
  return new (Cart)(1);
}

export function builds_one_that_may_be_anything() {
  return new (Cart as any)(1);
}

export function builds_what_it_gets(kind: new (n: number) => Cart) {
  return new kind(1);
}

export function builds_from_an_object(deps: { cart: new (n: number) => Cart }) {
  return new deps.cart(1);
}

export class Shop {
  kind: new (n: number) => Cart = Cart;

  builds_from_a_field() {
    return new this.kind(1);
  }
}
"""


@pytest.mark.parametrize(
    ("base", "field", "instead"),
    [("", "", ""), ("", "  private n = 1;\n", ""), ("", "  n: number;\n", "  n: number = 1;\n"), (" extends Log", "", "")],
    ids=["none is left", "a field goes with it", "a field gets its value", "the one of the base takes the same"],
)
def test_a_constructor_of_typescript_that_goes_is_told_to_who_gives_it_something_and_to_nobody_else(
    tmp_path: Path, base: str, field: str, instead: str
) -> None:
    body = " super(n); " if base else ""
    files = {"lib.ts": CART.format(base=base, body=body, field=field), "use.ts": BUILDS_A_CART}
    _, report = _changed(tmp_path, files, "lib.ts", (f"{field}  constructor(n: number = 1) {{{body}}}\n\n", instead))
    gone = ("will_break", "`Cart`: it has no constructor any more")
    told = ["gives", "gives_to_one_below", "constructor", "gives_by_another_name", "gives_by_its_type"]
    told += ["gives_to_one_that_is_loaded_here", "gives_to_one_in_brackets"]
    users = _users(report)
    likely = {name for name, (tier, _) in users.items() if tier == "likely_affected"}  # who uses a class with another field, as before
    assert bool(likely) is bool(field)
    assert {name: said for name, said in users.items() if name not in likely} == ({} if base else dict.fromkeys(told, gone))
    assert bool(_red(report)) is (not base) and report["removed"] == []


def test_a_class_is_not_told_of_the_constructor_of_a_class_below(tmp_path: Path) -> None:
    lib = "export class Log {\n  constructor() {}\n}\n\nexport class Cart extends Log {\n  constructor(n = 1) {\n    super();\n  }\n}\n"
    _, report = _changed(tmp_path, {"lib.ts": lib}, "lib.ts", ("n = 1", "n: number"))
    assert not any(report["tiers"].values())


@pytest.mark.parametrize("wraps", ["import outside\n\n\n@outside.task\n", "from functools import cache\n\n\n@cache\n"])
def test_a_name_that_a_decorated_function_has_no_more_does_not_pass_the_check(tmp_path: Path, wraps: str) -> None:
    lib = f"{wraps}def price(n, rate): ...\n"
    use = "from lib import price\n\n\ndef by_name():\n    return price(1, rate=2)\n\n\ndef by_place():\n    return price(1, 2)\n"
    _, report = _changed(tmp_path, {"lib.py": lib, "use.py": use}, "lib.py", ("rate", "tax"))
    assert _users(report)["by_name"][0] in ("will_break", "may_not_fit") and _red(report)
    assert [row["name"] for rows in report["tiers"].values() for row in rows if row["tier"] == "will_break" or row["unread"]] == ["by_name"]


@pytest.mark.parametrize(
    ("made", "expected"),
    [
        ("class price:\n    def __init__(self, n): ...\n", ("uses_it", "")),
        ("class price:\n    def __init__(self, n, rate): ...\n", ("will_break", "`__init__`: missing required argument 'rate'")),
        ("class price(Base): ...\n", ("will_break", "`price`: `Base.__init__` builds it now: missing required argument 'rate'")),
    ],
    ids=["the same", "one more", "one more, from a base"],
)
def test_a_function_that_becomes_a_class_is_read_by_what_builds_it(tmp_path: Path, made: str, expected: tuple[str, str]) -> None:
    """And each reason is given once, though the class and its constructor are both new."""
    base = "class Base:\n    def __init__(self, n, rate): ...\n\n\n"
    files = {"lib.py": f"{base}def price(n): ...\n", "use.py": "from lib import price\n\n\ndef pay():\n    return price(1)\n"}
    _, report = _changed(tmp_path, files, "lib.py", ("def price(n): ...\n", made))
    assert _users(report)["pay"] == expected


MADE = "from dataclasses import dataclass\n\n\n@dataclass\nclass Base:\n    n: int\n\n\n"
NEW = "    def __new__(cls, *given):\n        return object.__new__(cls)\n\n"
WRITTEN = "    def __init__(self, n, rate):\n        self.n, self.rate = n, rate\n"


@pytest.mark.parametrize(
    ("was", "now", "call", "why"),
    [
        (f"class Cart:\n{WRITTEN}", "@dataclass\nclass Cart:\n    n: int\n    rate: int\n", "Cart(1, rate=2)", ""),
        (f"class Cart:\n{WRITTEN}", "@dataclass\nclass Cart:\n    n: int\n    rate: int\n    tax: int\n", "Cart(1, 2)", "missing required argument 'tax'"),
        ("@dataclass\nclass Cart(Base):\n    rate: int\n", "@dataclass\nclass Cart:\n    rate: int\n", "Cart(1, 2)", "`Cart.__init__` builds it now"),
        ("@dataclass\nclass Cart:\n    n: int\n", "class Cart:\n    n: int\n", "Cart(1)", "it has no constructor any more"),
        (f"class Cart(Exception):\n{WRITTEN}", "class Cart(Exception):\n    pass\n", "Cart(1, 2)", ""),
        (f"class Cart(Exception):\n{WRITTEN}", "class Cart(Exception):\n    pass\n", "Cart(1, rate=2)", "rate"),
        (f"class Cart:\n{NEW}{WRITTEN}", f"class Cart:\n{NEW}", "Cart(1, 2)", ""),
        (f"class Cart:\n{WRITTEN}", "class Cart:\n    pass\n", "Big(1, 2)", "`Cart`: it has no constructor any more"),
        ("@dataclass\nclass Cart:\n    n: int\n", "class Cart:\n    def __init__(self): ...\n", "lib.Cart(1)", "`__init__`: takes"),
        ("class Cart:\n    pass\n", "class Cart:\n    def __init__(self): ...\n", "Cart() if isinstance(lib, Cart) else Cart", ""),
    ],
    ids=["a dataclass", "one field more", "a base of fields goes", "no dataclass any more", "an exception", "an exception, by name", "__new__ stays",
         "a class below", "takes fewer, through the module", "takes nothing, and the class is handed on"],
)  # fmt: skip
def test_a_constructor_that_python_makes_is_what_the_call_has_to_fit(tmp_path: Path, was: str, now: str, call: str, why: str) -> None:
    use = f"import lib\nfrom lib import Cart\n\n\nclass Big(Cart):\n    pass\n\n\ndef makes():\n    return {call}\n"
    files = {"lib.py": MADE + was, "use.py": use}
    _, report = _changed(tmp_path, files, "lib.py", (was, now))
    tier, said = _users(report).get("makes", ("", ""))
    assert (tier == "will_break" and why in said and _red(report)) if why else (tier != "will_break" and not _red(report)), (tier, said)


@pytest.mark.parametrize(
    ("files", "path", "edit", "why"),
    [
        (
            {"lib.py": f"class Cart:\n{WRITTEN}", "use.py": "from lib import Cart\n\n\nclass Own(Cart):\n    def __init__(self):\n        super().__init__(1, 2)\n"},
            "lib.py", (WRITTEN, "    pass\n"), "`Cart`: it has no constructor any more",
        ),
        (
            {"lib.py": f"from dataclasses import dataclass\n\n\nclass Cart:\n{WRITTEN}", "use.py": "from lib import Cart\n\n\nclass Own(Cart):\n    def __init__(self):\n        Cart.__init__(self, 1, rate=2)\n"},
            "lib.py", (f"class Cart:\n{WRITTEN}", "@dataclass\nclass Cart:\n    n: int\n    rate: int\n"), "",
        ),
        (
            {"lib.ts": "export class Log {\n  constructor(n: number) {}\n}\nexport class Cart extends Log {}\n", "use.ts": 'import { Cart } from "./lib";\n\nexport class Own extends Cart {\n  constructor() {\n    super(1);\n  }\n}\n'},
            "lib.ts", ("Cart extends Log", "Cart"), "`Cart`: it has no constructor any more",
        ),
    ],
    ids=["python", "python, a dataclass that takes the same", "typescript"],
)  # fmt: skip
def test_a_constructor_below_is_asked_what_it_gives_to_the_one_above(
    tmp_path: Path, files: dict[str, str], path: str, edit: tuple[str, str], why: str
) -> None:
    _, report = _changed(tmp_path, files, path, edit)
    begins = "constructor" if path.endswith(".ts") else "__init__"
    tier, said = _users(report).get(begins, ("", ""))
    assert (tier == "will_break" and why in said and _red(report)) if why else (tier != "will_break" and not _red(report)), (tier, said)


def test_a_program_without_an_ending_is_read_as_the_language_of_its_first_line(tmp_path: Path) -> None:
    text = "#!/usr/bin/env node\nfunction price(n) {\n  return n;\n}\n\nfunction pay() {\n  return price(1);\n}\n\npay();\n"
    said = []
    for path in ("bin/ship.js", "bin/ship"):
        _, report = _changed(tmp_path / path.replace("/", "-"), {path: text}, path, ("price(n)", "price(n, rate)"))
        said.append((_users(report)["pay"], _red(report)))
    assert said[0] == said[1]


def test_what_went_to_the_rest_of_the_arguments_and_has_a_parameter_now_is_told(tmp_path: Path) -> None:
    files = {"lib.py": "def price(n, *more): ...\n", "use.py": "from lib import price\n\n\ndef pay():\n    return price(1, 2)\n"}
    _, report = _changed(tmp_path, files, "lib.py", ("(n, *more)", "(n, tax=0, *more)"))
    assert _users(report)["pay"] == ("may_not_fit", "`price`: what this call gives beside its parameters goes to `tax` now")


def test_go_names_the_place_that_hands_over_a_type_without_the_new_method(tmp_path: Path) -> None:
    """``Serve(&fake{})`` compiles no more. Who takes a ``Store``, calls one, or hands over what has the method or the interface in it, is asked
    for nothing."""
    box = "package box\n\ntype Store interface {\n\tGet(k string) string\n}\n\ntype Mem struct{}\n\nfunc (m *Mem) Get(k string) string { return k }\n\n"
    box += 'func Serve(s Store) string { return s.Get("a") }\n\nfunc Make() Store { return &Mem{} }\n'
    use = 'package shop\n\nimport "shop/box"\n\ntype fake struct{}\n\nfunc (f *fake) Get(k string) string { return k }\n\n'
    use += "type part struct{ box.Store }\n\nfunc good() string { return box.Serve(&box.Mem{}) }\n\nfunc holds() string { return box.Serve(part{}) }\n\n"
    use += 'func takes(s box.Store) string { return s.Get("b") }\n\nfunc calls() string { return box.Make().Get("c") }\n\n'
    use += "func bad() string { return box.Serve(&fake{}) }\n\nfunc gives() box.Store { return &fake{} }\n\n"
    use += "func both() []box.Store { return []box.Store{&box.Mem{}, &fake{}} }\n\n"
    use += "type shelf []box.Store\n\nfunc adds(all, more shelf) shelf { return append(all, more...) }\n"
    edit = (
        "\tGet(k string) string\n}\n\ntype Mem struct{}\n",
        "\tGet(k string) string\n\tDel(k string)\n}\n\ntype Mem struct{}\n\nfunc (m *Mem) Del(k string) {}\n",
    )
    _, report = _changed(tmp_path, {**GO_MOD, "box/box.go": box, "use.go": use}, "box/box.go", edit)
    lacks = ("will_break", "`Del`: it is new, and what this hands over has no such method: `fake`")
    told = {name: said for name, said in _users(report).items() if said[0] != "uses_it"}
    assert told == {"bad": lacks, "gives": lacks, "both": lacks} and _red(report) == ["3 callers outside the diff that will break"]


TWO = "package demo\n\ntype Left interface { Load() int }\n\ntype Good struct{}\n\nfunc (Good) Load() int { return 0 }\n"
OTHER = "package demo\n\ntype Right interface { Load() string }\n\ntype Weak struct{}\nWHAT IT HAS\nfunc produce() (Good, Weak) { return Good{}, Weak{} }\n"
READS = '\nfunc (Weak) Load() string { return "" }\n'
LACKS = ("will_break", "`Load`: `Weak` is handed over here, and has no such method as is asked for now")


@pytest.mark.parametrize(
    ("other", "path", "edit", "told"),
    [
        (
            "",
            "left.go",
            ("Load() int", "Load(n int) int"),
            None,
        ),  # it never had the method that the second result asks for: that is of no change here
        (READS, "left.go", ("Load() int", "Load(n int) int"), None),
        (READS, "other.go", ("(Weak) Load() string", "(Weak) Load(n int) string"), LACKS),
    ],
    ids=["an old fault beside it", "all fits", "the second one breaks"],
)
def test_go_tells_two_results_that_are_handed_over_at_one_place_apart(
    tmp_path: Path, other: str, path: str, edit: tuple[str, str], told
) -> None:
    use = "package demo\n\nfunc consume() (Left, Right) {\n\treturn produce()\n}\n"
    files = {**GO_MOD, "left.go": TWO, "other.go": OTHER.replace("WHAT IT HAS", other), "use.go": use}
    root = tmp_path / "repo"
    write_repo(root, files)
    git(root, "commit", "-q", "-m", "base")
    report = build_report(_built(tmp_path, {**files, path: files[path].replace(*edit)}), str(root), SPEC)
    said = _users(report).get("consume", ("uses_it", ""))
    assert said == told if told else said[0] != "will_break", said


def test_go_knows_the_methods_of_what_the_standard_library_gives(tmp_path: Path) -> None:
    """An interface of one's own over a client grows by a method that the client has."""
    lib = "package box\n\ntype DB interface {\n\tPing() error\n}\n\nfunc New(db DB) error { return db.Ping() }\n"
    use = 'package shop\n\nimport (\n\t"database/sql"\n\n\t"shop/box"\n)\n\nfunc pay(db *sql.DB) error { return box.New(db) }\n'
    for i, (method, tier) in enumerate((("Close() error", "uses_it"), ("Drop() error", "will_break"))):
        edit = ("\tPing() error\n", f"\tPing() error\n\t{method}\n")
        _, report = _changed(tmp_path / str(i), {**GO_MOD, "box/box.go": lib, "use.go": use}, "box/box.go", edit)
        assert _users(report)["pay"][0] == tier and len(_red(report)) == i


def test_a_post_init_that_is_called_by_hand_gets_what_that_call_gives(tmp_path: Path) -> None:
    lib = "from dataclasses import InitVar, dataclass\n\n\n@dataclass\nclass Base:\n    n: int\n\n    def __post_init__(self): ...\n"
    use = "from dataclasses import InitVar, dataclass\n\nfrom lib import Base\n\n\n@dataclass\nclass Box(Base):\n    rate: InitVar[int] = 1\n\n"
    use += "    def __post_init__(self, rate):\n        super().__post_init__(CALL)\n\n\ndef use():\n    return Box(1)\n"
    for call, tier in (("rate", "uses_it"), ("", "will_break")):
        root = tmp_path / (call or "none") / "repo"
        write_repo(root, {"lib.py": lib, "use.py": use.replace("CALL", "")})
        git(root, "commit", "-q", "-m", "base")
        now = {"lib.py": lib.replace("__post_init__(self)", "__post_init__(self, rate)"), "use.py": use.replace("CALL", call)}
        report = build_report(_built(tmp_path / (call or "none"), now), str(root), SPEC)
        assert _users(report).get("__post_init__", ("uses_it", ""))[0] == tier, call


@pytest.mark.parametrize(
    ("before", "after", "far", "near"),
    [
        ("Cart(i32)", "Cart(Box<i32>)", "uses_it", "may_not_fit"),
        ("Cart(i32)", "Cart(i32, i32)", "uses_it", "may_not_fit"),
        ("Cart(pub i32, i32)", "Cart(pub i32, Box<i32>)", "uses_it", "may_not_fit"),
        ("Cart(pub i32, i32)", "Cart(pub i32)", "uses_it", "may_not_fit"),
        ("Cart(i32)", "Cart(pub i32)", "uses_it", "uses_it"),
        ("Cart(pub(crate) i32)", "Cart(pub i32)", "uses_it", "uses_it"),
        ("Cart(pub i32)", "Cart(i32)", "may_not_fit", "uses_it"),
        ("Cart(pub i32)", "Cart(pub Box<i32>)", "may_not_fit", "may_not_fit"),
        ("Cart(pub i32)", "Cart(pub i32, i32)", "may_not_fit", "may_not_fit"),
        ("Cart(i32, pub i32)", "Cart(i32, i32, pub i32)", "may_not_fit", "may_not_fit"),
    ],
    ids=[
        "another type", "one more", "beside a shown one", "one goes", "it is shown", "it is shown to more", "it is hidden", "a shown one", "the first hidden one",
        "a shown one has another place",
    ],
)  # fmt: skip
def test_rust_shows_a_field_without_pub_to_its_own_module_alone(tmp_path: Path, before: str, after: str, far: str, near: str) -> None:
    """https://doc.rust-lang.org/reference/visibility-and-privacy.html: ``c.0`` and ``Cart(1)`` are refused anywhere else."""
    new = "impl Cart {\n    pub fn new() -> Self {\n        todo!()\n    }\n}\n"
    files = {**CARGO, "src/price.rs": f"pub struct {before};\n\n{new}\npub fn own() {{\n    Cart::new();\n}}\n"}
    files["src/pay.rs"] = "use crate::price::Cart;\n\npub fn pay() {\n    Cart::new();\n}\n"
    users = _users(_changed(tmp_path, files, "src/price.rs", (before, after))[1])
    assert (users["pay"][0], users["own"][0]) == (far, near)
    assert {why for tier, why in users.values() if tier == "may_not_fit"} <= {"`Cart`: something that it declares changed"}


@pytest.mark.parametrize(
    ("edit", "tier"),
    [(("Cart(i32)", "Cart(i32, i32)"), "may_not_fit"), (("pub fn price", "fn price"), "uses_it")],
    ids=["a part", "a function"],
)
def test_a_rust_module_can_have_its_file_anywhere(tmp_path: Path, edit: tuple[str, str], tier: str) -> None:
    lib = '#[cfg(test)]\n#[path = "checks_of_price.rs"]\nmod checks;\n\npub struct Cart(i32);\n\npub fn price() -> i32 {\n    1\n}\n'
    use = f"use super::*;\n\n#[test]\nfn adds() {{\n    {'Cart(3)' if 'Cart' in edit[0] else 'price()'};\n}}\n"
    _, report = _changed(tmp_path, {**CARGO, "src/price.rs": lib, "src/checks_of_price.rs": use, "src/pay.rs": ""}, "src/price.rs", edit)
    assert _users(report)["adds"][0] == tier


def test_a_name_of_a_parameter_is_no_matter_of_who_implements_the_method(tmp_path: Path) -> None:
    files = {
        **CARGO,
        "src/price.rs": "pub trait Fills {\n    fn fill(&self, n: i32) -> i32;\n}\n",
        "src/pay.rs": "use crate::price::Fills;\n\npub struct Small;\n\nimpl Fills for Small {\n    fn fill(&self, n: i32) -> i32 {\n        n\n    }\n}\n",
    }
    _, report = _changed(tmp_path, files, "src/price.rs", ("n: i32)", "count: i32)"))
    assert _users(report)["fill"] == ("uses_it", "") and _red(report) == []


def test_the_check_says_of_nobody_that_they_break_where_that_is_not_known(tmp_path: Path) -> None:
    files = {
        "price.tsx": "export function Price(props: { n: number }): any {\n  return <b>{props.n}</b>;\n}\n",
        "pay.tsx": 'import { Price } from "./price";\n\nexport function Pay() {\n  return <Price n={3} />;\n}\n',
    }
    _, report = _changed(tmp_path / "a component gives something else", files, "price.tsx", ("): any {", "): unknown {"))
    assert _red(report) == ["1 callers outside the diff that nobody can tell to fit"]
    files, path, _, _, result = LANGUAGES["python"]
    _, report = _changed(tmp_path / "async", files, path, result)
    assert "will_break" not in {tier for tier, _ in _users(report).values()} and _red(report) == []
    files, path, _, edit, _ = LANGUAGES["typescript"]
    _, report = _changed(tmp_path / "both", files, path, edit)
    assert _red(report) == ["1 callers outside the diff that will break, and 1 that nobody can tell to fit"]


def test_a_component_that_takes_other_props_is_looked_at_before_the_check_passes(tmp_path: Path) -> None:
    files = {
        "price.tsx": "export function Price({ n }: { n: number }) {\n  return <b>{n}</b>;\n}\n",
        "pay.tsx": 'import { Price } from "./price";\n\nexport function Pay() {\n  return <Price n={3} />;\n}\n',
    }
    _, report = _changed(tmp_path, files, "price.tsx", ("({ n }: { n: number })", "({ n, cur }: { n: number; cur: string })"))
    assert _users(report)["Pay"][0] == "may_not_fit" and len(_red(report)) == 1


def test_a_prop_that_is_taken_out_of_its_object_is_read_where_it_is_called(tmp_path: Path) -> None:
    """``{ onSave }`` only gives it a name; the call stands below, and what hands it on, too."""
    files = {
        "props.ts": "export interface Props {\n  onSave: (n: number) => void;\n  onOpen: (k: number) => void;\n}\n",
        "form.tsx": 'import { Props } from "./props";\n\nexport function Less({ onSave }: Props) {\n  onSave(1);\n}\n\n'
        "export function Fits({ onOpen }: Props) {\n  onOpen(1);\n}\n\n"
        "export function Takes(props: Props) {\n  const { onSave } = props;\n  onSave(1);\n}\n\n"
        "export function HandsOn({ onOpen }: Props) {\n  onOpen(1);\n  return [1].map(onOpen);\n}\n\n"
        "export function Renamed({ onSave: save }: Props) {\n  save(1);\n}\n",
    }
    _, report = _changed(tmp_path, files, "props.ts", ("(n: number)", "(n: number, m: number)"), ("(k: number)", "(k: number, m?: number)"))
    users = _users(report)
    assert users["Less"] == users["Takes"] == ("will_break", "`onSave`: it takes 2 arguments now, and this gives 1")
    assert users["Fits"][0] == "uses_it"
    assert users["HandsOn"] == ("may_not_fit", "`onOpen`: its parameters changed, and this names it without calling it")
    assert users["Renamed"][0] in ("may_not_fit", "will_break")


@pytest.mark.parametrize("language", ["typescript", "go", "rust"])
def test_a_call_that_fits_does_not_hide_that_it_is_handed_on(tmp_path: Path, language: str) -> None:
    lib, use, (before, after) = {
        "typescript": (
            ("price.ts", "export function price(n: number, rate = 2): number {\n  return n * rate;\n}\n"),
            (
                "pay.ts",
                'import { price } from "./price";\n\nexport function pay(xs: number[]) {\n  price(1);\n  return xs.map(price);\n}\n',
            ),
            ("n: number, rate = 2", "n: number, rate = 2, round = 0"),
        ),
        "go": (
            ("price/price.go", "package price\n\nfunc Price(n int) int {\n\treturn n\n}\n"),
            (
                "pay.go",
                'package shop\n\nimport "shop/price"\n\nfunc pay() func(int) int {\n\tprice.Price(1)\n\treturn price.Price\n}\n',
            ),
            ("(n int)", "(n int, more ...int)"),
        ),
        "rust": (
            ("src/price.rs", "pub fn price(n: i32) -> i32 {\n    n\n}\n"),
            (
                "src/pay.rs",
                "use crate::price::price;\n\npub fn pay() -> Vec<i32> {\n    price(1);\n    vec![1].into_iter().map(price).collect()\n}\n",
            ),
            ("(n: i32)", "(n: i64)"),
        ),
    }[language]
    files = {**(GO_MOD if language == "go" else CARGO if language == "rust" else {}), lib[0]: lib[1], use[0]: use[1]}
    _, report = _changed(tmp_path, files, lib[0], (before, after))
    assert _users(report)["pay"][0] == "may_not_fit", _users(report)


def test_who_calls_it_wrongly_and_hands_it_on_breaks(tmp_path: Path) -> None:
    files = {
        "lib.py": "def price(n):\n    return n\n",
        "use.py": "from lib import price\n\n\ndef use(xs):\n    price(1)\n    return map(price, xs)\n",
    }
    _, report = _changed(tmp_path, files, "lib.py", ("(n)", "(n, m)"))
    assert _users(report)["use"] == ("will_break", "`price`: missing required argument 'm'")


def test_a_body_in_c_is_a_body(tmp_path: Path) -> None:
    files = {
        "price.h": "int price(int n);\n",
        "price.c": '#include "price.h"\n\nint price(int n) {\n  return n * 2;\n}\n',
        "pay.c": '#include "price.h"\n\nint pay(void) {\n  return price(3);\n}\n',
    }
    _, report = _changed(tmp_path / "body", files, "price.c", ("n * 2", "n * 3"))
    assert _users(report)["pay"] == ("uses_it", "")
    _, report = _changed(tmp_path / "parameters", files, "price.c", ("price(int n)", "price(int n, int m)"))
    assert _users(report)["pay"][0] == "may_not_fit" and len(_red(report)) == 1


@pytest.mark.parametrize(
    ("files", "edit", "user"),
    [
        ({"lib.ts": "export class Box {\n  constructor(n: number) {}\n}\n", "use.ts": 'import { Box } from "./lib";\n\nexport function use() {\n  return new Box(1);\n}\n'}, ("(n: number)", "(private readonly n: number)"), "use"),
        ({"Shop.java": "class Shop {\n  static int price(int n) { return n; }\n}\n", "Use.java": "class Use {\n  int use() { return Shop.price(1); }\n}\n"}, ("(int n)", "(final int n)"), "use"),
        ({**CARGO, "src/price.rs": "pub fn price(n: i32) -> i32 {\n    n\n}\n", "src/pay.rs": "use crate::price::price;\n\npub fn pay() -> i32 {\n    price(3)\n}\n"}, ("(n: i32)", "(mut n: i32)"), "pay"),
    ],
    ids=["typescript", "java", "rust"],
)  # fmt: skip
def test_what_a_function_does_with_its_parameter_is_no_matter_of_who_calls_it(
    tmp_path: Path, files: dict[str, str], edit: tuple[str, str], user: str
) -> None:
    path = next(p for p, text in files.items() if edit[0] in text)
    _, report = _changed(tmp_path, files, path, edit)
    assert _users(report)[user] == ("uses_it", "")


#: What a compiler refuses where no parameter changed, or where who uses it does not call it: files, the changed file, the edit, the user and its tier
REFUSED = {
    "an export that is gone": ("typescript", ("export function", "function"), "pay", "will_break", "`export` is gone"),
    "an export that stands apart": (
        "typescript",
        (
            "export function price(n: number): number {\n  return n * 2;\n}\n",
            "function price(n: number): number {\n  return n * 2;\n}\nexport { price };\n",
        ),
        "pay",
        "may_not_fit",
        "`export` is gone",
    ),
    "a pub that is gone": ("rust", ("pub fn", "fn"), "pay", "will_break", "`pub` is gone"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_what_cannot_be_seen_any_more_breaks_who_uses_it_elsewhere(tmp_path: Path, case: str) -> None:
    language, edit, user, tier, why = REFUSED[case]
    files, path, *_ = LANGUAGES[language]
    _, report = _changed(tmp_path, files, path, edit)
    said = _users(report)[user]
    assert said[0] == tier and why in said[1], said


@pytest.mark.parametrize(
    ("files", "edit"),
    [
        (
            {"box.ts": "export class Box {\n  fill() {\n    return 1;\n  }\n\n  own() {\n    return this.fill();\n  }\n}\n\nexport function pay(b: Box) {\n  return b.fill();\n}\n"},
            ("  fill() {", "  private fill() {"),
        ),
        (
            {"Box.java": "class Box {\n  static int fill() { return 1; }\n\n  static class Part {\n    int own() { return fill(); }\n  }\n}\n\nclass Pay {\n  int pay() { return Box.fill(); }\n}\n"},
            ("static int fill", "private static int fill"),
        ),
        (
            {**CARGO, "src/lib.rs": "pub fn fill() -> i32 {\n    1\n}\n\npub fn own() -> i32 {\n    fill()\n}\n", "src/main.rs": "fn pay() {\n    shop::fill();\n}\n\nfn main() {}\n"},
            ("pub fn fill", "fn fill"),
        ),
        (
            {**CARGO, "src/lib.rs": "mod box_ {\n    pub fn fill() -> i32 {\n        1\n    }\n\n    pub fn own() -> i32 {\n        fill()\n    }\n}\n\npub fn pay() -> i32 {\n    box_::fill()\n}\n"},
            ("pub fn fill", "fn fill"),
        ),
    ],
    ids=["typescript, in its class", "java, in the outermost class", "rust, a program beside its library", "rust, a module written in the file"],
)  # fmt: skip
def test_what_is_closed_is_as_it_was_for_who_still_sees_it(tmp_path: Path, files: dict[str, str], edit: tuple[str, str]) -> None:
    path = next(p for p, text in files.items() if edit[0] in text)
    users = _users(_changed(tmp_path, files, path, edit)[1])
    assert users["own"] == ("uses_it", "") and users["pay"][0] == "will_break"


def test_a_receiver_that_is_a_pointer_now_may_not_fit(tmp_path: Path) -> None:
    files = {
        **GO_MOD,
        "box/box.go": "package box\n\ntype Cart struct{ n int }\n\nfunc (c Cart) Size() int { return c.n }\n",
        "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use(c box.Cart) int { return c.Size() }\n',
    }
    _, report = _changed(tmp_path, files, "box/box.go", ("(c Cart)", "(c *Cart)"))
    assert _users(report)["use"] == ("may_not_fit", "`Size`: its receiver changed")


#: The files, the edit in the first of them that is no manifest, the user, its tier, a part of the reason, and whether the check fails
WHOLE: dict[str, tuple[dict[str, str], str, tuple[str, str], str, str, str, bool]] = {
    "go, hands on what nobody here knows": (
        {
            **GO_MOD,
            "box/box.go": "package box\n\nfunc Price(n string) int { return len(n) }\n",
            "use.go": 'package shop\n\nimport (\n\t"example.com/env"\n\n\t"shop/box"\n)\n\nfunc use() int { return box.Price(env.Get("A")) }\n',
        },
        "box/box.go",
        ("(n string)", "(n, m string)"),
        "use",
        "may_not_fit",
        "the text does not say",
        True,
    ),
    "go, an interface asks for more": (
        {
            **GO_MOD,
            "box/box.go": "package box\n\ntype Reader interface{ Read() int }\n\ntype Both interface {\n\tRead() int\n\tWrite()\n}\n\n"
            "type Mem struct{}\n\nfunc (m *Mem) Read() int { return 1 }\n\nfunc Serve(r Reader) int { return r.Read() }\n",
            "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use() int { return box.Serve(&box.Mem{}) }\n',
        },
        "box/box.go",
        ("(r Reader)", "(r Both)"),
        "use",
        "may_not_fit",
        "the text does not say",
        True,
    ),
    "go, an interface as before beside one more that can be left out": (
        {
            **GO_MOD,
            "box/box.go": "package box\n\ntype Reader interface{ Read() int }\n\ntype Mem struct{}\n\nfunc (m *Mem) Read() int { return 1 }\n\n"
            "func Serve(r Reader) int { return r.Read() }\n",
            "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use() int { return box.Serve(&box.Mem{}) }\n',
        },
        "box/box.go",
        ("(r Reader)", "(r Reader, more ...int)"),
        "use",
        "uses_it",
        "",
        False,
    ),
    "go, other names for what it takes": (
        {
            **GO_MOD,
            "box/box.go": "package box\n\nfunc Price(n int) int { return 1 }\n",
            "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use() int { return box.Price(1) }\n',
        },
        "box/box.go",
        ("(n int)", "(count int)"),
        "use",
        "uses_it",
        "",
        False,
    ),
    "go, another number of results": (
        {
            **GO_MOD,
            "box/box.go": "package box\n\nfunc Price(n int) int { return n }\n",
            "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use() int {\n\tn := box.Price(1)\n\treturn n\n}\n',
        },
        "box/box.go",
        ("(n int) int { return n }", "(n int) (int, error) { return n, nil }"),
        "use",
        "will_break",
        "(n int) (int, error)",
        True,
    ),
    "jsx, other props": (
        {
            "price.jsx": "export function Price({ n = 1, cur }) {\n  return <b>{n}{cur}</b>;\n}\n",
            "pay.jsx": 'import { Price } from "./price";\n\nexport function Pay() {\n  return <Price n={3} cur="a" />;\n}\n',
        },
        "price.jsx",
        ("{ n = 1, cur })", "{ n, currency })"),
        "Pay",
        "may_not_fit",
        "its parameters changed",
        True,
    ),
    "tsx, other props behind forwardRef": (
        {
            "price.tsx": 'import { forwardRef } from "react";\n\nexport const Price = forwardRef<HTMLElement, { n: number }>((props, ref) => {\n'
            "  return <b ref={ref}>{props.n}</b>;\n});\n",
            "pay.tsx": 'import { Price } from "./price";\n\nexport function Pay() {\n  return <Price n={3} />;\n}\n',
        },
        "price.tsx",
        ("{ n: number }", "{ n: number; cur: string }"),
        "Pay",
        "may_not_fit",
        "",
        True,
    ),
    "ts, more in the object that it takes": (
        {
            "lib.ts": "export function price({ a }: { a: number }) {\n  return a;\n}\n",
            "use.ts": 'import { price } from "./lib";\n\nexport function use() {\n  return price({ a: 1 });\n}\n',
        },
        "lib.ts",
        ("{ a }: { a: number }", "{ a, b }: { a: number; b: number }"),
        "use",
        "may_not_fit",
        "what it takes in place 1 changed",
        True,
    ),
    "ts, takes more out of the same object": (
        {
            "lib.ts": "export interface O {\n  a: number;\n  b: number;\n}\nexport function price({ a }: O) {\n  return a;\n}\n",
            "use.ts": 'import { price } from "./lib";\n\nexport function use() {\n  return price({ a: 1, b: 2 });\n}\n',
        },
        "lib.ts",
        ("({ a }: O)", "({ a, b }: O)"),
        "use",
        "uses_it",
        "",
        False,
    ),
    "ts, a class gets a method with a decorator": (
        {
            "lib.ts": "function log(...a: any[]): any {}\n\nexport class Box {\n  size = 1;\n}\n",
            "use.ts": 'import { Box } from "./lib";\n\nexport function use() {\n  return new Box().size;\n}\n',
        },
        "lib.ts",
        ("  size = 1;\n", "  size = 1;\n  @log\n  fill() {}\n"),
        "use",
        "uses_it",
        "",
        False,
    ),
    "ts, a class gets a static block": (
        {
            "lib.ts": "export class Box {\n  size = 1;\n}\n",
            "use.ts": 'import { Box } from "./lib";\n\nexport function use() {\n  return new Box().size;\n}\n',
        },
        "lib.ts",
        ("  size = 1;\n", "  size = 1;\n  static {\n    console.log(1);\n  }\n"),
        "use",
        "uses_it",
        "",
        False,
    ),
    "rust, a call in a macro": (
        {
            **CARGO,
            "src/price.rs": "pub fn price(n: i32) -> i32 {\n    n * 2\n}\n",
            "src/pay.rs": "use crate::price::price;\n\npub fn pay() {\n    assert_eq!(price(3), 6);\n}\n",
        },
        "src/price.rs",
        ("(n: i32)", "(n: i32, m: i32)"),
        "pay",
        "will_break",
        "it takes 2 arguments now, and this gives 1",
        True,
    ),
    "rust, a call in a macro that fits": (
        {
            **CARGO,
            "src/price.rs": "pub fn price(n: i32, m: (i32, i32), o: i32) -> i32 {\n    n\n}\n",
            "src/pay.rs": 'use crate::price::price;\n\npub fn pay() {\n    println!("{}", price(3, (1, 2)));\n}\n',
        },
        "src/price.rs",
        (", o: i32", ""),
        "pay",
        "uses_it",
        "",
        False,
    ),
    "rust, a call by the type in a macro, with a comma that ends": (
        {
            **CARGO,
            "src/price.rs": "pub struct Cart;\n\nimpl Cart {\n    pub fn fill(&self, n: i32, o: i32) -> i32 {\n        n + o\n    }\n}\n",
            "src/pay.rs": 'use crate::price::Cart;\n\npub fn pay(c: &Cart) {\n    println!("{}", Cart::fill(c, 3,));\n}\n',
        },
        "src/price.rs",
        (", o: i32) -> i32 {\n        n + o", ") -> i32 {\n        n"),
        "pay",
        "uses_it",
        "",
        False,
    ),
    **{
        f"python, {name}": (
            {"lib.py": f"{head}def price{was}:\n    return n\n", "use.py": use},
            "lib.py",
            (was, now),
            "test_use",
            tier,
            "",
            fails,
        )
        for name, head, was, now, use, tier, fails in (
            (
                "an option more, and a call that spreads a list",
                "",
                "(n)",
                "(n, m=0, *, o=1)",
                "from lib import price\n\n\ndef test_use(row):\n    return price(*row)\n",
                "uses_it",
                False,
            ),
            (
                "an option before the others, and a call that spreads a list",
                "",
                "(n, m=0)",
                "(n, o=1, m=0)",
                "from lib import price\n\n\ndef test_use(row):\n    return price(*row)\n",
                "may_not_fit",
                True,
            ),
        )
    },
    "python, a fixture that asks for one more": (
        {
            "conftest.py": "import pytest\n\n\n@pytest.fixture\ndef db():\n    return 1\n\n\n@pytest.fixture\ndef cart(db):\n    return [db]\n",
            "test_cart.py": "def test_cart(cart):\n    assert cart\n",
        },
        "conftest.py",
        ("cart(db)", "cart(db, tmp_path)"),
        "test_cart",
        "uses_it",
        "",
        False,
    ),
    "python, a parameter with another name, and a call that spreads a list": (
        {"lib.py": "def price(n):\n    return n\n", "use.py": "from lib import price\n\n\ndef use(row):\n    return price(*row)\n"},
        "lib.py",
        ("(n):\n    return n", "(count):\n    return count"),
        "use",
        "may_not_fit",
        "",
        False,
    ),
    "rust, a call in a macro that nobody can count": (
        {
            **CARGO,
            "src/price.rs": "pub fn price(n: i32) -> i32 {\n    n * 2\n}\n",
            "src/pay.rs": "use crate::price::price;\n\npub fn pay() {\n    assert_eq!(price([1].iter().fold(0, |a, b| a + b)), 1);\n}\n",
        },
        "src/price.rs",
        ("(n: i32)", "(n: i32, m: i32)"),
        "pay",
        "will_break",
        "it takes 2 arguments now, and this gives 1",
        True,
    ),
    "rust, a closure in a macro": (
        {
            **CARGO,
            "src/price.rs": "pub fn price(f: fn(i32, i32) -> i32) -> i32 {\n    f(1, 2)\n}\n",
            "src/pay.rs": "use crate::price::price;\n\npub fn pay() {\n    assert_eq!(price(|a, b| a + b), 3);\n}\n",
        },
        "src/price.rs",
        ("-> i32) -> i32 {", "-> i32, m: i32) -> i32 {"),
        "pay",
        "may_not_fit",
        "in a macro",
        True,
    ),
    "rust, who implements what is lent now": (
        {
            **CARGO,
            "src/price.rs": "pub trait Fills {\n    fn fill(&self) -> i32;\n}\n",
            "src/pay.rs": "use crate::price::Fills;\n\npub struct Small;\n\nimpl Fills for Small {\n    fn fill(&self) -> i32 {\n        1\n    }\n}\n",
        },
        "src/price.rs",
        ("(&self)", "(&mut self)"),
        "fill",
        "will_break",
        "its parameters changed",
        True,
    ),
    **{
        f"python, by a class, {name}": (
            {
                "lib.py": "class Box:\n    def __init__(self, n: str):\n        self.n = n\n\n    def fill(self, n):\n        return n\n",
                "use.py": f"from lib import Box\nfrom lib import Box as Other\n\n\nclass Mid(Box):\n    pass\n\n\nclass use(Mid):\n    def go(self):\n        return {call}\n",
            },
            "lib.py",
            edit,
            "go",
            tier,
            why,
            tier == "will_break" or "before" in why,
        )
        for name, call, edit, tier, why in (
            (
                "one between",
                "Mid.__init__(self, 1)",
                ("__init__(self, n: str)", "__init__(self, n: int)"),
                "may_not_fit",
                "type of a parameter",
            ),
            ("one between, one less", "Mid.fill(self, 1)", ("fill(self, n)", "fill(self, n, m=0)"), "uses_it", ""),
            ("another name", "Other.__init__(self, 1)", ("__init__(self, n: str)", "__init__(self, n: str, m=0)"), "uses_it", ""),
            ("one between breaks", "Mid.fill(self, 1)", ("fill(self, n)", "fill(self, n, m)"), "will_break", "'m'"),
            ("never fitted", "Mid.fill(self, 1, 2, 3)", ("fill(self, n)", "fill(self, n, m)"), "may_not_fit", "did not fit before"),
        )
    },
    **{
        f"python, by a class between that can be read as an object, {name}": (
            {
                "lib.py": "class Box:\n    def fill(self, n, m=0):\n        return n\n",
                "use.py": f"from lib import Box\nfrom lib import Box as Other\n\n\nclass Mid(Box):\n    pass\n\n\ndef use(b: Box):\n    return {call}\n",
            },
            "lib.py",
            ("(self, n, m=0)", after),
            "use",
            tier,
            why,
            tier == "will_break",
        )
        for name, call, after, tier, why in (
            ("one that nobody gave is gone", "Mid.fill(b, 1)", "(self, n)", "uses_it", ""),
            ("one more is needed", "Mid.fill(b, 1)", "(self, n, m)", "will_break", "'m'"),
            ("by another name", "Other.fill(b, 1)", "(self, n, m)", "will_break", "'m'"),
            ("an object", "b.fill(1)", "(self, n, m)", "will_break", "'m'"),
        )
    },
    "python, a property in place of a field": (
        {
            "lib.py": "class Box:\n    def __init__(self):\n        self.size = 1\n",
            "use.py": "from lib import Box\n\n\ndef use(b: Box):\n    return b.size\n",
        },
        "lib.py",
        ("        self.size = 1\n", "        self._size = 1\n\n    @property\n    def size(self):\n        return self._size\n"),
        "use",
        "uses_it",
        "",
        False,
    ),
    **{
        f"go, an interface gets a method, {name}": (
            {
                **GO_MOD,
                "box/box.go": "package box\n\ntype Store interface {\n\tGet(k string) string\n}\n\ntype Mem struct{}\n\n"
                'func (m *Mem) Get(k string) string { return k }\n\nfunc Serve(s Store) string { return s.Get("a") }\n',
                "use.go": 'package shop\n\nimport "shop/box"\n\n' + more + "func use() string { return box.Serve(&box.Mem{}) }\n",
            },
            "box/box.go",
            (
                "\tGet(k string) string\n}\n\ntype Mem struct{}\n",
                "\tGet(k string) string\n\tDel(k string)\n}\n\ntype Mem struct{}\n\nfunc (m *Mem) Del(k string) {}\n",
            ),
            "use",
            tier,
            why,
            tier != "uses_it",
        )
        for name, more, tier, why in (
            ("and its type has it", "", "uses_it", ""),
            (
                "and a type that nobody takes for it has not",
                "type File struct{}\n\nfunc (f *File) Get(k string) string { return k }\n\n",
                "uses_it",
                "",
            ),
        )
    },
    "go, an interface is taken out of a type": (
        {
            **GO_MOD,
            "box/box.go": 'package box\n\ntype Mem struct{}\n\nfunc (m *Mem) Get(k string) string { return k }\n\nfunc Serve(m *Mem) string { return m.Get("a") }\n',
            "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use() string { return box.Serve(&box.Mem{}) }\n',
        },
        "box/box.go",
        ("func Serve(m *Mem) string", "type Store interface {\n\tGet(k string) string\n}\n\nfunc Serve(m Store) string"),
        "use",
        "may_not_fit",
        "the text does not say",
        True,
    ),
    **{
        f"go, a method before an embedded one, {name}": (
            {
                **GO_MOD,
                "box/box.go": "package box\n\ntype Base struct{}\n\nfunc (b Base) Bill(n int) int { return n }\n\ntype Cart struct{ Base }\n",
                "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use(c box.Cart) int { return c.Bill(1) }\n',
            },
            "box/box.go",
            ("type Cart struct{ Base }\n", f"type Cart struct{{ Base }}\n\nfunc (c Cart) Bill({takes}) int {{ return 2 }}\n"),
            "use",
            tier,
            why,
            tier == "will_break",
        )
        for name, takes, tier, why in (("fits", "n int", "uses_it", ""), ("does not fit", "n, m int", "will_break", "(n, m int) int"))
    },
    **{
        f"ts, signatures, {name}": (
            {
                "lib.ts": "export function price(n: number): number;\nexport function price(s: string, m: number): number;\n"
                "export function price(a: any, m?: number): number {\n  return 1;\n}\n",
                "use.ts": 'import { price } from "./lib";\n\nexport function use() {\n  return price(1);\n}\n',
            },
            "lib.ts",
            edit,
            "use",
            tier,
            why,
            tier != "uses_it",
        )
        for name, edit, tier, why in (
            (
                "none takes it any more",
                ("(n: number): number;", "(n: number, m: string): number;"),
                "will_break",
                "none of its signatures takes 1 argument",
            ),
            (
                "one more",
                (
                    "export function price(n: number): number;\n",
                    "export function price(n: number): number;\nexport function price(b: boolean): number;\n",
                ),
                "uses_it",
                "",
            ),
            ("its type changed", ("(n: number): number;", "(n: bigint): number;"), "may_not_fit", "which of its signatures"),
            ("its result changed", ("(n: number): number;", "(n: number): string;"), "may_not_fit", "beside its parameters"),
            (
                "it got a bound",
                ("price(n: number): number;", "price<T extends string>(n: number): number;"),
                "may_not_fit",
                "beside its parameters",
            ),
        )
    },
    "ts, it fits and gives something else": (
        {
            "lib.ts": "export function price(n: number): number {\n  return n;\n}\n",
            "use.ts": 'import { price } from "./lib";\n\nexport function use() {\n  return price(1);\n}\n',
        },
        "lib.ts",
        ("(n: number): number", "(n: number, m?: number): string"),
        "use",
        "may_not_fit",
        "its return type changed",
        False,
    ),
    "ts, a type is written on the constant": (
        {
            "lib.ts": "type Prices = (n: number, m?: number) => number;\n\nexport const price: Prices = (n) => n;\n",
            "use.ts": 'import { price } from "./lib";\n\nexport function use() {\n  return price(1);\n}\n',
        },
        "lib.ts",
        ("(n) => n", "(n, m) => n"),
        "use",
        "may_not_fit",
        "a type says how it is called",
        True,
    ),
    "ts, who implements it with fewer parameters": (
        {
            "lib.ts": "export interface Fills {\n  fill(n: number): number;\n}\n",
            "use.ts": 'import { Fills } from "./lib";\n\nexport class Small implements Fills {\n  fill(n: number) {\n    return n;\n  }\n}\n',
        },
        "lib.ts",
        ("(n: number)", "(n: number, m: number)"),
        "fill",
        "may_not_fit",
        "its parameters changed",
        False,
    ),
    "tsx, only another name for its props": (
        {
            "price.tsx": "export function Price(props: { n: number }) {\n  return <b>{props.n}</b>;\n}\n",
            "pay.tsx": 'import { Price } from "./price";\n\nexport function Pay() {\n  return <Price n={3} />;\n}\n',
        },
        "price.tsx",
        ("(props: { n: number }) {\n  return <b>{props.n}</b>", "(all: { n: number }) {\n  return <b>{all.n}</b>"),
        "Pay",
        "uses_it",
        "",
        False,
    ),
    "rust, a pub that is gone, used within the module": (
        {
            "Cargo.toml": CARGO["Cargo.toml"],
            "src/lib.rs": "pub mod price;\n",
            "src/price/mod.rs": "pub mod pay;\n\npub fn price(n: i32) -> i32 {\n    n\n}\n",
            "src/price/pay.rs": "use super::price;\n\npub fn pay() -> i32 {\n    price(3)\n}\n",
        },
        "src/price/mod.rs",
        ("pub fn price", "fn price"),
        "pay",
        "uses_it",
        "",
        False,
    ),
    **{
        f"{language}, seen from more places": (
            files,
            path,
            edit,
            "pay",
            "uses_it",
            "",
            False,
        )
        for language, files, path, edit in (
            (
                "rust",
                {
                    **CARGO,
                    "src/price.rs": "pub(crate) fn price(n: i32) -> i32 {\n    n\n}\n",
                    "src/pay.rs": "use crate::price::price;\n\npub fn pay() -> i32 {\n    price(3)\n}\n",
                },
                "src/price.rs",
                ("pub(crate) fn", "pub fn"),
            ),
            (
                "java",
                {
                    "Shop.java": "class Shop {\n  protected static int price(int n) { return n; }\n}\n",
                    "Pay.java": "class Pay {\n  int pay() { return Shop.price(3); }\n}\n",
                },
                "Shop.java",
                ("protected static", "public static"),
            ),
            (
                "typescript",
                {"price.ts": "function price(n: number) {\n  return n;\n}\n\nexport function pay() {\n  return price(3);\n}\n"},
                "price.ts",
                ("function price", "export function price"),
            ),
        )
    },
    "java, a method that only its package sees now": (
        {
            "a/P.java": "package a;\n\npublic class P {\n  protected static int f(int n) { return n; }\n}\n",
            "b/U.java": "package b;\n\nimport a.P;\n\nclass U extends P {\n  int use() { return P.f(1); }\n}\n",
        },
        "a/P.java",
        ("protected static", "static"),
        "use",
        "may_not_fit",
        "`protected` is gone",
        False,
    ),
    "rust, a tuple struct": (
        {
            **CARGO,
            "src/price.rs": "pub struct Meters(pub f64);\n",
            "src/pay.rs": "use crate::price::Meters;\n\npub fn pay() -> Meters {\n    Meters(1.0)\n}\n",
        },
        "src/price.rs",
        ("(pub f64)", "(pub f64, pub u8)"),
        "pay",
        "may_not_fit",
        "something that it declares changed",
        True,
    ),
    **{
        name: (
            {
                **CARGO,
                "src/price.rs": "pub struct Cart { pub a: i32 }\n",
                "src/pay.rs": "use crate::price::Cart;\n\npub fn pay() -> Cart {\n    Cart { a: 1 }\n}\n",
                "lib.ts": "export enum Kind { A, B }\nexport interface Bag { a: number; b: number }\n",
                "use.ts": 'import { Bag, Kind } from "./lib";\n\nexport const use = () => Kind.A;\nexport class Holds implements Bag {\n  a = 1;\n  b = 2;\n}\n',
            },
            path,
            edit,
            user,
            tier,
            why,
            tier != "uses_it",
        )
        for name, path, edit, user, tier, why in (
            ("rust, a struct over more lines", "src/price.rs", ("{ pub a: i32 }", "{\n    pub a: i32,\n}"), "pay", "uses_it", ""),
            (
                "rust, and with a field more",
                "src/price.rs",
                ("{ pub a: i32 }", "{\n    pub a: i32,\n    pub b: i32,\n}"),
                "pay",
                "will_break",
                "leaves out the new field `b`",
            ),
            ("ts, an enum over more lines", "lib.ts", ("{ A, B }", "{\n  A,\n  B,\n}"), "use", "uses_it", ""),
            (
                "ts, an interface over more lines",
                "lib.ts",
                ("{ a: number; b: number }", "{\n  a: number,\n  b: number,\n}"),
                "Holds",
                "uses_it",
                "",
            ),
        )
    },
    "c, what nobody can read": (
        {
            "price.c": "int price(int n) {\n    FOR_ALL(x, xs) { return n * 2; } END) ;\n}\n",
            "pay.c": "int price(int n);\n\nint pay(void) {\n    return price(3);\n}\n",
        },
        "price.c",
        ("n * 2", "n * 3"),
        "pay",
        "may_not_fit",
        "is not known",
        True,
    ),
    **{
        f"ts, a type, {name}": (
            {
                "lib.ts": f"export function price(n: {before}) {{\n  return n;\n}}\n",
                "use.ts": 'import { price } from "./lib";\n\nexport function use(x: any) {\n  return price(x);\n}\n',
            },
            "lib.ts",
            (f"n: {before}", f"n: {after}"),
            "use",
            tier,
            why,
            tier != "uses_it",
        )
        for name, before, after, tier, why in (
            ("another", "number", "string", "may_not_fit", "the type of `n` changed"),
            ("one more", "number", "number | string", "uses_it", ""),
            ("one less", "number | string", "number", "may_not_fit", "the type of `n` changed"),
            ("in another order", "number | string", "string | number", "uses_it", ""),
            ("one key more that can be left out", "{ a: number }", "{ a: number; b?: string }", "uses_it", ""),
            ("one key more", "{ a: number }", "{ a: number; b: string }", "may_not_fit", "the type of `n` changed"),
        )
    },
    "ts, a method with several signatures": (
        {
            "lib.ts": "export class Box {\n  fill(n: number): number;\n  fill(s: string, m: number): number;\n  fill(a: any, m?: number): number {\n"
            "    return 1;\n  }\n}\n",
            "use.ts": 'import { Box } from "./lib";\n\nexport function use(b: Box) {\n  return b.fill(1);\n}\n',
        },
        "lib.ts",
        ("fill(n: number): number;", "fill(n: number, m: string): number;"),
        "use",
        "will_break",
        "none of its signatures takes 1 argument",
        True,
    ),
    "ts, a constructor that fits everybody": (
        {
            "lib.ts": "export class Box {\n  size = 1;\n}\n",
            "use.ts": 'import { Box } from "./lib";\n\nexport function use() {\n  return new Box();\n}\n',
        },
        "lib.ts",
        ("  size = 1;\n", "  size = 1;\n  constructor() {}\n"),
        "use",
        "uses_it",
        "",
        False,
    ),
    "ts, a tagged template": (
        {
            "lib.ts": "export function price(n: any) {\n  return n;\n}\n",
            "use.ts": 'import { price } from "./lib";\n\nexport function use() {\n  return price`a`;\n}\n',
        },
        "lib.ts",
        ("(n: any)", "(n: any, m: number)"),
        "use",
        "may_not_fit",
        "without calling it",
        True,
    ),
    "java, a generic method": (
        {
            "Shop.java": "class Shop {\n  static <T> T price(T n) { return n; }\n}\n",
            "Use.java": "class Use {\n  Object use() {\n    return Shop.price(1);\n  }\n}\n",
        },
        "Shop.java",
        ("(T n)", "(T n, int m)"),
        "use",
        "will_break",
        "it takes 2 arguments now, and this gives 1",
        True,
    ),
    "rust, a lent self that is called through the trait": (
        {
            **CARGO,
            "src/price.rs": "pub trait Fills {\n    fn fill(&self) -> i32;\n}\n",
            "src/pay.rs": "use crate::price::Fills;\n\npub fn pay(f: &dyn Fills) -> i32 {\n    f.fill()\n}\n",
        },
        "src/price.rs",
        ("(&self)", "(&mut self)"),
        "pay",
        "may_not_fit",
        "how it takes `self` changed",
        True,
    ),
    "c, a macro before the function": (
        {
            "price.c": "SHOP_API int price(int n) {\n    return n * 2;\n}\n",
            "pay.c": "int price(int n);\n\nint pay(void) {\n    return price(3);\n}\n",
        },
        "price.c",
        ("n * 2", "n * 3"),
        "pay",
        "uses_it",
        "",
        False,
    ),
    "c, a macro before the function that takes one more": (
        {
            "price.c": "SHOP_API int price(int n) {\n    return n * 2;\n}\n",
            "pay.c": "int price(int n);\n\nint pay(void) {\n    return price(3);\n}\n",
        },
        "price.c",
        ("(int n)", "(int n, int m)"),
        "pay",
        "may_not_fit",
        "its parameters changed",
        True,
    ),
    "python, the base's __new__ called by super": (
        {
            "lib.py": "class Box:\n    def __new__(cls, n):\n        return object.__new__(cls)\n",
            "use.py": "from lib import Box\n\n\nclass Small(Box):\n    def __new__(cls, n):\n        return super().__new__(cls, n)\n",
        },
        "lib.py",
        ("(cls, n)", "(cls, n, m=0)"),
        "__new__",
        "uses_it",
        "",
        False,
    ),
    **{
        f"{language}, an interface gets a method, and who implements it {name}": (
            {**files, use: text.replace("MORE", more if has else "")},
            path,
            edit,
            told[0] if has else "Small",
            told[1] if has else "may_not_fit",
            "" if has else "it is new, and nothing here shows that this has it",
            not has,
        )
        for language, files, path, edit, use, text, more, told in (
            (
                "ts",
                {"lib.ts": "export interface Fills {\n  fill(): number;\n}\n"},
                "lib.ts",
                ("  fill(): number;\n", "  fill(): number;\n  empty(): void;\n"),
                "use.ts",
                'import { Fills } from "./lib";\n\nexport class Small implements Fills {\n  fill() {\n    return 1;\n  }\nMORE}\n',
                "  empty() {}\n",
                ("empty", "uses_it"),
            ),
            (
                "ts, below another class",
                {"lib.ts": "export interface Fills {\n  fill(): number;\n}\n"},
                "lib.ts",
                ("  fill(): number;\n", "  fill(): number;\n  empty(): void;\n"),
                "use.ts",
                'import { Fills } from "./lib";\n\nclass Base {\nMORE}\n\nexport class Small extends Base implements Fills {\n  fill() {\n    return 1;\n  }\n}\n',
                "  empty() {}\n",
                ("Small", "likely_affected"),
            ),
            (
                "ts, below another interface",
                {"lib.ts": "export interface Fills {\n  fill(): number;\n}\n"},
                "lib.ts",
                ("  fill(): number;\n", "  fill(): number;\n  empty(): void;\n"),
                "use.ts",
                'import { Fills } from "./lib";\n\ninterface Big extends Fills {}\n\nexport class Small implements Big {\n  fill() {\n    return 1;\n  }\nMORE}\n',
                "  empty() {}\n",
                ("Big", "likely_affected"),
            ),
            (
                "rust",
                {**CARGO, "src/price.rs": "pub trait Fills {\n    fn fill(&self) -> i32;\n}\n"},
                "src/price.rs",
                ("-> i32;\n", "-> i32;\n    fn empty(&self);\n"),
                "src/pay.rs",
                "use crate::price::Fills;\n\npub struct Small;\n\nimpl Fills for Small {\n    fn fill(&self) -> i32 {\n        1\n    }\nMORE}\n",
                "    fn empty(&self) {}\n",
                ("empty", "uses_it"),
            ),
        )
        for name, has in (("has it", True), ("does not", False))
    },
    **{
        f"python, {name}": (
            {
                "lib.py": "from functools import cached_property\n\n\nclass Box:\n    def __init__(self):\n        self._size = 1\n" + was,
                "use.py": f"from lib import Box\n\n\ndef use(b: Box):\n    {does}\n",
            },
            "lib.py",
            (was, now),
            "use",
            tier,
            why,
            tier == "will_break",
        )
        for field, prop, setter in (
            (
                "        self.size = 1\n",
                "\n    @property\n    def size(self):\n        return self._size\n",
                "\n    @size.setter\n    def size(self, n):\n        self._size = n\n",
            ),
        )
        for name, was, now, does, tier, why in (
            ("a field that is set is a property now", field, prop, "b.size = 3", "will_break", "without a setter now, and this sets it"),
            ("a field that is deleted is a property now", field, prop + setter, "del b.size", "will_break", "without a deleter now"),
            ("a field that is set has a setter now", field, prop + setter, "b.size += 1", "uses_it", ""),
            ("a field that is set is kept by a property", field, prop.replace("@", "@cached_"), "b.size += 1", "uses_it", ""),
            ("the setter is taken out, and this reads it", prop + setter, prop, "print(b.size)", "uses_it", ""),
        )
    },
    "python, a property in place of a field, and who reads it sets one of its own": (
        {
            "lib.py": "class Box:\n    def __init__(self):\n        self.size = 1\n",
            "use.py": "from lib import Box\n\n\nclass View:\n    def use(self, b: Box):\n        self.size = b.size\n",
        },
        "lib.py",
        ("        self.size = 1\n", "        self._size = 1\n\n    @property\n    def size(self):\n        return self._size\n"),
        "use",
        "uses_it",
        "",
        False,
    ),
    **{
        f"{language}, the same words in another order or number": (files, path, edit, "use", "may_not_fit", "declaration changed", False)
        for language, files, path, edit in (
            (
                "java",
                {
                    "Shop.java": "import java.util.List;\n\nclass Shop {\n  static List<String> names() { return null; }\n}\n",
                    "Pay.java": "class Pay {\n  Object use() { return Shop.names(); }\n}\n",
                },
                "Shop.java",
                ("List<String> names", "List<List<String>> names"),
            ),
            (
                "go",
                {
                    **GO_MOD,
                    "box/box.go": "package box\n\ntype Prices map[string]int\n",
                    "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use(p box.Prices) int { return len(p) }\n',
                },
                "box/box.go",
                ("map[string]int", "map[int]string"),
            ),
        )
    },
    "go, several results handed to another call": (
        {
            **GO_MOD,
            "box/box.go": "package box\n\nfunc Price(n int) int { return n }\n",
            "use.go": 'package shop\n\nimport "shop/box"\n\nfunc one(n int) int { return n }\n\nfunc use() int { return one(box.Price(1)) }\n',
        },
        "box/box.go",
        ("(n int) int { return n }", "(n int) (int, error) { return n, nil }"),
        "use",
        "may_not_fit",
        "its return type changed, and the text does not say",
        True,
    ),
    **{
        f"ts, a parameter that takes no undefined any more, given {given}": (
            {
                "lib.ts": f"export function price({was}) {{\n  return n;\n}}\n",
                "use.ts": f'import {{ price }} from "./lib";\n\nexport function use(x?: number) {{\n  return price({given});\n}}\n',
            },
            "lib.ts",
            (was, "n: number"),
            "use",
            tier,
            why,
            tier != "uses_it",
        )
        for was, given, tier, why in (
            ("n?: number", "x", "may_not_fit", "`n` takes no `undefined` any more"),
            ("n: number = 2", "-3", "uses_it", ""),
            ("n?: number", "x ?? 0", "uses_it", ""),
        )
    },
    **{
        f"{language}, a constructor takes one more that can be left out, and {user}": (files, path, edit, user, "uses_it", "", False)
        for language, files, path, edit in (
            (
                "python",
                {
                    "lib.py": "class Box:\n    def __init__(self, n):\n        self.n = n\n\n\nclass Small(Box):\n    pass\n\n\nx, y = Small(1), Box(1)\n"
                },
                "lib.py",
                ("(self, n)", "(self, n, m=0)"),
            ),
            (
                "ts",
                {
                    "lib.ts": "export class Box {\n  constructor(n: number) {}\n}\n\nclass Small extends Box {}\n\nexport const x = new Small(1);\nexport const y = new Box(1);\n"
                },
                "lib.ts",
                ("(n: number)", "(n: number, m?: number)"),
            ),
        )
        for user in ("Box", "Small")
    },
    "go, a result gets a name": (
        {
            **GO_MOD,
            "box/box.go": "package box\n\nfunc Price(n int) int { return n }\n",
            "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use() int { return box.Price(1) }\n',
        },
        "box/box.go",
        ("(n int) int {", "(n int) (total int) {"),
        "use",
        "uses_it",
        "",
        False,
    ),
    **{
        f"tsx, a hook that takes {name}": (
            {
                "use.ts": "export function usePrice(n: number) {\n  return n;\n}\n",
                "Pay.tsx": 'import { usePrice } from "./use";\n\nexport function Pay() {\n  const p = usePrice(3);\n  return <b>{p}</b>;\n}\n',
            },
            "use.ts",
            ("(n: number)", now),
            "Pay",
            tier,
            why,
            tier != "uses_it",
        )
        for name, now, tier, why in (
            ("one more", "(n: number, m: string)", "will_break", "it takes 2 arguments now, and this gives 1"),
            ("an option more", "(n: number, m?: string)", "uses_it", ""),
        )
    },
    "ts, the body of a route whose function is written in place": (
        {
            "app.ts": 'import express from "express";\n\nconst app = express();\n\napp.get("/orders", (req, res) => {\n  res.json({ total: 1 });\n});\n',
            "page.ts": 'export async function bill() {\n  const r = await fetch("/orders");\n  return r.json();\n}\n',
        },
        "app.ts",
        ("total: 1", "total: 2"),
        "bill",
        "uses_it",
        "",
        False,
    ),
    "ts, the function of a route that its own file alone names loses its export": (
        {
            "app.ts": 'import express from "express";\n\nconst app = express();\n\nexport function orders(req: any, res: any) {\n  res.json({ total: 1 });\n}\n\napp.get("/orders", orders);\n',
            "page.ts": 'export async function bill() {\n  const r = await fetch("/orders");\n  return r.json();\n}\n',
        },
        "app.ts",
        ("export function orders", "function orders"),
        "bill",
        "uses_it",
        "",
        False,
    ),
    "ts, a route gets a function before the one that it has": (
        {
            "app.ts": 'import express from "express";\n\nconst app = express();\n\napp.get("/orders", (req, res) => {\n  res.json({ total: 1 });\n});\n',
            "page.ts": 'export async function bill() {\n  const r = await fetch("/orders");\n  return r.json();\n}\n',
        },
        "app.ts",
        ('"/orders", (req', '"/orders", (a, b, next) => next(), (req'),
        "bill",
        "uses_it",
        "",
        False,
    ),
    "python, the function of a route gets another name": (
        {
            "app.py": 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/orders")\ndef orders():\n    return {"total": 1}\n',
            "page.ts": 'export async function bill() {\n  const r = await fetch("/orders");\n  return r.json();\n}\n',
        },
        "app.py",
        ("def orders()", "def list_orders()"),
        "bill",
        "uses_it",
        "",
        False,
    ),
    "ts, the function of a route takes one more": (
        {
            "app.ts": 'import express from "express";\n\nconst app = express();\n\napp.get("/orders", (req, res) => {\n  res.json({ total: 1 });\n});\n',
            "page.ts": 'export async function bill() {\n  const r = await fetch("/orders");\n  return r.json();\n}\n',
        },
        "app.ts",
        ("(req, res)", "(req, res, next)"),
        "bill",
        "uses_it",
        "",
        False,
    ),
    "python, a parameter with another name, and a call that gives by name": (
        {"lib.py": "def price(n):\n    return n\n", "use.py": "from lib import price\n\n\ndef use(row):\n    return price(**row)\n"},
        "lib.py",
        ("(n):\n    return n", "(count):\n    return count"),
        "use",
        "may_not_fit",
        "",
        True,
    ),
    "ts, a type that can be nothing": (
        {
            "lib.ts": "export type May = void | string;\nexport function price(n: number) {\n  return n;\n}\n",
            "use.ts": 'import { price } from "./lib";\n\nexport function use() {\n  return price(1);\n}\n',
        },
        "lib.ts",
        ("(n: number)", "(n: number, m: May)"),
        "use",
        "may_not_fit",
        "may be nothing",
        True,
    ),
    "c, a macro before another function": (
        {
            "price.c": "SHOP_API int other(int n) {\n    return n;\n}\n\nint price(int n) {\n    return n * 2;\n}\n",
            "pay.c": "int price(int n);\n\nint pay(void) {\n    return price(3);\n}\n",
        },
        "price.c",
        ("n * 2", "n * 3"),
        "pay",
        "uses_it",
        "",
        False,
    ),
    "go, a receiver by another name": (
        {
            **GO_MOD,
            "box/box.go": "package box\n\ntype Cart struct{ n int }\n\nfunc (c Cart) Size() int { return c.n }\n",
            "use.go": 'package shop\n\nimport "shop/box"\n\nfunc use(c box.Cart) int { return c.Size() }\n',
        },
        "box/box.go",
        ("(c Cart) Size() int { return c.n }", "(cart Cart) Size() int { return cart.n }"),
        "use",
        "uses_it",
        "",
        False,
    ),
    "python, the class of a constructor that is added": (
        {"lib.py": "class Box:\n    size = 1\n", "use.py": "from lib import Box\n\n\ndef use():\n    return Box()\n"},
        "lib.py",
        ("    size = 1\n", "    size = 1\n\n    def __init__(self, n=1):\n        self.n = n\n"),
        "use",
        "uses_it",
        "",
        False,
    ),
}


@pytest.mark.parametrize("case", WHOLE)
def test_what_is_read_of_a_whole_project(tmp_path: Path, case: str) -> None:
    files, path, edit, user, tier, why, fails = WHOLE[case]
    _, report = _changed(tmp_path, files, path, edit)
    said = _users(report)[user]
    assert said[0] == tier and why in said[1], said
    assert bool(_red(report)) == fails, (_red(report), _users(report))


def test_go_methods_of_one_name_that_move_are_compared_each_within_its_package(tmp_path: Path) -> None:
    def package(name: str, method: str) -> str:
        return f"package {name}\n\ntype Cart struct{{}}\n{method}"

    size = "\nfunc (c Cart) Size() int { return 1 }\n"
    files = {
        **GO_MOD,
        **{f"{name}/x.go": package(name, size) for name in ("a", "b")},
        "use.go": 'package shop\n\nimport (\n\t"shop/a"\n\t"shop/b"\n)\n\nfunc use(x a.Cart, y b.Cart) int { return x.Size() + y.Size() }\n',
    }
    root = tmp_path / "repo"
    write_repo(root, files)
    git(root, "commit", "-q", "-m", "base")
    now = {f"{name}/x.go": package(name, "") for name in ("a", "b")} | {f"{name}/size.go": f"package {name}\n{size}" for name in ("a", "b")}
    assert _users(build_report(_built(tmp_path, {**files, **now}), str(root), SPEC))["use"] == ("uses_it", "")


def test_who_implements_a_method_and_is_changed_with_it_is_not_told(tmp_path: Path) -> None:
    files = {
        **CARGO,
        "src/price.rs": "pub trait Fills {\n    fn fill(&self, n: i32) -> i32;\n}\n",
        "src/pay.rs": "use crate::price::Fills;\n\npub struct Small;\n\nimpl Fills for Small {\n    fn fill(&self, n: i32) -> i32 {\n        n\n    }\n}\n",
    }
    root = tmp_path / "repo"
    write_repo(root, files)
    git(root, "commit", "-q", "-m", "base")
    now = files | {path: files[path].replace("n: i32)", "n: i32, m: i32)") for path in ("src/price.rs", "src/pay.rs")}
    report = build_report(_built(tmp_path, now), str(root), SPEC)
    assert not {tier for tier, _ in _users(report).values()} & {"will_break", "may_not_fit"} and _red(report) == []


def test_a_go_function_that_moves_is_compared_within_its_package_and_asked_anew_in_another(tmp_path: Path) -> None:
    def package(name: str, result: str) -> str:
        return f"package {name}\n\nfunc New(n int) int {{ return {result} }}\n\nfunc Stay() {{}}\n"

    use = 'package shop\n\nimport (\n\t"shop/a"\n\t"shop/b"\n)\n\nfunc use() int { return a.New(1) + b.New(2) }\n'
    files = {**GO_MOD, "a/x.go": package("a", "n"), "b/x.go": package("b", "-n"), "use.go": use}
    stays = {f"{name}/x.go": f"package {name}\n\nfunc Stay() {{}}\n" for name in ("a", "b")}
    moved = {f"{name}/new.go": f"package {name}\n\nfunc New(n int) int {{ return n }}\n" for name in ("a", "b")}
    other = {
        "a/x.go": stays["a/x.go"],
        "b/new.go": "package b\n\nfunc Made(n int) int { return n }\n",
        "use.go": use.replace("a.New", "b.Made"),
    }
    for name, now, said in (
        ("within", {**stays, **moved}, ("uses_it", "")),
        ("away", other, None),
        ("away and forgotten", {**other, "b/new.go": other["b/new.go"].replace("n int", "n int, m int")}, "will_break"),
    ):
        root = tmp_path / name / "repo"
        write_repo(root, files)
        git(root, "commit", "-q", "-m", "base")
        report = build_report(_built(tmp_path / name, {**files, **now}), str(root), SPEC)
        found = _users(report).get("use")
        assert found == said if not isinstance(said, str) else found is not None and found[0] == said, (name, found)


def test_who_implements_a_method_with_other_parameters_breaks_where_the_compiler_asks_for_it(tmp_path: Path) -> None:
    files = {
        **CARGO,
        "src/price.rs": "pub trait Fills {\n    fn fill(&self, n: i32) -> i32;\n}\n",
        "src/pay.rs": "use crate::price::Fills;\n\npub struct Small;\n\nimpl Fills for Small {\n    fn fill(&self, n: i32) -> i32 {\n        n\n    }\n}\n\n"
        "pub fn through<T: Fills>(f: T) -> i32 {\n    f.fill(1)\n}\n",
    }
    _, report = _changed(tmp_path, files, "src/price.rs", ("n: i32)", "n: i32, m: i32)"))
    users = _users(report)
    assert users["fill"][0] == "will_break" and users["through"] == ("will_break", "`fill`: it takes 2 arguments now, and this gives 1")


def test_what_a_lost_base_brought_is_read_once_and_not_for_each_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """It hangs on the class alone, and to read it for each caller was nearly all the time of a report (dateutil c196c1a03)."""
    asked = []
    monkeypatch.setattr(bases, "brings_nothing", lambda *of: asked.append(of) or brings_nothing(*of))
    use = "from shop import Cart\n\n\ndef one(c: Cart):\n    return c, Cart()\n\n\ndef two():\n    return Cart(), Cart()\n"
    shop = "class Base:\n    n = 1\n\n\nclass Cart(Base):\n    pass\n"
    _, report = _changed(tmp_path, {"shop.py": shop, "use.py": use}, "shop.py", ("Cart(Base)", "Cart"))
    assert {row["name"] for row in report["tiers"]["may_not_fit"]} == {"one", "two"}
    assert len(asked) == 1


def test_without_a_change_nobody_is_said_to_break(tmp_path: Path) -> None:
    files, path, body, _, _ = LANGUAGES["python"]
    adapter, _ = _changed(tmp_path, files, path, body)
    data = impact_data(adapter, "price.py:price:Function")
    assert data["tiers"]["will_break"] == [] and {r["name"] for r in data["tiers"]["uses_it"]} >= {"pay", "spreads", "hands_on"}
    said = format_impact_answer("price.py:price:Function", adapter, 1)
    assert "`pay`:4 -- calls it directly" in said and "`hands_on`:16 -- uses it directly" in said and "will break" not in said


@pytest.mark.parametrize(
    ("names", "told"),
    [
        ("export default createLogger;", "uses_it"),
        ("export const table = [createLogger];", "uses_it"),
        ("register(createLogger);", "may_not_fit"),
    ],
    ids=["an export", "a constant", "the file itself"],
)
def test_a_value_that_a_file_calls_outside_every_function_is_no_call_of_its_maker(tmp_path: Path, names: str, told: str) -> None:
    """``log("x")`` gives ``createLogger`` nothing, whatever else of the file names it."""
    files = {
        "log.ts": "export function createLogger(name: string) {\n  return (text: string) => console.log(name, text);\n}\n",
        "made.ts": 'import { createLogger } from "./log";\n\nexport const { log } = { log: createLogger("a") };\n',
        "use.ts": 'import { createLogger } from "./log";\nimport { log } from "./made";\n\ndeclare function register(f: unknown): void;\n'
        f'log("x");\n{names}\n',
    }
    _, report = _changed(tmp_path, files, "log.ts", ("(name: string)", "(name: string, level: number)"))
    assert _users(report)["use.ts"][0] == told
