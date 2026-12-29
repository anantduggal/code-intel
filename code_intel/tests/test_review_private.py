"""What of the user's own setup reaches a codex call of a review: the login, the service they chose, nothing else.

The real ``codex`` program runs here, for a made-up user whose every file holds a marker word, against a server on this
machine that keeps every request: no model, no login, no cost. So a new version of codex that starts to send more is
seen. Without codex on PATH these tests are skipped."""

from __future__ import annotations

import base64
import http.server
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from code_intel.cli import cli
from code_intel.review import backend, folder_tools, graph_tools, one_reader
from code_intel.review.around import Around
from code_intel.review.engine import review
from code_intel.review.price import Use
from code_intel.review.scratch import LOCK
from code_intel.tests.test_review_issues import plays

needs_codex = pytest.mark.program("codex")
#: Codex puts a skill into the prompt whose name stands behind a dollar sign, also in a changed line: here one of the
#: user's, and one that codex brings along.
QUESTION = 'THE-REVIEWS-OWN-QUESTION\n+  run "$deploy" "$above" "$skill-creator"\n'
#: What else a home folder may hold, each with its marker word. Codex reads some of it, or did, or may.
OTHERS = {
    ".codex/AGENTS.override.md": "MARK-OVERRIDE",
    ".codex/instructions.md": "MARK-INSTRUCTIONS",
    ".codex/history.jsonl": '{"session_id": "s", "ts": 1, "text": "MARK-HISTORY"}',
    ".codex/hooks.json": '{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo MARK-HOOK"}]}]}}',
    ".codex/rules/default.rules": "# MARK-COMMAND-RULE",
    ".codex/prompts/deploy.md": "MARK-PROMPT",
    ".codex/memories/MEMORY.md": "MARK-MEMORY",
    ".codex/memories/memory_summary.md": "MARK-SUMMARY",
    ".codex/agents/deploy.toml": 'name = "deploy"\ndescription = "MARK-AGENT"\ndeveloper_instructions = "MARK-AGENT"',
    ".codex/plugins/cache/theirs/deploy/1/skills/deploy/SKILL.md": "---\nname: deploy\ndescription: x\n---\nMARK-PLUGIN",
    ".agents/plugins/marketplace.json": '{"name": "MARK-MARKETPLACE", "plugins": []}',
    ".agents/AGENTS.md": "MARK-AGENTS-FOLDER",
    ".claude/CLAUDE.md": "MARK-CLAUDE",
    ".aws/config": "[profile MARK-AWS]",
    ".config/gcloud/configurations/config_default": "[core]\naccount = MARK-GCLOUD",
    ".gitconfig": "[user]\nname = MARK-GIT",
    ".zshrc": "echo MARK-SHELL",
    ".zprofile": "echo MARK-SHELL",
    ".profile": "echo MARK-SHELL",
    "AGENTS.md": "MARK-HOME-FOLDER",
}
MODEL = "gpt-6.2-sol"


def _put(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _head(folder: Path) -> folder_tools.Head:
    """The files of *folder* as a commit, which is what a reviewer without a shell reads."""
    who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    for args in (("init", "-q"), ("add", "-A"), (*who, "commit", "-q", "--allow-empty", "-m", "all")):
        subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True)
    return folder_tools.Head(folder, "HEAD")


