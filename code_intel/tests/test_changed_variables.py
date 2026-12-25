"""The value of a constant or a variable of a file changes: the answer names it and who reads it, in other files and through another
constant that is made from it. Each case is a two-commit repository with a graph built at its head by the command line."""

from __future__ import annotations

from pathlib import Path
from typing import Any, NamedTuple

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.explorer.changes import changes_payload
from code_intel.mcp.formatting import field_places
from code_intel.mcp.tools.diff_impact import format_diff_impact
from code_intel.pr import fields
from code_intel.pr.markdown import render_markdown
from code_intel.pr.report import build_report
from code_intel.pr.since import _as_state, since_line, state_of
from code_intel.review.file_values import file_values
from code_intel.review.touched import range_diff, touched_symbols
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_changed_fields import SPEC, _changed
from code_intel.tests.test_tier_rule import _built

GO_MOD = {"go.mod": "module shop\n\ngo 1.22\n"}


class Language(NamedTuple):
    files: dict[str, str]
    path: str  # of the file whose values change
    value: tuple[str, str]  # BASE is something else
    type: tuple[str, str]  # QUIET, which nobody reads, is of another type
    comment: tuple[str, str]
    new: tuple[str, str]
    reads: str  # where BASE is read in another file
    through: str  # where TIMEOUT is, which is made from it
    test: str  # the file of the tests that run who reads it


LANGUAGES = {
    "typescript": Language(
        {
            "other.ts": "const BASE = 1;\n\nexport function own() {\n  return BASE;\n}\n",
            "conf.ts": "export const BASE = 5; // seconds\nexport const TIMEOUT = BASE * 2;\nexport const QUIET: number = 1;\n",
            "pay.ts": 'import { BASE, TIMEOUT } from "./conf";\n\nexport function pay(n: number) {\n  return n > BASE;\n}\n\n'
            "export function late() {\n  return TIMEOUT;\n}\n",
            "pay.test.ts": 'import { late, pay } from "./pay";\n\ntest("pay", () => {\n  pay(9);\n});\n\ntest("late", () => {\n  late();\n});\n',
        },
        "conf.ts",
        ("BASE = 5", "BASE = 7"),
        ("QUIET: number", "QUIET: 1 | 2"),
        ("// seconds", "// in seconds"),
        ("export const QUIET", "export const FRESH = 1;\nexport const QUIET"),
        "pay.ts:4",
        "pay.ts:8",
        "pay.test.ts",
    ),
    "go": Language(
        {
            "go.mod": "module shop\n\ngo 1.22\n",
            "other/other.go": "package other\n\nconst Base = 1\n\nfunc Own() int { return Base }\n",
            "conf/same.go": "package conf\n\nfunc same() int { return Base }\n",
            "conf/conf.go": "package conf\n\nconst (\n\tBase      = 5 // seconds\n\tQuiet int = 1\n)\n\nvar Timeout = Base * 2\n",
            "pay/pay.go": 'package pay\n\nimport "shop/conf"\n\nfunc Pay(n int) bool { return n > conf.Base }\n\nfunc Late() int { return conf.Timeout }\n',
            "pay/pay_test.go": 'package pay\n\nimport "testing"\n\nfunc TestPay(t *testing.T) { Pay(9) }\n\nfunc TestLate(t *testing.T) { Late() }\n',
        },
        "conf/conf.go",
        ("= 5", "= 7"),
        ("Quiet int", "Quiet any"),
        ("// seconds", "// in seconds"),
        ("var Timeout", "var Fresh = 1\n\nvar Timeout"),
        "pay/pay.go:5",
        "pay/pay.go:7",
        "pay/pay_test.go",
    ),
    "python": Language(
        {
            "other.py": "BASE = 1\n\n\ndef own():\n    return BASE\n",
            "conf.py": "BASE = 5  # seconds\nTIMEOUT = BASE * 2\nQUIET: int = 1\n",
            "pay.py": "import conf\nfrom conf import BASE\n\n\ndef pay(n):\n    return n > BASE\n\n\ndef late():\n    return conf.TIMEOUT\n",
            "test_pay.py": "from pay import late, pay\n\n\ndef test_pay():\n    assert pay(9)\n\n\ndef test_late():\n    assert late()\n",
        },
        "conf.py",
        ("BASE = 5", "BASE = 7"),
        ("QUIET: int", "QUIET: object"),
        ("# seconds", "# in seconds"),
        ("QUIET: int", "FRESH = 1\nQUIET: int"),
        "pay.py:6",
        "pay.py:10",
        "test_pay.py",
    ),
}


