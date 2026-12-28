"""Every kind of TypeScript and JavaScript inside every other one: the build ends, and each call has its caller.

Three times a build ended in an error on ordinary code, each time in a combination that nobody had thought of: blank lines before a letter like ``é``, a
class that is asked for by its own code, a ``new`` between two calls. So the combinations are made here, from small pieces, and the grammar says
whether a piece is missing."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from functools import cache
from pathlib import Path

import pytest
from tree_sitter import Node, Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.graph_fixture import build_graph
from pipeline.ts_parser import TS_LANGUAGE, TSX_LANGUAGE

# In a piece ``□`` is any expression, ``■`` any statement and ``#`` the number of the line, so that no name is declared twice.
EXPRESSIONS = """
f(□) | f("é", □) | f(...□) | □() | □?.() | □.a | □?.a | □[0] | b[□] | new A(□) | new (□)() | import(□) | t`a${□}` | `a\\n${□}` | (□) | (b, □)
(x) => □ | (x = □) => x | async (x) => { await □ } | function () { return □ } | function* () { yield □ } | function* () { yield* □ }
class { a = □ } | class { static a = □ } | class { static { f(□) } } | class { get a() { return □ } } | class { [□]() {} } | class { [□] = 1 }
class extends f(□) {} | class extends A { constructor() { super(□) } } | class { #a = □; b() { return this.#a } }
({ a: □ }) | ({ a() { return □ } }) | ({ ...□ }) | ({ [□]: 1 }) | ({ [□]() {} }) | [□] | [, ...□] | ({ a = □ } = b) | [c = □] = b | ({ a: c = □ } = b)
b ? □ : c | □ ? b : c | b || □ | □ + 1 | !□ | typeof □ | c = □ | c.d = □ | c += □ | b[c++] = □
"""
TYPED_EXPRESSIONS = """
□ as any | □ satisfies any | □! | f<string>(□) | f<string>, □ | class { @d(□) a = 1 } | class { @d(□) m() {} } | class { m(@d(□) x: any) {} }
class { declare a: string; protected override readonly b: any = □ }
"""
CASTS = "<any>□"
TAGS = """<a b={□} /> | <A>{□}</A> | <A {...□}></A> | <><b.c d="1">e &amp; f {□}</b.c></> | <a:b c:d={□} />"""
STATEMENTS = """
□; | const a# = □; | let a# = 1, b# = □; | var a# = □; | const { a#, c: { d# = □ }, ...e# } = b; | const [a#, , b# = □] = b; | throw □; | c.a# = □;
if (□) { b } else { c } | if (b) c(□); else d(□); | switch (□) { case 1: break; default: b } | switch (b) { case □: c }
for (const a of □) { b } | for (const a in □) b; | for (let i = □; i; i++) { continue } | for (;□;) {} | while (□) {} | do { b } while (□);
try { f(□) } catch (e) { b } finally { c } | try { b } catch { f(□) } | here: for (;;) { f(□); break here } | with (□) { b } | debugger; f(□);
function g#() { return □ } | function g#(a = □) {} | function* g#() { yield □ } | async function g#({ a = □, ...b }) { for await (const c of b) {} }
class C# { a = □ } | class C# extends f(□) {} | class C# { static async *a(b = □) {} set c(d) { f(□) } }
"""
TYPED_STATEMENTS = """
enum E# { a = f(□), b } | namespace N# { export const a = □ } | module M# { f(□) } | @d(□) class D# {} | const a#: any = □;
abstract class C# { protected abstract a(): void; private readonly b = □ } | function g#(this: any, a?: any, b: any = □): any { return b }
"""
EXPORTS = """
export const a# = □; | export function g#() { return □ } | export class C# { a = □ } | export default □; | exports.a# = □; | module.exports.b# = □;
"""
TYPED_EXPORTS = "export = □; | @d(□) export class C# {} | export enum E# { a = f(□) } | export abstract class C# { a = □ } | export namespace N# { f(□) }"
BLOCKS = """
{ ■ } | if (b) { ■ } else { ■ } | if (b) ■ | for (const a of b) { ■ } | while (b) ■ | do { ■ } while (b); | switch (b) { case 1: ■ default: ■ } | here: ■
try { ■ } catch (e) { ■ } finally { ■ } | function g#() { ■ } | const a# = () => { ■ }; | class C# { static { ■ } a() { ■ } } | f(async function () { ■ });
"""
TYPED_BLOCKS = "namespace N# { ■ } | declare module 'm#' { ■ }"
#: Values that are made from themselves, each with the name that stands for it: a search for what they are comes back to where it was.
ROUND = [
    ("let a# = □;", "a#"),
    ("let a# = 1; a# = □;", "a#"),
    ("const a# = () => □;", "a#()"),
    ("const { a: a# } = □;", "a#"),
    ("function g#() { return □ }", "g#()"),
    ("function g#(a = □) { return a }", "a"),
    ("function g#(a) { while (a) { a = □ } return a }", "a"),
    ("function g#() { const a = () => □; return a() }", "a()"),
    ("function g#(a) { for (const c of □) { a = c } return a }", "a"),
    ("class C# { a = □; b() { return this.a } }", "this.a"),
    ("class C# { a() { return □ } }", "this.a()"),
    ("class C# { get a() { return □ } set a(b) { this.a = □ } }", "this.a"),
    ("class C# { static a = □ }", "C#.a"),
    ("class C# extends □ {}", "C#"),
    ("function g#(b) { class C# { constructor(a) { while (a instanceof C#) { a = □ } this.a = a } } return new C#(b) }", "a"),
    ("const g# = (b) => class C# { constructor(a) { this.a = □ } c() { return new C#(this.a) } };", "a"),
]
#: What the pieces name, so that their values are known: a function that gives what it gets, a class that keeps it.
DECLARED = """const é = f("é")
function f(...x) { return x[0] }
function z(run) { return run() }
class A { a; constructor(x) { this.a = x } b() { return this.a } }
let b = f(A), c = new A(b);
"""
#: What holds no expression: what a file begins with, imports and types.
BEGINS = "#!/usr/bin/env node\n<!-- an old comment\n"
TYPES = """/* a */ import a, { b as c, type D } from "a" with { type: "json" }
import * as e from "b"
export * as f from "c"
export { a as g, c }
import h = require("d")
import I = J.K.L
"use strict"; ;
let m = /a+/g, n = import.meta, o = new.target, p = [true, false, null, undefined, 1n, 'a\\n'], q = { a, m }, r = void 0
declare const s: unique symbol
declare global { interface T {} }
interface U<in out V extends object = {}> extends W<V>, X.Y { (a: V): V; new (a?: V): V; readonly [key: string]: any; get?(): this; b?: keyof V }
class Z<const V> extends A<V> implements U<V>, W<V> { accessor a?: V; constructor(private b: V, public override c?: V) { super() } d<V>(): V; d() {} }
abstract class A1 { abstract get a(): string }
type B1 = { readonly [K in keyof C1 as `a${K}`]-?: C1[K] } | { +readonly [K in D1]+?: K } | { [K in D1]?: K }
type E1 = F1 extends (infer G)[] ? readonly G[] : [a: string, b?: number, ...rest: H1[]] | [I1?, ...J1[]]
type K1 = typeof import("e") & typeof a.b["c"] | typeof a<string> | -1 | "a" | (() => void) | (abstract new () => L1) | M1["a"]["b"]
type N1 = `a${string}b` | asserts | * | ?string
function o1(a: unknown): a is string
function p1(a: unknown): asserts a is string
function q1(a: any): asserts a { return }
"""
LANGUAGES = {"ts": TS_LANGUAGE, "tsx": TSX_LANGUAGE, "js": TSX_LANGUAGE}
#: ``load`` is called by a function that a call gets, so by what is around that call, wherever it stands.
INNERMOST = "z((x) => load(x))"


def _pieces(*texts: str) -> list[str]:
    return [piece.strip() for text in texts for line in text.strip().splitlines() for piece in line.split(" | ")]


def _numbered(code: str, number: int) -> str:
    return code.replace("#", str(number)).replace(f"{number}a = ", "#a = ").replace(f".{number}a", ".#a")


@cache
def _is_code(ending: str, code: str) -> bool:
    return not Parser(LANGUAGES[ending]).parse(_numbered(code, 1).encode()).root_node.has_error


def _put(ending: str, outer: str, inner: str) -> str:
    """One piece in another one, in parentheses where the grammar asks for them."""
    hole = "■" if "■" in outer else "□"
    code = outer.replace(hole, inner)
    if hole == "□" and not _is_code(ending, code):
        code = outer.replace(hole, f"({inner})")
    assert _is_code(ending, code), code
    return code


def _values(ending: str) -> list[str]:
    return _pieces(EXPRESSIONS, *([TYPED_EXPRESSIONS] if ending != "js" else []), CASTS if ending == "ts" else TAGS)


def _combinations(ending: str) -> list[list[str]]:
    """The lines of each file: each piece around each other one, and that around the call. What a file exports stands in no block."""
    typed, values = ending != "js", _values(ending)
    statements = _pieces(STATEMENTS, *([TYPED_STATEMENTS] if typed else []))
    exports = _pieces(EXPORTS, *([TYPED_EXPORTS] if typed else []))
    called = [_put(ending, value, INNERMOST) for value in values]
    files = [[_put(ending, outer, inner) for inner in called] for outer in (*(f"{value};" for value in values), *statements, *exports)]
    inside = [_put(ending, statement, INNERMOST) for statement in statements]
    files += [[_put(ending, block, inner) for inner in inside] for block in _pieces(BLOCKS, *([TYPED_BLOCKS] if typed else []))]
    return [[_numbered(line, number) for number, line in enumerate(lines)] for lines in files]


def _in_rounds(ending: str) -> list[list[str]]:
    """The lines of each file: a value that is made from itself through each piece."""
    files = [[_put(ending, around, _put(ending, value, name)) for value in _values(ending)] for around, name in ROUND]
    return [[_numbered(line, number) for number, line in enumerate(lines)] for lines in files]


def _built(folder: Path, ending: str, files: Iterable[list[str]]) -> KnowledgeGraph:
    folder.mkdir()
    code = {f"kind{i}.{ending}": "\n".join(["import { load } from './load'", *lines, DECLARED]) for i, lines in enumerate(files)}
    return build_graph(folder, {"load.ts": "export function load(x: any) { return x }\n", **code})


def _what_ends_it(folder: Path, ending: str, lines: list[str]) -> str:
    """The line that ends the build, found by halves."""
    step = 0
    while len(lines) > 1:
        half, step = lines[: len(lines) // 2], step + 1
        try:
            _built(folder / str(step), ending, [half])
            lines = lines[len(half) :]
        except Exception:  # noqa: BLE001 - whichever it is, the line is what is asked for
            lines = half
    return lines[0]


def _graph_of(folder: Path, ending: str, files: list[list[str]]) -> KnowledgeGraph:
    try:
        return _built(folder / "all", ending, files)
    except Exception as error:
        raise AssertionError(f"ends the build: {_what_ends_it(folder, ending, [line for lines in files for line in lines])}") from error


def _without_a_caller(graph: KnowledgeGraph, ending: str, files: list[list[str]]) -> list[str]:
    """The lines with a call of ``load`` that belongs to nobody. Each call counts by its line and column, and none stands anywhere else."""
    called: dict[str, set[tuple[int, int]]] = defaultdict(set)
    for edge in graph.iter_edges():
        if edge.type == EdgeType.CALLS and edge.target_id == "load.ts:load:Function":
            called[edge.source_id.split(":")[0]].update((line, column) for line, column in places_of(edge.metadata))
    without = []
    for i, lines in enumerate(files):
        written = {(number, call.start()): line for number, line in enumerate(lines, 2) for call in re.finditer(r"load\(", line)}
        found = called[f"kind{i}.{ending}"]
        without += [line for place, line in written.items() if place not in found] + [
            f"no call at {place}" for place in found - written.keys()
        ]
    return without


@pytest.mark.parametrize("ending", LANGUAGES)
def test_a_value_that_is_made_from_itself_through_every_kind_of_code(tmp_path: Path, ending: str) -> None:
    _graph_of(tmp_path, ending, _in_rounds(ending))


@pytest.mark.parametrize("ending", LANGUAGES)
def test_every_kind_of_code_in_every_other(tmp_path: Path, ending: str) -> None:
    files = _combinations(ending)
    graph = _graph_of(tmp_path, ending, files)
    assert _without_a_caller(graph, ending, files) == []


def _told(folder: Path, ending: str, code: str, first: str):
    down = first.count("\n")
    folder.mkdir()
    graph = build_graph(folder, {f"kind.{ending}": first + code, "load.ts": "export function load(x: any) { return x }\n"})
    here = [n for n in graph.iter_nodes() if n.file_path == f"kind.{ending}" and n.kind != NodeKind.FILE]
    links = [(e, (e.metadata or {}).get("call_line")) for e in graph.iter_edges() if e.source_id.startswith("kind.")]
    return {n.id: (n.kind, n.name, n.source, (n.start_line or 0) - down) for n in here}, Counter(
        (e.source_id, e.target_id, e.type, line and line - down) for e, line in links
    )


@pytest.fixture(scope="module")
def plain(tmp_path_factory: pytest.TempPathFactory):
    """One independent build of the unprefixed file for each language."""

    @cache
    def build(ending: str):
        lines = [
            _numbered(line, i) for i, line in enumerate(lines[number % len(lines)] for number, lines in enumerate(_combinations(ending)))
        ]
        code = "\n".join(["import { load } from './load'", *([TYPES] if ending != "js" else []), *lines, DECLARED])
        return code, _told(tmp_path_factory.mktemp("plain") / ending, ending, code, "")

    return build


@pytest.mark.parametrize("ending", LANGUAGES)
@pytest.mark.parametrize("begins", ["\n\n", "\r\n", "\ufeff", "// a\n", "/* a\n b */\n", "#!/usr/bin/env node\n", "'use client'\n\n"])
def test_a_file_begins_as_it_likes(tmp_path: Path, plain, ending: str, begins: str) -> None:
    """Each symbol keeps its text and each link its ends, only further down: a text that is taken from the first word on has other lines."""
    code, (symbols, links) = plain(ending)
    assert _told(tmp_path / "begun", ending, code, begins) == (symbols.copy(), links.copy())


def test_the_pieces_have_every_kind_of_the_grammar(tmp_path: Path) -> None:
    """A new version of the grammar with a new kind of code asks for a piece here."""
    seen: set[str] = set()

    def look(node: Node) -> None:
        seen.add(node.type)
        for child in node.children:
            look(child)

    for ending, language in (("ts", TS_LANGUAGE), ("tsx", TSX_LANGUAGE)):
        for code in (BEGINS + TYPES, *(line for lines in _combinations(ending) for line in lines[:1])):
            look(Parser(language).parse(code.encode()).root_node)
    named = {
        kind
        for language in (TS_LANGUAGE, TSX_LANGUAGE)
        for i in range(language.node_kind_count)
        if language.node_kind_is_named(i) and language.node_kind_is_visible(i) and (kind := language.node_kind_for_id(i))
    }
    assert named - seen == set()
    build_graph(tmp_path, {"types.ts": BEGINS + TYPES})
