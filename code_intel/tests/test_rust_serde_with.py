"""`#[serde(with = "path")]`: serde's derive calls `path::serialize` and `path::deserialize`, so neither is dead."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

MANIFEST = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\nserde = "1"\nserde1 = { package = "serde", version = "1" }\nother = "1"\n'
PAIR = "pub fn serialize() {{ {0}_inner() }}\npub fn deserialize() {{}}\npub fn third() {{}}\nfn {0}_inner() {{}}\n"
MODULES = (
    "by_crate by_super by_self renamed on_a_variant in_a_tuple in_a_variant by_cfg_attr hands_on behind only_serialize only_deserialize not_written by_path"
    " derive_renamed package_renamed by_glob by_macro_use unknown_derive unseen_derive not_serdes in_a_function by_generics twice"
).split()
MAIN = (
    "#[macro_use]\nextern crate serde_derive;\n"
    + "".join(f"mod {m};\n" for m in MODULES)
    + """\
mod inner;
mod old;
mod prelude;
use other::Wide;
use renamed as short;
use serde::{Deserialize, Serialize};
use serde::Serialize as Ser;
use serde1::Deserialize as De1;

#[derive(Serialize, Deserialize)]
struct A {
    #[serde(with = "crate::by_crate")]
    a: u8,
    #[serde(default, with = "short")]
    b: u8,
    #[serde(with = "self::by_self")]
    c: u8,
    #[serde(with = "hands_on")]
    d: u8,
    #[serde(with = "Hex")]
    e: u8,
    #[serde(with = "by_generics::Of::<u8, Vec<u8>>")]
    f: u8,
    #[serde(with = "not_written", skip_serializing)]
    g: u8,
    #[other(with = "not_serdes")]
    h: u8,
    #[serde(with = "twice")]
    i: u8,
}
#[derive(Serialize, Deserialize)]
struct B(#[serde(with = "in_a_tuple")] u8);
#[derive(Serialize, Deserialize)]
enum C {
    #[serde(with = "on_a_variant")]
    One(u8),
    Two { #[serde(with = "in_a_variant")] x: u8 },
}
#[cfg_attr(feature = "serde", derive(Serialize, Deserialize))]
struct D {
    #[cfg_attr(feature = "serde", serde(with = "by_cfg_attr"))]
    a: u8,
}
#[derive(Debug, Serialize, Wide)]
struct E { #[serde(with = "only_serialize")] a: u8 }
#[derive(serde::Deserialize)]
struct F { #[serde(with = "only_deserialize")] a: u8 }
#[derive(::serde::Serialize, other::serde::Deserialize)]
struct G { #[serde(with = "by_path")] a: u8 }
#[derive(Ser)]
struct H { #[serde(with = "derive_renamed")] a: u8 }
#[derive(De1)]
struct I { #[serde(with = "package_renamed")] a: u8 }
#[derive(Deserialize, other::Serialize)]
struct J { #[serde(with = "unknown_derive")] a: u8 }
#[other::adds_a_derive]
struct K { #[serde(with = "unseen_derive")] a: u8 }

struct Hex;
impl Hex {
    fn serialize() {}
    fn deserialize() {}
    fn hex_third() {}
}
fn main() {
    #[derive(Serialize, Deserialize)]
    struct Local { #[serde(with = "in_a_function")] a: u8 }
}
"""
)
FILES = {
    "Cargo.toml": MANIFEST,
    "src/main.rs": MAIN,
    **{f"src/{m}.rs": PAIR.format(m) for m in MODULES},
    "src/hands_on.rs": "pub use crate::behind::{deserialize, serialize};\n",
    "src/by_generics.rs": "pub struct Of<A, B>(A, B);\nimpl<A, B> Of<A, B> {\n    pub fn serialize() {}\n    pub fn deserialize() {}\n    pub fn third() {}\n}\n",
    "src/twice.rs": "#[cfg(unix)]\npub fn serialize() {}\n#[cfg(windows)]\npub fn serialize() {}\npub fn deserialize() {}\npub fn third() {}\n",
    "src/inner.rs": 'use crate::prelude::*;\n#[derive(Serialize, Deserialize)]\nstruct A {\n    #[serde(with = "super::by_super")]\n    a: u8,\n}\n'
    '#[derive(serde::Serialize)]\nstruct G {\n    #[serde(with = "crate::by_glob")]\n    a: u8,\n}\n',
    "src/prelude.rs": "pub use serde::{Deserialize, Serialize};\n",
    "src/old.rs": '#[derive(Serialize, Deserialize)]\nstruct A {\n    #[serde(with = "crate::by_macro_use")]\n    a: u8,\n}\n',
}
BOTH = {"serialize", "deserialize"}
# what serde calls of each module; the others of these two are as dead as `third`
RUNS = (
    dict.fromkeys(MODULES, BOTH)
    | {"hands_on": set(), "not_serdes": set(), "unknown_derive": {"deserialize"}, "unseen_derive": set()}
    | {m: {"serialize"} for m in ("only_serialize", "derive_renamed", "by_glob")}
    | {m: {"deserialize"} for m in ("only_deserialize", "package_renamed", "not_written")}
)
UNSURE = {("unknown_derive", "serialize"), ("unseen_derive", "serialize"), ("unseen_derive", "deserialize")}


def _verdicts(g) -> dict[str, tuple[str, str]]:
    return {
        n.id.removeprefix("src/").rsplit(":", 1)[0]: (
            (n.metadata or {}).get("dead_status", ""),
            str((n.metadata or {}).get("dead_detail", "")),
        )
        for n in g.iter_nodes()
        if (n.metadata or {}).get("dead_status")
    }


def test_serde_calls_the_functions_of_the_module_that_with_names(tmp_path: Path) -> None:
    g = build_graph(tmp_path, FILES)
    said = _verdicts(g)
    owner = {"by_generics": "Of."}
    wrong = {}
    for m in MODULES:
        for name in ("serialize", "deserialize", "third") if m != "hands_on" else ():
            want = "alive" if name in RUNS[m] else "suspected" if (m, name) in UNSURE else "dead"
            got = said[f"{m}.rs:{owner.get(m, '')}{name}"][0]
            if got != want:
                wrong[m, name] = got, want
    assert not wrong
    assert [said[f"main.rs:Hex.{name}"][0] for name in ("serialize", "deserialize", "hex_third")] == ["alive", "alive", "dead"]
    assert said["twice.rs:serialize#2"][0] == "alive"
    assert said["by_crate.rs:by_crate_inner"][0] == "alive"  # what they call runs, too
    line = MAIN[: MAIN.index('"crate::by_crate"')].count("\n") + 1
    node = next(n for n in g.iter_nodes() if n.id.startswith("src/by_crate.rs:serialize:"))
    assert (node.metadata or {})["dead_code_root"] == f"alive_reference: serde calls it for `with` at src/main.rs:{line}"
    assert not [e for e in g.get_edges(edge_type=EdgeType.CALLS) if "third" in e.target_id]


def test_an_update_takes_the_reason_away_with_the_attribute(tmp_path: Path) -> None:
    held = 'use serde::Serialize;\nmod by;\n#[derive(Serialize)]\nstruct A {\n    #[serde(with = "by")]\n    a: u8,\n}\nfn main() {}\n'

    def first(repo: Repo) -> None:
        repo.write("Cargo.toml", MANIFEST)
        repo.write("src/main.rs", held.replace('    #[serde(with = "by")]\n', ""))
        repo.write("src/by.rs", "pub fn serialize() {}\npub fn deserialize() {}\n")

    steps = [
        ("added", lambda repo: repo.write("src/main.rs", held)),
        ("gone", lambda repo: repo.write("src/main.rs", held.replace("#[serde", "//[serde"))),
    ]
    said = []
    for step in run_replay(tmp_path, steps, start=(first,)):
        assert step.strict == [], (step.name, [str(v) for v in step.strict])
        said.append([_verdicts(step.incremental)[f"by.rs:{name}"][0] for name in ("serialize", "deserialize")])
    assert said == [["alive", "dead"], ["dead", "dead"]]
