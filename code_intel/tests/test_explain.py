"""`explain` answers "how does X work": the code a topic runs through, whole and in order, and what the project says of it."""

from __future__ import annotations

import asyncio
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session as connected
from mcp.types import CallToolResult, Implementation

from code_intel.agent.setup import SERVER_NAME, apply_codex
from code_intel.cli import cli
from code_intel.explorer.app import create_mcp_server
from code_intel.mcp import code
from code_intel.mcp.surface import LONG_ANSWERS
from code_intel.mcp.tools import explain
from code_intel.tests.graph_fixture import build_graph, write_repo

#: "Reminders" stands in no name: only the lines of these functions speak of them.
PYTHON = {
    "shop/mail.py": '''from shop.store import clock, load

EVERY_S = 3600


def cmd_post(args):
    """Post a note to a customer."""
    note = load(args.order)
    if args.quiet:
        return None
    return hand_over(note, "reminder")


def hand_over(note, kind):
    for name in note["to"]:
        if kind == "reminder" and not seen_today(name, EVERY_S):
            knock(name, kind)
    return kind


def seen_today(name, every):
    return load(name).get("reminder") == clock()


def knock(name, kind):
    print(name, load(name), kind, clock())
''',
    "shop/store.py": "import time\n\n\ndef load(key):\n    return {}\n\n\ndef clock():\n    return time.time()\n",
    "shop/tax.py": "def tax_of(sum):\n    return sum * 0.2\n\n\ndef cmd_tax(args):\n    return tax_of(args.sum)\n",
    "shop/__init__.py": "",
    "README.md": "# Shop\n\nSells things.\n\n## When a customer hears from us\n\nA reminder goes out once an hour.\n\n## Taxes\n\nA fifth.\n",
    "tests/test_mail.py": "from shop.mail import knock\n\n\ndef test_reminder():\n    knock('reminder', 'reminder')\n",
}
TYPESCRIPT = {
    "package.json": '{"name": "shop"}\n',
    "src/mail.ts": """import { clock, load } from "./store";

export function post(order: string, quiet: boolean) {
  const note = load(order);
  if (quiet) {
    return null;
  }
  return new Bell().handOver(note, "reminder");
}

export class Bell {
  handOver(note: string[], kind: string) {
    for (const name of note) {
      if (kind === "reminder") {
        knock(name);
      }
    }
    return kind;
  }
}

function knock(name: string) {
  console.log(name, load(name), clock());
}
""",
    "src/store.ts": "export function load(key: string) {\n  return [key];\n}\n\nexport function clock() {\n  return Date.now();\n}\n",
    "src/tax.ts": "export function taxOf(sum: number) {\n  return sum * 0.2;\n}\n",
}


def ask(root: Path, topic: str) -> str:
    server = create_mcp_server(root / "out" / "graph.db", repo_path=root / "repo")
    return _answer(server, topic)


def _answer(server: FastMCP, topic: str) -> str:
    out = asyncio.run(server.call_tool("explain", {"topic": topic}))
    blocks = out.content if isinstance(out, CallToolResult) else out[0] if isinstance(out, tuple) else out
    return "".join(getattr(block, "text", "") for block in blocks)


def bells(many: int) -> str:
    """Long functions, each of which calls the next one."""
    body = "".join(f"    if bell > {i}:\n        bell -= {i}\n" for i in range(60))
    chain = "".join(f"def bell{i}(bell):\n{body}    return bell{i + 1}(bell)\n\n\n" for i in range(many))
    return f"{chain}def bell{many}(bell):\n    return bell\n"


def steps(answer: str) -> list[str]:
    return re.findall(r"^## ([\w.]+)$", answer, re.M)


