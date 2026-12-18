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


@pytest.mark.parametrize(
    "script",
    ["git log -p -1 -- shop/cart.py", "git show HEAD~5 -- shop/cart.py"],
)
def test_a_diff_of_an_older_commit_is_not_the_changes_sides(script):
    # its line numbers are the file's at that commit, not at the change's base or head
    out = "commit abc\n--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -400,6 +400,9 @@\n x\n"
    shown = se.shown_by_command(script, out)
    assert (shown.head, shown.base, shown.unplaced or bool(shown.partial_paths)) == ([], [], True)  # per-path: its files


def test_a_diff_cut_by_head_shows_the_rows_it_printed_not_the_hunk_its_header_names():
    out = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -1,300 +1,400 @@\n a\n b\n"
    shown = se.shown_by_command("git diff origin/main...HEAD | head -5", out)
    assert (shown.head, shown.base) == ([("shop/cart.py", 1, 2)], [("shop/cart.py", 1, 2)])


def test_sed_reads_two_files_as_one_stream_so_its_range_is_not_each_files():
    shown = se.shown_by_command("sed -n '1,20p' shop/a.py shop/b.py", "x\n" * 20)
    assert ("shop/b.py", 1, 20) not in shown.head and (shown.unplaced or "shop/b.py" in shown.partial_paths)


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


@pytest.mark.parametrize("script", ["head -n -5 shop/cart.py", "head -c 100 shop/cart.py"])
def test_head_counts_that_are_not_first_lines_are_not_read_as_lines_one_to_ten(script):
    shown = se.shown_by_command(script, "x\n" * 30)
    assert (shown.head, shown.unplaced or bool(shown.partial_paths)) == ([], True)  # per-path: the file


def test_a_range_past_the_streams_end_shows_nothing():
    assert se.shown_by_command("head -50 shop/cart.py | sed -n '60,70p'", "").head == []


# -- lines shown, but the record says not, with no partial reason ------------------------------------------------------


@pytest.mark.parametrize("script", ["cat -s shop/cart.py", "cat -v shop/cart.py"])
def test_cat_flags_that_take_no_value_keep_the_file(script):
    # -s/-v take a value for nl, not for cat
    assert se.shown_by_command(script, "def total(): ...\n").head == [("shop/cart.py", 1, END)]


@pytest.mark.parametrize("script", ["sed -En '1,40p' shop/cart.py", "sed -ne '1,40p' shop/cart.py", "sed -nE '1,40p' shop/cart.py"])
def test_sed_n_in_a_flag_cluster_is_still_sed_n(script):
    assert se.shown_by_command(script, "def total(): ...\n").head == [("shop/cart.py", 1, 40)]


def test_a_path_left_absolute_is_never_silently_kept_where_no_gold_can_match_it():
    # an event's absolute cwd with no --root: the stage tool compares paths exactly, so the read would count for nothing
    m = se.manifest({"tool_events": [run("sed -n '1,80p' shop/cart.py") | {"cwd": "/work/repo"}]})
    assert m["partial"] or all(not s["path"].startswith("/") for s in m["shown"])


def test_a_command_saved_without_its_output_is_bare_like_a_call_saved_without_its_reply():
    m = se.manifest({"tool_events": [run("grep -rn total shop", reply=None)]})
    assert m["partial"] is True


# -- partial with nothing unplaced on the screen -----------------------------------------------------------------------


@pytest.mark.parametrize(("script", "output"), [("grep total shop/cart.py | wc -l", "2\n"), ("rg total shop | wc -l", "7\n")])
def test_a_count_of_grep_rows_shows_no_code(script, output):
    shown = se.shown_by_command(script, output)
    assert (shown.head, shown.unplaced) == ([], False)


def test_bare_strings_of_non_tool_events_are_not_missing_tool_events():
    assert se.manifest({"tool_events": ["agent_message", "reasoning"]})["partial"] is False


# -- second pass: the reworked writer ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "output", "head"),
    [
        ("if [ -f shop/cart.py ]; then cat shop/cart.py; fi", "x", [("shop/cart.py", 1, END)]),
        ("time cat shop/cart.py", "x", [("shop/cart.py", 1, END)]),
        ("timeout 5 cat shop/cart.py", "x", [("shop/cart.py", 1, END)]),
        ("! grep -n total shop/cart.py", "41:total\n", [("shop/cart.py", 41, 41)]),
        ("{ cd shop; cat cart.py; }", "x", [("shop/cart.py", 1, END)]),  # a group runs in this shell: its cd stays
    ],
)
def test_a_stage_led_by_a_shell_keyword_is_the_command_after_it(script, output, head):
    assert se.shown_by_command(script, output).head == head


