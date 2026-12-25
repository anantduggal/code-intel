"""Who reads and who sets each field of a Rust type, by the type of the value and never by the field's name."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import CallToolResult

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.explorer.app import create_mcp_server
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph, write_repo

pytest.importorskip("tree_sitter_rust")

# Behind each line: what the function on it reads (r) and sets (w), and to what; `?`: a way to set it is handed out.
SOURCE = """\
#![allow(dead_code, unused_variables, unused_mut, unused_assignments, unused_must_use, path_statements)]
pub mod other { pub struct Order { pub paid: bool, pub total: u32 } }
#[derive(Default, Clone, Debug)] pub struct Line { pub price: u32 }
#[derive(Default, Clone, Debug)] pub struct Order { pub paid: bool, pub total: u32, pub line: Line, pub lines: Vec<Line> }
#[derive(Clone)] pub struct Pair(pub Line, pub u32);
pub enum State { Open { since: u32 }, Shut(u32, Line), Gone }
pub union Bits { pub whole: u32, pub half: u16 }
impl Order {
    pub fn pay(&mut self) { self.paid = true; }  // w Order.paid=true
    pub fn is_paid(&self) -> bool { self.paid }  // r Order.paid
    pub fn fresh(total: u32) -> Self { Self { total, ..Default::default() } }  // w Order.total=total
    pub fn paid(&self) -> bool { false }
    pub fn asks(&self) -> bool { self.paid() }  //
}
pub fn add(o: &mut Order) { o.total += 2; }  // r Order.total; w Order.total=2
pub fn deep(o: &mut Order) { o.line.price = o.total; }  // r Order.line; r Order.total; w Line.price=o.total
pub fn both(o: &mut Order) { (o.paid, o.total) = (true, 4); }  // w Order.paid=(true, 4); w Order.total=(true, 4)
pub fn literal() -> Order { Order { paid: false, total: 1 + 1, line: Line { price: 3 }, lines: vec![] } }  // w Order.paid=false; w Order.total=1 + 1; w Order.line=Line { price: 3 }; w Order.lines=vec![]; w Line.price=3
pub fn update(o: Order) -> Order { Order { paid: true, ..o } }  // w Order.paid=true
pub fn same_name(o: &mut other::Order) { o.paid = false; }  // w other.Order.paid=false
pub fn pattern(o: Order) -> u32 { let Order { total, paid: _, .. } = o; total }  // r Order.total
pub fn parameter(Order { line: Line { price }, .. }: Order) -> u32 { price }  // r Order.line; r Line.price
pub fn closure(all: &[Order]) -> u32 { all.iter().map(|o| o.total).sum() }  // r Order.total
pub fn in_loop(all: Vec<Order>) { for o in &all { o.paid; } }  // r Order.paid
pub fn boxed(o: Box<Order>) -> bool { o.paid }  // r Order.paid
pub fn lent(o: &mut Order) { let t = &mut o.total; *t = 1; }  // r Order.total; w? Order.total=&mut o.total
pub fn shared(o: &Order) -> &u32 { &o.total }  // r Order.total
pub fn tuple(p: Pair) -> u32 { p.0.price + p.1 }  // r Pair.0; r Pair.1; r Line.price
pub fn tuple_made(l: Line) -> Pair { Pair(l, 7) }  // w Pair.0=l; w Pair.1=7
pub fn tuple_apart(p: Pair) -> u32 { let Pair(_, n) = p; n }  // r Pair.1
pub fn tuple_rest(p: Pair) -> u32 { let Pair(.., n) = p; n }  // r Pair.1
pub fn variant() -> State { State::Open { since: 5 } }  // w State.Open.since=5
pub fn variant_tuple(l: Line) -> State { State::Shut(1, l) }  // w State.Shut.0=1; w State.Shut.1=l
pub fn arms(s: State) -> u32 { match s { State::Open { since } => since, State::Shut(n, _) => n, State::Gone => 0 } }  // r State.Open.since; r State.Shut.0
pub fn renamed() -> State { use State::Open as Begun; Begun { since: 6 } }  // w State.Open.since=6
pub fn by_union(b: Bits) -> u32 { unsafe { b.whole } }  // r Bits.whole
pub fn asserts(o: &Order) { assert!(o.paid); }  // r Order.paid
pub fn prints(o: &Order) { println!("{} {}", o.total, o.line.price); }  // r Order.total; r Order.line; r Line.price
pub fn formats(p: &Pair) -> String { format!("{}", p.1) }  // r Pair.1
pub fn compares(o: &Order) -> bool { matches!(o.total, 1 | 2) }  // r Order.total
pub fn guards(s: &State, o: &Order) -> bool { matches!(s, State::Open { since } if *since > o.total) }  // r State.Open.since; r Order.total
pub fn in_vec(o: &Order) -> Vec<u32> { vec![o.total] }  // r Order.total
macro_rules! ovec { ($($e:expr),*) => { vec![$($e),*] }; }
pub fn own_macro(o: &Order) { assert_eq!(ovec![1, 2], [o.total, 2]); }  // r Order.total
pub fn taken_apart(p: Pair) -> u32 { let n; Pair(_, n) = p; n }  // r Pair.1
pub fn named_apart(o: Order) -> u32 { let (total, sent); Order { total, paid: sent, .. } = o; total + sent as u32 }  // r Order.total; r Order.paid
pub fn into_fields(a: &mut Line, b: &mut Pair) { [a.price, b.1] = [1, 2]; }  // w Line.price=[1, 2]; w Pair.1=[1, 2]
pub fn into_a_field(a: &mut Line, o: Order) { Order { total: a.price, .. } = o; }  // r Order.total; w Line.price=o
pub fn lent_in_brackets(o: &mut Order) { let t = &mut (o.total); *t = 1; }  // r Order.total; w? Order.total=&mut (o.total)
pub fn by_ref_mut(o: &mut Order) { let Order { ref mut paid, total: ref mut t, .. } = *o; *paid = true; *t = 1; }  // r Order.paid; r Order.total; w? Order.paid=ref mut paid; w? Order.total=ref mut t
macro_rules! case { ($p:pat, $v:expr) => { match $v { $p => 1, _ => 0 } }; }
pub fn asked_in_a_macro(s: State) -> u32 { case!(State::Open { since }, s) }  // r? State.Open.since; w? State.Open.since=since
macro_rules! matches_it { ($v:expr, $p:pat) => { matches!(&$v, $p) }; ($v:expr, $p:pat if $g:expr) => { matches!(&$v, $p if $g) }; }
pub fn asked_with_more(s: State) -> bool { matches_it!(s, State::Open { since } if *since > 1) || matches_it!(s, State::Shut(1, _) | State::Gone) }  // r? State.Open.since; w? State.Open.since=since; r State.Shut.0
pub fn asked_by_place(s: State) -> u32 { case!(State::Shut(n, _), s) }  // r State.Shut.0
macro_rules! payload { ($v:expr, $p:path) => { match $v { $p(n, _) => n, _ => 0 } }; }
pub fn asked_by_path(s: State) -> u32 { payload!(s, State::Shut) }  //
macro_rules! log { ($($k:ident).+ = $v:expr) => { drop($v) }; }
pub fn logged(o: &Order) { log!(o.paid = o.paid); }  // r Order.paid
macro_rules! chosen { ($($p:pat = $e:expr => $b:block)*) => { $( if let $p = $e $b )* }; }
pub fn in_own_form(s: State, o: &mut Order) { chosen! { State::Open { since } = s => { o.total = since; let l = Line { price: since }; } } }  // r State.Open.since; w Order.total=since; w Line.price=since
macro_rules! tokens { ($($t:tt)*) => { stringify!($($t)*) }; }
pub fn written_code() -> &'static str { tokens!(Line { price: #price }) }  //
pub fn in_a_map(o: &Order) { tokens!({"paid": o.paid, "lines": [o.line.price]}); }  // r Order.paid; r Order.line; r Line.price
macro_rules! given { ($($t:tt)*) => { Some($($t)*) }; }
pub fn given_on(price: u32) -> Option<Line> { given!(Line { price }) }  // r? Line.price; w? Line.price=price
macro_rules! with { ($n:ident, $($t:tt)*) => { { let $n = 1; $($t)* } }; }
pub fn named_by_the_macro() -> Line { with!(price, Line { price }) }  // r? Line.price; w? Line.price=price
pub fn a_range_in_a_macro() -> Vec<Fee> { vec![Fee(cut(..))] }  // w Fee.0=cut(..)
pub fn cut(_: std::ops::RangeFull) -> u32 { 1 }
macro_rules! value { ($e:expr) => { $e }; }
pub fn set_in_a_macro(o: &mut Order) { value!(o.paid = true); dbg!(o.total = 2); }  // w Order.paid=true; w Order.total=2
pub struct Three(pub u32, pub u32, pub u32);
pub fn the_last(t: Three) -> u32 { let c; Three(.., c) = t; c }  // r Three.2
pub fn the_first(t: Three) -> u32 { let a; Three(a, ..) = t; a }  // r Three.0
pub fn by_the_name_in_a_pattern(o: &mut Order) { let Order { paid, total: t, .. } = o; *paid = true; *t += 1; }  // r Order.paid; r Order.total; w Order.paid=true; w Order.total=1
pub fn by_the_name_in_an_arm(s: &mut State) { match s { State::Open { since } => *since += 1, State::Shut(n, line) => { *n = 2; line.price = 3 } _ => {} } }  // r State.Open.since; r State.Shut.0; r State.Shut.1; w State.Open.since=1; w State.Shut.0=2; w Line.price=3
pub fn by_the_name_in_an_if(s: &mut State) { if let State::Open { since } = s { *since = 4; } let since = &mut 1; *since = 5; }  // r State.Open.since; w State.Open.since=4
pub fn by_the_name_of_a_list(o: &mut Order) { let Order { lines, .. } = o; lines[0] = Line { price: 1 }; }  // r Order.lines; w Order.lines=Line { price: 1 }; w Line.price=1
pub fn by_another_of_that_name(o: &mut Order, n: &mut u32) { { let Order { total, .. } = &mut *o; } let total = n; *total = 1; }  // r Order.total
pub fn by_a_name_that_is_read(o: &Order) -> u32 { let Order { total, .. } = o; *total + 1 }  // r Order.total
pub fn by_a_name_that_is_lent(o: &mut Order) { let Order { total, .. } = o; let t = &mut *total; *t = 1; }  // r Order.total; w? Order.total=&mut *total
pub struct Lent<'a> { pub to: &'a mut u32 }
pub fn by_a_name_that_leads_elsewhere(l: Lent) { let Lent { to } = l; *to = 1; }  // r Lent.to; w? Lent.to=1
pub fn by_ref_mut_in_a_tuple(p: &mut Pair) { let Pair(_, ref mut n) = *p; *n = 1; }  // r Pair.1; w? Pair.1=ref mut n
pub struct Held<'a> { pub count: &'a mut u32, pub all: Vec<u32>, pub two: (u32, bool), pub pairs: Vec<Pair> }
pub fn an_entry(h: &mut Held) { h.all[0] = 1; }  // r Held.all; w Held.all=1
pub fn an_entry_more(h: &mut Held) { h.all[0] += 2; }  // r Held.all; w Held.all=2
pub fn a_place(h: &mut Held) { h.two.0 = 3; }  // r Held.two; w Held.two=3
pub fn an_entry_lent(h: &mut Held) { let e = &mut h.all[0]; *e = 1; }  // r Held.all; w? Held.all=&mut h.all[0]
pub fn an_entry_in_brackets(h: &mut Held) { (h.all)[0] = 7; }  // r Held.all; w Held.all=7
pub fn behind_a_reference(h: &mut Held) { *h.count = 5; }  // r Held.count; w? Held.count=5
pub fn a_field_of_an_entry(h: &mut Held) { h.pairs[0].1 = 6; }  // r Held.pairs; w Pair.1=6
pub fn an_entry_read(h: &Held) -> u32 { h.all[0] + *h.count + h.two.0 }  // r Held.all; r Held.count; r Held.two
pub fn an_index(h: &Held, v: &mut [u32]) { v[h.all[0] as usize] = 1; }  // r Held.all
pub fn after_a_block(o: Order, p: Pair) -> u32 { if o.paid { let o = p; drop(o.1); } o.total }  // r Order.paid; r Pair.1; r Order.total
pub fn given_apart((l, o): (Line, Order)) -> u32 { l.price + o.total }  // r Line.price; r Order.total
pub fn likely_an_order(std::num::Wrapping(mut o): std::num::Wrapping<Order>) -> bool { o.total = 1; o.paid }  // w? Order.total=1; r? Order.paid
pub fn second_of_two(m: &std::collections::HashMap<u32, (Pair, Order)>) -> u32 { m.values().map(|(_, o)| o.total).sum() }  // r Order.total
pub fn second_parameter(m: &mut std::collections::BTreeMap<u32, Order>) { m.retain(|_, o| o.paid); }  // r Order.paid
pub fn handed_on() -> Option<Fee> { Some(1).map(Fee) }  // w Fee.0=Fee
pub struct Fee(pub u32);
pub fn unknown<T: Into<u32>>(t: T) -> u32 { struct Total { total: u32 } let v: u32 = t.into(); v }  //
pub fn tuple_of_std(t: (bool, u32)) -> u32 { t.1 }  //
"""


@pytest.fixture(scope="module")
def graph(tmp_path_factory: pytest.TempPathFactory) -> KnowledgeGraph:
    root = tmp_path_factory.mktemp("fields")
    built = build_graph(root, {"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": SOURCE})
    rustc = shutil.which("rustc")
    if rustc:
        (root / "judge.rs").write_text(SOURCE)
        subprocess.run(
            [rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(root), str(root / "judge.rs")],
            check=True,
            capture_output=True,
            timeout=60,
        )
    return built


def _expected() -> dict[int, set[str]]:
    lines = {n: re.search(r"  // ?(.*)$", line) for n, line in enumerate(SOURCE.splitlines(), 1)}
    return {n: {part for part in m[1].split("; ") if part} for n, m in lines.items() if m}


def test_each_function_reads_and_sets_the_fields_its_line_says(graph: KnowledgeGraph) -> None:
    found: dict[int, set[str]] = {n: set() for n in _expected()}
    for link in graph.iter_edges():
        meta, name = link.metadata or {}, link.target_id.split(":")[1]
        if link.type == EdgeType.READS:
            for line in meta["lines"]:
                found[line].add(f"r{'?' if link.confidence < 1 else ''} {name}")
        if link.type == EdgeType.WRITES:
            assert [line for line, _ in meta["values"]] == meta["lines"]
            for line, value in meta["values"]:
                found[line].add(f"w{'?' if link.confidence < 1 else ''} {name}={value}")
    assert found == _expected()


def test_a_field_names_its_type_and_is_no_member_of_it(graph: KnowledgeGraph) -> None:
    fields = {n.id: n for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}
    assert {i.split(":")[1] for i in fields} == {
        "other.Order.paid",
        "other.Order.total",
        "Line.price",
        "Lent.to",
        "Order.paid",
        "Order.total",
        "Order.line",
        "Order.lines",
        "Pair.0",
        "Pair.1",
        "State.Open.since",
        "State.Shut.0",
        "State.Shut.1",
        "Bits.whole",
        "Bits.half",
        "Held.count",
        "Held.all",
        "Held.two",
        "Held.pairs",
        "Three.0",
        "Three.1",
        "Three.2",
        "Fee.0",
        "unknown.Total.total",
    }
    paid = fields["src/lib.rs:Order.paid:Field"]
    assert (paid.name, paid.start_line, paid.source) == ("paid", 4, "pub paid: bool")
    assert paid.metadata == {"owner": "src/lib.rs:Order:Class", "type": "bool", "language": "rust"}
    assert (fields["src/lib.rs:State.Shut.1:Field"].metadata or {})["owner"] == "src/lib.rs:State:Enum"
    assert {e.type for e in graph.iter_edges() if e.target_id in fields} == {EdgeType.READS, EdgeType.WRITES}


def test_a_macro_in_the_arguments_of_a_macro_is_called(graph: KnowledgeGraph) -> None:
    assert ("src/lib.rs:own_macro:Function", "src/lib.rs:ovec!:Function") in {
        (e.source_id, e.target_id) for e in graph.iter_edges() if e.type == EdgeType.CALLS
    }


def test_a_value_that_the_change_no_longer_sets(tmp_path: Path) -> None:
    """The question of a review: `pay` set `Order.paid`, now nobody does, and `mail` still decides by it."""
    files = {"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n'}
    shop = "pub struct Order {{ pub paid: bool }}\npub fn pay(o: &mut Order) {{ {} }}\npub fn mail(o: &Order) {{ assert!(o.paid); }}\n"
    graphs = [
        build_graph(tmp_path / side, {**files, "src/lib.rs": shop.format(body)})
        for side, body in (("before", "o.paid = true;"), ("after", ""))
    ]
    field = "src/lib.rs:Order.paid:Field"
    sets, reads = (
        [{e.source_id.split(":")[1] for e in g.get_edges(kind) if e.target_id == field} for g in graphs]
        for kind in (EdgeType.WRITES, EdgeType.READS)
    )
    assert (sets, reads) == ([{"pay"}, set()], [{"mail"}, {"mail"}])


GETTER = """\
pub struct Price { rate: u32, cost: u32 }
impl Price {
    pub fn rate(&self) -> u32 { self.rate }
    pub fn raise(&mut self) { self.rate = 2; }
}
fn pay(p: &Price) -> u32 { p.rate() + p.cost }
fn main() {}
"""


def _tool(repo: Path, symbol: str, tool: str) -> str:
    asked = asyncio.run(create_mcp_server(repo / ".code-intel" / "graph.db", repo_path=repo).call_tool(tool, {"symbol": symbol}))
    blocks = asked.content if isinstance(asked, CallToolResult) else asked[0] if isinstance(asked, tuple) else asked
    return "".join(getattr(block, "text", "") for block in blocks)


def test_a_field_and_the_method_of_its_name_are_answered_together(tmp_path: Path) -> None:
    """It said that `Price.rate` is a field, too, and to ask for `Price.rate`."""
    repo = write_repo(
        tmp_path / "repo", {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/main.rs": GETTER}
    )
    asked = ["--repo", str(repo), "--db", str(repo / ".code-intel" / "graph.db")]
    assert CliRunner().invoke(cli, ["build", *asked]).exit_code == 0
    for name in ("Price.rate", "src/main.rs:Price.rate", "Price::rate", "t::Price::rate", "crate::Price::rate"):
        for command in ("callers", "impact"):
            told, said = _tool(repo, name, command), CliRunner().invoke(cli, [command, name, *asked]).stdout
            assert "pay" in told and "raise" in told, (command, told)
            assert "pay" in said and "raise" in said, (command, said)
            assert "no link says" not in told + said, (command, told, said)  # each line that names `rate` is one of its users
        whole = json.loads(CliRunner().invoke(cli, ["callers", name, "--json", *asked]).stdout)
        assert whole["symbol"]["kind"] == "Method" and [c["name"] for c in whole["callers"]] == ["pay"]
        assert [field["symbol"]["id"] for field in whole["fields"]] == ["src/main.rs:Price.rate:Field"]
        assert whole["lines_without_a_link"] == []
        about = _tool(repo, name, "context")  # one symbol: the method, and how to ask for the field
        assert "`src/main.rs:Price.rate:Field`" in about and "pub fn rate" in about
    for name in ("Price.cost", "Price::cost", "t::Price::cost", "crate::Price::cost"):  # a field alone
        said = json.loads(CliRunner().invoke(cli, ["callers", name, "--json", *asked]).stdout)
        assert said.get("symbol", {}).get("id") == "src/main.rs:Price.cost:Field", (name, said)
        assert [c["name"] for c in said["callers"]] == ["pay"], (name, said)
        assert "pay" in _tool(repo, name, "callers") and "pay" in _tool(repo, name, "impact"), name
    alone = json.loads(CliRunner().invoke(cli, ["callers", "Price.raise", "--json", *asked]).stdout)
    assert "fields" not in alone
    assert "raise" in _tool(repo, "src/main.rs:Price.rate:Field", "callers")


VERSIONS = """\
#[cfg(unix)]
pub struct Handle { pub fd: i32, pub size: i64, pub age: u8 }
#[cfg(windows)]
pub struct Handle { pub raw: i64, pub size: i64, pub age: u8 }
impl Handle { pub fn age(&self) -> u8 { self.age } }
#[cfg(unix)]
fn on_unix(h: &Handle) -> i64 { h.size }
#[cfg(windows)]
fn on_windows(h: &Handle) -> i64 { h.size + h.raw }
fn older(h: &Handle) -> bool { h.age() > 1 }
fn main() {}
"""


def test_a_field_is_asked_for_without_the_number_of_a_version(tmp_path: Path) -> None:
    """`Handle#2.raw` is our name for it, and nobody can know that: `Handle.raw` found nothing, and `src/main.rs:Handle.size` told of one version
    as if there was no other."""
    repo = write_repo(
        tmp_path / "repo", {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/main.rs": VERSIONS}
    )
    asked = ["--repo", str(repo), "--db", str(repo / ".code-intel" / "graph.db")]
    assert CliRunner().invoke(cli, ["build", *asked]).exit_code == 0

    def said(command: str, name: str) -> dict:
        return json.loads(CliRunner().invoke(cli, [command, name, "--json", *asked]).stdout)

    one, other = "src/main.rs:Handle.size:Field", "src/main.rs:Handle#2.size:Field"
    for owner in ("Handle.", "Handle::", "src/main.rs:Handle.", "t::Handle::", "crate::Handle::"):
        raw, size = f"{owner}raw", f"{owner}size"
        for command in ("callers", "impact"):
            assert said(command, raw)["symbol"]["id"] == "src/main.rs:Handle#2.raw:Field", (command, raw)
            both = said(command, size)
            assert [each["symbol"]["id"] for each in (both, *both["versions"])] == [one, other], (command, size)
            told = _tool(repo, size, command)
            assert "on_unix" in told and "on_windows" in told and "Not it" not in told, (command, told)
            assert "on_windows" in _tool(repo, raw, command), (command, raw)
        assert "pub raw: i64" in _tool(repo, raw, "context")
        assert "on_unix" in (told := _tool(repo, size, "context")) and "on_windows" in told
    for name, user in ((one, "on_unix"), (other, "on_windows"), ("Handle#2.size", "on_windows")):  # each can still be asked for alone
        assert [c["name"] for c in said("callers", name)["callers"]] == [user]
    whole = said("callers", "Handle.age")  # a method, and the field of its name in each version
    assert [c["name"] for c in whole["callers"]] == ["older"]
    assert {f["symbol"]["id"] for f in whole["fields"]} == {"src/main.rs:Handle.age:Field", "src/main.rs:Handle#2.age:Field"}
