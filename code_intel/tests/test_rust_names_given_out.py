"""A path through a name that a module gives out finds what the compiler finds under it: `pub use inner::Price` makes `shop_core::Price` of
`shop_core::inner::Price`. Asked of the server and of the command. rustc has accepted each path that finds something and refused the others."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import GIVES_OUT
from code_intel.db import GraphStore
from code_intel.tests.test_symbols_by_their_path import by_command, by_server
from code_intel.tests.test_ts_update_equals_fresh import _kept_and_fresh

_PACKAGE = '[package]\nname = "{}"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\n{}'
FILES = {
    "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["app", "shop", "shop-core"]\n',
    "app/Cargo.toml": _PACKAGE.format("app", 'shop = { path = "../shop" }\nshop-core = { path = "../shop-core" }\n'),
    "app/src/main.rs": "fn main() {\n    shop::Price::new();\n}\n",
    # it gives out another crate of the workspace, which it calls by a name of its own
    "shop/Cargo.toml": _PACKAGE.format("shop", 'core_api = { package = "shop-core", path = "../shop-core" }\n'),
    "shop/src/lib.rs": "pub use core_api::{inner, Price};\npub use core_api::prelude::*;\n",
    "shop-core/Cargo.toml": _PACKAGE.format("shop-core", ""),
    "shop-core/src/lib.rs": """mod hidden;
pub mod inner;

pub use inner::Price;
pub use inner::total as sum;
pub use inner as api;
pub use inner::State::*;
pub use hidden::*;
pub(crate) use inner::total as inside;
use inner::Bag as Sack;

pub mod prelude {
    pub use crate::inner::*;
    pub use crate::join::join;
}

pub mod join {
    pub fn join() -> u32 { crate::inside() + crate::mine() }
}

pub mod one {
    pub mod two {
        pub use super::*;
        pub fn same() -> u32 { 3 }
    }
    pub mod same {}
    pub use two::*;
}

#[cfg(unix)]
#[path = "unix.rs"]
mod sys;
#[cfg(windows)]
#[path = "windows.rs"]
mod sys;
pub use sys::handle;

pub mod lines {
    #[cfg(unix)]
    pub mod unix { pub fn open() -> u32 { 1 } }
    #[cfg(windows)]
    pub mod windows { pub fn open() -> u32 { 2 } }
    #[cfg(unix)]
    pub use unix::open;
    #[cfg(windows)]
    pub use windows::open;
}

pub mod globs {
    #[cfg(unix)]
    pub mod unix { pub fn open() -> u32 { 1 } }
    #[cfg(windows)]
    pub mod windows { pub fn open() -> u32 { 2 } }
    #[cfg(unix)]
    pub use unix::*;
    #[cfg(windows)]
    pub use windows::*;
}

pub mod renamed {
    #[cfg(unix)]
    pub mod unix { pub fn open() -> u32 { 1 } }
    #[cfg(windows)]
    pub mod windows { pub fn open() -> u32 { 2 } }
    #[cfg(unix)]
    use unix as imp;
    #[cfg(windows)]
    use windows as imp;
    pub use imp::open;
}

pub mod whole {
    #[cfg(unix)]
    pub mod unix { pub fn open() -> u32 { 1 } }
    #[cfg(windows)]
    pub mod windows { pub fn open() -> u32 { 2 } }
    #[cfg(unix)]
    pub use unix as sys;
    #[cfg(windows)]
    pub use windows as sys;
}

pub mod left {
    pub use super::right::*;
    pub fn west() -> u32 { 1 }
}

pub mod right {
    pub use super::left::*;
    pub fn east() -> u32 { crate::Sack::open(2).t }
}
""",
    "shop-core/src/unix.rs": "pub fn handle() -> u32 { 1 }\n",
    "shop-core/src/windows.rs": "pub fn handle() -> u32 { 2 }\n",
    "shop-core/src/hidden.rs": "pub fn shown() -> u32 { secret() }\nfn secret() -> u32 { 1 }\npub(crate) fn mine() -> u32 { 1 }\n",
    "shop-core/src/inner.rs": """pub trait Rated {
    fn rated(&self) -> u32;
    fn twice(&self) -> u32 { self.rated() * 2 }
}

pub struct Price { pub r: u32 }

impl Price {
    pub fn new() -> Self { Price { r: 1 } }
}

impl Rated for Price {
    fn rated(&self) -> u32 { self.r }
}

pub struct Bag<T> { pub t: T }

impl<T> Bag<T> {
    pub fn open(t: T) -> Self { Bag { t } }
}

pub enum State { Open, Shut, Moved { by: u32 } }

impl State {
    pub fn first() -> Self { State::Open }
}

#[macro_export]
macro_rules! priced { () => { 1 } }

