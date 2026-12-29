"""A file that is twice as long takes twice the work, and not four times: each line of ours is counted, so no clock is asked."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path
from types import FrameType
from typing import Any

import pytest
from tree_sitter import Parser, QueryCursor

import pipeline
from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline import syntax_search, ts_fields, ts_parser, ts_recover, ts_shown
from pipeline.syntax_search import captures
from pipeline.ts_parser import TSX_LANGUAGE

OURS = str(Path(pipeline.__file__).parent)
LENGTH = 80
ROW = "interface Row { id: number; run?: (x: A) => void }\nclass A { go() {} }\nclass B { go() {} }\n"
LONG = {
    "a list of objects": ("export const a = [", "  {{ id: {i}, name: 'n{i}' }},", "]"),
    "a list with a type": (ROW + "export const a: Row[] = [", "  {{ id: {i} }},", "]"),
    "a list of functions": ("export const a = [", "  (x) => x.go{i}(),", "]"),
    "a list of lists": (ROW + "export const a: Row[][] = [", "  [{{ id: {i} }}],", "]"),
    "a tuple with an open end": (ROW + "export const a: [A, ...Row[]] = [new A(),", "  {{ id: {i} }},", "]"),
    "a list of names": ("function f() {}\nexport const a = [", "  f,", "]"),
    "functions, each asked for what it gives": (ROW, "export function f{i}() {{ return new A() }}\nf{i}().go()", ""),
    "functions in a function that call another one": (
        ROW + "export function f() {\n  function made() { return new A() }",
        "  function f{i}() {{ return made() }}\n  f{i}().go()",
        "}",
    ),
    "a list that is filled": (ROW + "const a = []", "a.push(new A())", "export function f() { a[0].go() }"),
    "a list that is filled with objects": (
        "const a = []",
        "a.push({{ go: (x) => x.go{i}() }})",
        "export function f() { for (const b of a) b.go() }",
    ),
    "a list of objects, then read": (
        "const a = [",
        "  {{ go: (x) => x.go{i}() }},",
        "]\nexport function f() { for (const b of a) b.go() }",
    ),
    "a call with many arguments": ("function f(...x) {}\nf(", "  {{ id: {i} }},", ")"),
    "a call with texts and functions": ("function f(x) {}\nf({", "  t{i}: 'text {i}', f{i}: (x) => f(x),", "})"),
    "a call with one text and functions": ("function f(x) {}\nf({ name: 'x',", "  f{i}: (x) => f(x),", "})"),
    "a call with objects, each with a function": ("function f(...x) {}\nf(", "  {{ name: 'x{i}', run: (x) => f(x) }},", ")"),
    "calls in a file": ("function f(x) { return x }", "f({i})\nexport const a{i} = f({i})", ""),
    "statements in a function": ("function f(x) { return x }\nexport function g() {", "  const a{i} = f({i})", "}"),
    "a variable that is set again": (
        ROW.replace("go() {}", "go() { return this }") + "export function f() { let a = new A()",
        "  a = a.go()",
        "}",
    ),
    "fields of a class": ("export class C {", "  a{i} = {i}", "  b() { return this.a1 } }"),
    "cases of a switch": ("function f(x) {}\nexport function g(a) { switch (a) {", "  case {i}: f({i}); break", "} }"),
    "children of a tag": ("function B() { return 1 }\nexport function C() { return <div>", "  <B a={{{i}}} />", "</div> }"),
    "types of other modules": (ROW, "export function f{i}(x: import('./b').B[], y: A) {{ y.go() }}\nimport('./c').then(f{i})", ""),
    "names that a file exports": ("const b = 1", "const a{i} = {i}\nexport {{ a{i} as b{i} }}", ""),
    "functions that name another one": ("const all = []", "function a{i}() {{ return {i} }}\nfunction f{i}() {{ return a{i} }}", ""),
    "a list that a body fills": (ROW + "export function f() { const a = []", "  a.push(new A())", "  return a }"),
    "a list that callbacks fill": (ROW + "export function f(x) { const a = []", "  x.forEach(() => {{ a.push(new A()) }})", "  return a }"),
    "names of its own in a body": (
        ROW + "function f(x) { return x }\nexport function g() { let b = new A()",
        "  const a{i} = f({i})",
        "  return b }",
    ),
    "values that lead to the next": (
        ROW + "export function f() { const a0 = new A()",
        "  const b{i} = a{i}, a{i}b = b{i}",
        "  return a0b }",
    ),
    "returns": (ROW + "export function f(k) {", "  if (k === {i}) return new A()", "  return null }"),
    "functions beside values": (ROW, "export const a{i} = new A()\nexport function f{i}() {{ return 1 }}", ""),
    "functions that set one name": (ROW + "let a = new A()", "export function f{i}() {{ a = new A(); return a }}", ""),
    "classes that are values": (ROW, "export const C{i} = class extends A {{ go() {{ return super.go() }} }}\nnew C{i}().go()", ""),
    "classes that a function makes": (
        ROW + "function mix(X) { return class extends X { go() {} } }",
        "class C{i} extends mix(A) {{ go() {{}} }}\nnew C{i}().go()",
        "",
    ),
    "keys with objects": ("export const a = {", "  k{i}: {{ b: {i} }},", "}"),
    "addresses in a function": ("export function send(url) {", "  let u{i} = url\n  u{i} += '/a{i}'\n  fetch(u{i})", "}"),
    "callbacks": (
        "import { useCallback } from 'react'",
        "export function C{i}() {{ const save = useCallback(() => {i}, []); return save }}",
        "",
    ),
}


JS_LONG = {
    "installed object members called by top-level users": (
        "const api = {}",
        "api.f{i} = () => {i}; function use{i}() {{ return api.f{i}() }}; use{i}()",
        "",
    ),
    "prototype members calling through this": (
        "function Shop() {}",
        "Shop.prototype.m{i} = function () {{ return this.m0() }}",
        "",
    ),
    "one export installed repeatedly": ("", "exports.f = () => {i}", "function use() { return exports.f() }"),
    "uncalled functions that call a prototype member": (
        "function Box() {}; Box.prototype.open = () => 1;",
        "function use{i}() {{ const box = new Box(); return box.open() }}",
        "",
    ),
    "many callers of one installed member": (
        "const api = {}; api.f = () => 1;",
        "function use{i}() {{ return api.f() }}; use{i}()",
        "",
    ),
}


def _times_run(folder: Path, files: dict[str, str]) -> Counter[tuple[str, int]]:
    """How often each line of the pipeline runs while this code is built."""
    folder.mkdir()
    times: Counter[tuple[str, int]] = Counter()

    def line(frame: FrameType, event: str, _: object) -> Any:
        times[frame.f_code.co_filename[len(OURS) + 1 :], frame.f_lineno] += event == "line"
        return line

    before = sys.gettrace()
    sys.settrace(lambda frame, event, _: line if frame.f_code.co_filename.startswith(OURS) else None)
    try:
        build_graph(folder, files)
    finally:
        sys.settrace(before)
    return times


@pytest.mark.parametrize("kind", {**LONG, **JS_LONG})
def test_no_line_runs_four_times_as_often_for_twice_the_code(tmp_path: Path, kind: str) -> None:
    first, each, last = (LONG | JS_LONG)[kind]
    filename = "a.js" if kind in JS_LONG else "a.tsx"
    short, long = (
        _times_run(tmp_path / str(n), {filename: "\n".join([first, *(each.format(i=i) for i in range(n)), last, ""])})
        for n in (LENGTH, 2 * LENGTH)
    )
    assert {at: (short[at], times) for at, times in long.items() if short[at] > LENGTH and times > 2.6 * short[at]} == {}


def test_imported_object_writes_are_looked_up_by_member(tmp_path: Path) -> None:
    def times(count: int) -> Counter[tuple[str, int]]:
        lib = ["const api = {};"]
        use = ["const api = require('./lib');"]
        for i in range(count):
            lib.append(f"class K{i} {{ static make() {{}} }} api.k{i} = K{i};")
            use.append(f"function use{i}() {{ api.k{i}.make(); }}")
        lib.append("module.exports = api;")
        return _times_run(tmp_path / str(count), {"lib.js": "\n".join(lib), "use.js": "\n".join(use)})

    short, long = times(LENGTH), times(2 * LENGTH)
    assert {
        at: (short[at], count)
        for at, count in long.items()
        if at[0].endswith("ts_changed.py") and short[at] > LENGTH and count > 2.6 * short[at]
    } == {}


def test_commonjs_object_exports_are_indexed_once(tmp_path: Path) -> None:
    def times(count: int) -> Counter[tuple[str, int]]:
        names = ", ".join(f"f{i}" for i in range(count))
        definitions = "\n".join(f"function f{i}() {{ return {i}; }}" for i in range(count))
        calls = "\n".join(f"function use{i}() {{ return f{i}(); }}" for i in range(count))
        return _times_run(
            tmp_path / str(count),
            {
                "lib.js": f"{definitions}\nmodule.exports = {{ {names} }};",
                "use.js": f"const {{ {names} }} = require('./lib');\n{calls}",
            },
        )

    short, long = times(LENGTH), times(2 * LENGTH)
    assert {at: (short[at], count) for at, count in long.items() if short[at] > LENGTH and count > 2.6 * short[at]} == {}


NAMES = "\n".join(f"  a{i}," for i in range(1000))


SEARCHED = {
    kind: "\n".join([first, *(each.format(i=i) for i in range(1000)), last]) for kind, (first, each, last) in (LONG | JS_LONG).items()
} | {
    "an export of many": f"export {{\n{NAMES}\n}}",
    "an export of many from a file": f"export {{\n{NAMES}\n}} from './b'",
    "an import of many": f"import {{\n{NAMES}\n}} from './b'",
}


@pytest.mark.parametrize("kind", SEARCHED)
def test_a_search_keeps_no_match_open_for_each_line(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pattern whose end is told by what stands behind a long list, ``export { a, b, ... } from``, keeps one match open for each of its names,
    and goes through all of them at each step."""
    root = Parser(TSX_LANGUAGE).parse(SEARCHED[kind].encode()).root_node
    queries = {
        f"ts_parser._file_query(member_writes={writes}, typed={typed})": ts_parser._file_query(TSX_LANGUAGE, writes, typed)
        for writes, typed in ((False, False), (True, False), (True, True))
    }
    queries.update(
        {
            "ts_shown._query": ts_shown._query(TSX_LANGUAGE),
            "combined TS": ts_parser._combined_query(TSX_LANGUAGE, True),
            "combined JS": ts_parser._combined_query(TSX_LANGUAGE, False),
            "comparison TS": ts_parser._combined_query(TSX_LANGUAGE, True, False),
            "comparison JS": ts_parser._combined_query(TSX_LANGUAGE, False, False),
            "ts_fields._query": ts_fields._query(TSX_LANGUAGE),
            "ts_recover._marked_query": ts_recover._marked_query(TSX_LANGUAGE),
            "ts_recover._first_names_query": ts_recover._first_names_query(TSX_LANGUAGE),
        }
    )
    for name, query in queries.items():
        cursor = QueryCursor(query, match_limit=200)
        monkeypatch.setattr(syntax_search, "QueryCursor", lambda _, cursor=cursor: cursor)
        captures(query, root)
        assert not cursor.did_exceed_match_limit, name


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("const a: Row[] = [{ id: 1, run: (x) => x.go() }]", ["A.go"]),
        ("const a: Row[] = [...old, { id: 1, run: (x) => x.go() }]", ["A.go"]),  # each element of a list has its type, wherever it stands
        ("const a: [(x: A) => void, (x: B) => void] = [(x) => x.go(), /* 2 */ (x) => x.go()]", ["A.go", "B.go"]),
        ("const a: [(x: A) => void, (x: B) => void] = [, (x) => x.go()]", ["B.go"]),
        ("const a: [(x: A) => void, (x: B) => void] = [...old, (x) => x.go()]", []),  # which place that is, nobody knows
    ],
)
def test_the_type_of_an_element_by_its_place(tmp_path: Path, code: str, called: list[str]) -> None:
    graph = build_graph(tmp_path, {"a.ts": f"{ROW}export function f(old) {{ {code}; return a }}\n"})
    assert sorted(e.target_id.split(":")[1] for e in graph.iter_edges() if e.type == EdgeType.CALLS) == called
