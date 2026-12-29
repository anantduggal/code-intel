"""Who uses a procedural macro, `seven!()`, `#[traced]`, `#[derive(Show)]`, has a link to the function that is that macro."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph, write_repo

pytest.importorskip("tree_sitter_rust")


def _package(name: str, *needs: str, more: str = "") -> str:
    uses = "".join(f'{need} = {{ path = "../{need}" }}\n' for need in needs)
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{more}[dependencies]\n{uses}'


MACROS = """\
use proc_macro::TokenStream;
#[proc_macro]
pub fn seven(_i: TokenStream) -> TokenStream { inner("7") }
#[proc_macro_attribute]
pub fn traced(_a: TokenStream, i: TokenStream) -> TokenStream { i }
#[proc_macro_derive(Show, attributes(show))]
pub fn derive_show(_i: TokenStream) -> TokenStream { inner("") }
fn inner(s: &str) -> TokenStream { s.parse().unwrap() }
"""
ONE = """\
macro_rules! cfg_on { ($($i:item)*) => { $( #[cfg(not(test))] $i )* } }
cfg_on! { pub use macros::seven as behind; }
pub use macros::{seven, traced, Show};
pub use macros::seven as sept;
pub mod deep { pub use macros::*; }
pub trait Show { fn show(&self) -> u32 { 1 } }
#[macro_export]
macro_rules! wrap { () => { $crate::seven!() } }
#[macro_export]
macro_rules! rules { () => { 5 } }
"""
TWO = "pub use one::{seven, traced, Show, sept, rules};\npub mod prelude { pub use one::*; }\n"
FN = "pub fn user() -> u32 { 1 }"
#: What is written, and who is linked to which macro there: `user` where nothing else is said.
FORMS = {
    **{f"pub fn user() -> u32 {{ {path}!() }}": "seven" for path in ("macros::seven", "one::seven", "two::seven", "one::deep::seven")},
    **{f"pub fn user() -> u32 {{ {path}!() }}": "seven" for path in ("one::sept", "one::behind", "bare::seven")},
    **{f"use {path};\npub fn user() -> u32 {{ seven!() }}": "seven" for path in ("macros::seven", "two::seven", "two::prelude::*")},
    "use two::sept;\npub fn user() -> u32 { sept!() }": "seven",
    "use one::seven as other;\npub fn user() -> u32 { other!() }": "seven",
    "pub fn user() -> u32 { use macros::seven; let x = seven!(); x }": "seven",
    'pub fn user() -> String { format!("{}", macros::seven!()) }': "seven",
    "pub const USER: u32 = macros::seven!();": "seven",
    **{f"#[{path}]\n{FN}": "traced" for path in ("macros::traced", "one::traced", "two::traced", "one::deep::traced")},
    **{f"use {path};\n#[traced]\n{FN}": "traced" for path in ("macros::traced", "two::traced", "two::prelude::*")},
    f"use one::traced as other;\n#[other]\n{FN}": "traced",
    f"#[cfg_attr(all(), macros::traced)]\n{FN}": "traced",
    f"#[inline] #[macros::traced(level = 1)]\n/// what it does\n{FN}": "traced",
    "pub struct S;\nimpl S { #[macros::traced] pub fn user(&self) {} }": "traced",
    "pub struct User;\n#[macros::traced]\nimpl User { pub fn go(&self) {} }": "traced",
    **{f"#[derive({path})]\npub struct User;": "derive_show" for path in ("macros::Show", "one::Show", "two::Show", "one::deep::Show")},
    "use macros::Show;\n#[derive(Show)]\npub enum User { A }": "derive_show",
    "use one::Show as Other;\n#[derive(Other)]\npub struct User;": "derive_show",
    "#[derive(Clone, macros::Show, Debug)]\npub struct User;": "derive_show",
    "#[derive(one::Show)]\npub struct User { #[show] pub traced: u32 }": "derive_show",
    "use one::Show;\n#[derive(Show)]\npub struct User;\nimpl Show for User {}\npub fn bound<T: Show>(t: &T) -> u32 { t.show() }": "derive_show",
    "use macros::seven;\nfn seven() -> u32 { 3 }\npub fn other() -> u32 { seven() }\npub fn user() -> u32 { seven!() }": "seven",
    "macro_rules! seven { () => { 3 } }\npub fn user() -> u32 { seven!() }": "",
    '// macros::seven!()\n/// seven!()\npub fn user() -> &\'static str { "macros::seven!()" }': "",
    "fn seven() -> u32 { 3 }\npub fn user() -> u32 { seven() }": "",
    "#[derive(Debug)]\npub struct User;\npub mod x { pub struct Debug; }": "",
}
MEMBERS = ["macros", "one", "two", "app", "bare", "old"]
FILES = {
    "Cargo.toml": f'[workspace]\nresolver = "2"\nmembers = {MEMBERS}\n'.replace("'", '"'),
    "macros/Cargo.toml": _package("macros", more="[lib]\nproc-macro = true\n"),
    "macros/src/lib.rs": MACROS,
    "bare/Cargo.toml": _package("bare", "macros"),
    "bare/src/lib.rs": "pub use macros::seven;\n",
    "one/Cargo.toml": _package("one", "macros"),
    "one/src/lib.rs": ONE,
    "two/Cargo.toml": _package("two", "one"),
    "two/src/lib.rs": TWO,
    "old/Cargo.toml": _package("old", "macros"),
    "old/src/lib.rs": "#[macro_use]\nextern crate macros;\npub mod inner { pub fn user() -> u32 { seven!() } }\n",
    "app/Cargo.toml": _package("app", "macros", "one", "two", "bare"),
    "app/src/lib.rs": "".join(f"pub mod f{i};\n" for i in range(len(FORMS))),
    **{f"app/src/f{i}.rs": f"{text}\n" for i, text in enumerate(FORMS)},
}


@pytest.fixture(scope="module")
def graph(tmp_path_factory: pytest.TempPathFactory) -> KnowledgeGraph:
    return build_graph(tmp_path_factory.mktemp("macros"), FILES)


def _users(graph: KnowledgeGraph) -> dict[str, list[tuple[str, str, int]]]:
    """By file: who uses a function of the crate of macros, which one, and the line."""
    found: dict[str, list[tuple[str, str, int]]] = {}
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        path, name, _kind = e.target_id.split(":")
        if path == "macros/src/lib.rs" and not e.source_id.startswith("macros/"):
            user = e.source_id.split(":")
            found.setdefault(user[0], []).append((user[1], name, (e.metadata or {})["call_line"]))
    return found


@pytest.mark.parametrize("number", range(len(FORMS)), ids=[text.replace("\n", " ")[:70] for text in FORMS])
def test_a_use_leads_to_the_macro_with_its_line(graph: KnowledgeGraph, number: int) -> None:
    text, macro = list(FORMS.items())[number]
    marks = ("!()", "traced", "other]", "derive(")
    line = next((n for n, line in enumerate(text.splitlines(), 1) if any(m in line for m in marks) and not line.startswith("use")), 0)
    who = next(
        word for word in ("S.user", "USER", "User", "user") if word.removeprefix("S.") in text and (word != "S.user" or "impl S" in text)
    )
    assert _users(graph).get(f"app/src/f{number}.rs", []) == ([(who, macro, line)] if macro else [])


def test_a_macro_of_the_facade_and_an_extern_crate_lead_there_too(graph: KnowledgeGraph) -> None:
    users = _users(graph)
    assert users["old/src/lib.rs"] == [("inner.user", "seven", 3)]
    assert users["one/src/lib.rs"] == [("wrap!", "seven", 8)]


def test_a_trait_of_the_name_of_a_derive_keeps_its_links(graph: KnowledgeGraph) -> None:
    links = {
        (e.type, e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in graph.iter_edges()
        if e.target_id.startswith("one/src/lib.rs:Show")
    }
    assert (EdgeType.IMPLEMENTS, "User", "Show") in links
    assert (EdgeType.CALLS, "bound", "Show.show") in links


def test_an_update_equals_a_whole_build(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("a workspace")
    db = tmp_path / "updated" / "graph.db"
    build(repo.path, db, incremental=False)
    for step, (path, text) in enumerate(
        [
            ("app/src/f0.rs", f"\n#[macros::traced]\n{FN}\n"),
            ("macros/src/lib.rs", MACROS.replace("derive(Show", "derive(Look")),
            ("one/src/lib.rs", "\n" + ONE),
        ]
    ):
        repo.write(path, text)
        repo.commit(f"step {step}")
        build(repo.path, db, incremental=True)
        fresh = tmp_path / f"fresh{step}" / "graph.db"
        build(repo.path, fresh, incremental=False)
        assert not stored_db_diff(db, fresh), step


def test_an_update_finds_new_macro_names_through_reexports(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    files = {
        **FILES,
        "one/src/lib.rs": ONE + "pub use macros::Look as Alias;\n",
        "app/src/lib.rs": FILES["app/src/lib.rs"] + "pub mod later;\n",
        "app/src/later.rs": "use one::Alias;\n#[derive(Alias)]\npub struct Local;\n#[derive(macros::Look)]\npub struct Direct;\n",
    }
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("the workspace does not yet export Look")
    updated, fresh = tmp_path / "updated/graph.db", tmp_path / "fresh/graph.db"
    build(repo.path, updated, incremental=False)
    assert "app/src/later.rs" not in _users(load(updated))

    repo.write("macros/src/lib.rs", MACROS.replace("derive(Show", "derive(Look"))
    repo.commit("rename the derive without editing any user")
    output = build(repo.path, updated, incremental=True)
    assert "files read, the links of the others taken over" in output
    assert set(_users(load(updated))["app/src/later.rs"]) == {("Local", "derive_show", 2), ("Direct", "derive_show", 4)}
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(updated, fresh)


def test_an_update_retraces_a_derive_whose_function_gains_a_cfg_twin(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    macros = MACROS.replace("#[proc_macro_derive(Show", "#[cfg(not(test))]\n#[proc_macro_derive(Show")
    files = {
        **FILES,
        "macros/src/lib.rs": macros,
        "app/src/lib.rs": "pub mod model;\n",
        "app/src/model.rs": "#[derive(two::Show)]\npub struct Model;\n",
    }
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("one function implements the derive")
    updated, fresh = tmp_path / "updated/graph.db", tmp_path / "fresh/graph.db"
    build(repo.path, updated, incremental=False)
    assert _users(load(updated))["app/src/model.rs"] == [("Model", "derive_show", 1)]

    repo.write("macros/src/lib.rs", macros + "\n#[cfg(test)]\nfn derive_show() {}\n")
    repo.commit("add a function of the same name under a different cfg")
    output = build(repo.path, updated, incremental=True)
    assert "files read, the links of the others taken over" in output
    before = load(updated)
    assert set(_users(before)["app/src/model.rs"]) == {("Model", "derive_show", 1), ("Model", "derive_show#2", 1)}
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(updated, fresh)


@pytest.mark.skipif(shutil.which("cargo") is None, reason="needs cargo")
def test_cargo_takes_the_workspace(tmp_path: Path) -> None:
    root = write_repo(tmp_path / "repo", FILES)
    command = ["cargo", "check", "-q", "--offline", "--target-dir", str(tmp_path / "target")]
    done = subprocess.run(
        command, cwd=root, capture_output=True, text=True, check=False, timeout=120, env={**os.environ, "RUSTFLAGS": "-A warnings"}
    )
    assert done.returncode == 0, done.stderr
