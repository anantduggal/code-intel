"""Of several methods with one name, the one that Rust runs (Rust Reference, method-call expressions). Each program says itself which it was."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages import rust_calls

pytest.importorskip("tree_sitter_rust")

BOXED = "struct Boxed;\n"
MARK = BOXED + 'trait Mark { fn mark(&self); }\nimpl Mark for Boxed { fn mark(&self) { say("<Boxed as Mark>.mark") } }\n'
OWN_MUT = MARK + 'impl Boxed { fn mark(&mut self) { say("Boxed.mark") } }\n'
OWN = MARK + 'impl Boxed { fn mark(&self) { say("Boxed.mark") } }\n'
BUILD = BOXED + 'trait Build { fn make(); }\nimpl Build for Boxed { fn make() { say("<Boxed as Build>.make") } }\n'
CACHE = """\
struct Cache<T>(T);
impl Cache<u8> { fn probe(&self) { say("Cache.probe") } }
impl Cache<u16> { fn probe(&self) { say("Cache.probe#2") } }
fn small(_: &Cache<u8>) {}
"""
SUM = """\
#[derive(Clone, Copy)] struct Cart;
trait Sum { fn total(self); }
impl Sum for &Cart { fn total(self) { say("<Cart as Sum>.total") } }
impl Cart { fn total(&mut self) { say("Cart.total") } }
"""
TWO = """\
mod a { pub trait A { fn go(&self); } impl A for crate::X { fn go(&self) { crate::say("a.<X as A>.go") } } }
mod b { pub trait B { fn go(&self); fn went(&self) { crate::say("b.B.went") } } impl B for crate::X { fn go(&self) { crate::say("b.<X as B>.go") } } }
pub struct X;
"""
ONCE = """\
macro_rules! once {{ ($name:ident, $what:expr) => {{ static $name: std::sync::LazyLock<()> = std::sync::LazyLock::new(|| $what); }} }}
once!(ONE, {});
fn run() {{ std::sync::LazyLock::force(&ONE); }}
"""
WRITTEN = """\
mod b {
    pub trait Put { fn write_str(&mut self, _: &str); }
    impl Put for crate::X { fn write_str(&mut self, _: &str) { crate::say("b.<X as Put>.write_str") } }
}
pub struct X;
impl std::fmt::Write for X { fn write_str(&mut self, _: &str) -> std::fmt::Result { say("<X as std.fmt.Write>.write_str"); Ok(()) } }
"""
READS = """\
use std::pin::Pin;
trait Reads { fn poll(self: Pin<&mut Self>); }
struct File;
impl Reads for File { fn poll(self: Pin<&mut Self>) { say("<File as Reads>.poll") } }
impl Reads for Vec<u8> { fn poll(self: Pin<&mut Self>) { say("<Vec as Reads>.poll") } }
impl<P: std::ops::DerefMut<Target: Reads> + Unpin> Reads for Pin<P> { fn poll(self: Pin<&mut Self>) { say("<Pin as Reads>.poll") } }
impl<T: Reads + Unpin> Reads for Box<T> { fn poll(self: Pin<&mut Self>) { say("<Box as Reads>.poll") } }
"""
TAKES = """\
struct Bag;
trait Takes<T> { fn takes(&self, value: T); }
impl Takes<u8> for Bag { fn takes(&self, _: u8) { say("<Bag as Takes<u8>>.takes") } }
impl Takes<&str> for Bag { fn takes(&self, _: &str) { say("<Bag as Takes<&str>>.takes") } }
"""
STEPS = """\
pub struct State;
mod early { pub struct Step; impl From<Step> for crate::State { fn from(_: Step) -> Self { crate::say("early.<State as From<Step>>.from"); crate::State } } }
mod late {
    pub struct Step;
    impl From<Step> for crate::State { fn from(_: Step) -> Self { crate::say("late.<State as From<Step>>.from"); crate::State } }
    pub fn into() { let _ = crate::State::from(Step); }
}
"""
SLOTS = """\
pub struct Slot<T>(T);
impl Slot<u16> { fn put(&self) { say("Slot.put") } }
mod x { impl crate::Slot<u8> { pub fn put(&self) { crate::say("x.Slot.put") } } }
"""
BUILDER = (
    BOXED
    + """\
