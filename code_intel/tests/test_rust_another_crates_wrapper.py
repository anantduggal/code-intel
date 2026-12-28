"""A value in a wrapper of another crate: actix's `web::Data<App>`, axum's `State<App>`, once_cell's `Lazy<App>`. Nobody reads that crate, so what stands
behind the wrapper is likely and no more (`?`), as for a wrapper that is taken apart. So is a method that the project gives the wrapper itself, for it
can have one of that name (test_rust_own_methods.py has the same with the crate's source there)."""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_rust_plugin import _calls

# Each function's calls behind it.
CODE = """\
use std::{pin::Pin, sync::{Arc, Mutex}};
pub struct App { pub db: Db }
impl App {
    pub fn pool(&self) -> &Db { &self.db }
    pub fn add(&self, n: u8) -> u8 { n }
    pub fn send(&self) -> u8 { 2 }
    pub fn lock(&self) -> u8 { 3 }
    pub fn into_inner(self) -> Db { self.db }
    pub fn shared(self: Arc<Self>) -> u8 { 4 }
}
#[derive(Clone, Copy)]
pub struct Key;
impl Key { pub fn id(self) -> u8 { 5 } }
pub struct Db;
impl Db { pub fn run(&self) -> u8 { 2 } }
pub static CONFIG: web::Lazy<App> = web::Lazy::new(|| App { db: Db });
pub static OLDER: web::Lazy<App, fn() -> App> = web::Lazy::new(|| App { db: Db });
type Users<'a> = &'a web::State<Arc<App>>;
pub fn by_value(s: web::State<App>) -> u8 { s.add(1) }  // App.add?
pub fn by_reference(s: &web::State<App>) -> u8 { s.add(1) }  // App.add?
pub fn of_an_arc(s: web::State<Arc<App>>) -> u8 { s.add(1) }  // App.add?
pub fn of_an_arc_by_reference(s: &web::State<Arc<App>>) -> u8 { s.add(1) }  // App.add?
pub fn by_another_name(s: Users<'_>) -> u8 { s.add(1) }  // App.add?
pub fn of_a_mutex(s: web::State<Mutex<App>>) -> u8 { s.lock().unwrap().add(1) }  // App.add?
pub fn in_an_arc(s: Arc<web::State<App>>) -> u8 { s.add(1) }  // App.add?
pub fn what_a_call_gives(s: web::State<App>) -> u8 { s.pool().run() }  // App.pool? Db.run?
pub fn a_field(s: web::State<App>) -> u8 { s.db.run() }  // Db.run?
pub fn its_own_field(s: web::State<App>) -> u8 { s.0.add(1) }  // App.add?
pub fn with_a_lifetime(s: web::Held<'_, App>) -> u8 { s.add(1) }  // App.add?
pub struct Other;
impl Other { pub fn run(&self) -> u8 { 6 } }
pub fn global() -> u8 { CONFIG.add(1) }  // App.add?
pub fn global_with_its_function() -> u8 { OLDER.add(1) }  // App.add?
pub fn taken_by_a_star(s: web::State<App>) -> u8 { (*s).add(1) }  // App.add?
pub fn in_a_closure(s: web::State<App>) -> u8 { let f = |n: u8| n + s.add(1); f(1) }  // App.add?
pub trait Act { type Of; fn act(&self, s: &web::State<Self::Of>) -> u8; }
pub struct Ban;
impl Act for Ban { type Of = App; fn act(&self, s: &web::State<Self::Of>) -> u8 { s.add(1) } }
pub trait Names { fn named(&self) -> u8; }
impl Names for web::State<App> { fn named(&self) -> u8 { 1 } }
pub fn a_trait_for_it(s: &web::State<App>) -> u8 { s.named() }  // <State as Names>.named?
pub fn sure_beside_it(s: web::State<App>, app: App) -> u8 { drop(s); app.add(1) }  // App.add
pub fn other_arguments(s: &web::Sender<App>, one: App) { s.send(one); }  //
pub fn takes_the_value(s: web::State<App>) -> u8 { s.into_inner().run() }  //
pub fn takes_the_arc(s: web::State<Arc<App>>) -> u8 { s.0.clone().shared() }  // App.shared?
pub fn copies_the_value(s: web::State<Key>) -> u8 { s.id() }  // Key.id?
pub fn of_std(s: &Mutex<App>) -> bool { s.lock().is_ok() }  //
pub fn two_of_them(s: &web::Two<App, Db>) -> u8 { s.add(1) }  //
macro_rules! part { ($of:expr) => { $of }; }
pub trait Out { fn push(self: Pin<&mut Self>) -> u8; fn left(&self) -> u8; }
impl Out for Db { fn push(self: Pin<&mut Self>) -> u8 { 7 } fn left(&self) -> u8 { 8 } }
impl<P: std::ops::DerefMut<Target: Out>> Out for Pin<P> { fn push(self: Pin<&mut Self>) -> u8 { 9 } fn left(&self) -> u8 { 10 } }
impl Out for Arc<Db> { fn push(self: Pin<&mut Self>) -> u8 { 11 } fn left(&self) -> u8 { 12 } }
pub fn a_pointer_to_a_value_passed_through_a_macro(db: &mut Db) -> u8 { let db = part!(db); Pin::new(&mut *db).push() }  // part! <Db as Out>.push
pub fn a_star_before_one(db: Db) -> u8 { let db = Arc::new(part!(db)); (*db).left() }  // part! <Db as Out>.left
"""
WEB = """
pub mod web {
    use std::{cell::UnsafeCell, marker::PhantomData, ops::Deref};
    pub struct State<T>(pub T);
    impl<T> Deref for State<T> { type Target = T; fn deref(&self) -> &T { &self.0 } }
    impl State<super::App> { pub fn into_inner(self) -> super::Other { super::Other } }
    pub struct Held<'r, T>(&'r T);
    impl<T> Deref for Held<'_, T> { type Target = T; fn deref(&self) -> &T { self.0 } }
    pub struct Lazy<T, F = fn() -> T>(UnsafeCell<Option<T>>, F);
    unsafe impl<T, F> Sync for Lazy<T, F> {}
    impl<T, F> Lazy<T, F> { pub const fn new(f: F) -> Self { Lazy(UnsafeCell::new(None), f) } }
    impl<T, F> Deref for Lazy<T, F> { type Target = T; fn deref(&self) -> &T { unsafe { (*self.0.get()).as_ref().unwrap() } } }
    pub struct Sender<T>(pub PhantomData<T>);
    impl<T> Sender<T> { pub fn send(&self, _: T) {} }
    pub struct Two<T, U>(pub PhantomData<(T, U)>);
    impl<T, U> Two<T, U> { pub fn add(&self, n: u8) -> u8 { n } }
}
"""


