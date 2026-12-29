"""Direct users that a new type part breaks, at the exact source site."""

from pathlib import Path

from code_intel.db import GraphStore
from code_intel.pr.change_impact import dependents, read_change
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import stored_db_diff
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git, load_graph_db


def _changed(tmp_path: Path, before: dict[str, str], head: dict[str, str]) -> tuple[Path, GraphStore]:
    repo = write_repo(tmp_path / "repo", before)
    git(repo, "commit", "-qm", "base")
    for path, source in head.items():
        (repo / path).write_text(source)
    git(repo, "commit", "-qam", "change the type")
    with SnapshotBuilder(repo) as builder:
        base = builder.at("HEAD^", judged=False)
        updated = load_graph_db(builder.at("HEAD", seed=base, judged=False).graph, tmp_path / "updated.db")
    with SnapshotBuilder(repo) as builder:
        fresh = load_graph_db(builder.at("HEAD", judged=False).graph, tmp_path / "fresh.db")
    assert stored_db_diff(updated, fresh) == ""
    adapter = GraphStore(updated)
    adapter.init_db(read_only=True)
    return repo, adapter


def test_rust_a_new_field_only_breaks_literals_that_omit_it(tmp_path):
    declared = "#[derive(Default)]\npub struct Order {\n    pub total: i32,\n}\n"
    caller = """use crate::Order;
type Alias = Order;
pub fn missing() -> Order {
    Order { total: 1 }
}
pub fn good() -> Order {
    Alias { total: 1, ..Default::default() }
}
mod another {
    pub struct Order { pub total: i32 }
    pub fn same_name() -> Order { Order { total: 1 } }
}
pub fn both() -> (Order, Order) {
    (Order { total: 1, ..Default::default() }, Alias { total: 2 })
}
pub fn other_order() -> (Order, Order) {
    (Alias { total: 1 }, Order { total: 2, ..Default::default() })
}
pub fn edited() -> Order {
    Order { total: 1 }
}
"""
    repo, adapter = _changed(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": "pub mod users;\n" + declared,
            "src/users.rs": caller,
        },
        {
            "src/lib.rs": "pub mod users;\n" + declared.replace("}\n", "    pub tax: i32,\n}\n"),
            "src/users.rs": caller.replace(
                "pub fn edited() -> Order {\n    Order { total: 1 }", "pub fn edited() -> Order {\n    Order { total: 2 }"
            ),
        },
    )
    change = read_change(adapter, str(repo), "HEAD~1..HEAD")
    merged = dependents(adapter, change, 1).merged
    broken = {entry["sym"]["name"]: entry["sym"] for entry in merged.values() if entry["tier"] == "WILL BREAK"}
    assert change.judge is not None
    assert set(broken) == {"missing", "both", "other_order"}
    assert {name: row["called_at"] for name, row in broken.items()} == {
        "missing": [[4, 4]],
        "both": [[14, caller.splitlines()[13].index("Alias")]],
        "other_order": [[17, 5]],
    }
    seed = "src/lib.rs:Order:Class"
    assert {name: set(change.judge.breaks_at(seed, row)) for name, row in broken.items()} == {
        "missing": {4},
        "both": {14},
        "other_order": {17},
    }
