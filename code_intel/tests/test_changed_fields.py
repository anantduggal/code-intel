"""One field of a class changes: the answer names the field, who sets and reads it, and the places that name it, and who calls the class's methods
is not said to break. Each case is a two-commit repository with a graph built at its head by the command line."""

from __future__ import annotations

import ast
import itertools
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.db import GraphStore
from code_intel.explorer.changes import changes_payload
from code_intel.mcp.tools.diff_impact import format_diff_impact
from code_intel.pr.fields import _made_there
from code_intel.pr.markdown import render_markdown
from code_intel.pr.report import build_report
from code_intel.review.class_fields import field_lines
from code_intel.review.file_values import Value
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_tier_rule import _built

SPEC = "HEAD~1..HEAD"

PY = {
    "order.py": """class Base:
    pass


class Order(Base):
    total: int = 0
    note = ""

    def ship(self):
        return self.note

    def pay(self):
        return self.total
""",
    "use.py": """from order import Order


def ships(order: Order):
    return order.ship()


def ships_new():
    order = Order()
    return order.ship()


def reads(order: Order):
    return order.total


def pays():
    return Order().pay()
""",
}
TS = {
    "order.ts": """export class Base {}
export class Order extends Base {
  total: number = 0;
  note = "";

  ship() {
    return this.note;
  }

  pay() {
    return this.total;
  }
}
""",
    "use.ts": """import { Order } from "./order";

export function ships(order: Order) {
  return order.ship();
}

export function reads(order: Order) {
  return order.total;
}

export function pays(order: Order) {
  return order.pay();
}
""",
}
GO = {
    "go.mod": "module shop\n\ngo 1.22\n",
    "order.go": """package shop

type Base struct{}

type Order struct {
	Base
	total int
	note  string
}

func (o *Order) ship() string { return o.note }

func (o *Order) pay() int { return o.total }
""",
    "use.go": """package shop

func ships(o *Order) string { return o.ship() }

func reads(o *Order) int { return o.total }

func pays(o *Order) int { return o.pay() }
""",
}
RUST = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub mod order;\npub mod usage;\n",
    "src/order.rs": """#[derive(Clone)]
pub struct Order {
    pub total: i32,
    pub note: String,
}

impl Order {
    pub fn ship(&self) -> usize {
        self.note.len()
    }

    pub fn pay(&self) -> i32 {
        self.total
    }
}
""",
    "src/usage.rs": """use crate::order::Order;

pub fn ships(order: &Order) -> usize {
    order.ship()
}

pub fn reads(order: &Order) -> i32 {
    order.total
}

pub fn pays(order: &Order) -> i32 {
    order.pay()
}
""",
}
#: files, the declaration, a field's old and new line, a method's old and new line, the type's old and new header
LANGUAGES: dict[str, tuple[dict[str, str], str, tuple[str, str], tuple[str, str], tuple[str, str]]] = {
    "python": (
        PY,
        "order.py",
        ("total: int = 0", "total: float = 0"),
        ("return self.total", "return self.total + 1"),
        ("class Order(Base)", "class Order(Base, dict)"),
    ),
    "typescript": (
        TS,
        "order.ts",
        ("total: number = 0", "total: bigint = 0n"),
        ("return this.total", "return this.total + 1"),
        ("class Order extends Base", "class Order"),
    ),
    "go": (GO, "order.go", ("total int", "total int64"), ("{ return o.total }", "{ return o.total + 1 }"), ("\tBase\n", "\t*Base\n")),
    "rust": (
        RUST,
        "src/order.rs",
        ("pub total: i32", "pub total: i64"),
        ("        self.total", "        self.total + 1"),
        ("pub struct Order {", "pub(crate) struct Order {"),
    ),
}


#: Those whose fields are symbols of the graph, linked from who sets and who reads them
LINKED = ("python", "typescript", "go", "rust")


def _changed(tmp_path: Path, files: dict[str, str], path: str, *edits: tuple[str, str]) -> tuple[GraphStore, dict[str, Any]]:
    """The graph and the report after *edits* in *path*."""
    root = tmp_path / "repo"
    write_repo(root, files)
    git(root, "commit", "-q", "-m", "base")
    text = files[path]
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    adapter = _built(tmp_path, {**files, path: text})
    return adapter, build_report(adapter, str(root), SPEC)


def _tier(report: dict[str, Any], name: str) -> str | None:
    return next((tier for tier, rows in report["tiers"].items() for r in rows if r["name"] == name), None)