@pytest.fixture(scope="module")
def calls(tmp_path_factory: pytest.TempPathFactory) -> set[tuple[str, str]]:
    root = tmp_path_factory.mktemp("wrapper")
    if rustc := shutil.which("rustc"):
        (root / "judge.rs").write_text(CODE + WEB)
        subprocess.run(
            [rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(root), str(root / "judge.rs")],
            check=True,
            capture_output=True,
            timeout=60,
        )
    manifest = '[package]\nname = "wrapper"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nweb = "1"\n'
    graph = build_graph(root / "repo", {"Cargo.toml": manifest, "src/lib.rs": CODE})
    sure = {0.8: "", 1.0: "", 0.6: "?"}
    return {
        (source.split(":", 1)[1].rsplit(":", 1)[0], target.split(":", 1)[1].rsplit(":", 1)[0] + sure[edge.confidence])
        for (source, target), edge in _calls(graph).items()
    }


@pytest.mark.parametrize(
    ("name", "expected"),
    [(m[1], re.split(r" (?![^<>]*>)(?=[A-Z<])(?!as |Names)", m[2])) for m in re.finditer(r"^pub fn (\w+).*//[ ]*(.*?)[ ]*$", CODE, re.M)],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_who_is_called_behind_the_wrapper(calls: set[tuple[str, str]], name: str, expected: list[str]) -> None:
    assert {target for source, target in calls if source == name} == {each for each in expected if each}


def test_the_type_can_be_the_one_that_an_impl_names(calls: set[tuple[str, str]]) -> None:
    assert ("<Ban as Act>.act", "App.add?") in calls
