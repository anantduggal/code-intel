"""A file of Rust can define one path twice, mostly under two `cfg`s. The graph gives the second a number that nobody can know, so who asks for the path
is told of each version with its own users. It told of the first alone, and `impact` said that this was all."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import CallToolResult

from code_intel.cli import cli
from code_intel.explorer.app import create_mcp_server
from code_intel.tests.differential import Repo, build, stored_db_diff

pytest.importorskip("tree_sitter_rust")

ONE = """\
pub mod net;
pub mod short { pub use crate::pick; }
#[cfg(unix)]
pub struct Handle { pub fd: i32, pub size: u8 }
#[cfg(unix)]
impl Handle { pub fn new() -> Handle { Handle { fd: 1, size: 1 } } }
#[cfg(unix)]
pub fn pick() -> u8 { 1 }
#[cfg(unix)]
pub fn on_unix(h: &Handle) -> u8 { Handle::new(); pick() + h.size + once() }
pub fn once() -> u8 { 3 }
"""
OTHER = """\
#[cfg(windows)]
pub struct Handle { pub raw: u64, pub size: u8 }
#[cfg(windows)]
impl Handle { pub fn new() -> Handle { Handle { raw: 1, size: 1 } } }
#[cfg(windows)]
pub fn pick() -> u8 { 2 }
#[cfg(windows)]
pub fn on_windows(h: &Handle) -> u8 { Handle::new(); pick() + h.size + once() }
"""
FILES = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": ONE + OTHER,
    "src/net.rs": "pub struct Handle { pub port: u16 }\nimpl Handle { pub fn new() -> Handle { Handle { port: 1 } } }\npub fn dial() { Handle::new(); }\n",
    "box.ts": "export class Box {\n  get size() { return 1 }\n  set size(n: number) {}\n}\nexport function use(b: Box) { b.size = 2; return b.size }\n",
}
HERE = "src/lib.rs:"
#: What is asked for -> the two that it means.
BOTH = {
    **dict.fromkeys(("crate::Handle", "shop::Handle", "src/lib.rs:Handle"), (f"{HERE}Handle:Class", f"{HERE}Handle#2:Class")),
    **dict.fromkeys(
        ("crate::pick", "shop::pick", "shop::short::pick", "src/lib.rs:pick", "pick"), (f"{HERE}pick:Function", f"{HERE}pick#2:Function")
    ),
    **dict.fromkeys(("crate::Handle::new", "src/lib.rs:Handle.new"), (f"{HERE}Handle.new:Method", f"{HERE}Handle.new#2:Method")),
    **dict.fromkeys(("crate::Handle::size", "src/lib.rs:Handle.size"), (f"{HERE}Handle.size:Field", f"{HERE}Handle#2.size:Field")),
}
ALONE = {
    "Handle#2": f"{HERE}Handle#2:Class",
    "crate::Handle#2": f"{HERE}Handle#2:Class",
    "pick#2": f"{HERE}pick#2:Function",
    "src/lib.rs:pick#2": f"{HERE}pick#2:Function",
    "Handle.new#2": f"{HERE}Handle.new#2:Method",
    f"{HERE}pick:Function": f"{HERE}pick:Function",
    "crate::once": f"{HERE}once:Function",
    "net::Handle": "src/net.rs:Handle:Class",
    "crate::net::Handle::new": "src/net.rs:Handle.new:Method",
}


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("versions") / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("shop")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    return repo.path


def _printed(repo: Path, *asked: str) -> str:
    given = ["--repo", str(repo), "--db", str(repo / ".code-intel" / "graph.db")]
    return CliRunner().invoke(cli, [*asked, *given], env={"COLUMNS": "250"}).output


def _told(repo: Path, tool: str, symbol: str) -> str:
    answer = asyncio.run(create_mcp_server(repo / ".code-intel" / "graph.db", repo_path=repo).call_tool(tool, {"symbol": symbol}))
    blocks = answer.content if isinstance(answer, CallToolResult) else answer[0] if isinstance(answer, tuple) else answer
    return "".join(getattr(block, "text", "") for block in blocks)


@pytest.mark.parametrize("asked", BOTH)
def test_each_version_is_named_with_its_own_users(shop: Path, asked: str) -> None:
    of_a_type = BOTH[asked][0].endswith(":Class")  # the graph has the methods of both versions at the first one
    for command in ("callers", "impact"):
        said = json.loads(_printed(shop, command, asked, "--json"))
        both = [said, *said["versions"]]
        assert tuple(each["symbol"]["id"] for each in both) == BOTH[asked], command
        rows = [each["callers"] if command == "callers" else each["tiers"]["will_break"] for each in both]
        users = [{row["name"] for row in some} & {"on_unix", "on_windows"} for some in rows]
        assert users == [{"on_unix"}, {"on_windows"}] or (of_a_type and {"on_unix", "on_windows"} == users[0] | users[1]), command
        for text in (_printed(shop, command, asked), _told(shop, command, asked)):
            assert "on_unix" in text and "on_windows" in text, (command, text)
            assert not re.search(r"Not it: .*(?:Handle|pick)(?:#2)?(?:\.\w+)?(?:#2)? \[src/lib\.rs\]", text), (command, text)
    about = _told(shop, "context", asked)
    for each in ("pub fd", "pub raw") if of_a_type else ("on_unix", "on_windows"):  # of a type its code: the users stand at its methods
        assert each in about, each
    assert "Call again" not in about


@pytest.mark.parametrize("asked", ALONE)
def test_a_number_an_id_and_what_stands_once_mean_one(shop: Path, asked: str) -> None:
    for command in ("callers", "impact"):
        said = json.loads(_printed(shop, command, asked, "--json"))
        assert said["symbol"]["id"] == ALONE[asked] and "versions" not in said, command
        assert "names 2" not in _told(shop, command, asked)


CLOCK = """\
#[cfg(unix)]
pub fn now() -> u8 { 1 }
#[cfg(windows)]
pub fn now() -> u8 { 2 }
pub struct Clock { pub age: u8 }
impl Clock {
    pub fn now(&self) -> u8 { now() }
    #[cfg(unix)]
    pub fn age(&self) -> u8 { self.age }
    #[cfg(windows)]
    pub fn age(&self) -> u8 { self.age + 1 }
}
pub fn asks(c: &Clock) -> u8 { c.now() + c.age() }
"""


def test_the_versions_of_the_best_one_are_told_where_another_has_the_name(tmp_path: Path) -> None:
    """`src/clock.rs:now` is the function, before the method `Clock.now`, also where the file has the function twice."""
    repo = Repo(tmp_path / "repo")
    for path, text in {"Cargo.toml": FILES["Cargo.toml"], "src/lib.rs": "pub mod clock;\n", "src/clock.rs": CLOCK}.items():
        repo.write(path, text)
    repo.commit("clock")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    here = "src/clock.rs:"
    for command in ("callers", "impact"):
        said = json.loads(_printed(repo.path, command, f"{here}now", "--json"))
        assert [each["symbol"]["id"] for each in (said, *said["versions"])] == [f"{here}now:Function", f"{here}now#2:Function"], command
        for number, meant in ((1, "now"), (2, "now#2")):
            assert (
                json.loads(_printed(repo.path, command, f"{here}now", "--json", "--pick", str(number)))["symbol"]["id"]
                == f"{here}{meant}:Function"
            )
        said = json.loads(_printed(repo.path, command, "Clock.age", "--json"))  # a method twice, and the field of its name
        assert [each["symbol"]["id"] for each in (said, *said["versions"])] == [f"{here}Clock.age:Method", f"{here}Clock.age#2:Method"], (
            command
        )
        assert [each["symbol"]["id"] for each in said["fields"]] == [f"{here}Clock.age:Field"], command
        told = _told(repo.path, command, "Clock.age")
        assert all(f"[src/clock.rs:{line}]" in told for line in (5, 9, 11)), (command, told)
    about = _told(repo.path, "context", "Clock.age")
    assert all(each in about for each in ("{ self.age }", "{ self.age + 1 }", "pub age: u8")), about


def test_a_pick_counts_the_list_that_is_shown(tmp_path: Path) -> None:
    """The version of the tests ranks behind a method of the name, which is not in the list."""
    lib = """\