@pytest.fixture(params=LANGUAGES)
def name(request: pytest.FixtureRequest) -> str:
    return request.param


def _typed(tmp_path: Path) -> str:
    """What the command says in a wide terminal."""
    where = ["--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out" / "graph.db")]
    return CliRunner().invoke(cli, ["diff-impact", SPEC, *where], terminal_width=300).output


def _entries(report: dict[str, Any]) -> list[str]:
    return [entry["name"].upper() for entry in report["fields"]]


def test_who_reads_a_changed_value_in_another_file_is_named(tmp_path: Path, name: str) -> None:
    case = LANGUAGES[name]
    adapter, report = _changed(tmp_path, case.files, case.path, case.value)
    (entry,) = report["fields"]
    assert (entry["name"].upper(), entry["change"], entry["file_path"]) == ("BASE", "changed", case.path)
    assert case.reads in field_places(entry, "read_at") and entry["named_at"] == []
    repo = str(tmp_path / "repo")
    reply = format_diff_impact(adapter, repo, SPEC, 3, "")
    typed = _typed(tmp_path)
    for answer in (reply, "\n".join(changes_payload(adapter, repo, SPEC)["notes"]), typed):
        assert case.reads in answer and f"{case.path}:{entry['name']}" in answer, answer
        assert "0 changed symbols" not in answer and (name == "typescript" or "what reads it is not followed" not in answer), answer
    page = render_markdown(report)  # it lists what no longer fits, and a value that somebody reads is no problem by itself
    assert "**1 changed value** in 1 file" in page and case.reads not in page


def test_the_tests_that_run_who_reads_it_are_to_be_run(tmp_path: Path, name: str) -> None:
    case = LANGUAGES[name]
    _, report = _changed(tmp_path, case.files, case.path, case.value)
    assert case.test in report["tests"]


def test_a_value_that_nobody_reads_is_named_with_these_words(tmp_path: Path, name: str) -> None:
    case = LANGUAGES[name]
    adapter, report = _changed(tmp_path, case.files, case.path, case.type)
    assert _entries(report) == ["QUIET"]
    assert "nobody in the graph sets or reads it" in format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "")
    assert "what reads it is not followed" in " ".join(report["notes"])  # ``typeof QUIET`` has no link in the graph


@pytest.mark.parametrize("what", ["comment", "new"])
def test_a_comment_beside_it_and_a_new_one_are_no_change_of_a_value(tmp_path: Path, name: str, what: str) -> None:
    case = LANGUAGES[name]
    _, report = _changed(tmp_path, case.files, case.path, getattr(case, what))
    assert report["fields"] == [] and report["notes"] == []


@pytest.mark.parametrize(
    ("path", "before", "after", "changed"),
    [
        ("a.ts", "export const LEFT = 1, RIGHT = 2;\n", "export const LEFT = 1, RIGHT = 3;\n", ["RIGHT"]),
        ("a.ts", "export const KINDS = ['a', 'b'];\n", 'export const KINDS = [\n  "a", // why\n  "b",\n]\n', []),
        ("a.go", "package a\n\nconst Left, Right = 1, 2\n", "package a\n\nconst Left, Right = 1, 3\n", ["Right"]),
        ("a.go", "package a\n\nconst (\n\tOne = 5\n\tTwo\n)\n", "package a\n\nconst (\n\tOne = 7\n\tTwo\n)\n", ["One", "Two"]),
        ("a.go", "package a\n\nvar (\n\tLeft  = 1\n\tRight = 2\n)\n", "package a\n\nvar (\n\tLeft  = 1\n\tRight = 3\n)\n", ["Right"]),
        ("a.go", "package a\n\nconst Wait = 5\n", "package a\n\nvar Wait = 5\n", ["Wait"]),  # ``Wait * time.Second`` compiles no more
        ("a.ts", "const right = 2;\nexport const LEFT = [right];\n", "export const right = 2;\nexport const LEFT = [right];\n", []),
        ("a.ts", "export const LEFT = 1;\nlet RIGHT = 2;\n", "export const LEFT = 1;\nexport const RIGHT = 3;\n", ["RIGHT"]),
        (
            "a.go",
            "package a\n\nconst (\n\tOne = iota\n\tTwo\n)\n",
            "package a\n\nconst (\n\tNone = iota\n\tOne\n\tTwo\n)\n",
            ["One", "Two"],
        ),
    ],
)
def test_of_several_on_one_line_or_in_one_group_only_those_with_another_value_are_named(
    tmp_path: Path, path: str, before: str, after: str, changed: list[str]
) -> None:
    """In a group of Go a name without a value repeats the one above it, and ``iota`` counts: then a line that nobody touched changes, too."""
    files = {path: before} | ({"go.mod": "module a\n\ngo 1.22\n"} if path.endswith(".go") else {})
    _, report = _changed(tmp_path, files, path, (before, after))
    assert [entry["name"] for entry in report["fields"]] == changed


