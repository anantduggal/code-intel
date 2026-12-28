"""``c instanceof Box`` says what ``c`` is where the code runs only if that is so."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from tree_sitter import Parser

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.ts_checks import Use, path_of
from pipeline.ts_parser import TSX_LANGUAGE

BOX = """export class Box { open() { return 1 } next(): Child { return null } }
export class Jar extends Box { open() { return 2 } }
export class Cup { open() { return 3 } }
export type Child = string | null | Box | Child[]
export type Held = { box: unknown; cup: unknown }
"""
HEAD = 'import { Box, Cup, Jar, type Child, type Held } from "./box"\nimport { Far } from "far"\n'


def _opened(tmp_path: Path, function: str) -> dict[str, bool]:
    """Class -> whether it is certain that ``f`` calls the class's ``open``."""
    graph = build_graph(tmp_path, {"box.ts": BOX, "use.ts": HEAD + function})
    return {
        e.target_id.split(":")[1].split(".")[0]: e.confidence >= 0.7
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id.startswith("use.ts:") and e.target_id.endswith(".open:Method")
    }


@pytest.mark.parametrize(
    "body",
    [
        "function f(c: unknown) { if (c instanceof Box) { return c.open() } }",
        "function f(c: unknown) { if (typeof c === 'string') { return c } else if (c instanceof Box) { return c.open() } }",
        "function f(all: unknown[]) { for (let i = 0; i < all.length; i++) { const c = all[i]; if (c instanceof Box) { c.open() } } }",
        "function f(tag: any) { const c = tag.call(null); if (c instanceof Promise) { return } else if (c instanceof Box) { c.open() } }",
        "function f(c: unknown) { if (!(c instanceof Box)) { return } return c.open() }",
        "function f(c: unknown) { if (!(c instanceof Box)) throw new Error('no'); c.open() }",
        "function f(all: unknown[]) { for (const c of all) { if (!(c instanceof Box)) continue; c.open() } }",
        "function f(c: unknown, no: boolean) { if (no || !(c instanceof Box)) return; c.open() }",
        "function f(c: unknown) { if (!(c instanceof Box)) { return 1 } else { return c.open() } }",
        "function f(c: unknown) { return c instanceof Box ? c.open() : 0 }",
        "function f(c: unknown) { return c instanceof Box && c.open() }",
        "function f(c: unknown) { return !(c instanceof Box) || c.open() }",
        "function f(c: unknown, ok: boolean) { if (ok && c instanceof Box) { c.open() } }",
        "function f(c: unknown) { if (c instanceof Box) { [1].forEach(() => c.open()) } }",
        "function f(e: Held) { if (e.box instanceof Box) { e.box.open() } }",
        "class A { x: unknown; f() { if (this.x instanceof Box) { this.x.open() } } }",
        "class A { x: unknown; f() { if (!(this.x instanceof Box)) return; this.x!.open() } }",
        "function f(c: unknown) { const isBox = c instanceof Box; if (isBox) c.open() }",
        "function f(c: unknown) { switch (true) { case c instanceof Box: return c.open() } }",
        "function f(c: unknown) { while (c instanceof Box) { c = c.next(); break } if (c instanceof Box) c.open() }",
        "function f(c: unknown) { while (!(c instanceof Box)) { c = step() } c.open() }\nfunction step(): unknown { return 1 }",
        "function f(c: unknown) { if (c instanceof Box) { c = c.open() as any } }",
        "function f(c: Box | Cup) { if (c instanceof Cup) { return } c.open() }",
        "function f(c: Box | Cup) { if (c instanceof Cup) { return 1 } else { return c.open() } }",
        "function f(yes: boolean) { const c = yes ? new Box() : new Cup(); if (c instanceof Cup) { return } c.open() }",
        "function f(yes: boolean) { const c = yes ? new Box() : new Cup(); if (c instanceof Cup) { return 1 } else { return c.open() } }",
    ],
)
def test_what_is_checked_has_that_class_where_the_check_holds(tmp_path: Path, body: str) -> None:
    assert _opened(tmp_path, body) == {"Box": True}


def test_a_class_that_says_more_than_the_check_stays(tmp_path: Path) -> None:
    assert _opened(tmp_path, "function f(c: Jar) { if (c instanceof Box) { c.open() } }") == {"Jar": True}


@pytest.mark.parametrize(
    ("written", "opened"),
    [
        ("unknown | Jar", {"Box": True}),  # to TypeScript this is ``unknown``, and the check proves a Box, not a Jar
        ("Jar | any", {"Box": True}),
        ("Anything", {"Box": True}),
        ("Jar | ReturnType<typeof far>", {"Box": False, "Jar": False}),  # nobody can read it here: it may be another Box
        ("Jar | string", {"Jar": True}),  # a text, a list, a function, a type of the language or of a package is no Box
        ("Jar | 'none' | 1", {"Jar": True}),
        ("Jar | string[] | Array<string> | [number]", {"Jar": True}),
        ("Jar | (() => void)", {"Jar": True}),
        ("Jar | Date | Far", {"Jar": True}),
        ("Jar | null | undefined", {"Jar": True}),
        ("Jar | object | Made", {"Jar": True}),  # of these TypeScript leaves what is built on Box
        ("Jar | { open(): number }", {"Jar": True}),
        ("Jar | Cup", {"Jar": True}),
    ],
)
def test_a_part_of_a_union_that_is_not_known_can_be_what_is_checked(tmp_path: Path, written: str, opened: dict[str, bool]) -> None:
    types = "type Anything = unknown | Jar\ntype Made = { [K in 'open']: () => number }\n"
    assert _opened(tmp_path, f"{types}function f(c: {written}) {{ if (c instanceof Box) {{ c.open() }} }}") == opened