#[cfg(not(test))] pub fn now() {}
#[cfg(test)] pub fn now() {}
pub struct Clock;
impl Clock { pub fn now(&self) {} }
pub fn ask(c: &Clock) { now(); c.now() }
"""
    repo = Repo(tmp_path / "repo")
    for path, text in {"Cargo.toml": FILES["Cargo.toml"], "src/lib.rs": lib}.items():
        repo.write(path, text)
    repo.commit("a test version")
    build(repo.path, repo.path / ".code-intel" / "graph.db", incremental=False)
    text = _printed(repo.path, "sites", "now")
    assert "names 2 symbols" in text and "Clock.now" not in text, text
    picked = [json.loads(_printed(repo.path, "callers", "now", "--json", "--pick", str(n)))["symbol"]["id"] for n in (1, 2, 3)]
    assert picked == ["src/lib.rs:now:Function", "src/lib.rs:now#2:Function", "src/lib.rs:Clock.now:Method"]


def test_types_of_two_modules_are_still_two_symbols(shop: Path) -> None:
    for asked, kind in (("Handle", "Class"), ("Handle::new", "Method")):
        said = json.loads(_printed(shop, "callers", asked, "--json"))
        assert len(said["candidates"]) == 3 and {each["kind"] for each in said["candidates"]} == {kind}
    assert "names 2 symbols" in _printed(shop, "sites", "crate::pick")  # it is about one symbol, and does not take the first unasked


def test_a_getter_and_a_setter_of_typescript_are_answered_as_before(shop: Path) -> None:
    said = json.loads(_printed(shop, "callers", "box.ts:Box.size", "--json"))
    assert said["symbol"]["id"] == "box.ts:Box.size:Method" and "versions" not in said


def test_an_update_that_brings_or_takes_the_second_version_answers_as_a_whole_build(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "repo" / ".code-intel" / "graph.db"
    for path, text in (FILES | {"src/lib.rs": ONE}).items():
        repo.write(path, text)
    repo.commit("one")
    build(repo.path, db, incremental=False)
    for n, (text, more) in enumerate(((ONE + OTHER, 1), (ONE, 0), (OTHER + ONE, 1))):
        repo.write("src/lib.rs", text)
        repo.commit(str(n))
        build(repo.path, db, incremental=True)
        build(repo.path, tmp_path / f"{n}.db", incremental=False)
        assert not stored_db_diff(db, tmp_path / f"{n}.db")
        said = json.loads(_printed(repo.path, "callers", "crate::pick", "--json"))
        assert len(said.get("versions", ())) == more
        assert {row["name"] for each in (said, *said.get("versions", ())) for row in each["callers"]} == {"on_unix", "on_windows"} - (
            set() if more else {"on_windows"}
        )