BAR = "pub struct Bar;\npub trait Go {\n    fn go(&self) -> i32;\n}\n"


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        ("a.ts", "export const BASE = 5;\n", "const BASE = 5;\n"),  # who imports it cannot any more
        ("a.ts", "export const BASE = 5; go();\n", "export const BASE = 5; stop();\n"),
        ("a.ts", "let wait = 5;\n", "let wait = 7;\n"),  # no symbol of the graph
        ("a.go", "package a\n\nvar Left, Right = 1, 2\n", "package a\n\nvar Left = 1\n"),
        ("a.go", "package a\n\nvar Left, _ = 1, go1()\n", "package a\n\nvar Left, _ = 1, go2()\n"),
        ("a.ts", "export const LEFT = 1, { right } = conf;\n", "export const LEFT = 1, { right } = other;\n"),
        ("a.py", "BASE = 5; go()\n", "BASE = 5; stop()\n"),
        ("a.py", "left, right = 1, 2\n", "left, right = 1, 3\n"),  # one declaration for both
        ("src/lib.rs", "pub const BASE: i32 = 5;\n", "const BASE: i32 = 5;\n"),
        ("src/lib.rs", "pub const BASE: i32 = 5;\n", "pub(crate) const BASE: i32 = 5;\n"),
        ("src/lib.rs", "pub static BASE: i32 = 5;\n", "pub static mut BASE: i32 = 5;\n"),
        (
            "src/lib.rs",
            f"{BAR}const _: () = {{\n    impl Go for Bar {{\n        fn go(&self) -> i32 {{ 5 }}\n    }}\n}};\n",
            f"{BAR}const _: () = {{\n    impl Go for Bar {{\n        fn go(&self) -> i32 {{ 7 }}\n    }}\n}};\n",
        ),
        ("a.py", "for name in ['a', 'b']:\n    go(name)\n", "for name in ['a', 'b']:\n    stop(name)\n"),
        ("a.py", "BASE = QUIET = 5\n", "BASE = 5\n"),
        ("a.h", "#define BASE 3\n#ifdef FAST\n#define WAIT 1\n#endif\n", "#define BASE 3\n#ifdef SLOW\n#define WAIT 1\n#endif\n"),
    ],
)
def test_a_line_whose_change_no_value_tells_keeps_its_note(tmp_path: Path, path: str, before: str, after: str) -> None:
    _, report = _changed(tmp_path, {path: before}, path, (before, after))
    assert report["fields"] == [] and "what reads it is not followed" in " ".join(report["notes"])


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("class S: ...\n\n\nBASE = S.debug = False\n", "class S: ...\n\n\nBASE = S.debug = True\n"),
        ("BASE = hi = 0\nif BASE:\n    hi = 9\n", "BASE = hi = 1\nif BASE:\n    hi = 9\n"),
        ("BASE = (hi := 0)\n", "BASE = (hi := 1)\n"),
    ],
    ids=["an attribute", "a name that is set again below", "a name in the value"],
)
def test_what_is_set_together_with_a_constant_and_is_not_named_keeps_the_note(tmp_path: Path, before: str, after: str) -> None:
    files = {"a.py": before, "use.py": "from a import BASE\n\n\ndef reads():\n    return BASE\n"}
    _, report = _changed(tmp_path, files, "a.py", (before, after))
    assert [entry["name"] for entry in report["fields"]] == ["BASE"] and "what reads it is not followed" in " ".join(report["notes"])


