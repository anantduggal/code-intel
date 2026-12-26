"""Who reads a field says nothing of a function of its name, for the field can hold that very function: ``self.price = price``."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import TextContent

from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import resolve_graph
from code_intel.skills.sites import OPEN_CLASSES, find_sites_of_each
from code_intel.tests.differential import Repo
from code_intel.tests.differential import build as build_graph

HOLDS = {
    "go.mod": "module shop\n\ngo 1.21\n",
    "price.py": "def price(n):\n    return n\n",
    "box.py": """from price import price


class Box:
    def __init__(self):
        self.price = price

    def total(self):
        return self.price(2)
""",
    # Nothing but the decorator gets it, and that keeps it in a field of its name.
    "desk.py": """class Desk:
    def __init__(self):
        self.handler = None

    def keep(self, handler):
        self.handler = handler
        return handler

    def run(self):
        return self.handler(2)


DESK = Desk()


@DESK.keep
def handler(n):
    return n
""",
    # No link says whose `ring` it is that `pick` hands on.
    "bell/bell.go": """package bell

type Bell struct{}

func (b *Bell) ring(n int) int { return n }

type Door struct{ ring func(int) int }

func pick(v any) Door { return door(made(v).ring) }

func open(d Door) int { return d.ring(2) }
""",
    # The word of a library stands for no other one on its line, and `pick` hands on a method of nobody knows whom.
    "gate/gate.go": """package gate

import "net/http"

type Gate struct{}

func (g Gate) Trailer(n int) int { return n }

type Post struct{ Trailer func(int) int }

func pick(v any) any { return keep(made(v).Trailer) }

func both(req *http.Request, p Post) any { return keep(req.Trailer, p.Trailer) }

func three(req *http.Request, v any, p Post) any { return keep(req.Trailer, made(v).Trailer, p.Trailer) }

func two(v any, p Post) any { return keep(made(v).Trailer, p.Trailer) }
""",
    "tools/rate": """#!/usr/bin/env python3
from rates import rate


class Table:
    def __init__(self):
        self.rate = rate

    def total(self):
        return self.rate(2)
""",
    "tools/rates.py": "def rate(n):\n    return n\n",
    # Python gives a method out by its name, too, and nobody knows the type of `given`.
    "till.py": """class Till:
    def __init__(self, given):
        self.fee = getattr(given, "fee")

    def total(self):
        return self.fee(2)
""",
    "fees.py": "class Fees:\n    def fee(self, n):\n        return n\n\n\ndef levy(n):\n    return n\n",
    # A variable of a module holds a function as a field does.
    "tax.py": "import fees\n\nlevy = None\n\n\ndef choose(kept):\n    kept(fees.levy)\n\n\ndef keep(given):\n    global levy\n    levy = given\n\n\ndef pay():\n    return levy(2)\n",
    "web/tariff.ts": """export function tariff(n: number) { return n }

export class Gate {
  tariff: any
  constructor(given: any) { this.tariff = given }
  pay() { return this.tariff(2) }
}

export const gate = new Gate(tariff)
""",
    # A member of an interface holds what an object gives it: by the short form, by a key, with its whole module, also one that passes it on, as a
    # property of a component, or a function that is written in the object.
    "web/rates.ts": "".join(
        f"export function {name}(n: number) {{ return n }}\n" for name in ("brief", "keyed", "kept", "fixed", "shared")
    ),
    "web/spread.ts": "export function spread(n: number) { return n }\n",
    "web/whole.ts": "export function whole(n: number) { return n }\n",
    "web/all.ts": 'export * from "./whole"\n',
    "web/box.ts": """import { brief } from "./rates"
import * as rates from "./rates"
import * as one from "./spread"
import * as all from "./all"

type F = (n: number) => number
export interface Box { brief: F; written(n: number): number }
export type Keyed = { keyed?: F }
export interface Spread { spread: F }
export interface Whole { whole: F }

