"""What a call returns can be called: ``compose(all)(context)``, ``const run = compose(all); run(context)``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.ts_calls import TsCallTracer

BOX = """export class Box { open() { return 1 } }
export class Jar { open() { return 2 } }
export type Take = (b: Box) => number
export interface Give { (last: Take): Box }
export interface Defined { <M>(...all: [...before: M, last: (b: Box) => number]): Box; (options: { a?: Jar }): (last: (j: Jar) => number) => Jar }
export const compose = (all: unknown[]): ((b: Box) => Promise<Box>) => { return async (b) => b }
export function wrap(n: number): Give { return ((f: Take) => new Box()) as Give }
export function made(n: number) { return () => new Box() }
export const twice = (n: number) => (m: number) => (k: number): Box => new Box()
export function named() { return inner; function inner(): Box { return new Box() } }
export function passed() { return made(1) }
export function later(n: number) { return async () => new Box() }
export async function not_yet() { return () => new Box() }
export interface Several { <M extends Take[]>(...all: [...before: M, last: (b: Box) => string]): Box; <M extends Take[]>(...all: M): Take }
export const several: Several = ((...all: any[]): any => all) as Several
export function each<M extends Take[]>(...all: M): void {}
export const define: Defined = ((...all: any[]): any => all) as Defined
export const cast = ((...all: any[]): any => all) as Defined
export const ready = made(1)
export let changed = made(1)
export function reset() { changed = other }
function other(): any { return 1 }
export class Factory { by(n: number): Take { return (b) => b.open() } maker() { return () => new Box() } }
"""
HEAD = 'import { Box, Factory, Jar, cast, changed, compose, define, later, made, named, not_yet, passed, ready, several, twice, wrap, each, type Take } from "./box"\n'


def _opened(tmp_path: Path, function: str) -> set[str]:
    """The classes whose ``open`` the code certainly calls."""
    graph = build_graph(tmp_path, {"box.ts": BOX, "use.ts": HEAD + function})
    return {
        e.target_id.split(":")[1].split(".")[0]
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id.startswith("use.ts:") and e.target_id.endswith(".open:Method") and e.confidence >= 0.7
    }


@pytest.mark.parametrize(
    "body",
    [
        "async function f() { const run = compose([]); const b = await run(new Box()); b.open() }",
        "async function f() { (await compose([])(new Box())).open() }",
        "function f() { made(1)().open() }",
        "function f() { const make = made(1); make().open() }",
        "function f() { ready().open() }",
        "const mine = made(1)\nfunction f() { mine().open() }",
        "function f() { twice(1)(2)(3).open() }",
        "function f() { named()().open() }",
        "function f() { passed()().open() }",
        "async function f() { (await later(1)()).open() }",
        "function f() { new Factory().maker()().open() }",
        "function f(run: () => Box) { run().open() }",
        "function f(run: Take) { run(new Box()); wrap(1)(run).open() }",
        "function f() { return wrap(1)((b) => b.open()) }",
        "function f() { const w = wrap(1); return w((b) => b.open()) }",
        "function f() { return define((b) => b.open()) }",
        "function f() { return define(1, 'two', (b) => b.open()) }",
        "function f() { define((b) => 1).open() }",
        "function f() { cast((b) => 1).open() }",
        "function f() { return define<{ a: 1 }>((b) => b.open()) }",
        "function f() { return each((b) => b.open()) }",  # ``...all: M`` with ``M extends Take[]``
        "function f(one: Take) { return several(one, one, (b) => b.open()) }",  # both overloads give it a Box
    ],
)
def test_what_a_call_returned_is_called_with_its_types(tmp_path: Path, body: str) -> None:
    assert _opened(tmp_path, body) == {"Box"}


@pytest.mark.parametrize("body", ["function f() { return define({})((j) => j.open()) }", "function f() { define({})((j) => 1).open() }"])
def test_the_overload_that_takes_the_arguments_says_what_is_returned(tmp_path: Path, body: str) -> None:
    assert _opened(tmp_path, body) == {"Jar"}


@pytest.mark.parametrize(
    "body",
    [
        "function f() { changed().open() }",  # another function may stand there
        "function f() { let make = made(1); make = () => new Jar() as any; make().open() }",
        "function f() { not_yet()().open() }",  # a promise is no function
        "function f() { later(1)().open() }",  # and has no ``open``
        "function f() { made(1).open() }",
    ],
)
def test_nothing_is_said_where_it_is_not_known(tmp_path: Path, body: str) -> None:
    assert _opened(tmp_path, body) == set()


TWO = """class A { a = 1; run() {} }
class B { b = 1; run() {} }
const toA = () => new A()
const toB = () => new B()
"""
SURE, BOTH = {"A": True}, {"A": False, "B": False}


@pytest.mark.parametrize(
    ("made", "call", "found"),
    [
        ("function mk(x: boolean) { if (x) return () => new A(); return () => new B() }", "mk(yes)()", BOTH),
        ("function mk(x: boolean) { return x ? () => new A() : () => new B() }", "mk(yes)()", BOTH),
        ("function mk(x: boolean) { if (x) return toA; return toB }", "mk(yes)()", BOTH),
        ("function mk(x: boolean) { return x ? toA : toB }", "mk(yes)()", BOTH),
        ("function mk(x: any) { return x || toA }", "mk(yes)()", {"A": False}),
        ("function mk(x: any) { return x && toA }", "mk(yes)()", SURE),
        ("function mk(x: boolean): (() => A) | (() => B) { return null as any }", "mk(yes)()", BOTH),
        ("type Fn = (() => A) | (() => B)\nfunction mk(x: boolean): Fn { return null as any }", "mk(yes)()", BOTH),
        ("function mk(x: boolean) { if (x) return () => new A(); return () => new A() }", "mk(yes)()", SURE),
        ("function mk(x: boolean, other: any) { if (x) return () => new A(); return other }", "mk(yes, yes)()", {"A": False}),
        ("function mk(x: string): () => A\nfunction mk(x: number): () => B\nfunction mk(x: any): any {}", "mk(n)()", BOTH),
        ("function mk(x: string): () => A\nfunction mk(x: number): () => B\nfunction mk(x: any): any {}", "mk('a')()", SURE),
        ("function mk(): { (): A; (x: number): B } { return null as any }", "mk()()", SURE),  # two overloads of one function
        ("function mk(): (() => A) & ((x: number) => B) { return null as any }", "mk()()", SURE),
        ("const mk = (x: boolean) => x ? toA : toB\nconst made = mk(true)", "made()", BOTH),
        ("function mk(x: boolean) { return x ? toA : toA }", "mk(yes)()", SURE),
        ("let mk = () => () => new A()\nfunction set() { mk = () => () => new B() }", "mk()()", BOTH),  # the maker is set again
        ("let mk = () => () => new A()\nfunction set() { mk = () => () => new B() }\nconst o = mk()", "o()", BOTH),
        ("let mk = () => () => new A()\nfunction set(given: any) { mk = given }", "mk()()", {"A": False}),
        ("let mk = () => () => new A()\nfunction set() { mk = () => () => new A() }", "mk()()", SURE),
    ],
)
def test_one_of_several_functions_is_no_overload(tmp_path: Path, made: str, call: str, found: dict[str, bool]) -> None:
    code = f"{TWO}{made}\nexport function f(yes: boolean, n: number) {{ {call}.run() }}\n"
    links = build_graph(tmp_path, {"a.ts": code}).iter_edges()
    calls = [e for e in links if e.type == EdgeType.CALLS and ".run:" in e.target_id]
    assert {e.target_id.split(":")[1].split(".")[0]: e.confidence >= 0.7 for e in calls} == found


def test_functions_that_give_one_another_are_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``const k0 = (x) => x ? (y) => k1(y) : (y) => k1(!y)``, and so on: each level gave twice as many as the one below."""
    seen, chosen = [0], TsCallTracer.chosen

    def counted(self: TsCallTracer, functions: list[Any], args: list[Any]) -> Any:
        seen[0] = max(seen[0], len(functions))
        assert seen[0] < 200, "the same functions are joined again"
        return chosen(self, functions, args)

    monkeypatch.setattr(TsCallTracer, "chosen", counted)
    deep = 20
    levels = "".join(f"const k{i} = (x: boolean) => x ? (y: boolean) => k{i + 1}(y) : (y: boolean) => k{i + 1}(!y)\n" for i in range(deep))
    code = f"{TWO}{levels}const k{deep} = (x: boolean) => () => new A()\nexport function f(yes: boolean) {{ k0{'(yes)' * (deep + 2)}().run() }}\n"
    build_graph(tmp_path, {"a.ts": code})
    assert seen[0] <= 4


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("function mk<T extends Base>(x: T) { return (): T => x }", {"Sub.go": 0.8}),
        ("function mk<T extends Base>(x: T) { return () => x }", {"Sub.go": 0.8}),
        ("function mk<T extends Base>(x: T) { const y: T = x; return () => y }", {"Sub.go": 0.8}),
        ("const mk = <T extends Base>(x: T) => () => x", {"Sub.go": 0.8}),
        ("function mk<T extends Base>(x: T) { return () => (Math.random() ? x : new Two()) }", {"Sub.go": 0.6, "Two.go": 0.6}),
        ("function mk<T>(x: T) { return () => [x][0] }", {"Sub.go": 0.8}),
        ("function mk(x: Base) { return () => x }", {"Base.go": 0.8}),
    ],
)
def test_what_a_call_makes_of_a_type_parameter_is_what_its_result_is(tmp_path: Path, code: str, called: dict[str, float]) -> None:
    """``make(new Sub())()`` gives a Sub and no Base, whether the maker writes what it returns or not."""
    classes = "class Base { go() {} }\nclass Sub extends Base { go() {} }\nclass Two extends Base { go() {} }\n"
    graph = build_graph(tmp_path, {"a.ts": f"{classes}{code}\nexport function use() {{ mk(new Sub())().go() }}\n"})
    links = [e for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.target_id.split(":")[1].endswith(".go")]
    assert {e.target_id.split(":")[1]: e.confidence for e in links} == called


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("function id<T extends Base>(x: T) { return x }\nexport function use() { id(new Sub()).go() }", {"Sub.go": 0.8}),
        ("function id<T extends Base>(x: T) { return x }\nexport function use(s: any) { id<Sub>(s).go() }", {"Sub.go": 0.8}),
        (
            "async function id<T extends Base>(x: T) { return x }\nexport async function use() { (await id(new Sub())).go() }",
            {"Sub.go": 0.8},
        ),
        (
            "class Box { hold<T extends Base>(x: T) { return x } }\nexport function use() { new Box().hold(new Sub()).go() }",
            {"Sub.go": 0.8},
        ),
        (
            "function mk<T extends Base>(x: T) { return () => x }\nexport function use() { const run = mk(new Sub()); run().go() }",
            {"Base.go": 0.6},
        ),
        ("export function use<T extends Base>(x: T) { const y: T = x; y.go() }", {"Base.go": 0.8}),  # inside, T is what it extends
        (
            "function f<T>(x: T) { return Math.random() ? x : f([x]) }\nexport function use() { f(new Sub()).go() }",
            {"Sub.go": 0.6},
        ),  # has no end
    ],
)
def test_a_result_that_nobody_wrote_with_a_type_parameter_in_it(tmp_path: Path, code: str, called: dict[str, float]) -> None:
    classes = "class Base { go() {} }\nclass Sub extends Base { go() {} }\n"
    links = [e for e in build_graph(tmp_path, {"a.ts": f"{classes}{code}\n"}).iter_edges() if e.type == EdgeType.CALLS]
    assert {e.target_id.split(":")[1]: e.confidence for e in links if e.target_id.split(":")[1].endswith(".go")} == called