def test_a_file_that_reads_many_changed_constants_is_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = [f"K{n}" for n in range(5)]
    read: list[str] = []
    monkeypatch.setattr(fields, "file_values", lambda path, *more: read.append(path) or file_values(path, *more))
    files = {
        "a.py": "".join(f"{name} = 1\n" for name in names),
        "use.py": f"from a import {', '.join(names)}\n\nALL = [{', '.join(names)}]\n",
    }
    _, report = _changed(tmp_path, files, "a.py", *((f"{name} = 1", f"{name} = 2") for name in names))
    assert [entry["name"] for entry in report["fields"]] == names and read.count("use.py") == 1


def test_another_prefix_of_a_text_changes_no_class_and_no_function(tmp_path: Path) -> None:
    before = 'class S:\n    name = f"a"\n\n    def says(self):\n        return u"b"\n'
    files = {"a.py": before, "use.py": "from a import S\n\n\ndef reads():\n    return S().says()\n"}
    _, report = _changed(tmp_path, files, "a.py", ('f"a"', '"a"'), ('u"b"', '"b"'))
    assert not report["fields"] and not [row for rows in report["tiers"].values() for row in rows]


@pytest.mark.parametrize(
    ("path", "before", "after", "changed"),
    [
        ("src/lib.rs", "pub const BASE: i32 = 5; // s\npub static QUIET: i32 = 1;\n", "pub const BASE: i32 = 7; // s\npub static QUIET: i32 = 1;\n", ["BASE"]),
        ("src/lib.rs", "pub static BASE: i32 = 5;\n", "pub static BASE: i64 = 5;\n", ["BASE"]),
        ("src/lib.rs", "pub mod conf {\n    pub const BASE: [i32; 2] = [1, 2];\n}\n", "pub mod conf {\n    pub const BASE: [i32; 2] = [1, 3];\n}\n", ["conf.BASE"]),
        ("src/lib.rs", "pub struct A;\npub struct B;\nimpl A {\n    pub const BASE: i32 = 5;\n}\nimpl B {\n    pub const BASE: i32 = 5;\n}\n", "pub struct A;\npub struct B;\nimpl A {\n    pub const BASE: i32 = 5;\n}\nimpl B {\n    pub const BASE: i32 = 7;\n}\n", ["B.BASE"]),
        ("src/lib.rs", "pub const BASE: [i32; 2] = [1, 2];\n", "pub const BASE: [i32; 2] = [\n    1, // one\n    2,\n];\n", []),
        ("a.py", "import os\n\nif os.name:\n    BASE = 5\n", "import os\n\nif os.name:\n    BASE = 7\n", ["BASE"]),
        ("a.py", "BASE = {'a': 1}\n", 'BASE = {\n    "a": 1,\n}\n', []),
        ("a.py", "import re\n\nBASE = re.compile(r'^\\d+$', 100000), f'x'\n", 'import re\n\nBASE = re.compile(r"^\\d+$", 100_000), "x"\n', []),
        ("a.py", "BASE = 'one two', u'x'\n", "BASE = (\n    'one '  # joined\n    'two',\n    'x',\n)\n", []),
        ("a.py", "BASE = QUIET = False\n", "BASE = QUIET = True\n", ["BASE", "QUIET"]),
        ("a.py", "BASE = QUIET = False\n", "BASE = False\nQUIET = True\n", ["QUIET"]),
        ("a.h", "#define BASE 5\n#define QUIET 1\n", "#define BASE 7\n#define QUIET 1\n", ["BASE"]),
    ],
    ids=["rust, a const", "rust, a type", "rust, in a module", "rust, of a type", "rust, laid out", "python, under a condition", "python, laid out", "python, other quotes and digits", "python, joined strings", "python, two at once", "python, two apart", "c, a macro"],
)  # fmt: skip
def test_each_constant_that_the_graph_has_is_compared_in_whatever_language(
    tmp_path: Path, path: str, before: str, after: str, changed: list[str]
) -> None:
    """No list of languages: who reads it is named as soon as the graph has the link, and until then it is said that nobody follows it."""
    files = {path: before} | ({"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n'} if path.endswith(".rs") else {})
    _, report = _changed(tmp_path, files, path, (before, after))
    assert [entry["name"] for entry in report["fields"]] == changed
    known = [entry for entry in report["fields"] if entry["read_at"]]
    assert ("what reads it is not followed" in " ".join(report["notes"])) is (len(known) < len(changed))


def test_who_reads_a_rust_constant_is_named_or_it_is_said_that_nobody_follows_it(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub mod conf;\npub mod pay;\n",
        "src/conf.rs": "pub const BASE: i32 = 5;\n",
        "src/pay.rs": "use crate::conf::BASE;\n\npub fn pay(n: i32) -> bool {\n    n > BASE\n}\n",
    }
    _, report = _changed(tmp_path, files, "src/conf.rs", ("= 5", "= 7"))
    (entry,) = report["fields"]
    is_named, is_noted = "src/pay.rs:4" in field_places(entry), "what reads it is not followed" in " ".join(report["notes"])
    assert (entry["name"], is_named) == ("BASE", not is_noted)


#: By language: a changed ``base``, constants with it in them, who reads each of these, and the constants that have another value with it
MADE_FROM_IT = {
    "ts": (
        "export const base = 5;\n",
        'import { base } from "./conf";\n\nexport const twice = [base * 2];\nexport const now = (() => base)();\n'
        "export const later = wrap(() => {\n  return base;\n});\nexport const both = { base: 1, run: () => base };\nexport const line = `© ${base}`;\n",
        'import { both, later, line, now, twice } from "./made";\n\nexport function reads() {\n  return [both, later, line, now, twice];\n}\n',
        ["line", "now", "twice"],
    ),
    "go": (
        "package shop\n\nconst base = 5\n",
        "package shop\n\nvar twice = []int{base * 2}\n\nvar now = func() int { return base }()\n\nvar later = func() int {\n\treturn base\n}\n\n"
        "var left, right = base * 2, 7\n\nvar room [base]int\n\nconst (\n\tone = base + iota\n\ttwo\n)\n",
        "package shop\n\nfunc reads() []any { return []any{twice, now, later, left, right, room, one, two} }\n",
        ["left", "now", "one", "room", "twice", "two"],
    ),
    "py": (
        "base = 5\n",
        "from conf import base\n\ntwice = [base * 2]\nnow = (lambda: base)()\nlater = lambda: base\nboth: dict = {'base': base}\n",
        "from made import both, later, now, twice\n\n\ndef reads():\n    return [both, later, now, twice]\n",
        ["both", "now", "twice"],
    ),
}


@pytest.mark.parametrize("language", MADE_FROM_IT)
def test_who_reads_a_constant_is_named_only_where_that_one_is_made_from_the_changed_one(tmp_path: Path, language: str) -> None:
    """A function that reads it runs later: who calls ``later`` runs that code, and so does who calls any function that reads it."""
    conf, made, use, through = MADE_FROM_IT[language]
    files = {f"conf.{language}": conf, f"made.{language}": made, f"use.{language}": use} | (GO_MOD if language == "go" else {})
    _, report = _changed(tmp_path, files, f"conf.{language}", ("base = 5", "base = 7"))
    (entry,) = report["fields"]
    assert sorted(ref["through"] for ref in entry["read_at"] if ref["file_path"] == f"use.{language}") == through
    assert language != "ts" or any(user.startswith("made.ts:later") for user in entry["used_by"])  # its tests run that code


STORE = {
    "store.ts": "export const store = {\n  limit: 5,\n  price(n: number) {\n    return n * 2;\n  },\n  tax: (n: number) => n * 3,\n  curry:\n    (a: number) =>\n    (b: number) => {\n      return a * b * 9;\n    },\n};\n",
    "use.ts": 'import { store } from "./store";\n\nexport function buys(n: number) {\n  return store.price(n);\n}\n\n'
    "export function room() {\n  return store.limit;\n}\n",
}


@pytest.mark.parametrize(
    ("edit", "changed"),
    [(("n * 2", "n * 4"), []), (("n * 3", "n * 4"), []), (("b * 9", "b * 7"), []), (("limit: 5", "limit: 7"), ["store"])],
    ids=["a method", "an arrow", "an arrow that gives one", "a value"],
)
def test_a_function_in_an_object_is_told_by_itself_and_not_as_another_value(
    tmp_path: Path, edit: tuple[str, str], changed: list[str]
) -> None:
    _, report = _changed(tmp_path, STORE, "store.ts", edit)
    assert [entry["name"] for entry in report["fields"]] == changed
    assert bool(report["changed"]) is not bool(changed) and bool(report["notes"]) is bool(changed)


def test_many_values_leave_the_fields_of_classes_in_every_answer_and_are_counted(tmp_path: Path) -> None:
    before = "package shop\n\ntype Order struct {\n\tTotal int\n}\n\nconst (\n" + "".join(f"\tName{n} = {n}\n" for n in range(16)) + ")\n"
    uses = "package shop\n\nfunc pays(o Order) int {\n\treturn int(o.Total) + Name3 + Name4\n}\n"
    files = {**GO_MOD, "conf.go": before, "pay.go": uses}
    edits = [("Total int", "Total int64"), *((f"Name{n} = {n}\n", f"Name{n} = {n + 50}\n") for n in range(16))]
    adapter, report = _changed(tmp_path, files, "conf.go", *edits)
    reply = format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "")
    assert (
        "## Changed fields (1)\n\n- Order.Total changed" in reply
        and "## Changed values (16)" in reply
        and "1 place uses a changed value" in reply
    )
    typed = _typed(tmp_path)
    assert "Order.Total" in typed and "1 place uses a changed value" in typed
    assert "**1 place uses a changed value**" in render_markdown(report)


def test_the_next_report_says_which_values_changed_since(tmp_path: Path) -> None:
    case = LANGUAGES["go"]
    _, first = _changed(tmp_path / "first", case.files, case.path, case.value)
    _, second = _changed(tmp_path / "second", case.files, case.path, case.value, case.type)
    said = since_line(state_of(first, "a" * 40), second, "b" * 40)
    assert said is not None and "1 more changed value (`Quiet`)" in said
    back = since_line(state_of(second, "a" * 40), first, "b" * 40)
    assert back is not None and "1 value no longer changed" in back
    older = {key: value for key, value in state_of(first, "a" * 40).items() if key != "values"}  # of a code-intel that did not keep them
    assert "changed value" not in (since_line(_as_state(older), second, "b" * 40) or "")


def test_a_submodule_that_moves_beside_a_constant_is_no_file_to_read(tmp_path: Path) -> None:
    root = write_repo(tmp_path / "repo", {"conf.py": "BASE = 5\n"})
    for sha, text in (("1" * 40, "BASE = 5\n"), ("2" * 40, "BASE = 7\n")):
        (root / "conf.py").write_text(text)
        git(root, "add", "conf.py")
        git(root, "update-index", "--add", "--cacheinfo", f"160000,{sha},vendor/lib")
        git(root, "commit", "-q", "-m", sha[:1])
    assert [n.name for n in touched_symbols(root, range_diff(root, SPEC)).values] == ["BASE"]


def test_who_sets_a_changed_variable_is_told_apart_from_who_reads_it(tmp_path: Path) -> None:
    files = {
        **GO_MOD,
        "conf/conf.go": "package conf\n\nvar Tries = 3\n",
        "pay.go": 'package shop\n\nimport "shop/conf"\n\nfunc calm() { conf.Tries = 1 }\n\nfunc pay(n int) bool { return n < conf.Tries }\n',
    }
    _, report = _changed(tmp_path, files, "conf/conf.go", ("= 3", "= 5"))
    (entry,) = report["fields"]
    assert [field_places(entry, kind) for kind in ("set_at", "read_at", "named_at")] == [["pay.go:5"], ["pay.go:7"], []]


def test_a_test_that_reads_the_constant_by_itself_is_to_be_run_and_the_answer_names_the_way(tmp_path: Path) -> None:
    files = {
        "conf.ts": "export const BASE = 5;\nexport const LATE = BASE * 2;\n",
        "conf.test.ts": 'import { BASE } from "./conf";\n\ntest("base", () => {\n  expect(BASE).toBe(5);\n});\n',
        "use.ts": 'import { LATE } from "./conf";\n\nexport function late() {\n  return LATE;\n}\n',
    }
    adapter, report = _changed(tmp_path, files, "conf.ts", ("= 5", "= 7"))
    assert report["tests"] == ["conf.test.ts"] and "conf.test.ts" in render_markdown(report)
    assert "(through LATE)" in format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "")