trait Finish { fn finish(self); }
impl Finish for Boxed { fn finish(self) { say("<Boxed as Finish>.finish") } }
impl Boxed { fn finish(&self) { say("Boxed.finish") } }
"""
)
POUR = """\
struct Bag;
trait Pour { fn pour(self); }
impl Pour for &Bag { fn pour(self) { say("<Bag as Pour>.pour") } }
impl Pour for Bag { fn pour(self) { say("<Bag as Pour>.pour#2") } }
"""
JOB = """\
struct Job;
trait Go { fn go(&self); }
impl Go for Job { fn go(&self) { say("<Job as Go>.go") } }
"""


def _put(first: str, second: str) -> str:
    one = 'impl Put<{0}> for Bag {{ fn put(&self, _: u8, _: {0}) {{ say("<Bag as Put<{0}>>.put") }} }}\n'
    return "struct Bag;\ntrait Put<K> { fn put(&self, at: u8, key: K); }\n" + one.format(first) + one.format(second)


def _get(first: str, second: str) -> str:
    one = 'impl Get<{0}> for Bag {{ fn get(&self, _: u8) -> {0} {{ say("<Bag as Get<{0}>>.get"); 1 }} }}\n'
    return "struct Bag;\ntrait Get<V> { fn get(&self, at: u8) -> V; }\n" + one.format(first) + one.format(second)


PUTS = "fn run() { let at: u8 = 1; let key: u16 = 2; Bag.put(at, key); }"
PUTS_BY_PATH = "fn run() { let at: u8 = 1; let key: u16 = 2; Bag::put(&Bag, at, key); }"
SHOWN = """\
struct Id;
mod shows {
    use std::fmt::*;
    impl Debug for crate::Id { fn fmt(&self, _: &mut Formatter<'_>) -> Result { crate::say("shows.<Id as Debug>.fmt"); Ok(()) } }
    impl Display for crate::Id { fn fmt(&self, _: &mut Formatter<'_>) -> Result { crate::say("shows.<Id as Display>.fmt"); Ok(()) } }
}
struct Wrap(Id);
"""
SHOWS = "impl Display for crate::Wrap { fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { self.0.fmt(f) } }"
ON_STD = """\
mod a { pub trait A { fn go(&self); } impl A for Vec<u8> { fn go(&self) { crate::say("a.<Vec as A>.go") } } }
mod b { pub trait B { fn go(&self); } impl B for Vec<u8> { fn go(&self) { crate::say("b.<Vec as B>.go") } } }
trait Len { fn length(&self); }
impl Len for Vec<u8> { fn length(&self) { say("<Vec as Len>.length") } }
impl Len for Vec<u16> { fn length(&self) { say("<Vec as Len>.length#2") } }
"""
FAULT = """\
struct Fault;
enum Error { Bad(Fault), Named { fault: Fault } }
struct Alert;
impl From<Fault> for Alert { fn from(_: Fault) -> Self { say("<Alert as From<Fault>>.from"); Alert } }
impl From<&Fault> for Alert { fn from(_: &Fault) -> Self { say("<Alert as From<&Fault>>.from"); Alert } }
"""
BAD = "fn run() { alert(&Error::Bad(Fault)); alert(&Error::Named { fault: Fault }); }"
BOXES = """\
trait Compiler {}
trait Proxy {}
struct One;
impl Compiler for One {}
impl Proxy for One {}
impl Clone for Box<dyn Compiler> { fn clone(&self) -> Self { say("<Box as Clone>.clone"); Box::new(One) } }
impl Clone for Box<dyn Proxy> { fn clone(&self) -> Self { say("<Box as Clone>.clone#2"); Box::new(One) } }
"""
SEEKS = """\
macro_rules! seek { ($name:ident) => { pub struct $name; } }
mod a { pub struct Seek; impl Seek { pub fn go(&self) { crate::say("a.Seek.go") } } }
mod b { seek!(Seek); impl Seek { pub fn go(&self) { crate::say("b.Seek.go") } } }
"""
QUOTED = """\
struct Id;
impl From<&str> for Id { fn from(_: &str) -> Self { say("<Id as From<&str>>.from"); Id } }
impl<const N: usize> From<&[u8; N]> for Id { fn from(_: &[u8; N]) -> Self { say("<Id as From<&[u8;N]>>.from"); Id } }
impl From<&std::ffi::CStr> for Id { fn from(_: &std::ffi::CStr) -> Self { say("<Id as From<&std.ffi.CStr>>.from"); Id } }
"""
#: What is written, and what it is: https://doc.rust-lang.org/reference/expressions/literal-expr.html
LITERALS = {'"GET"': "&str", 'b"GET"': "&[u8;N]", 'c"GET"': "&std.ffi.CStr"}
#: What is given, and what a part of it is: a list or a text, and never one of its elements.
PARTS = {'&"GET"[1..]': "&str", '&b"GET"[..]': "&[u8]", "&[1u8, 2][1..]": "&[u8]", "&vec![1u8][..]": "&[u8]"}
OF_PARTS = """\
struct Id;
impl From<&str> for Id { fn from(_: &str) -> Self { say("<Id as From<&str>>.from"); Id } }
impl From<&[u8]> for Id { fn from(_: &[u8]) -> Self { say("<Id as From<&[u8]>>.from"); Id } }
impl From<u8> for Id { fn from(_: u8) -> Self { say("<Id as From<u8>>.from"); Id } }
"""
# what is run, and what a link may lead to beside it: then none of them is certain
PROGRAMS = {
    "own function before the trait's": (BUILD + 'impl Boxed { fn make() { say("Boxed.make") } }\nfn run() { Boxed::make(); }', ()),
    "through Self": (
        BUILD + 'impl Boxed { fn make() { say("Boxed.make") }\n fn run2() { Self::make(); } }\nfn run() { Boxed::run2(); }',
        (),
    ),
    "&self of the trait before &mut self": (OWN_MUT + "fn run() { let mut b = Boxed; b.mark(); let _ = &mut b; }", ()),
    "the same through &": (OWN_MUT + "fn run() { let b = Boxed; (&b).mark(); }", ()),
    "own &mut self through &mut": (OWN_MUT + "fn run() { let b = &mut Boxed; b.mark(); }", ()),
    "own &mut self of a parameter": (OWN_MUT + "fn given(b: &mut Boxed) { b.mark(); }\nfn run() { given(&mut Boxed); }", ()),
    "through *": (OWN_MUT + "fn given(b: &mut Boxed) { (*b).mark(); }\nfn run() { given(&mut Boxed); }", ()),
    "borrow not told": (OWN_MUT + "fn run() { if let Some(b) = Some(&mut Boxed) { b.mark(); } }", ("<Boxed as Mark>.mark",)),
    "from &mut self": (OWN_MUT + "impl Boxed { fn again(&mut self) { self.mark(); } }\nfn run() { Boxed.again(); }", ()),
    "from &self": (OWN_MUT + "impl Boxed { fn again(&self) { self.mark(); } }\nfn run() { Boxed.again(); }", ()),
    "own &self first": (OWN + "fn run() { Boxed.mark(); }", ()),
    "own &self first, borrow not told": (OWN + "fn run() { for b in &[Boxed] { b.mark(); } }", ()),
    "own first behind a Box and an Rc": (OWN + "fn run() { Box::new(Boxed).mark(); std::rc::Rc::new(Boxed).mark(); }", ()),
    "by value before &self": (BUILDER + "fn run() { Boxed.finish(); }", ()),
    "&self through &": (BUILDER + "fn run() { (&Boxed).finish(); }", ()),
    "the trait by its name": (OWN + "fn run() { <Boxed as Mark>::mark(&Boxed); }", ()),
    "two impls of a generic type": (CACHE + "type Wide = Cache<u16>;\nfn run() { let w: Wide = Cache(1); w.probe(); }", ()),
    "the first of the two": (CACHE + "fn run() { let c: Cache<u8> = Cache(1); c.probe(); }", ()),
    "two impls, argument not told": (CACHE + 'fn run() { let c = Cache("1".parse().unwrap()); small(&c); c.probe(); }', ("Cache.probe#2",)),
    "the trait in scope": (TWO + "use b::B;\nfn run() { X.go(); }", ()),
    "the trait in scope by a glob": (TWO + "use b::*;\nfn run() { X.go(); }", ()),
    "the trait in scope as _": (TWO + "use b::B as _;\nfn run() { X.go(); }", ()),
    "the trait in scope in the function": (TWO + "fn run() { use a::A; X.go(); }", ()),
    "the trait's own text": (TWO + "use b::B;\nfn run() { X.went(); }", ()),
    "the trait for the reference": (SUM + "fn run() { let c = Cart; (&c).total(); }", ()),
    "own through &mut": (SUM + "fn run() { let c = &mut Cart; c.total(); }", ()),
    "one trait with two arguments": (TAKES + 'fn run() { Bag.takes("x"); }', ()),
    "one trait with two arguments, not told": (TAKES + 'fn run() { Bag.takes(concat!("x")); }', ("<Bag as Takes<u8>>.takes",)),
    "an argument by its type, not by its text": (STEPS + "fn run() { late::into(); }", ()),
    "a generic type's impl in another module": (SLOTS + "fn put(k: &Slot<u8>) { k.put(); }\nfn run() { put(&Slot(1)); }", ()),
    "one trait for a type and its reference, borrow not told": (
        POUR + "fn each(bags: &[Bag]) { for b in bags { b.pour(); } }\nfn run() { each(&[Bag]); }",
        ("<Bag as Pour>.pour#2",),
    ),
    "one trait for a type and its reference": (POUR + "fn each(b: &Bag) { b.pour(); }\nfn run() { each(&Bag); }", ()),
    "own self: Box<Self> before &self of the trait": (
        JOB + 'impl Job { fn go(self: Box<Self>) { say("Job.go") } }\nfn run() { Box::new(Job).go(); }',
        (),
    ),
    "the same with an Rc": (
        JOB + 'impl Job { fn go(self: std::rc::Rc<Self>) { say("Job.go") } }\nfn run() { std::rc::Rc::new(Job).go(); }',
        (),
    ),
    "self: Box<Self> on another pointer": (
        JOB + 'impl Job { fn go(self: Box<Self>) { say("Job.go") } }\nfn run() { std::rc::Rc::new(Job).go(); }',
        (),
    ),
    "the trait's argument is the second": (_put("u16", "u8") + PUTS, ()),
    "the same, written last": (_put("u8", "u16") + PUTS, ()),
    "the same by a path": (_put("u16", "u8") + PUTS_BY_PATH, ()),
    "the same by a path, written last": (_put("u8", "u16") + PUTS_BY_PATH, ()),
    "the trait's argument is what comes back": (_get("u16", "u8") + "fn run() { let _v: u16 = Bag.get(1); }", ()),
    "the same, the other one": (_get("u8", "u16") + "fn run() { let _v: u16 = Bag.get(1); }", ()),
    "what comes back is not told": (
        _get("u8", "u16") + "fn wide(_: u16) {}\nfn run() { wide(Bag.get(1)); }",
        ("<Bag as Get<u8>>.get",),
    ),
    "a trait for another argument of the type": (
        "struct Cache<T>(T);\ntrait Probe { fn probe(&self); }\n"
        'impl Probe for Cache<u8> { fn probe(&self) { say("<Cache as Probe>.probe") } }\n'
        'impl Probe for Cache<u16> { fn probe(&self) { say("<Cache as Probe>.probe#2") } }\n'
        "fn wide(c: &Cache<u16>) { c.probe(); }\nfn run() { wide(&Cache(1)); }",
        (),
    ),
    "the trait in scope by a prelude, as _": (
        TWO + "mod prelude { pub use crate::b::B as _; }\nuse prelude::*;\nfn ask(x: &X) { x.go(); }\nfn run() { ask(&X); }",
        (),
    ),
    "std's trait in scope": (
        SHOWN + "mod w { use std::fmt::{self, Display}; " + SHOWS + ' }\nfn run() { let _ = format!("{}", Wrap(Id)); }',
        (),
    ),
    "a trait of two on a type of std": (ON_STD + "fn run() { use b::B; let v: Vec<u8> = vec![]; v.go(); }", ()),
    "a trait on two types of std": (ON_STD + "fn wide(v: &Vec<u16>) { v.length(); }\nfn run() { wide(&vec![]); }", ()),
    "a name out of a pattern on a reference": (
        FAULT
        + "fn alert(e: &Error) { let _ = match e { Error::Bad(f) => Alert::from(f), Error::Named { fault } => Alert::from(fault) }; }\n"
        + BAD,
        (),
    ),
    "a name out of a pattern on a value": (
        FAULT
        + "fn alert(e: Error) { let _ = match e { Error::Bad(f) => Alert::from(f), Error::Named { fault } => Alert::from(fault) }; }\n"
        + BAD.replace("&", ""),
        (),
    ),
    "as many arguments": (
        BOXED
        + 'impl Boxed { fn kept(&self) { say("Boxed.kept") } }\ntrait Keep { fn kept(&mut self, more: u8); }\n'
        + 'impl Keep for Boxed { fn kept(&mut self, _: u8) { say("<Boxed as Keep>.kept") } }\n'
        + "fn run() { if let Some(b) = Some(&Boxed) { b.kept(); } }",
        (),
    ),
    "std's own where the project's trait is not in scope": (
        'mod own { trait Long { fn trim(&self); } impl Long for str { fn trim(&self) { crate::say("own.<str as Long>.trim") } } }\n'
        'fn run() { let text: &str = " a "; text.trim(); }',
        (),
    ),
    "std's own impl where the argument is of std": (
        "struct Path;\nimpl PartialEq<Path> for str { fn eq(&self, _: &Path) -> bool { true } }\n"
        "impl PartialOrd<Path> for str { fn partial_cmp(&self, _: &Path) -> Option<std::cmp::Ordering> "
        '{ say("<str as PartialOrd<Path>>.partial_cmp"); None } }\n'
        'fn compare(a: &str, b: &str) { let _ = a.partial_cmp(b); }\nfn run() { compare("a", "b"); }',
        (),
    ),
    "one trait for two trait objects": (
        BOXES + "fn copy(p: &Box<dyn Proxy>) { let _ = p.clone(); }\nfn run() { let p: Box<dyn Proxy> = Box::new(One); copy(&p); }",
        (),
    ),
    "a type that a macro writes under the same name": (SEEKS + "fn run() { a::Seek.go(); let s: a::Seek = a::Seek; s.go(); }", ()),
    "what a macro writes beside the type": (
        "macro_rules! codes { ($name:ident { $($v:ident),* }) => { pub enum $name { $($v),* } impl From<u8> for $name { fn from(_: u8) -> Self { $name::A } } } }\n"
        'codes!(Code { A, B });\nimpl Code { fn go(&self) { say("Code.go") } }\nfn run() { Code::from(1).go(); }',
        (),
    ),
    "own methods for types of one name from two places": (
        "use std::marker::PhantomData;\npub struct Shard<K, M>(PhantomData<(K, M)>);\n"
        'impl<K, V> Shard<K, std::sync::mpsc::Iter<\'static, V>> { fn lock(&self, _: &K) { say("Shard.lock") } }\n'
        'impl<K, V> Shard<K, std::slice::Iter<\'static, V>> { fn lock(&self, _: &K) { say("Shard.lock#2") } }\n'
        "type Own<K> = Shard<K, std::slice::Iter<'static, ()>>;\n"
        "fn give(s: &Own<u8>) { s.lock(&1); }\nfn run() { give(&Shard(PhantomData)); }",
        (),
    ),
    "a type that a macro writes in several modules, by a glob": (
        "macro_rules! seek { ($name:ident) => { #[derive(Clone)] pub struct $name; } }\n"
        'mod a { seek!(Seek); impl Seek { pub fn go(&self) { crate::say("a.Seek.go") } } }\n'
        "mod b { pub fn run() { use c::*; let s: Option<Seek> = Some(Seek); if let Some(s) = s { s.go(); } }\n"
        '    mod c { seek!(Seek); impl Seek { pub fn go(&self) { crate::say("b.c.Seek.go"); self.on() }\n'
        '        fn on(&self) { crate::say("b.c.Seek.on") } } } }\n'
        "fn run() { b::run(); }",
        (),
    ),
    "a type parameter that stands for a reference": (
        "trait Sink<I> { fn start(&mut self, item: I); }\nstruct Framed;\n"
        'impl<I> Sink<I> for Framed { fn start(&mut self, _: I) { say("<Framed as Sink<I>>.start") } }\n'
        "fn send(f: &mut Framed, data: &[u8]) { f.start(data); }\nfn run() { send(&mut Framed, &[1]); }",
        (),
    ),
    "a trait with its argument and without": (
        "#[derive(PartialEq)] struct Kind;\nuse std::cmp::Ordering;\n"
        'impl PartialOrd for Kind { fn partial_cmp(&self, _: &Self) -> Option<Ordering> { say("<Kind as PartialOrd>.partial_cmp"); None } }\n'
        "impl PartialEq<i32> for Kind { fn eq(&self, _: &i32) -> bool { true } }\n"
        'impl PartialOrd<i32> for Kind { fn partial_cmp(&self, _: &i32) -> Option<Ordering> { say("<Kind as PartialOrd<i32>>.partial_cmp"); None } }\n'
        "fn compare(k: &Kind, raw: i32) { let _ = k.partial_cmp(&raw); }\nfn run() { compare(&Kind, 1); }",
        (),
    ),
    "in its own impl a trait needs no use": (
        "mod sealed { pub trait Addr { fn addr(&self); } }\n"
        'impl sealed::Addr for u16 { fn addr(&self) { say("<u16 as sealed.Addr>.addr") } }\n'
        'impl sealed::Addr for u8 { fn addr(&self) { say("<u8 as sealed.Addr>.addr"); let wide: u16 = 1; wide.addr(); } }\n'
        "fn run() { use sealed::Addr; let n: u8 = 1; n.addr(); }",
        (),
    ),
    "the text of a String": (
        "struct Id;\n"
        'impl From<&str> for Id { fn from(_: &str) -> Self { say("<Id as From<&str>>.from"); Id } }\n'
        'impl From<String> for Id { fn from(_: String) -> Self { say("<Id as From<String>>.from"); Id } }\n'
        "fn give(name: String) { let _ = Id::from(name.as_str()); }\nfn run() { give(String::new()); }",
        (),
    ),
    **{f"by what stands in quotes, {given}": (f"{QUOTED}fn run() {{ let _ = Id::from({given}); }}", ()) for given in LITERALS},
    **{f"by a part, {given}": (f"{OF_PARTS}fn run() {{ let _ = Id::from({given}); }}", ()) for given in PARTS},
    "by a path, not what is for a reference to the type": (
        BOXED + 'trait One { fn go(&self); }\nimpl One for &Boxed { fn go(&self) { say("<Boxed as One>.go") } }\n'
        'trait Two { fn go(&self) { say("Two.go") } }\nimpl Two for Boxed {}\nfn run() { Boxed::go(&Boxed); }',
        (),
    ),
    "by a path, not what is for a reference and stands before it": (
        BOXED + 'trait One { fn go(&self); }\nimpl One for &mut Boxed { fn go(&self) { say("<Boxed as One>.go") } }\n'
        'impl One for Boxed { fn go(&self) { say("<Boxed as One>.go#2") } }\nfn run() { Boxed::go(&Boxed); }',
        (),
    ),
    "the trait's own where the impl for another reference writes one": (
        BOXED + 'trait One { fn go(self) where Self: Sized { say("One.go") } }\nimpl One for &Boxed {}\n'
        'impl One for &mut Boxed { fn go(self) { say("<Boxed as One>.go") } }\nfn run() { let v = Boxed; (&v).go(); }',
        (),
    ),
    "by a qualified path, not what is for a reference to the type": (
        'struct Boxed;\ntrait Build { fn make() { say("Build.make") } }\nimpl Build for Boxed {}\n'
        'impl Build for &Boxed { fn make() { say("<Boxed as Build>.make") } }\nfn run() { <Boxed as Build>::make(); }',
        (),
    ),
    "by a qualified path, what is for a reference to the type": (
        'struct Boxed;\ntrait Build { fn make() { say("Build.make") } }\nimpl Build for Boxed {}\n'
        'impl Build for &Boxed { fn make() { say("<Boxed as Build>.make") } }\nfn run() { <&Boxed as Build>::make(); }',
        (),
    ),
    "a trait for the pointer before the method behind it": (
        MARK + 'impl Mark for Box<Boxed> { fn mark(&self) { say("<Box as Mark>.mark") } }\nfn run() { Box::new(Boxed).mark(); }',
        (),
    ),
    "what as_ref gives, not the trait for the pointer": (
        MARK + 'impl Mark for std::sync::Arc<Boxed> { fn mark(&self) { say("<Arc as Mark>.mark") } }\n'
        "fn run() { let shared = std::sync::Arc::new(Boxed); shared.as_ref().mark(); }",
        (),
    ),
    "what as_mut gives, not the trait for the pointer": (
        BOXED + 'trait Mark { fn mark(&mut self); }\nimpl Mark for Boxed { fn mark(&mut self) { say("<Boxed as Mark>.mark") } }\n'
        'impl Mark for Box<Boxed> { fn mark(&mut self) { say("<Box as Mark>.mark") } }\nfn run() { let mut own = Box::new(Boxed); own.as_mut().mark(); }',
        (),
    ),
    "a trait for the pointer beside one for all that have a bound": (
        "struct Boxed;\ntrait Named {}\nimpl Named for Boxed {}\ntrait One { fn go(&self); }\ntrait Two { fn go(&self); }\n"
        'impl<T: Named> One for Box<T> { fn go(&self) { say("<Box as One>.go") } }\n'
        'impl<T: Named> Two for T { fn go(&self) { say("<T as Two>.go") } }\nfn run() { Box::new(Boxed).go(); }',
        (),
    ),
    "a trait for a pointer to another type": (
        MARK
        + 'struct Other;\nimpl Mark for Box<Other> { fn mark(&self) { say("<Box as Mark>.mark") } }\nfn run() { Box::new(Boxed).mark(); }',
        (),
    ),
    "a trait for a pointer to what does not have it": (
        'struct Boxed;\nimpl Boxed { fn mark(&self) { say("Boxed.mark") } }\ntrait Far {}\ntrait Mark { fn mark(&self); }\n'
        'impl<T: Far> Mark for Box<T> { fn mark(&self) { say("<Box as Mark>.mark") } }\nfn run() { Box::new(Boxed).mark(); }',
        (),
    ),
    "behind the pointer where the trait for it takes more": (
        'struct Boxed;\nimpl Boxed { fn mark(&self) { say("Boxed.mark") } }\n'
        'mod far { pub trait Mark { fn mark(&self); } impl Mark for Box<crate::Boxed> { fn mark(&self) { crate::say("far.<Box as Mark>.mark") } } }\n'
        "fn run() { Box::new(Boxed).mark(); }",
        (),
    ),
    "a method that takes a Pin, beside an impl for Pin": (READS + "fn run() { let mut f = File; Pin::new(&mut f).poll(); }", ()),
    "a method that takes a Pin, on a list in a field": (
        READS
        + "struct Has { inner: Vec<u8> }\nimpl Has { fn go(&mut self) { Pin::new(&mut self.inner).poll() } }\nfn run() { Has { inner: vec![1] }.go(); }",
        (),
    ),
    "a method that takes a Pin, of what is for a box in it": (
        READS + "fn run() { let mut b = Box::new(File); Pin::new(&mut b).poll(); }",
        (),
    ),
    "the star of a reference": (
        'struct In;\nimpl In { fn go(&self) { say("In.go") } }\n#[derive(Default)] struct Out;\nimpl Out { fn go(&self) { say("Out.go") } }\n'
        "impl std::ops::Deref for Out { type Target = In; fn deref(&self) -> &In { &In } }\nfn run() { let mut v = Out::default(); (*&mut v).go(); }",
        (),
    ),
    "what a tuple struct is made of": (CACHE + "fn run() { Cache(1u16).probe(); }", ()),
    "what a struct is made of": (
        'struct Slot<T> { of: T }\nimpl Slot<u8> { fn probe(&self) { say("Slot.probe") } }\nimpl Slot<u16> { fn probe(&self) { say("Slot.probe#2") } }\n'
        "fn run() { let n: u16 = 1; let s = Slot { of: n }; s.probe(); }",
        (),
    ),
    "a trait for these arguments, though its own is for others": (
        'struct G<T>(T);\nimpl G<u8> { fn go(&self) { say("G.go") } }\ntrait Go { fn go(&self); }\n'
        'impl Go for G<u16> { fn go(&self) { say("<G as Go>.go") } }\nfn run() { let g: G<u16> = G(1); g.go(); }',
        (),
    ),
    "its own for some arguments, a trait's for others, and nobody says which": (
        'struct G<T>(T);\nimpl G<u8> { fn go(&self) { say("G.go") } }\ntrait Go { fn go(&self); }\n'
        'impl Go for G<u16> { fn go(&self) { say("<G as Go>.go") } }\nfn run() { let n = u16::from_str_radix("7", 16).unwrap(); G(n).go(); }',
        ("G.go",),
    ),
    "its own where the parameter has a bound of std, and nobody says what it is": (
        '#[derive(Clone)] struct A;\nstruct Cache<T> { of: T }\nimpl<T: Clone> Cache<T> { fn new(of: T) -> Self { Cache { of } } fn probe(&self) { say("Cache.probe") } }\n'
        'trait Probe { fn probe(&self); }\nimpl<T> Probe for Cache<T> { fn probe(&self) { say("<Cache as Probe>.probe") } }\nfn run() { Cache::new(A).probe(); }',
        (),
    ),
    "its own where the parameter has a bound of the project, and nobody says what it is": (
        'struct A;\ntrait Named {}\nimpl Named for A {}\nstruct Cache<T> { of: T }\nimpl<T: Named> Cache<T> { fn new(of: T) -> Self { Cache { of } } fn probe(&self) { say("Cache.probe") } }\n'
        'trait Probe { fn probe(&self); }\nimpl<T> Probe for Cache<T> { fn probe(&self) { say("<Cache as Probe>.probe") } }\nfn run() { Cache::new(A).probe(); }',
        (),
    ),
    "a trait beside the own method of a type that a macro writes": (
        "macro_rules! write { ($($i:item)*) => { $($i)* } }\nwrite! { pub struct Listener; }\n"
        'impl Listener { fn local(&self) { say("Listener.local") } }\n'
        "trait Listen { fn local(&self); fn more(&self); }\n"
        'impl Listen for Listener { fn local(&self) { say("<Listener as Listen>.local") } fn more(&self) { self.local() } }\n'
        "fn run() { Listener.more(); }",
        (),
    ),
    "in no function, of two traits of the project": (TWO + "use a::A as _;\n" + ONCE.format("X.go()"), ()),
    "in no function, of a trait of std": (WRITTEN + "use std::fmt::Write as _;\n" + ONCE.format('X.write_str("").unwrap()'), ()),
}
SAY = 'fn say(s: &str) { println!("{s}"); }\n'


def _program(source: str) -> str:
    return f"{SAY}{source}\nfn main() {{ run(); }}\n"


def in_no_function(source: str) -> str:
    """The same program with what `run` does as the words of a macro call at the top of the file: it belongs to the file then."""
    before, run, body = source.rpartition("\nfn run() {")
    assert run
    return f"{before}\nmacro_rules! at_the_top {{ ($($t:tt)*) => {{ const _: fn() = || {{ $($t)* }}; }} }}\nat_the_top! {{{body}\nfn run() {{}}"


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
@pytest.mark.parametrize("name", PROGRAMS)
def test_a_call_leads_to_the_method_that_runs(tmp_path: Path, name: str) -> None:
    source, beside = PROGRAMS[name]
    (tmp_path / "main.rs").write_text(_program(source))
    command = ["rustc", "--edition", "2021", "-A", "warnings", "-o", str(tmp_path / "main"), str(tmp_path / "main.rs")]
    subprocess.run(command, check=True, timeout=60)
    ran = set(subprocess.run([str(tmp_path / "main")], capture_output=True, text=True, check=True).stdout.splitlines())
    methods = {re.escape(m) for m in re.findall(r'say\("(.*?)"\)', source)}
    for where, asked in {"in a function": source, "in none": in_no_function(source)}.items():
        manifest = '[package]\nname = "t"\nversion = "0.1.0"\n'
        graph = build_graph(tmp_path / where, {"Cargo.toml": manifest, "src/main.rs": _program(asked)})
        links = {
            e.target_id.split(":", 1)[1].rsplit(":", 1)[0]: e.confidence
            for e in graph.get_edges(edge_type=EdgeType.CALLS)
            if re.fullmatch("|".join(methods), e.target_id.split(":", 1)[1].rsplit(":", 1)[0])
        }
        assert set(links) == ran | set(beside), where
        assert all((confidence <= MAY_RUN) == bool(beside) for confidence in links.values()), (where, links)


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
def test_the_traits_of_the_prelude_are_those_of_rustc(tmp_path: Path) -> None:
    names = [*sorted(rust_calls._PRELUDE_TRAITS), "Display"]
    (tmp_path / "lib.rs").write_text("".join(f"pub fn f{i}<T: {name}>() {{}}\n" for i, name in enumerate(names)))
    command = [
        "rustc",
        "--edition",
        "2024",
        "--crate-type",
        "lib",
        "--emit",
        "metadata",
        "--out-dir",
        str(tmp_path),
        str(tmp_path / "lib.rs"),
    ]
    said = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False).stderr
    assert re.findall(r"cannot find trait `(\w+)`", said) == ["Display"]


@pytest.mark.parametrize(
    ("impls", "given", "takes"),
    [(QUOTED, *each) for each in LITERALS.items()] + [(OF_PARTS, *each) for each in PARTS.items()],
    ids=[*LITERALS, *PARTS],
)
def test_what_is_given_says_which_impl_is_meant(tmp_path: Path, impls: str, given: str, takes: str) -> None:
    """The same without a compiler."""
    source = _program(f"{impls}fn run() {{ let _ = Id::from({given}); }}\n")
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/main.rs": source})
    calls = {(e.target_id, e.confidence) for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "src/main.rs:run:Function"}
    assert calls == {(f"src/main.rs:<Id as From<{takes}>>.from:Method", 1.0)}


def test_a_variant_that_a_macro_writes_is_likely_of_its_type(tmp_path: Path) -> None:
    source = "macro_rules! codes { ($name:ident { $($v:ident),* }) => { pub enum $name { $($v),* } } }\ncodes!(Code { A, B });\n"
    source += "impl Code { fn go(&self) {} }\nfn run() { Code::A.go(); }\n"
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/main.rs": _program(source)})
    found = {(e.source_id, e.confidence) for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id == "src/main.rs:Code.go:Method"}
    assert found == {("src/main.rs:run:Function", MAY_RUN)}


def test_an_impl_of_a_hidden_type_in_another_file_is_possible(tmp_path: Path) -> None:
    source = (
        "macro_rules! hide { ($name:ident) => { pub struct $name; } }\nmacro_rules! brings { ($name:ident) => { use crate::a::$name; } }\n"
    )
    source += "mod a { hide!(Core); impl Core { pub fn go(&self) {} } }\nmod b { brings!(Core); impl Core { pub fn on(&self) { self.go(); } } }\nfn run() {}\n"
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/main.rs": _program(source)})
    found = {
        (e.source_id, e.target_id, e.confidence)
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.target_id.endswith("Core.go:Method")
    }
    assert found == {("src/main.rs:b.Core.on:Method", "src/main.rs:a.Core.go:Method", MAY_RUN)}


def _impls_of_one_trait(size: int) -> str:
    each = "struct X{0};\nimpl Take<X{0}> for A {{ fn take(&self, _: X{0}) {{}} }}\nfn f{0}(a: &A) {{ a.take(X{0}); }}\n"
    return "struct A;\ntrait Take<X> { fn take(&self, x: X); }\n" + "".join(each.format(i) for i in range(size))


def _impls_of_one_type(size: int) -> str:
    each = "struct X{0};\nimpl Cache<X{0}> {{ fn probe(&self) {{}} }}\nfn f{0}(c: &Cache<X{0}>) {{ c.probe(); }}\n"
    return "struct Cache<T>(T);\n" + "".join(each.format(i) for i in range(size))


@pytest.mark.parametrize("program", [_impls_of_one_trait, _impls_of_one_type], ids=lambda f: f.__name__[1:])
def test_what_an_impl_writes_is_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program) -> None:
    read: dict[int, int] = {}
    ty_text = rust_calls.CallTracer.ty_text
    for size in (20, 40):
        read[size] = 0

        def counted(self: rust_calls.CallTracer, text: str | None, scope: rust_calls.Scope, size: int = size) -> rust_calls.Ty | None:
            read[size] += 1
            return ty_text(self, text, scope)

        monkeypatch.setattr(rust_calls.CallTracer, "ty_text", counted)
        graph = build_graph(
            tmp_path / str(size),
            {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/main.rs": program(size) + "fn main() {}\n"},
        )
        assert len(list(graph.get_edges(edge_type=EdgeType.CALLS))) == size
    assert read[40] < 2.2 * read[20]


VEC_LOOPS = """\
mod data {
    #[derive(Clone, Copy)]
    pub struct Doc;
    impl Doc {
        pub fn new() -> Self { Self }
        pub fn weight(&self) -> u32 { 4 }
    }
    pub struct Other;
    impl Other { pub fn weight(&self) -> u32 { 9 } }
}

fn qualified() {
    for doc in std::vec![data::Doc::new(), data::Doc::new()] {
        assert_eq!(doc.weight(), 4);
    }
}
fn local_tail() {
    for doc in {
        use crate::data::*;
        let value = Doc::new();
        vec![value]
    } {
        assert_eq!(doc.weight(), 4);
    }
}
fn repeated() {
    use crate::data::Doc;
    let value = Doc::new();
    for doc in vec![value; 2] {
        assert_eq!(doc.weight(), 4);
    }
}
fn renamed() {
    use std::vec as collect_docs;
    for doc in collect_docs![data::Doc::new()] {
        assert_eq!(doc.weight(), 4);
    }
}
fn declared() {
    let docs: Vec<data::Doc> = vec![];
    for doc in docs { assert_eq!(doc.weight(), 4); }
}
fn shadowed() {
    macro_rules! vec { ($value:expr) => { [data::Other] }; }
    for doc in vec![data::Doc::new()] {
        assert_eq!(doc.weight(), 9);
    }
}
fn mixed(first: &mut data::Doc, second: &data::Doc) {
    for doc in vec![first, second] {
        assert_eq!(doc.weight(), 4);
    }
}
fn main() {
    let mut first = data::Doc::new();
    qualified();
    local_tail();
    repeated();
    renamed();
    declared();
    shadowed();
    mixed(&mut first, &data::Doc::new());
}
"""


def test_vec_loop_uses_the_elements_of_the_standard_macro(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/main.rs": VEC_LOOPS,
        },
    )
    actual = {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith(".weight:Method")}
    assert actual == {
        (f"src/main.rs:{name}:Function", "src/main.rs:data.Doc.weight:Method")
        for name in ("qualified", "local_tail", "repeated", "renamed", "declared")
    }


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
def test_vec_loop_fixture_compiles_and_runs(tmp_path: Path) -> None:
    source = tmp_path / "main.rs"
    source.write_text(VEC_LOOPS)
    executable = tmp_path / "main"
    subprocess.run(["rustc", "--edition", "2021", "-o", str(executable), str(source)], check=True, timeout=60)
    subprocess.run([str(executable)], check=True, timeout=10)