@pytest.mark.parametrize(
    ("code", "call", "called"),
    [
        ("function run<T extends Base>(g: () => T) { return g() }", "run(() => new Sub())", {"Base.go": 0.6}),
        ("function run<T extends Base>(g: () => T): T { return g() }", "run(() => new Sub())", {"Base.go": 0.6}),
        ("function run<T extends Base>(g: () => T) { return g() }", "run<Sub>(any)", {"Sub.go": 0.8}),
        ("function run<T extends Base>(x: T, g: (x: T) => T) { return g(x) }", "run(new Sub(), (x) => x)", {"Sub.go": 0.6}),
        ("function run<T extends Base>(g: () => T) { return () => g() }", "run(() => new Sub())()", {"Base.go": 0.6}),
        (
            "async function run<T extends Base>(g: () => Promise<T>) { return await g() }",
            "(await run(async () => new Sub()))",
            {"Base.go": 0.6},
        ),
        ("function run<T extends Base>(g: () => T) { g().go() }", "run(() => new Sub())", {"Base.go": 0.8}),  # inside, T is what it extends
    ],
)
def test_a_callback_that_gives_a_type_parameter_is_read_with_what_the_call_says(
    tmp_path: Path, code: str, call: str, called: dict[str, float]
) -> None:
    """``g()`` in ``run`` gives a T. Who asks what ``run`` returns has said what T is, or that nobody knows more than what it extends."""
    classes = "class Base { go() {} }\nclass Sub extends Base { go() {} }\n"
    use = f"export async function use(any: any) {{ {call}{'' if '.go()' in code else '.go()'} }}"
    links = [e for e in build_graph(tmp_path, {"a.ts": f"{classes}{code}\n{use}\n"}).iter_edges() if e.type == EdgeType.CALLS]
    assert {e.target_id.split(":")[1]: e.confidence for e in links if e.target_id.split(":")[1].endswith(".go")} == called


