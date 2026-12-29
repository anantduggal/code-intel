"""One compiler diagnosis in the sticky comment, even if both report readers found it."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.db import GraphStore
from code_intel.pr.comment_evidence import joined_evidence
from code_intel.pr.markdown import _Links, _outside_callers, render_markdown
from code_intel.pr.report import build_report
from code_intel.review.findings import attach, markdown_lines
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git


def _report(tmp_path: Path, files: dict[str, str], changed: dict[str, str]) -> dict:
    root = write_repo(tmp_path / "repo", files)
    git(root, "commit", "-qm", "base")
    for path, text in changed.items():
        (root / path).write_text(text)
    git(root, "commit", "-qam", "change signatures")
    db = GraphStore(tmp_path / "graph.db")
    db.init_db()
    with SnapshotBuilder(root) as builder:
        db.bulk_load(builder.at("HEAD", judged=False).graph)
    return attach(build_report(db, str(root), "HEAD^..HEAD"), root, "HEAD^..HEAD", cache=False)


@pytest.mark.parametrize(
    ("ext", "base", "head", "callers"),
    [
        (
            "py",
            "def total(x, y=0):\n    return x\n",
            "def total(x, y):\n    return x\n",
            "from defs import total\ndef first(x, y):\n    return total(x) + total(x, y)\n"
            "def second(x, y):\n    return total(x,y) + total(x)\n"
            "def twice(x):\n    return total(x) + total(x)\n",
        ),
        (
            "go",
            "package shop\nfunc total(x int, y ...int) int { return x }\n",
            "package shop\nfunc total(x, y int) int { return x }\n",
            "package shop\nfunc first(x,y int) int {\n    return total(x) + total(x, y)\n}\n"
            "func second(x,y int) int {\n    return total(x,y) + total(x)\n}\n"
            "func twice(x int) int {\n    return total(x) + total(x)\n}\n",
        ),
    ],
)
def test_the_wrong_call_is_kept_once_when_another_call_on_the_line_fits(tmp_path, ext, base, head, callers):
    defs, users = f"defs.{ext}", f"users.{ext}"
    files = {defs: base, users: callers}
    if ext == "go":
        files["go.mod"] = "module example.invalid/shop\n\ngo 1.21\n"
    report = _report(tmp_path, files, {defs: head})
    assert "error" not in report["checks"]
    raw = deepcopy(report)
    findings = [f for f in report["findings"] if f["rule"] == "broken-call"]
    assert len(findings) == 1 and findings[0]["facts"]["broken_sites"] == 4
    rows = callers.splitlines()
    call_lines = [i for i, line in enumerate(rows, 1) if "return total" in line]
    first, second, twice = call_lines
    expected = [
        (first, rows[first - 1].index("total")),
        (second, rows[second - 1].rindex("total")),
        (twice, rows[twice - 1].index("total")),
        (twice, rows[twice - 1].rindex("total")),
    ]
    assert [(e["line"], e["column"]) for e in findings[0]["evidence"]] == expected
    joined = joined_evidence(report, 15)
    outside = {r["name"]: r for r in joined["outside_callers"]}
    assert (outside["first"]["tier"], outside["first"]["called_at"]) == ("uses_it", [[first, rows[first - 1].rindex("total")]])
    assert (outside["second"]["tier"], outside["second"]["called_at"]) == ("uses_it", [[second, rows[second - 1].index("total")]])
    assert (outside["twice"]["tier"], outside["twice"]["called_at"]) == ("will_break", [[twice, expected[-1][1]]])
    text = render_markdown(report)
    assert " Was " in text and ", now " in text
    assert f"`{users}:{first}` (column {expected[0][1] + 1})" in text
    assert report == raw


def test_the_typescript_call_only_the_dependency_report_knows_stays(tmp_path):
    before = "export function total(x: number): number { return x; }\n"
    after = "export function total(x: number, y: number): number { return x + y; }\n"
    caller = 'import { total } from "./defs";\nexport function caller(x: number) {\n  return total(x);\n}\n'
    report = _report(tmp_path, {"defs.ts": before, "caller.ts": caller}, {"defs.ts": after})
    view = joined_evidence(report, 15)
    assert any(row["tier"] == "will_break" and row["file_path"] == "caller.ts" for row in view["outside_callers"])


@pytest.mark.parametrize(
    ("ext", "before", "after", "caller"),
    [
        (
            "py",
            "from dataclasses import dataclass\n\n@dataclass\nclass Order:\n    total: int = 1\n    price: int = 2\n",
            "from dataclasses import dataclass\n\n@dataclass\nclass Order:\n    total: int = 1\n",
            "from defs import Order\n\ndef old_field(order: Order):\n    return order.price\n",
        ),
        (
            "ts",
            "export class Order {\n  total = 1;\n  price = 2;\n}\n",
            "export class Order {\n  total = 1;\n}\n",
            'import { Order } from "./defs";\nexport function oldField(order: Order) { return order.price; }\n',
        ),
    ],
)
def test_a_removed_field_use_stays_in_the_stronger_section(tmp_path, ext, before, after, caller):
    path, users = f"defs.{ext}", f"caller.{ext}"
    report = _report(tmp_path, {path: before, users: caller}, {path: after})
    view = joined_evidence(report, 15)
    assert report["fields"][0]["named_at"]
    assert view["fields"][0]["named_at"] == []
    comment = render_markdown(report)
    use_line = len(caller.splitlines())
    assert comment.count(f"`{users}:{use_line}`") == 1
    assert "`Order.price`" in comment


def test_only_the_same_target_side_and_cause_in_the_visible_checks_can_join():
    def site(symbol, *, side="RIGHT", rule="broken-call", column=2):
        return {
            "symbol": symbol,
            "path": "caller.py",
            "line": 4,
            "column": column,
            "side": side,
            "rule": rule,
            "reason": "missing y",
            "target_name": "total",
        }

    common = "defs.py:total:Function"
    other = "elsewhere.py:total:Function"
    head = site(common)
    before = site(common, side="LEFT")
    wrong_cause = site(common, rule="async-contract")
    second_target = site(other)
    trimmed = site(common, column=20)
    visible = {
        "symbol": common,
        "rule": "broken-call",
        "severity": "error",
        "evidence": [
            head,
            before | {"line": 5},
            before | {"line": 6},
            trimmed,
        ],
    }
    hidden = {"symbol": other, "rule": "broken-call", "severity": "error", "evidence": [second_target]}
    report = {
        "findings": [visible, hidden],
        "outside_callers": [
            {
                "id": "caller.py:use:Function",
                "called_at": [[4, 2], [4, 20]],
                "tier": "will_break",
                "why": "",
                "broken_occurrences": [head, before, wrong_cause, second_target, trimmed],
            }
        ],
    }
    view = joined_evidence(report, 1)
    assert view["findings"][0]["evidence"][0]["comment_reason"] == "missing y"
    assert "comment_reason" not in view["findings"][0]["evidence"][3]
    assert "comment_reason" not in view["findings"][1]["evidence"][0]
    row = view["outside_callers"][0]
    assert row["tier"] == "will_break" and row["called_at"] == [[4, 2], [4, 20]]


def test_a_line_only_finding_needs_one_possible_occurrence_to_join():
    target = "defs.py:total:Function"
    first = {
        "symbol": target,
        "target_name": "total",
        "path": "caller.py",
        "line": 4,
        "column": 2,
        "side": "RIGHT",
        "rule": "broken-call",
        "reason": "missing y",
    }
    finding = {"symbol": target, "rule": "broken-call", "severity": "error", "evidence": [{"path": "caller.py", "line": 4}]}
    row = {"id": "caller.py:use:Function", "called_at": [[4, 2], [4, 20]], "tier": "will_break", "why": "missing y"}
    report = {"findings": [finding], "outside_callers": [row | {"broken_occurrences": [first, first | {"column": 20}]}]}
    ambiguous = joined_evidence(report, 15)
    assert ambiguous["outside_callers"][0]["called_at"] == [[4, 2], [4, 20]]
    assert "column" not in ambiguous["findings"][0]["evidence"][0]
    report["outside_callers"][0]["broken_occurrences"].pop()
    unique = joined_evidence(report, 15)
    assert unique["findings"][0]["evidence"][0]["column"] == 2
    assert unique["outside_callers"][0]["called_at"] == [[4, 20]]


@pytest.mark.parametrize(("line", "places"), [(4, [[4, 2], [4, 20]]), (11, [[n, 2] for n in range(1, 12)])])
def test_a_weaker_finding_gives_its_location_signature_and_fix_to_the_dependency_verdict(line, places):
    site = {
        "symbol": "defs.py:total:Function",
        "target_name": "total",
        "path": "caller.py",
        "line": line,
        "column": 2,
        "side": "RIGHT",
        "rule": "broken-call",
        "reason": "missing y",
    }
    report = {
        "findings": [
            {
                "symbol": site["symbol"],
                "rule": "broken-call",
                "severity": "warning",
                "evidence": [site],
                "facts": {"previous_signature": "(x)", "signature": "(x, y)"},
                "suggestion": "Give y a default.",
            }
        ],
        "outside_callers": [
            {
                "id": "caller.py:use:Function",
                "called_at": places,
                "tier": "will_break",
                "why": "missing y",
                "broken_occurrences": [site],
            }
        ],
    }
    joined = joined_evidence(report, 15)
    assert joined["findings"][0]["evidence"][0]["comment_in_caller"]
    links = _Links(None, None)
    assert not markdown_lines(joined, links.loc)
    caller = joined["outside_callers"][0]
    caller.update({"file_path": "caller.py", "start_line": 1, "reaches": ["total"]})
    rendered = "\n".join(_outside_callers(joined, links, 15))
    assert f"`caller.py:{line}:3` missing y · Was `(x)`, now `(x, y)`. · Give y a default." in rendered
    if line == 4:
        assert "4:3, 4:21" in rendered
    else:
        assert "… (11 places)" in rendered


def test_a_removed_call_beyond_the_checks_limit_has_one_visible_owner(tmp_path):
    callers = "from defs import total\n\n" + "".join(f"def caller_{n}():\n    return total()\n\n" for n in range(12))
    report = _report(
        tmp_path,
        {"defs.py": "def total():\n    return 0\n", "caller.py": callers},
        {"defs.py": "value = 0\n"},
    )
    raw = deepcopy(report)
    lines = {i for i, line in enumerate(callers.splitlines(), 1) if "return total" in line}
    visible = joined_evidence(report, 15)
    removed = {line for ref in visible["removed"][0]["referenced_by"] for line in ref["lines"]}
    assert not (lines & removed)
    surviving = {place[0] for row in visible["outside_callers"] for place in row["called_at"]}
    shown = {e["line"] for f in visible["findings"] for e in f["evidence"][:3]}
    assert lines <= surviving | shown
    assert not (lines & surviving & shown)

    limited = joined_evidence(report, 4)
    spill = {line for ref in limited["removed"][0]["referenced_by"] for line in ref["lines"]}
    limited_callers = {place[0] for row in limited["outside_callers"] for place in row["called_at"]}
    assert spill & lines
    assert not (spill & limited_callers)
    assert lines <= limited_callers | shown | spill
    assert report == raw


@pytest.mark.parametrize(
    ("options", "section", "call_place", "cap"),
    [
        (["--no-checks"], "Callers outside the diff", "| `first` | `caller.go:3` | 4 |", None),
        ([], "Graph checks", "`caller.go:4`", None),
        (["--no-checks", "--json"], "⚠️ Removed, but still referenced", "`caller.go:7`", 1),
    ],
)
def test_pr_names_the_old_definition_once_when_caller_evidence_moves(tmp_path, options, section, call_place, cap):
    root = write_repo(
        tmp_path / "shop",
        {
            "go.mod": "module example.invalid/shop\n\ngo 1.21\n",
            "defs.go": "package shop\n\nfunc total() int { return 4 }\n",
            "caller.go": "package shop\n\nfunc first() int {\n    return total()\n}\nfunc second() int {\n    return total()\n}\n",
        },
    )
    git(root, "commit", "-qm", "base")
    (root / "defs.go").write_text("package shop\n")
    git(root, "commit", "-qam", "remove total")

    result = CliRunner().invoke(cli, ["pr", "--repo", str(root), "--base", "HEAD~1", *options], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    comment = render_markdown(json.loads(result.stdout), limit=cap) if cap is not None else result.stdout
    assert comment.count("`defs.go:3`") == 1
    owner = next(part for part in comment.split("\n#### ") if part.startswith(section))
    assert "`defs.go:3`" in owner
    assert owner.count(call_place) == 1


def test_a_removed_row_outside_its_own_limit_cannot_carry_the_old_definition():
    symbol = "defs.go:total:Function"
    site = {
        "symbol": symbol,
        "target_name": "total",
        "path": "caller.go",
        "line": 4,
        "column": None,
        "side": "RIGHT",
        "rule": "removed-still-referenced",
        "reason": "it is gone",
    }
    report = {
        "outside_callers": [{"tier": "will_break", "called_at": [[4]], "why": "it is gone", "broken_occurrences": [site]}],
        "removed": [
            {
                "id": "defs.go:other:Function",
                "name": "other",
                "file_path": "defs.go",
                "old_line": 2,
                "referenced_by": [{"file_path": "other.go", "lines": [3]}],
            },
            {
                "id": symbol,
                "name": "total",
                "file_path": "defs.go",
                "old_line": 3,
                "referenced_by": [{"file_path": "caller.go", "lines": [4]}, {"file_path": "hidden.go", "lines": [5]}],
            },
        ],
    }
    raw = deepcopy(report)
    visible = joined_evidence(report, 1)
    assert visible["removed"][1]["referenced_by"] == [{"file_path": "hidden.go", "lines": [5]}]
    assert "`defs.go:3`" in visible["outside_callers"][0]["why"]
    assert "`defs.go:3`" not in joined_evidence(report, 2)["outside_callers"][0]["why"]
    assert report == raw


def test_a_shared_check_reason_is_written_once_in_its_row():
    evidence = [
        {"path": "caller.py", "line": line, "comment_reason": reason}
        for line, reason in [(2, "missing y"), (4, "missing y"), (6, "unexpected x")]
    ]
    report = {
        "findings": [
            {
                "title": "Calls break",
                "path": "defs.py",
                "line": 1,
                "rule": "broken-call",
                "severity": "error",
                "evidence": evidence,
            }
        ],
    }
    rendered = "\n".join(markdown_lines(report, _Links(None, None).loc))
    assert rendered.count("missing y") == 1
    assert "`caller.py:2`, `caller.py:4` — missing y" in rendered
    assert "`caller.py:6` — unexpected x" in rendered


def test_a_line_only_call_does_not_survive_when_both_occurrences_were_transferred():
    gone = {
        "symbol": "defs.py:gone:Function",
        "target_name": "gone",
        "path": "caller.py",
        "line": 9,
        "column": None,
        "side": "RIGHT",
        "rule": "removed-still-referenced",
        "reason": "it is gone",
    }
    altered = gone | {"symbol": "defs.py:keep:Function", "target_name": "keep", "column": 23, "rule": "broken-call", "reason": "missing y"}
    report = {
        "findings": [{"symbol": site["symbol"], "rule": site["rule"], "severity": "error", "evidence": [site]} for site in (gone, altered)],
        "outside_callers": [
            {
                "id": "caller.py:use:Function",
                "tier": "will_break",
                "called_at": [[9], [9, 23], [11]],
                "broken_occurrences": [gone, altered, gone | {"line": 11}],
            }
        ],
    }
    view = joined_evidence(report, 15)
    assert view["outside_callers"][0]["called_at"] == [[11]]
