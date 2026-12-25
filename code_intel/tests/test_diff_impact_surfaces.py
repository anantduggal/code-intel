"""The MCP tool ``diff_impact`` and the explorer's overlay read a diff as ``code-intel diff-impact`` does.

Each case is a two-commit repository with a real graph at its head; the three answers must name the same symbols.
"""

from __future__ import annotations

import re

from code_intel.cli_graph.queries import TIER_KEYS
from code_intel.db import GraphStore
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
    adapter = GraphStore(tmp_path / "graph" / "graph.db")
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


def _own(files: dict[str, str | None], n: int) -> dict[str, str | None]:
    """*files* with packages of their own, ``lib1`` and ``app1`` for case 1."""

    def own(text: str) -> str:
        return re.sub(r"\b(lib|app)\b(?=[./])", rf"\g<1>{n}", text)

    return {own(path): text and own(text) for path, text in files.items()}


def test_the_three_answers_name_the_same_symbols(tmp_path):
    """Every case in one commit, each in packages of its own."""
    base, head, breaks = {}, {}, set()
    for n, (more, changed, broken) in enumerate(CASES.values()):
        base |= _own({**FILES, **more}, n)
        head |= _own(changed, n)
        tier = "uses_it" if broken == {"uses_keep"} else "will_break"  # there only the body of ``keep`` changed
        breaks |= {(tier, f"app{n}", name) for name in broken}
    report, reply, overlay = _surfaces(tmp_path, base, head)
    shown = ("will_break", "uses_it")
    assert {(tier, r["id"].split("/")[0], r["name"]) for tier in shown for r in report["tiers"][tier]} == breaks
    # The tool and the overlay count the importing files as well; the report lists those apart.
    in_overlay = {(TIER_KEYS[a["tier"]], a["id"].split("/")[0], a["name"]) for a in overlay["affected"] if a["kind"] != "File"}
    assert {one for one in in_overlay if one[0] in shown} == breaks
    assert f"**{len(breaks) + report['counts']['importing_files']} symbols affected**" in reply
    assert {c["id"] for c in overlay["changed"]} == {c["id"] for c in report["changed"]}
    # a change in a text alone is said, and nothing is looked for behind it
    assert reply.startswith(f"# Diff Impact ({len(report['changed'])} changed symbols)\n\n*1 changed only in a docstring")


def test_a_docstring_alone_is_said_and_nothing_is_looked_for_behind_it(tmp_path):
    base, head, _ = CASES["a docstring"]
    report, reply, overlay = _surfaces(tmp_path, base, head)
    assert reply.startswith("# Diff Impact (1 changed symbols)\n\n*1 changed only in a docstring")
    assert overlay["affected"] == [] and not any(report["tiers"].values())


def test_a_removal_alone_names_who_breaks_in_all_three_answers(tmp_path):
    """No symbol has changed then: one is gone."""
    base, head, breaks = CASES["a removed function still used"]
    report, reply, overlay = _surfaces(tmp_path, base, head)
    assert report["changed"] == overlay["changed"] == []
    assert {r["name"] for r in report["tiers"]["will_break"]} == breaks
    assert {a["name"] for a in overlay["affected"] if TIER_KEYS[a["tier"]] == "will_break" and a["kind"] != "File"} == breaks
    assert f"**{len(breaks) + report['counts']['importing_files']} symbols affected**" in reply


def test_what_is_removed_and_still_used_is_in_the_short_reply_too(tmp_path):
    """At the top of a file it breaks that file. What nobody can settle is in no tier."""
    base = {
        **TWIN,
        "app/bill.py": UNSETTLED["an object of unknown class"][1],
        "app/rate.py": "from lib.core import fetch_rate\n\nRATE = fetch_rate(1)\n",
    }
    _surfaces(tmp_path, base, {"lib/core.py": GONE})
    adapter = GraphStore(tmp_path / "graph" / "graph.db")
    adapter.init_db(read_only=True)
    reply = format_diff_impact(adapter, str(tmp_path / "repo"), SPEC, 3, "")
    assert "## Removed, but still used (1)\n\n- fetch_rate (was lib/core.py:5): app/rate.py:1, app/rate.py:3\n" in reply
    assert "## Unclear uses of removed names (1)\n\n- apply_rule (was lib/core.py:10): app/bill.py:3\n" in reply
    assert "safe to ship" not in reply and "WILL BREAK symbols" in reply
    overlay = changes_payload(adapter, str(tmp_path / "repo"), SPEC)
    assert (overlay["changed_total"], [(a["id"].split(":")[0], a["tier"]) for a in overlay["affected"]]) == (
        0,
        [("app/rate.py", "WILL BREAK")],
    )
    assert {x["name"]: (x["referenced_by"], x["unclear"]) for x in overlay["removed"]} == {
        "fetch_rate": ([{"file_path": "app/rate.py", "lines": [1, 3]}], []),
        "apply_rule": ([], [{"file_path": "app/bill.py", "lines": [3]}]),
    }


def test_a_changed_symbol_lists_its_callers_through_a_base_class(tmp_path):
    base = {"app/run.py": "from lib.core import Rule\n\n\ndef run(rules):\n    return Rule().other()\n"}
    lib = LIB + "\n\nclass Own(Rule):\n    def other(self):\n        return 3\n"
    report, reply, _ = _surfaces(tmp_path, {**base, "lib/core.py": lib}, {"lib/core.py": lib.replace("return 3", "return 4")})
    assert "run" in {r["name"] for rows in report["tiers"].values() for r in rows}
    own = reply[reply.index("## Per-Symbol Breakdown") :]
    assert "### other " in own and ": 0 affected" not in own