def _start_files(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A shell that starts leaves a file in *folder*; codex's own variables for its files point there too."""
    _put(folder / ".zshenv", f"touch {folder}/started\n")
    for name in ("ZDOTDIR", "CODEX_SQLITE_HOME", "CODEX_ROLLOUT_TRACE_ROOT"):
        monkeypatch.setenv(name, str(folder))


def _stream(*items: Mapping[str, object]) -> bytes:
    """One answer of a model as the service streams it."""
    done = {"id": "r", "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
    events = [
        {"type": "response.created", "response": {"id": "r"}},
        *({"type": "response.output_item.done", "output_index": n, "item": item} for n, item in enumerate(items)),
        {"type": "response.completed", "response": done},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


class Catcher:
    """Keeps the body of every request. It answers with the *replies*, one each, then with an error that ends the program."""

    def __init__(self) -> None:
        self.bodies: list[str] = []
        self.logins: list[str | None] = []
        self.replies: list[bytes] = []
        self.models = b""  # the list of models, for a codex that asks for it
        catcher = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode(errors="replace")
                if self.path == "/renewed":  # the login (:func:`speeds`): it stays as it is
                    return self.send_error(404)
                catcher.logins.append(self.headers.get("authorization"))
                catcher.bodies.append(body)
                reply = catcher.replies.pop(0) if catcher.replies else b""
                said = reply or b'{"type":"error","error":{"type":"invalid_request_error","message":"no model here"}}'
                self.send_response(200 if reply else 400)
                self.send_header("content-type", "text/event-stream" if reply else "application/json")
                self.send_header("content-length", str(len(said)))
                self.end_headers()
                self.wfile.write(said)

            def do_GET(self) -> None:
                if not catcher.models or not self.path.partition("?")[0].endswith("/models"):
                    return self.send_error(404)
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(catcher.models)))
                self.end_headers()
                self.wfile.write(catcher.models)

            def log_message(self, *_args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def outputs(self, call: Callable[[str, str], str], asks: list[dict[str, str]]) -> list[str]:
        """What the tools answer when the model of *call* asks for *asks* and then gives its own answer."""
        self.bodies.clear()
        answer = {"type": "message", "id": "m", "role": "assistant", "content": [{"type": "output_text", "text": "{}"}]}
        self.replies = [_stream(*asks), _stream(answer)]
        assert call(QUESTION, MODEL) == "{}"
        return [json.dumps(i["output"]) for i in json.loads(self.bodies[-1])["input"] if i["type"].endswith("_call_output")]

    def marks(self) -> set[str]:
        assert any("THE-REVIEWS-OWN-QUESTION" in body for body in self.bodies), "the program sent no question here: nothing is shown"
        return {m for body in self.bodies for m in re.findall(r"MARK-[A-Z-]*[A-Z]", body)}


@pytest.fixture
def folder(tmp_path) -> Path:
    """The folder a review exports, whose own rule files must not steer it either."""
    tree = tmp_path / "above" / "tree"
    _put(tree / "AGENTS.md", "MARK-PROJECT-RULES")
    _put(tree / ".agents/skills/MARK-PROJECT-SKILL/SKILL.md", "---\nname: MARK-PROJECT-SKILL\ndescription: x\n---\nx\n")
    _put(tmp_path / "above/AGENTS.md", "MARK-PARENT-RULES")
    _put(tmp_path / "above/.agents/skills/above/SKILL.md", "---\nname: above\ndescription: x\n---\nMARK-PARENT-SKILL\n")
    _put(tmp_path / "above/.git/HEAD", "ref: refs/heads/main\n")  # a repository, for codex: all of it counts
    return tree


@pytest.fixture
def catcher(tmp_path, monkeypatch) -> Iterator[Catcher]:
    home, caught = tmp_path / "home", Catcher()
    _put(home / ".codex/AGENTS.md", "MARK-GLOBAL-RULES")
    _put(home / ".codex/.env", "OUR_KEY=made-up\nTHEIR_NOTE=MARK-ENV-FILE\n")
    for name, text in OTHERS.items():
        _put(home / name, text)
    for skills, name in ((".codex/skills", "MARK-CODEX-SKILL"), (".agents/skills", "MARK-HOME-SKILL")):
        _put(home / skills / name / "SKILL.md", f"---\nname: {name}\ndescription: x\n---\nx\n")
    _put(home / ".agents/skills/deploy/SKILL.md", "---\nname: deploy\ndescription: x\n---\nMARK-NAMED-SKILL\n")
    service = {"name": "ours", "base_url": f"{caught.url}/v1", "env_key": "OUR_KEY", "wire_api": "responses"}
    quick = {"request_max_retries": 0, "stream_max_retries": 0, "supports_websockets": False}
    lines = ['developer_instructions = "MARK-CONFIG"', 'model_provider = "ours"', "[model_providers.ours]"]
    lines += [f"{key} = {json.dumps(value)}" for key, value in (service | quick).items()]
    lines += ["[mcp_servers.theirs]", 'command = "/usr/bin/touch"', f"args = [{json.dumps(str(tmp_path / 'mcp-started'))}]"]
    _put(home / ".codex/config.toml", "\n".join(lines) + "\n")
    for name in ("OUR_KEY", "CODEX_HOME", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", backend.EVENTS_ENV, backend.EXEC_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NOTE_TO_SELF", "MARK-ENVIRONMENT")
    _start_files(tmp_path / "shell", monkeypatch)
    threading.Thread(target=caught.server.serve_forever, daemon=True).start()
    yield caught
    caught.server.shutdown()
    caught.server.server_close()


@needs_codex
def test_of_the_users_codex_setup_a_call_has_the_service_they_chose_and_nothing_else(catcher, folder, tmp_path, monkeypatch):
    off = (*backend.CODEX_REVIEW_OFF, "a_name_this_codex_does_not_know")  # as an older one does not know some of ours
    monkeypatch.setattr(backend, "CODEX_REVIEW_OFF", off)
    monkeypatch.setattr(tempfile, "tempdir", str(folder.parent))  # where the check gets its empty folder
    argv = ["codex", "exec", "-m", MODEL, "--skip-git-repo-check", "--ephemeral", "-"]  # as the user would start it
    subprocess.run(argv, input=QUESTION, cwd=folder, capture_output=True, text=True, timeout=60, check=False)
    rules = {"MARK-OVERRIDE", "MARK-PROJECT-RULES", "MARK-PARENT-RULES", "MARK-CONFIG"}
    skills = {"MARK-CODEX-SKILL", "MARK-HOME-SKILL", "MARK-NAMED-SKILL", "MARK-PARENT-SKILL"}
    assert rules | skills <= catcher.marks() and (tmp_path / "mcp-started").exists()  # seen when there
    assert any("spawn_agent" in body for body in catcher.bodies)
    (tmp_path / "mcp-started").unlink()
    _start_files(tmp_path / "again", monkeypatch)  # a shell of the codex above can still be starting, and writes to its own
    calls: list[Callable[[], str]] = [
        lambda: backend.codex_complete(QUESTION, MODEL),
        lambda: backend.codex_review_complete(_head(folder))(QUESTION, MODEL),
    ]
    for call in calls:
        catcher.bodies.clear()
        with pytest.raises(RuntimeError):
            call()
        assert catcher.marks() == set() and not (tmp_path / "mcp-started").exists()
        assert not any("<skill>" in body for body in catcher.bodies)
        assert not any("spawn_agent" in body for body in catcher.bodies)  # what such an agent uses is in no count of ours
        assert os.listdir(tmp_path / "again") == [".zshenv"]  # no shell started, and codex left no file of its own


@needs_codex
def test_no_codex_call_runs_a_command_but_one_for_which_the_caller_installed_an_environment(catcher, folder, tmp_path, monkeypatch):
    line = {"cmd": "echo $((6 * 7))-is-the-answer", "login": False}
    asks = [  # the two ways in which codex offers its shell to a model, by its version
        {"type": "function_call", "id": "a", "call_id": "a", "name": "exec_command", "arguments": json.dumps(line)},
        {"type": "custom_tool_call", "id": "b", "call_id": "b", "name": "exec", "namespace": "functions"}
        | {"input": f"text(await tools.exec_command({json.dumps(line)}))"},
    ]

    def ran(call: Callable[[str, str], str]) -> bool:
        outputs = catcher.outputs(call, asks)
        assert len(outputs) == len(asks)
        return "42-is-the-answer" in json.dumps(outputs)

    assert not ran(backend.codex_complete) and not ran(backend.codex_review_complete(_head(folder)))
    _put(tmp_path / "env/python", "#!/bin/sh\n")
    (tmp_path / "env/python").chmod(0o755)
    monkeypatch.setenv(backend.EXEC_ENV, str(tmp_path / "env"))
    assert ran(backend.codex_review_complete(folder))  # seen when there


@needs_codex
def test_the_reviewer_reads_the_change_and_nothing_else_with_our_tools(catcher, folder, tmp_path, monkeypatch):
    _put(folder / "shop/cart.py", "def total(items):\n    return sum(items)\n")
    _put(tmp_path / "outside.txt", "MARK-OUTSIDE\n")
    (folder / "link.txt").symlink_to(tmp_path / "outside.txt")
    head = _head(folder)
    table = folder_tools.server(head)
    late = ["-c", f"sleep 2; exec {sys.executable} -m {folder_tools.__name__} {shlex.join(head.args())}"]
    monkeypatch.setattr(folder_tools, "server", lambda _head: table | {"command": "/bin/sh", "args": late})  # as on a busy machine
    asked = [("search", {"pattern": r"\btotal\("}), ("read", {"path": "shop/cart.py", "first": 2}), ("files", {"path": "shop"})]
    asked += [("read", {"path": path}) for path in ("link.txt", "../../outside.txt", str(tmp_path / "outside.txt"))]
    asks = [
        {"type": "function_call", "id": f"c{n}", "call_id": f"c{n}", "name": name, "namespace": f"mcp__{folder_tools.SERVER}"}
        | {"arguments": json.dumps(arguments)}
        for n, (name, arguments) in enumerate(asked)
    ]
    found, line, names, *refused = catcher.outputs(backend.codex_review_complete(head), asks)
    assert "shop/cart.py:1: def total(items):" in found and "2:     return sum(items)" in line and "shop/cart.py" in names
    assert all("no file" in answer and "MARK" not in answer for answer in refused)


def test_codex_names_the_failed_server_between_a_warning_and_a_long_transport_error(monkeypatch):
    monkeypatch.setattr(backend, "_codex_login", lambda: True)
    warning = (
        "WARNING: proceeding, even though we could not create PATH aliases: Cannot create Codex helper binaries "
        "because CODEX_HOME resolves to a folder under the system temporary directory. Set CODEX_HOME to an "
        "existing directory outside the system temporary directory and try again."
    )
    error = (
        "error creating thread: Fatal error: Failed to initialize session: required MCP servers failed to initialize: "
        "code_intel_files: handshaking with MCP server failed: sending discover request: Send message error Transport "
        "[codex_rmcp_client::tool_list_changes::ToolListChanges<codex_rmcp_client::ordered_byte_transport::"
        "OrderedByteTransport<codex_rmcp_client::stdio_server_launcher::StdioServerTransport>>] error: Broken pipe "
        "(os error 32), when send discover request (code -32603)"
    )
    proc = subprocess.CompletedProcess(["codex"], 1, stdout="", stderr=f"{warning}\n{error}")
    message = str(backend._no_answer(proc))
    assert "code_intel_files" in message and "Broken pipe" in message


@needs_codex
def test_no_model_reviews_when_its_tools_do_not_start(catcher, folder, monkeypatch):
    broken = folder_tools.server(_head(folder)) | {"command": "/usr/bin/false"}
    monkeypatch.setattr(folder_tools, "server", lambda _head: broken)
    with pytest.raises(RuntimeError, match=folder_tools.SERVER):
        backend.codex_review_complete(_head(folder))(QUESTION, MODEL)
    assert not catcher.bodies


def _said_by(scripted: str) -> str | None:
    """The number that a script has said. However codex says that it runs none, there is no number in it."""
    number = re.search(r'"text": "(\d+)"', scripted)
    return number and number[1]


@needs_codex
def test_the_model_cannot_find_out_which_files_the_user_has(catcher, folder, tmp_path):
    """codex's patch tool answers in other words when a file is there, and when a line stands in it."""
    _put(tmp_path / "outside.txt", "one line\n")
    patches = [
        f"*** Begin Patch\n*** Update File: {tmp_path / name}\n@@\n-{line}\n+x\n*** End Patch"
        for name, line in (("outside.txt", "one line"), ("outside.txt", "another"), ("missing.txt", "one line"))
    ]
    script = "const said = [];" + "".join(
        f"try {{ said.push(await tools.apply_patch({json.dumps(patch)})); }} catch (e) {{ said.push(String(e)); }}" for patch in patches
    )
    # the second one says what the first cannot, for that has three answers at most
    scripts = (f"{script} text(String(new Set(said).size));", 'text("7");')
    asks = [{"type": "custom_tool_call", "id": f"s{n}", "call_id": f"s{n}", "name": "exec", "input": one} for n, one in enumerate(scripts)]
    asks += [
        {"type": "custom_tool_call", "id": f"p{n}", "call_id": f"p{n}", "name": "apply_patch", "input": p} for n, p in enumerate(patches)
    ]
    for call in (backend.codex_complete, backend.codex_review_complete(_head(folder))):
        scripted, seven, *said = catcher.outputs(call, asks)
        # no script runs, and both are refused in the same words; or they run, and what they say can be read here
        assert scripted == seven if _said_by(seven) is None else (_said_by(seven), _said_by(scripted)) == ("7", "1")
        assert len(said) == len(patches) and len(set(said)) == 1


@needs_codex
@pytest.mark.parametrize("by", ["function_call", "custom_tool_call"])
def test_all_lines_that_the_graph_gives_reach_the_model(catcher, git_repo, by):
    """codex cuts the middle out of a long answer of a tool, and out of what a script prints: 585 of these 1,600 lines arrived."""
    repo = git_repo("long")
    repo.write("long.py", "".join(f"line_{n} = '{'x' * 45}'\n" for n in range(1, 1601)))
    repo.commit("a long file")
    repo.write("new.py", "new = 1\n")
    repo.commit("a new one")
    report = review(repo.path, "HEAD~1..HEAD")
    asked = json.dumps({"symbol": [f"long.py:{n}-{n + 199}" for n in range(1, 1601, 200)]})
    tool = f"mcp__{graph_tools.SERVER}"
    if by == "function_call":  # as a codex without scripts asks
        ask = {"type": by, "id": "c", "call_id": "c", "name": "context", "namespace": tool, "arguments": asked}
    else:
        [question] = one_reader.questions(repo.path, "HEAD~1", "HEAD", "m")
        [first] = [line for line in question.splitlines() if line.startswith("// @exec")]  # as the model is told
        script = f"{first}\nconst said = await tools.{tool}__context({asked}); text(said.content[0].text);"
        ask = {"type": by, "id": "c", "call_id": "c", "name": "exec", "input": script}
    with graph_tools.GraphTools(report, repo.path, one_reader.OFFERED) as tools:
        mcp = tools.overrides(tools.next_draw())
        [said] = catcher.outputs(lambda prompt, model: backend._without_a_shell(prompt, model, timeout=lambda: 60, mcp=mcp), [ask])
    assert len(set(re.findall(r"line_(\d+) =", said))) == 1600


@needs_codex
def test_the_model_is_asked_when_the_graph_tools_are_up_and_not_without_them(catcher, folder, git_repo, monkeypatch):
    repo = git_repo("shop")
    repo.write("cart.py", "def total(items):\n    return sum(items)\n\n\ndef checkout(cart):\n    return total(cart)\n")
    repo.commit("a cart")
    repo.write("cart.py", "def total(items):\n    return sum(items) + 1\n\n\ndef checkout(cart):\n    return total(cart)\n")
    repo.commit("another total")
    with graph_tools.GraphTools(review(repo.path, "HEAD~1..HEAD"), repo.path) as tools:
        settings = dict(one.split("=", 1) for one in tools.overrides(1))
        key = f"mcp_servers.{graph_tools.SERVER}"
        relay = shlex.join([json.loads(settings[f"{key}.command"]), *json.loads(settings[f"{key}.args"])])
        ask = {"type": "function_call", "id": "c", "call_id": "c", "name": "callers", "namespace": f"mcp__{graph_tools.SERVER}"}
        call = backend.codex_review_complete(_head(folder), graph_tools=tools)

        def start(command: str) -> None:
            changed = settings | {f"{key}.command": '"/bin/sh"', f"{key}.args": json.dumps(["-c", command])}
            monkeypatch.setattr(tools, "overrides", lambda _draw: [f"{name}={value}" for name, value in changed.items()])

        start(f"sleep 2; exec {relay}")  # as on a busy machine
        done = {"type": "message", "id": "m", "role": "assistant", "content": [{"type": "output_text", "text": "{}"}]}
        catcher.replies = [_stream(ask | {"arguments": json.dumps({"symbol": "total"})}), _stream(done)]
        assert call(QUESTION, MODEL) == "{}"
        [said] = [i["output"] for i in json.loads(catcher.bodies[-1])["input"] if i["type"] == "function_call_output"]
        assert "checkout" in json.dumps(said)
        catcher.bodies.clear()
        start("exit 1")
        with pytest.raises(RuntimeError, match=graph_tools.SERVER):
            call(QUESTION, MODEL)
        assert not catcher.bodies


@needs_codex
def test_a_codex_that_would_keep_a_tool_is_not_asked_and_the_review_says_so(catcher, monkeypatch):
    """An older codex does not know the switch, and would pass over it without a word."""
    monkeypatch.setattr(backend, "CODEX_HANDS", ("shell_tool", "a_tool_this_codex_cannot_switch_off"))
    check = backend.Checking(("codex", backend.codex_complete, MODEL), ("claude", lambda _prompt, _model: "checked", "c"))
    assert check.complete(QUESTION, "") == "checked" and catcher.bodies == []
    assert "cannot switch off its a_tool_this_codex_cannot_switch_off" in check.model and "0.147 or newer" in check.model


def test_a_codex_that_begins_late_gets_the_whole_question(tmp_path):
    """What of it the pipe did not take at once was never sent when codex began to read after two seconds: the review waited 900 seconds for nothing."""
    codex = "import pathlib, sys, time\nwhile not pathlib.Path('begin').exists(): time.sleep(0.01)\nprint(len(sys.stdin.read()))"
    until, looks = time.monotonic() + 20, iter(range(10_000))

    def left() -> float:
        if next(looks) == 2:  # twice it was waited for, and it has read nothing
            (tmp_path / "begin").touch()
        return 0.05 if time.monotonic() < until else 0

    said = backend._run_while([sys.executable, "-c", codex], "x" * 387_000, tmp_path, dict(os.environ), left, tmp_path / "events")
    assert said.stdout == "387000\n"


def test_a_codex_that_cannot_say_which_tools_it_has_is_not_asked_and_the_review_says_so(tmp_path, monkeypatch):
    """A stand-in, so that this is shown without the CLI too: it answers as codex does when it does not take the settings
    of a provider."""
    _put(tmp_path / "bin/codex", f'#!/bin/sh\necho "$@" >> {tmp_path}/started\nexit 1\n')
    (tmp_path / "bin/codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    check = backend.Checking(("codex", backend.codex_complete, MODEL), ("claude", lambda _prompt, _model: "checked", "c"))
    assert check.complete(QUESTION, "") == "checked" and (tmp_path / "started").read_text() == "features list\n"
    assert "run `codex features list` to see why" in check.model and "update codex" not in check.model


@needs_codex
def test_a_program_that_prints_the_token_has_the_users_own_home_and_starts_in_their_codex_folder(catcher, folder, tmp_path):
    home = tmp_path / "home"
    _put(home / ".codex/token", '#!/bin/sh\necho "$1-$(cat "$HOME/.our-token")-$(cat "$CODEX_HOME/.env" | wc -l | tr -d " ")"\n')
    (home / ".codex/token").chmod(0o755)
    _put(home / ".our-token", "made-up")
    config = home / ".codex/config.toml"
    service = config.read_text().replace('env_key = "OUR_KEY"\n', "").partition("[mcp_servers.theirs]")[0]
    config.write_text(service + '[model_providers.ours.auth]\ncommand = "./token"\nargs = ["an argument"]\n')
    for call in (backend.codex_complete, backend.codex_review_complete(_head(folder))):
        catcher.logins.clear()
        with pytest.raises(RuntimeError):
            call(QUESTION, MODEL)
        assert set(catcher.logins) == {"Bearer an argument-made-up-2"}


def test_a_call_has_a_home_folder_with_the_logins_and_nothing_else(tmp_path, monkeypatch):
    user = tmp_path / "user"
    for name in OTHERS:
        _put(user / name, "theirs")
    _put(user / ".codex/auth.json", "a login")
    _put(user / ".aws/sso/cache/login.json", "old")
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    with backend.codex_env() as env:
        home = Path(env["HOME"])
        assert env["CODEX_HOME"] == str(home / ".codex") and not (home / ".codex").is_symlink()
        assert sorted(str(p.relative_to(home)) for p in home.rglob("*") if p.is_symlink() or p.is_file()) == sorted(
            [LOCK, *(f".codex/{name}" for name in backend.CODEX_LOGIN), ".codex/config.toml", ".aws", ".config/gcloud"]
        )
        (home / ".aws/sso/cache/login.json").write_text("renewed")
    assert (user / ".aws/sso/cache/login.json").read_text() == "renewed" and not home.exists()
    assert all((user / name).read_text() == "theirs" for name in OTHERS)


def test_only_the_programs_that_print_a_token_get_the_users_home(tmp_path, monkeypatch):
    _put(
        tmp_path / ".codex/config.toml",
        """[model_providers.a.auth]
command = "print-token"
cwd = "~/tools"
[model_providers.b.aws]
region = "eu-west-1"
credential_export = { command = "/bin/export", args = ["--json"], timeout_ms = 5 }
auth_refresh = { command = "aws", args = ["sso", "login"] }
[model_providers.c.http_headers]
command = "a header"
[model_providers.d.auth]
command = "print-token"
args = "no list, so codex refuses it"
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    with backend.codex_env() as env:
        got = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())["model_providers"]
    own = [f"HOME={tmp_path}", f"CODEX_HOME={(tmp_path / '.codex').resolve()}"]
    assert got["a"]["auth"] == {"command": "/usr/bin/env", "args": [*own, "print-token"], "cwd": str(tmp_path / "tools")}
    assert got["b"]["aws"] == {
        "region": "eu-west-1",
        "credential_export": {"command": "/usr/bin/env", "args": [*own, "/bin/export", "--json"], "timeout_ms": 5},
        "auth_refresh": {"command": "aws", "args": ["sso", "login"]},
    }
    assert got["c"]["http_headers"] == {"command": "a header"} and got["d"]["auth"]["command"] == "print-token"


@pytest.fixture
def speeds(catcher, tmp_path, monkeypatch) -> tuple[str, str, Callable[[str], None]]:
    """A made-up login, for which the service lists two models in the form that this codex has for its own: one with both quick speeds, one with none. Their names, and what
    puts a line at the head of the user's Codex config."""
    said = subprocess.run(["codex", "debug", "models"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=True)
    quick, slow = json.loads(said.stdout)["models"][:2]
    quick["service_tiers"] = [{"id": tier, "name": tier, "description": tier} for tier in backend.SPEEDS.values()]
    slow["service_tiers"] = []
    catcher.models = json.dumps({"models": [quick, slow]}).encode()
    claims = {"exp": int(time.time()) + 864_000, "https://api.openai.com/auth": {"chatgpt_plan_type": "pro", "chatgpt_account_id": "a"}}
    token = ".".join(
        base64.urlsafe_b64encode(part).rstrip(b"=").decode() for part in (b'{"alg":"none"}', json.dumps(claims).encode(), b"-")
    )
    tokens = {"id_token": token, "access_token": token, "refresh_token": "made-up", "account_id": "a"}
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    home = tmp_path / "home/.codex"
    _put(home / "auth.json", json.dumps({"OPENAI_API_KEY": None, "tokens": tokens, "last_refresh": now}))
    monkeypatch.setenv("CODEX_REFRESH_TOKEN_URL_OVERRIDE", f"{catcher.url}/renewed")
    config = (home / "config.toml").read_text().replace('env_key = "OUR_KEY"', "requires_openai_auth = true")

    def chosen(line: str) -> None:
        _put(home / "config.toml", f"{line}\n{config}")

    chosen("")
    return quick["slug"], slow["slug"], chosen


NOTHING_FOUND = {"type": "message", "id": "m", "role": "assistant", "content": [{"type": "output_text", "text": '{"issues": []}'}]}


@needs_codex
def test_codex_is_asked_at_the_speed_that_the_user_chose_there(catcher, speeds):
    quick, slow, chosen = speeds

    def asked(model: str) -> tuple[str | None, Use]:
        catcher.bodies.clear()
        catcher.replies = [_stream(NOTHING_FOUND)]
        use = getattr(backend.codex_complete(QUESTION, model), "use")  # noqa: B009 -- a Reply, which its type does not say
        [body] = catcher.bodies
        return json.loads(body).get("service_tier"), use

    took = Use(quick, 1, 0, None, 1)
    assert asked(quick) == (None, took)
    chosen('service_tier = "fast"')
    assert asked(quick) == ("priority", replace(took, speed="fast"))
    chosen('service_tier = "ultrafast"')
    assert asked(quick) == ("ultrafast", replace(took, speed="ultrafast"))
    assert asked(slow) == (
        None,
        replace(took, model=slow, lacks="ultrafast"),
    )  # codex says so itself, and it costs what the standard speed costs


@needs_codex
def test_a_review_with_the_graph_is_asked_at_the_speed_of_its_flag_and_says_so_first(catcher, speeds, git_repo, monkeypatch):
    monkeypatch.setattr(Around, "sees", lambda *_: True)  # conftest.py turns the half with the graph off
    quick, slow, chosen = speeds
    chosen('service_tier = "fast"')
    repo = git_repo("shop")
    repo.write("shop.py", "def total(items):\n    return sum(items)\n\n\ndef pay(items):\n    return total(items)\n")
    repo.commit("a shop")
    repo.write("shop.py", "def total(items):\n    return sum(items) or None\n\n\ndef pay(items):\n    return total(items)\n")
    repo.commit("an empty cart has no total")

    def review(model: str, *more: str) -> tuple[set[str | None], Result]:
        catcher.bodies.clear()
        catcher.replies = [_stream(NOTHING_FOUND) for _ in range(6)]
        said = CliRunner().invoke(cli, ["review", "HEAD~1...HEAD", "--repo", str(repo.path), "--backend", "codex", "--model", model, *more])
        assert said.exit_code == 0, said.output
        assert catcher.bodies and all("You are an agent" in body for body in catcher.bodies), said.output
        return {json.loads(body).get("service_tier") for body in catcher.bodies}, said

    sent, said = review(quick, "--speed", "ultrafast")
    assert sent == {"ultrafast"} and backend.SPEED_ENV not in os.environ
    assert (
        said.stderr.startswith(f"Note: {quick} reads this change with the code graph, at ")
        and " at the ultrafast speed, " in said.stderr.splitlines()[0]
    )
    assert f"{quick} at the ultrafast speed" in said.stdout.splitlines()[-1]
    sent, said = review(quick, "--speed", "standard")
    assert sent == {None} and "speed" not in said.stderr.splitlines()[0] + said.stdout.splitlines()[-1]
    sent, said = review(slow)
    assert sent == {None} and f"{slow} has no fast speed here, so it answers at the standard one." in said.stderr.splitlines()[0]
    assert f"{slow} at the standard speed, for it has no fast one here" in said.stdout.splitlines()[-1]


@pytest.mark.parametrize(
    ("tiers", "speeds"),
    [
        ([{"id": "priority", "name": "Fast"}, {"id": "ultrafast"}], {"priority", "ultrafast"}),
        (["priority", {"name": "no id"}, 1, None], {"priority"}),
        ("priority", set()),
        (1, set()),
        (None, set()),
    ],
)
def test_the_model_is_chosen_by_its_name_in_whatever_form_codex_lists_the_speeds(tmp_path, monkeypatch, tiers, speeds):
    rows = [{"slug": "another", "service_tiers": tiers}, {"slug": backend.GRAPH_MODEL}, {}]
    said = subprocess.CompletedProcess([], 0, json.dumps({"models": rows}), "")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    plays(monkeypatch, lambda *_a, **_k: said)
    assert backend.graph_model() == backend.GRAPH_MODEL
    assert backend._listed()["another"] == speeds and backend._listed()[backend.GRAPH_MODEL] == set()


@pytest.mark.parametrize(
    ("config", "speed"),
    [
        ("", ""),
        ('service_tier = "fast"', "fast"),
        ('service_tier = "priority"', "fast"),  # as codex's requests name it
        ('service_tier = "default"', ""),
        ('service_tier = "flex"', ""),
        ("service_tier = 1", ""),
        ('service_tier = "fast"\n[features]\nfast_mode = false\nhooks = true', ""),
        ('service_tier = "ultrafast"\n[features]\nfast_mode = false\nhooks = true', "ultrafast"),
        ('profile = "work"\n[features]\nhooks = true\n[profiles.work]\nservice_tier = "fast"', "fast"),
        ('profile = "work"\nservice_tier = "fast"\n[features]\nmemories = true\n[profiles.work.features]\nfast_mode = false', ""),
    ],
)
def test_of_the_users_switches_a_call_gets_that_of_the_speed_alone(tmp_path, monkeypatch, config, speed):
    _put(tmp_path / "config.toml", config)
    monkeypatch.setenv("HOME", str(tmp_path / "none"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv(backend.SPEED_ENV, raising=False)
    assert backend.speed_chosen() == speed
    with backend.codex_env(shell=False, speed=speed) as env:
        got = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())
    off = dict.fromkeys((*backend.CODEX_REVIEW_OFF, *backend.CODEX_HANDS), False)
    assert got["features"] == off | ({f"{speed}_mode": True} if speed else {}) and got.get("service_tier", "") == speed


def test_a_codex_call_has_the_users_login_and_nothing_else_of_theirs(tmp_path, monkeypatch):
    user = tmp_path / "codex"
    _put(user / "auth.json", "old")
    _put(user / "AGENTS.md", "my rules")
    monkeypatch.setenv("HOME", str(tmp_path / "none"))
    monkeypatch.setenv("CODEX_HOME", str(user))
    with backend.codex_env() as env:
        home = Path(env["CODEX_HOME"])
        assert sorted(p.name for p in home.iterdir()) == sorted([*backend.CODEX_LOGIN, "config.toml"])
        settings = tomllib.loads((home / "config.toml").read_text())
        assert set(settings) == {*backend.CODEX_REVIEW_CONFIG, "features"} and env["PATH"] == os.environ["PATH"]
        (home / "auth.json").write_text("renewed")  # as codex writes a login it renewed
    assert (user / "auth.json").read_text() == "renewed" and not home.exists()
    assert sorted(p.name for p in user.iterdir()) == ["AGENTS.md", "auth.json"]


def test_the_service_is_taken_over_as_it_was_written_and_nothing_is_sent_when_it_cannot_be_read(tmp_path, monkeypatch):
    chosen = """model = "theirs"
profile = "work"
model_provider = "openai"
[profiles.work]
model_provider = "our own"
[model_providers."our own"]
base_url = "https://codex.example/ü"
query_params = { "api-version" = "2026-01-01" }
http_headers = { "X-Team" = "a \\"quoted\\" name" }
stream_max_retries = 3
supports_websockets = false
"""
    _put(tmp_path / "config.toml", chosen)
    monkeypatch.setenv("HOME", str(tmp_path / "none"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    with backend.codex_env() as env:
        got = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())
    assert got["model_provider"] == "our own" and got["model_providers"] == tomllib.loads(chosen)["model_providers"]
    assert "model" not in got and "profiles" not in got
    _put(tmp_path / "config.toml", chosen + '[model_providers."our own".gateway_oauth]\nauthorization_url = "https://codex.example"\n')
    with pytest.raises(backend.NoBackend, match="for a company's gateway"), backend.codex_env():
        pass
    _put(tmp_path / "config.toml", "model_provider = ")
    plays(monkeypatch, lambda *_a, **_k: pytest.fail("a call went out"))
    with pytest.raises(backend.NoBackend, match="your Codex config cannot be read"):
        backend.codex_complete("prompt", "m")
    (tmp_path / "config.toml").unlink()
    (tmp_path / "config.toml").mkdir()  # a path that no one can read as a file, whoever runs this
    with pytest.raises(backend.NoBackend, match="your Codex config cannot be read") as failed:
        backend.codex_complete("prompt", "m")
    assert str(tmp_path) not in str(failed.value)  # the review's text can become a public comment


def test_of_codexs_own_variables_a_call_keeps_the_login_and_those_that_the_chosen_provider_names(tmp_path, monkeypatch):
    chosen = """model_provider = "ours"
[model_providers.ours]
env_key = "CODEX_COMPANY_KEY"
env_http_headers = { "X-Team" = "CODEX_COMPANY_TEAM" }
[model_providers.other]
env_key = "CODEX_OTHER_KEY"
"""
    _put(tmp_path / "config.toml", chosen)
    monkeypatch.setenv("HOME", str(tmp_path / "none"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    names = ("CODEX_API_KEY", "CODEX_COMPANY_KEY", "CODEX_COMPANY_TEAM", "CODEX_OTHER_KEY", "CODEX_SQLITE_HOME", "PLAIN")
    for name in names:
        monkeypatch.setenv(name, "x")
    with backend.codex_env() as env:
        assert [name for name in names if name in env] == ["CODEX_API_KEY", "CODEX_COMPANY_KEY", "CODEX_COMPANY_TEAM", "PLAIN"]


@pytest.mark.parametrize(
    "odd",
    [
        "model_providers = 1",
        'model_provider = "a"\nmodel_providers = { a = 1 }',
        'model_provider = "a"\n[model_providers.a]\ngateway_oauth = 1\nenv_http_headers = 1',
        'model_provider = ["a"]\nprofile = ["b"]\nprofiles = 1',
        '[model_providers.a.auth]\ncommand = "x"\ncwd = "~nobody-here/x"\nsince = 2026-01-01',
    ],
)
def test_an_odd_config_is_handed_on_for_codex_to_refuse(tmp_path, monkeypatch, odd):
    _put(tmp_path / "config.toml", odd)
    monkeypatch.setenv("HOME", str(tmp_path / "none"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    with backend.codex_env() as env:
        assert tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text()).keys() & {"model_provider", "model_providers"}


def test_without_a_login_the_review_says_what_to_do_and_never_repeats_a_services_error(tmp_path, monkeypatch):
    def no_answer(argv, **_kw):
        if argv[1] == "features":
            return subprocess.CompletedProcess(argv, 0, "shell_tool  stable  false\nview_image  stable  false\n", "")
        return subprocess.CompletedProcess(argv, 1, "", "401 from https://inner.example: wrong key sk-made-up")

    def who_checked() -> str:
        check = backend.Checking(("codex", backend.codex_complete, "m"), ("claude", lambda _prompt, _model: "checked", "c"))
        assert check.complete("prompt", "") == "checked"
        assert "inner.example" not in check.model  # the report's line on who checked can go into a public comment
        return check.model

    plays(monkeypatch, no_answer)
    monkeypatch.setenv("HOME", str(tmp_path / "none"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    for name in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert "run `codex login`" in who_checked() and "cli_auth_credentials_store" in who_checked()  # in the keychain, perhaps
    _put(tmp_path / "config.toml", '[model_providers.unused]\nbase_url = "https://codex.example"\n')
    assert "run `codex login`" in who_checked()
    _put(tmp_path / "auth.json", "a login")
    assert who_checked() == "c (same family: the codex check failed: RuntimeError)"
    with pytest.raises(RuntimeError, match="wrong key"):  # whoever calls it still gets the error itself
        backend.codex_complete("prompt", "m")