@pytest.mark.parametrize(
    "body",
    [
        "function f(c: Cup) { if (c instanceof Box) { c } c.open() }",  # behind the block the old type holds
        "function f(c: Cup) { if (!(c instanceof Box)) { c } c.open() }",  # nothing leaves
        "function f(c: Cup) { if (c instanceof Box || true) { c.open() } }",
        "function f(c: Cup, d: Cup) { if (c instanceof Box) { d.open() } }",
        "function f(c: Cup) { if (c instanceof Box) { ((c: Cup) => c.open())(new Cup()) } }",  # another ``c``
        "function f(c: Cup) { if (c instanceof Far) { c.open() } }",  # a class that is not in the project
        "function f(c: any) { if (c instanceof Box) { c = new Cup(); c.open() } }",
    ],
)
def test_elsewhere_it_says_nothing(tmp_path: Path, body: str) -> None:
    assert "Box" not in _opened(tmp_path, body)


@pytest.mark.parametrize(
    "body",
    [
        "function f(c: unknown) { if (c instanceof Box) { c = other(); c.open() } }",
        "function f(c: unknown) { if (c instanceof Box) { for (;;) { c.open(); c = other() } } }",
        "function f(c: unknown) { if (c instanceof Box) { later(() => c.open()) } c = other() }",
        "function f(e: Held) { if (e.box instanceof Box) { e.box = other(); e.box.open() } }",
        "function f(e: Held) { if (e.box instanceof Box) { later(() => e.box.open()) } }",
        "function f(e: Held) { if (e.box instanceof Box) { e = other() as any; e.box.open() } }",
        "function f(c: unknown) { switch (true) { case other() === 1: other(); case c instanceof Box: return c.open() } }",
    ],
)
def test_a_new_value_ends_it(tmp_path: Path, body: str) -> None:
    assert _opened(tmp_path, body + "\nfunction other(): any { return 1 }\nfunction later(run: () => void) {}") == {}


CHANGED = [
    # the branch that goes on gives it anew
    ("function f(e: any) { if (e instanceof Box) { e = new Cup() } else { throw e } e.open() }", {"Cup": True}),
    ("function f(e: any) { if (e instanceof Box) { if (yes()) e = new Cup() } else { return } e.open() }", {"Cup": False}),
    ("function f(e: any) { if (!(e instanceof Box)) { return } else { e = new Cup() } e.open() }", {"Cup": True}),
    ("function f(e: any) { if (!(e instanceof Box)) { e = new Cup(); return } e.open() }", {"Box": True}),  # this one leaves
    ("function f(e: any) { if (e instanceof Box) { yes() } else { throw e } e.open() }", {"Box": True}),
    # a function that runs later, and another one that gives it anew
    ("let c: any\nfunction set() { c = new Cup() }\nif (c instanceof Box) later(() => c.open())", {"Cup": True}),  # all it was ever given
    ("function f(c: any) { const set = () => { c = new Cup() }; if (c instanceof Box) later(() => c.open()) }", {"Cup": False}),
    ("function f(c: any) { while (yes()) { c = get(); if (c instanceof Box) later(() => c.open()) } }", {}),
    ("function f(c: any) { c = get(); if (c instanceof Box) later(() => c.open()) }", {"Box": True}),  # the last one stands before it
    ("function f(c: any) { if (c instanceof Box) later(() => c.open()) }", {"Box": True}),
    # what a constant has kept of it says nothing of a later value
    ("function f(c: any) { const isBox = c instanceof Box; while (yes()) { if (isBox) c.open(); c = get() } }", {}),
    ("function f(c: any) { const isBox = c instanceof Box; if (isBox) { c.open() } c = get() }", {}),
    ("function f(c: any) { const isBox = c instanceof Box; while (yes()) { if (isBox) c.open() } }", {"Box": True}),
    ("function f(c: any) { const isBox = c instanceof Box; { const c = new Cup(); if (isBox) c.open() } }", {"Cup": True}),  # another ``c``
    ("function f(c: any) { const isBox = c instanceof Box; return (c: Cup) => { if (isBox) c.open() } }", {"Cup": True}),
]


