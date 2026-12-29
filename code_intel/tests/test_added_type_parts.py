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
    for row in broken.values():
        exact = change.judge.breaking_occurrences(seed, row)
        assert set(exact) == {(line, column, "added-type-part") for line, column in row["called_at"]}
        assert all("tax" in verdict.why for verdict in exact.values())


def test_rust_a_new_variant_only_breaks_matches_that_cannot_cover_it(tmp_path):
    declared = """pub mod users;
pub enum Status {
    Ready,
    Busy(u8),
}
#[non_exhaustive]
pub enum Internal {
    Ready,
}
"""
    users = """use crate::{Internal, Status};
type Alias = Status;
pub fn exhaustive(state: Alias) -> u8 {
    match state { Status::Ready => 1, Status::Busy(_) => 2 }
}
pub fn guarded(state: Status) -> u8 {
    match state { _ if false => 0, Status::Ready => 1, Status::Busy(_) => 2 }
}
pub fn wildcard(state: Status) -> u8 {
    match state { Status::Ready => 1, _ => 0 }
}
pub fn binding(state: Status) -> u8 {
    match state { Status::Ready => 1, _other => 0 }
}
pub fn internal(state: Internal) -> u8 {
    match
        state
    { Internal::Ready => 1 }
}
mod other {
    enum Status { Ready }
    fn same_name(state: Status) -> u8 { match state { Status::Ready => 1 } }
}
"""
    repo, adapter = _changed(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": declared,
            "src/users.rs": users,
            "src/bin/client.rs": """use shop::Internal;
fn client(state: Internal) -> u8 { match state { Internal::Ready => 1, _ => 0 } }
fn main() { client(Internal::Ready); }
""",
        },
        {
            "src/lib.rs": declared.replace("Busy(u8),\n", "Busy(u8),\n    Waiting,\n").replace(
                "pub enum Internal {\n    Ready,\n", "pub enum Internal {\n    Ready,\n    Waiting,\n"
            ),
        },
    )
    change = read_change(adapter, str(repo), "HEAD~1..HEAD")
    merged = dependents(adapter, change, 1).merged
    broken = {entry["sym"]["name"]: entry["sym"] for entry in merged.values() if entry["tier"] == "WILL BREAK"}
    assert set(broken) == {"exhaustive", "guarded", "internal"}
    assert change.judge is not None
    assert {name: row["called_at"] for name, row in broken.items()} == {
        "exhaustive": [[4, 10]],
        "guarded": [[7, 10]],
        "internal": [[17, 8]],
    }


def test_rust_new_parts_follow_build_conditions_and_require_a_unique_target(tmp_path):
    declared = """pub mod users;
pub struct Order {
    pub total: i32,
}
pub struct OtherOrder {
    pub total: i32,
}
pub enum Status {
    Ready,
}
pub enum Fallback {
    Ready,
}
"""
    cargo = '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n[features]\ntax = []\n'
    users = """use crate::{Fallback, Order, Status};
#[cfg(feature = "tax")]
use crate::Order as Choice;
#[cfg(not(feature = "tax"))]
use crate::OtherOrder as Choice;
#[cfg(feature = "tax")]
pub fn taxed_order() -> Order { Order { total: 1 } }
#[cfg(not(feature = "tax"))]
pub fn untaxed_order() -> Order { Order { total: 1 } }
pub fn switches_type() -> Choice { Choice { total: 1 } }
#[cfg(feature = "tax")]
pub fn taxed_status(value: Status) -> u8 { match value { Status::Ready => 1 } }
#[cfg(not(feature = "tax"))]
pub fn untaxed_status(value: Status) -> u8 { match value { Status::Ready => 1 } }
pub fn without_fallback(value: Fallback) -> u8 {
    match value {
        Fallback::Ready => 1,
        #[cfg_attr(not(feature = "tax"), cfg(any()))]
        _ => 0,
    }
}
pub fn always_has_fallback(value: Fallback) -> u8 {
    match value {
        #[cfg(feature = "tax")]
        _ => 0,
        #[cfg(not(feature = "tax"))]
        _ => 1,
    }
}
pub fn fallback_when_needed(value: Status) -> u8 {
    match value {
        Status::Ready => 1,
        #[cfg(feature = "tax")]
        _ => 0,
    }
}
"""
    changed = (
        declared.replace(
            "pub struct Order {\n    pub total: i32,\n",
            'pub struct Order {\n    pub total: i32,\n    #[cfg_attr(not(feature = "tax"), cfg(any()))]\n    pub tax: i32,\n',
        )
        .replace(
            "pub enum Status {\n    Ready,\n",
            'pub enum Status {\n    Ready,\n    #[cfg(feature = "tax")]\n    Waiting,\n',
        )
        .replace("pub enum Fallback {\n    Ready,\n", "pub enum Fallback {\n    Ready,\n    Waiting,\n")
    )
    repo, adapter = _changed(
        tmp_path,
        {
            "Cargo.toml": cargo,
            "src/lib.rs": declared,
            "src/users.rs": users,
        },
        {"src/lib.rs": changed},
    )
    change = read_change(adapter, str(repo), "HEAD~1..HEAD")
    merged = dependents(adapter, change, 1).merged
    assert {entry["sym"]["name"] for entry in merged.values() if entry["tier"] == "WILL BREAK"} == {
        "taxed_order",
        "taxed_status",
        "without_fallback",
    }


