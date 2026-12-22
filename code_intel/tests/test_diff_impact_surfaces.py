"""The MCP tool ``diff_impact`` and the explorer's overlay read a diff as ``code-intel diff-impact`` does.

Each case is a two-commit repository with a real graph at its head; the three answers must name the same symbols.
"""

from __future__ import annotations

import pytest

from code_intel.db import KuzuAdapter
from code_intel.explorer.changes import changes_payload
from code_intel.mcp.tools.diff_impact import format_diff_impact
from code_intel.tests.test_pr_removed_uses import FUNCTION_USERS, GONE, LIB, TWIN, UNSETTLED
from code_intel.tests.test_pr_report import _report

SPEC = "HEAD~1..HEAD"
USED = "from lib.core import Rule, keep\n\n\ndef uses_keep(x):\n    return keep(x)\n\n\ndef uses_rule(x):\n    return Rule().other()\n"
FILES = {"lib/__init__.py": "", "app/__init__.py": "", "lib/core.py": LIB, "app/used.py": USED}


def _surfaces(tmp_path, base: dict[str, str], head: dict[str, str | None]) -> tuple[dict, str, dict]:
    """The report, the MCP reply with every section, and the overlay's payload, for one commit."""
    report = _report(tmp_path, {**FILES, **base}, {**FILES, **base, **head})
    adapter = KuzuAdapter(tmp_path / "graph" / "graph.db")
    adapter.init_db(read_only=True)
    root = str(tmp_path / "repo")
    return (
        report,
        format_diff_impact(adapter, root, SPEC, 3, "", include_hints=False, include=["all"]),
        changes_payload(adapter, root, SPEC),
    )


CASES = {
    "a deletion": ({}, {"lib/core.py": GONE}, set()),
    "a docstring": ({}, {"lib/core.py": LIB.replace("def keep(x):\n", 'def keep(x):\n    """Keep."""\n')}, set()),
    "code": ({}, {"lib/core.py": LIB.replace("def keep(x):\n    return x", "def keep(x):\n    return x + 1")}, {"uses_keep"}),
    "a removed function still used": ({"app/bill.py": FUNCTION_USERS["from import"]}, {"lib/core.py": GONE}, {"bill"}),
    "a deleted file still used": ({"app/bill.py": FUNCTION_USERS["from import"], "app/used.py": ""}, {"lib/core.py": None}, {"bill"}),
}


@pytest.mark.parametrize(("base", "head", "breaks"), CASES.values(), ids=CASES)
def test_the_three_answers_name_the_same_symbols(tmp_path, base, head, breaks):
    report, reply, overlay = _surfaces(tmp_path, base, head)
    assert {r["name"] for r in report["tiers"]["will_break"]} == breaks
    # The tool and the overlay count the importing files as well; the report lists those apart.
    assert {a["name"] for a in overlay["affected"] if a["tier"] == "WILL BREAK" and a["kind"] != "File"} == breaks
    assert f"**{len(breaks) + report['counts']['importing_files']} symbols affected**" in reply
    assert {c["id"] for c in overlay["changed"]} == {c["id"] for c in report["changed"]}


def test_a_change_in_text_alone_is_said_and_not_traversed(tmp_path):
    base, head, _ = CASES["a docstring"]
    reply = _surfaces(tmp_path, base, head)[1]
    assert reply.startswith("# Diff Impact (1 changed symbols)\n\n*1 changed in a way no caller can see")


def test_a_use_in_no_tier_is_in_the_short_reply_too(tmp_path):
    base = {
        **TWIN,
        "app/bill.py": UNSETTLED["an object of unknown class"][1],
        "app/rate.py": "from lib.core import fetch_rate\n\nRATE = fetch_rate(1)\n",
    }
    _surfaces(tmp_path, base, {"lib/core.py": GONE})
    adapter = KuzuAdapter(tmp_path / "graph" / "graph.db")
    adapter.init_db(read_only=True)
    reply = format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "")
    assert "## Removed, but still used (1)\n\n- fetch_rate (was lib/core.py:5): app/rate.py:1, app/rate.py:3\n" in reply
    assert "## Unclear uses of removed names (1)\n\n- apply_rule (was lib/core.py:10): app/bill.py:3\n" in reply
    assert "safe to ship" not in reply and "Review WILL BREAK symbols first" not in reply
    overlay = changes_payload(adapter, str(tmp_path / "repo"), SPEC)
    assert (overlay["changed_total"], overlay["counts"]["WILL BREAK"]) == (0, 0)
    assert {x["name"]: (x["referenced_by"], x["unclear"]) for x in overlay["removed"]} == {
        "fetch_rate": ([{"file_path": "app/rate.py", "lines": [1, 3]}], []),
        "apply_rule": ([], [{"file_path": "app/bill.py", "lines": [3]}]),
    }


def test_the_overlay_says_it_analysed_fewer_symbols_only_when_a_cap_applied(tmp_path, monkeypatch):
    head = LIB.replace("def keep(x):\n", 'def keep(x):\n    """Keep."""\n').replace("return 1", "return 2")
    overlay = _surfaces(tmp_path, {}, {"lib/core.py": head})[2]
    assert (overlay["changed_total"], overlay["analysed"]) == (2, 2)
    monkeypatch.setattr("code_intel.mcp.tools.diff_impact._MAX_CHANGED_SYMBOLS", 1)
    many = _surfaces(tmp_path / "many", {}, {"lib/core.py": LIB.replace("return x", "return x + 1")})[2]
    assert many["changed_total"] > many["analysed"] == 1


def test_a_changed_symbol_lists_its_callers_through_a_base_class(tmp_path):
    base = {"app/run.py": "from lib.core import Rule\n\n\ndef run(rules):\n    return Rule().other()\n"}
    lib = LIB + "\n\nclass Own(Rule):\n    def other(self):\n        return 3\n"
    report, reply, _ = _surfaces(tmp_path, {**base, "lib/core.py": lib}, {"lib/core.py": lib.replace("return 3", "return 4")})
    assert "run" in {r["name"] for rows in report["tiers"].values() for r in rows}
    own = reply[reply.index("## Per-Symbol Breakdown") :]
    assert "run" in own and ": 0 affected" not in own
