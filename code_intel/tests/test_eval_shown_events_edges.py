"""eval/review/shown_events.py at its edges: what a command put on the screen, read from the record alone.

The stage tool reads this manifest to tell "never shown" (CONTEXT) from "shown and ignored". A span claimed for lines
that never reached the screen turns the first into the second with no trace; a span missed with no ``partial`` reason
does the reverse. The passing specs pin what the writer gets right (pipes, numbered greps, folders); each strict xfail
is one gap, and its marker comes off with the fix. Synthetic commands only; the file under review is shop/cart.py.
"""

from __future__ import annotations

import json

import pytest

from eval.review import shown_events as se

pytestmark = pytest.mark.measuring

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


# -- third pass: a cut diff that is the change's own diff ---------------------------------------------------------------
# A cut `git diff` whose (file, hunk header) sequence is a prefix of the change's own sequence IS the change's diff: its
# hidden rest is the change's hunks, so only the files of the entries it did not finish (the one it ended inside, an
# incomplete last line ignored, and every later one) are in doubt ("cut_diff") and the draw stays whole. Any other cut diff keeps the draw-wide "cut". Each cut point k below is a save that cut at k
# characters (``cut=k``), so the fixture needs no padding.

GAP = pytest.mark.xfail(strict=True)


def change_diff(context: int = 3) -> str:
    """Two files, three hunks: the change's own diff, as `git diff base...head` prints it."""

    def hunk(old: int, new: int) -> str:
        rows = 2 * context + 1
        body = "".join(f" kept row {old + k}\n" for k in range(rows - 1)) + "+added row\n"
        return f"@@ -{old},{rows - 1} +{new},{rows} @@\n{body}"

    return (
        "diff --git a/shop/cart.py b/shop/cart.py\n--- a/shop/cart.py\n+++ b/shop/cart.py\n"
        + hunk(30 - context, 30 - context)
        + hunk(90 - context, 91 - context)
        + "diff --git a/shop/api.py b/shop/api.py\n--- a/shop/api.py\n+++ b/shop/api.py\n"
        + hunk(10 - context, 10 - context)
    )


CHANGE = change_diff()
SHOW = "commit 0123abcd\nAuthor: A <a@example.com>\n\n    fix totals\n\n"  # git show's lines before the diff


def saved(text: str, marker: str, past: int) -> tuple[str, int]:
    """A save of *text* cut *past* characters after *marker*: (what was saved, where it was cut)."""
    k = text.index(marker) + past
    return text[:k], k


def manifest_of(script: str, text: str, marker: str, past: int, **kw) -> dict:
    output, k = saved(text, marker, past)
    return se.manifest({"tool_events": [run(script, output)]}, cut=k, **kw)


BOTH = ["shop/api.py", "shop/cart.py"]


@GAP
@pytest.mark.parametrize(
    ("script", "text", "marker", "past", "doubted"),
    [
        ("git diff origin/main...HEAD", CHANGE, "@@ -87", 30, BOTH),  # inside cart.py's second hunk
        ("git --no-pager diff main...HEAD", CHANGE, "+++ b/shop/api.py", 5, ["shop/api.py"]),  # cart.py finished
        ("git diff origin/main...HEAD", CHANGE, "@@ -87", 8, BOTH),  # inside a hunk header: "@@ -87,6" is ignored
        ("git show HEAD", SHOW + CHANGE, "@@ -87", 30, BOTH),  # the head's own commit: its header lines are not diff rows
    ],
    ids=["inside-a-hunk", "between-files", "inside-a-header", "git-show-head"],
)
def test_a_cut_diff_that_begins_the_changes_own_doubts_only_the_files_it_did_not_finish(script, text, marker, past, doubted):
    m = manifest_of(script, text, marker, past, change=CHANGE)
    assert (m["partial"], m["reasons"], m["partial_paths"]) == (False, {}, doubted)
    assert "cut_diff" in m["path_reasons"]