@pytest.mark.parametrize(
    ("made", "call", "called"),
    [
        ("function mk<T extends Sub | Two>(e: T): typeof e { return e }", "mk(new Sub())", {"Sub.go": 0.8}),
        ("function mk<T extends Sub | Two>(e: T): typeof e & { x: 1 } { return e as any }", "mk(new Sub())", {"Sub.go": 0.8}),
        ("function mk<T extends Sub | Two>(e: T): T & { x: 1 } { return e as any }", "mk(new Sub())", {"Sub.go": 0.8}),
        ("const mk = <T extends Sub | Two>(e: T): typeof e & { get(): typeof e } => null as any", "mk(new Sub()).get()", {"Sub.go": 0.8}),
        ("function mk<T extends Sub | Two>(e: T): typeof e { return e }", "mk(any)", {"Sub.go": 0.6, "Two.go": 0.6}),
        ("const e = new Two()\nfunction mk(e: Sub): typeof e { return e }", "mk(any)", {"Sub.go": 0.8}),
        ("const e = new Two()\nfunction mk(x: Sub): typeof e { return e }", "mk(any)", {"Two.go": 0.8}),
        ("function mk(a: Sub, b: typeof a): typeof b { return b }", "mk(any, any)", {"Sub.go": 0.8}),
        ("function mk(a: typeof b, b: typeof a): typeof a { return a }", "mk(any, any)", {}),  # each needs the other
    ],
)
def test_a_result_that_is_written_as_the_type_of_a_parameter(tmp_path: Path, made: str, call: str, called: dict[str, float]) -> None:
    classes = "class Sub { s = 1; go() {} }\nclass Two { t = 1; go() {} }\n"
    code = f"{classes}{made}\nexport function use(any: any) {{ {call}.go() }}\n"
    links = [
        e for e in build_graph(tmp_path, {"a.ts": code}).iter_edges() if e.type == EdgeType.CALLS and e.source_id.endswith(":use:Function")
    ]
    assert {e.target_id.split(":")[1]: e.confidence for e in links if e.target_id.split(":")[1].endswith(".go")} == called