export function make(): Box { return { brief, written(n) { return n } } }
export function key(): Keyed { return { keyed: rates.keyed } }
export const spreads: Spread = { ...one }
export function total(b: Box, k: Keyed, s: Spread, w: Whole) {
  b.brief(2)
  b.written(2)
  k.keyed!(2)
  s.spread(2)
  return w.whole(2)
}
total(make(), key(), spreads, all)
""",
    # A field of a class with the type of a function, too.
    "web/desk.ts": """import { fixed, kept, shared } from "./rates"
type F = (n: number) => number
export class Desk {
  kept: F
  private readonly fixed: (n: number) => number = fixed
  static shared: F = shared
  constructor(given: F) { this.kept = given }
  all() {
    this.kept(2)
    return this.fixed(2) + Desk.shared(2)
  }
}
export const desk = new Desk(kept)
""",
    # Rust: by the short form, by a key, from another file by `use` and by its path, through a function, in a box, later, and in a static.
    "Cargo.toml": '[package]\nname = "till"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "mod fees;\nmod till;\n",
    "src/fees.rs": "".join(f"pub fn {name}(n: i32) -> i32 {{ n }}\n" for name in ("used", "pathed")),
    "src/till.rs": "type F = fn(i32) -> i32;\n"
    + "".join(f"fn {name}(n: i32) -> i32 {{ n }}\n" for name in ("short", "by_key", "passed", "boxed", "later", "fixed"))
    + """use crate::fees::{self, used};

pub struct Short { short: F }
pub struct Keyed { by_key: F }
pub struct Used { used: F }
pub struct Pathed { pathed: F }
pub struct Passed { passed: F }
pub struct Boxed { boxed: Box<dyn Fn(i32) -> i32> }
pub struct Later { later: F }
pub struct Fixed { fixed: F }

impl Passed { fn new(passed: F) -> Passed { Passed { passed } } }

pub fn fill(l: &mut Later) -> (Short, Keyed, Used, Pathed, Passed, Boxed) {
    l.later = later;
    let (keyed, pathed) = (Keyed { by_key: by_key }, Pathed { pathed: fees::pathed });
    (Short { short }, keyed, Used { used }, pathed, Passed::new(passed), Boxed { boxed: Box::new(boxed) })
}

pub static FIXED: Fixed = Fixed { fixed };

fn made<T>(n: i32) -> i32 { n }
pub struct Made { made: F }
pub static MADE: Made = Made { made: made::<u8> };
pub fn more() -> i32 { (MADE.made)(2) }

pub fn total(s: &Short, k: &Keyed, u: &Used, p: &Pathed, g: &Passed, b: &Boxed, l: &Later) -> i32 {
    (s.short)(2);
    (k.by_key)(2);
    (u.used)(2);
    (p.pathed)(2);
    (g.passed)(2);
    (b.boxed)(2);
    (l.later)(2);
    (FIXED.fixed)(2)
}
""",
    # A program without an ending: what the graph says of its language counts.
    "web/bin/till": """#!/usr/bin/env -S npx tsx
interface Till { coin: (n: number) => number }
function coin(n: number) { return n }
function make(): Till { return { coin } }
function take(t: Till) { return t.coin(5) }
take(make())
""",
    "web/list.tsx": "export interface Props { shown?: (v: string) => string }\nexport function List({ shown }: Props) { return <p>{shown?.('a')}</p> }\n",
    "web/page.tsx": """import { List } from "./list"
export function Page() {
  const shown = (v: string) => v
  return <List shown={shown} />
}
""",
    "file/file.go": """package file

type box struct{ cost func(int) int }

func cost(n int) int { return n }

func fill() box { return box{cost: cost} }

func use(b box) int { return b.cost(2) }

type kept struct{ made func(int) int }

func made[T any](n int) int { return n }

func keep() kept { return kept{made[string]} }

func more(k kept) int { return k.made(2) }
""",
    "web/late.ts": """export function late(n: number) { return n }

export class Till {
  late?: any
  open() { this.late ??= late }
  pay() { return this.late(2) }
}
""",
    # An operator can keep what it gets, and `__get__` gives a function back that runs it.
    "pipe.py": """def step(n):
    return n