def test_explain_reads_only_the_requested_functions_together_by_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first and last hits are in the same file, with enough others between them to displace the parse."""
    files = {f"{name}.py": f"def bell_{name}(): return {i}\n" for i, name in enumerate("abcde")}
    files["a.py"] += "def bell_z(): return 5\n" + "".join(f"def spare{i}(): return {i}\n" for i in range(2700))
    build_graph(tmp_path, files)
    parsed: list[bytes] = []
    checked: list[bytes] = []
    heads: list[int] = []
    reader, check, head = code._reader, code._out_of_line, code._head
    parse = reader(".py")
    assert parse is not None
    monkeypatch.setattr(code, "_reader", lambda ext: (lambda data: parsed.append(data) or parse(data)) if ext == ".py" else reader(ext))
    monkeypatch.setattr(code, "_out_of_line", lambda data: checked.append(data) or check(data))
    monkeypatch.setattr(code, "_head", lambda tree, data, start, end: heads.append(start) or head(tree, data, start, end))
    monkeypatch.setattr(explain, "_size", lambda _code, sizes: sizes.code // 2)
    for names in ("abcdez", "a", "abz"):
        ids = [f"{'a' if n == 'z' else n}.py:bell_{n}:Function" for n in names]
        monkeypatch.setattr(explain, "_ranked", lambda *_args, wanted=ids: dict.fromkeys(wanted, 1.0))
        parsed.clear()
        checked.clear()
        heads.clear()
        out = ask(tmp_path, "bell")
        assert set(steps(out)) == {f"bell_{name}" for name in names[:2]}, out[:500]
        assert len(heads) == len(names)
        assert len(parsed) == len(checked) == len(set(names.replace("z", "a")))


def test_a_later_pass_reuses_the_syntax_check_only_within_this_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only after the callers fit does explain ask for their callees in the same five files."""
    files = {f"{n}.py": f"def bell_{n}(): return ring_{n}()\n\ndef ring_{n}(): return {n!r}\n" for n in "abcde"}
    build_graph(tmp_path, files)
    server = create_mcp_server(tmp_path / "out" / "graph.db", repo_path=tmp_path / "repo")
    callers = {f"{n}.py:bell_{n}:Function": 1.0 for n in "abcde"}
    monkeypatch.setattr(explain, "_ranked", lambda *_args: callers)
    checked: list[bytes] = []
    check = code._out_of_line
    monkeypatch.setattr(code, "_out_of_line", lambda data: checked.append(data) or check(data))
    for _ in range(2):
        checked.clear()
        assert len(steps(_answer(server, "bell"))) == 10
        assert sorted(checked) == sorted(text.encode() for text in files.values())


@pytest.mark.parametrize(
    ("files", "way", "call"),
    [
        (PYTHON, ["cmd_post", "hand_over", "seen_today", "knock"], "17 |             knock(name, kind)"),
        (TYPESCRIPT, ["post", "Bell.handOver", "knock"], "15 |         knock(name);"),
    ],
    ids=["python", "typescript"],
)
def test_the_code_of_a_topic_that_stands_in_no_name(tmp_path: Path, files: dict[str, str], way: list[str], call: str) -> None:
    build_graph(tmp_path, files)
    out = ask(tmp_path, "explain how reminders work")
    told = steps(out)
    assert [name for name in told if name in way] == way and told[0] == way[0], out  # from where it begins down the calls
    assert "load" in told and f"It begins at {way[0]}." in out and call in out, out
    assert "taxOf" not in told and "tax_of" not in told and "test_reminder" not in told, out


def test_the_constants_and_what_the_readme_says_stand_beside_the_code(tmp_path: Path) -> None:
    build_graph(tmp_path, PYTHON)
    out = ask(tmp_path, "reminders")
    assert "## The constants that they read\n[shop/mail.py:3-3]\n3 | EVERY_S = 3600\n" in out, out
    assert "### When a customer hears from us [README.md:6]\nA reminder goes out once an hour." in out and "A fifth." not in out, out
    assert "Not in this answer: its tests (tests/test_mail.py)." in out, out


ELSEWHERE = {
    "nowhere": (
        "leaderboards",
        ["No function here speaks of `leaderboards`.", "board_order [shop/board.py:4]", "`leaderboards` stands nowhere"],
    ),
    "in_a_test_alone": (
        "marmots",
        ["No function here speaks of `marmots`.", "all of them tests", "tests/test_board.py:4 def test_marmot():"],
    ),
    "in_settings": ("otter", ["No function here speaks of `otter`.", "for example:\nconf.yaml:1\n"]),
    "a_class_of_fields": ("falcon", ["No function here speaks of `falcon`.", "## Falcon (Class)\n[shop/board.py:8-9]"]),
}


