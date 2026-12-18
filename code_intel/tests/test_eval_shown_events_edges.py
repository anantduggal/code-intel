"""eval/review/shown_events.py at its edges: what a command put on the screen, read from the record alone.

The stage tool reads this manifest to tell "never shown" (CONTEXT) from "shown and ignored". A span claimed for lines
that never reached the screen turns the first into the second with no trace; a span missed with no ``partial`` reason
does the reverse. The passing specs pin what the writer gets right (pipes, numbered greps, folders); each strict xfail
is one gap, and its marker comes off with the fix. Synthetic commands only; the file under review is shop/cart.py.
"""

from __future__ import annotations

import pytest

from eval.review import shown_events as se

END = se.TO_END
GAP = pytest.mark.xfail(strict=True)


def run(script: str, reply: str | None = "x") -> dict:
    event = {"type": "command_execution", "command": ["bash", "-lc", script]}
    return event if reply is None else event | {"reply": reply}


# -- what holds ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "output", "head"),
    [
        ("nl -ba shop/cart.py | sed -n '30,80p' | grep total", "    41\ttotal\n", [("shop/cart.py", 41, 41)]),
        ("sed -n '30,80p' shop/cart.py | nl | grep total", "     5\ttotal\n", [("shop/cart.py", 34, 34)]),
        ("nl -ba shop/cart.py | sed -n '30,80p' | grep -n total", "12:    41\ttotal\n", [("shop/cart.py", 41, 41)]),
        ("tail -n +100 shop/cart.py | nl -ba | grep total", "     3\ttotal\n", [("shop/cart.py", 102, 102)]),
        ("cat -n shop/cart.py | head -50 | tail -10", "x", [("shop/cart.py", 41, 50)]),
        ("cd $X && cd /work/repo && sed -n 1,9p shop/cart.py", "x", [("/work/repo/shop/cart.py", 1, 9)]),
    ],
)
def test_a_pipe_places_the_lines_its_last_stage_printed(script, output, head):
    shown = se.shown_by_command(script, output)
    assert (shown.head, shown.unplaced, shown.relative) == (head, False, False)


@pytest.mark.parametrize("script", ["cd .. && cat x.py", "cd pkg && cd ../.. && cat x.py", "cd $X && cd ../.. && cat shop/cart.py"])
def test_a_dotdot_never_climbs_back_out_of_a_folder_the_record_does_not_place(script):
    shown = se.shown_by_command(script, "x")
    assert (shown.head, shown.relative) == ([], True)


# -- lines claimed shown that never reached the screen -----------------------------------------------------------------


@GAP
@pytest.mark.parametrize(
    "script",
    ["git log -p -1 -- shop/cart.py", "git show HEAD~5 -- shop/cart.py"],
)
def test_a_diff_of_an_older_commit_is_not_the_changes_sides(script):
    # its line numbers are the file's at that commit, not at the change's base or head
    out = "commit abc\n--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -400,6 +400,9 @@\n x\n"
    shown = se.shown_by_command(script, out)
    assert (shown.head, shown.base, shown.unplaced) == ([], [], True)


@GAP
def test_a_diff_cut_by_head_shows_the_rows_it_printed_not_the_hunk_its_header_names():
    out = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -1,300 +1,400 @@\n a\n b\n"
    shown = se.shown_by_command("git diff origin/main...HEAD | head -5", out)
    assert (shown.head, shown.base) == ([("shop/cart.py", 1, 2)], [("shop/cart.py", 1, 2)])


@GAP
def test_sed_reads_two_files_as_one_stream_so_its_range_is_not_each_files():
    shown = se.shown_by_command("sed -n '1,20p' shop/a.py shop/b.py", "x\n" * 20)
    assert ("shop/b.py", 1, 20) not in shown.head and shown.unplaced


@GAP
@pytest.mark.parametrize(
    ("script", "output", "head"),
    [
        ("(cd pkg && cat x.py) ; cat y.py", "x", [("pkg/x.py", 1, END), ("y.py", 1, END)]),  # the cd ends with the subshell
        ("(cd pkg && cat x.py); cat y.py", "x", [("pkg/x.py", 1, END), ("y.py", 1, END)]),  # ');' is two separators
        ("(cd pkg && cat x.py)&& cat y.py", "x", [("pkg/x.py", 1, END), ("y.py", 1, END)]),
    ],
)
def test_a_subshells_cd_ends_with_it_and_glued_separators_split(script, output, head):
    assert se.shown_by_command(script, output).head == head


@GAP
@pytest.mark.parametrize("script", ["head -n -5 shop/cart.py", "head -c 100 shop/cart.py"])
def test_head_counts_that_are_not_first_lines_are_not_read_as_lines_one_to_ten(script):
    shown = se.shown_by_command(script, "x\n" * 30)
    assert (shown.head, shown.unplaced) == ([], True)


@GAP
def test_a_range_past_the_streams_end_shows_nothing():
    assert se.shown_by_command("head -50 shop/cart.py | sed -n '60,70p'", "").head == []


# -- lines shown, but the record says not, with no partial reason ------------------------------------------------------


@GAP
@pytest.mark.parametrize("script", ["cat -s shop/cart.py", "cat -v shop/cart.py"])
def test_cat_flags_that_take_no_value_keep_the_file(script):
    # -s/-v take a value for nl, not for cat
    assert se.shown_by_command(script, "def total(): ...\n").head == [("shop/cart.py", 1, END)]


@GAP
@pytest.mark.parametrize("script", ["sed -En '1,40p' shop/cart.py", "sed -ne '1,40p' shop/cart.py", "sed -nE '1,40p' shop/cart.py"])
def test_sed_n_in_a_flag_cluster_is_still_sed_n(script):
    assert se.shown_by_command(script, "def total(): ...\n").head == [("shop/cart.py", 1, 40)]


@GAP
def test_a_path_left_absolute_is_never_silently_kept_where_no_gold_can_match_it():
    # an event's absolute cwd with no --root: the stage tool compares paths exactly, so the read would count for nothing
    m = se.manifest({"tool_events": [run("sed -n '1,80p' shop/cart.py") | {"cwd": "/work/repo"}]})
    assert m["partial"] or all(not s["path"].startswith("/") for s in m["shown"])


@GAP
def test_a_command_saved_without_its_output_is_bare_like_a_call_saved_without_its_reply():
    m = se.manifest({"tool_events": [run("grep -rn total shop", reply=None)]})
    assert m["partial"] is True


# -- partial with nothing unplaced on the screen -----------------------------------------------------------------------


@GAP
@pytest.mark.parametrize(("script", "output"), [("grep total shop/cart.py | wc -l", "2\n"), ("rg total shop | wc -l", "7\n")])
def test_a_count_of_grep_rows_shows_no_code(script, output):
    shown = se.shown_by_command(script, output)
    assert (shown.head, shown.unplaced) == ([], False)


@GAP
def test_bare_strings_of_non_tool_events_are_not_missing_tool_events():
    assert se.manifest({"tool_events": ["agent_message", "reasoning"]})["partial"] is False