def test_what_takes_the_type_of_a_constant_is_not_followed_and_that_is_said(tmp_path: Path) -> None:
    """``typeof KINDS`` has no link in the graph, so a known reader is not all."""
    files = {
        "conf.ts": 'export const KINDS = ["a", "b"] as const;\nexport type Kind = (typeof KINDS)[number];\n',
        "use.ts": 'import { KINDS } from "./conf";\n\nexport function use() {\n  return KINDS.length;\n}\n',
    }
    _, report = _changed(tmp_path, files, "conf.ts", ('"b"]', '"b", "c"]'))
    assert field_places(report["fields"][0], "read_at") == ["use.ts:4"]
    assert "conf.ts; what reads it is not followed" in " ".join(report["notes"])


def test_a_constant_that_only_moved_has_no_other_value_though_it_was_not_exported(tmp_path: Path) -> None:
    pay = "const limit = 5;\n\nexport function pay(n: number) {\n  return n > limit;\n}\n"
    files = {"pay.ts": pay, "conf.ts": "export const OTHER = 1;\n"}
    root = tmp_path / "repo"
    write_repo(root, files)
    git(root, "commit", "-q", "-m", "base")
    now = {
        "pay.ts": pay.replace("const limit = 5;", 'import { limit } from "./conf";'),
        "conf.ts": "export const OTHER = 1;\nexport const limit = 5;\n",
    }
    assert build_report(_built(tmp_path, now), str(root), SPEC)["fields"] == []


