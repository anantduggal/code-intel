"""What a review without a graph shows of the code outside a change (code_intel/review/outside.py)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review.linemap import WORKTREE, parse_unified
from code_intel.review.llm import diff_text
from code_intel.review.outside import Outside, lines_that_name
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from pipeline.languages import BaseLanguagePlugin, load_plugins
from pipeline.languages.grammars import _grammar

#: language -> the file that changes, before and after; the files that use it; the lines that the model is to see
LANGUAGES = {
    "python": (
        "shop/cart.py",
        "class Cart:\n    def __init__(self, rows):\n        self.rows = rows\n\n    def total(self):\n        return sum(self.rows)\n",
        "class Cart:\n    def __init__(self, rows, tax):\n        self.rows = rows\n\n    def total(self):\n        return sum(self.rows) + 1\n",
        {"shop/api.py": "from shop.cart import Cart\n\n\ndef pay(rows):\n    return Cart(rows).total()\n", "notes.ts": "cart.total();\n"},
        {("shop/api.py", 5)},
    ),
    "typescript": (
        "src/cart.ts",
        "export class Cart {\n  constructor(readonly rows: number[]) {}\n  total(): number {\n    return this.rows.length;\n  }\n}\n",
        "export class Cart {\n  constructor(readonly rows: number[], readonly tax: number) {}\n  total(): number {\n    return this.rows.length + 1;\n  }\n}\n",
        {
            "src/api.tsx": 'import { Cart } from "./cart";\n\nexport const pay = (rows: number[]) => new Cart(rows).total();\n',
            "notes.py": "cart.total()\n",
        },
        {("src/api.tsx", 3)},
    ),
    "go": (
        "cart.go",
        "package shop\n\ntype Cart struct{ rows []int }\n\nfunc (c *Cart) Total() int {\n\treturn len(c.rows)\n}\n",
        "package shop\n\ntype Cart struct{ rows []int }\n\nfunc (c *Cart) Total() int {\n\treturn len(c.rows) + 1\n}\n",
        {
            "api.go": "package shop\n\nfunc Pay(c *Cart) int {\n\treturn c.Total()\n}\n",
            "other.go": "package shop\n\ntype Bill struct{}\n\nfunc (b *Bill) Total() int { return 0 }\n",
        },
        {("api.go", 4), ("other.go", 5)},  # a definition of the same name is told, too: a search cannot say whose Total a call means
    ),
    "rust": (
        "src/cart.rs",
        "pub struct Cart {\n    pub rows: Vec<u8>,\n}\n\nimpl Cart {\n    pub fn total(&self) -> usize {\n        self.rows.len()\n    }\n}\n",
        "pub struct Cart {\n    pub rows: Vec<u8>,\n}\n\nimpl Cart {\n    pub fn total(&self) -> usize {\n        self.rows.len() + 1\n    }\n}\n",
        {"src/api.rs": "use crate::cart::Cart;\n\npub fn pay(cart: &Cart) -> usize {\n    cart.total()\n}\n"},
        {("src/api.rs", 4)},
    ),
}


def _places(found: Outside) -> list[tuple[str, int]]:
    return [(path, int(line)) for _, path, line in (row.split(": ")[0].replace("- ", ":", 1).split(":") for row in found.rows)]


def _change(folder, before: dict[str, str], after: dict[str, str]):
    write_repo(folder, before)
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "before")
    write_repo(folder, after)
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "after")
    base, head = (git(folder, "rev-parse", ref).strip() for ref in ("HEAD~1", "HEAD"))
    return parse_unified(diff_text(folder, base, head), base, head)


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_lines_that_use_what_a_change_modifies_are_shown_in_every_language(tmp_path, language):
    """Only Python's were: for a change in another language the model saw the diff alone."""
    path, before, after, others, wanted = LANGUAGES[language]
    diff = _change(tmp_path, {path: before, **others}, {path: after})
    found = lines_that_name(tmp_path, diff, 6400)
    assert set(_places(found)) == wanted and not found.no_room