def _field(report: dict[str, Any], name: str) -> tuple[str, dict[str, list[int]]]:
    (found,) = [f for f in report["fields"] if f["name"] == name]
    at: dict[str, list[int]] = {}
    for ref in (*(found["set_at"] or ()), *(found["read_at"] or ()), *found["named_at"]):
        at[ref["file_path"]] = sorted({*at.get(ref["file_path"], ()), *ref["lines"]})
    return found["change"], at


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_changed_field_breaks_no_caller_of_a_method(tmp_path: Path, language: str) -> None:
    files, path, edit, _, _ = LANGUAGES[language]
    adapter, report = _changed(tmp_path, files, path, edit)
    assert report["tiers"]["will_break"] == []
    if language == "rust":  # there a type is not linked to the code that only names it
        assert _tier(report, "ships") is None and _tier(report, "pays") is None
    use = next(p for p in files if p.rsplit("/", 1)[-1].startswith("us"))
    line = next(n for n, text in enumerate(files[use].splitlines(), 1) if ".total" in text)
    change, named = _field(report, "total")
    assert change == "changed" and named[use] == [line]
    assert [c["name"] for c in report["changed"]] == ["Order"]
    reply = format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "")
    said = "read at " if language in LINKED else "who reads it is not known from the graph; "
    assert f"## Changed fields (1)\n\n- Order.total changed: {said}" in reply
    assert f"{use}:{line}" in reply and "WILL BREAK" not in reply and "safe to ship" not in reply


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_changed_method_is_used_directly_by_its_own_callers(tmp_path: Path, language: str) -> None:
    files, path, field, method, _ = LANGUAGES[language]
    _, report = _changed(tmp_path, files, path, field, method)
    assert _tier(report, "pays") == "uses_it"
    assert _tier(report, "ships") != "uses_it"


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_changed_header_counts_for_the_whole_class(tmp_path: Path, language: str) -> None:
    files, path, field, _, header = LANGUAGES[language]
    for name, edits in {"alone": [header], "with a field": [header, field]}.items():
        _, report = _changed(tmp_path / name, files, path, *edits)
        assert (_tier(report, "ships"), _tier(report, "pays")) == ("may_not_fit", "may_not_fit"), name
        assert [f["name"] for f in report["fields"]] == (["total"] if field in edits else [])


def test_who_only_names_the_class_is_likely_affected(tmp_path: Path) -> None:
    files, path, edit, _, _ = LANGUAGES["python"]
    _, report = _changed(tmp_path, files, path, edit)
    assert {name: _tier(report, name) for name in ("reads", "ships", "ships_new")} == dict.fromkeys(
        ("reads", "ships", "ships_new"), "likely_affected"
    )


DATA = {
    "order.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Order:\n    total: int\n    note: str = ''\n\n    def ship(self):\n        return 1\n",
    "use.py": "from order import Order\n\n\ndef builds():\n    return Order(1)\n\n\ndef ships(order: Order):\n    return order.ship()\n",
}
HEAD = "import dataclasses\nimport typing as t\nfrom dataclasses import KW_ONLY, InitVar, dataclass, field\nfrom typing import ClassVar, NamedTuple\n\n\n"
FUTURE = "from __future__ import annotations\n\n"
TOTAL = "    total: int\n"
#: what stands before the class's fields, the fields before, the fields after, the call that builds one
CONSTRUCTORS = {
    "a required field": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: int\n", "Order(1)"),
    "renamed": ("@dataclass\nclass Order:\n", TOTAL, "    amount: int\n", "Order(total=1)"),
    "renamed, given by its place": ("@dataclass\nclass Order:\n", TOTAL, "    amount: int\n", "Order(1)"),
    "moved, given by name": (
        "@dataclass\nclass Order:\n",
        TOTAL + "    tax: str\n",
        "    tax: str\n" + TOTAL,
        "Order(total=1, tax='x').total + 1",
    ),
    "a required field, arguments from a list": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: int = 0\n", "Order(*[1])"),
    "retyped": ("@dataclass\nclass Order:\n", TOTAL, "    total: float\n", "Order(1)"),
    "with a default": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: int = 1\n", "Order(1)"),
    "field() without a default": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: int = field()\n", "Order(1)"),
    "field(repr=False)": (
        "@dataclasses.dataclass\nclass Order:\n",
        TOTAL,
        TOTAL + "    units: int = dataclasses.field(repr=False)\n",
        "Order(1)",
    ),
    "field(default=1)": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: int = field(default=1)\n", "Order(1)"),
    "field(default_factory=list)": (
        "@dataclass\nclass Order:\n",
        TOTAL,
        TOTAL + "    units: list = field(default_factory=list)\n",
        "Order(1)",
    ),
    "field(init=False)": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: int = field(init=False)\n", "Order(1)"),
    "a default taken away": ("@dataclass\nclass Order:\n", "    total: int = 0\n", TOTAL, "Order()"),
    "a class variable": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: ClassVar[int]\n", "Order(1)"),
    "a class variable in quotes": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: 't.ClassVar[int]'\n", "Order(1)"),
    "a class variable in quotes, all annotations kept as text": (
        FUTURE + "@dataclass\nclass Order:\n",
        TOTAL,
        TOTAL + "    units: 't.ClassVar[int]'\n",
        "Order(1)",
    ),
    "an argument that is no field": ("@dataclass\nclass Order:\n", TOTAL, TOTAL + "    units: InitVar[int]\n", "Order(1)"),
    "moved": ("@dataclass\nclass Order:\n", TOTAL + "    tax: str\n", "    tax: str\n" + TOTAL, "Order(1, 'x').total + 1"),
    "moved, by keyword only": (
        "@dataclass(kw_only=True)\nclass Order:\n",
        TOTAL + "    tax: str\n",
        "    tax: str\n" + TOTAL,
        "Order(total=1, tax='x').total + 1",
    ),
    "by keyword only from here": ("@dataclass\nclass Order:\n", TOTAL, "    _: KW_ONLY\n" + TOTAL, "Order(1)"),
    "no constructor made": ("@dataclass(init=False)\nclass Order:\n", TOTAL, TOTAL + "    units: int\n", "Order()"),
    "a constructor of its own": (
        "@dataclass\nclass Order:\n    def __init__(self):\n        pass\n\n",
        TOTAL,
        TOTAL + "    units: int\n",
        "Order()",
    ),
    "a base's field said again": (
        "@dataclass\nclass Base:\n    units: int\n\n\n@dataclass\nclass Order(Base):\n",
        TOTAL,
        TOTAL + "    units: float\n",
        "Order(1, 2)",
    ),
    "a named tuple": ("class Order(NamedTuple):\n", TOTAL, TOTAL + "    units: int\n", "Order(1)"),
    "a named tuple, with a default": ("class Order(t.NamedTuple):\n", TOTAL, TOTAL + "    units: int = 1\n", "Order(1)"),
    "a plain class": ("class Order:\n", TOTAL, TOTAL + "    units: int\n", "Order()"),
    "a plain base": ("class Record:\n    pass\n\n\nclass Order(Record):\n", TOTAL, TOTAL + "    units: int\n", "Order()"),
    "a plain class on a dataclass": (
        "@dataclass\nclass Base:\n    a: int\n\n\nclass Order(Base):\n",
        TOTAL,
        TOTAL + "    units: int\n",
        "Order(1)",
    ),
}