@pytest.mark.parametrize("name", ELSEWHERE)
def test_a_word_that_no_function_has_is_shown_where_it_stands(tmp_path: Path, name: str) -> None:
    topic, said = ELSEWHERE[name]
    files = {
        "shop/board.py": "LIMIT = 3\n\n\ndef board_order(rows):\n    return sorted(rows)\n\n\nclass Falcon:\n    speed: int = 1\n",
        "tests/test_board.py": "from shop.board import board_order\n\n\ndef test_marmot():\n    board_order([])\n",
        "conf.yaml": "otter: 1\n",
    }
    build_graph(tmp_path, files)
    out = ask(tmp_path, f"explain how {topic} work")
    assert not steps(out) and all(text in out for text in said), out


def test_one_known_word_does_not_hide_that_another_is_missing(tmp_path: Path) -> None:
    build_graph(tmp_path, {"shop/board.py": "def board_order(rows):\n    return sorted(rows)\n", "conf.yaml": "otter: 1\n"})
    out = ask(tmp_path, "board of the otter")
    assert steps(out) == ["board_order"] and "No function has `otter`. It stands in 1 file, for example:\nconf.yaml:1\n" in out, out


def test_no_line_of_a_file_that_can_hold_a_key(tmp_path: Path) -> None:
    """Of one that git does not have, of settings, and of code and docs whose changes the user hides from git, the place alone."""
    files = {
        "shop/total.py": "from shop.own import LION, own_total\n\n\ndef total(rows):\n    return own_total(rows) + LION\n",
        "shop/own.py": 'ZEBRA_KEY = "secret-1"\nLION = "secret-7"\n\n\ndef own_total(rows):\n    """Of secret-2."""\n    return sum(rows, "secret-3")\n',
        "shop/__init__.py": "",
        "conf.yaml": "zebra_key: secret-4\n",
        "docs/keys.md": "# Total\n\nThe zebra key for the total is secret-5.\n",
        "docs/total.md": "# Total\n\nThe total has a zebra in it.\n",
    }
    build_graph(tmp_path, files)
    repo = tmp_path / "repo"
    (repo / ".env").write_text("ZEBRA_KEY=secret-6\n")
    subprocess.run(["git", "update-index", "--skip-worktree", "shop/own.py", "docs/keys.md"], cwd=repo, check=True)
    for topic in ("zebra", "total zebra", "own total", "ZEBRA_KEY"):
        out = ask(tmp_path, topic)
        assert "secret" not in out, out
        if topic == "total zebra":
            assert "docs/total.md:3 The total has a zebra in it." in out and "own_total [shop/own.py:5-7] Its code is not shown" in out, out
            assert all(f"\n{place}\n" in out for place in (".env:1", "conf.yaml:1", "docs/keys.md:3", "shop/own.py:1")), out


@pytest.mark.parametrize("how", ["a_link_to_it", "a_name_with_a_line_break", "the_folder_of_another_user", "git_does_not_say"])
def test_no_way_around_to_a_line_that_can_hold_a_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    files = {
        "shop/total.py": "def total(rows):\n    return sum(rows)\n",
        "shop/own.py": 'def own_total():\n    return "secret-1"\n',
        "README.md": "# A\n",
    }
    write_repo(tmp_path / "repo", files)
    if how == "a_link_to_it":
        (tmp_path / "repo" / "shop" / "alias.py").symlink_to("own.py")
        (tmp_path / "repo" / "settings.py").symlink_to("own.env")
        (tmp_path / "repo" / "own.env").write_text('OWN = "secret-2"\n')
    build_graph(tmp_path, {})
    git = ["git", "-C", str(tmp_path / "repo")]
    subprocess.run([*git, "update-index", "--skip-worktree", "shop/own.py"], check=True)
    if how == "a_name_with_a_line_break":
        (tmp_path / "repo" / "notes\rREADME.md").write_text("own zebra secret-3\n")
    if how == "the_folder_of_another_user":  # as in a container: of the index alone git says it all the same (`hidden_files`)
        monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")  # git's own switch for its tests
    if how == "git_does_not_say":
        (tmp_path / "repo" / ".git" / "index").write_bytes(b"cut off")
    for topic in ("own total", "OWN", "zebra total"):
        out = ask(tmp_path, topic)
        assert "secret" not in out and ("return sum(rows)" in out) == (how != "git_does_not_say" and "total" in topic), out
        if how == "git_does_not_say":  # and what it has not said is not told as if it had
            assert "hidden from git" not in out and "own_total [shop/own.py:1-2] Its code is not shown: git does not say whether" in out, (
                out
            )
        if how == "the_folder_of_another_user" and "zebra" in topic:  # git searches none
            assert "zebra` stands in other files of repo is not known: git grep" in out and "dubious ownership" in out, out
            assert "nowhere" not in out, out


