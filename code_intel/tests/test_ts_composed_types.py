"""What a composed type stands for, held against TypeScript 5.8.3: each form was asked of it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.ts_calls import _Walker

BOX = """export class Box { size = 1; open() { return 1 } }
export class Sub extends Box { more = 1; open() { return 2 } }
export class Crate { lid = 1; open() { return 3 } }
export class Mixin { mix = 1 }
export interface Mixin { open(): number }
export class Base { run() { return 1 } base = 1; open() { return 4 } }
export class Other { run() { return 2 } other = 1 }
export interface X extends Omit<Base, 'open'>, Crate {}
export function each<T extends Box>(xs: T[], cb: (x: T) => void) {}
export function one<T extends Box>(x: T): T { return x }
export function key<T extends Box>(cb: (x: T) => void) {}
export function make(): Box
export function make(n: number): Crate
export function make(n?: any): any {}
export type Fn = () => Box
export type Fn3 = () => Crate
export function cb(f: () => void): Box
export function cb(f: any): Crate
export function cb(f: any): any {}
export const lit: Box | Crate = new Box()
export let fixed = new Box()
export const load = (name: string): Box => new Box()
export async function later(name: string): Promise<Box> { return new Box() }
"""
HEAD = """import { Box, Sub, Crate, Mixin, Base, Other, each, one, key, make, cb, lit, fixed, load, later, type X, type Fn, type Fn3 } from "./box"\n"""
SURE, BOTH = True, {"Box": False, "Crate": False}


def _opened(tmp_path: Path, code: str, more: dict[str, str] | None = None) -> dict[str, bool]:
    """Class -> whether it is certain that the code calls the class's ``open``."""
    links = build_graph(tmp_path, {"box.ts": BOX, **(more or {}), "use.ts": HEAD + code}).iter_edges()
    calls = [e for e in links if e.type == EdgeType.CALLS and e.source_id.startswith("use.ts:") and ".open:" in e.target_id]
    return {e.target_id.split(":")[1].split(".")[0]: e.confidence >= 0.7 for e in calls}


@pytest.mark.parametrize(
    ("code", "opened"),
    [
        # what stands for T is what the call is given, not the bound of T
        ("each([new Sub()], (x) => x.open())", {"Sub": SURE}),
        ("each([new Box()], (x) => x.open())", {"Box": SURE}),
        ("each<Sub>([], (x) => x.open())", {"Sub": SURE}),
        ("function f(all: Sub[]) { each(all, (x) => x.open()) }", {"Sub": SURE}),
        ("one(new Sub()).open()", {"Sub": SURE}),
        ("key((x) => x.open())", {"Box": SURE}),  # nothing says more than the bound
        ("key<Sub>((x) => x.open())", {"Sub": SURE}),
        # of overloads ``ReturnType`` takes the last
        ("function f(x: ReturnType<typeof make>) { x.open() }", {"Crate": SURE}),
        ("function f(x: ReturnType<Fn | Fn3>) { x.open() }", BOTH),
        ("function f(x: ReturnType<Fn>) { x.open() }", {"Box": SURE}),
        ("function f(x: ReturnType<typeof load>) { x.open() }", {"Box": SURE}),  # whatever it has to be given
        ("function f(x: Awaited<ReturnType<typeof later>>) { x.open() }", {"Box": SURE}),
        ("function f(x: ReturnType<(name: string) => Box>) { x.open() }", {"Box": SURE}),
        # ``() => void`` takes no function that asks for more
        ("cb((x: number) => {}).open()", {"Crate": SURE}),
        ("cb(() => {}).open()", {"Box": SURE}),
        ("cb((x?: number) => {}).open()", {"Box": SURE}),
        ("cb((...x: number[]) => {}).open()", {"Box": SURE}),
        ("function f(x: X) { x.open() }", {"Crate": SURE}),  # ``extends Omit<Base, 'open'>, Crate``
        ("function f(x: typeof lit) { x.open() }", BOTH),  # its written type, not its first value
        ("function f(x: typeof fixed) { x.open() }", {"Box": SURE}),
        ("function f(x: Box | Mixin) { x.open() }", {"Box": False, "Mixin": False}),  # an interface gives the class its method
        ("function f(x: Mixin) { x.open() }", {"Mixin": SURE}),
    ],
)
def test_each_form_is_what_typescript_takes_it_for(tmp_path: Path, code: str, opened: dict[str, bool]) -> None:
    assert _opened(tmp_path, code) == opened