def test_who_builds_a_class_breaks_when_python_refuses_the_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Python is the judge: each call runs on the old class, and on the new one or not. Each class is a module of one repository."""

    def runs(text: str, call: str) -> bool:
        module = types.ModuleType("order")
        monkeypatch.setitem(sys.modules, "order", module)  # where the dataclasses module looks up an annotation in quotes
        exec(compile(text, "order.py", "exec", dont_inherit=True), module.__dict__)
        try:
            eval(call, module.__dict__)
        except TypeError:
            return False
        return True

    old, new, uses, tiers = {}, {}, {}, {}
    for n, (way, (head, before, after, call)) in enumerate(CONSTRUCTORS.items()):
        head = (FUTURE if head.startswith(FUTURE) else "") + HEAD + head.removeprefix(FUTURE)
        assert runs(head + before, call), way
        tiers[way] = "likely_affected" if runs(head + after, call) else "will_break"
        old[f"order{n}.py"], new[f"order{n}.py"] = head + before, head + after
        uses[f"use{n}.py"] = f"from order{n} import Order\n\n\ndef builds{n}():\n    return {call}\n"
    write_repo(root := tmp_path / "repo", old | uses)
    git(root, "commit", "-q", "-m", "base")
    report = build_report(_built(tmp_path, new | uses), str(root), SPEC)
    assert {way: _tier(report, f"builds{n}") for n, way in enumerate(CONSTRUCTORS)} == tiers
    assert {line for r in report["tiers"]["will_break"] for line, *_ in r["called_at"]} == {5}  # the call, not the def around it


REFUSED = "`Order`: what it gives to build one is refused now"
THREE = "    a: int = 0\n    b: int = 0\n    c: int = 0\n"
LESS = THREE.replace("    b: int = 0\n", "")
ORDER = "@dataclass\nclass Order:\n"
#: what stands before the fields, the fields before and after, what the same change makes of a function that builds one, and why it breaks
WHO_BUILDS = {
    "corrected, a field less": (ORDER, THREE, LESS, "return Order(1, None, 3)", "return Order(1, 3)", None),
    "corrected, a named tuple": ("class Order(NamedTuple):\n", THREE, LESS, "return Order(1, 2, 3)", "return Order(1, 3)", None),
    "corrected, a field of the class above": (
        "@dataclass\nclass Base:\n    z: int\n\n\n@dataclass\nclass Order(Base):\n",
        "    a: int\n    b: int\n",
        "    b: int\n",
        "return Order(1, 2, 3)",
        "return Order(1, 3)",
        None,
    ),
    "corrected, over some lines": (
        ORDER,
        THREE,
        LESS,
        "return Order(\n        1,\n        2,\n        3,\n    )",
        "return Order(\n        1,\n        3,\n    )",
        None,
    ),
    "corrected, a required field more": (ORDER, TOTAL, TOTAL + "    units: int\n", "return Order(1)", "return Order(1, 2)", None),
    "corrected wrongly": (ORDER, TOTAL + "    tax: str\n", TOTAL, "return Order(1, 'x')", "return Order(2, 'x')", REFUSED),
    "corrected, two that mirror each other": (
        ORDER,
        "    a: int\n    b: int\n",
        "    b: int\n    a: int\n",
        "one = Order(1, 2)\n    two = Order(2, 1)\n    return one, two",
        "one = Order(2, 1)\n    two = Order(1, 2)\n    return one, two",
        None,
    ),
    "new, and it never fitted": (
        ORDER,
        TOTAL,
        TOTAL + "    units: int = 0\n",
        "return Order(1)",
        "try:\n        return Order()\n    except TypeError:\n        return Order(1)",
        None,
    ),
    "one of two corrected": (
        ORDER,
        THREE,
        LESS,
        "one = Order(1, None, 3)\n    return one, Order(4, 5)",
        "one = Order(1, 3)\n    return one, Order(4, 5)",
        "`Order`: what it gives for `b` goes to `c` now",
    ),
    "left, the lines around it are written": (
        ORDER,
        THREE,
        LESS,
        "one = 1\n    made = Order(1, 2)\n    two = 2\n    return one, made, two",
        "one = 2\n    made = Order(1, 2)\n    two = 3\n    return one, made, two",
        "`Order`: what it gives for `b` goes to `c` now",
    ),
    "left, the lines around it go": (
        ORDER,
        THREE,
        LESS,
        "one = 1\n    made = Order(1, 2)\n    two = 2\n    return made",
        "made = Order(1, 2)\n    return made",
        "`Order`: what it gives for `b` goes to `c` now",
    ),
    "left, it goes to another field": (ORDER, THREE, LESS, "return Order(1, 2)", None, "`Order`: what it gives for `b` goes to `c` now"),
    "left, refused": (ORDER, THREE, LESS, "return Order(b=2)", None, REFUSED),
    "left, one of each": (ORDER, THREE, LESS, "return Order(1, 2), Order(1, 2, 3)", None, REFUSED),
    "left, a field renamed in its place": (ORDER, THREE, THREE.replace("b:", "units:"), "return Order(1, 2, 3)", None, None),
    "left, arguments from a list": (ORDER, THREE, LESS, "return Order(1, *[2, 3])", None, None),
}


def test_a_caller_that_the_same_change_corrects_does_not_break(tmp_path: Path) -> None:
    """What a corrected call gave by place on the old constructor put it in red. Who was left is told as before, and so is who is refused."""
    old, new = {}, {}
    for n, (head, before, after, call, corrected, _) in enumerate(WHO_BUILDS.values()):
        old[f"order{n}.py"], new[f"order{n}.py"] = HEAD + head + before, HEAD + head + after
        old[f"use{n}.py"], new[f"use{n}.py"] = (
            f"from order{n} import Order\n\n\ndef builds{n}():\n    {said}\n" for said in (call, corrected or call)
        )
    write_repo(root := tmp_path / "repo", old)
    git(root, "commit", "-q", "-m", "base")
    report = build_report(_built(tmp_path, new), str(root), SPEC)
    said = {r["name"]: r.get("why") for r in report["tiers"]["will_break"]}
    assert {way: said.get(f"builds{n}") for n, way in enumerate(WHO_BUILDS)} == {way: why for way, (*_, why) in WHO_BUILDS.items()}


def test_what_a_library_makes_of_a_field_may_break(tmp_path: Path) -> None:
    """A library's class makes the constructor: what it does with a field is not in this repository."""
    text = "from pydantic import BaseModel, Field\n\n\nclass Base(BaseModel):\n    pass\n\n\nclass Order(Base):\n    total: int\n"
    files = {"order.py": text, "use.py": "from order import Order\n\n\ndef builds():\n    return Order(total=1)\n"}
    for i, line in enumerate(("units: int", "units: int = Field(gt=0)", "units: int = 1")):
        _, report = _changed(tmp_path / str(i), files, "order.py", ("    total: int\n", f"    total: int\n    {line}\n"))
        assert _tier(report, "builds") == "likely_affected", line