# Of a union TypeScript leaves what is built on Box, and a type that nobody can read here may be such a one.
WRITTEN = [
    ("function f(c: Jar | string) { if (c instanceof Box) c.open() }", {"Jar": True}),
    ("function f(c: Jar | Cup) { if (c instanceof Box) c.open() }", {"Jar": True}),
    ("function f(c: Far) { if (c instanceof Box) c.open() }", {"Box": False}),
    ("function f(c: Child) { if (c instanceof Box) c.open() }", {"Box": True}),
    ("function f() { let c: Jar | string = get(); if (c instanceof Box) c.open() }", {"Jar": True}),
    ("let c: Jar | Cup\nif (c instanceof Box) c.open()", {"Jar": True}),
    ("class A { c: Jar | Cup; f() { if (this.c instanceof Box) this.c.open() } }", {"Jar": True}),
    ("function f(c: any) { if (c instanceof Box) c.open() }", {"Box": True}),  # these say nothing
    ("function f(c: unknown) { if (c instanceof Box) c.open() }", {"Box": True}),
    ("function f(c) { if (c instanceof Box) c.open() }", {"Box": True}),
    ("try { get() } catch (c) { if (c instanceof Box) c.open() }", {"Box": True}),
]


@pytest.mark.parametrize(("body", "opened"), WRITTEN)
def test_a_written_type_that_nobody_reads_may_say_more(tmp_path: Path, body: str, opened: dict[str, bool]) -> None:
    assert _opened(tmp_path, body + "\nfunction get(): any { return 1 }") == opened


@pytest.mark.parametrize(("body", "opened"), CHANGED)
def test_what_is_checked_can_be_given_anew(tmp_path: Path, body: str, opened: dict[str, bool]) -> None:
    more = "\nfunction get(): any { return 1 }\nfunction yes(): boolean { return true }\nfunction later(run: () => void) {}"
    assert _opened(tmp_path, body + more) == opened


def test_what_stands_around_a_use_is_looked_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not once for each check: a hundred checks inside one another took their cube in steps."""
    looks, made = [0], Use.__init__

    def counted(self: Use, node: object, written: object, changes: object, binds: Callable[[object], bool]) -> None:
        def look(around: object) -> bool:
            looks[0] += 1
            return binds(around)

        made(self, node, written, changes, look)  # type: ignore[arg-type]

    monkeypatch.setattr(Use, "__init__", counted)
    deep = 40
    body = "if (c instanceof Box) { c.open(); " * deep + "}" * deep
    assert _opened(tmp_path, f"function f(c: any) {{ {body} }}") == {"Box": True}
    uses = 2 * deep  # each ``c`` before ``instanceof`` and before ``.open``
    assert looks[0] <= 4 * uses * (2 * deep + 6)  # the blocks and the ``if`` around each, for the few times that its type is asked


ERRORS = """export class HttpError extends Error { status = 1; open() { return 1 } }
export class NotFound extends HttpError { path = ''; open() { return 2 } }
export class Emitter { on() {} }
export class Box extends Emitter { size = 1; open() { return 3 } }
export class Jar extends Box { lid = 1; open() { return 4 } }
export interface Openable { open(): number }
export class Door implements Openable { knob = 1; open() { return 5 } }
export class Gate extends Door { bars = 1; open() { return 6 } }
export class Stack extends Array<number> { open() { return 7 } }
export class Pile extends Stack { open() { return 8 } }
"""


@pytest.mark.parametrize(
    ("written", "cls", "opened"),
    [
        ("NotFound | Error", "HttpError", {"HttpError": False, "NotFound": False}),  # an Error may be any HttpError
        ("NotFound | Error | null", "HttpError", {"HttpError": False, "NotFound": False}),
        ("Jar | Emitter", "Box", {"Box": False, "Jar": False}),
        ("Pile | number[]", "Stack", {"Pile": False, "Stack": False}),
        ("NotFound | string", "HttpError", {"NotFound": True}),
        ("NotFound | HttpError", "HttpError", {"HttpError": False, "NotFound": False}),
        ("HttpError | Error", "HttpError", {"HttpError": True}),
        ("Gate | Openable", "Door", {"Gate": True}),  # an interface is no base to TypeScript
        ("Gate | Error", "Door", {"Gate": True}),
    ],
)
def test_a_base_of_the_checked_class_can_be_any_other_one(tmp_path: Path, written: str, cls: str, opened: dict[str, bool]) -> None:
    use = 'import { Box, Door, Emitter, Gate, HttpError, Jar, NotFound, Pile, Stack, type Openable } from "./errors"\n'
    graph = build_graph(tmp_path, {"errors.ts": ERRORS, "use.ts": f"{use}function f(e: {written}) {{ if (e instanceof {cls}) e.open() }}"})
    calls = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id.startswith("use.ts:")]
    assert {e.target_id.split(":")[1].split(".")[0]: e.confidence >= 0.7 for e in calls} == opened


@pytest.mark.parametrize(
    ("code", "path"),
    [
        ("this.item!.box", ("this", "item", "box")),
        ("(a.b).c", ("a", "b", "c")),
        ("a().b", None),
        ("a[b].c", None),
        ("x" + ".y" * 3000, ("x", *["y"] * 3000)),
    ],
    ids=["this", "brackets", "a call", "a key", "3,000 members"],
)
def test_the_path_of_a_value(code: str, path: tuple[str, ...] | None) -> None:
    statement = Parser(TSX_LANGUAGE).parse(code.encode()).root_node.named_children[0]
    assert path_of(statement.named_children[0]) == path
