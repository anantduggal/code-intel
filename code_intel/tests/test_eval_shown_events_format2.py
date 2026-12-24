"""eval/review/shown_events.py reading tool events saved in format 2: each reply is what the model was shown, and a
runner's own cut says where it sits (eval/review/README.md, "What a runner saves for each tool call").

With the record exact, the lines a runner dropped are proved unshown instead of doubted, so a long read, a long grep,
a long MCP reply or a long diff no longer puts the draw in doubt. A draw without the marker is read as before.
Synthetic events; the file under review is shop/cart.py.
"""

from __future__ import annotations

import pytest

from eval.review import shown_events as se

pytestmark = pytest.mark.measuring

MARKER = "\n[... the runner dropped the middle of this output ...]\n"


def draw(*events: dict) -> dict:
    return {"tool_events_format": 2, "tool_events": list(events)}


def cmd(script: str, reply: str, cut: dict | None = None) -> dict:
    return {"type": "command_execution", "command": ["bash", "-lc", script], "reply": reply, "reply_cut": cut}


def runner_cut(output: str, head_lines: int, tail_lines: int) -> tuple[str, dict]:
    """*output* as a runner that kept its first and last lines shows it: (reply, reply_cut)."""
    rows = output.splitlines(keepends=True)
    head, tail = "".join(rows[:head_lines]), "".join(rows[-tail_lines:])
    return head + MARKER + tail, {"head": len(head), "tail": len(tail), "lines": len(rows)}


def manifest(d: dict, **kw: object) -> dict:
    return se.manifest(d, **kw)  # type: ignore[arg-type]  # change= is the new argument these specs ask for


def spans(m: dict, path: str = "shop/cart.py", side: str = "head") -> list[tuple[int, int]]:
    return sorted((s["start"], s["end"]) for s in m["shown"] if s["path"] == path and s["side"] == side)


def lines(n: int, first: int = 1, text: str = "x = total + 1  # a row of ordinary length") -> str:
    return "".join(f"{text} {k}\n" for k in range(first, first + n))


# -- a whole reply is whole, however long ------------------------------------------------------------------------------


def test_a_whole_reply_longer_than_the_old_cut_is_whole():
    out = "".join(f"{k:6}\t{text}\n" for k, text in enumerate(lines(400).splitlines(), 1))
    assert len(out) > se.CUT
    m = se.manifest(draw(cmd("nl -ba shop/cart.py | sed -n '1,400p'", out)))
    assert (spans(m), m["partial"], m["partial_paths"]) == ([(1, 400)], False, [])


def test_the_manifest_says_which_format_it_read():
    assert se.manifest(draw(cmd("head -n 5 shop/cart.py", lines(5))))["events_format"] == 2


def test_a_draw_without_the_marker_is_read_as_before():
    out = "".join(f"{k:6}\t{text}\n" for k, text in enumerate(lines(400).splitlines(), 1))
    m = se.manifest({"tool_events": [cmd("nl -ba shop/cart.py | sed -n '1,400p'", out)]})
    assert "shop/cart.py" in m["partial_paths"]  # a reply this long was saved cut: its read is in doubt


# -- a runner's cut: its two ends are shown, its middle is proved unshown ---------------------------------------------


def test_a_runner_cut_read_credits_its_two_ends_and_proves_the_middle_unshown():
    reply, cut = runner_cut(lines(1000), 128, 100)
    m = se.manifest(draw(cmd("cat shop/cart.py", reply, cut)))
    assert (spans(m), m["partial"], m["partial_paths"]) == ([(1, 128), (901, 1000)], False, [])


def test_a_line_the_runner_cut_through_counts_as_shown():
    out = lines(1000)
    h = out.index("+ 1  # a row of ordinary length 129\n")  # the head ends inside line 129
    t = len(out) - out.index("ordinary length 901\n")  # the tail starts inside line 901
    reply = out[:h] + MARKER + out[-t:]
    m = se.manifest(draw(cmd("cat shop/cart.py", reply, {"head": h, "tail": t, "lines": 1000})))
    assert spans(m) == [(1, 129), (901, 1000)]