#: How a class whose field changes makes its constructor
MAKERS = {
    "dataclass": "@dataclass\nclass Rate{n}:\n",
    "by keyword": "@dataclass(kw_only=True)\nclass Rate{n}:\n",
    "slots": "@dataclass(slots=True)\nclass Rate{n}:\n",
    "named tuple": "class Rate{n}(NamedTuple):\n",
    "plain": "class Rate{n}:\n",
}
#: What becomes of its one field ``total: int``
CHANGES = {
    "required": TOTAL + "    units: int\n",
    "with a default": TOTAL + "    units: int = 1\n",
    "first, with a default": "    units: int = 1\n    total: int = 0\n",
    "required, by keyword": TOTAL + "    units: int = field(kw_only=True)\n",
    "not in the constructor": TOTAL + "    units: int = field(init=False, default=1)\n",
    "a list": TOTAL + "    units: list = []\n",
    "a default for total": "    total: int = 0\n",
    "renamed": "    amount: int\n",
}
#: The class below it
BELOW = {
    "dataclass, required": "@dataclass\nclass Below{n}(Rate{n}):\n    extra: str\n",
    "dataclass, with a default": "@dataclass\nclass Below{n}(Rate{n}):\n    extra: str = ''\n",
    "dataclass, by keyword": "@dataclass(kw_only=True)\nclass Below{n}(Rate{n}):\n    extra: str\n",
    "dataclass, no field": "@dataclass\nclass Below{n}(Rate{n}):\n    pass\n",
    "dataclass, the field said again": "@dataclass\nclass Below{n}(Rate{n}):\n    units: int\n",
    "dataclass, the field said again with a default": "@dataclass\nclass Below{n}(Rate{n}):\n    units: int = 2\n",
    "dataclass without a constructor": "@dataclass(init=False)\nclass Below{n}(Rate{n}):\n    extra: str\n",
    "plain": "class Below{n}(Rate{n}):\n    pass\n",
    "a constructor of its own": "class Below{n}(Rate{n}):\n    def __init__(self, *args):\n        self.args = args\n",
    "two steps down": "class Between{n}(Rate{n}):\n    pass\n\n\n@dataclass\nclass Below{n}(Between{n}):\n    extra: str\n",
}
#: The calls that are tried; one that Python takes before the change is what the code says
CALLS = ("(1, 'a')", "(total=1, extra='a')", "(1, extra='a')", "(1, 2)", "(total=1, units=2)", "(1)", "(total=1)", "()")


