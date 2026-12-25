"""The sticky comment says what moved since the last report (code_intel.pr.since).

The state round-trips through the comment itself; the line compares findings only when both runs' checks were
complete; a second push on a real two-commit repo names the symbol it added and counts the one it dropped, and reading
the earlier comment costs no extra request.
"""

from __future__ import annotations

import pytest

from code_intel.pr.markdown import MARKER, render_markdown
from code_intel.pr.since import MAX_ITEMS, read_state, since_line, state_comment, state_of
from code_intel.tests.graph_fixture import build_python_graph
from code_intel.tests.review_fixture import CART_HEAD, HEAD_FILES, build_head_db, git, load_graph_db, make_shop_pr_repo
from code_intel.tests.test_pr_report import FakeGitHub, invoke_pr, write_event

COMPLETE = {"schema": "code-intel.review/1", "notes": []}


def _report(changed=(), callers=(), findings=(), affected=3, checks=COMPLETE) -> dict:
    r = {
        "changed": [{"id": f"shop/cart.py:{n}:Function", "name": n} for n in changed],
        "outside_callers": [{"id": f"shop/checkout.py:{n}:Function", "name": n} for n in callers],
        "counts": {"affected": affected},
    }
    if checks is not None:
        r["findings"] = [{"id": fid, "severity": sev} for fid, sev in findings]
        r["checks"] = checks
    return r


def _since(prev: dict, cur: dict, prev_head: str = "a" * 40, head: str = "b" * 40) -> str:
    """The line the second of two runs prints. Every case here has an earlier comment, so there always is one."""
    line = since_line(read_state(state_comment(prev, prev_head)), cur, head)
    assert line is not None
    return line


def test_the_state_round_trips_through_the_comment_and_stays_hidden() -> None:
    r = _report(changed=["price_of"], callers=["checkout"], findings=[("f1", "error")])
    line = state_comment(r, "c0ffee" * 7)
    assert line.startswith("<!-- ") and line.endswith(" -->") and line.count("-->") == 1
    assert read_state("some text\n" + line + "\nmore") == state_of(r, "c0ffee" * 7)
    assert "price_of" not in line  # symbol ids are hashed: the line stays short whatever the names
    wrong_shape = '<!-- code-intel:state {"v":1,"head":"x","changed":"oops","callers":[],"findings":[],"affected":1} -->'
    for body in (None, "", "<!-- code-intel:state {not json} -->", '<!-- code-intel:state {"v":99} -->', wrong_shape):
        assert read_state(body) is None, body


def test_findings_new_fixed_and_still_open() -> None:
    prev = _report(findings=[("f1", "error"), ("f2", "warning")])
    cur = _report(findings=[("f2", "warning"), ("f3", "error"), ("i9", "info")])
    line = _since(prev, cur)
    assert line == "**Since the last report** (`aaaaaaaa`): 1 new finding, 1 fixed, 1 still open"


def test_changed_symbols_callers_and_dependents() -> None:
    prev = _report(changed=["price_of", "legacy_discount"], callers=["checkout"], affected=4)
    cur = _report(changed=["price_of", "bulk_price", "bulk_tax", "bulk_ship", "bulk_wrap"], callers=["checkout", "receipt"], affected=6)
    line = _since(prev, cur)
    assert "4 more changed symbols (`bulk_price`, `bulk_tax`, `bulk_ship`, …)" in line
    assert "1 no longer changed" in line
    assert "1 new caller outside the diff" in line
    assert "dependents 4 → 6" in line
    assert "finding" not in line  # same (empty) findings: nothing to say


def test_nothing_moved_and_the_same_commit() -> None:
    r = _report(changed=["price_of"], findings=[("f1", "error")])
    assert _since(r, r, "a" * 40, "a" * 40) == (
        "**Since the last report** (same commit `aaaaaaaa`): no change in findings, changed symbols, callers or dependents."
    )


@pytest.mark.parametrize(
    "checks",
    [
        {"schema": "code-intel.review/1", "error": "GitError: bad tree"},
        {"schema": "code-intel.review/1", "notes": ["12 lower-ranked finding(s) not shown"]},
    ],
)
def test_incomplete_checks_never_count_a_finding_as_fixed(checks) -> None:
    prev = _report(findings=[("f1", "error"), ("f2", "error")])
    crashed = _report(findings=[], checks=checks)
    line = _since(prev, crashed)
    assert "fixed" not in line and "findings not compared (the graph checks did not run completely)" in line
    assert "fixed" not in _since(crashed, prev)  # and the run after a crash has nothing to compare against