def test_the_full_line_count_places_a_read_of_unknown_length_only_when_it_is_the_only_read():
    # alone, a read of unknown length is placed by the line count: all of b.py, 700 lines
    reply, cut = runner_cut(lines(700), 128, 100)
    m = se.manifest(draw(cmd("cat shop/b.py", reply, cut)))
    assert (spans(m, "shop/b.py"), m["partial"], m["partial_paths"]) == ([(1, 128), (601, 700)], False, [])
    # after 300 lines of a.py, b.py's length is not known: a stated range is only an upper bound (a.py may have
    # ended first), so b.py's tail cannot be placed, and both files are in doubt
    reply, cut = runner_cut(lines(300) + lines(700), 128, 100)
    m = se.manifest(draw(cmd("sed -n '1,300p' shop/a.py; cat shop/b.py", reply, cut)))
    assert (spans(m, "shop/a.py"), spans(m, "shop/b.py")) == ([(1, 128)], [])
    assert (m["partial"], m["partial_paths"]) == (False, ["shop/a.py", "shop/b.py"])


def test_a_runner_cut_grep_shows_its_two_ends_and_no_draw_wide_cut():
    out = "".join(f"shop/cart.py:{k}:    total = total + {k}\n" for k in range(1, 501))
    reply, cut = runner_cut(out, 50, 50)
    m = se.manifest(draw(cmd("grep -rn total shop", reply, cut)))
    assert spans(m) == [(1, 50), (451, 500)]
    assert (m["partial"], m["reasons"]) == (False, {})


def test_a_runner_cut_mcp_reply_places_both_ends_and_no_draw_wide_cut():
    rows = [f"{k}. helper_{k} [shop/util.py:{k}-{k}] -- matched: total\n" for k in range(2, 80)]
    out = "## Results\n1. apply_discount [shop/cart.py:10-14] -- matched: apply discount\n" + "".join(rows)
    out += "80. route [shop/api.py:5-6] -- matched: discount route\n"
    reply, cut = runner_cut(out, 40, 30)
    assert len(reply) > se.CUT  # long enough that a reader without the format would call it saved cut
    call = {"type": "mcp_tool_call", "tool": "search", "arguments": {"query": "discount"}, "reply": reply, "reply_cut": cut}
    m = se.manifest(draw(call))
    assert (spans(m), spans(m, "shop/api.py")) == ([(10, 14)], [(5, 6)])
    assert (m["partial"], m["reasons"]) == (False, {})


# -- a diff the runner cut: the tail's first rows have no header to place them -----------------------------------------


def change_diff() -> str:
    cart = "".join(f" kept {k}\n" for k in range(1, 101)) + "+added\n"
    return (
        "diff --git a/shop/cart.py b/shop/cart.py\n--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -1,100 +1,101 @@\n"
        + cart
        + "diff --git a/shop/api.py b/shop/api.py\n--- a/shop/api.py\n+++ b/shop/api.py\n@@ -5,3 +5,4 @@\n kept\n kept\n kept\n+x\n"
    )


CHANGE = change_diff()  # 113 lines: cut to its first 40 and last 60, the tail starts at cart.py's row 50


def test_diff_rows_at_the_top_of_a_runner_cut_tail_are_unplaced():
    reply, cut = runner_cut(CHANGE, 40, 60)
    m = se.manifest(draw(cmd("git diff origin/main...HEAD", reply, cut)))
    assert spans(m) == [(1, 36)] and spans(m, "shop/api.py") == [(5, 8)]
    assert (m["partial"], m["reason_detail"].get("unplaced:diff_tail")) == (True, 1)


def test_the_changes_own_diff_places_the_rows_at_the_top_of_its_tail():
    reply, cut = runner_cut(CHANGE, 40, 60)
    m = manifest(draw(cmd("git diff origin/main...HEAD", reply, cut)), change=CHANGE)
    assert spans(m) == [(1, 36), (50, 101)] and spans(m, "shop/cart.py", "base") == [(1, 36), (50, 100)]
    assert (m["partial"], m["reasons"]) == (False, {})


# -- a record that does not fit, and a runner's own file reads ---------------------------------------------------------


def test_a_reply_cut_that_does_not_fit_its_reply_is_bad():
    m = se.manifest(draw(cmd("cat shop/cart.py", lines(3), {"head": 10**6, "tail": 5, "lines": 3})))
    assert (m["partial"], m["reasons"].get("bad_reply_cut")) == (True, 1)


