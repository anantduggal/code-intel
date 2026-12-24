"""`context` shows the code of a symbol, as its file has it now, and takes several names in one question."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest
from mcp.types import CallToolResult

from code_intel.db import KuzuAdapter
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import graph_dir, resolve_graph
from code_intel.mcp.code import Source
from code_intel.mcp.tools.context import format_context
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.mcp_fixture import release_databases  # noqa: F401
from search.build import load_source_roots

pytestmark = pytest.mark.usefixtures("release_databases")

PRICE = '''import functools


# What a basket costs.
@functools.cache
def total(n):
    """All of it."""
    tax = 2

    return n + tax


class Basket:
    def total(self):
        return total(len(self.items))


def other():
    return total(1)
'''
TOTAL = '4 | # What a basket costs.\n5 | @functools.cache\n6 | def total(n):\n7 |     """All of it."""\n8 |     tax = 2\n9 |\n10 |     return n + tax\n'
LONG = "def long(n):\n" + "".join(f"    n += {i}\n" for i in range(1000)) + "    return n\n"
LOGO = "LOGO = 'data:image/png;base64," + "iVBOR" * 40_000 + "'\n\n\ndef logo():\n    return LOGO\n"


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    build_graph(
        tmp_path,
        {
            "shop/price.py": PRICE,
            "shop/long.py": LONG,
            "shop/logo.py": LOGO,
            **{f"shop/n{i}.py": LONG.replace("long", f"long{i}") for i in range(30)},
            "shop/__init__.py": "",
        },
    )
    return tmp_path


def ask(shop: Path, symbol: str, **more: list[str]) -> str:
    server = create_mcp_server(shop / "out" / "graph.db", repo_path=shop / "repo")
    out = asyncio.run(server.call_tool("context", {"symbol": symbol, **more}))
    blocks = out.content if isinstance(out, CallToolResult) else out[0] if isinstance(out, tuple) else out
    return "".join(getattr(block, "text", "") for block in blocks)


def ask_as_built(shop: Path, symbol: str) -> str:
    """The answer from the graph as it was before an edit. A server brings its graph up to date first, as far as a file can be read."""
    path = resolve_graph(shop / "out" / "graph.db")
    with contextlib.closing(KuzuAdapter(path)) as adapter:
        adapter.init_db(read_only=True)
        ids = [row[0] for row in adapter.query("MATCH (n:CodeNode) RETURN n.id")]
        node_id = next(i for i in ids if i == symbol or i.rsplit(":", 1)[0].split(":", 1)[-1] == symbol)
        source = Source(load_source_roots(graph_dir(path), shop / "repo"), graph_dir(path))
        return format_context(node_id, adapter, "", include_hints=False, include=["code", "callers", "callees"], source=source)


def edit(shop: Path, text: str, name: str = "shop/price.py") -> None:
    (shop / "repo" / name).write_text(text)


def test_one_question_gives_the_code_with_its_decorators_and_its_comment(shop: Path) -> None:
    out = ask(shop, "shop/price.py:total:Function")
    assert f"## Code shop/price.py:4-10\n{TOTAL}" in out and "class Basket" not in out, out
    assert "other [shop/price.py:" in out, out  # who calls it, as before
    assert out.count("All of it.") == 1 and "Signature" not in out, out  # said once, by the code


def test_code_that_moved_since_the_build_is_shown_where_it_is_now(shop: Path) -> None:
    edit(shop, "# one\n# two\n\n" + PRICE.replace("tax = 2", "tax = 3\n    tax += 1"))
    out = ask_as_built(shop, "shop/price.py:total:Function")
    assert "## Code shop/price.py:7-14\n" in out and "11 |     tax = 3\n12 |     tax += 1\n" in out, out
    assert "## Code shop/price.py:18-19\n18 |     def total(self):\n" in ask_as_built(shop, "Basket.total")  # and not the other `total`


@pytest.mark.parametrize("include", [None, ["callers"]], ids=["with the code", "without"])
def test_all_that_is_said_of_an_edited_symbol_is_as_it_is_now(shop: Path, include: list[str] | None) -> None:
    edit(
        shop,
        PRICE.replace("@functools", "\n\n# And the tax.\n@functools")
        .replace("(n):\n", "(n, rate=2):\n", 1)
        .replace("All of it.", "With tax."),
    )
    out = ask(shop, "shop/price.py:total:Function", **({"include": include} if include else {}))
    assert "**File:** shop/price.py:9\n" in out and out.count("With tax.") == 1 and "All of it." not in out, out
    assert ("## Code shop/price.py:7-13\n7 | # And the tax.\n" in out and "9 | def total(n, rate=2):" in out) == (include is None), out
    assert ("**Signature:** (n, rate=2)" in out) == (include is not None), out


def test_code_that_is_gone_since_the_build_is_said_to_be_gone(shop: Path) -> None:
    edit(shop, PRICE.replace("def other", "def another"))
    out = ask_as_built(shop, "other")
    assert "shop/price.py does not have it as the file is now" in out and "## Code" not in out, out


FAULTS = {
    "a.py": (
        "def broken(:\n    x = 1\n\n\n",
        "class Till:\n    a = 1\n\n    # Opens it.\n    def open(self):\n        return 1\n",
        "    def open(self):",
    ),
    "a.ts": (
        "function broken( {\n  x = 1\n\n\n",
        "export class Till {\n  a = 1;\n\n  /** Opens it. */\n  open(): number {\n    return 1;\n  }\n}\n",
        "  open(): number {",
    ),
}


@pytest.mark.parametrize(
    ("name", "where"), [("a.py", "above"), ("a.py", "below"), ("a.ts", "below")]
)  # above, its parser loses a.ts's class
def test_a_syntax_error_elsewhere_in_the_file_does_not_hide_it(tmp_path: Path, name: str, where: str) -> None:
    fault, till, line = FAULTS[name]
    build_graph(tmp_path, {name: till})
    edit(tmp_path, fault + till if where == "above" else till + "\n\n" + fault, name)
    out = ask_as_built(tmp_path, "Till.open")
    first = (4 if where == "above" else 0) + 4
    assert f"## Code {name}:{first}-" in out and f"{first + 1} | {line}\n" in out and "does not have it" not in out, out
    edit(tmp_path, fault + till.replace("open", "shut"), name)
    gone = ask_as_built(tmp_path, "Till.open")
    assert f"{name}: its parser cannot read line 1," in gone and "does not have it" not in gone, gone


VALID = {
    "a.py": ("def g(x):\n    return 1, *[y for y in x]\n", "def f(a):\n    return a\n"),
    "a.ts": ("export type * from './b';\n", "export function f(a: number) {\n  return a;\n}\n"),
    "a.go": ("package a\n\nfunc g(x int) *int {\n\treturn new(x + 1)\n}\n", "func f(a int) int {\n\treturn a\n}\n"),
}


@pytest.mark.parametrize("name", VALID)
def test_valid_code_that_the_grammar_does_not_know_is_no_fault(tmp_path: Path, name: str) -> None:
    other, code = VALID[name]
    package = "package a\n\n" if name == "a.go" else ""
    build_graph(tmp_path, {name: package + code})
    edit(tmp_path, f"{other}\n{code}", name)
    first = other.count("\n") + 2
    assert f"## Code {name}:{first}-{first + code.count(chr(10)) - 1}\n{first} | {code.splitlines()[0]}\n" in ask_as_built(tmp_path, "f")
    edit(tmp_path, other, name)
    assert f"{name} does not have it as the file is now. In the last build it began at line " in ask_as_built(tmp_path, "f")


def forms(one: str, comment: str, text: str, twins: tuple[str, str, str, str], brace: str = "") -> dict[str, tuple[str, str, str, str]]:
    """What a cut by the margin, or by the old first line, gets wrong: before the function, the function, after it, its name."""
    before, after, name = ("class A {\n", "}\n", "A.f") if one == "class" else (one, "", "f")
    found = {
        "a comment at the margin": (before, comment, after, name),
        "a text at the margin": (before, text, after, name),
        "another has it too": twins,
    }
    return found | ({"a brace on its own line": (before.replace(" {", "\n{"), brace, after, name)} if brace else {})


#: By language a fault, and the forms.
BROKEN = {
    "a.py": (
        "def broken(:\n    x = 1\n",
        forms(
            "",
            "def f(a):\n    x = 1\n#   x = 2\n    return x + a\n",
            'def f(a):\n    q = """\nSELECT 1\n"""\n    return q + a\n',
            ("class A:\n", "    def f(self):\n        return 1\n", "\n\nclass B:\n    def f(self):\n        return 2\n", "A.f"),
        ),
    ),
    "a.ts": (
        "function broken( {\n  x = 1\n",
        forms(
            "",
            "export function f(a: number) {\n  const x = 1;\n//  x = 2;\n  return x + a;\n}\n",
            "export function f(a: number) {\n  const q = `\nSELECT 1\n`;\n  return q + a;\n}\n",
            ("class A {\n", "  f() {\n    return 1;\n  }\n", "}\n\nclass B {\n  f() {\n    return 2;\n  }\n}\n", "A.f"),
            "export function f(a: number)\n{\n  return a;\n}\n",
        ),
    ),
    "a.go": (
        "func broken( {\n\tx := 1\n",
        forms(
            "package a\n\n",
            "func f(a int) int {\n\tx := 1\n//\tx = 2\n\treturn x + a\n}\n",
            "func f(a string) string {\n\tq := `\nSELECT 1\n`\n\treturn q + a\n}\n",
            (
                "package a\n\ntype A struct{}\n\ntype B struct{}\n\n",
                "func (a A) f() int {\n\treturn 1\n}\n",
                "\nfunc (b B) f() int {\n\treturn 2\n}\n",
                "A.f",
            ),
        ),
    ),
    "a.rs": (
        "fn broken( {\n    let x = 1;\n",
        forms(
            "",
            "fn f(a: i32) -> i32 {\n    let x = 1;\n//  let x = 2;\n    x + a\n}\n",
            'fn f(a: &str) -> String {\n    let q = "\nSELECT 1\n";\n    format!("{q}{a}")\n}\n',
            (
                "struct A;\nstruct B;\n\nimpl A {\n",
                "    fn f(&self) -> i32 {\n        1\n    }\n",
                "}\n\nimpl B {\n    fn f(&self) -> i32 {\n        2\n    }\n}\n",
                "A.f",
            ),
            "fn f(a: i32) -> i32\n{\n    a\n}\n",
        ),
    ),
    "A.java": (
        "class Broken {\n  int x( {\n",
        forms(
            "class",
            "  int f(int a) {\n    int x = 1;\n//  x = 2;\n    return x + a;\n  }\n",
            '  String f(String a) {\n    String q = """\nSELECT 1\n""";\n    return q + a;\n  }\n',
            ("class A {\n", "  int f() {\n    return 1;\n  }\n", "}\n\nclass B {\n  int f() {\n    return 2;\n  }\n}\n", "A.f"),
            "  int f(int a)\n  {\n    return a;\n  }\n",
        ),
    ),
}
CASES = {  # the path in the repository, and what is there
    f"{form.replace(' ', '_')}/{name}": (name, form) for name, (_, made) in BROKEN.items() for form in (*made, "another signature")
}


@pytest.fixture(scope="module")
def faulty(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("faulty")
    build_graph(root, {path: "".join(code_in(*case)[:3]) for path, case in CASES.items()})
    return root


def code_in(name: str, form: str) -> tuple[str, str, str, str]:
    made = BROKEN[name][1]
    return made.get(form) or made["a comment at the margin"]


@pytest.mark.parametrize("end", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("where", ["above", "below"])
@pytest.mark.parametrize("path", CASES)
def test_beside_a_fault_a_function_is_shown_whole_or_not_at_all(faulty: Path, path: str, where: str, end: str) -> None:
    name, form = CASES[path]
    fault = BROKEN[name][0]
    before, code, after, symbol = code_in(name, form)
    began = before.count("\n") + 1
    if form == "another signature":
        code = code.replace(
            "f(", "f(" + {"a.py": "b, ", "a.ts": "b: number, ", "a.go": "b int, ", "a.rs": "b: i32, ", "A.java": "int b, "}[name], 1
        )
    package = "package a\n\n" if name == "a.go" else ""
    before = package + (f"{fault}\n\n" if where == "above" else "") + before.removeprefix(package)
    text = before + code + after + (f"\n\n{fault}" if where == "below" else "")
    (faulty / "repo" / path).write_bytes(text.replace("\n", end).encode())
    out = ask_as_built(faulty, f"{path}:{symbol}:{'Method' if '.' in symbol else 'Function'}")
    whole = "\n".join(f"{n} | {line}".rstrip() for n, line in enumerate(code.splitlines(), before.count("\n") + 1))
    if "## Code" in out:
        assert out.split("## Code ")[1].split("\n\n")[0].split("\n", 1)[1] == whole, out
    else:
        assert "its parser cannot read line " in out and f"In the last build it began at line {began}." in out, out


#: A function whose end is missing, and the comment on the one after it.
UNCLOSED = {
    "a.py": ("def g(x):\n    return [\n", "# Says it.\n", "def f(a):\n    return a\n"),
    "a.ts": ("export const g = async (x) => {\n  await x\n", "/** Says it. */\n", "export function f(a: number) {\n  return a;\n}\n"),
    "a.go": ("package a\n\nfunc g(x int) {\n\th(x\n}\n", "// f says it.\n", "func f(a int) int {\n\treturn a\n}\n"),
    "a.rs": ("fn g() -> R {\n    if a {\n        b();\n    }\n    Ok(())\n", "/// Says it.\n", "pub fn f(a: i32) -> i32 {\n    a\n}\n"),
    "b.rs": ('fn g() {\n    let x = "abc\n}\n', '/// Says "it".\n/// And more.\n', "pub fn f(a: i32) -> i32 {\n    a\n}\n"),
}


WHEN = [(name, when) for name in UNCLOSED for when in ("after the build", "before it")]


@pytest.mark.parametrize(("name", "when"), [case for case in WHEN if case != ("a.py", "before it")])  # that one is not in the graph
def test_a_comment_that_the_fault_above_has_taken_is_not_left_out_in_silence(tmp_path: Path, name: str, when: str) -> None:
    fault, comment, code = UNCLOSED[name]
    text = f"{fault}\n{comment}{code}"
    build_graph(tmp_path, {name: text if when == "before it" else ("package a\n\n" if name == "a.go" else "") + comment + code})
    edit(tmp_path, text, name)
    out = ask_as_built(tmp_path, f"{name}:f:Function")
    whole = "".join(f"{n} | {line}\n" for n, line in enumerate((comment + code).splitlines(), fault.count("\n") + 2))
    assert whole in out if "## Code" in out else "its parser cannot read line " in out, out


def test_python_that_is_newer_than_ours_is_no_fault(tmp_path: Path) -> None:
    later = "def g(x):\n    try:\n        return x\n    except KeyError, ValueError:\n        return 0\n\n\n"  # Python 3.14
    two = "class A:\n    def __init__(self):\n        self.a = 1\n\n\nclass B:\n    def __init__(self):\n        self.b = 2\n"
    build_graph(tmp_path, {"a.py": later + two})
    assert "14 |     def __init__(self):\n15 |         self.b = 2\n" in ask(tmp_path, "a.py:B.__init__:Method")


MARKS = "<<<<<<< ours\n{}=======\n{}>>>>>>> theirs\n"
INSIDE = {  # a function with a fault in it: before it, the function as it was, as it is, after it
    "marks/a.py": (
        "",
        "def f(a):\n    x = 1\n    y = 2\n    return x + y\n",
        "def f(a):\n    x = 1\n" + MARKS.format("    y = 2\n", "    y = 3\n") + "    return x + y\n",
        "\n\ndef g():\n    return 1\n",
    ),
    "blank/a.py": (
        "",
        "def f(a):\n    x = 1\n\n    return x\n",
        "def f(a):\n    x = 1\n\n" + MARKS.format("    y = 2\n", "    y = 3\n") + "    return x\n",
        "",
    ),
    "out/a.py": (
        "",
        "def f(a):\n    x = 1\n    y = 2\n    return x\n",
        "def f(a):\n    x = 1\n   y = 2\n    return x\n",
        "\n\ndef g():\n    return 1\n",
    ),
    "method/a.py": (
        "class A:\n",
        "    def f(self):\n        x = 1\n\n        return x\n",
        "    def f(self):\n        x = 1\n\n       return x\n",
        "\n    def g(self):\n        return 1\n",
    ),
    "head/a.py": (
        "class A:\n",
        "    def f(self):  # b\n        # c\n        return 1\n",
        "    def f(self):  # b\n        # c\n" + MARKS.format("        # d\n", "        # e\n") + "        return 1\n",
        "\n\nclass B:\n    pass\n",
    ),
    "end/a.ts": (
        "",
        "export function f(a: number) {\n  if (a) {\n    a = 1;\n  }\n  return a;\n}\n",
        "export function f(a: number) {\n  if (a) {\n    a = 1;\n  }\n  }\n  return a;\n}\n",
        "",
    ),
    "arrow/a.ts": (
        "",
        "export const f = (a: number) => {\n  if (a) {\n    a = 1;\n  }\n\n  return a;\n};\n",
        "export const f = (a: number) => {\n  if (a) {\n    a = 1;\n  }\n  }\n\n  return a;\n};\n",
        "",
    ),
    "comment/a.ts": (
        "class A {\n",
        "  f(a: number) {\n    a = 1;\n    // And more.\n    b = a;\n  }\n",
        "  f(a: number) {\n    a = 1;\n    }\n    // And more.\n    b = a;\n  }\n",
        "}\n",
    ),
    "members/a.ts": (
        "class A {\n",
        "  f(a: number) {\n    this.a = a;\n    this.b = a;\n    this.c = a;\n  }\n",
        "  f(a: number) {\n    this.a = a;\n    }\n    this.b = a;\n    this.c = a;\n  }\n",
        "}\n",
    ),
    "margin/a.py": (
        "",
        "def f(a):\n    x = 1\n    return x\n",
        "def f(a):\n    x = 1\nprint(x)\n    return x\n",
        "\n\ndef g():\n    return 1\n",
    ),
    "margin/b.py": (
        "class A:\n",
        "    def f(self):\n        x = 1\n\n        return x\n",
        "    def f(self):\n        x = 1\n\nimport pdb; pdb.set_trace()  # look\n\n        return x\n",
        "\n    def g(self):\n        return 1\n",
    ),
    "brace/a.go": (
        "package a\n\n",
        "func f(a int) int {\n\treturn a\n}\n",
        "func f(a int) int\n{\n\treturn a\n}\n",
        "",
    ),
    "end/a.go": (
        "package a\n\n",
        "func f(a int) int {\n\tif a > 1 {\n\t\ta = 1\n\t}\n\treturn a\n}\n",
        "func f(a int) int {\n\tif a > 1 {\n\t\ta = 1\n\t}\n\t}\n\treturn a\n}\n",
        "",
    ),
    "end/a.rs": (
        "",
        "fn f(a: i32) -> i32 {\n    if a > 1 {\n        g();\n    }\n    a\n}\n",
        "fn f(a: i32) -> i32 {\n    if a > 1 {\n        g();\n    }\n    }\n    a\n}\n",
        "",
    ),
    "end/A.java": (
        "class A {\n",
        "  int f(int a) {\n    if (a > 1) {\n      a = 1;\n    }\n    return a;\n  }\n",
        "  int f(int a) {\n    if (a > 1) {\n      a = 1;\n    }\n    }\n    return a;\n  }\n",
        "}\n",
    ),
}


@pytest.fixture(scope="module")
def inside(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("inside")
    build_graph(root, {path: before + was + after for path, (before, was, _, after) in INSIDE.items()})
    return root


@pytest.mark.parametrize("path", INSIDE)
def test_a_function_with_a_fault_in_it_is_not_cut_short(inside: Path, path: str) -> None:
    before, _, now, after = INSIDE[path]
    edit(inside, before + now + after, path)
    out = ask_as_built(inside, f"{path}:{'A.f:Method' if 'class' in before else 'f:Function'}")
    whole = "\n".join(f"{n} | {line}".rstrip() for n, line in enumerate(now.splitlines(), before.count("\n") + 1))
    assert f"{whole}\n" in out if "## Code" in out else "its parser cannot read line " in out, out


@pytest.mark.filterwarnings("error")
def test_the_line_of_the_fault_is_the_one_that_is_named(tmp_path: Path) -> None:
    text = "def f(a):\n    if a:\n        x = 1\n    else:\n        x = '\\d'\n    return x\n"  # Python warns of such a text
    build_graph(tmp_path, {"a.py": text})
    edit(tmp_path, text.replace("    else:", "   else:"), "a.py")
    assert "its parser cannot read line 4" in ask_as_built(tmp_path, "a.py:f:Function")
    edit(tmp_path, text.replace("return x", "return x x"), "a.py")
    assert "its parser cannot read line 6" in ask_as_built(tmp_path, "a.py:f:Function")


def test_one_of_two_with_a_name_is_not_shown_for_the_other(tmp_path: Path) -> None:
    unix, windows = "#[cfg(unix)]\nfn f(a: i32) -> i32 {\n    a + 1\n}\n", "#[cfg(windows)]\nfn f(a: i32) -> i32 {\n    a + 2\n}\n"
    build_graph(tmp_path, {"a.rs": f"{unix}\n{windows}"})
    edit(tmp_path, f'fn e() {{\n    let x = "abc;\n}}\n\n{unix}\n// "\n\n{windows}', "a.rs")  # the text without its end hides the first one
    out = ask_as_built(tmp_path, "a.rs:f:Function")
    assert "## Code" not in out and "its parser cannot read line " in out, out


ODD = {  # valid code that a parser cannot read, and faults that once ended the answer
    "a.c": (
        "int g(int a) { return a; }\n\n/* About f. */\nint f(int a)\n{\n  return g(a);\n}\n",
        "int g(int a) { return a }\n\n/* About f. */\nint f(int a)\n{\n  return g(a);\n}\n",
        "3 | /* About f. */\n4 | int f(int a)\n5 | {\n6 |   return g(a);\n7 | }\n",
    ),
    "b.c": ("int f(int a) {\n  return a;\n}\n", "#include <stdio.h>{\nint f(int a) {\n  return a;\n}\n", ""),
    "a.kt": (
        "fun g(a: Int): Int {\n  return a\n}\n\nfun f(a: Int): Int {\n  return a\n}\n",
        "fun g(a: Int):: Int {\n  return a\n}\n\nfun f(a: Int): Int {\n  return a\n}\n",
        "",
    ),
    "b.kt": (
        "class C\n\n// About f.\n@OptIn(X::class)\n@Preview(show = true)\nfun f(a: Int) {\n  g(a)\n}\n",
        None,
        "3 | // About f.\n4 | @OptIn(X::class)\n5 | @Preview(show = true)\n6 | fun f(a: Int) {\n",
    ),
}


@pytest.mark.parametrize("name", ODD)
def test_c_and_kotlin_are_answered_too(tmp_path: Path, name: str) -> None:
    was, now, shown = ODD[name]
    build_graph(tmp_path, {name: was})
    if now is not None:
        edit(tmp_path, now, name)
    out = ask_as_built(tmp_path, f"{name}:f:Function")
    assert shown in out if shown else "## Code" in out or "its parser cannot read line " in out, out


OFF = {
    "in quotes": ("def add(a):\n    return a\n", '"""\n{}"""\n', "off.py", "add"),
    "in comments": ("def add(a):\n    return a\n", "{}", "off.py", "add"),
    "in a comment": ("export function add(a: number) {\n  return a;\n}\n", "/*\n{}*/\n", "off.ts", "add"),
    "in a text": ("export function add(a: number) {\n  return a;\n}\n", "const old = `\n{}`;\n", "off.ts", "add"),
}


@pytest.mark.parametrize("fault", ["", "\n\nfunction broken( {\n", "\n\ndef broken(:\n"], ids=["alone", "with a fault", "with another"])
@pytest.mark.parametrize("how", OFF)
def test_code_that_is_switched_off_is_not_live(tmp_path: Path, how: str, fault: str) -> None:
    code, off, name, symbol = OFF[how]
    build_graph(tmp_path, {name: code})
    shut = "".join(f"# {line}\n" for line in code.splitlines()) if how == "in comments" else off.format(code)
    edit(tmp_path, shut + fault, name)
    out = ask_as_built(tmp_path, f"{name}:{symbol}:Function")
    assert "## Code" not in out and ("does not have it" in out if not fault else "its parser cannot read line" in out), out


def test_a_long_one_is_cut_beside_other_sections_and_whole_alone(shop: Path) -> None:
    out = ask(shop, "long")
    last = int(out.split("\n… ")[0].rsplit("\n", 1)[1].split(" | ")[0])
    assert f"… {1002 - last} more lines: shop/long.py:{last + 1}-1002, or context with include" in out, out[-600:]
    assert 11_000 < len(out) < 13_000 and "Callees" in out
    assert "\n1002 |     return n" in ask(shop, "long", include=["code"])


def test_a_line_that_is_a_picture_does_not_fill_the_answer(shop: Path) -> None:
    out = ask(shop, "LOGO")
    left = len(LOGO.split("\n")[0]) - 400
    assert f"… {left:,} more characters in this line" in out and "1 | LOGO = 'data:image/png;base64,iVBOR" in out and len(out) < 1_500, out[
        :900
    ]
    assert len(ask(shop, "LOGO", include=["code"])) < 1_500


@pytest.mark.parametrize(("include", "most"), [(None, 20_000), (["code"], 62_000)], ids=["with callers", "code alone"])
def test_many_long_ones_in_one_question_stay_within_what_a_client_takes(shop: Path, include: list[str] | None, most: int) -> None:
    more = {"include": include} if include else {}
    five = ask(shop, "long, long1, long2, long3, long4", **more)
    assert len(five) < most and five.count("## Code ") == 5, len(five)
    assert include or five.count("## Callers (") == 5
    names = ["long", *(f"long{i}" for i in range(30))]
    everyone = ask(shop, ", ".join(names), **more)
    assert len(everyone) < 70_000, len(everyone)
    assert all(f"def {name}(" in everyone or f" {name}," in everyone or f" {name}." in everyone for name in names)


def test_several_names_are_answered_in_one_question(shop: Path) -> None:
    out = ask(shop, "shop/price.py:total:Function, other, absent, other")
    assert out.count("## Code ") == 2 and "def other():" in out and "No symbol named `absent`" in out, out
    assert "No symbol named `absent`" in ask(shop, "absent, gone")


def test_code_of_a_file_that_git_ignores_now_is_not_shown(shop: Path) -> None:
    (shop / "repo" / ".gitignore").write_text("elsewhere/\n")
    (shop / "repo" / "elsewhere").mkdir()
    (shop / "repo" / "elsewhere" / "price.py").write_text(PRICE.replace("tax = 2", "tax = 'hidden'"))
    (shop / "repo" / "shop" / "price.py").unlink()
    (shop / "repo" / "shop" / "price.py").symlink_to("../elsewhere/price.py")
    assert "hidden" not in ask(shop, "shop/price.py:total:Function")


LANGUAGES = {
    "b.ts": ("/** Doc. */\nexport const total = (a: number) => {\n  return a;\n};\n", "total", (1, 4)),
    "c.ts": ("const x = 1; // one\n@Injectable()\nexport class Cart {\n  size = 1;\n}\n", "Cart", (2, 5)),
    "d.ts": (
        "export class Till {\n  a = 1;\n  @log({\n    deep: true,\n  })\n  open(): number {\n    return 1;\n  }\n}\n",
        "Till.open",
        (3, 8),
    ),
    "n.ts": (
        "const x = 1;\n/** Doc. */\nexport function one(a: string): string;\nexport function one(a: number): number;\nexport function one(a: any) {\n  return a;\n}\n",
        "one",
        (2, 7),
    ),
    "o.ts": (
        "class Till {\n  /** Doc. */\n  open(a: string): string;\n  open(a: number): number;\n  open(a: any) {\n    return a;\n  }\n}\n",
        "Till.open",
        (2, 7),
    ),
    "e.go": ("package a\n\nvar one = 1\n\n// Total is all of it.\nfunc Total(n int) int {\n\treturn n\n}\n", "Total", (5, 8)),
    "f.rs": ("struct One;\n\n/// Doc.\n#[inline]\npub fn total(n: u8) -> u8 {\n    n\n}\n", "total", (3, 7)),
    "G.java": ("class G {\n  int a;\n\n  /** Doc. */\n  @Override\n  int size() {\n    return 1;\n  }\n}\n", "G.size", (4, 8)),
    "i.py": ("import a\n\n# Both.\n@a.route('/x')\ndef one(): return 1\n", "one", (3, 5)),
    "j.ts": ("const x = 1;\n// One line.\nexport const one = () => 1;\n", "one", (2, 3)),
    "m.py": (
        "class Till:\n    # The first.\n    def open(self):\n        return 1\n\n    def shut(self):\n        return 0\n",
        "Till.open",
        (2, 4),
    ),
    "k.py": ("class Till:\n    # The only one.\n    def open(self):\n        return 1\n", "Till.open", (2, 4)),
    "h.cpp": ("int one = 1; // one\ntemplate <class T>\nint total(T a) {\n  return a;\n}\n", "total", (2, 5)),
}


@pytest.fixture(scope="module")
def many(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("many")
    build_graph(root, {name: text for name, (text, *_) in LANGUAGES.items()})
    return root


@pytest.mark.parametrize("edited", [False, True], ids=["as built", "edited"])
@pytest.mark.parametrize("name", LANGUAGES)
def test_the_whole_definition_in_every_language(many: Path, name: str, edited: bool) -> None:
    text, symbol, (first, last) = LANGUAGES[name]
    more = 1 if edited else 0
    edit(many, "\n" * more + text, name)
    out = ask(many, f"{name}:{symbol}:{'Class' if symbol == 'Cart' else 'Method' if '.' in symbol else 'Function'}")
    code = "\n".join(f"{n + more} | {line}".rstrip() for n, line in enumerate(text.split("\n")[first - 1 : last], first))
    assert f"## Code {name}:{first + more}-{last + more}\n{code}\n" in out, out