def _defined(text: str) -> dict[str, Any] | None:
    space: dict[str, Any] = {"__name__": __name__}
    try:
        exec(compile(HEAD + text, "order.py", "exec", dont_inherit=True), space)
    except (TypeError, ValueError, AttributeError):
        return None
    return space


def _object(space: dict[str, Any], call: str) -> dict[str, Any] | None:
    """What the fields of the object that a call builds hold; None when Python refuses the call."""
    try:
        made = eval(call, space)
    except (TypeError, AttributeError):  # the second: a dataclass below a named tuple, whose fields cannot be set
        return None
    return {name: getattr(made, name) for name in ("total", "units", "extra") if hasattr(made, name)}


def test_python_judges_every_call_of_a_changed_class_and_of_one_below(tmp_path: Path) -> None:
    """Every maker, change and class below together, in one repository. A class is in the first tier exactly where Python
    refuses its statement now, and a function that builds one where Python refuses its call or gives a value to another field."""
    before, after, uses, breaks = [], [], ["import order\n"], {}
    for n, (maker, change, below) in enumerate(itertools.product(MAKERS.values(), CHANGES.values(), BELOW.values())):
        if maker == MAKERS["named tuple"] and "@dataclass" in below:
            continue  # it could not set its fields: those of a tuple are read-only, so no such class builds an object
        rate, new, under = ((text + "\n\n").replace("{n}", str(n)) for text in (maker + TOTAL, maker + change, below))
        for name, old_text, new_text in ((f"Rate{n}", rate, new), (f"Below{n}", rate + under, new + under)):
            then, now = _defined(old_text), _defined(new_text)
            if then is None:
                continue
            if name.startswith("Below"):
                breaks[name] = now is None
            took = [(call, held) for call in CALLS if (held := _object(then, name + call)) is not None]
            for i, (call, held) in enumerate({took[0][0]: took[0], took[-1][0]: took[-1]}.values() if took else ()):
                uses.append(f"def {name.lower()}_{i}():\n    return order.{name}{call}\n")
                holds = _object(now, name + call) if now is not None else None
                breaks[f"{name.lower()}_{i}"] = holds is None or any(holds.get(k, v) != v for k, v in held.items())
        before.append(rate + under)
        after.append(new + under)
    files = {"order.py": HEAD + "".join(before), "use.py": "\n\n".join(uses)}
    write_repo(root := tmp_path / "repo", files)
    git(root, "commit", "-q", "-m", "base")
    report = build_report(_built(tmp_path, {**files, "order.py": HEAD + "".join(after)}), str(root), SPEC)
    said = {r["name"] for r in report["tiers"]["will_break"]}
    assert 100 < sum(breaks.values()) < len(breaks) - 100
    assert {name for name, broken in breaks.items() if broken != (name in said)} == set()


def test_a_function_that_a_type_declares_may_not_fit_its_own_callers(tmp_path: Path) -> None:
    """The graph has a symbol for it, whichever way it is written; a plain field beside it is one all the same."""
    form = (
        'import type { Props } from "./props";\n\nexport function Form({ onSave }: Props) {\n  onSave(1);\n}\n\n'
        "export function Other(props: Props) {\n  props.onSave(1);\n}\n\nexport function Closes(props: Props) {\n  props.onClose();\n}\n"
    )
    for i, (head, how) in enumerate(
        [
            ("interface Props", "onSave: (n: number) => void;"),
            ("interface Props", "onSave(n: number): void;"),
            ("type Props =", "onSave: (n: number) => void;"),
        ]
    ):
        files = {"props.ts": f"export {head} {{\n  note: string;\n  {how}\n  onClose: () => void;\n}}\n", "form.tsx": form}
        _, report = _changed(tmp_path / str(i), files, "props.ts", ("n: number", "n: number, m: number"), ("note: string", "note: number"))
        assert [_tier(report, name) for name in ("Form", "Other", "Closes")] == ["will_break", "will_break", None], (head, how)
        assert [f["name"] for f in report["fields"]] == ["note"], (head, how)


