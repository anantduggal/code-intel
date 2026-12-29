"""What a variable holds at each place that reads it (pipeline/ts_flow.py). Whatever Node 26 finds there in some run is among it."""

from __future__ import annotations

import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path

import pytest
from tree_sitter import Node, Parser

from code_intel.tests.graph_fixture import build_graph
from pipeline.languages import ts_calls
from pipeline.ts_flow import SPACES, Flow, Marks
from pipeline.ts_parser import TSX_LANGUAGE
from pipeline.ts_scopes import names_bound_by


def _held(code: str) -> str:
    """What ``x`` can hold in each ``r(x)`` of a function body: the number it was set to, 0 for nothing, ? for something else."""
    root = Parser(TSX_LANGUAGE).parse(b"function f(a, b) { " + code.encode() + b" }").root_node
    assert not root.has_error
    body = root.named_children[0].child_by_field_name("body")
    assert body is not None
    flow, out, stack = Flow(Marks(root), body, "x", names_bound_by), [], [root]
    while stack:
        node = stack.pop()
        stack += reversed(node.named_children)
        if node.type == "call_expression" and (node.text or b"").startswith(b"r("):
            held = flow.at(node.named_children[1].named_children[0])
            values = [h.node.child_by_field_name("value") or h.node if h.node is not None else None for h in held or ()]
            named = [
                "?" if h.how == "changed" else "0" if v is None else (v.text or b"").decode()
                for h, v in zip(held or (), values, strict=True)
            ]
            out.append("".join(sorted(named)) or "-")
    return " ".join(out)


@pytest.mark.parametrize(
    ("code", "held"),
    [
        ("let x = 1; r(x); x = 2; r(x)", "1 2"),
        ("let x; r(x); x = 2; r(x)", "0 2"),
        ("let x = 1; if (a) x = 2; r(x)", "12"),
        ("let x = 1; if (a) { x = 2; return } r(x)", "1"),
        ("let x = 1; if (a) { x = 2 } else { x = 3 } r(x)", "23"),
        ("let x = 1; a && (x = 2); r(x); a ? (x = 3) : (x = 4); r(x)", "12 34"),
        ("let x = 1; while (a()) { r(x); x = 2 } r(x)", "12 12"),
        ("let x = 1; do { r(x); x = 2 } while (a()); r(x)", "12 2"),
        ("let x = 1; for (;;) { x = 2; if (a()) break; x = 3 } r(x)", "2"),
        ("let x = 1; for (let i = 0; i < a; i++, x = 2) { if (b()) { x = 3; continue } r(x) } r(x)", "12 12"),
        ("let x = 1; for (x of a) { r(x) } r(x)", "? 1?"),
        ("let x = 1; out: for (;;) { for (;;) { x = 2; if (a()) break out; x = 3; if (b()) continue out } } r(x)", "2"),
        ("let x = 1; switch (a) { case 1: x = 2; case 2: r(x); break; default: x = 3 } r(x)", "12 123"),
        ("let x = 1; switch (a) { case 1: x = 2; break; case 2: return } r(x)", "12"),
        ("let x = 1; try { x = 2; a(); x = 3 } catch { r(x) } r(x)", "123 123"),
        ("let x = 1; try { x = 2; if (a()) return; x = 3 } finally { r(x) } r(x)", "123 3"),
        ("let x = 1; for (;;) { try { x = 2; break } finally { x = 3 } } r(x)", "3"),
        ("let x = 1; if (a) { x = 2; try { return b() } catch { return } } r(x)", "1"),
        ("let x = 1; if (a) { x = 2; try { return b() } finally { b() } } r(x)", "1"),
        ("let x = 1; if (a) { x = 2; try { b() } finally { return } } r(x)", "1"),
        ("let x = 1; if (a) { x = 2; try { return b() } catch {} } r(x)", "12"),
        ("let x = 1; if (a) { x = 2; try { b() } catch { return } finally { b() } } r(x)", "12"),
        ("let x = 1; const go = () => { x = 2 }; r(x); go(); r(x)", "1 12"),
        ("let x = 1; x = 2; const go = () => r(x); x = 3; go()", "3"),
        ("let x = 1; x = 2; function go() { r(x) } go(); x = 3", "23"),
        ("let x = 1; { let x = 2; r(x) } r(x); ((x) => r(x))(3)", "- 1 -"),
        ("let x = 1; x += 1; r(x); x = 2; x++; r(x); x ||= 3; r(x)", "? ? 3?"),
        ("let x = 1; ({ x } = a); r(x)", "{ x } = a"),
        ("let x = 1; return; r(x)", "-"),
        ("let x = 1; switch (a) { default: r(x); break; case ((x = 2), b): r(x) } r(x)", "2 2 2"),
        ("let x = 1; switch (a) { case 1: r(x); break; default: r(x); case ((x = 2), b): r(x) } r(x)", "1 2 2 12"),
        ("let x = 1; a?.b(x = 2); r(x)", "12"),
        ("let x = 1; a?.(x = 2); r(x)", "12"),
        ("let x = 1; a?.b.c(x = 2).d[(x = 3)]; r(x)", "13"),
        ("let x = 1; (a?.b)(x = 2); r(x)", "2"),
        ("let x = 1; const { c = (x = 2) } = a; r(x)", "12"),
        ("let x = 1; class K { static s = (x = 2); t = (x = 3) } r(x); new K(); r(x)", "2 23"),
        ("let x = 1; const o = { [(x = 2)]() {} }; r(x)", "2"),
        *((f"let x = 1;{s}x{s}={s}2;{s}r({s}x{s})", "2") for s in SPACES),
        ("let x = 1, \u00e9x = 3, xe\u0301 = 4; \u00e9x = 5; xe\u0301 = 6; r(x)", "1"),
    ],
)
def test_what_a_variable_holds_where_it_is_read(code: str, held: str) -> None:
    assert _held(code) == held


