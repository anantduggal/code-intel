"""What an attribute macro hands out of a Rust crate is in use, though no Rust code calls it; a macro is known by its crate."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

CRATES = (
    "tauri pyo3 wasm-bindgen wasm-bindgen-test napi napi-derive uniffi cxx anchor-lang async-graphql zbus poem-openapi rocket ctor linkme "
    "tracing async-recursion actix-web clicks"
)
MANIFEST = '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n[lib]\ncrate-type = ["cdylib"]\n[dependencies]\n' + "".join(
    f'{crate} = "*"\n' for crate in CRATES.split()
)
SHOP = "struct Shop { n: i32 }\n"
PY = "use pyo3::prelude::*;\n"
GO = "fn go() -> i32 { helper() }\nfn helper() -> i32 { 1 }\n"
CDYLIB_WITH_NAPI = "#[macro_use]\nextern crate napi_derive;\nmod part;\n"


def _verdicts(root: Path, part: str, lib: str = "mod part;\n", manifest: str = MANIFEST, **more: str) -> dict[str, set[str]]:
    files = {"Cargo.toml": manifest, "src/lib.rs": lib, "src/part.rs": part, **{k.replace("__", "/") + ".rs": v for k, v in more.items()}}
    out: dict[str, set[str]] = {}
    for n in build_graph(root, files).iter_nodes():
        meta = n.metadata or {}
        if n.file_path == "src/part.rs" and n.kind.value in ("Function", "Method") and not meta.get("foreign"):
            out.setdefault(n.name.rsplit(".", 1)[-1], set()).add(meta.get("dead_detail") or meta["dead_status"])
    return out


def _facts(graph: KnowledgeGraph, node_id: str) -> dict:
    node = graph.get_node(node_id)
    assert node is not None
    return node.metadata or {}


@pytest.mark.parametrize("comment", ["// why\n", "/* why */"])
@pytest.mark.parametrize("before", [True, False])
def test_comments_inside_rust_attributes_keep_the_graph(tmp_path: Path, comment: str, before: bool) -> None:
    source = """\
#![LEADallow(dead_code)TAIL]
#[LEADinlineTAIL]
pub fn amount(r: Row) -> u32 { r.count }

#[LEADderive(Clone)TAIL]
pub struct Row {
    #[LEADallow(dead_code)TAIL]
    pub count: u32,
}