#: What changes, and usual ways to use it that a pattern on the line takes for a text, a comment or an import.
USES = {
    ".py": (
        "def total(rows):\n    return sum(rows)\n",
        [
            'print(f"Total: {total([1])}")',
            "msg = f'{1} of {total([1]):.2f} EUR'",
            """print("it's", total([1]))""",
            "x = (2\n     * total([1]))",
            "import cart; x = cart.total([1])",
            "from cart import total as sum_of",
            "from cart import total; p = total([9])",
            "def f(x: 'cart.total'): ...",
        ],
        ["x = 1  # total", "from cart import (\n    page,\n    total,\n)"],
    ),
    ".tsx": (
        "export function total(rows: number[]) {\n  return rows.length;\n}\n",
        [
            "const x = `Total: ${total([1])}`;",
            "const P = () => <p>Here's your sum: {total([1])}</p>;",
            'import("./cart").then((m) => m.total([1]));',
            "const x = 2\n  * total([1]);",
            """const x = "a".replace(/'/g, "") + total([1]);""",
            'import { total as sum } from "./cart";',
            'import { total } from "./cart"; export const p = total([9]);',
            'export { total } from "./cart";',
        ],
        ["const x = 1; // total", "/*\n total\n*/", 'import {\n  page,\n  total,\n} from "./cart";'],
    ),
    ".go": (
        "package shop\n\nfunc total(n int) int {\n\treturn n\n}\n",
        ["package shop\n\nfunc B() (rune, int) { return '\"', total(1) }", "package shop\n\nvar C = 2 *\n\ttotal(1)"],
        ["package shop\n\n// total\n"],
    ),
    ".rs": (
        "pub fn total(n: u8) -> u8 {\n    n\n}\n",
        ["fn b() -> u8 { crate::cart::total(1) }", 'fn c() { println!("sum {}", total(1)); }', "fn d(x: &mut u8) {\n    *x = total(1);\n}"],
        ["/// total\nfn e() {}", "use crate::cart::{page, total};"],
    ),
}


@pytest.mark.parametrize("ending", USES)
def test_only_a_comment_or_an_import_by_the_grammar_is_left_out(tmp_path, ending):
    """The list says that it has every other line: one use that is taken for a text or a comment makes that untrue."""
    before, uses, idle = USES[ending]
    files = {f"use_{n}{ending}": text + "\n" for n, text in enumerate(uses)} | {
        f"idle_{n}{ending}": text + "\n" for n, text in enumerate(idle)
    }
    broken = {f"broken{ending}": "((( total\n"}  # no grammar reads it as a whole, so nothing says that it is no use
    diff = _change(
        tmp_path,
        {f"cart{ending}": before, **files, **broken},
        {f"cart{ending}": before.replace("return ", "return 1 + ").replace("  n\n", "  n + 1\n")},
    )
    found = lines_that_name(tmp_path, diff, 6400)
    assert sorted(p for p, _ in _places(found)) == sorted([*(f"use_{n}{ending}" for n in range(len(uses))), *broken])
    assert found.names == ["total"] and not found.no_room


@pytest.mark.parametrize(
    "plugin", [p for p in load_plugins() if isinstance(p, BaseLanguagePlugin) and p.grammar_module], ids=lambda p: p.id
)
def test_the_import_statements_of_a_plug_in_stand_in_the_installed_grammar(plugin):
    for ending in plugin.extensions - {".h"}:  # C's
        grammar = _grammar(ending)
        assert grammar is not None and grammar[1].import_statements == plugin.import_statements
        assert all(grammar[0].id_for_node_kind(kind, True) is not None for kind in plugin.import_statements)


def test_a_name_is_shown_with_every_line_or_told_with_their_number(tmp_path):
    """The first forty lines were those of the first name of the alphabet, and one that stands everywhere filled the list."""
    body = "def add(x):\n    return x{0}\n\n\ndef settle_invoice(x):\n    return x{0}\n"
    users = {f"use_{n:02}.py": "from bill import add\n\nadd(1)\n" for n in range(50)} | {
        "tests/test_bill.py": "from bill import settle_invoice  # settle_invoice\n"
    }
    diff = _change(
        tmp_path,
        {"bill.py": body.format(""), "zoo.py": "import bill\n\nbill.settle_invoice(2)\n", **users},
        {"bill.py": body.format(" + 1")},
    )
    found = lines_that_name(tmp_path, diff, 500)
    assert _places(found) == [("zoo.py", 3)]
    assert found.names == ["settle_invoice"] and found.no_room == {"add": 100}  # as the search counts them, with 50 imports
    assert len(lines_that_name(tmp_path, diff, 2000).rows) == 51


@pytest.mark.parametrize(
    ("ending", "method", "text", "use", "names"),
    [
        (".py", "__init__", "class Cart:\n    def {}(self, x):\n        self.x = x\n", "Cart(1)", "Cart"),
        (".py", "constructor", "class Cart:\n    def {}(self, x):\n        self.x = x\n", "cart.constructor(1)", "constructor"),
        (".ts", "constructor", "export class Cart {{\n  x = 0;\n  {}(x: number) {{\n    this.x = x;\n  }}\n}}\n", "new Cart(1);", "Cart"),
        (
            ".ts",
            "__add__",
            "export class Cart {{\n  x = 0;\n  {}(x: number) {{\n    this.x = x;\n  }}\n}}\n",
            "cart.__add__(1);",
            "__add__",
        ),
    ],
)
def test_only_a_method_that_the_language_calls_by_itself_is_looked_for_by_its_class(tmp_path, ending, method, text, use, names):
    before = {f"cart{ending}": text.format(method), f"use{ending}": use + "\n"}
    diff = _change(tmp_path, before, {f"cart{ending}": text.format(method).replace("= x", "= x + 1")})
    found = lines_that_name(tmp_path, diff, 6400)
    assert found.names == [names] and [at for at in _places(found) if at[0].startswith("use")] == [(f"use{ending}", 1)]