def test_the_spaces_are_those_of_the_language() -> None:
    """White space is what Unicode calls a space separator and the byte order mark; two characters more end a line."""
    beyond_ascii = map(chr, range(0x80, sys.maxunicode + 1))
    assert set(SPACES) == {c for c in beyond_ascii if unicodedata.category(c) in ("Zs", "Zl", "Zp")} | {"\ufeff"}


def test_a_long_file_makes_no_variable_of_it_dearer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What the variables of a file have in common is found once, and each visits only what concerns it."""
    marks: list[Marks] = []
    steps = [0]

    class Counted(Marks):
        def __init__(self, root: Node) -> None:
            super().__init__(root)
            marks.append(self)

    def counted(flow: Flow, node: Node | None, state: object, run: Callable[..., object] = Flow._step) -> object:
        steps[0] += 1
        return run(flow, node, state)

    monkeypatch.setattr(ts_calls, "Marks", Counted)
    monkeypatch.setattr(Flow, "_step", counted)
    each = []
    for count in (50, 400):
        marks.clear()
        steps[0] = 0
        code = "".join(f"let v{i} = new A(); if (q({i})) {{ v{i} = new A(); if (q.x) throw 1 }}\nv{i}.go()\n" for i in range(count))
        build_graph(tmp_path / str(count), {"a.js": "class A { go() {} }\n" + code})
        assert len(marks) == 1
        each.append(steps[0] / count)
    assert each[1] < each[0] * 1.2


@pytest.mark.parametrize(
    ("code", "left"),
    [
        ("try { return b() } catch { return }", {"return"}),
        ("try { return b() } catch { throw a }", {"return", "throw"}),
        ("try { return b() } finally { b() }", {"return"}),
        ("try { return b() } catch { return } finally { b() }", {"return"}),
        ("try { b() } finally { return }", {"return"}),
        ("try { return b() } catch {}", {"return", "on"}),
        ("try { b() } catch { return } finally {}", {"return", "on"}),
        ("try { b() } finally { b() }", {"on"}),
    ],
)
def test_a_try_goes_on_only_where_a_part_of_it_does(code: str, left: set[str]) -> None:
    root = Parser(TSX_LANGUAGE).parse(b"function f(a, b) { " + code.encode() + b" }").root_node
    statement = root.descendant_for_byte_range(19, 18 + len(code))
    assert statement is not None and statement.type == "try_statement"
    assert {how for how, _ in Marks(root).outcomes(statement)} == left


@pytest.mark.parametrize(
    "code", ["a" + " + a" * 3000, "a" + ".then(b)" * 3000, "if (a) {} else " * 3000 + "return"], ids=["sum", "chain", "else if"]
)
def test_code_as_deep_as_it_is_long(code: str) -> None:
    root = Parser(TSX_LANGUAGE).parse(b"function f(a, b) { " + code.encode() + b" }").root_node
    assert not root.has_error
    body = root.named_children[0].child_by_field_name("body")
    assert body is not None
    marks = Marks(root)
    assert marks.calls(body) == ("then" in code)
    assert {how for how, _ in marks.outcomes(body)} == {"on"} | ({"return"} if "return" in code else set())


@pytest.mark.parametrize(
    "expression",
    ["{" * 1500 + "r(x)" + "}" * 1500, "r(x)" + "+1" * 1500, "if(a){}else " * 1500 + "r(x)", "a" + ".f()" * 1500 + ".f(r(x))"],
    ids=["blocks", "sum", "branches", "chain"],
)
def test_deep_expression_retains_assignment(expression: str) -> None:
    assert _held("let x=1; x=2; " + expression) == "2"


@pytest.mark.parametrize("length", [2, 1000])
def test_watched_receiver_and_callable_guard_inside_chain(length: int) -> None:
    code = "function f(){let x=()=>1; if (x) a.start(x ||= other)" + ".next()" * length + "; r(x)}"
    root = Parser(TSX_LANGUAGE).parse(code.encode()).root_node
    assert not root.has_error
    body = root.named_children[0].child_by_field_name("body")
    assert body is not None
    start = code.index("a.start")
    receiver = root.descendant_for_byte_range(start, start + len("a.start"))
    last = code.rindex("x")
    read = root.descendant_for_byte_range(last, last + 1)
    assert receiver is not None and receiver.type == "member_expression" and read is not None
    marks = Marks(root)
    watched = Flow(marks, body, "", names_bound_by, writes={}, reads=[receiver])
    assert {h.how for h in watched.at(receiver) or ()} == {"nothing"}
    guarded = Flow(marks, body, "x", names_bound_by, callable_guards=True)
    assert {h.how for h in guarded.at(read) or ()} == {"declared"}