def test_what_one_call_may_run_is_in_use(tmp_path: Path) -> None:
    """``s.draw()`` with ``s: Circle | Square`` runs either of them: that is no guess by a name, and none of them is suspected."""
    shapes = """export class Circle { r = 1; draw() {} }
export class Square { a = 1; draw() {} unused() {} }
export function show(s: Circle | Square) { s.draw() }
"""
    graph = build_graph(tmp_path, {"shapes.ts": shapes, "main.ts": 'import { Circle, show } from "./shapes"\nshow(new Circle())\n'})
    verdicts = {n.id.split(":")[1]: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes() if n.kind == NodeKind.METHOD}
    assert verdicts == {"Circle.draw": "alive", "Square.draw": "alive", "Square.unused": "dead"}


@pytest.mark.parametrize("ending", ["ts", "js"])
def test_a_method_that_is_put_on_the_prototype(tmp_path: Path, ending: str) -> None:
    """TypeScript gets the method from the interface and JavaScript gets it from the prototype installation."""
    said = "export interface Old { open(): void }\n" if ending == "ts" else ""
    code = f"""export class Box {{ open() {{}} }}
export class Old {{ old = 1 }}
{said}Old.prototype.open = function () {{}}
export function f(yes) {{ const x = yes ? new Box() : new Old(); x.open() }}
"""
    links = build_graph(tmp_path, {f"a.{ending}": code}).iter_edges()
    found = {e.target_id.split(":")[1]: e.confidence >= 0.7 for e in links if e.type == EdgeType.CALLS and ".open:" in e.target_id}
    installed = "Old.open" if ending == "ts" else "Old.prototype.open"
    assert found == {"Box.open": False, installed: False}


def test_calls_inside_calls_ask_for_the_type_of_an_argument_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each call reads its arguments for every type parameter and every overload. Asked anew each time, that doubled with every call inside."""
    asked, real = [0], _Walker.infer

    def counted(self: _Walker, expr: object, depth: int = 0) -> object:
        asked[0] += 1
        assert asked[0] < 20_000, "each call asks its arguments again"
        return real(self, expr, depth)

    monkeypatch.setattr(_Walker, "infer", counted)
    deep = 9
    code = """import { Box } from "./box"
export function both<A extends Box>(a: A, b: number): A
export function both<A extends Box, B>(a: A, b: B): A
export function both<A extends Box, B, C>(a: A, b: B, c?: C): A
export function both(...all: any[]): any {}
"""
    nested = "both(" * deep + "new Box()" + ", 1)" * deep
    assert _opened(tmp_path, f"import {{ both }} from './both'\n{nested}.open()", more={"both.ts": code}) == {"Box": True}


@pytest.mark.parametrize("types", ["Goer<Box> & Goer<Crate>", "Named<Box> & Goer<Crate>"])
def test_a_method_that_comes_in_twice_is_still_one(tmp_path: Path, types: str) -> None:
    """Both parts are made of the same declaration, so the call can enter no other."""
    code = f"""import {{ Box, Crate }} from "./box"