def test_a_renamed_field_is_one_removed_and_one_added(tmp_path: Path) -> None:
    files = {**DATA, "bill.py": "def bill(order, row):\n    return order.total + row['total'], 'the total'\n"}
    adapter, report = _changed(tmp_path, files, "order.py", ("total: int", "amount: int"))
    assert _field(report, "total") == ("removed", {"bill.py": [2]})
    assert _field(report, "amount") == ("added", {"use.py": [5]})  # the graph knows that ``Order(5, ...)`` sets it
    root = str(tmp_path / "repo")
    assert "`Order.total`" in render_markdown(report)
    assert any("Order.total removed" in note and "bill.py:2" in note for note in changes_payload(adapter, root, SPEC)["notes"])


def test_a_comment_on_a_field_changes_no_code(tmp_path: Path) -> None:
    for language, comment in {"python": "  # cents", "typescript": " // cents", "go": " // cents", "rust": " // cents"}.items():
        files, path, (line, _), _, _ = LANGUAGES[language]
        whole = next(x for x in files[path].splitlines() if line in x)
        _, report = _changed(tmp_path / language, files, path, (whole + "\n", whole + comment + "\n"))
        assert ([c["change"] for c in report["changed"]], report["fields"], report["counts"]["affected"]) == (["text"], [], 0), language


#: A file with one class around a field, by language, and what the field is written as: first one way, then in others
CLASSES = {
    "a.py": "class Till:\n    {}\n",
    "a.tsx": "export class Till {{\n  {}\n}}\n",
    "a.go": "package a\n\ntype Till struct {{\n\t{}\n}}\n",
    "a.rs": "pub struct Till {{\n    {}\n}}\n",
}
SAME = {
    "a.py": [
        ("kind = 'a'", ['kind = "a"', "kind = ('a')", 'kind = (\n        "a"  # why\n    )', "kind = '' 'a'"]),
        ("rows = {'a': 0xff}", ['rows = {"a": 0xFF}', "rows = {\n        'a': 0xff,\n    }"]),
    ],
    "a.tsx": [
        ("kind = 'it\\'s';", ['kind = "it\'s"', "kind = ('it\\'s');", "kind =\n    // why\n    'it\\'s';"]),
        ("at = { 'x': 0xFF, y: [1, 2] };", ["at = { x: 0xff, 'y': [1, 2] }", "at = {\n    'x': 0xFF,\n    y: [1, 2,],\n  };"]),
        ("kind = 'a';", ["kind = `a`;"]),
        ("rates = [0.5, 5, 1e5];", ["rates = [.50, 5., 1.0E+5];"]),
        ("names: [string];", ["names: [\n    string,\n  ];"]),
        ("rows = new Map();", ["rows = new Map;"]),
        ("sort: { 'a': string };", ["sort: { a: string };"]),
        ("'sort': string;", ["sort: string;"]),
        ("ways = [(n) => n];", ["ways = [n => n]"]),
        ("ways = [(n) => (n + 1)];", ["ways = [(n) => n + 1];"]),
        ("line = `a ${go('b')}`;", ['line = `a ${go("b")}`']),
        ("runs = [() => { go(); }];", ["runs = [() => { ;go() }]"]),
        (
            "sort: { a: 'x' | 'y'; b: 1 };",
            ['sort: { a: ("x" | "y"), b: 1 }', "sort: {\n    a:\n      | 'x'\n      | 'y';\n    b: 1;\n  };"],
        ),
    ],
    "a.go": [
        ("Rows [0X1F]int", ["Rows [0x1f]int", "Rows [0X1F](int)", "Rows [0X1F]int // why"]),
        ("Pay func(int) (error)", ["Pay func(int) error"]),
        ("Pay func(int, string)", ["Pay func(\n\t\tint,\n\t\tstring,\n\t)"]),
    ],
    "a.rs": [
        (
            "pub rows: [u8; 1_000],",
            ["pub rows: [u8; 1000],", "pub rows: [(u8); 1_000],", "pub rows: [\n        u8; // why\n        1_000\n    ],"],
        ),
    ],
}
OTHER = {
    "a.py": [("kind = ('a')", ["kind = ('a',)", "kind = 'A'", "kind = b'a'"]), ("rows = 'a', 'b'", ["rows = 'a' 'b'"])],
    "a.tsx": [
        ("cut = /,/;", ["cut = /;/;"]),
        ("cut = / /;", ["cut = /  /;"]),
        ("names: [string];", ["names: string;"]),
        ("kind = '\\n';", ["kind = 'n';"]),
        ("row = [1, , 2];", ["row = [1, 2];"]),
        ("row = [, 1];", ["row = [1];"]),
        ("runs = [() => { for (; a; ) go(); }];", ["runs = [() => { for (; ; a) go(); }];"]),
        ("sum = (a + b) * c;", ["sum = a + b * c;"]),
        ("line = `a ${b}`;", ["line = `a  ${b}`;", "line = `a ${c}`;"]),
        ("end = (a?.b).c;", ["end = a?.b.c;"]),
        ("ways = [() => ({ a: 1 })];", ["ways = [() => { a: 1 }];"]),
        ("end = (a?.b)!.c;", ["end = a?.b!.c;"]),
        ("path = String.raw`\\'a`;", ["path = String.raw`'a`;"]),
        ("text = <p>a{'\\n'}b</p>;", ["text = <p>a\\nb</p>;"]),
        ("text = <p>a&nbsp;b</p>;", ["text = <p>a{'&nbsp;'}b</p>;"]),
        ("rate = 1e5;", ["rate = 1e6;", "rate = 1;"]),
        ("sort: 'x' | 'y';", ["sort: 'x' & 'y';"]),
    ],
    "a.go": [("Rows [2]int", ["Rows [3]int", "Rows []int"]), ("Go chan (<-chan int)", ["Go chan<- chan int"])],
    "a.rs": [("pub one: (u8),", ["pub one: (u8,),"]), ("#[doc = f!(1; 2)] pub a: u8,", ["#[doc = f!(1, 2)] pub a: u8,"])],
}