def bound(self):
    return 2


class Chain:
    def __init__(self, first):
        self.step = first | step
        self.bound = bound.__get__(first)

    def run(self):
        return self.step(2) + self.bound()
""",
    # What a function gives when something is asked of it can run it: a signature of Celery, a later call of a library, its own `__call__`.
    "queue.py": """from tasks import task


@task
def send(n):
    return n


@task
def ring(n):
    return n


class Till:
    def __init__(self):
        self.send = send.s(3)
        self.ring = ring.__call__

    def pay(self):
        return self.send(2) + self.ring(2)
""",
    "web/calm.ts": """export function calm(n: number) { return n }

export class Bell {
  calm: any = (calm as any).debounce(3)
  ring() { return this.calm(2) }
}
""",
    "web/slow.js": """export function slow(n) { return n }

export class Bell {
  constructor() { this.slow = slow.debounce(3) }
  ring() { return this.slow(2) }
}
""",
    # The third is of no type that is known, and it stands in one function with the two others.
    "bag/bag.go": """package bag

type Box struct{}

func (b *Box) weigh(n int) int { return n }

type Bag struct{ weigh func(int) int }

func use(v any, weight func(int) int) {
	if v == nil {
		thing := &Box{}
		thing.weigh(1)
	} else if v == 1 {
		thing := &Bag{weigh: weight}
		thing.weigh(2)
	} else {
		thing := made(v)
		thing.weigh(3)
	}
}

func again(v any) {
	if v == nil {
		thing := &Bag{}
		run(thing.weigh)
	} else {
		thing := made(v)
		thing.weigh(4)
	}
}
""",
}
# No link says whose `flow` it is that `pick` hands on, and `use.py` has the name at the read of the field alone.
HANDED_ON_ELSEWHERE = {
    "valve.py": "class Valve:\n    def flow(self, n):\n        return n\n",
    "door.py": "class Door:\n    def __init__(self, given):\n        self.flow = given\n",
    "use.py": "from door import Door\n\n\ndef use(door: Door):\n    return door.flow(2)\n",
    "pick.py": "from door import Door\n\n\ndef pick(thing):\n    return Door(thing.flow)\n",
}
# A function of the module has the name of the method that it calls: `impact` asks for both at once.
WITH_A_WRAPPER = {**HANDED_ON_ELSEWHERE, "run.py": "from valve import Valve\n\n\ndef flow(n):\n    return Valve().flow(n)\n"}
BY_A_LINK = {
    **WITH_A_WRAPPER,
    "pick.py": "from door import Door\nfrom valve import Valve\n\n\ndef pick(valve: Valve):\n    return Door(valve.flow)\n",
}
HOLDS_NONE = {
    "go.mod": "module shop\n\ngo 1.21\n",
    "rpc/rpc.go": """package rpc

type rpcError struct{ Code int }

type answer struct {
	Error *rpcError
	Flags []bool
}

type loader struct{ load func() int }

func ready(l loader) bool { return l.load != nil }

type Blocked struct{}

func (b Blocked) Error() string { return "" }

func Flags() int { return 1 }

func failed(a answer) bool { return a.Error != nil }

func flagged(a answer) int { return len(a.Flags) }

func both(a answer, v any) string { return text(a.Error, made(v).Error()) }
""",
    # A type that is given where an interface is asked for hands on none of its methods, and a parameter is no package.
    "rpc/named.go": """package rpc

type named interface{ Label() string }

type plain struct{}

func (plain) Label() string { return "" }

var _ named = plain{}

type row struct{ Label, Handle string }

func Handle() {}

func labelled(r row) string { return r.Label + r.Handle }

func handled(r row, given func(any) row) { keep(given(1).Label, r); a := made(r); keep(a.Handle) }
""",
    # The words of a library hand on none of the project's, also beside a text of the name.
    "cart/cart.go": """package cart

import "net/http"

type Cart struct{ Name string }

func (c Cart) Header() string { return c.Name }

func calls(c Cart) string { return c.Header() }