pub fn total() -> u32 { 1 }
""",
}
INNER, LIB = "shop-core/src/inner.rs", "shop-core/src/lib.rs"
PRICE, NEW, STATE, TOTAL = f"{INNER}:Price:Class", f"{INNER}:Price.new:Method", f"{INNER}:State:Enum", f"{INNER}:total:Function"
#: path -> what stands there, as code of another crate writes it
OUTSIDE = {
    "shop_core::Price": PRICE,
    "shop_core::Price::new": NEW,
    "shop_core::Price::rated": f"{INNER}:<Price as Rated>.rated:Method",
    "shop_core::Price::twice": f"{INNER}:Rated.twice:Method",
    "<shop_core::Price as shop_core::prelude::Rated>::rated": f"{INNER}:<Price as Rated>.rated:Method",
    "shop_core::prelude::Price::new": NEW,
    "shop_core::prelude::Bag::<u8>::open": f"{INNER}:Bag.open:Method",
    "shop_core::sum": TOTAL,
    "shop_core::api::total": TOTAL,
    "shop_core::api::Price::new": NEW,
    "shop_core::inner::State::Open": STATE,
    "shop_core::prelude::State::Shut": STATE,
    "shop_core::prelude::State::first": f"{INNER}:State.first:Method",
    "shop_core::Shut": STATE,  # ``pub use inner::State::*``
    "shop_core::shown": "shop-core/src/hidden.rs:shown:Function",
    "shop_core::prelude::join": f"{LIB}:join.join:Function",  # a module has that name, too
    "shop_core::left::east": f"{LIB}:right.east:Function",  # each of the two gives out all of the other one
    "shop_core::right::west": f"{LIB}:left.west:Function",
    "shop_core::one::same": f"{LIB}:one.two.same:Function",  # not the module of that name
    "shop_core::priced!": f"{INNER}:priced!:Function",
    "shop::Price::new": NEW,  # through two crates
    "shop::inner::total": TOTAL,
    "shop::State::Open": STATE,
    "shop::join": f"{LIB}:join.join:Function",
}
#: the same with only the last names of it, or inside its own crate
INSIDE = {
    "prelude::Price::new": NEW,
    "State::Open": STATE,
    "State::Moved": STATE,
    "crate::Price::new": NEW,
    "crate::prelude::Price": PRICE,
    "crate::inside": TOTAL,  # ``pub(crate) use``
    "crate::mine": "shop-core/src/hidden.rs:mine:Function",
    "core_api::Price::new": NEW,  # the name that Cargo.toml gives the crate
    "core_api::inner::total": TOTAL,
    "shop_core.Price.new": NEW,
}
REFUSED = [
    "shop_core::inside",
    "shop_core::Sack",  # a private `use`
    "shop_core::secret",
    "shop_core::mine",
    "shop_core::Bag",
    "shop_core::api::Shut",
    "shop_core::inner::State::Gone",
    "shop::sum",
    "shop::left::east",
    "crate::core_api::Price",
]


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("given")
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    result = CliRunner().invoke(cli, ["build", "--repo", str(root), "--db", str(root / "graph.db")])
    assert result.exit_code == 0, result.output
    return root


@pytest.mark.parametrize(("path", "found"), [*OUTSIDE.items(), *INSIDE.items()])
def test_a_path_through_a_name_that_is_given_out(shop: Path, path: str, found: str) -> None:
    symbol = json.loads(by_command(shop, path)).get("symbol")
    assert symbol is not None and symbol["id"] == found
    assert f"**File:** {symbol['file_path']}:{symbol['start_line']}\n" in by_server(shop, path)


@pytest.mark.parametrize(
    ("path", "each"),
    [
        ("shop_core::handle", "shop-core/src/{}.rs:handle:Function"),
        ("shop_core::lines::open", LIB + ":lines.{}.open:Function"),
        ("shop_core::globs::open", LIB + ":globs.{}.open:Function"),
        ("shop_core::renamed::open", LIB + ":renamed.{}.open:Function"),
        ("shop_core::whole::sys::open", LIB + ":whole.{}.open:Function"),
    ],
)
def test_a_name_that_is_another_one_under_another_cfg_leads_to_each(shop: Path, path: str, each: str) -> None:
    for told in (by_server(shop, path), by_command(shop, path)):
        assert all(each.format(system) in told for system in ("unix", "windows"))


@pytest.mark.parametrize("path", REFUSED)
def test_a_path_that_the_compiler_refuses_finds_nothing(shop: Path, path: str) -> None:
    assert "No symbol named" in by_server(shop, path) and "No symbol named" in by_command(shop, path)


def test_an_update_gives_out_what_a_fresh_build_does(tmp_path: Path) -> None:
    lib = FILES[LIB]
    steps = [
        lambda web: web.write(LIB, lib.replace("pub use inner::Price;\n", "")),
        lambda web: web.write(LIB, lib + "pub use inner::Bag;\n"),
        lambda web: web.write(INNER, FILES[INNER].replace("Shut", "Closed") + "\npub fn more() -> u32 { 2 }\n"),  # what others give out
        lambda web: web.write("shop/Cargo.toml", FILES["shop/Cargo.toml"].replace("core_api", "core_two")),
    ]
    for _, updated, fresh in _kept_and_fresh(tmp_path, "its own", FILES, steps):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))


def test_a_path_that_nobody_knows_reads_the_files_that_give_names_out_alone(shop: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked, query = list[str](), GraphStore.query

    def noted(self: GraphStore, sql: str, parameters: Any = None) -> list[tuple[Any, ...]]:
        if GIVES_OUT in sql:
            asked.extend(step for *_, step in query(self, f"EXPLAIN QUERY PLAN {sql}", parameters))
        return query(self, sql, parameters)

    monkeypatch.setattr(GraphStore, "query", noted)
    assert "No symbol named" in by_command(shop, "shop_core::Nobody")
    assert asked and all("files_that_give_names_out" in step for step in asked if "CodeNode" in step), asked