def test_checks_off_on_both_runs_says_nothing_about_findings() -> None:
    r = _report(changed=["price_of"], checks=None)
    assert "finding" not in _since(r, r).replace("no change in findings", "")


def test_a_list_too_long_to_keep_is_not_compared() -> None:
    many = [f"s{i}" for i in range(MAX_ITEMS + 1)]
    prev = _report(changed=many)
    assert state_of(prev, None)["changed"] is None
    line = _since(prev, _report(changed=["price_of"]))
    assert "changed symbol" not in line and "no longer changed" not in line


def test_the_comment_carries_the_state_under_the_marker_and_the_line_under_the_title() -> None:
    r = {
        **_report(changed=["price_of"]),
        "changed": [
            {
                "id": "shop/cart.py:price_of:Function",
                "name": "price_of",
                "kind": "Function",
                "file_path": "shop/cart.py",
                "start_line": 4,
                "change": "modified",
                "callers": 1,
            }
        ],
        "removed": [],
        "outside_callers": [],
        "dead_code": [],
        "hubs": [],
        "tests": [],
        "tiers": {},
        "counts": {
            "changed": 1,
            "files": 1,
            "affected": 0,
            "will_break": 0,
            "may_not_fit": 0,
            "uses_it": 0,
            "likely_affected": 0,
            "may_need_testing": 0,
            "outside_callers": 0,
        },
    }
    body = render_markdown(r, state=state_comment(r, "f" * 40), since="**Since the last report** (`ffffffff`): x")
    lines = body.splitlines()
    assert lines[0] == MARKER and lines[1].startswith("<!-- code-intel:state ")
    assert body.index("**Since the last report**") < body.index("#### Changed symbols")
    assert render_markdown(r).splitlines()[1] == lines[2]  # without a state, nothing else moves


CART_PUSH2 = CART_HEAD.replace(
    'def legacy_discount(product):\n    return product.get("old_discount", 0)\n',
    "def bulk_price(products):\n    return [price_of(p) for p in products]\n",
)


def test_a_second_push_says_what_it_changed_and_reads_the_comment_once(tmp_path, monkeypatch) -> None:
    root = make_shop_pr_repo(tmp_path / "repo")
    db = build_head_db(root, tmp_path)
    fake = FakeGitHub()
    first = invoke_pr((root, db), write_event(tmp_path, root), fake, monkeypatch, "--post", "--no-checks")
    assert first.exit_code == 0, first.output
    body = next(c["body"] for c in fake.comments if MARKER in c["body"])
    assert "<!-- code-intel:state " in body and "Since the last report" not in body  # first report: nothing to compare

    # push 2: legacy_discount goes, bulk_price (calling price_of) comes
    graph = build_python_graph(root, {**HEAD_FILES, "shop/cart.py": CART_PUSH2})
    git(root, "commit", "-q", "-am", "push 2: bulk prices instead of the legacy discount")
    (tmp_path / "push2").mkdir()
    db2 = load_graph_db(graph, tmp_path / "push2" / "graph.db")
    gets_before = sum(1 for m, p in fake.requests if m == "GET")
    second = invoke_pr((root, db2), write_event(tmp_path, root), fake, monkeypatch, "--post", "--no-checks")
    assert second.exit_code == 0, second.output
    assert "updated comment" in second.output
    body = next(c["body"] for c in fake.comments if MARKER in c["body"])
    head1 = git(root, "rev-parse", "HEAD~1").strip()[:8]
    line = next(x for x in body.splitlines() if x.startswith("**Since the last report**"))
    assert line.startswith(f"**Since the last report** (`{head1}`): ")
    assert "1 more changed symbol (`bulk_price`)" in line and "1 no longer changed" in line
    assert sum(1 for m, p in fake.requests if m == "GET") - gets_before == 1  # one listing, reused for the edit


def test_previous_file_for_a_dry_run(tmp_path, monkeypatch) -> None:
    root = make_shop_pr_repo(tmp_path / "repo")
    db = build_head_db(root, tmp_path)
    event = write_event(tmp_path, root)
    out = tmp_path / "comment.md"
    first = invoke_pr((root, db), event, None, monkeypatch, "--no-checks", "--output", str(out))
    assert first.exit_code == 0, first.output
    assert "Since the last report" not in first.output
    again = invoke_pr((root, db), event, None, monkeypatch, "--no-checks", "--previous", str(out))
    assert again.exit_code == 0, again.output
    assert "**Since the last report** (same commit" in again.output
