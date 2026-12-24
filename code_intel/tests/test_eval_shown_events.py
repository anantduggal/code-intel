"""eval/review/shown_events.py: what a reviewer with tools put in front of itself, from its own saved tool events, as
the stage tool's "shown" manifest. Synthetic draws; the file under review is shop/cart.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.review import shown_events as se

pytestmark = pytest.mark.measuring

END = se.TO_END


@pytest.mark.parametrize(
    ("script", "output", "head"),
    [
        # only the pipe's last stage reaches the screen
        ("nl -ba shop/cart.py | sed -n '30,80p'", "", [("shop/cart.py", 30, 80)]),
        ("cat shop/cart.py | head -50", "", [("shop/cart.py", 1, 50)]),
        ("nl -ba shop/cart.py | sed -n '100,$p'", "", [("shop/cart.py", 100, END)]),
        ("tail -n +100 shop/cart.py | head -n 5", "", [("shop/cart.py", 100, 104)]),
        ("sed -n '1,20p;300,320p' shop/cart.py", "", [("shop/cart.py", 1, 20), ("shop/cart.py", 300, 320)]),
        ("head -n 40 shop/cart.py", "", [("shop/cart.py", 1, 40)]),
        ("cat -n shop/a.py shop/b.py", "", [("shop/a.py", 1, END), ("shop/b.py", 1, END)]),
        ("git blame -L 30,50 shop/cart.py", "", [("shop/cart.py", 30, 50)]),
        # placed by the numbers in the output
        ("grep -n total shop/cart.py", "41:    return total\n58:total = 1", [("shop/cart.py", 41, 41), ("shop/cart.py", 58, 58)]),
        (
            "grep -rn -A 1 total shop",
            "shop/cart.py:41:  total\nshop/cart.py-42-  pass\n--\nshop/api.py:5:x",
            [
                ("shop/cart.py", 41, 42),  # a match and its context row: one span
                ("shop/api.py", 5, 5),
            ],
        ),
        ("nl -ba shop/cart.py | grep total", "    41\treturn total", [("shop/cart.py", 41, 41)]),
        ("cat shop/cart.py | grep -n total", "41:return total", [("shop/cart.py", 41, 41)]),
        ("sed -n '30,80p' shop/cart.py | nl | grep total", "     5\ttotal", [("shop/cart.py", 34, 34)]),  # nl counts from 30
        (
            "sed -n '1,3p' shop/a.py; grep -n total shop/cart.py",
            "import x\n\nx = 1\n41:total",
            [
                ("shop/a.py", 1, 3),
                ("shop/cart.py", 41, 41),
            ],
        ),
        # where the command ran, and what it wrote elsewhere
        ("cd shop && nl -ba cart.py | sed -n '35,45p' 2>/dev/null", "", [("shop/cart.py", 35, 45)]),
        ("sed -n '1,5p' < shop/cart.py", "", [("shop/cart.py", 1, 5)]),
        # shows no code
        ("wc -l shop/cart.py", "120 shop/cart.py", []),
        ("grep -l total -r shop", "shop/cart.py", []),
        ("python --version", "Python 3.12.1", []),  # a program asked about itself
        ("pytest -q | wc -l", "7", []),  # counted, not printed
        ("git log --oneline -3", "abc fix", []),
        ("sed -n '1,80p' shop/cart.py > /tmp/x; wc -l /tmp/x", "80 /tmp/x", []),  # to a file, not the screen
        ("head -n 5 shop/cart.py 2>/dev/null >> /tmp/x", "", []),
    ],
)
def test_the_lines_a_command_put_on_the_screen(script, output, head):
    shown = se.shown_by_command(script, output)
    assert (shown.head, shown.unplaced) == (head, False)


@pytest.mark.parametrize(
    ("script", "output", "paths"),
    [
        ("tail -n 30 shop/cart.py", "x", ["shop/cart.py"]),  # the last lines of a file of unknown length
        ("sed -n '/def total/,/^def /p' shop/cart.py", "def total(): ...", ["shop/cart.py"]),
        ("git --no-pager show HEAD~1:shop/cart.py | sed -n '1,40p'", "def total(): ...", ["shop/cart.py"]),
        ("cat shop/a.py shop/b.py | grep -n x", "3:x", ["shop/a.py", "shop/b.py"]),  # numbers of a stream of two files
        ("nl -ba shop/cart.py | awk 'NR>3'", "     4\tx", ["shop/cart.py"]),
        ("grep total shop/cart.py", "    return total", ["shop/cart.py"]),  # one file, no numbers
        ("awk '/total/' shop/cart.py", "    return total", ["shop/cart.py"]),
    ],
)
def test_a_named_file_printed_with_nothing_to_place_it_makes_only_that_file_partial(script, output, paths):
    shown = se.shown_by_command(script, output)
    assert (shown.head, shown.unplaced, sorted(shown.partial_paths)) == ([], False, paths)


@pytest.mark.parametrize(
    ("script", "output"),
    [
        ("rg total shop", "shop/cart.py:    return total"),  # no line numbers, files of a folder
        ("grep -r total shop", "shop/cart.py:    return total"),
        ("rg -l total shop | xargs sed -n '1,20p'", "def total(): ..."),  # files the record does not name
        ("python3 - <<'EOF'\nprint(open('shop/cart.py').read())\nEOF", "def total(): ..."),
        ("cat $F", "def total(): ..."),
    ],
)
def test_code_printed_from_files_the_record_does_not_name_makes_the_draw_partial(script, output):
    shown = se.shown_by_command(script, output)
    assert (shown.head, shown.unplaced, shown.partial_paths) == ([], True, {})


@pytest.mark.parametrize(
    ("script", "cwd", "head"),
    [
        ("cd pkg && cd .. && cat x.py", "", [("x.py", 1, END)]),
        ("cd pkg && rg -n foo", "", [("pkg/utils.py", 12, 12)]),  # grep's paths are the folder's too
        ("sed -n '1,5p' utils.py", "pkg", [("pkg/utils.py", 1, 5)]),  # a cwd the event saved
        ("cd ~ && cat /work/repo/pkg/utils.py", "", [("/work/repo/pkg/utils.py", 1, END)]),  # an absolute path
        ("cd $X && cd /work/repo && cat pkg/u.py", "", [("/work/repo/pkg/u.py", 1, END)]),
    ],
)
def test_reads_are_placed_from_the_folder_the_command_was_in(script, cwd, head):
    shown = se.shown_by_command(script, "utils.py:12:foo", cwd)
    assert (shown.head, shown.relative) == (head, False)


@pytest.mark.parametrize(
    "script",
    ["cd $PKG && sed -n '30,80p' utils.py", "cd - && cat utils.py", "cd .. && cat x.py", "cd `dirname $F` && cat ../../x.py"],
)
def test_a_read_from_a_folder_the_record_does_not_say_is_placed_nowhere_and_makes_the_draw_partial(script):
    shown = se.shown_by_command(script, "")
    assert (shown.head, shown.relative) == ([], True)
    m = se.manifest(codex(run(script)))
    assert (m["shown"], m["partial"], m["reasons"]) == ([], True, {"relative_path": 1})


def test_a_diffs_paths_are_the_repos_whatever_folder_it_ran_in():
    out = "--- a/pkg/u.py\n+++ b/pkg/u.py\n@@ -1,3 +1,4 @@\n x\n-y\n+z\n+w\n v\n"
    shown = se.shown_by_command("cd $X && git diff", out)
    assert (shown.head, shown.base, shown.relative) == ([("pkg/u.py", 1, 4)], [("pkg/u.py", 1, 3)], False)


def test_a_cwd_the_event_saved_places_its_reads():
    m = se.manifest(codex(run("sed -n '1,5p' utils.py") | {"cwd": "/work/repo/pkg"}), root="/work/repo")
    assert [(s["path"], s["start"], s["end"]) for s in m["shown"]] == [("pkg/utils.py", 1, 5)]


def test_a_diff_a_command_printed_shows_both_sides_of_the_rows_it_printed():
    out = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -33,3 +35,4 @@ def total(items):\n x\n-y\n+z\n+w\n v\n"
    shown = se.shown_by_command("git diff origin/main...HEAD -- shop/cart.py", out)
    assert (shown.head, shown.base, shown.from_output) == ([("shop/cart.py", 35, 38)], [("shop/cart.py", 33, 35)], True)
    rows = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -10,3 +10,3 @@\n a\n-b\n+B\n c\n"
    shown = se.shown_by_command("git show", rows + "\n--- a/shop/api.py\n+++ b/shop/api.py\n@@ -1 +1 @@\n-p\n+q\n")
    assert (shown.head, shown.base) == (
        [("shop/cart.py", 10, 12), ("shop/api.py", 1, 1)],
        [("shop/cart.py", 10, 12), ("shop/api.py", 1, 1)],
    )


def test_a_diff_saved_cut_shows_the_rows_saved_and_its_open_hunks_file_is_partial():
    out = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -33,9 +35,11 @@ def total(items):\n x\n+" + "y" * se.CUT  # cut mid-row
    shown = se.shown_by_command("git diff", out)
    assert (shown.head, shown.base) == ([("shop/cart.py", 35, 36)], [("shop/cart.py", 33, 33)])
    assert shown.partial_paths == {"shop/cart.py": {"long_output"}}  # its hunk ran on past the save
    whole = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -33,9 +35,11 @@\n x\n+y\n"  # | head: what was printed, whole
    assert se.shown_by_command("git diff | head -5", whole).partial_paths == {}


LONG = ("y" * 39 + "\n") * 100  # 4000 bytes of 40-byte lines, saved cut at 2000: 50 whole lines saved


@pytest.mark.parametrize(
    ("script", "output", "budget", "head", "short"),
    [
        ("cat shop/cart.py", "x\n" * 40, 0, [("shop/cart.py", 1, END)], []),  # whole and short: all of it was shown
        ("cat shop/cart.py", LONG, 0, [("shop/cart.py", 1, 50)], ["shop/cart.py"]),  # strict: the saved prefix only
        ("sed -n '1,200p' shop/cart.py", LONG, 0, [("shop/cart.py", 1, 50)], ["shop/cart.py"]),
        ("sed -n '1,200p' shop/cart.py", LONG, 40000, [("shop/cart.py", 1, 200)], []),  # 125 + 125 lines of 160 bytes
        ("sed -n '1,400p' shop/cart.py", LONG, 40000, [("shop/cart.py", 1, 125), ("shop/cart.py", 276, 400)], ["shop/cart.py"]),
        ("cat shop/cart.py", LONG, 40000, [("shop/cart.py", 1, 125)], ["shop/cart.py"]),  # its end unknown: head only
        (  # two reads share the budget in output order: the second's head is what the first left
            "sed -n '1,100p' shop/a.py; sed -n '1,200p' shop/b.py",
            LONG,
            40000,
            [("shop/a.py", 1, 100), ("shop/b.py", 1, 25), ("shop/b.py", 76, 200)],
            ["shop/b.py"],
        ),
        ("grep -n x shop/z.py; sed -n '1,400p' shop/cart.py", LONG, 0, [], ["shop/cart.py"]),  # after other output: none
        (  # head's "==> f <==" lines are output too: the prefix's 50 lines are 1 + a.py's 40 + 2 + b.py's first 7
            "head -n 40 shop/a.py shop/b.py",
            "==> shop/a.py <==\n" + LONG,
            0,
            [("shop/a.py", 1, 40), ("shop/b.py", 1, 7)],
            ["shop/b.py"],
        ),
    ],
)
def test_a_read_saved_cut_is_credited_only_with_what_reached_the_model(script, output, budget, head, short):
    shown = se.shown_by_command(script, output, output_bytes=budget)
    shown.head = [s for s in shown.head if s[0] != "shop/z.py"]
    assert (shown.head, sorted(p for p, why in shown.partial_paths.items() if "long_output" in why)) == (head, short)


def test_the_cap_and_its_assumption_are_in_the_manifest():
    m = se.manifest(codex(run("cat shop/cart.py", LONG)))
    assert (m["partial"], m["partial_paths"], m["path_reasons"], m["shown"][0]["end"]) == (False, ["shop/cart.py"], {"long_output": 1}, 50)
    assert m["cap"] == {"mode": "strict", "output_bytes": 0, "line_bytes": se.LINE_BYTES, "cut": se.CUT}
    assert se.manifest(codex(run("cat shop/cart.py", LONG)), output_bytes=40000)["cap"]["mode"] == "bytes"
    assert se.manifest(codex(run("cat shop/cart.py", None)))["reasons"] == {"events_bare": 1}  # no output saved


def test_a_path_left_absolute_without_a_root_says_so_and_with_one_is_the_repos():
    draw = codex(run("sed -n '1,80p' shop/cart.py") | {"cwd": "/work/repo"})
    assert se.manifest(draw)["reasons"] == {"absolute_path": 1}
    m = se.manifest(draw, root="/work/repo/")
    assert (m["partial"], m["shown"][0]["path"]) == (False, "shop/cart.py")


def test_a_saved_command_is_its_shell_script_whether_saved_as_a_string_or_an_argv_list():
    script = "nl -ba f.py | sed -n '1,9p'"
    assert se.script_of(["bash", "-lc", script]) == se.script_of(f'bash -lc "{script}"') == script
    assert se.script_of(["rg", "-n", "a|b", "src"]) == "rg -n 'a|b' src"


REPLY = "## Results\n1. apply_discount [shop/cart.py:10-14] -- matched: apply discount\n"


def codex(*events: dict | str) -> dict:
    return {"tool_events": list(events)}


def run(script: str, reply: str | None = "") -> dict:
    event = {"type": "command_execution", "command": ["bash", "-lc", script]}
    return event if reply is None else event | {"reply": reply}


def test_a_codex_draws_manifest_has_every_span_with_what_showed_it():
    draw = codex(
        {"type": "mcp_tool_call", "tool": "search", "arguments": '{"query": "apply discount"}', "reply": REPLY},
        {"type": "mcp_tool_call", "tool": "review_context", "arguments": {}, "reply": "- risky call (shop/api.py:5)"},
        run("nl -ba shop/cart.py | sed -n '30,80p'"),
    )
    m = se.manifest(draw)
    assert m["shown"] == [
        {"path": "shop/api.py", "side": "head", "start": 5, "end": 5, "by": "review_context"},
        {"path": "shop/cart.py", "side": "head", "start": 10, "end": 14, "by": "mcp_reply"},
        {"path": "shop/cart.py", "side": "head", "start": 30, "end": 80, "by": "file_read"},
    ]
    assert (m["partial"], m["reasons"], m["calls"], m["commands"]) == (False, {}, 2, {"placed": 1})


ROWS_MANY = "".join(f"shop/cart.py:{k}:total\n" for k in range(1, 200))  # saved cut
ROWS_ONE = "".join(f"{k}:total\n" for k in range(1, 400))  # saved cut


@pytest.mark.parametrize(
    ("script", "rows", "paths"),
    [
        ("grep -n total shop/cart.py", ROWS_ONE, ["shop/cart.py"]),  # literally one file: only it is in doubt
        ("rg -n total shop/cart.py", ROWS_ONE, ["shop/cart.py"]),
        ("git grep -n total -- shop/cart.py", ROWS_ONE, ["shop/cart.py"]),
        ("grep -rn total shop", ROWS_MANY, None),  # recursive
        ("grep -Rn total shop", ROWS_MANY, None),
        ("grep -n total shop", ROWS_ONE, None),  # a folder argument
        ("grep -n total shop/*.py", ROWS_MANY, None),  # an unexpanded glob
        ("grep -n total shop/a.py shop/b.py", ROWS_MANY, None),  # two files
        ("rg -n total shop", ROWS_MANY, None),  # rg searches a folder
        ("git grep -n total", ROWS_MANY, None),  # the whole repo
        ("find shop -name '*.py' | xargs grep -n total", ROWS_MANY, None),
        ("find shop -name '*.py' -exec grep -n total {} +", ROWS_MANY, None),
        ("bash -c 'grep -n total shop/*.py'", ROWS_MANY, None),  # a nested shell
    ],
)
def test_only_a_literally_single_file_grep_saved_cut_keeps_the_draw_whole(script, rows, paths):
    m = se.manifest(codex(run(script, rows)))
    if paths is None:
        assert m["partial"] is True  # its rows could be any file's: the whole draw is in doubt
    else:
        assert (m["partial"], m["partial_paths"]) == (False, paths)


def test_each_draw_wide_reason_says_where_it_came_from():
    long = "x" * se.CUT
    diff = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -1,3 +1,3 @@\n a\n-b\n+c\n" + long
    draw = codex(
        {"type": "mcp_tool_call", "tool": "query", "arguments": {}, "reply": REPLY + long},
        run("git diff origin/main...HEAD", diff),
        run("grep -rn total shop", "shop/cart.py:41:t\n" + long),
        run("python3 -c 'print(open(\"shop/cart.py\").read())'", "def total(): ..."),
        run("rg -l total shop | xargs cat", "def total(): ..."),
        run("cat $F", "x"),
    )
    m = se.manifest(draw)
    assert m["reasons"] == {"cut": 3, "unplaced": 3}
    assert m["reason_detail"] == {
        "cut:git diff": 1,
        "cut:grep": 1,
        "cut:mcp:search": 1,
        "unplaced:named_by_variable": 1,
        "unplaced:script:python3": 1,
        "unplaced:xargs": 1,
    }
    assert se.summary([m, se.manifest(codex(run("cat $F", "x")))])["reason_detail"]["unplaced:named_by_variable"] == 2


def test_a_grep_of_one_file_saved_cut_leaves_only_that_file_in_doubt():
    rows = "".join(f"{k}:total\n" for k in range(1, 400))  # over 2000 chars: saved cut
    m = se.manifest(codex(run("grep -n total shop/cart.py", rows)))
    assert (m["partial"], m["partial_paths"], m["path_reasons"]) == (False, ["shop/cart.py"], {"cut": 1})
    m = se.manifest(codex(run("cat shop/cart.py | grep -n total", rows)))
    assert (m["partial"], m["partial_paths"]) == (False, ["shop/cart.py"])
    many = "".join(f"shop/cart.py:{k}:total\n" for k in range(1, 200))
    assert se.manifest(codex(run("grep -rn total shop", many)))["reasons"] == {"cut": 1}  # its other files: unknown


def test_a_reply_saved_cut_makes_the_record_partial_but_a_read_whose_range_the_command_says_does_not():
    long = "x" * se.CUT
    assert se.manifest(codex(run("sed -n '1,80p' shop/cart.py", long)))["partial"] is False
    assert se.manifest(codex(run("grep -rn total shop", "shop/cart.py:41:t\n" + long)))["reasons"] == {"cut": 1}
    cut_reply = {"type": "mcp_tool_call", "tool": "search", "arguments": {}, "reply": REPLY + long}
    assert se.manifest(codex(cut_reply))["reasons"] == {"cut": 1}


def test_a_record_that_cannot_rule_a_line_out_says_why():
    assert se.manifest({})["reasons"] == {"no_events": 1}
    claude = {"mcp_items": [{"tool": "search", "arguments": {}, "error": None, "reply": REPLY}]}
    m = se.manifest(claude)
    assert (m["partial"], m["reasons"], [s["by"] for s in m["shown"]]) == (True, {"reads_not_saved": 1}, ["mcp_reply"])
    m = se.manifest(codex(run("tail -n 30 shop/cart.py", "x")))
    assert (m["partial"], m["partial_paths"], m["path_reasons"]) == (False, ["shop/cart.py"], {"unplaced": 1})
    assert se.manifest(codex(run("cat $F", "x")))["reasons"] == {"unplaced": 1}
    assert se.manifest(codex({"type": "collab_call", "text": "?"}))["reasons"] == {"unknown_events": 1}


def test_events_saved_without_their_content_cannot_prove_a_line_unshown():
    assert se.manifest(codex("command_execution", "mcp_tool_call"))["reasons"] == {"no_events": 1}  # bare type strings
    m = se.manifest(codex(run("sed -n '1,5p' shop/cart.py"), "command_execution"))
    assert (m["partial"], m["reasons"], len(m["shown"])) == (True, {"events_bare": 1}, 1)  # what was saved still shows
    assert se.manifest(codex({"type": "command_execution"}))["reasons"] == {"no_events": 1}  # no command
    assert se.manifest(codex({"type": "mcp_tool_call", "tool": "search"}))["reasons"] == {"no_events": 1}  # no reply
    assert se.manifest(codex({"type": "agent_message", "text": "done"}))["partial"] is False  # not a tool event
    assert se.manifest(codex())["partial"] is False  # no tools used: nothing missing
    claude = {"mcp_items": [{"tool": "search", "arguments": {}, "reply": REPLY}, {"tool": "callers", "status": "completed"}]}
    assert se.manifest(claude)["reasons"] == {"events_bare": 1, "reads_not_saved": 1}


def test_review_context_injected_in_the_prompt_counts_unless_the_draw_says_it_was_not():
    injected = "## Flags\n- total may be None (shop/cart.py:40-42)\n"
    m = se.manifest(codex(), injected)
    assert m["shown"] == [{"path": "shop/cart.py", "side": "head", "start": 40, "end": 42, "by": "review_context"}]
    assert se.manifest(codex() | {"review_context_in_prompt": False}, injected)["shown"] == []


def test_a_failed_call_shows_nothing():
    failed = {"mcp_items": [{"tool": "search", "arguments": {}, "error": "boom", "reply": REPLY}]}
    assert se.manifest(failed)["shown"] == []


def test_paths_are_made_relative_to_the_repo():
    draw = codex(run("cd /work/repo/shop && cat cart.py"), run("sed -n 1,5p ./shop/api.py"))
    m = se.manifest(draw, root="/work/repo")
    assert [(s["path"], s["start"], s["end"]) for s in m["shown"]] == [("shop/api.py", 1, 5), ("shop/cart.py", 1, END)]


def test_the_command_line_writes_one_manifest_per_draw_and_prints_counts_only(tmp_path: Path, capsys):
    draw = tmp_path / "d1.json"
    draw.write_text(json.dumps(codex(run("head -n 40 shop/cart.py"), run("tail -n 3 shop/cart.py", "x"))))
    (tmp_path / "rc.txt").write_text("- (shop/api.py:5)")
    one = tmp_path / "m1.json"
    assert se.main([str(draw), "--injected", str(tmp_path / "rc.txt"), "--out", str(one)]) == 0
    assert [s["by"] for s in json.loads(one.read_text())["shown"]] == ["review_context", "file_read"]
    batch = tmp_path / "batch.jsonl"
    batch.write_text(json.dumps({"draw": str(draw), "out": str(tmp_path / "out" / "m2.json")}) + "\n")
    capsys.readouterr()
    assert se.main(["--batch", str(batch)]) == 0
    counts = json.loads(capsys.readouterr().out)
    assert counts == {
        "draws": 1,
        "partial": 0,
        "partial_by_reason": {},
        "with_partial_paths": 1,  # the tail of shop/cart.py: that file only
        "partial_paths_by_reason": {"unplaced": 1},
        "spans_by": {"file_read": 1},
        "commands": {"placed": 1, "unplaced": 1},
        "cap": {"strict:0": 1},
        "reason_detail": {},
    }


# -- a program the reader does not know: doubt, not "no code" -----------------------------------------------------------


def why(script: str, output: str = "def total(): ...") -> tuple[bool, list[str]]:
    shown = se.shown_by_command(script, output)
    return shown.unplaced, sorted(shown.why)


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ("grep -rn total shop | python3 summarize.py", "script:python3"),  # a later stage, after a grep that returns early
        ("git diff | node count.js", "script:node"),
        ("git cat-file -p HEAD:shop/cart.py", "program:git cat-file"),
        ("git add -p shop/cart.py", "program:git add"),
        ("source scripts/env.sh", "shell_script"),
        ("cat run.sh | bash", "shell_script"),
        ('echo "$(cat shop/cart.py)"', "command_substitution"),  # quoted: one word, its command hidden from the pipes
        ('X="$(sed -n 1,9p shop/cart.py)"; echo "$X"', "command_substitution"),
        ("cat <<EOF\n$(sed -n 1,9p shop/cart.py)\nEOF", "command_substitution"),  # an unquoted here-document expands
        ("awk 'NR<50' $F", "named_by_variable"),
        ("diff -r shop old_shop", "program:diff"),
        ("uv run pytest -q", "program:uv"),
    ],
)
def test_more_forms_that_print_code_the_record_cannot_place_put_the_draw_in_doubt(script, reason):
    assert why(script) == (True, [reason])


@pytest.mark.parametrize(
    "script",
    [
        "pytest --version",
        "command -v pytest",
        "git log --stat -3",
        "git stash list",
        "cat <<'EOF'\nnotes: $(this is not run) and def total(): ...\nEOF",  # a here-document is input, not commands
        "cat <<EOF\nplain notes\nEOF",
        'echo "root: $(git rev-parse --show-toplevel)"',  # a substitution known to print no code
        "awk '{print $(NF)}' shop/cart.py",  # single quotes: no substitution, one named file
        "sed -i 's/a/b/' shop/cart.py",  # edits in place, prints nothing
        "for f in shop/a.py shop/b.py; do wc -l $f; done",
    ],
)
def test_programs_and_forms_known_to_print_no_unplaced_code_keep_the_draw_whole(script):
    assert why(script)[0] is False


def test_a_named_files_edited_or_diffed_lines_leave_only_those_files_in_doubt():
    for script, paths in (
        ("sed 's/a/b/' shop/cart.py", ["shop/cart.py"]),
        ("diff -u shop/a.py shop/b.py", ["shop/a.py", "shop/b.py"]),
        ("git log -L 40,45:shop/cart.py", ["shop/cart.py"]),
    ):
        out = "--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -40,2 +40,2 @@\n-x\n+y\n" if "log" in script else "x"
        shown = se.shown_by_command(script, out)
        assert (shown.unplaced, sorted(shown.partial_paths)) == (False, paths), script


def test_wrappers_lead_the_command_they_run():
    for script in ("stdbuf -oL sed -n 1,9p shop/cart.py", "nice -5 sed -n 1,9p shop/cart.py", "ionice -c 3 sed -n 1,9p shop/cart.py"):
        assert se.shown_by_command(script, "x").head == [("shop/cart.py", 1, 9)], script
    shown = se.shown_by_command("source .venv/bin/activate && sed -n 1,9p shop/cart.py", "x")
    assert (shown.head, shown.unplaced) == ([("shop/cart.py", 1, 9)], False)


def test_a_program_that_printed_nothing_puts_nothing_in_doubt():
    assert why("pytest -q", "")[0] is False
    m = se.manifest(codex(run("pytest -q", "1 failed\nshop/cart.py:41: in total\n    return sum(items)\n")))
    assert (m["partial"], m["reason_detail"]) == (True, {"unplaced:program:pytest": 1})


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ('cat <<< "$(sed -n 1,9p shop/cart.py)"', "command_substitution"),  # a here-string of it
        ("python3 version", "script:python3"),  # a script file named "version", not a question about python
        ("sed -n 1,9p shop/cart.py; python3 check.py | wc -l", "script:python3"),  # rows past the counter, not counts
    ],
)
def test_substitutions_and_counters_that_may_still_show_code(script, reason):
    assert reason in why(script, "def total(): ...\n3\n")[1]


@pytest.mark.parametrize(
    "script",
    ["echo $((1 + 2))", "wc -l $(git ls-files shop)", "git stash show --stat", "printf '%s\\n' $(date +%s)"],
)
def test_arithmetic_and_substitutions_known_to_print_no_code_keep_the_draw_whole(script):
    assert why(script, "3\n")[0] is False


def test_a_history_command_that_printed_a_patch_doubts_only_its_files():
    patch = "diff --git a/shop/cart.py b/shop/cart.py\n--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -1 +1 @@\n-a\n+b\n"
    shown = se.shown_by_command("git stash show -p", patch)
    assert (shown.unplaced, sorted(shown.partial_paths)) == (False, ["shop/cart.py"])