@pytest.mark.parametrize("script", ["for f in shop/a.py shop/b.py; do sed -n 1,40p $f; done", "F=shop/cart.py; cat $F"])
def test_a_file_named_by_a_variable_is_not_a_file_named_dollar(script):
    shown = se.shown_by_command(script, "x")
    assert all("$" not in path for path, _, _ in shown.head) and (shown.unplaced or shown.relative)


def test_the_cut_a_caller_gives_is_the_cut_the_diff_reader_uses():
    body = "".join(f" line{i:04d} padding padding padding\n" for i in range(100))
    diff = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -1,400 +1,400 @@\n" + body  # whole: 3458 chars, under the cut given
    shown = se.shown_by_command("git diff | head -103", diff, cut=10**6)
    assert (shown.head, shown.base) == ([("shop/cart.py", 1, 100)], [("shop/cart.py", 1, 100)])


def test_a_hunk_past_the_output_cap_is_capped_like_a_read():
    # the same 1000 lines through cat are credited 1-128 and long_output; through a new file's hunk, all 1000
    new = "--- /dev/null\n+++ b/shop/new.py\n@@ -0,0 +1,1000 @@\n" + "".join(f"+x{i}\n" for i in range(400))
    shown = se.shown_by_command("git diff", new[:2000])
    assert ("shop/new.py", 1, 1000) not in shown.head and shown.long_output


# -- fourth pass: a program the reader does not know -------------------------------------------------------------------
# A program outside the reader's lists that printed is read today as showing no code, so a draw that ran tests, a
# linter or a script reads as whole although its output can quote any file. The safe default is the one events
# already have (unknown_events): a program not known to show no code, that printed, puts the draw in doubt, with the
# program in reason_detail. Programs known to print no repo code keep the draw whole.

GAP = pytest.mark.xfail(strict=True)
FAILURE = (
    "_____ test_total _____\n    def test_total():\n>       assert total([1, 2]) == 4\nE       assert 3 == 4\n\n"
    "shop/cart.py:41: in total\n    return sum(items)\nshop/test_cart.py:7: AssertionError\n1 failed\n"
)
RUFF = "shop/cart.py:41:5: F841 Local variable `x` is assigned to but never used\n   |\n40 | def total(items):\n41 |     x = 1\n"


def one_command(script: str, output: str) -> dict:
    return se.manifest({"tool_events": [run(script, output)]})


@GAP
@pytest.mark.parametrize(
    ("script", "output"),
    [
        ("pytest -q", FAILURE),
        ("python -m pytest -q", FAILURE),  # python names no file, and still prints the tests' code
        ("make test", FAILURE),
        ("bash run_checks.sh", "def total(items):\n    return sum(items)\n"),  # a shell running a script file
        ("ruff check shop", RUFF),  # a linter quoting the lines it flags
        ("python -c 'import inspect, shop.cart; print(inspect.getsource(shop.cart))'", "def total(items):\n"),
    ],
    ids=["pytest", "python-m-pytest", "make", "shell-script", "linter", "python-c"],
)
def test_a_program_not_known_to_show_no_code_that_printed_puts_the_draw_in_doubt(script, output):
    m = one_command(script, output)
    assert m["partial"] and any(k.startswith("unplaced:") for k in m["reason_detail"])


@GAP
def test_nice_is_a_wrapper_like_timeout():
    m = one_command("nice -n 5 grep -rn total shop", "shop/cart.py:41:    return total\n")
    assert [(s["path"], s["start"]) for s in m["shown"]] == [("shop/cart.py", 41)]


@pytest.mark.parametrize(
    ("script", "output"),
    [
        ("ls shop", "cart.py\napi.py\n"),
        ("find shop -name '*.py'", "shop/cart.py\nshop/api.py\n"),
        ("git status --short", " M shop/cart.py\n"),
        ("git log --oneline -3", "abc123 fix totals\n"),
        ("wc -l shop/cart.py", "120 shop/cart.py\n"),
        ("pwd", "/work/repo\n"),
    ],
    ids=["ls", "find-names", "git-status", "git-log", "wc", "pwd"],
)
def test_a_program_known_to_show_no_code_keeps_the_draw_whole(script, output):
    assert one_command(script, output)["partial"] is False
