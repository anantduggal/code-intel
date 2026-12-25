"""A path finds the symbol that the compiler finds under it, asked of the server and of the command: `Price::rated`, as rustc writes it."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import CallToolResult

from code_intel.cli import cli
from code_intel.explorer.app import create_mcp_server

FILES = {
    "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["app", "shop-core"]\n',
    "app/Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nshop-core = { path = "../shop-core" }\n',
    "app/src/main.rs": """mod cart;

fn main() {
    cart::pay();
}
""",
    "app/src/cart.rs": """use shop_core::inner::{Bag, Price, Rated};

pub struct Till;

impl Till {
    pub fn open() -> Self { Till }
}

pub fn total() -> u32 { 2 }

pub fn pay() -> u32 {
    let price = Price::new();
    Bag::<u8>::open(1);
    Till::open();
    <Price as Rated>::rated(&price) + Price::rated(&price) + Price::twice(&price) + price.rate() + total() + shop_core::inner::total()
}
""",
    "shop-core/Cargo.toml": '[package]\nname = "shop-core"\nversion = "0.1.0"\nedition = "2021"\n',
    "shop-core/src/lib.rs": "pub mod inner;\n",
    "shop-core/src/inner.rs": """pub trait Rated {
    fn rated(&self) -> u32;
    fn twice(&self) -> u32 { self.rated() * 2 }
}

pub trait Named {
    fn rated(&self) -> u32;
}

pub struct Price { pub r: u32 }

impl Price {
    pub fn new() -> Self { Price { r: 1 } }
    pub fn rate(&self) -> u32 { self.r }
}

impl Rated for Price {
    fn rated(&self) -> u32 { self.r }
}

pub struct Bag<T> { pub t: T }

impl<T> Bag<T> {
    pub fn open(t: T) -> Self { Bag { t } }
    pub fn rated(&self) -> u32 { 0 }
}

impl<T> Rated for Bag<T> {
    fn rated(&self) -> u32 { 1 }
}

pub struct Both;

impl Rated for Both {
    fn rated(&self) -> u32 { 1 }
}

impl Named for Both {
    fn rated(&self) -> u32 { 2 }
}

impl Both {
    #[cfg(unix)]
    pub fn system(&self) -> u32 { 1 }
    #[cfg(windows)]
    pub fn system(&self) -> u32 { 2 }
}

macro_rules! priced { () => { 1 } }

pub const MOST: u32 = 3;

pub fn total() -> u32 { 1 }
""",
    "cart.py": "class Cart:\n    def total(self):\n        return 1\n",
    "cart.ts": "export interface Basket { sum(): number }\nexport class Paper implements Basket { sum() { return 1 } }\nexport class Net implements Basket { [key: string]: any }\n",
}
INNER, CART = "shop-core/src/inner.rs", "app/src/cart.rs"


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("paths")
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    result = CliRunner().invoke(cli, ["build", "--repo", str(root), "--db", str(root / "graph.db")])
    assert result.exit_code == 0, result.output
    return root


def by_server(root: Path, symbol: str) -> str:
    asked = asyncio.run(create_mcp_server(root / "graph.db", repo_path=root).call_tool("context", {"symbol": symbol}))
    blocks = asked.content if isinstance(asked, CallToolResult) else asked[0] if isinstance(asked, tuple) else asked
    return "".join(getattr(block, "text", "") for block in blocks)


def by_command(root: Path, symbol: str) -> str:
    return CliRunner().invoke(cli, ["callers", symbol, "--json", "--db", str(root / "graph.db"), "--repo", str(root)]).output


@pytest.mark.parametrize(
    ("path", "found"),
    [
        ("Price::rate", f"{INNER}:Price.rate:Method"),
        ("inner::Price::rate", f"{INNER}:Price.rate:Method"),
        ("shop_core::inner::Price::rate", f"{INNER}:Price.rate:Method"),
        ("shop-core::inner::Price::rate", f"{INNER}:Price.rate:Method"),
        ("crate::inner::Price::rate", f"{INNER}:Price.rate:Method"),
        ("Price::new()", f"{INNER}:Price.new:Method"),
        ("shop_core::inner::total", f"{INNER}:total:Function"),
        ("crate::cart::total", f"{CART}:total:Function"),
        ("super::cart::total", f"{CART}:total:Function"),
        ("shop_core::inner::MOST", f"{INNER}:MOST:Constant"),
        ("Till::open", f"{CART}:Till.open:Method"),
        ("Bag::<u8>::open", f"{INNER}:Bag.open:Method"),
        ("Bag<T>::open", f"{INNER}:Bag.open:Method"),
        ("<Bag<u8>>::open", f"{INNER}:Bag.open:Method"),
        # a method of a trait, by the type, by the trait, and by both
        ("Price::rated", f"{INNER}:<Price as Rated>.rated:Method"),
        ("shop_core::inner::Price::rated", f"{INNER}:<Price as Rated>.rated:Method"),
        ("Price.rated", f"{INNER}:<Price as Rated>.rated:Method"),
        ("<Price as Rated>::rated", f"{INNER}:<Price as Rated>.rated:Method"),
        ("<Bag<u8> as inner::Rated>::rated", f"{INNER}:<Bag as Rated>.rated:Method"),
        ("Rated::rated", f"{INNER}:Rated.rated:Method"),
        ("Bag::rated", f"{INNER}:Bag.rated:Method"),  # its own hides the trait's
        ("Price::twice", f"{INNER}:Rated.twice:Method"),  # only the trait has a text of it
        ("crate::inner::Price::twice", f"{INNER}:Rated.twice:Method"),
        ("<Price as Rated>::twice", f"{INNER}:Rated.twice:Method"),
        ("Both::system", f"{INNER}:Both.system:Method"),
        ("Both::system#2", f"{INNER}:Both.system#2:Method"),  # as the graph calls the one for the other system
        ("inner::priced!", f"{INNER}:priced!:Function"),
        ("inner.Price::rate", f"{INNER}:Price.rate:Method"),
        ("Cart.total", "cart.py:Cart.total:Method"),
    ],
)
def test_a_path_finds_what_the_compiler_finds(shop: Path, path: str, found: str) -> None:
    symbol = json.loads(by_command(shop, path))["symbol"]
    assert symbol["id"] == found
    assert f"**File:** {symbol['file_path']}:{symbol['start_line']}\n" in by_server(shop, path)


def test_of_two_traits_both_are_named(shop: Path) -> None:
    each = [f"{INNER}:<Both as {trait}>.rated:Method" for trait in ("Named", "Rated")]
    assert all(one in told for one in each for told in (by_server(shop, "Both::rated"), by_command(shop, "Both::rated")))


@pytest.mark.parametrize(
    "path", ["crate::Price::rate", "Price::open", "cart::Price::rate", "<Price as Named>::rated", "<Price as Named>::twice", "Net.sum"]
)
def test_a_path_that_leads_nowhere_finds_nothing(shop: Path, path: str) -> None:
    assert "No symbol named" in by_server(shop, path) and "No symbol named" in by_command(shop, path)