@pytest.mark.parametrize("path", CLASSES)
def test_a_field_changes_by_what_it_says_not_by_how_it_is_written(tmp_path: Path, path: str) -> None:
    """What Black, Prettier, gofmt and rustfmt may do to it is no change, nor is a comment within it; a comma that makes a tuple is one."""

    def says(field: str) -> dict[str, tuple[str, ...]]:
        lines = field_lines(path, CLASSES[path].format(field).encode())
        assert lines is not None and lines.fields, field
        return {f.name: f.code for f in lines.fields}

    for table, is_same in ((SAME, True), (OTHER, False)):
        for before, others in table[path]:
            assert {after: says(after) == says(before) for after in others} == dict.fromkeys(others, is_same), before
    (before, (after, *_)), *_ = SAME[path]
    _, report = _changed(tmp_path / "same", {path: CLASSES[path].format(before)}, path, (before, after))
    assert ([c["change"] for c in report["changed"]], report["fields"]) == (["text"], [])
    (before, (after, *_)), *_ = OTHER[path]
    _, report = _changed(tmp_path / "other", {path: CLASSES[path].format(before)}, path, (before, after))
    assert [f["change"] for f in report["fields"]] == ["changed"]


def test_a_field_in_the_syntax_of_a_newer_python_is_compared_by_its_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.11 cannot read ``f"{row["a"]}"``."""
    real = ast.parse

    def of_311(source: bytes | str, *more: Any, **named: Any) -> ast.AST:
        if '{row["' in (source.decode() if isinstance(source, bytes) else source):
            raise SyntaxError
        return real(source, *more, **named)

    monkeypatch.setattr(ast, "parse", of_311)
    one, other = (field_lines("a.py", CLASSES["a.py"].format(f'name = f"{{row["{key}"]}}"').encode()) for key in "ab")
    assert one is not None and other is not None and one.fields[0].code != other.fields[0].code


def test_the_places_are_those_of_the_commit_whatever_is_checked_out(tmp_path: Path) -> None:
    files, path, edit, _, _ = LANGUAGES["python"]
    adapter, _ = _changed(tmp_path, files, path, edit)
    root = tmp_path / "repo"
    (root / "use.py").write_text("")
    (root / "later.py").write_text("def later(order):\n    return order.total\n")
    assert _field(build_report(adapter, str(root), SPEC), "total")[1] == {"order.py": [13], "use.py": [14]}
    assert "later.py" not in format_diff_impact(adapter, str(root), SPEC, 3, "")


@pytest.mark.parametrize(
    ("path", "types", "edit", "use"),
    [
        (
            "till.py",
            "class Price:\n    amount: int = 0\n\n\nclass Cost:\n    amount: str = ''\n",
            ("amount: int = 0", "amount: float = 0"),
            "from till import Cost, Price\n\n\ndef f(p: Price, either: Price | Cost):\n    a = p.amount\n    return a, either.amount\n",
        ),
        (
            "till.ts",
            "export interface Price { amount: number }\nexport interface Cost { amount: string }\n",
            ("amount: number", "amount: bigint"),
            """import type { Cost, Price } from "./till"


