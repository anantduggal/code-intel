"""A literal needs an added field only if that field is present in its build."""

from code_intel.pr.change_impact import dependents, read_change
from code_intel.tests.test_added_type_parts import _changed


def test_a_conditional_field_breaks_only_the_build_that_includes_it(tmp_path):
    declared = "pub mod users;\npub struct Order {\n    pub total: i32,\n}\npub struct OtherOrder { pub total: i32 }\n"
    users = """use crate::Order;
#[cfg(feature = "tax")]
use crate::Order as Choice;
#[cfg(not(feature = "tax"))]
use crate::OtherOrder as Choice;
#[cfg(feature = "tax")]
pub fn taxed() -> Order { Order { total: 1 } }
#[cfg(not(feature = "tax"))]
pub fn untaxed() -> Order { Order { total: 1 } }
pub fn switches_type() -> Choice { Choice { total: 1 } }
"""
    repo, adapter = _changed(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n[features]\ntax = []\n',
            "src/lib.rs": declared,
            "src/users.rs": users,
        },
        {
            "src/lib.rs": declared.replace(
                "    pub total: i32,\n",
                '    pub total: i32,\n    #[cfg_attr(not(feature = "tax"), cfg(any()))]\n    pub tax: i32,\n',
            ),
        },
    )
    change = read_change(adapter, str(repo), "HEAD~1..HEAD")
    merged = dependents(adapter, change, 1).merged
    assert {entry["sym"]["name"] for entry in merged.values() if entry["tier"] == "WILL BREAK"} == {"taxed"}