export class Way {{ go(n: number) {{}} }}
type Goer<T> = Way & {{ held: T }}
type Named<T> = Goer<T> & {{ name: string }}
export function f(x: {types}) {{ x.go(1) }}
"""
    files = {"box.ts": "export class Box { open() {} }\nexport class Crate { open() {} }\n", "way.ts": code}
    links = [e for e in build_graph(tmp_path, files).iter_edges() if e.type == EdgeType.CALLS and e.source_id == "way.ts:f:Function"]
    assert [(e.target_id, e.confidence >= 0.7) for e in links] == [("way.ts:Way.go:Method", True)]


@pytest.mark.parametrize(
    ("code", "opened"),
    [
        ("new S().mk(1).open()", {"Crate": SURE}),
        ("S.mk(1).open()", {"Box": SURE}),
        ("new Sub2().mk(1).open()", {"Crate": SURE}),
        ("Sub2.mk(1).open()", {"Box": SURE}),
        ("function f(s: S) { s.each((x) => x.open()) }", {"Crate": SURE}),
        ("S.each((x) => x.open())", {"Box": SURE}),
        ("class T extends S { static f() { return this.mk(1).open() } }", {"Box": SURE}),  # there ``this`` is the class
        ("class T extends S { static { [1].map(() => this.mk(1).open()) } }", {"Box": SURE}),
        ("class T extends S { static made = this.mk(1).open() }", {"Box": SURE}),
        ("class T extends S { f() { return [1].map(() => this.mk(1).open()) } }", {"Crate": SURE}),
        ("class T extends S { made = this.mk(1).open() }", {"Crate": SURE}),
    ],
)
def test_a_static_method_is_no_overload_of_one_of_the_objects(tmp_path: Path, code: str, opened: dict[str, bool]) -> None:
    both = """import { Box, Crate } from "./box"
