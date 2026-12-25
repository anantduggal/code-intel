"""What a name does where it stands (code_intel/review/written.py), in each language: every form is a line of its own."""

from __future__ import annotations

import pytest

from code_intel.review.checks import _Names
from code_intel.review.engine import review
from code_intel.review.snapshot import Snapshot
from code_intel.review.written import does

#: By file: lines in which ``nn`` is bound, in which it is something else (behind a dot, a key, a member), and in which it is read bare.
FORMS = {
    "a.ts": (
        [
            "const nn = 1;",
            "nn = 2;",
            "nn += 3;",
            "const {a: nn} = o;",
            "const [a, nn] = o;",
            "function f(nn: number) {}",
            "function h(...nn: X[]) {}",
            "const i = nn => 1;",
            "for (const nn of x) {}",
            "try {} catch (nn) {}",
            "import {a as nn} from 'a';",
            "import * as nn from 'a';",
            "function nn() {}",
        ],
        [
            "o = {nn: 1};",
            "class A { nn = 1 }",
            "class B { nn() {} }",
            "interface C { nn: number }",
            "x.nn();",
            "x?.nn();",
            "x['nn']();",
            "x.nn = 2;",
            "this.nn();",
            "const a = x.nn;",
            "f(x.nn);",
        ],
        [
            "nn();",
            "f(nn);",
            "const a = nn;",
            "o = {nn};",
            "return_(nn + 1);",
            "const b = () => nn;",
        ],
    ),
    "a.tsx": (
        [],
        ["const a = <B nn={1} />;", "const a = <B c={x.nn} />;", "const a = <x.nn />;", "const a = <b>nn</b>;"],
        ["const a = <B c={nn} />;"],
    ),
    "a.go": (
        [
            "func f(nn int) {}",
            "func f() (nn int) { return }",
            "func f() { nn := 1 }",
            "func f() { a, nn := g() }",
            "func f() { nn = 2 }",
            "var nn = 3",
            "func f() { for nn := range x {} }",
            "const nn = 1",
            "func nn() {}",
        ],
        [
            "type S struct { nn int }",
            "type I interface { nn() }",
            "func (s S) nn() {}",
            "func f() { x.nn() }",
            "var a = x.nn",
            "func f() { x.nn = 1 }",
            "func f() { g(x.nn) }",
        ],
        ["func f() { nn() }", "var a = nn", "func f() { g(nn) }", "func f() { nn++ }", "var a = T{b: nn}", "var a = T{nn: 1}"],
    ),
    "a.rs": (
        [
            "fn f(nn: i32) {}",
            "fn f() { let nn = 1; }",
            "fn f() { let mut nn = 1; }",
            "fn f() { nn = 3; }",
            "fn f() { nn += 1; }",
            "fn f() { let (a, nn) = b; }",
            "fn f() { for nn in x {} }",
            "fn f() { |nn| 1; }",
            "fn nn() {}",
            "fn f() { if let Some(nn) = o {} }",
            "fn f() { match o { nn => 1 }; }",
            "use a::b as nn;",
        ],
        [
            "fn f() { S { nn: 1 }; }",
            "struct S { nn: i32 }",
            "fn f() { let S { nn } = s; }",
            "fn f() { <S>::nn(s); }",
            "fn f() { T::nn(); }",
            "fn f() { T:: /* a */ nn(); }",
            'fn f() { println!("{}", x.nn()); }',
            'fn f() { println!("{}", T::nn()); }',
        ],
        ["fn f() { nn(); }", "fn f() { let a = nn; }", "fn f() { S { nn }; }", 'fn f() { println!("{}", nn); }'],
    ),
    "a.java": (
        [
            "class A { int nn; }",
            "class A { void f(int nn) {} }",
            "class A { void f() { int nn = 1; } }",
            "class A { void f() { nn = 2; } }",
            "class A { void f() { for (int nn : x) {} } }",
        ],
        ["class A { void f() { g(A::nn); } }", "class A { int f() { return this.nn; } }", "class A { void f() { x.nn(); } }"],
        [
            "class A { void nn() {} }",
            "class A { void f() { nn(); } }",
            "class A { int f() { return nn; } }",
        ],
    ),
    "a.kt": (
        [
            "fun f(nn: Int) {}",
            "fun f() { val nn = 1 }",
            "fun f() { nn = 2 }",
            "fun f() { for (nn in x) {} }",
            "fun f() { val (nn, b) = c }",
            "fun f() { g { nn -> 1 } }",
        ],
        ["fun f() { x.nn() }"],
        ["fun f() { g(nn = 1) }", "fun f() { nn() }", "fun f() { g(nn) }", "fun f() { val a = nn }"],
    ),
    "a.cpp": (
        [
            "int f(int nn) {}",
            "void f() { int nn = 1; }",
            "void f() { auto nn = 1; }",
            "void f() { nn = 3; }",
            "void f() { nn += 1; }",
            "void f() { for (auto nn : x) {} }",
            "void f() { int *nn; }",
            "void f() { int nn[3]; }",
            "void nn() {}",
        ],
        ["void f() { x.nn(); }", "void f() { x->nn(); }", "void f() { A::nn(); }"],
        ["void f() { nn(); }", "int f() { return nn; }", "void f() { g(nn); }"],
    ),
}
ROWS = [
    (path, line, what)
    for path, forms in FORMS.items()
    for what, lines in zip(("bound", "other", "read"), forms, strict=True)
    for line in lines
]


#: A variable of that name in the same file: only beside one is a bare name known to be it.
BESIDE = {
    "a.ts": "let nn = 0;",
    "a.tsx": "let nn = 0;",
    "a.go": "var nn = 0",
    "a.rs": "static nn: i32 = 0;",
    "a.java": "class Z { int nn; }",
    "a.kt": "val nn = 0",
    "a.cpp": "int nn;",
}