@pytest.mark.parametrize(
    "text",
    [
        change_diff(context=5),  # more context (-U5): other hunk headers
        "diff --git a/shop/other.py b/shop/other.py\n--- a/shop/other.py\n+++ b/shop/other.py\n" + CHANGE,  # other revs
    ],
    ids=["more-context", "another-file-first"],
)
def test_a_cut_diff_that_is_not_the_changes_own_stays_draw_wide(text):
    m = manifest_of("git diff HEAD~5", text, "+++ b/shop/cart.py", 60, change=CHANGE)
    assert (m["partial"], m["reasons"].get("cut")) == (True, 1)


def test_without_the_change_a_cut_diff_stays_draw_wide():
    m = manifest_of("git diff origin/main...HEAD", CHANGE, "@@ -87", 30)
    assert (m["partial"], m["reasons"].get("cut")) == (True, 1)


@GAP
def test_a_cut_diff_limited_to_named_paths_doubts_only_those_paths():
    # `git diff REV -- shop/cart.py` can print only shop/cart.py: with or without the change, the doubt is that file's
    cart = CHANGE.split("diff --git a/shop/api.py")[0]
    m = manifest_of("git diff HEAD~5 -- shop/cart.py", cart, "@@ -87", 30)
    assert (m["partial"], m["partial_paths"]) == (False, ["shop/cart.py"])