export class S {
  static mk(x: any): Box { return new Box() }
  mk(x: any): Crate { return new Crate() }
  static each(run: (x: Box) => void) {}
  each(run: (x: Crate) => void) {}
}
export class Sub2 extends S {}
"""
    assert _opened(tmp_path, f"import {{ S, Sub2 }} from './both'\n{code}", more={"both.ts": both}) == opened


SIDES = """import { Box, Crate } from "./box"
export class S {
  static box = new Box()
  static typed: Box = make()
  static #own = new Box()
  static one: Box | null = null
  static late: Box
  static get got(): Box { return this.box }
  static make = () => new Box()
  static each(run: (x: Box) => void) {}
  static both = new Box()
  both = new Crate()
  static mine(): Box { return this.#own }
  kept = new Crate()
}
declare function make(): any
"""


@pytest.mark.parametrize("through", ["this", "S", "super"])
@pytest.mark.parametrize("member", ["box", "typed", "got", "both", "mine()"])
def test_what_a_class_itself_holds(tmp_path: Path, through: str, member: str) -> None:
    code = f"import {{ S }} from './sides'\nclass T extends S {{ static go() {{ return {through}.{member}.open() }} }}"
    assert _opened(tmp_path, code, more={"sides.ts": SIDES}) == {"Box": SURE}


@pytest.mark.parametrize(
    ("code", "opened"),
    [
        ("class A { static #b = new Box(); static go() { return this.#b.open() } }", {"Box": SURE}),
        ("class A { static one?: Box; static get() { this.one ??= new Box(); this.one.open() } }", {"Box": SURE}),
        ("class A { static one = null; static get() { this.one ??= new Box(); this.one.open() } }", {"Box": SURE}),
        ("class A { static one = null; static get() { A.one ??= new Box(); A.one.open() } }", {"Box": SURE}),
        ("class A { static go() { return this.box.open() }\n static box = new Box() }", {"Box": SURE}),
        ("class A { static box = new Box(); static { this.box.open() } }", {"Box": SURE}),
        ("class A { static box = new Box(); static go = () => this.box.open() }", {"Box": SURE}),
        ("class A { static box = new Box(); go() { return A.box.open() } }", {"Box": SURE}),
        ("class A { static x = new Box(); x = new Crate(); static go() { return this.x.open() } }", {"Box": SURE}),
        ("class A { static x = new Box(); x = new Crate(); go() { return this.x.open() } }", {"Crate": SURE}),
        ("class A { static box = new Box(); go() { return this.box.open() } }", {}),  # an object has no such member
        ("class A { box = new Box(); static go() { return this.box.open() } }", {}),
        ("class M { mk(x: any): Crate { return new Crate() } }\nclass N extends M { static mk(x: any): Box { return new Box() } }\nnew N().mk(1).open()", {"Crate": SURE}),
        ("class M { static mk(x: any): Crate { return new Crate() } }\nclass N extends M { mk(x: any): Box { return new Box() } }\nN.mk(1).open()", {"Crate": SURE}),
        ("class M { mk(x: any): Crate { return new Crate() } }\nclass N extends M { static mk(x: any): Box { return new Box() }\n go() { return super.mk(1).open() } }", {"Crate": SURE}),
    ],
)  # fmt: skip
def test_a_class_and_its_objects_have_members_of_their_own(tmp_path: Path, code: str, opened: dict[str, bool]) -> None:
    assert _opened(tmp_path, f"import {{ Box, Crate }} from './box'\n{code}") == opened


@pytest.mark.parametrize(
    ("code", "opened"),
    [
        ("export class A { static box = new Box() }\nexport function set() { A.box = new Crate() }\nexport function go() { A.box.open() }", BOTH),
        ("export class A { static box = new Box()\n go() { return A.box.open() }\n set() { later(function () { A.box = new Crate() }) } }", BOTH),
        ("export class A { static box = new Box()\n static go() { return this.box.open() }\n static set() { later(() => { this.box = new Crate() }) } }", BOTH),
        ("export class A { static box = new Box()\n static go() { return this.box.open() }\n static set(o) { [this.box] = o } }", {"Box": False}),
        ("export class A { static box = new Box()\n static go() { return this.box.open() }\n set() { this.box = new Crate() } }", {"Box": SURE}),
        ("export class A { static box = new Box()\n static go() { return this.box.open() }\n set(A) { A.box = new Crate() } }", {"Box": SURE}),  # another A
        ("export class A { static box = null; static get() { return (A.box ??= new Box()) } }\nexport function go() { A.box.open() }", {"Box": SURE}),
    ],
)  # fmt: skip
def test_what_javascript_puts_in_a_class(tmp_path: Path, code: str, opened: dict[str, bool]) -> None:
    lib = "export class Box { open() {} }\nexport class Crate { open() {} }\n"
    links = build_graph(tmp_path, {"box.js": lib, "a.js": f"import {{ Box, Crate }} from './box'\n{code}\n"}).iter_edges()
    calls = [e for e in links if e.type == EdgeType.CALLS and ".open:" in e.target_id]
    assert {e.target_id.split(":")[1].split(".")[0]: e.confidence >= 0.7 for e in calls} == opened


@pytest.mark.parametrize(
    ("code", "opened"),
    [
        ("class A { static box = new Crate(); static go(this: { box: Box }) { this.box.open() } }", {"Box": SURE}),
        ("class A { box = new Crate(); go(this: Box) { this.open() } }", {"Box": SURE}),
        (
            "class A { box = new Box(); static set(this: { box: Crate }, c: Crate) { this.box = c }\n go() { this.box.open() } }",
            {"Box": SURE},
        ),
        ("export function f(this: Box) { this.open() }", {"Box": SURE}),
        ("export function f(this: Box) { [1].map(() => this.open()) }", {"Box": SURE}),
    ],
)
def test_a_function_can_say_what_its_this_is(tmp_path: Path, code: str, opened: dict[str, bool]) -> None:
    assert _opened(tmp_path, code) == opened


def test_a_getter_and_a_setter_are_both_asked_for(tmp_path: Path) -> None:
    code = """interface Sized { get size(): number; set size(v: number) }
interface Has { size: number }
export class A implements Sized { get size() { return 1 }\n set size(v: number) {} }
export class B implements Has { get size() { return 1 }\n set size(v: number) {} }
"""
    links = build_graph(tmp_path, {"a.ts": code}).iter_edges()
    asked = {
        (e.type, e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in links
        if ".size" in e.target_id and e.type != EdgeType.DEFINES
    }
    assert {(EdgeType.REFERENCES, "B", "B.size"), (EdgeType.REFERENCES, "B", "B.size#2")} <= asked
    assert {name for _, *pair in asked for name in pair} >= {"A.size", "A.size#2"}


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("const f = h.made; f(1)", {"Holder.made"}),
        ("const { made } = h; made(1)", {"Holder.made"}),
        ("h.made!(1)", {"Holder.made"}),
        ("const f = h.kind; f(1)", {"Holder.kind"}),
        ("const f = h.kind; f.open()", {"Kind.open"}),
        ("const f = h.got; f(1)", set()),  # it runs what the getter gives
    ],
)
def test_a_value_with_members_that_can_be_called(tmp_path: Path, code: str, called: set[str]) -> None:
    lib = """export interface Kind extends Function { (n: number): void; open(): void }
export class Holder { made: Kind | Function | null = null; kind!: Kind; get got(): Kind { return this.kind } }
"""
    links = build_graph(
        tmp_path, {"lib.ts": lib, "a.ts": f"import type {{ Holder }} from './lib'\nexport function go(h: Holder) {{ {code} }}\n"}
    ).iter_edges()
    found = {e.target_id.split(":")[1] for e in links if e.type == EdgeType.CALLS and (e.metadata or {}).get("call_kind") == "call"}
    assert found == called


@pytest.mark.parametrize(
    ("code", "run"),
    [
        ("(x: A | B) => x.size", {("A.size", 0.6), ("B.size", 0.6)}),
        ("(x: A | { size: number }) => x.size", {("A.size", 0.6)}),
        ("(x: A | C) => { x.size = 2 }", {("A.size#2", 0.6)}),
        ("({ size }: A | B) => size", {("A.size", 0.6), ("B.size", 0.6)}),
        ("(x: A | undefined) => x!.size", {("A.size", 0.8)}),
        ("(x: Under | Other) => x.size", {("A.size", 0.8)}),  # both have it from A
    ],
)
def test_a_getter_of_one_of_several_types(tmp_path: Path, code: str, run: set[tuple[str, float]]) -> None:
    lib = """export class A { get size() { return 1 }\n set size(v) {} }
export class B { get size() { return 2 } }
export class C { size = 1 }
export class Under extends A { under = 1 }
export class Other extends A { other = 1 }
"""
    links = build_graph(
        tmp_path, {"lib.ts": lib, "a.ts": f"import type {{ A, B, C, Under, Other }} from './lib'\nexport const f = {code}\n"}
    ).iter_edges()
    assert {(e.target_id.split(":")[1], e.confidence) for e in links if e.type == EdgeType.CALLS and "size" in e.target_id} == run


def test_a_constant_that_can_be_called_stays_what_is_called(tmp_path: Path) -> None:
    lib = "interface Css { (text: string): string; more: number }\ninterface All { css: Css }\nconst all: All = null as any\nexport const css = all.css\n"
    links = build_graph(tmp_path, {"lib.ts": lib, "a.ts": "import { css } from './lib'\nexport function go() { css('a') }\n"}).iter_edges()
    assert {e.target_id for e in links if e.type == EdgeType.CALLS} == {"lib.ts:css:Constant"}


PACKETS = """import { Box, Crate } from "./box"
export interface Read<T = any> { pattern: any; data: T }
export interface Write<T = any> { response?: any }
export interface Holds<T = Box> { held: T; next: Holds<T> }
export interface Needs<T> { data: T }
export class Rec<T = any> { constructor(public readonly data: T) {}\n open() {} }
export class Kept<T = Box> { held!: T; get(): T { return this.held } }
"""


@pytest.mark.parametrize(
    ("code", "opened"),
    [
        ("function f(p: Partial<Read> & Write) { if (p.data instanceof Rec) { const r = p.data; r.open() } }", {"Rec": SURE}),
        ("function f(p: Read) { if (p.data instanceof Rec) p.data.open() }", {"Rec": SURE}),
        ("function f(p: Read<Rec>) { if (p.data instanceof Rec) p.data.open() }", {"Rec": False}),  # what it is given is not followed
        ("function f(p: Needs<any>) { if (p.data instanceof Rec) p.data.open() }", {"Rec": False}),
        ("function f(h: Holds) { h.held.open() }", {"Box": SURE}),
        ("function f(h: Holds<Crate>) { h.held.open() }", {}),
        ("function f(k: Kept) { k.held.open(); k.get().open() }", {"Box": SURE}),
        ("function f(k: Kept | null) { k?.held.open() }", {"Box": SURE}),
    ],
)
def test_a_type_that_is_named_without_arguments_has_the_defaults(tmp_path: Path, code: str, opened: dict[str, bool]) -> None:
    text = f"import {{ Rec, Kept, type Read, type Write, type Holds, type Needs }} from './packets'\nexport {code}"
    assert _opened(tmp_path, text, more={"packets.ts": PACKETS}) == opened


def test_a_method_takes_the_place_of_one_of_its_own_side(tmp_path: Path) -> None:
    code = """interface Opens { open(): void }
export class Shut implements Opens { static open() {} }
export class M { static mk() {}\n mk() {} }
export class N extends M { mk() {}\n static mk() {} }
"""
    graph = build_graph(tmp_path, {"a.ts": code})
    is_static = {n.id: bool((n.metadata or {}).get("is_static")) for n in graph.iter_nodes()}
    pairs = {
        (e.source_id.split(":")[1].split(".")[0], is_static[e.source_id], is_static[e.target_id])
        for e in graph.iter_edges()
        if e.type == EdgeType.IMPLEMENTS and ":Method" in e.source_id
    }
    assert pairs == {("N", False, False), ("N", True, True)}


INSIDE = """import { Box, Sub } from "./box"
export { Sub }
export class Ctx<E = any, V = any> { box: Box = new Box() }
export function handle<T>(f: (ctx: { box: Box; input: T }) => void): void {}
export function wants<T extends Box>(f: (ctx: { n: number; input: T }) => void): void {}
export function gives<T extends Box>(x: T, f: (ctx: { input: T }) => void): void {}
export function menu<T extends Box>(o: { items: T[]; onOpen: (x: T) => void }): void {}
export function beside<T extends Box>(o: { items: T[] }, run: (x: T) => void): void {}
export function boxed<T extends Box>(x: T): { value: T; get(): T; each(run: (x: T) => void): void; read: () => T; use<E>(f: (c: Ctx<E, T[]>) => void): void } { return null as any }
export function made<T extends Box = Sub>(run: (x: T) => void): void {}
type Of<A> = A extends Ctx<infer U> ? U : Box
export function same<T extends Box>(x: T): Readonly<T> { return x }
export function begin<A extends Ctx, T extends Box = Of<A>>(name: string, by: A & (Ctx extends A ? never : unknown)): T
export function begin<T extends Box = Box>(name: string): T
export function begin(name: string, by?: any): any {}
export function start<A extends Ctx, T extends Box = Of<A>>(name: string, by?: A): T { return null as any }
export type Any = <T>(c: Ctx<T>) => void
export type Boxes = <T extends Box>(x: T) => void
"""


@pytest.mark.parametrize(
    ("code", "opened"),
    [
        ("handle(({ box }) => box.open())", {"Box": SURE}),
        ("handle((ctx) => ctx.box.open())", {"Box": SURE}),
        ("handle(({ input }) => input.open())", {}),
        ("wants(({ input }) => input.open())", {"Box": SURE}),
        ("gives(new Sub(), ({ input }) => input.open())", {"Sub": SURE}),
        ("menu({ items: [new Sub()], onOpen: (x) => x.open() })", {"Sub": SURE}),
        ("menu({ onOpen(x) { x.open() }, items: subs })", {"Sub": SURE}),
        ("menu({ ...others, onOpen: (x) => x.open() })", {"Box": False}),  # it is a Box, or more than that
        ("beside({ items: [new Sub()] }, (x) => x.open())", {"Sub": SURE}),
        ("boxed(new Sub()).value.open()", {"Sub": SURE}),
        ("boxed(new Sub()).get().open()", {"Sub": SURE}),
        ("boxed(new Sub()).read().open()", {"Sub": SURE}),
        ("boxed(new Sub()).each((x) => x.open())", {"Sub": SURE}),
        ("const held = boxed(new Sub())\nheld.each((x) => x.open())", {"Sub": SURE}),
        ("boxed<Box>(new Sub()).value.open()", {"Box": SURE}),
        ("made((x) => x.open())", {"Sub": SURE}),
        ("start('a').open()", {"Box": False}),  # nobody can read its default, and it is a Box or more
        ("same(others).open()", {"Box": False}),
        ("same(others.first() ?? others.last()).open()", {"Box": False}),
        ("begin('a').open()", {"Box": SURE}),  # the first takes no call without a second argument
        ("boxed(new Sub()).use((c) => c.box.open())", {"Box": SURE}),  # E of this call, T of the one before
        ("const f: Any = (c) => c.box.open()", {"Box": SURE}),
        ("const f: Boxes = (x) => x.open()", {"Box": SURE}),
    ],
)
def test_a_type_parameter_is_unknown_in_its_own_place_only(tmp_path: Path, code: str, opened: dict[str, bool]) -> None:
    names = "Sub, handle, wants, gives, menu, beside, boxed, made, start, begin, same, Any, Boxes"
    text = (
        f"import {{ Box }} from './box'\nimport {{ {names} }} from './inside'\nexport function go(others: any, subs: Sub[]) {{\n{code}\n}}"
    )
    assert _opened(tmp_path, text, more={"inside.ts": INSIDE}) == opened


@pytest.mark.parametrize(
    "code",
    [
        "const box: typeof box = wheel()\nbox.open()\nbox.next.open()",
        "const a: typeof b = wheel()\nconst b: typeof a = wheel()\na.open()\nb(1).open()",
        "const box: typeof box = wheel()\nexport function use(f: typeof box) { return f('/x').then((r) => r.open()) }\nuse(box)",
        "export async function load(box: typeof box) { return (await box('/x')).open() }",
        "export class A { constructor(private box: typeof box) {}\n async go() { return (await this.box('/x')).open() } }",
    ],
)
def test_a_value_whose_type_is_its_own_ends(tmp_path: Path, code: str) -> None:
    assert _opened(tmp_path, f"declare function wheel(): any\n{code}") == {}


def test_a_type_that_holds_itself_by_a_call_comes_to_rest(tmp_path: Path) -> None:
    code = (
        "import { boxed, Sub } from './inside'\nexport function f(more: boolean) {\n  let x: any = new Sub(), y = boxed(x)\n"
        + "  if (more) y = boxed(y.value)\n" * 12
        + "  y.value.open()\n}"
    )
    _opened(tmp_path, code, more={"inside.ts": INSIDE})  # it ends


def test_a_function_that_a_method_with_a_quoted_name_hands_on(tmp_path: Path) -> None:
    code = """import { load } from "./lib"
export class Shop { "on-save"(app: any) { app.get("/x", () => load()) }\n 'open'(app: any) { app.get("/y", () => load()) } }
"""
    links = build_graph(tmp_path, {"lib.ts": "export function load() {}\n", "a.ts": code}).iter_edges()
    handed = {e.source_id.split(":")[1] for e in links if e.type == EdgeType.REFERENCES and "app.get" in e.target_id}
    assert handed == {"Shop.on-save", "Shop.open"}


@pytest.mark.parametrize(
    "held", ["Store & { name: string }", "{ name: string } & Pick<Store, 'get' | 'set'>", "Omit<Store, 'name'> & { on: 1 }"]
)
def test_a_method_that_is_written_inside_an_omit_is_one_of_the_alias(tmp_path: Path, held: str) -> None:
    code = f"""type Store = Omit<{{ get(): number; set(v: number): void; drop(): void }}, "drop">
export function f(x: {held}) {{ x.get(); x.set(1) }}
"""
    links = [e for e in build_graph(tmp_path, {"a.ts": code}).iter_edges() if e.type == EdgeType.CALLS]
    assert {e.target_id.split(":")[1]: e.confidence >= 0.7 for e in links} == {"Store.get": True, "Store.set": True}
