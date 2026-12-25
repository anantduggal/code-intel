"""An agent's window that is open while code-intel is upgraded: a small code-intel, whose server is a stand-in that says which one it is, is
installed over another of the same version. Where the test is about an installation pip does it, else the files are put there as pip does."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import venv
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any

import pytest

import code_intel.mcp
from code_intel.mcp import renewing

pytestmark = pytest.mark.skipif(os.name == "nt", reason="there the client starts the server itself")

SERVER = """
import json, os, pathlib, signal, sys, threading, time
WHO, HOW, TOOLS = {who!r}, {how!r}, {tools!r}
here = pathlib.Path(__file__)
with here.with_name("started").open("a") as started: print(os.getpid(), file=started)
if HOW == "is deaf": time.sleep(600)
if HOW == "does not hear SIGINT": signal.signal(signal.SIGINT, lambda *_: here.with_name("heard").touch())
out = threading.Lock()
def say(**message):
    with out:
        print(json.dumps({{"jsonrpc": "2.0", **message}}), flush=True)
def wait_for(name):  # a file that the test writes when the time has come: no seconds that a slow machine makes too few
    while not here.with_name(name).exists(): time.sleep(0.01)
def answer(m):
    how, params = m["method"], m.get("params") or {{}}
    if how == "initialize":
        if HOW == "ends": os._exit(3)
        if HOW == "hangs": time.sleep(600)
        if HOW == "starts when told": wait_for("told")
        if HOW == "talks": say(method="notifications/message", params={{"data": "starting"}})
        if HOW == "comes in two parts" and not (first := here.with_name("first")).exists():
            first.touch()
            with next(here.parents[2].glob("code_intel-*/RECORD")).open("a") as record: record.write("more,,\\n")
        if HOW == "refuses": return say(id=m["id"], error={{"code": 1, "message": "no"}})
        return say(id=m["id"], result={{"protocolVersion": params["protocolVersion"], "capabilities": {{"tools": {{"listChanged": False}}}}}})
    if how == "tools/list":
        say(id=m["id"], result={{"tools": [{{"name": name}} for name in TOOLS]}})
        if HOW == "ends after its handshake": os._exit(9)
        return
    if how == "ping": return say(id=m["id"], result={{"pid": os.getpid()}})
    if HOW == "ends at its first question": os._exit(9)
    if HOW == "ends when told": wait_for("told"); os._exit(9)
    if HOW == "closes its output and stays": os.close(1); return
    name = params["name"]
    if name in ("never", "answer when told", "end when told"): here.with_name("open").touch()
    if name == "never": return
    given = params["arguments"]
    if name == "answer when told" or (name == "end when told" and given.get("who", WHO) == WHO): wait_for("told")
    if name in ("end", "end when told") and given.get("who", WHO) == WHO:
        if given.get("half"): os.write(1, b'{{"jsonrpc": "2.0", "id": ')
        os._exit(7)
    say(id=m["id"], result={{"who": WHO, "pid": os.getpid(), "ready": ready, "name": name, "flags": [sys.flags.safe_path, sys.flags.ignore_environment, sys.flags.no_user_site], "long": "x" * given.get("long", 0)}})
ready, asked = False, []
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "notifications/initialized": ready = True
    if "id" in m and "method" in m:
        if HOW == "one by one": answer(m)
        else:
            asked.append(threading.Thread(target=answer, args=(m,)))
            asked[-1].start()
