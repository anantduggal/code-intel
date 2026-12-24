"""``c instanceof Box`` says what ``c`` is where the code runs only if that is so."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.ts_checks import Use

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
        "function f(yes: boolean) { const c = yes ? new Box() : new Cup(); if (c instanceof Cup) { return } c.open() }",
        "function f(yes: boolean) { const c = yes ? new Box() : new Cup(); if (c instanceof Cup) { return 1 } else { return c.open() } }",
    ],
)
def test_what_is_checked_has_that_class_where_the_check_holds(tmp_path: Path, body: str) -> None:
    assert _opened(tmp_path, body) == {"Box": True}


def test_a_class_that_says_more_than_the_check_stays(tmp_path: Path) -> None:
    assert _opened(tmp_path, "function f(c: Jar) { if (c instanceof Box) { c.open() } }") == {"Jar": True}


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


# A type that is written and that nobody reads here may be one that is built on Box: then its own ``open`` runs.
WRITTEN = [
    ("function f(c: Jar | string) { if (c instanceof Box) c.open() }", {"Box": False}),
    ("function f(c: Jar | Cup) { if (c instanceof Box) c.open() }", {"Box": False}),
    ("function f(c: Far) { if (c instanceof Box) c.open() }", {"Box": False}),
    ("function f(c: Child) { if (c instanceof Box) c.open() }", {"Box": False}),
    ("function f() { let c: Jar | string = get(); if (c instanceof Box) c.open() }", {"Box": False}),
    ("let c: Jar | Cup\nif (c instanceof Box) c.open()", {"Box": False}),
    ("class A { c: Jar | Cup; f() { if (this.c instanceof Box) this.c.open() } }", {"Box": False}),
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