HANDLERS = """const handlers = {{
  cancel: async () => {0},
  retry: async () => {0},
}};

export const run = (key: "cancel" | "retry") => handlers[key]();

export function settle(x: number) {{
  return x + {0};
}}
"""


def test_a_function_in_an_object_is_used_where_its_name_is_read_off_an_object(tmp_path):
    """A local variable and a text of the same name took the room, and the calls of the plain function were not shown."""
    calls = "".join(f"export const n{n} = settle({n});\n" for n in range(10))
    others = 'const cancel = 1;\nconst retry = cancel + 1;\nexport const label = "cancel";\nexport const said = [retry, cancel];\n'
    before = {"src/run.ts": HANDLERS.format(1), "src/pay.ts": 'import { settle } from "./run";\n\n' + calls, "src/other.ts": others}
    diff = _change(tmp_path, before, {"src/run.ts": HANDLERS.format(2)})
    found = lines_that_name(tmp_path, diff, 500)  # the ten calls take 443
    assert found.names == ["settle"] and [path for path, _ in _places(found)] == ["src/pay.ts"] * 10 and not found.no_room
    lines = ["a.cancel();", 'b["cancel"]();', "const { cancel } = c;", "const { cancel: mine } = c;", "a?.cancel();"]
    none = [
        "const d = { cancel };",
        "const e = { cancel: 1 };",
        "interface F {",
        "  cancel?: string;",
        "}",
        "// a.cancel()",
        'say("cancel");',
    ]
    before = {"src/uses.ts": "\n".join([*lines, *none]) + "\n", "src/run.ts": "export " + HANDLERS.format(3)}
    diff = _change(tmp_path, before, {"src/run.ts": "export " + HANDLERS.format(4)})
    found = [at for at in _places(lines_that_name(tmp_path, diff, 6400)) if at[0] == "src/uses.ts"]
    assert found == [("src/uses.ts", n) for n in range(1, len(lines) + 1)]


BOOK = "export function run(key: string) {{\n  const book = {{\n    save: () => {0},\n  }};\n  {1}\n}}\n"


@pytest.mark.parametrize(
    ("path", "text"),
    [
        (
            "src/run.ts",
            "export function make() {{\n  const all = {{\n    a: {{\n      save: () => {0},\n    }},\n  }};\n  return all.a;\n}}\n",
        ),
        ("web/app.js", "var App = {{\n  save: function () {{ return {0}; }},\n}};\n"),  # a script: each other one sees App
    ],
    ids=["an object in the object is returned", "a script"],
)
def test_a_use_in_another_file_is_shown_when_the_object_can_get_there(tmp_path, path, text):
    other = str(Path(path).with_name(f"other{Path(path).suffix}"))
    diff = _change(tmp_path, {path: text.format(1), other: "one.save();\n"}, {path: text.format(2)})
    assert (other, 1) in _places(lines_that_name(tmp_path, diff, 6400))


@pytest.mark.parametrize("last", ["return book[key]();", "return book[key as keyof typeof book]();", 'return book["other"]();'])
def test_who_says_the_key_of_an_object_that_is_read_by_a_key_uses_the_function(tmp_path, last):
    """``run("save")`` runs it: the text alone says so."""
    says = (
        'run("save");\nshop.run("save" as const);\ntype Way = "save" | "load";\nconst more = { "save": 1 };\nresult.save();\nsay("save");\n'
    )
    before = {"src/run.ts": BOOK.format(1, "\n" * 4 + last), "src/other.ts": says}
    diff = _change(tmp_path, before, {"src/run.ts": BOOK.format(2, "\n" * 4 + last)})
    found = [at for at in _places(lines_that_name(tmp_path, diff, 6400)) if at[0] == "src/other.ts"]
    assert found == [*([] if "other" in last else [("src/other.ts", 1), ("src/other.ts", 2)]), ("src/other.ts", 5)]  # 5: result.save()


#: Two definitions of one name below a function that the change makes longer.
REPEATED = {
    ".rs": (
        "pub fn total() -> u8 {{\n{body}}}\n\n#[cfg(unix)]\npub fn open() -> u8 {{\n    1\n}}\n\n#[cfg(windows)]\npub fn open() -> u8 {{\n    2\n}}\n",
        "pub fn pay() -> u8 {\n    total() + open()\n}\n",
    ),
    ".java": (
        "class Cart {{\n  static int total() {{\n{body}  }}\n  static int open(int x) {{\n    return 1;\n  }}\n  static int open(long x) {{\n    return 2;\n  }}\n}}\n",
        "class Api {\n  int pay() {\n    return Cart.total() + Cart.open(1);\n  }\n}\n",
    ),
    ".cpp": (
        "int total() {{\n{body}}}\n\nint open(int x) {{\n  return 1;\n}}\n\nint open(long x) {{\n  return 2;\n}}\n",
        "int total();\nint open(int);\n\nint pay() {\n  return total() + open(1);\n}\n",
    ),
}