type Item struct{ Header string }

func reads(i Item) string { return i.Header + "x" }

func use(req *http.Request, w http.ResponseWriter) any { return map[string]any{"Header": req.Header} }

func gives(req *http.Request, w http.ResponseWriter) { keep("Header", w.Header) }
""",
    # What a package or a file defines has a link where it is handed on, so the member of anything else, of whatever type, is another one.
    "cost/cost.go": """package cost

type item struct{ Cost int }

func Cost(n int) int { return n }

func total() int { return Cost(3) }

func show(rows []any) { keep(rows[0].Cost, made(rows).Cost) }

func more(row item) int { return row.Cost + 1 }
""",
    "levy.py": "def levy(n):\n    return n\n\n\ndef total():\n    return levy(3)\n",
    "bill.py": """from given import settings


class Bill:
    def __init__(self):
        self.levy = 1

    def more(self):
        return self.levy + 1


def show(rows):
    print(rows[0].levy, made(rows).levy, settings.levy)
""",
    # A variable of that name is another symbol for whoever imports it, too.
    "conf.py": "levy = 3\n",
    "view.py": "from conf import levy\n\n\ndef shown():\n    return levy + 1\n",
    # In Rust `price::Table` goes on behind the name, and `#[price]` is an attribute.
    "Cargo.toml": '[package]\nname = "kit"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": """pub struct Kit { depth: u32 }

impl Kit {
    pub fn height(&self) -> u32 { self.depth }
}

pub struct Bag { height: u32, depth: Option<other::height::Table> }

#[height]
pub fn high(bag: &Bag) -> u32 { bag.height + 1 }

#[width]
pub fn width() -> u32 { 1 }

pub struct Lid { width: u32 }

pub fn wide(lid: &Lid) -> u32 { lid.width + 1 }

pub fn price(n: u32) -> u32 { n }

pub struct Tag { price: fn(u32) -> u32 }

pub fn paid(tag: &Tag) -> u32 { price(3) + (tag.price)(2) }
""",
    # This program is Python, so it uses no method of Rust.
    "tools/measure": "#!/usr/bin/env python3\n\n\ndef show(b):\n    print(b.height)\n",
    "web/load.ts": "export function load() { return 1 }\n",
    # Nobody hands these on: one is only called, of the other's module one export is taken by its name, and a method is found on its object alone.
    "web/fees.ts": "export function fee(n: number) { return n }\nexport function duty(n: number) { return n }\n",
    "web/desk.ts": """import * as fees from "./fees"
export interface Desk { fee(n: number): number; duty(n: number): number; close(): void }
export class Door { close() {} }
export function sum(d: Desk, any: any) { fees.fee(1); any.close; return [any.close, d.fee(2), fees.duty, d.duty] }
export function shut(d: Desk) { d.close() }
export class Row { title = "" }
export const columns = { title: (r: Row) => r.title }
export function shout(r: Row) { return r.title + "!" }
""",
    # What another language takes is no function of Go.
    "web/ready.ts": "export const flags = (x: any) => [x.Flags]\n",
    "web/size.ts": """export function size() { return 1 }

export class Shelf {
  size = 0
  grow(by: number) { this.size = by }
  all(x: any) { return [this.size, 1] }
}

export const sizes = (x: any) => [x.size]
""",
    # A text of the name beside the field says nothing of the function, nor does what an object of an unknown type has under it.
    "tell.py": """from dataclasses import dataclass


@dataclass
class Item:
    memo: int = 0
    bulk: int = 0


class Kit:
    def bulk(self):
        return 2


def memo(n):
    return n


def calls(kit: Kit):
    return memo(3) + kit.bulk()


def show(i: Item, row):
    row["memo"] = i.memo
    return {"memo": i.memo, "old": getattr(row, "memo", None), "bulk": i.bulk}


def reads(i: Item):
    return i.memo + i.bulk
""",
    # A link leads to the function, and looks at it: who compares or calls it, asks its name or decorates with it hands nothing on.
    "looks.py": """from dataclasses import dataclass
from functools import lru_cache