def test_nothing_is_shown_at_lines_that_an_edit_has_moved(tmp_path: Path) -> None:
    code = "EVERY_S = 3600\n\n\nclass Bell:\n    tone = 1\n    size = 2\n\n    def ring(self):\n        return EVERY_S * self.tone\n"
    build_graph(tmp_path, {"shop/bell.py": code})
    (tmp_path / "repo" / "shop" / "bell.py").write_text(f"import os\n\nA = 1\nB = 2\n{code}\n\ndef half(\n")
    out = ask(tmp_path, "ring")  # no build reads the file while it has an error
    assert "12 |     def ring(self):" in out and "import os" not in out and "B = 2" not in out, out


def test_two_calls_in_one_line_stand_in_the_order_of_the_text(tmp_path: Path) -> None:
    """Of the line alone the order of a set decided: another answer after each start of the server."""
    names = [f"bell_{c}" for c in "hcagfbed"]
    called = "".join(f"def {name}(it):\n    return it\n\n\n" for name in sorted(names))
    build_graph(tmp_path, {"shop/a.py": f"{called}def ring(it):\n    return [{', '.join(f'{name}(it)' for name in names)}]\n"})
    assert steps(ask(tmp_path, "bells")) == ["ring", *names]


def long(word: str, line: str) -> str:
    """A body of some 4,000 characters: thirty of them are more than an answer has room for."""
    return "".join(f"{line.format(word=word, i=i)}\n" for i in range(130))


_TS, _PY = "  if ({word} > {i}) {word} -= {i};", "    if {word} > {i}: {word} -= {i}"
#: More functions that speak of bells than an answer holds. The nearest calls what others implement, who say nothing of bells.
BEHIND = {
    "an_interface": (
        {
            "src/own.ts": 'import { held } from "./held";\n\nexport interface Bells { pick(to: number): number }\n'
            f"export class First implements Bells {{\n  pick(to: number) {{\n{long('to', _TS)}  return to;\n  }}\n}}\n"
            "export class Held implements Bells {\n  pick: typeof held = held\n}\n",
            "src/held.ts": f"export function held(to: number) {{\n{long('to', _TS)}  return to;\n}}\n",
            "src/bells.ts": 'import type { Bells } from "./own";\n\n'
            "export function ring(bell: number, by: Bells) {\n  return by.pick(bell);\n}\n"
            + "".join(f"export function bell{i}(bell: number) {{\n{long('bell', _TS)}  return bell;\n}}\n" for i in range(100)),
        },
        ["ring", "Bells.pick", "First.pick", "Held.pick", "held"],
    ),
    "a_base_class": (
        {
            "shop/own.py": "class Bells:\n    def pick(self, to):\n        raise NotImplementedError\n\n\n"
            + "\n\n".join(
                f"class {name}(Bells):\n    def pick(self, to):\n{long('to', f'    {_PY}')}        return to\n"
                for name in ("First", "Last")
            ),
            "shop/__init__.py": "",
            "shop/bells.py": "from shop.own import Bells, Last\n\n\n"
            "def ring(bell, by: Bells):\n    bell = by.pick(bell)\n    return Last().pick(bell)\n\n\n"  # that link is the surer one
            + "\n\n".join(f"def bell{i}(bell):\n{long('bell', _PY)}    return bell\n" for i in range(100)),
        },
        ["ring", "Bells.pick", "First.pick", "Last.pick"],
    ),
}


@pytest.mark.parametrize("name", BEHIND)
def test_what_a_call_through_an_interface_runs_stands_in_its_place(tmp_path: Path, name: str) -> None:
    files, way = BEHIND[name]
    build_graph(tmp_path, files)
    told = steps(ask(tmp_path, "bells"))
    at = told.index("ring")
    assert told[at : at + len(way)] == way, told