def test_a_runners_own_file_read_is_placed_by_its_numbered_lines():
    read = {"type": "file_read", "path": "shop/cart.py", "reply": "    41\ttotal = 0\n    42\treturn total\n", "reply_cut": None}
    m = se.manifest(draw(read))
    assert [(s["path"], s["start"], s["end"], s["by"]) for s in m["shown"]] == [("shop/cart.py", 41, 42, "file_read")]
    assert (m["partial"], m["reasons"]) == (False, {})


# -- second pass: a cut in the middle of a row, and a read that printed less than its range ----------------------------
# A runner cuts by characters, so its tail almost always starts inside a row and its head ends inside one. A grep row
# names its own place, so a row cut through its path or number names a wrong one, or none. And a read's stated range is
# only an upper bound: a file can end first. Positions that assume an earlier read printed its whole range credit a
# subset of what was shown, so they are safe. A length worked out from the line count is not: it then credits lines
# that were never shown and none that were, with no doubt. The guards pin what holds.

ROWS = [4000 + 3 * k for k in range(600)]  # the matched lines, all past 4000: a credit below 4000 is a misread


def char_cut(output: str, head: int, tail: int) -> tuple[str, dict]:
    """*output* as a runner that cuts by characters shows it: its first *head* and last *tail* characters."""
    h, t = output[:head], output[len(output) - tail :]
    return h + MARKER + t, {"head": len(h), "tail": len(t), "lines": len(output.splitlines())}


def test_a_tail_that_starts_inside_a_grep_rows_number_credits_no_line_by_it():
    out = "".join(f"{n}:    total = total + {n}\n" for n in ROWS)
    start = out.index("\n5500:") + 2  # the tail starts "500:", inside 5500's number
    reply, cut = char_cut(out, 1000, len(out) - start)
    m = se.manifest(draw(cmd("grep -n total shop/cart.py", reply, cut)))
    assert [s for s in spans(m) if s[0] < 4000] == []


def test_a_tail_that_starts_inside_a_grep_rows_path_or_number_puts_no_doubt_on_the_draw():
    out = "".join(f"shop/cart.py:{n}:    total = total + {n}\n" for n in ROWS)
    start = out.index("\nshop/cart.py:5500:") + len("\nshop/cart.py:5")  # the tail starts "500:    total"
    reply, cut = char_cut(out, 1000, len(out) - start)
    m = se.manifest(draw(cmd("grep -rn total shop", reply, cut)))
    assert (m["partial"], [s for s in spans(m) if s[0] < 4000]) == (False, [])


def test_a_head_that_ends_inside_a_grep_rows_number_credits_no_line_by_it():
    out = "".join(f"{n}:    total = total + {n}\n" for n in ROWS)
    reply, cut = char_cut(out, out.index("\n4900:") + 3, 500)  # the head ends "49"
    m = se.manifest(draw(cmd("grep -n total shop/cart.py", reply, cut)))
    assert ([s for s in spans(m) if s[0] < 4000], m["partial"]) == ([], False)


def test_a_read_that_printed_less_than_its_range_leaves_the_read_of_unknown_length_in_doubt():
    # head -n 200 of a 120-line file, then all of a 400-line one: the model saw cart.py 1-8 and 301-400
    reply, cut = runner_cut(lines(120, text="a = 1") + lines(400), 128, 100)
    m = se.manifest(draw(cmd("head -n 200 shop/a.py; cat shop/cart.py", reply, cut)))
    truth = set(range(1, 9)) | set(range(301, 401))
    assert all(set(range(a, b + 1)) <= truth for a, b in spans(m))  # never a line it did not show
    assert "shop/cart.py" in m["partial_paths"]  # and the lines it did show are credited or in doubt


def test_reads_of_stated_length_that_overran_their_files_credit_only_lines_shown():
    # head -n 200 of a 120-line file, then head -n 300 of a longer one: the model saw cart.py 1-8 and 201-300
    reply, cut = runner_cut(lines(120, text="a = 1") + lines(300), 128, 100)
    m = se.manifest(draw(cmd("head -n 200 shop/a.py; head -n 300 shop/cart.py", reply, cut)))
    truth = set(range(1, 9)) | set(range(201, 301))
    assert all(set(range(a, b + 1)) <= truth for a, b in spans(m))
    assert {"shop/a.py", "shop/cart.py"} <= set(m["partial_paths"])
