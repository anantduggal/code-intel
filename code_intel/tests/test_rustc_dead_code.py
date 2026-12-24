"""eval/rustc_dead_code.py grades a graph's dead Rust functions by rustc's own warnings."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_graph
from eval import rustc_dead_code as rdc

pytestmark = pytest.mark.measuring

LIB = """\
fn orphan_a() {}
fn orphan_b() {}
fn helper() {}
pub fn run() { helper() }
pub struct Cart;
impl Cart { fn lost(&self) {} }
fn only_tested() {}
#[cfg(test)]
mod tests { #[test] fn asks() { super::only_tested() } }
"""


def _at(name: str) -> dict:
    line = next(i for i, text in enumerate(LIB.splitlines(), 1) if f"fn {name}(" in text)
    return {"file": "src/lib.rs", "line": line, "name": name}


def test_a_function_is_dead_when_rustc_warns_and_a_plant_counts_when_rustc_confirms_it(tmp_path: Path) -> None:
    """A flagged function that rustc does not warn of is a false positive."""
    pytest.importorskip("tree_sitter_rust")
    build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n', "src/lib.rs": LIB})
    msgs = tmp_path / "rustc.jsonl"
    rows = [
        {"target": "shop lib shop", "message": f"function `{n}` is never used", "spans": [_at(n)]} for n in ("orphan_a", "helper", "lost")
    ]
    msgs.write_text("".join(json.dumps(r) + "\n" for r in rows))
    plants = tmp_path / "plants.json"
    plants.write_text(json.dumps([{**_at("orphan_a"), "shape": "private_fn"}, {**_at("orphan_b"), "shape": "orphan_chain"}]))
    res = rdc.score(msgs, str(tmp_path / "out"), plants)
    assert (res["rustc_dead"], res["flagged_dead"], res["verdicts"]) == (3, 3, {"dead": 2, "alive": 1})
    assert res["suspected"] == 1  # only_tested: nobody but a test calls it
    assert res["false_positives"] == ["src/lib.rs:2 shop::orphan_b"]
    assert res["missed"] == ["src/lib.rs:3 helper [alive: has live callers]"]  # rustc: dead; the graph: called
    assert (res["plants"]["confirmed_by_rustc"], res["plants"]["found"]) == (1, 1)  # orphan_b: rustc did not warn