CIRCLES = {
    "a_tree_through_its_interface": (
        "src/bell.ts",
        "export interface Bell { ring(at: number): number }\n"
        + "".join(
            f"export class {name} implements Bell {{\n  parts: Bell[] = [];\n  ring(at: number) {{ return this.parts[0].ring(at); }}\n}}\n"
            for name in ("Chain", "Tower")
        ),
        {"Bell.ring", "Chain.ring", "Tower.ring"},
    ),
    "with_something_below_it": (
        "shop/bell.py",
        f'def bell(bell):\n    """{"A bell of bells. " * 9}"""\n    return bell\n\n\ndef one(n):\n    return two(bell(n))\n\n\ndef two(n):\n    return one(n)\n',
        {"one", "two"},
    ),
}


@pytest.mark.parametrize("name", CIRCLES)
def test_the_way_begins_in_the_circle_where_each_is_called_by_another(tmp_path: Path, name: str) -> None:
    """Nobody was named as the beginning, or one that the circle only leads to."""
    path, code, circle = CIRCLES[name]
    build_graph(tmp_path, {path: code})
    out = ask(tmp_path, "bells")
    assert f"It begins at {steps(out)[0]}." in out and steps(out)[0] in circle <= set(steps(out)), out


def test_what_implements_a_method_comes_with_it_though_nobody_calls_it(tmp_path: Path) -> None:
    code = "export interface Bells { pick(to: number): number }\n"
    code += "".join(f"export class {name} implements Bells {{\n  pick(to: number) {{ return to; }}\n}}\n" for name in ("First", "Last"))
    build_graph(tmp_path, {"src/own.ts": code})
    assert steps(ask(tmp_path, "bells")) == ["Bells.pick", "First.pick", "Last.pick"]


def test_the_first_calls_of_a_caller_have_the_room(tmp_path: Path) -> None:
    """Of many calls to the same method the order of a set decided: another answer after each start of the server."""
    names = [f"On{c}" for c in "HCAGFBEDPLKNMOIJ"]
    own = "class Bells:\n    def pick(self, to):\n        raise NotImplementedError\n\n\n" + "\n\n".join(
        f"class {name}(Bells):\n    pass\n\n\nclass Low{name[-1]}({name}):\n    def pick(self, to):\n{long('to', f'    {_PY}')}        return to\n"
        for name in names
    )
    ring = "\n".join(f"    bell = by{i}.pick(bell)" for i in range(len(names)))
    typed = ", ".join(f"by{i}: {name}" for i, name in enumerate(names))
    use = f"from shop.own import {', '.join(names)}\n\n\ndef ring(bell, {typed}):\n{ring}\n    return bell\n\n\n{bells(100)}"
    build_graph(tmp_path, {"shop/__init__.py": "", "shop/own.py": own, "shop/use.py": use})
    whole = [name for name in steps(ask(tmp_path, "bells")) if name.startswith("Low")]
    assert 3 < len(whole) < len(names) and whole == [f"Low{name[-1]}.pick" for name in names[: len(whole)]]