#[LEADallow(unused_macros)TAIL]
macro_rules! rows { () => { Row { count: 1 } }; }
pub fn first() -> u32 { amount(rows!()) }
"""
    written = source.replace("LEAD", comment if before else "").replace("TAIL", comment if not before else "")
    clean = source.replace("LEAD", "\n" if before and "\n" in comment else "").replace(
        "TAIL", "\n" if not before and "\n" in comment else ""
    )
    manifest = '[package]\nname = "attributes"\nversion = "0.1.0"\nedition = "2021"\n'
    expected = build_graph(tmp_path / "plain", {"Cargo.toml": manifest, "src/lib.rs": clean})
    actual = build_graph(tmp_path / "comment", {"Cargo.toml": manifest, "src/lib.rs": written})

    def rows(graph: KnowledgeGraph) -> tuple:
        nodes = {(node.id, node.kind, node.is_test, tuple((node.metadata or {}).get("cfg") or ())) for node in graph.iter_nodes()}
        edges = {(edge.type, edge.source_id, edge.target_id, edge.confidence) for edge in graph.iter_edges()}
        return nodes, edges

    assert rows(actual) == rows(expected)


@pytest.mark.parametrize(
    "part",
    [
        "#[tauri::command]\n" + GO,
        "use tauri::command;\n#[command(rename_all = \"snake_case\")]\n" + GO,
        PY + "#[pyfunction]\n" + GO,
        PY + "#[cfg_attr(feature = \"py\", doc = \"a, b\", pyfunction)]\n" + GO,
        PY + "#[cfg_attr(all(unix, feature = \"py\"), cfg_attr(not(test), pyfunction(name = \"x\")))]\n" + GO,
        PY + SHOP + "#[pymethods]\nimpl Shop { #[new]\nfn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        PY + SHOP + "#[cfg_attr(feature = \"py\", pymethods)]\nimpl Shop { fn go(&self) -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        PY + "#[pymodule]\nmod shop { use super::*;\n#[pymodule_init]\nfn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "use wasm_bindgen::prelude::*;\n" + SHOP + "#[wasm_bindgen]\nimpl Shop { pub fn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "use napi_derive::napi;\n" + SHOP + "#[napi]\nimpl Shop { #[napi(getter)]\npub fn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "#[napi_derive::module_init]\n" + GO,
        "#[uniffi::export]\n" + GO,
        SHOP + "#[uniffi::export]\nimpl Shop { fn go(&self) -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        '#[cxx::bridge]\nmod ffi { extern "Rust" { fn go() -> i32; } }\n' + GO,
        '#[cxx::bridge]\nmod ffi { extern "Rust" { type Shop; fn go(self: &Shop) -> i32; } }\n'
        + SHOP
        + "impl Shop { fn go(&self) -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        '#[cxx::bridge]\nmod ffi { extern "Rust" { type Shop; fn go(&self) -> i32; } }\n'
        + SHOP
        + "impl Shop { fn go(&self) -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        '#[cxx::bridge]\nmod ffi { extern "Rust" { #[rust_name = "go"]\nfn start() -> i32; } }\n' + GO,
        "use anchor_lang::prelude::*;\n#[program]\nmod shop { use super::*;\npub fn go(ctx: i32) -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "use async_graphql::Object;\n" + SHOP + "#[Object]\nimpl Shop { async fn go(&self) -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "use zbus::interface;\n" + SHOP + "#[interface(name = \"a.b\")]\nimpl Shop { fn go(&self) -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "use poem_openapi::OpenApi;\n"
        + SHOP
        + "#[OpenApi]\nimpl Shop { #[oai(path = \"/\", method = \"get\")]\nasync fn go(&self) -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "#[rocket::launch]\n" + GO,
        "#[ctor::ctor]\n" + GO,
        "use linkme::distributed_slice;\n#[distributed_slice(PARTS)]\n" + GO,
    ],
)  # fmt: skip
def test_what_a_macro_hands_out_is_in_use_with_what_it_calls(tmp_path: Path, part: str) -> None:
    found = _verdicts(tmp_path, part + "fn unused() -> i32 { 2 }\n")
    assert found == {"go": {"alive"}, "helper": {"alive"}, "unused": {"confirmed"}}


@pytest.mark.parametrize(
    "part",
    [
        GO,
        "#[inline]\n#[clippy::msrv = \"1.80\"]\n" + GO,
        "use tracing::instrument;\n#[instrument(skip_all)]\n" + GO,
        "#[tracing::instrument]\n" + GO,
        "use async_recursion::async_recursion;\n#[async_recursion]\nasync " + GO,
        "#[actix_web::get(\"/\")]\nasync " + GO,
        "use wasm_bindgen::prelude::*;\n" + SHOP + "#[wasm_bindgen]\nimpl Shop { fn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "use napi_derive::napi;\n" + SHOP + "#[napi]\nimpl Shop { pub fn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "use async_graphql::Object;\n" + SHOP + "#[Object]\nimpl Shop { #[graphql(skip)]\nfn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        PY + "#[pymodule]\nmod shop { use super::*;\nfn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
        "use anchor_lang::prelude::*;\n#[program]\nmod shop { pub mod inner { fn go() -> i32 { crate::part::helper() } } }\nfn helper() -> i32 { 1 }\n",
        '#[cxx::bridge]\nmod ffi { unsafe extern "C++" { fn go() -> i32; } }\n' + GO,
    ],
)  # fmt: skip
def test_what_a_macro_leaves_to_the_crate_is_as_dead_as_without_it(tmp_path: Path, part: str) -> None:
    assert _verdicts(tmp_path, part) == {"go": {"confirmed"}, "helper": {"orphaned_chain"}}


@pytest.mark.parametrize(
    "part",
    [
        "use clicks::command;\n#[command]\n" + GO,
        "#[clicks::pyfunction]\n" + GO,
        "#[command]\n" + GO,
        SHOP + "#[clicks::export]\nimpl Shop { fn go() -> i32 { helper() } }\nfn helper() -> i32 { 1 }\n",
    ],
    ids=["another crate", "by path", "from nowhere", "on the impl"],
)
def test_a_function_that_an_unknown_macro_gets_is_suspected_at_most(tmp_path: Path, part: str) -> None:
    assert _verdicts(tmp_path, part) == {"go": {"given_to_macro"}, "helper": {"alive"}}


def test_what_uses_such_a_function_counts_more_than_the_macro(tmp_path: Path) -> None:
    part = "#[clicks::command]\n" + GO + "#[no_mangle]\npub extern fn start() -> i32 { go() }\n"
    assert _verdicts(tmp_path, part) == {"go": {"alive"}, "helper": {"alive"}, "start": {"alive"}}


def test_the_reason_names_the_macro_and_its_crate(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": MANIFEST,
        "src/lib.rs": "mod part;\n",
        "src/part.rs": "#[tauri::command]\nfn a() {}\n#[clicks::command]\nfn b() {}\n",
    }
    graph = build_graph(tmp_path, files)
    said = [_facts(graph, f"src/part.rs:{name}:Function") for name in "ab"]
    assert said[0]["alive_reason"] == "alive_exported: handed to the web view by `#[command]` of `tauri`"
    assert said[1]["dead_reason"] == "the macro `#[command]` of `clicks` gets this function, and may hand it out of the crate"


@pytest.mark.parametrize(
    ("lib", "part"),
    [
        (CDYLIB_WITH_NAPI, "#[napi]\npub " + GO),
        ("mod names;\nmod part;\n", "use crate::names::*;\n#[pyfunction]\n" + GO),
        ("mod part;\n", "use py::prelude::*;\n#[pyfunction]\n" + GO),
        ("mod part;\n", "#[::py::pyfunction]\n" + GO),
    ],
    ids=["macro_use", "through a module", "renamed", "global path"],
)
def test_a_macro_is_known_however_its_name_comes_in(tmp_path: Path, lib: str, part: str) -> None:
    manifest = MANIFEST + 'py = { package = "pyo3", version = "*" }\n'
    names = {"src__names": "pub use pyo3::prelude::*;\n"} if "names" in lib else {}
    assert _verdicts(tmp_path, part, lib, manifest, **names) == {"go": {"alive"}, "helper": {"alive"}}


def test_a_macro_of_the_workspace_itself(tmp_path: Path) -> None:
    lib = "use proc_macro::TokenStream;\n#[proc_macro_attribute]\npub fn {0}(attr: TokenStream, item: TokenStream) -> TokenStream {{ item }}\n"
    use = "use {0}::{1};\n#[{1}]\npub fn go() {{}}\n"
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app", "derive", "own"]\n',
        "app/Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n[lib]\ncrate-type = ["cdylib"]\n[dependencies]\n'
        'napi = "3"\nnapi-derive = { path = "../derive" }\nown = { path = "../own" }\n',
        "app/src/lib.rs": "mod a;\nmod b;\n",
        "app/src/a.rs": use.format("napi_derive", "napi"),
        "app/src/b.rs": use.format("own", "traced"),
        "derive/Cargo.toml": '[package]\nname = "napi-derive"\nversion = "3.0.0"\n[lib]\nproc-macro = true\n',
        "derive/src/lib.rs": lib.format("napi"),
        "own/Cargo.toml": '[package]\nname = "own"\nversion = "0.1.0"\n[lib]\nproc-macro = true\n',
        "own/src/lib.rs": lib.format("traced"),
    }
    graph = build_graph(tmp_path, files)
    said = [_facts(graph, f"app/src/{name}.rs:go:Function")["dead_status"] for name in "ab"]
    assert said == ["alive", "suspected"]


UDL = """
// what the app calls
namespace shop {
  [Throws=ShopError] u64 total(u64 a, u64 b); /* old(); */
};
callback interface Listener { void heard(string word); };
interface Cart { constructor(); [Name=from_file] constructor(string path); void add(u64 n); };
dictionary Line { u64 n; };
"""


def test_what_a_uniffi_interface_file_names_is_in_use(tmp_path: Path) -> None:
    code = (
        "pub(crate) fn total(a: u64, b: u64) -> u64 { a + b }\nfn old() {}\npub(crate) struct Cart;\nstruct Listener;\n"
        "impl Cart { pub(crate) fn new() -> Self { Cart }\npub(crate) fn from_file(p: String) -> Self { Cart }\n"
        "pub(crate) fn add(&self, n: u64) {}\nfn spare(&self) {} }\n"
        "impl Listener { fn heard(&self) {} }\n"
    )
    files = {
        "Cargo.toml": MANIFEST.replace("[lib]", 'build = "tools/build.rs"\n[lib]') + '[build-dependencies]\nuniffi = "*"\n',
        "tools/build.rs": 'fn main() { uniffi::generate_scaffolding("src/shop.udl").unwrap(); }\n',
        "src/shop.udl": UDL,
        "src/lib.rs": 'mod part;\nuse part::*;\nuniffi::include_scaffolding!("shop");\n',
        "src/part.rs": code,
    }
    nodes = [
        n for n in build_graph(tmp_path, files).iter_nodes() if n.file_path == "src/part.rs" and n.kind.value in ("Function", "Method")
    ]
    assert {n.name for n in nodes if (n.metadata or {})["dead_status"] == "alive"} == {"total", "new", "from_file", "add"}
    assert {n.name for n in nodes if (n.metadata or {})["dead_status"] == "dead"} == {"old", "spare", "heard"}


def test_the_compiler_calls_the_panic_handler(tmp_path: Path) -> None:
    assert _verdicts(tmp_path, "#[panic_handler]\n" + GO) == {"go": {"alive"}, "helper": {"alive"}}


def test_an_update_of_a_python_file_leaves_the_verdicts_on_rust(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"

    def built(*mode: str) -> dict[str, tuple[str, str]]:
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode])
        assert result.exit_code == 0, result.output
        assert ("Incremental build complete" in result.output) == bool(mode), result.output
        nodes = [n for n in load_graph(db.parent).iter_nodes() if n.file_path == "src/part.rs" and n.kind.value == "Function"]
        return {n.name: ((n.metadata or {})["dead_status"], (n.metadata or {}).get("dead_reason", "")) for n in nodes}

    part = "#[clicks::command]\nfn unsure() {}\n#[tauri::command]\nfn given() {}\nfn unused() {}\n"
    for path, text in {
        "Cargo.toml": MANIFEST,
        "src/lib.rs": "mod part;\n",
        "src/part.rs": part,
        "a.py": "x = 1\n",
        "b.py": "y = 1\n",
    }.items():
        repo.write(path, text)
    repo.commit("base")
    first = built()
    assert {name: status for name, (status, _) in first.items()} == {"unsure": "suspected", "given": "alive", "unused": "dead"}
    repo.write("a.py", "x = 2\n")
    repo.commit("only Python")
    assert built("--incremental") == first