@GAP
def test_the_command_line_takes_the_changes_diff(tmp_path):
    output, k = saved(CHANGE, "@@ -87", 30)
    draw, diff, out = tmp_path / "d.json", tmp_path / "change.diff", tmp_path / "m.json"
    draw.write_text(json.dumps({"tool_events": [run("git diff origin/main...HEAD", output)]}))
    diff.write_text(CHANGE)
    assert se.main([str(draw), "--diff", str(diff), "--cut", str(k), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["partial"] is False


# -- fourth pass: a program the reader does not know -------------------------------------------------------------------
# A program outside the reader's lists that printed was read as showing no code, so a draw that ran tests, a
# linter or a script read as whole although its output can quote any file. The default is now the one events
# already have (unknown_events): a program not known to show no code, that printed, puts the draw in doubt, with the
# program in reason_detail. Programs known to print no repo code keep the draw whole.
FAILURE = (
    "_____ test_total _____\n    def test_total():\n>       assert total([1, 2]) == 4\nE       assert 3 == 4\n\n"
    "shop/cart.py:41: in total\n    return sum(items)\nshop/test_cart.py:7: AssertionError\n1 failed\n"
)
RUFF = "shop/cart.py:41:5: F841 Local variable `x` is assigned to but never used\n   |\n40 | def total(items):\n41 |     x = 1\n"


def one_command(script: str, output: str) -> dict:
    return se.manifest({"tool_events": [run(script, output)]})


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


# -- fifth pass: lines past a counter, a patch without -p, and reads that never reach the screen -----------------------
# A counter counts only the stream the pipe hands it: an earlier stage's stderr goes to the screen past it, and a
# traceback quotes the line it failed on. Some git log options print a patch with no -p. The other way round: a command
# inside <(...), $(...) or a here-document prints nothing to the screen itself, so the files it reads are not lines the
# model saw (only what the command around it printed is). Each strict xfail is one gap; its marker comes off with the
# fix. The guards pin what holds.

TRACEBACK = (
    'Traceback (most recent call last):\n  File "shop/cart.py", line 41, in total\n    return sum(items)\n'
    "TypeError: unsupported operand\n0\n"
)
LOG_PATCH = (
    "commit abc123\n\n    fix totals\n\ndiff --git a/shop/cart.py b/shop/cart.py\n--- a/shop/cart.py\n+++ b/shop/cart.py\n"
    "@@ -40,3 +40,3 @@\n def total(items):\n-    return sum(items)\n+    return sum(items, 0)\n \n"
)


@pytest.mark.parametrize("script", ["python3 check.py | wc -l", "pytest -q | grep -c FAILED"], ids=["wc", "grep-c"])
def test_an_earlier_stages_stderr_reaches_the_screen_past_a_counter(script):
    assert one_command(script, TRACEBACK)["partial"] is True


@pytest.mark.parametrize("script", ["pytest -q | wc -l", "pytest -q 2>&1 | wc -l"], ids=["stdout", "both-streams"])
def test_a_counter_that_printed_only_its_count_keeps_the_draw_whole(script):
    assert one_command(script, "7\n")["partial"] is False


@pytest.mark.parametrize("option", ["-U5", "--unified=5", "--patch-with-stat", "--cc"])
def test_a_git_log_option_that_prints_a_patch_is_read_like_p(option):
    shown = se.shown_by_command(f"git log {option} -2", LOG_PATCH)
    assert (shown.unplaced, sorted(shown.partial_paths)) == (False, ["shop/cart.py"])


def test_git_log_p_and_stat_hold():
    patch = se.shown_by_command("git log -p -2", LOG_PATCH)
    stat = se.shown_by_command("git log --stat -2", "commit abc123\n shop/cart.py | 2 +-\n")
    assert (sorted(patch.partial_paths), stat.unplaced, sorted(stat.partial_paths)) == (["shop/cart.py"], False, [])


def test_a_process_substitution_is_no_file_and_shows_only_what_its_command_printed():
    shown = se.shown_by_command("cat <(sed -n 1,50p shop/cart.py)", "def total(items):\n")
    assert all(path == "shop/cart.py" and end <= 50 for path, _, end in shown.head)  # not "(", "sed", "1,50p", nor 51-
    assert shown.head or shown.unplaced


def test_a_process_substitution_that_is_only_counted_shows_nothing():
    shown = se.shown_by_command("wc -l <(cat shop/cart.py)", "120 /dev/fd/63\n")
    assert (shown.head, shown.unplaced) == ([], False)


def test_a_here_document_quoted_with_a_backslash_is_input_not_commands():
    shown = se.shown_by_command("cat > notes.txt <<\\EOF\ncat shop/cart.py\nEOF\necho ok", "ok\n")
    assert (shown.head, shown.unplaced) == ([], False)


def test_a_here_document_quoted_with_quotes_is_input_not_commands():
    shown = se.shown_by_command("cat > notes.txt <<'EOF'\ncat shop/cart.py\nEOF\necho ok", "ok\n")
    assert (shown.head, shown.unplaced) == ([], False)


@pytest.mark.parametrize(
    ("script", "output"), [("X=$(cat shop/cart.py)", ""), ("X=$(cat shop/cart.py); echo ok", "ok\n")], ids=["silent", "echo-ok"]
)
def test_a_read_inside_a_command_substitution_is_not_a_line_on_the_screen(script, output):
    assert se.shown_by_command(script, output).head == []


# -- sixth pass: what a counter prints -----------------------------------------------------------------------------------
# A counted pipe keeps the draw whole only when its output holds only count rows. A row that starts with a number is not
# a count row when the rest of it is code: a numbered source line, or a linter's "41 |" gutter, reached the screen past
# the counter on stderr.


@pytest.mark.parametrize("output", ["    41\treturn sum(items)\n3\n", "41 |     x = 1\n3\n"], ids=["numbered-line", "linter-gutter"])
def test_a_numbered_code_row_past_a_counter_is_not_a_count(output):
    assert one_command("python3 check.py | wc -l", output)["partial"] is True


@pytest.mark.parametrize("output", ["3\n", "  12  40 300 shop/cart.py\n", "shop/cart.py:4\n"], ids=["count", "wc-all", "grep-c"])
def test_a_counters_own_rows_keep_the_draw_whole(output):
    assert one_command("python3 check.py | wc -l", output)["partial"] is False