@dataclass
class Page:
    seen: int = 0
    kept: int = 0
    wrap: int = 0
    made: int = 0
    LIMIT: int = 0


LIMIT = 3


def gives():
    keep(LIMIT)


def seen(n):
    return n


@lru_cache
def kept(n):
    return n


def wrap(f):
    return f


def made(n):
    return lambda f: f


@wrap
@made(2)
def compared(given):
    return given is seen or seen(2)


def cleared(limit=made(2)):
    kept.cache_clear()
    print(kept.__name__)
    kept.limit = 3
    return kept(3)


def shown(page: Page):
    return page.seen + page.kept + page.wrap + page.made + page.LIMIT
""",
    "looks.ts": """export function seen(n: number) { return n }
export function made(n: number) { return n }
export function named(n: number) { return n }
export const limit = 3
export function gives() { keep(limit) }
export interface Page { seen: number; made: number; named: number; limit: number }
export const total = made!(2)
named.displayName = "x"
export function compared(given: unknown) { return given === seen || seen.length > seen(2) }
export function shown(page: Page) {
  return page.seen + 1 + page.made + page.named + page.limit
}
""",
    "tell/tell.go": """package tell

type Item struct{ Memo, Limit int }

const Limit = 3

func gives() { keep(Limit) }

func Memo(n int) int { return n }

func calls() int { return Memo(3) }

func show(i Item) any { return map[string]any{"Memo": i.Memo} }

func reads(i Item) int { return i.Memo + 1 + i.Limit }
""",
    "decide.py": """import functools


class Decision:
    reason: str
    count: int = 0


def reason(n):
    return n


def count(n):
    return n


class Case:
    @property
    def weight(self):
        return 1


class Late:
    @functools.cached_property
    def height(self):
        return 1


class Scale:
    weight: int = 0
    height: int = 0


def tall(scale: Scale):
    return scale.height + 1


def ask(thing):
    return thing.height


def heavy(scale: Scale):
    return scale.weight + 1


def guess(thing):
    return thing.weight


class Page:
    state: int = 0
    lines: int = 0


def state(n):
    return n


@functools.lru_cache
def lines(n):
    return n


def looked_at(thing, other, page: Page):
    if thing.state == other.state or not thing.state:
        thing.state = 1
    print(f"{thing.state}", thing.state + 1, thing.state.real)
    return page.state


def counted_lines(page: Page):
    return page.lines + 1


class Reply:
    body: str = ""
    route: str = ""


def body(n):
    return n


def passed_on(given, reply: Reply):
    answer = made(given)
    keep(given.body, answer.body)
    return reply.body


class Road:
    @property
    def route(self):
        return 1


def either(given: Reply | Decision):
    return given.route + "/"


def told(decision: Decision):
    return decision.reason


def counted(decision: Decision):
    return decision.count + 1