export function f(p: Price, either: Price | Cost) {
  const a = p.amount
  return [a, either.amount]
}
""",
        ),
    ],
)
def test_a_line_that_only_possibly_reads_a_changed_field_is_told_apart(
    tmp_path: Path, path: str, types: str, edit: tuple[str, str], use: str
) -> None:
    """One function surely reads it in line 5, and in line 6 what may be of another class: one link, and each line as sure as it is."""
    user = f"use.{path.rpartition('.')[2]}"
    adapter, report = _changed(tmp_path, {path: types, user: use}, path, edit)
    (field,) = report["fields"]
    assert field["read_at"] == [
        {"file_path": user, "lines": [5], "possible": False},
        {"file_path": user, "lines": [6], "possible": True},
    ]
    assert f"read at {user}:5, {user}:6 (possible)" in format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "")


def test_a_constant_is_made_of_another_also_where_that_is_only_possible() -> None:
    """The place of a possible use has no column where its language gives none: ``[3, None, 0.6]``."""
    row = {"id": "a.ts:SHOWN:Constant", "name": "SHOWN"}
    used = [{"kind": NodeKind.FILE, "file_path": "a.ts", "places": [[3, None, 0.6]]}]

    def made_in(line: int) -> list[dict[str, Any]]:
        shown = Value(("LIMIT",), "export", frozenset({line}), frozenset({(line, 21, "LIMIT")}))
        return [*_made_there(used, "LIMIT", lambda path: [(row, shown)])]

    assert (made_in(3), made_in(4)) == ([row], [])


def test_an_attribute_of_a_rust_field_is_the_fields(tmp_path: Path) -> None:
    files, path, _, _, _ = LANGUAGES["rust"]
    text = files[path].replace("    pub total", '    #[doc(alias = "sum")]\n    // in cents\n    pub total')
    _, report = _changed(tmp_path, {**files, path: text}, path, ('"sum"', '"all"'))
    assert ([f["name"] for f in report["fields"]], report["tiers"]["will_break"]) == (["total"], [])


def test_no_filter_of_the_repository_runs_on_the_searched_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A filter that ``.gitattributes`` names and that fails (one that is not installed) stopped the whole answer."""
    files, path, edit, _, _ = LANGUAGES["python"]
    adapter, _ = _changed(tmp_path, {**files, ".gitattributes": "# total\n*.py filter=gone\n"}, path, edit)
    for i, (key, value) in enumerate({"filter.gone.clean": "false", "filter.gone.required": "true"}.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    assert _field(build_report(adapter, str(tmp_path / "repo"), SPEC), "total")[1] == {"order.py": [13], "use.py": [14]}


def test_who_sets_and_who_reads_a_changed_field_is_told_by_its_links(tmp_path: Path) -> None:
    """Beside them the places that only have its name: ``other`` can be anything."""
    use = "from order import Order\n\n\ndef sets(order: Order, other):\n    order.total = 3\n    other.total = 4\n\n\ndef reads(order: Order):\n    return order.total\n"
    adapter, report = _changed(tmp_path, {**PY, "use.py": use}, "order.py", ("total: int = 0", "total: float = 0"))
    (field,) = report["fields"]
    assert field["set_at"] == [{"file_path": "use.py", "lines": [5], "possible": False}]
    assert {"file_path": "use.py", "lines": [10], "possible": False} in field["read_at"]
    assert field["named_at"] == [{"file_path": "use.py", "lines": [6]}]
    reply = format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "")
    assert "Order.total changed: set at use.py:5; read at " in reply
    assert "; 1 other place in code names it, unproven: use.py:6" in reply
    page = render_markdown(report)
    assert "| field | change | set in | read in | only named in |" in page


def test_a_field_that_surely_is_another_types_is_no_place_of_the_changed_one(tmp_path: Path) -> None:
    """The graph links ``b.total`` to ``Bill.total``: only the lines that nothing decides may be of ``Order.total``."""
    bill = """package shop

type Bill struct {
	total int
}

func sum(b *Bill) int { return b.total }

func clear(b *Bill) {
	b.total = 3
}
"""
    adapter, report = _changed(tmp_path, {**GO, "bill.go": bill}, "order.go", ("total int", "total int64"))
    assert "bill.go" not in _field(report, "total")[1]  # nor where Bill declares its own
    run = CliRunner().invoke(cli, ["sites", "--name", "total", "--db", str(adapter.path), "--repo", str(tmp_path / "repo")])
    assert all(f"bill.go:{line}  " in run.output for line in (4, 7, 10))  # asked for the word, each line that has it is told


@pytest.mark.parametrize("change", [("total: int = 0", "total: float = 0"), ("    total: int = 0\n", "")], ids=["changed", "removed"])
def test_a_field_of_a_program_without_an_ending_is_told_as_one_of_a_file_with_it(tmp_path: Path, change: tuple[str, str]) -> None:
    program = "#!/usr/bin/env python3\n" + PY["order.py"] + "\n\ndef reads(order: Order, other):\n    return order.total + other.total\n"
    told = []
    for name in ("ship", "ship.py"):
        _, report = _changed(tmp_path / name, {name: program}, name, change)
        told.append(str((report["fields"], report["tiers"])).replace(str(tmp_path / name), "").replace("ship.py", "ship"))
    assert "'total'" in told[0]
    assert told[0] == told[1]


def test_a_field_that_the_diff_removed_goes_by_its_name(tmp_path: Path) -> None:
    adapter, report = _changed(tmp_path, PY, "order.py", ("    total: int = 0\n", ""))
    (field,) = report["fields"]
    assert (field["change"], field["set_at"], field["read_at"]) == ("removed", None, None)
    assert "Order.total removed: who reads it is not known from the graph; " in format_diff_impact(
        adapter, str(tmp_path / "repo"), SPEC, 3, ""
    )