ACTION = """export interface Action { name: string; perform(x: number): void; keyTest?(e: any): boolean }
export class Copy implements Action { name = "copy"; perform(x: number) {} }
"""
MORE = "const register = <T extends Action>(action: T) => action as T & { keyTest?: unknown extends T['keyTest'] ? never : T['keyTest'] }"
WRITTEN = "{ name: 'copy', perform: (x) => {}, keyTest: (e) => !e }"


@pytest.mark.parametrize(
    ("register", "handed", "used"),
    [
        (MORE, WRITTEN, {"Action.perform": 0.8, "Action.keyTest": 0.6, "Action.name": 1.0}),
        (
            "const register = <T extends Action>(action: T) => action",
            WRITTEN,
            {"Action.perform": 0.8, "Action.keyTest": 0.8, "Action.name": 1.0},
        ),
        (
            "function register<T extends Action>(action: T): T { return action }",
            WRITTEN,
            {"Action.perform": 0.8, "Action.keyTest": 0.8, "Action.name": 1.0},
        ),
        (MORE, "a", {"Action.perform": 0.8, "Action.keyTest": 0.6, "Action.name": 1.0}),
        (
            MORE.replace("T extends Action", "T extends Action | Copy"),
            WRITTEN,
            {"Action.perform": 0.6, "Copy.perform": 0.6, "Action.keyTest": 0.6, "Action.name": 0.6, "Copy.name": 0.6},
        ),
        (MORE, "new Copy()", {"Copy.perform": 0.8, "Copy.name": 1.0}),
    ],
)
def test_an_object_that_a_call_gets_is_what_its_type_parameter_extends(
    tmp_path: Path, register: str, handed: str, used: dict[str, float]
) -> None:
    """``copy = register({ name: "copy", perform() {} })`` with ``T extends Action``: who asks for ``Action.name`` or ``perform`` is told of ``copy.name``."""
    code = f"{ACTION}{register}\nexport function use(a: Action) {{ const copy = register({handed}); copy.perform(1); copy.keyTest(1); return copy.name }}\n"
    links = [e for e in build_graph(tmp_path, {"a.ts": code}).iter_edges() if e.source_id == "a.ts:use:Function"]
    of_a_type = [
        (name, e) for e in links if (name := e.target_id.split(":")[1]).startswith(("Action.", "Copy."))
    ]  # not what ``use`` writes itself
    assert {name: e.confidence for name, e in of_a_type} == used