@pytest.mark.parametrize("ending", REPEATED)
def test_a_repeated_definition_that_only_moves_is_not_looked_for(tmp_path, ending):
    """With its line in its id, the second of two was told as changed when the code above it grew."""
    source, use = REPEATED[ending]
    one, more = (
        ("    1\n", "    let one = 1;\n    one + 1\n")
        if ending == ".rs"
        else ("    return 1;\n", "    int one = 1;\n    return one + 1;\n")
    )
    diff = _change(
        tmp_path, {f"src/cart{ending}": source.format(body=one), f"src/api{ending}": use}, {f"src/cart{ending}": source.format(body=more)}
    )
    found = lines_that_name(tmp_path, diff, 6400)
    assert found.names == ["total"] and not found.no_room
    moved = source.format(body=one).replace("2", "3")
    again = _change(tmp_path, {f"src/cart{ending}": source.format(body=one)}, {f"src/cart{ending}": moved})
    assert lines_that_name(tmp_path, again, 6400).names == ["open"]  # the second one, when it is what the change touches


def test_a_long_line_is_shown_as_a_whole_or_its_name_is_told_with_its_number(tmp_path):
    """Each line was cut after 160 characters, and with it a call that stands behind them."""
    body = "def total(x):\n    return x{0}\n\n\ndef page(x):\n    return x{0}\n"
    late, packed = f"x = ['{'a' * 300}', total(1)]", ";".join(["page(1)"] * 1000)
    before = {
        "bill.py": body.format(""),
        "late.py": f"from bill import total\n\n{late}\n",
        "packed.py": f"from bill import page\n\n{packed}\n",
    }
    found = lines_that_name(tmp_path, _change(tmp_path, before, {"bill.py": body.format(" + 1")}), 6400)
    assert found.rows == [f"- late.py:3: {late}"] and found.no_room == {"page": 2}


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_change_that_the_user_hides_from_git_is_neither_shown_nor_asked(tmp_path, flag):
    """The line is git's, so the grammar has to read git's file: on the disk a comment stands there."""
    write_repo(tmp_path, {"bill.py": "def total(x):\n    return x\n", "settings.py": "import bill\n\nbill.total(1)\n"})
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "before")
    git(tmp_path, "update-index", flag, "settings.py")
    write_repo(
        tmp_path, {"bill.py": "def total(x):\n    return x + 1\n", "settings.py": "# total\n# total\n# total 'hidden'\ntotal('hidden')\n"}
    )
    base = git(tmp_path, "rev-parse", "HEAD").strip()
    found = lines_that_name(tmp_path, parse_unified(diff_text(tmp_path, base, WORKTREE), base, WORKTREE), 6400)
    assert found.rows == ["- settings.py:3: bill.total(1)"]


def test_a_file_that_does_not_parse_any_more_is_asked_as_it_was(tmp_path):
    before = {"bill.py": "def total(x):\n    return x\n", "use.py": "from bill import total\n\ntotal(1)\n"}
    diff = _change(tmp_path, before, {"bill.py": "def total(x:\n    return x\n"})
    assert _places(lines_that_name(tmp_path, diff, 6400)) == [("use.py", 3)]


def test_nothing_is_shown_for_what_a_change_adds_and_a_removed_name_is_looked_for(tmp_path):
    before = {"bill.py": "def old(x):\n    return x\n", "use.py": "from bill import old\n\nold(1)\nfresh = 1\n"}
    diff = _change(tmp_path, before, {"bill.py": "def fresh(x):\n    return x\n"})
    found = lines_that_name(tmp_path, diff, 6400)
    assert _places(found) == [("use.py", 1), ("use.py", 3)] and found.names == ["old"]


def test_a_review_with_codex_shows_them(tmp_path, monkeypatch):
    from code_intel.tests.test_review_issues import _codex_and_claude

    path, before, after, others, _ = LANGUAGES["go"]
    _change(tmp_path, {path: before, **others}, {path: after})
    calls: list[dict] = []
    _codex_and_claude(monkeypatch, calls)
    done = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(tmp_path), "--backend", "codex"])
    assert done.exit_code in (0, 1), done.stderr
    told = calls[0]["prompt"].partition("(git grep: ")[2].splitlines()
    assert told[0].startswith("every other line that names `Total`, which") and told[1] == "- api.go:4: return c.Total()"