""",
}


def build(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    result = CliRunner().invoke(cli, ["build", "--repo", str(root), "--db", str(root / "graph.db")])
    assert result.exit_code == 0, result.output
    return root


@pytest.fixture(scope="module")
def holds(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build(tmp_path_factory.mktemp("holds"), HOLDS)


@pytest.fixture(scope="module")
def holds_none(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build(tmp_path_factory.mktemp("holds_none"), HOLDS_NONE)


def callers(root: Path, symbol: str) -> str:
    asked = asyncio.run(create_mcp_server(root / "graph.db", repo_path=root).call_tool("callers", {"symbol": symbol}))
    blocks = asked[0] if isinstance(asked, tuple) else asked
    return "".join(block.text for block in blocks if isinstance(block, TextContent))


def left_open(root: Path, symbol: str) -> str:
    """What `callers` says of the lines that no link explains."""
    return callers(root, symbol).partition("no link says what is meant there")[2].partition("Not it:")[0]


@pytest.mark.parametrize(
    ("symbol", "line"),
    [
        ("price.py:price:Function", "box.py:9 in Box.total | return self.price(2)"),
        ("tools/rates.py:rate:Function", "tools/rate:10 in Table.total | return self.rate(2)"),
        ("file/file.go:cost:Function", "file/file.go:9 in use | func use(b box) int { return b.cost(2) }"),
        ("bag/bag.go:Box.weigh:Method", "| thing.weigh(3)"),
        ("bag/bag.go:Box.weigh:Method", "| thing.weigh(4)"),
        ("desk.py:handler:Function", "| return self.handler(2)"),
        ("bell/bell.go:Bell.ring:Method", "return d.ring(2)"),
        ("gate/gate.go:Gate.Trailer:Method", "return keep(req.Trailer, p.Trailer)"),
        ("fees.py:Fees.fee:Method", 'self.fee = getattr(given, "fee")'),
        ("fees.py:Fees.fee:Method", "| return self.fee(2)"),
        ("web/tariff.ts:tariff:Function", "pay() { return this.tariff(2) }"),
        ("web/rates.ts:brief:Function", "| b.brief(2)"),
        ("web/rates.ts:keyed:Function", "| k.keyed!(2)"),
        ("web/box.ts:make.written:Function", "| b.written(2)"),
        ("web/bin/till:coin:Function", "return t.coin(5)"),
        ("web/spread.ts:spread:Function", "| s.spread(2)"),
        ("web/whole.ts:whole:Function", "| return w.whole(2)"),
        ("web/page.tsx:Page.shown:Function", "return <p>{shown?.('a')}</p>"),
        ("web/rates.ts:kept:Function", "| this.kept(2)"),
        ("web/rates.ts:fixed:Function", "return this.fixed(2)"),
        ("web/rates.ts:shared:Function", "Desk.shared(2)"),
        ("src/till.rs:short:Function", "| (s.short)(2);"),
        ("src/till.rs:by_key:Function", "| (k.by_key)(2);"),
        ("src/fees.rs:used:Function", "| (u.used)(2);"),
        ("src/fees.rs:pathed:Function", "| (p.pathed)(2);"),
        ("src/till.rs:passed:Function", "| (g.passed)(2);"),
        ("src/till.rs:boxed:Function", "| (b.boxed)(2);"),
        ("src/till.rs:later:Function", "| (l.later)(2);"),
        ("src/till.rs:fixed:Function", "| (FIXED.fixed)(2)"),
        ("src/till.rs:made:Function", "(MADE.made)(2)"),
        ("file/file.go:made:Function", "return k.made(2)"),
        ("web/late.ts:late:Function", "return this.late(2)"),
        ("pipe.py:step:Function", "| return self.step(2) + self.bound()"),
        ("pipe.py:bound:Function", "| return self.step(2) + self.bound()"),
        ("queue.py:send:Function", "| return self.send(2) + self.ring(2)"),
        ("queue.py:ring:Function", "| return self.send(2) + self.ring(2)"),
        ("web/calm.ts:calm:Function", "return this.calm(2)"),
        ("web/slow.js:slow:Function", "return this.slow(2)"),
    ],
)
def test_a_call_through_a_field_that_can_hold_it_is_left_to_read(holds: Path, symbol: str, line: str) -> None:
    assert line in left_open(holds, symbol)


def test_a_field_call_through_a_whole_module_is_still_open_after_the_export_changes_kind(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    view = "export default function View() { return %s }\nexport { View }\n"
    repo.write("web/view.tsx", view % "null")
    repo.write("web/index.ts", 'export * from "./view"\n')
    repo.write(
        "web/box.ts",
        'import * as views from "./index"\n'
        "interface Box { View: () => unknown }\n"
        "const box: Box = { ...views }\n"
        "export function run(box: Box) { return box.View() }\n"
        "run(box)\n",
    )
    for n in range(12):
        repo.write(f"web/pad{n}.ts", f"export const pad{n} = {n}\n")
    repo.commit("base")
    db = repo.path / "graph.db"
    build_graph(repo.path, db, incremental=False)
    assert "return box.View()" in left_open(repo.path, "web/view.tsx:View:Function")
    repo.write("web/view.tsx", view % "<b />")
    log = build_graph(repo.path, db, incremental=True)
    assert "Incremental:" in log and "falling back" not in log
    assert "return box.View()" in left_open(repo.path, "web/view.tsx:View:Component")


def test_a_node_program_without_an_extension_can_hand_on_the_whole_module(tmp_path: Path) -> None:
    root = build(
        tmp_path,
        {
            "package.json": '{"name": "shop"}',
            "web/prices.ts": "export function price(n: number) { return n }\n",
            "web/box.ts": (
                "export interface Box { price: (n: number) => number }\nexport function run(box: Box) {\n  return box.price(1)\n}\n"
            ),
            "bin/late": (
                "#!/usr/bin/env node\nconst prices = require('../web/prices')\nconst { run } = require('../web/box')\nrun({ ...prices })\n"
            ),
        },
    )
    assert "return box.price(1)" in left_open(root, "web/prices.ts:price:Function")


def test_a_line_is_open_once_whatever_words_it_has(holds: Path) -> None:
    asked = CliRunner().invoke(
        cli, ["sites", "gate/gate.go:Gate.Trailer:Method", "--db", str(holds / "graph.db"), "--repo", str(holds), "--json"]
    )
    said = [(hit["line"], hit["cls"]) for hit in json.loads(asked.output)["hits"]]
    assert sorted(line for line, cls in said if cls in OPEN_CLASSES) == [11, 13, 15, 17], said
    assert len(said) == len({*said})


def test_a_variable_that_can_hold_it_is_no_other_symbol(holds: Path) -> None:
    asked = CliRunner().invoke(cli, ["sites", "fees.py:levy:Function", "--db", str(holds / "graph.db"), "--repo", str(holds), "--json"])
    assert {hit["cls"] for hit in json.loads(asked.output)["hits"] if hit["code"] == "return levy(2)"} == {"calls-target"}


def test_sites_names_no_wrong_owner_for_a_variable_that_is_used_again(holds: Path) -> None:
    """`thing` is a Box, then a Bag, then of no type that is known: the third call is neither the one's nor the other's."""
    asked = CliRunner().invoke(
        cli, ["sites", "bag/bag.go:Box.weigh:Method", "--db", str(holds / "graph.db"), "--repo", str(holds), "--json"]
    )
    said = {hit["code"]: hit["cls"] for hit in json.loads(asked.output)["hits"]}
    assert said["thing.weigh(1)"] == "calls-target"
    assert said["thing.weigh(3)"] == said["thing.weigh(4)"] == "unresolved-call"  # the 4th stands beside a read of the field alone


def test_a_field_that_is_asked_for_with_the_function_has_its_readers(holds: Path) -> None:
    """Who asks for both at once, as `impact` does for what a change touches, hears that a link says who reads the field, and has nothing to read."""
    function, held = "price.py:price:Function", "box.py:Box.price:Field"
    with GraphStore(resolve_graph(holds / "graph.db")) as store:
        store.init_db(read_only=True)
        alone, both = (find_sites_of_each(store, [function], holds, alike=[ids])[0] for ids in ((function,), (function, held)))
    assert {hit.cls for hit in alone.hits if hit.code == "return self.price(2)"} == {"unresolved-call"}
    assert {(hit.cls, hit.resolved_to) for hit in both.hits if hit.code == "return self.price(2)"} == {("calls-other", held)}


def test_who_sets_the_field_uses_no_function(holds: Path) -> None:
    """`price` is handed on, so whoever reads `Box.price` may run it; `self.price` on the left of the `=` runs nothing."""
    asked = CliRunner().invoke(cli, ["sites", "price.py:price:Function", "--db", str(holds / "graph.db"), "--repo", str(holds), "--json"])
    said = {hit["cls"] for hit in json.loads(asked.output)["hits"] if hit["code"] == "self.price = price"}
    assert "calls-target" in said and not said & set(OPEN_CLASSES)


@pytest.mark.parametrize(
    ("symbol", "text"),
    [
        ("rpc/rpc.go:Blocked.Error:Method", "a.Error != nil"),
        ("rpc/rpc.go:Flags:Function", "len(a.Flags)"),
        ("rpc/named.go:plain.Label:Method", "return r.Label"),
        ("rpc/named.go:Handle:Function", "return r.Label + r.Handle"),
        ("cart/cart.go:Cart.Header:Method", 'return i.Header + "x"'),
        ("cost/cost.go:Cost:Function", "row.Cost + 1"),
        ("levy.py:levy:Function", "return self.levy + 1"),
        ("levy.py:levy:Function", "from conf import levy"),
        ("src/lib.rs:Kit.height:Method", "bag.height + 1"),
        ("src/lib.rs:width:Function", "lid.width + 1"),
        ("src/lib.rs:price:Function", "(tag.price)(2)"),  # it is only called
        ("web/load.ts:load:Function", "l.load != nil"),  # no function of TypeScript gets into a field of Go
        ("web/size.ts:size:Function", "this.size"),
        ("web/fees.ts:fee:Function", "d.fee(2)"),
        ("web/desk.ts:columns.title:Function", 'r.title + "!"'),
        ("tell.py:memo:Function", "return i.memo + i.bulk"),
        ("tell.py:Kit.bulk:Method", "return i.memo + i.bulk"),
        ("tell/tell.go:Memo:Function", "return i.Memo + 1"),
        ("looks.py:seen:Function", "return page.seen + page.kept"),
        ("looks.py:kept:Function", "return page.seen + page.kept"),
        ("looks.py:wrap:Function", "return page.seen + page.kept"),
        ("looks.py:made:Function", "return page.seen + page.kept"),
        ("looks.ts:seen:Function", "return page.seen + 1"),
        ("looks.ts:made:Function", "return page.seen + 1"),
        ("looks.ts:named:Function", "return page.seen + 1"),
        (
            "looks.ts:limit:Constant",
            "return page.seen + 1",
        ),  # a constant is given away wherever it is used, and a field of its name is another value
        ("looks.py:LIMIT:Constant", "return page.seen + page.kept"),
        ("tell/tell.go:Limit:Constant", "return i.Memo + 1"),
        ("decide.py:reason:Function", "decision.reason"),
        ("decide.py:count:Function", "decision.count"),
        ("decide.py:Late.height:Method", "scale.height"),
        ("decide.py:state:Function", "return page.state"),  # others of the name are compared, set and printed, and go nowhere
        ("decide.py:lines:Function", "page.lines"),  # a decorator of a library gives it to no field of the project
        ("decide.py:body:Function", "return reply.body"),  # a function of a module is found on that module, and no local name is one
        ("decide.py:Road.route:Method", "given.route"),  # by a link that is not sure, as every other line with one
        ("decide.py:Case.weight:Method", "scale.weight"),  # a property is read without a call by everybody: that hands nothing on
    ],
)
def test_a_field_that_can_hold_none_says_what_its_word_is(holds_none: Path, symbol: str, text: str) -> None:
    assert text not in left_open(holds_none, symbol)


def test_and_says_nothing_of_another_word_on_its_line(holds_none: Path) -> None:
    assert "made(v).Error()" in left_open(holds_none, "rpc/rpc.go:Blocked.Error:Method")


@pytest.mark.parametrize("files", [HANDED_ON_ELSEWHERE, WITH_A_WRAPPER, BY_A_LINK])
def test_impact_names_the_call_in_a_file_where_links_settle_each_line(tmp_path: Path, files: dict[str, str]) -> None:
    """`impact` opens no file in which a link says what is meant at each place of the name. A field says so only while nobody hands the method on."""
    root = build(tmp_path, files)
    asked = CliRunner().invoke(cli, ["impact", "valve.py:Valve.flow:Method", "--db", str(root / "graph.db"), "--repo", str(root), "--json"])
    assert asked.exit_code == 0, asked.output
    assert ["use.py", 5] in json.loads(asked.output)["lines_without_a_link"]["flow"], asked.output
    assert "use.py:5" in left_open(root, "valve.py:Valve.flow:Method")