MAKERS = """export class Box { open() { return 1 } }
export const make = (n: number): Box => new Box()
export function made() { return new Box() }
export default make
export interface Maker { make(n: number): Box }
export class Makes { make = (n: number): Box => new Box() }
"""


@pytest.mark.parametrize(
    "code",
    [
        "export async function f() { const { make } = await import('./box'); make(1).open() }",
        "export async function f() { const { made: m } = await import('./box'); m().open() }",  # its result is written nowhere
        "export async function f() { const { default: m } = await import('./box'); m(1).open() }",
        "const load = () => import('./box')\nexport async function f() { const { make } = await load(); const g = () => make(1).open(); g() }",
        "const load = () => import('./all')\nexport async function f() { const { make } = await load(); make(1).open() }",
        "export function f() { return import('./box').then(({ make }) => make(1).open()) }",
        "export async function f() { const m = await import('./box'); const make = m.make; make(1).open() }",
        "import * as m from './box'\nexport function f() { const { make } = m; make(1).open() }",
        "import * as m from './box'\nconst make = m.make\nexport function f() { make(1).open() }",
        "import { make } from './box'\nconst o = { make }\nexport function f() { const { make: k } = o; k(1).open() }",
        "import type { Makes } from './box'\nexport function f(m: Makes) { const { make } = m; make(1).open() }",
        "import type { Maker } from './box'\nexport function f(m: Maker) { const { make } = m; make(1).open() }",  # only a type says what it gives
        "import type { Maker } from './box'\nexport function f(m: Maker) { const make = m.make; make(1).open() }",
        "import type { Maker } from './box'\nexport function f({ make }: Maker) { make(1).open() }",
        "import type { Maker } from './box'\nexport const f = ({ make: m }: Maker) => m(1).open()",
        "import * as m from './box'\nconst all = { inner: m }\nexport function f() { const { inner: { make } } = all; make(1).open() }",
    ],
)
def test_what_a_function_gives_that_was_taken_out_of_a_value(tmp_path: Path, code: str) -> None:
    files = {"box.ts": MAKERS, "all.ts": "export { make } from './box'\n", "use.ts": f"{code}\n"}
    links = [e for e in build_graph(tmp_path, files).iter_edges() if e.type == EdgeType.CALLS and e.source_id.startswith("use.ts")]
    assert [e.confidence for e in links if e.target_id == "box.ts:Box.open:Method"] == [0.8]


@pytest.mark.parametrize(
    "code",
    [
        "export async function f() { const { make } = await import('./box'); return (make: any) => make(1).open() }",
        "export async function f(own: any) { let { make } = await import('./box'); make = own; make(1).open() }",
        "export function f({ make }: any) { make(1).open() }",
        "import type { Maker } from './box'\nexport function f({ make }: Maker, own: any) { make = own; make(1).open() }",
        "export function f() { const { make } = make(1).open(); make(1).open() }",  # it needs itself
        "export function f() { const { a } = b(1); const { b } = a(1); a(1).open(); b(1).open() }",
    ],
)
def test_a_name_that_is_not_that_function_gives_nothing_known(tmp_path: Path, code: str) -> None:
    links = build_graph(tmp_path, {"box.ts": MAKERS, "use.ts": f"{code}\n"}).iter_edges()
    assert not [e for e in links if e.target_id == "box.ts:Box.open:Method" and e.source_id.startswith("use.ts")]


def test_a_name_with_another_value_beside_it_may_be_that_function(tmp_path: Path) -> None:
    code = "import * as m from './box'\nexport function f(own: any) { const { make = own } = m as any; make(1).open() }\n"
    links = [e for e in build_graph(tmp_path, {"box.ts": MAKERS, "use.ts": code}).iter_edges() if e.target_id == "box.ts:Box.open:Method"]
    assert [e.confidence for e in links if e.source_id.startswith("use.ts")] == [0.6]
