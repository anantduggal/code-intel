"""The sticky comment's lists: each shows at most ``limit`` rows and says how many it left out."""

from __future__ import annotations

from typing import Any

from code_intel.pr.markdown import render_markdown


def _symbol(i: int, **extra: Any) -> dict[str, Any]:
    return {
        "id": f"shop/cart.py:f{i}:Function",
        "name": f"f{i}",
        "kind": "Function",
        "file_path": "shop/cart.py",
        "start_line": i + 1,
        **extra,
    }


def _report(hubs: int) -> dict[str, Any]:
    changed = [_symbol(i, change="modified", callers=20) for i in range(hubs)]
    return {
        "changed": changed,
        "removed": [],
        "outside_callers": [],
        "dead_code": [],
        "tests": [],
        "tiers": {},
        "hubs": [_symbol(i, callers=20, untested=False, tests=["tests/test_cart.py"]) for i in range(hubs)],
        "counts": {
            "changed": hubs,
            "files": 1,
            "affected": 0,
            "will_break": 0,
            "may_not_fit": 0,
            "uses_it": 0,
            "likely_affected": 0,
            "may_need_testing": 0,
            "outside_callers": 0,
            "untested_hubs": 0,
        },
    }


def _section(body: str, heading: str) -> str:
    return body.split(heading, 1)[1].split("####", 1)[0]


def test_a_hub_list_cut_at_the_limit_says_how_many_hubs_it_left_out() -> None:
    hubs = _section(render_markdown(_report(hubs=5), limit=3), "#### Hubs touched")
    assert hubs.count("| `f") == 3
    assert "…and 2 more" in hubs


def test_a_hub_list_within_the_limit_has_no_more_line() -> None:
    assert "more" not in _section(render_markdown(_report(hubs=3), limit=3), "#### Hubs touched")


def test_the_changed_symbols_list_cut_at_the_limit_says_the_same() -> None:
    assert "…and 2 more" in _section(render_markdown(_report(hubs=5), limit=3), "#### Changed symbols")