def test_a_value_in_the_open_edit_is_the_one_that_is_compared(tmp_path: Path) -> None:
    case = LANGUAGES["typescript"]
    adapter, _ = _changed(tmp_path, case.files, case.path, case.value)
    root = tmp_path / "repo"
    (root / case.path).write_text((root / case.path).read_text().replace("BASE * 2", "BASE * 3"))
    (entry,) = build_report(adapter, str(root), "HEAD")["fields"]
    assert (entry["name"], field_places(entry, "read_at")) == ("TIMEOUT", ["pay.ts:8"])


IN_GO = {
    **GO_MOD,
    "a.go": "package shop\n\nconst Limit = 5\n\nconst Other = 1\n",
    "b.go": "package shop\n\nfunc b() {}\n",
    "pay.go": "package shop\n\nfunc pay(n int) bool { return n > Limit }\n",
}
NEW_IN_ITS_FILE = {
    "its own in place of one that it gave on": (
        {
            "base.ts": "export const LIMIT = 5;\n",
            "conf.ts": 'export { LIMIT } from "./base";\n',
            "pay.ts": 'import { LIMIT } from "./conf";\n\nexport function pay(n: number) {\n  return n > LIMIT;\n}\n',
        },
        {"conf.ts": "export const LIMIT = 9;\n"},
        ["conf.ts:LIMIT pay.ts:4"],
    ),
    "moved, and another value": (
        IN_GO,
        {"a.go": "package shop\n\nconst Other = 1\n", "b.go": "package shop\n\nconst Limit = 9\n\nfunc b() {}\n"},
        ["b.go:Limit pay.go:3"],
    ),
    "moved as it was": (
        IN_GO,
        {"a.go": "package shop\n\nconst Other = 1\n", "b.go": "package shop\n\nconst Limit = 5\n\nfunc b() {}\n"},
        [],
    ),
    "new, and another thing of its name": (
        {
            **GO_MOD,
            "a.go": "package shop\n\nconst Other = 1\n",
            "b.go": "package shop\n\ntype T struct{ Limit int }\n\nfunc b(t T) int { return t.Limit }\n",
        },
        {"a.go": "package shop\n\nconst Other = 1\n\nconst Limit = 5\n"},
        [],
    ),
    "new, with who reads it": (
        {**GO_MOD, "a.go": "package shop\n\nconst Other = 1\n\nfunc a() int { return Other }\n"},
        {"a.go": "package shop\n\nconst Other = 1\n\nconst Limit = 5\n\nfunc a() int { return Other + Limit }\n"},
        [],
    ),
}


@pytest.mark.parametrize("case", NEW_IN_ITS_FILE)
def test_a_constant_that_is_new_in_its_file_is_named_where_a_line_that_nobody_touched_reads_it(tmp_path: Path, case: str) -> None:
    """Whoever reads it had another value before."""
    files, now, told = NEW_IN_ITS_FILE[case]
    root = tmp_path / "repo"
    write_repo(root, files)
    git(root, "commit", "-q", "-m", "base")
    report = build_report(_built(tmp_path, {**files, **now}), str(root), SPEC)
    assert [f"{entry['file_path']}:{entry['name']} {' '.join(field_places(entry))}" for entry in report["fields"]] == told