def test_many_callers_of_what_many_classes_implement_are_no_product(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Of 2,500 each the answer took 6 seconds and 1 GiB. Counted, not timed: the calls that an answer holds."""
    code = "export interface Bell { ring(at: number): number }\n" + "".join(
        f"export class Bell{i} implements Bell {{ ring(at: number) {{ return at; }} }}\nexport function pull{i}(bell: Bell) {{ return bell.ring({i}); }}\n"
        for i in range(150)
    )
    build_graph(tmp_path, {"src/bell.ts": code})
    held: list[explain._Links] = []
    make = explain._Links.__init__
    monkeypatch.setattr(explain._Links, "__init__", lambda self, *args: held.append(self) or make(self, *args))
    out = ask(tmp_path, "bells")
    assert sum(name.startswith("Bell") for name in steps(out)) > 100, out[:900]
    assert sum(map(len, held[0].runs.values())) + sum(map(len, held[0].uses.values())) + sum(map(len, held[0].instead.values())) < 1_000


def test_the_command_that_leads_into_the_topic_comes_before_the_middle(tmp_path: Path) -> None:
    """``send`` says little of bells itself: of a long chain it was one of many that were only named."""
    files = {
        "shop/bells.py": bells(60),
        "shop/cli.py": "from shop.bells import bell40\n\n\ndef send(args):\n    return bell40(args.many)\n\n\n"
        "def parser(sub):\n    sub.set_defaults(run=send)\n",
    }
    build_graph(tmp_path, files)
    out = ask(tmp_path, "bells")
    assert steps(out)[0] == "send" and "It begins at send" in out, out[:900]


def test_a_long_topic_stays_within_what_the_tool_says_of_itself_and_names_the_rest(tmp_path: Path) -> None:
    build_graph(tmp_path, {"shop/bells.py": bells(500)})
    out = ask(tmp_path, "bells")
    assert 50_000 < len(out) < LONG_ANSWERS["explain"] and re.search(r"^## By name.*\nbell\d+ \[shop/bells.py:\d+-\d+\]", out, re.M), out[
        :900
    ]
    assert re.search(r"Not in this answer: \d+ functions farther from the topic", out), out[-500:]


@pytest.mark.parametrize(
    ("client", "version", "is_set_up", "helps"),
    [
        ("codex-mcp-client", "0.180.0", False, "Run `code-intel setup` once more"),
        ("codex-mcp-client", "0.151.0", True, "Update Codex"),
        ("codex-mcp-client", "0.180.0", True, None),
        ("claude-code", "2.1.0", False, None),
    ],
    ids=["codex", "an_older_codex", "codex_after_setup", "claude"],
)
@pytest.mark.parametrize("words", ["", "\u94c3\u58f0\u54cd\u8d77"], ids=["plain", "chinese"])
def test_an_answer_fits_what_the_client_passes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str, version: str, is_set_up: bool, helps: str | None, words: str
) -> None:
    """Codex cuts the middle out of an answer over 40,000 bytes, unless its config, which setup writes, says more for the tool."""
    fields = "".join(f'    of_{i}: str = "{i}"\n' for i in range(400))
    code = {"shop/bells.py": bells(60), **{f"shop/{i}.py": f"class Falcon:\n{fields}" for i in range(12)}}
    if "\u94c3" in words:
        code["shop/bells.py"] = re.sub(r"(?m)^    if (.*)$", rf"    # {words * 4}\n    if \1", code["shop/bells.py"])
        code |= {f"docs/{i}.md": f"# Bells {words}\n\n{words * 200}\n" for i in range(4)}
    build_graph(tmp_path / "shop", code)
    (tmp_path / "home").mkdir()
    apply_codex(tmp_path / "home" / "config.toml", {"command": "python", "args": [], "env": {}}, dry_run=False)
    codex = tomllib.loads((tmp_path / "home" / "config.toml").read_text())["mcp_servers"][SERVER_NAME]
    for name, value in codex["env"].items() if is_set_up else ():
        monkeypatch.setenv(name, value)
    server = create_mcp_server(tmp_path / "shop" / "out" / "graph.db", repo_path=tmp_path / "shop" / "repo")

    async def answers() -> list[CallToolResult]:
        async with connected(server, client_info=Implementation(name=client, version=version)) as session:
            names = ",".join(f"bell{i}" for i in range(20))
            return [
                await session.call_tool("explain", {"topic": "bells"}),
                await session.call_tool("context", {"symbol": names, "include": ["code"]}),
                await session.call_tool("context", {"symbol": names}),
                await session.call_tool("explain", {"topic": "falcon"}),
            ]

    for tool, told in zip(("explain", "context", "context", "explain"), asyncio.run(answers()), strict=True):
        size, text = len(told.model_dump_json().encode()), "".join(getattr(block, "text", "") for block in told.content)
        if helps is None:
            assert size < 4 * codex["tools"][tool]["output_token_limit"] and len(text) < LONG_ANSWERS[tool]
        else:
            assert 15_000 < size < 40_000, (tool, size)
        if "By name" in text:
            assert (helps or "no file has to be opened for them.") in text.splitlines()[-1] and len(steps(text)) > 2, text[-600:]


def test_the_terminal_gives_the_same_answer(tmp_path: Path) -> None:
    build_graph(tmp_path, PYTHON)
    at = ["--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out" / "graph.db")]
    told = CliRunner().invoke(cli, ["explain", "how", "do", "reminders", "work", *at])
    assert told.exit_code == 0 and steps(told.output)[0] == "cmd_post", told.output
    assert CliRunner().invoke(cli, ["explain", "leaderboards", *at]).exit_code == 1