def test_go_only_positional_literals_break_when_the_struct_adds_slots(tmp_path):
    declared = """package shop
type Order struct {
    Total, Rate int
}
type Tag struct{}
type Embedded struct {
    Value int
}
"""
    users = """package shop
import "example.invalid/shop/other"
type Alias = Order
func Positional() Order { return Order{1, 2} }
func Keyed() Order { return Alias{Total: 1} }
func Empty() Order { return Order{} }
func Unrelated() other.Order { return other.Order{1, 2} }
func Two() (Order, Order) { return Order{Total: 1}, Alias{1, 2} }
func Swapped() (Order, Order) { return Alias{1, 2}, Order{Total: 1} }
func Nested() []Order { return []Order{{1, 2}, {Total: 1}} }
func ExtraSlot() Embedded { return Embedded{1} }
type Regional Order
func Defined() Regional { return Regional{1, 2} }
"""
    changed = declared.replace("    Total, Rate int\n", "    Total, Rate int\n    Tax int\n").replace(
        "    Value int\n", "    Value int\n    Tag\n"
    )
    repo, adapter = _changed(
        tmp_path,
        {
            "go.mod": "module example.invalid/shop\n\ngo 1.21\n",
            "types.go": declared,
            "users.go": users,
            "edited.go": "package shop\nfunc Edited() Order { return Order{1, 2} }\n",
            "other/types.go": "package other\ntype Order struct { Total, Rate int }\n",
        },
        {
            "types.go": changed,
            "edited.go": "package shop\nfunc Edited() Order { return Order{1, 2, 3} }\n",
        },
    )
    change = read_change(adapter, str(repo), "HEAD~1..HEAD")
    merged = dependents(adapter, change, 1).merged
    broken = {entry["sym"]["name"]: entry["sym"] for entry in merged.values() if entry["tier"] == "WILL BREAK"}
    assert set(broken) == {"Positional", "Two", "Swapped", "Nested", "ExtraSlot", "Defined"}
    assert change.judge is not None
    assert {name: row["called_at"] for name, row in broken.items()} == {
        name: [[line, users.splitlines()[line - 1].index(needle) + offset]]
        for name, (line, needle, offset) in {
            "Positional": (4, "Order{", 5),
            "Two": (8, "Alias{", 5),
            "Swapped": (9, "Alias{", 5),
            "Nested": (10, "{{", 1),
            "ExtraSlot": (11, "Embedded{", 8),
            "Defined": (13, "Regional{", 8),
        }.items()
    }


def test_rust_variant_additions_are_distinct_from_payload_fields(tmp_path):
    declared = """pub mod users;
pub enum Stable {
    Active { x: i32 },
}
pub enum NewVariant {
    Active { Waiting: i32 },
}
"""
    repo, adapter = _changed(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": declared,
            "src/users.rs": """use crate::{NewVariant, Stable};
pub fn stable(e: Stable) { match e { Stable::Active { .. } => {} } }
pub fn gains_variant(e: NewVariant) { match e { NewVariant::Active { .. } => {} } }
""",
        },
        {
            "src/lib.rs": declared.replace("x: i32", "x: i32, y: i32").replace(
                "    Active { Waiting: i32 },", "    Active { Waiting: i32 },\n    Waiting,"
            ),
        },
    )
    merged = dependents(adapter, read_change(adapter, str(repo), "HEAD^..HEAD"), 1).merged
    assert {entry["sym"]["name"] for entry in merged.values() if entry["tier"] == "WILL BREAK"} == {"gains_variant"}


def test_rust_only_previous_non_exhaustive_marker_can_prove_an_external_match_is_open(tmp_path):
    declared = """#[non_exhaustive]
pub enum WasOpen {
    Ready,
}
pub enum IsNowOpen {
    Ready,
}
"""
    repo, adapter = _changed(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": declared,
            "src/bin/client.rs": """use shop::{IsNowOpen, WasOpen};
fn was_open(e: WasOpen) { match e { WasOpen::Ready => {}, _ => {} } }
fn was_exact(e: IsNowOpen) { match e { IsNowOpen::Ready => {} } }
fn main() { was_open(WasOpen::Ready); was_exact(IsNowOpen::Ready); }
""",
        },
        {
            "src/lib.rs": declared.replace("pub enum IsNowOpen", "#[non_exhaustive]\npub enum IsNowOpen").replace(
                "    Ready,\n", "    Ready,\n    Waiting,\n"
            ),
        },
    )
    merged = dependents(adapter, read_change(adapter, str(repo), "HEAD^..HEAD"), 1).merged
    assert {entry["sym"]["name"] for entry in merged.values() if entry["tier"] == "WILL BREAK"} == {"was_exact"}


def test_go_positional_literals_take_the_arity_of_their_build(tmp_path):
    declared = "package shop\ntype Order struct { A int }\ntype Expands struct { A int }\n"
    repo, adapter = _changed(
        tmp_path,
        {
            "go.mod": "module example.invalid/shop\n\ngo 1.21\n",
            "types_linux.go": declared,
            "types_windows.go": declared,
            "users_linux.go": "package shop\nfunc SameSlot() Order { return Order{1} }\nfunc NewSlot() Expands { return Expands{1} }\n",
            "users_windows.go": "package shop\nfunc SameSlot() Order { return Order{1} }\nfunc NewSlot() Expands { return Expands{1} }\n",
        },
        {
            "types_linux.go": "package shop\ntype Order struct { B int }\ntype Expands struct { A int; B int }\n",
        },
    )
    merged = dependents(adapter, read_change(adapter, str(repo), "HEAD^..HEAD"), 1).merged
    assert {(entry["sym"]["file_path"], entry["sym"]["name"]) for entry in merged.values() if entry["tier"] == "WILL BREAK"} == {
        ("users_linux.go", "NewSlot"),
    }