@pytest.mark.parametrize(("path", "line", "what"), ROWS, ids=lambda v: v)
def test_what_a_name_does(path, line, what):
    top = "package p" if path == "a.go" else ""
    assert does(path, f"{top}\n{line}\n{BESIDE[path]}\n", "nn") == {2: {what}, 3: {"bound"}}
    if what == "read":
        assert does(path, f"{top}\n{line}\n", "nn") == {2: {"other"}}


BOTH, OTHER, BOUND = {"bound", "other"}, {"other"}, {"bound"}
TAKEN = {
    "const {nn} = o;": BOTH,
    "const {nn = 1} = o;": BOTH,
    "const {a, ...nn} = o;": BOUND,
    "const {a: {nn}} = o;": BOTH,
    "const {a: {nn} = {}} = o;": BOTH,
    "({nn} = o);": BOTH,
    "function g({nn}: T) {}": BOTH,
    "function g({nn = 1}: T = {}) {}": BOTH,
    "const g = ({nn}) => 1;": BOTH,
    "for (const {nn} of o) {}": BOTH,
    "const {nn: a} = o;": OTHER,
    "const {nn: a = 1} = o;": OTHER,
    "const {'nn': a} = o;": OTHER,
    "function g({nn: a}: T) {}": OTHER,
    "const {a: nn} = o;": BOUND,
    "const [nn] = o;": BOUND,
    "const {nn} = {nn: 1};": BOTH,
    "const {nn: a} = {nn: 1};": OTHER,
    "const {[nn]: a} = o;": OTHER,
    "import nn from 'a';": BOTH,
    "import {nn} from 'a';": BOTH,
    "import {nn as b} from 'a';": OTHER,
}


@pytest.mark.parametrize("path", ["a.ts", "a.tsx"])
@pytest.mark.parametrize("line", TAKEN)
def test_a_pattern_takes_a_property_and_binds_a_name(path, line):
    assert does(path, line, "nn") == {1: TAKEN[line]}


#: A text can name a member by any way, and nobody can list them all: each counts, whatever stands around it.
TEXTS = [
    "x['nn']",
    "x[`nn`]",
    "x[('nn')]()",
    "x['nn' as const]()",
    "'nn' in x",
    "let a: X['nn']",
    "spyOn(x, 'nn')",
    "const {['nn']: a} = x",
    "const {[('nn')]: a = 1} = x",
    "say('nn')",
    "get(x, 'a.nn')",
    "x[<const>'nn']()",
]


@pytest.mark.parametrize("line", TEXTS)
def test_a_text_can_name_it(line):
    assert does("a.ts", line, "nn") == {1: {"other"}}


def test_in_rust_the_dot_says_whether_it_is_a_field_or_a_method():
    fields = ["x.nn;", "x.nn = 2;", "match x.nn { _ => 1 };", "(x.nn)(1);", "f(x.nn);", "x.nn?;"]
    called = ["x.nn();", "x.nn::<u8>();", "x\n.nn();", "f(x.nn());", "x.nn()?.b;"]
    for what, lines in (("field", fields), ("called", called)):
        said = [does("a.rs", f"fn f() {{ {line} }}", "nn") or {} for line in lines]
        assert [set().union(*each.values()) for each in said] == [{what}] * len(lines)
    assert does("a.rs", "fn f() { let nn = x; nn.a(); }", "nn") == {1: {"bound", "read"}}  # what stands before the dot


def test_a_bare_name_can_be_the_member_where_the_file_takes_it_out_of_an_object():
    for taken in ("const {nn} = o;", "const {nn: nn} = o;", "const nn = o.nn;"):
        assert does("a.ts", f"{taken}\nnn();\n", "nn") == {1: BOTH, 2: OTHER}
    assert does("a.ts", "import {nn} from 'a';\nconst f = (nn) => nn;\nnn();\n", "nn") == {1: BOTH, 2: BOTH, 3: OTHER}
    assert does("a.ts", "const {a: nn} = o;\nnn();\n", "nn") == {1: BOUND, 2: {"read"}}


def test_a_comment_names_nothing_and_what_cannot_be_read_can():
    assert does("a.ts", "// nn\n/* a\n * nn */ nnn;\nf(`a\n${b} nn\n`);\n", "nn") == {1: {"noted"}, 3: {"noted"}, 5: {"other"}}
    assert does("a.go", "package p\n)) nn ((\n", "nn") == {2: {"other"}}
    assert does("a.txt", "nn", "nn") is None


@pytest.mark.parametrize("path", ["bin/many", "src/many.ts"], ids=["a program without an ending", "a file with one"])
def test_the_text_of_a_file_is_put_together_once_however_many_lines_are_asked_about(
    git_repo, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    repo = git_repo()
    repo.write("src/price.ts", "export function price(): number {\n  return 1;\n}\n")
    repo.write(path, "#!/usr/bin/env tsx\nconst price = 1;\n" + "console.log(price);\n" * 20 + "o.price();\n")
    before = repo.commit("before")
    repo.write("src/price.ts", "export const other = 1;\n")
    after = repo.commit("after")
    read: list[str] = []
    lines = Snapshot.lines
    said: list[bool] = []

    def ask(ctx):
        names = _Names(ctx, ctx.bix.symbols["src/price.ts:price:Function"], None)
        monkeypatch.setattr(Snapshot, "lines", lambda self, of: read.append(of) or lines(self, of))
        said.extend(names.at(path, line) for line in range(2, 24))
        monkeypatch.setattr(Snapshot, "lines", lines)
        return []

    review(repo.path, base=before, head=after, checks=[ask])
    assert read == [path] and len(said) == 22 and said[-1]