for each in asked: each.join()
if HOW == "closes its output and stays": here.with_name("open").touch(); time.sleep(600)
"""


def _wheel(folder: Path, who: str, how: str = "", tools: tuple[str, ...] = ("who",)) -> Path:
    """A code-intel of version 0.1.0 with this package's own way to start a server."""
    folder.mkdir(parents=True)
    wheel, own = folder / "code_intel-0.1.0-py3-none-any.whl", Path(code_intel.mcp.__file__).parent
    files = {
        "code_intel/__init__.py": "import sys\nsys.dont_write_bytecode = True  # else what is written within one second with one length runs as it was\n",
        "code_intel/mcp/__init__.py": "",
        "code_intel/mcp/server.py": (own / "server.py").read_text(),
        "code_intel/mcp/renewing.py": (own / "renewing.py").read_text().replace("_S = 5.0", "_S = 1.0"),
        "code_intel/mcp/stdio_server.py": SERVER.format(who=who, how=how, tools=tools),
        "code_intel-0.1.0.dist-info/METADATA": "Metadata-Version: 2.1\nName: code-intel\nVersion: 0.1.0\n",
        "code_intel-0.1.0.dist-info/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = "code_intel-0.1.0.dist-info/RECORD"
    lines = [f"{name},sha256={_sha256(text)},{len(text.encode())}\n" for name, text in files.items()]
    with zipfile.ZipFile(wheel, "w") as packed:
        for name, text in {**files, record: "".join([*lines, f"{record},,\n"])}.items():
            packed.writestr(name, text)
    return wheel


def _sha256(text: str) -> str:
    """As a wheel has it (packaging.python.org, "Recording installed projects")."""
    return base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=").decode()


def _alone() -> dict[str, str]:
    """The environment without what would let a Python find this checkout."""
    return {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}


class Installation:
    """An environment of its own, in which code-intel is installed and upgraded."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.python, self.count = folder, folder / "env/bin/python", 0
        self.last: list[str] = []
        venv.create(folder / "env", with_pip=True)

    def install(self, who: str, how: str = "", tools: tuple[str, ...] = ("who",)) -> None:
        """As pip does it, without the time that it needs: the old files go, the new ones come, and the list of them is there at once and last."""
        packages = next(self.folder.glob("env/lib/*/site-packages"))
        for record in packages.glob("code_intel-*/RECORD"):
            files = [line.split(",")[0] for line in record.read_text().splitlines() if line]
            record.unlink()
            for name in files:
                (packages / name).unlink(missing_ok=True)
        with zipfile.ZipFile(self._next(who, how, tools)) as packed:
            *names, record_name = packed.namelist()
            packed.extractall(packages, names)
            (packages / "RECORD.new").write_bytes(packed.read(record_name))
        (packages / "RECORD.new").replace(packages / record_name)
        (packages / "~ode_intel").mkdir()  # pip has set the old ones aside in such a folder, and takes it away last
        (packages / "~ode_intel").rmdir()

    def install_by_pip(self, who: str, how: str = "", *, index: bool = False) -> None:
        wheel = self._next(who, how)
        self.last = ["--find-links", str(wheel.parent), "code-intel"] if index else [str(wheel)]
        self.again()

    def _next(self, who: str, how: str, tools: tuple[str, ...] = ("who",)) -> Path:
        self.count += 1
        return _wheel(self.folder / str(self.count), who, how, tools)

    def again(self) -> None:
        """What pip installed last."""
        command = [self.python, "-m", "pip", "install", "-q", "--no-index", "--no-deps", "--force-reinstall", "--disable-pip-version-check"]
        subprocess.run([*command, *self.last], check=True, env=_alone())

    @property
    def record(self) -> Path:
        return next(self.folder.glob("env/lib/*/site-packages/code_intel-0.1.0.dist-info/RECORD"))

    def wait_for_the_question(self) -> None:
        """Until a server has the one that stays open: who installs before that lets the new program get it."""
        _until(self.beside("open").exists)

    def tell(self) -> None:
        """The servers that wait for it."""
        self.beside("told").touch()

    def beside(self, name: str) -> Path:
        """A file beside the servers, by which they and a test tell each other that something has come."""
        return self.record.parents[1] / "code_intel/mcp" / name

    def takes(self, **seconds: float) -> None:
        """Other limits, for the windows from now on."""
        program = self.beside("renewing.py")
        for name, value in seconds.items():
            program.write_text(re.sub(rf"(?m)^{name} = .*$", f"{name} = {value}", program.read_text()))

    @contextlib.contextmanager
    def half_done(self) -> Iterator[None]:
        """In the middle of an installation the list of its files is not there."""
        record = self.record
        text = record.read_bytes()
        record.unlink()
        try:
            yield
        finally:
            record.write_bytes(text)

    def started(self) -> list[int]:
        """The servers that were started, by their process ids."""
        return [int(pid) for each in self.folder.glob("env/lib/*/site-packages/code_intel/mcp/started") for pid in each.read_text().split()]


class Window:
    """The agent's side of the connection."""

    def __init__(self, python: Path, *flags: str, stderr: IO[bytes] | None = None) -> None:
        self.process = subprocess.Popen(
            [python, *(flags or ["-P"]), "-m", "code_intel.mcp.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            cwd=python.parent,
            env=_alone(),
        )
        self.answers: dict[int, dict[str, Any]] = {}
        self.told: list[str] = []
        self.count = 0
        threading.Thread(target=self._read, daemon=True).start()
        self.hello = self.answer(self.ask("initialize", protocolVersion="2025-06-18", capabilities={}))
        self.send(method="notifications/initialized")

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            message = json.loads(line)
            if "method" in message:
                self.told.append(message["method"])
            else:
                assert message["id"] not in self.answers, "answered twice"
                self.answers[message["id"]] = message

    def send(self, **message: Any) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        self.process.stdin.flush()

    def ask(self, method: str, **params: Any) -> int:
        self.count += 1
        self.send(id=self.count, method=method, params=params)
        return self.count

    def call(self, name: str = "who", **arguments: Any) -> int:
        return self.ask("tools/call", name=name, arguments=arguments)

    def answer(self, asked: int) -> dict[str, Any]:
        _until(lambda: asked in self.answers or self.process.poll() is not None)
        return self.answers[asked].get("result") or self.answers[asked]

    def who(self) -> str:
        found = self.answer(self.call())
        assert found["ready"]  # the handshake was finished
        return found["who"]

    def close_the_pipe(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.close()

    def close(self) -> int:
        self.close_the_pipe()
        return self.process.wait(20)


def _until(holds: Callable[[], bool], seconds: float = 20) -> None:
    end = time.monotonic() + seconds
    while not holds():
        assert time.monotonic() < end, "it did not come"
        time.sleep(0.01)


def _is_there(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture(scope="module")
def place(tmp_path_factory: pytest.TempPathFactory) -> Installation:
    return Installation(tmp_path_factory.mktemp("installed"))


@pytest.fixture
def installation(place: Installation) -> Installation:
    place.install("A")
    for name in ("told", "heard", "open", "looks count"):  # by the test before
        place.beside(name).unlink(missing_ok=True)
    return place


@pytest.fixture
def window(installation: Installation, request: pytest.FixtureRequest) -> Iterator[Window]:
    installation.takes(**getattr(request, "param", {}))
    before = len(installation.started())
    window = Window(installation.python)
    yield window
    if window.process.poll() is None:
        window.process.terminate()
    window.process.wait(20)
    _until(lambda: not any(map(_is_there, installation.started()[before:])))  # each test leaves the machine as it was


#: For a window that waits until the limit is over, and whose next program has to start within it. The others keep the real limit, so that a
#: slow machine changes nothing.
two_seconds = pytest.mark.parametrize("window", [{"HANDSHAKE_S": 2}], indirect=True, ids=["2 s"])


@pytest.mark.parametrize("index", [False, True], ids=["from a file or from git", "from an index"])
def test_an_open_window_goes_on_with_the_new_program(installation: Installation, index: bool) -> None:
    installation.install_by_pip("A", index=index)
    window = Window(installation.python)
    before = window.answer(window.call())
    assert before["who"] == "A" and window.who() == "A"
    installation.install_by_pip("B", index=index)
    asked = [window.call(), window.call()]  # at once
    after = [window.answer(each) for each in asked]
    assert [each["who"] for each in after] == ["B", "B"] and after[0]["pid"] == after[1]["pid"]
    _until(lambda: not _is_there(before["pid"]))
    installation.install_by_pip("C", index=index)
    assert window.who() == "C"
    assert window.close() == 0


def test_the_same_program_installed_again_changes_nothing(installation: Installation) -> None:
    installation.install_by_pip("A")
    window = Window(installation.python)
    before = window.answer(window.call())
    installation.again()
    assert window.answer(window.call()) == before
    assert not window.told and window.close() == 0


def test_a_question_that_is_open_is_answered_by_who_has_it(installation: Installation, window: Window) -> None:
    before = window.answer(window.call())
    slow = window.call("answer when told")
    installation.wait_for_the_question()
    installation.install("B")
    assert window.who() == "B" and slow not in window.answers
    installation.tell()
    assert window.answer(slow)["who"] == "A"
    _until(lambda: not _is_there(before["pid"]))


def test_a_cancelled_question_holds_nothing_up(installation: Installation, window: Window) -> None:
    before = window.answer(window.call())
    never = window.call("never")
    installation.wait_for_the_question()
    installation.install("B")
    assert window.who() == "B" and _is_there(before["pid"])
    window.send(method="notifications/cancelled", params={"requestId": never})
    _until(lambda: not _is_there(before["pid"]))
    assert window.who() == "B"


def test_a_question_that_is_cancelled_while_the_new_one_starts_is_not_asked(installation: Installation, window: Window) -> None:
    installation.install("B", "starts when told")
    asked = window.call("end")  # would end whoever gets it
    window.send(method="notifications/cancelled", params={"requestId": asked})
    window.answer(window.ask("ping"))  # so it has read that
    installation.tell()
    assert window.who() == "B"


@two_seconds
@pytest.mark.parametrize("how", ["ends", "hangs", "refuses", "is deaf", "ends after its handshake", "ends at its first question"])
def test_a_new_program_that_does_not_start_leaves_the_old_one(installation: Installation, window: Window, how: str) -> None:
    installation.install("B", how)
    asked = [window.call(), window.call()]
    assert [window.answer(each)["who"] for each in asked] == ["A", "A"]
    tried = len(installation.started())
    assert window.who() == "A" and len(installation.started()) == tried  # it is not tried for each question
    installation.install("C")
    assert window.who() == "C"


def test_a_new_program_that_has_answered_no_call_yet_can_still_give_way(installation: Installation, window: Window) -> None:
    """A ping or the list of the tools does not show that it can answer from the graph."""
    old = window.answer(window.call())["pid"]
    installation.install("B", "ends when told")
    asked = window.call()
    _until(lambda: window.answer(window.ask("ping"))["pid"] != old)
    window.answer(window.ask("tools/list"))
    assert asked not in window.answers
    installation.tell()
    assert window.answer(asked)["who"] == "A"
    assert window.who() == "A"


@pytest.mark.parametrize("how", ["with a question", "with half an answer", "with nothing to do", "in the middle of an installation"])
def test_a_server_that_dies_before_anybody_saw_the_upgrade_leaves_its_questions_to_the_new_one(
    installation: Installation, window: Window, how: str
) -> None:
    old = window.answer(window.call())["pid"]
    asked = [window.call("end when told", who="A", half=how == "with half an answer")] if how != "with nothing to do" else []
    window.answer(window.ask("ping"))  # so it has the question
    installation.install("B")
    if how == "with half an answer":
        installation.tell()
    else:
        with installation.half_done() if how == "in the middle of an installation" else contextlib.nullcontext():
            os.kill(old, signal.SIGKILL)
            _until(lambda: not _is_there(old))  # the one in between has seen it: a process is there until somebody asks how it ended
            asked += [window.call()] if how == "in the middle of an installation" else []
    assert [window.answer(each)["who"] for each in asked] == ["B"] * len(asked) and window.who() == "B"
    assert not window.told and len(window.answers) == window.count  # of its handshake the client hears nothing, and nothing twice


@pytest.mark.parametrize("last", [1, 2, 3, 4])
def test_the_installation_may_come_to_its_end_between_any_two_looks(installation: Installation, last: int) -> None:
    """The one in between sees a whole installation from the *last* look on."""
    with installation.beside("renewing.py").open("a") as program:
        program.write(f"""
_seen, _looks = installed, []
def installed():
    if Path(__file__).with_name("looks count").exists(): _looks.append(1)
    return _seen()._replace(record=None) if 0 < len(_looks) < {last} else _seen()
""")
    window = Window(installation.python)
    old = window.answer(window.call())["pid"]
    installation.install("B")
    installation.beside("looks count").touch()
    os.kill(old, signal.SIGKILL)
    _until(lambda: not _is_there(old))
    assert window.who() == "B" and window.close() == 0


def test_a_new_program_that_dies_at_each_start_is_started_once(installation: Installation, window: Window) -> None:
    old = window.answer(window.call())["pid"]
    before = len(installation.started())
    installation.install("B", "ends")
    os.kill(old, signal.SIGKILL)
    assert window.process.wait(20) == 128 + signal.SIGKILL
    assert len(installation.started()) == before + 1


def test_an_installation_that_does_not_come_to_its_end_is_told(installation: Installation, tmp_path: Path) -> None:
    installation.takes(HANDSHAKE_S=0.5)
    with (tmp_path / "said").open("wb") as said:
        window = Window(installation.python, stderr=said)
    old = window.answer(window.call())["pid"]
    with installation.half_done():
        os.kill(old, signal.SIGKILL)
        assert window.process.wait(20) == 128 + signal.SIGKILL
    assert "during an installation" in (tmp_path / "said").read_text()


@two_seconds
def test_what_is_installed_while_the_new_one_hangs_gets_the_questions_of_a_server_that_died(
    installation: Installation, window: Window
) -> None:
    before = len(installation.started())
    asked = [window.call("end when told", who="A")]
    old = window.answer(window.ask("ping"))["pid"]
    installation.install("B", "hangs")
    asked.append(window.call())
    _until(lambda: len(installation.started()) > before)
    installation.install("C")
    os.kill(old, signal.SIGKILL)
    assert [window.answer(each)["who"] for each in asked] == ["C", "C"] and window.who() == "C"


def test_who_closes_the_pipe_does_not_wait_for_an_installation(installation: Installation) -> None:
    installation.takes(HANDSHAKE_S=600)
    window = Window(installation.python)
    old = window.answer(window.call())["pid"]
    with installation.half_done():
        os.kill(old, signal.SIGKILL)
        _until(lambda: not _is_there(old))
        assert window.close() == 128 + signal.SIGKILL


@pytest.mark.parametrize(
    ("window", "how"), [({}, "starts when told"), ({"HANDSHAKE_S": 0.5}, "hangs")], indirect=["window"], ids=["starts", "hangs"]
)
def test_the_old_server_dies_while_the_new_one_starts(installation: Installation, window: Window, how: str) -> None:
    before = len(installation.started())
    asked = [window.call("end when told", who="A")]
    old = window.answer(window.ask("ping"))["pid"]
    installation.install("B", how)
    asked.append(window.call())
    _until(lambda: len(installation.started()) > before)
    os.kill(old, signal.SIGKILL)
    _until(lambda: not _is_there(old))
    if how == "hangs":
        assert window.process.wait(20) == 128 + signal.SIGKILL  # nobody is left who could answer
    else:
        asked.append(window.call())
        installation.tell()
        assert window.answer(window.ask("ping"))["pid"] != old
        assert [window.answer(each)["who"] for each in asked] == ["B", "B", "B"] and window.who() == "B"


def test_a_program_that_is_installed_in_two_parts_gets_its_questions_when_it_is_whole(installation: Installation, window: Window) -> None:
    installation.install_by_pip("B", "comes in two parts")
    assert [window.who(), window.who()] == ["A", "B"]


@pytest.mark.parametrize("half", [False, True], ids=["before it answers", "in the middle of its answer"])
def test_a_question_whose_server_dies_after_an_upgrade_goes_to_the_new_one(installation: Installation, window: Window, half: bool) -> None:
    asked = window.call("end when told", who="A", half=half)
    installation.wait_for_the_question()
    installation.install("B")
    assert window.who() == "B" and asked not in window.answers
    installation.tell()
    assert window.answer(asked)["who"] == "B" and window.who() == "B"


def test_what_a_new_program_says_before_its_answer_is_for_nobody(installation: Installation, window: Window) -> None:
    installation.install("B", "talks")
    assert window.who() == "B" and not window.told


def test_in_the_middle_of_an_installation_the_old_one_answers(installation: Installation, window: Window) -> None:
    installation.install("B")
    with installation.half_done():
        assert window.who() == "A"
    assert window.who() == "B"


def test_the_window_hears_of_other_tools_and_of_nothing_else(installation: Installation, window: Window) -> None:
    assert window.hello["capabilities"]["tools"]["listChanged"] is True
    old = [tool["name"] for tool in window.answer(window.ask("tools/list"))["tools"]]
    installation.install("B")
    assert window.who() == "B" and not window.told
    installation.install("C", tools=("who", "more"))
    assert window.who() == "C"
    _until(lambda: window.told == ["notifications/tools/list_changed"])
    assert [tool["name"] for tool in window.answer(window.ask("tools/list"))["tools"]] == [*old, "more"]


@pytest.mark.parametrize("way", ["closes the pipe", "SIGTERM", "SIGINT", "SIGKILL"])
def test_no_server_is_left_when_the_client_goes(installation: Installation, window: Window, way: str) -> None:
    window.call("never")
    pids = [window.answer(window.call())["pid"]]
    installation.install("B")
    pids.append(window.answer(window.call())["pid"])  # and the first one still has a question
    if way.startswith("SIG"):
        window.process.send_signal(getattr(signal, way))
        window.process.wait(20)
    else:
        assert window.close() == 0
    _until(lambda: not any(map(_is_there, pids)))


@pytest.mark.parametrize("way", ["closes the pipe", "SIGTERM", "SIGINT", "SIGHUP"])
def test_a_new_server_that_reads_nothing_goes_with_the_client(installation: Installation, window: Window, way: str) -> None:
    old, before = window.answer(window.call())["pid"], installation.started()
    installation.install("B", "is deaf")
    asked = window.call()
    _until(lambda: len(installation.started()) > len(before))
    pids = [old, *installation.started()[len(before) :]]
    if way.startswith("SIG"):
        window.process.send_signal(getattr(signal, way))
        assert window.process.wait(20) == 128 + getattr(signal, way)
    else:
        assert window.close() == 0
        assert window.answer(asked)["pid"] == old
    _until(lambda: not any(map(_is_there, pids)))


def test_a_second_signal_reaches_a_server_that_did_not_hear_the_first(installation: Installation) -> None:
    installation.install("A", "does not hear SIGINT")
    installation.takes(END_S=60)
    window = Window(installation.python)
    server = window.answer(window.call())["pid"]
    window.call("answer when told")  # and nobody does
    window.answer(window.ask("ping"))  # so it has the question
    window.process.send_signal(signal.SIGINT)
    _until(installation.beside("heard").exists)
    window.process.send_signal(signal.SIGTERM)
    assert window.process.wait(20) == 130 and not _is_there(server)


#: Another thread gets the signal, so nothing breaks off what the main thread waits for: as when one comes the moment before it falls asleep.
NOTHING_WAKES_IT = """
import os, signal, sys, threading, time
def take_it():
    while not os.path.exists({told!r}): time.sleep(0.01)
    signal.pthread_kill(threading.get_ident(), signal.{way})
threading.Thread(target=take_it, daemon=True).start()
sys.argv = ["code_intel.mcp.server"]
from code_intel.mcp.server import main
main()
"""


@pytest.mark.parametrize("way", ["SIGINT", "SIGTERM"])
def test_a_signal_that_comes_just_before_it_waits_ends_the_connection(installation: Installation, way: str) -> None:
    window = Window(installation.python, "-P", "-c", NOTHING_WAKES_IT.format(told=str(installation.beside("told")), way=way))
    server = window.answer(window.call())["pid"]
    installation.tell()
    try:
        assert window.process.wait(20) == 128 + getattr(signal, way) and not _is_there(server)
    finally:
        window.process.kill()


def test_a_signal_leaves_no_server_that_only_closed_its_output(installation: Installation) -> None:
    installation.install("A", "closes its output and stays")
    window = Window(installation.python)
    window.call()
    installation.wait_for_the_question()  # and it was told to end, which it does not do
    window.process.send_signal(signal.SIGTERM)
    window.process.wait(20)
    _until(lambda: not _is_there(installation.started()[-1]))


def test_a_signal_ends_a_connection_whose_client_reads_nothing(installation: Installation) -> None:
    """Its server has answered and is gone; the answer is longer than the pipe takes."""
    before = len(installation.started())
    say = [{"id": 1, "method": "initialize", "params": {"protocolVersion": "1"}}, {"method": "notifications/initialized"}]
    say.append({"id": 2, "method": "tools/call", "params": {"name": "who", "arguments": {"long": 2_000_000}}})
    program = NOTHING_WAKES_IT.format(told=str(installation.beside("told")), way="SIGINT")
    window = subprocess.Popen([installation.python, "-P", "-c", program], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_alone())
    try:
        assert window.stdin is not None
        window.stdin.write(b"".join(json.dumps(each).encode() + b"\n" for each in say))
        window.stdin.close()
        _until(lambda: len(installation.started()) > before and not _is_there(installation.started()[-1]))
        installation.tell()
        assert window.wait(20) == 128 + signal.SIGINT
    finally:
        window.kill()


def test_a_ping_waits_for_no_new_server(installation: Installation, window: Window) -> None:
    installation.install("B", "starts when told")
    held = window.call()
    window.answer(window.ask("ping"))
    assert held not in window.answers
    installation.tell()
    assert window.answer(held)["who"] == "B"


def test_who_only_closes_the_pipe_still_gets_the_answer(installation: Installation) -> None:
    installation.install("A", "one by one")
    installation.takes(END_S=0.1)
    window = Window(installation.python)
    asked = window.call("answer when told")
    window.close_the_pipe()
    time.sleep(0.5)  # longer than a server gets that nobody needs: a slow machine makes the test miss a fault, never see one
    installation.tell()
    assert window.process.wait(20) == 0
    assert window.answer(asked)["who"] == "A"


def test_an_answer_of_the_old_server_comes_also_after_the_pipe_was_closed(installation: Installation) -> None:
    installation.install("A", "one by one")
    window = Window(installation.python)
    asked = window.call("answer when told")
    installation.wait_for_the_question()
    installation.install("B")
    assert window.who() == "B"
    window.close_the_pipe()
    installation.tell()
    assert window.process.wait(20) == 0
    assert window.answer(asked)["who"] == "A"


def test_long_lines_both_ways_hold_nothing_up(installation: Installation) -> None:
    installation.install("A", "one by one")
    window = Window(installation.python)
    asked = [window.call("who", long=2_000_000), window.call("who", long=2_000_000), window.call("who", given="y" * 2_000_000)]
    assert [len(window.answer(each)["long"]) for each in asked] == [2_000_000, 2_000_000, 0]
    assert window.close() == 0


def test_what_is_no_proper_cancelling_cancels_nothing(installation: Installation, window: Window) -> None:
    slow = window.call("answer when told")
    installation.wait_for_the_question()
    installation.install("B")
    held = window.call()
    for params in ([slow], {"requestId": str(slow)}, {"requestId": str(held)}, None):
        window.send(method="notifications/cancelled", params=params)
    assert window.answer(held)["who"] == "B"
    installation.tell()
    assert window.answer(slow)["who"] == "A"
    assert renewing._message(b"[" * 200_000) == {}


@pytest.mark.parametrize(
    ("flags", "kept"), [(["-P"], [1, 0, 0]), (["-P", "-s"], [1, 0, 1]), (["-I"], [1, 1, 1])], ids=["-P", "-P -s", "-I"]
)
def test_the_server_runs_with_the_flags_that_the_client_gave(installation: Installation, flags: list[str], kept: list[int]) -> None:
    window = Window(installation.python, *flags)
    assert window.answer(window.call())["flags"] == kept
    assert window.close() == 0


def test_a_server_that_ends_by_itself_ends_the_connection(window: Window) -> None:
    window.call("end")
    assert window.process.wait(20) == 7


def test_a_server_that_is_killed_ends_the_connection_as_a_shell_says_it(window: Window) -> None:
    os.kill(window.answer(window.call())["pid"], signal.SIGKILL)
    assert window.process.wait(20) == 128 + signal.SIGKILL


def test_an_environment_made_anew_with_another_python_is_looked_into(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "lib/python3.99/site-packages/code_intel-0.1.0.dist-info"
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(sys, "path", [str(tmp_path / "lib/python3.12/site-packages")])  # it was there at the start
    assert renewing.installed().record is None
    package.mkdir(parents=True)
    (package / "METADATA").write_text("Metadata-Version: 2.1\nName: code-intel\nVersion: 0.1.0\n")
    (package / "RECORD").write_text("code_intel/__init__.py,,\n")
    assert renewing.installed().record is not None and renewing._packages() == package.parent.stat().st_mtime_ns


def test_the_process_in_between_loads_none_of_the_servers_libraries() -> None:
    code = "import sys, code_intel.mcp.server, code_intel.mcp.renewing; print(sorted({'mcp', 'click', 'sqlite3', 'pyarrow', 'pydantic'} & set(sys.modules)))"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"
