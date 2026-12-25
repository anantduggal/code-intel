"""The connection of an agent's window outlives an upgrade of code-intel.

A server keeps the modules that it loaded at its start, while the update before a question runs the program that is installed now: after an
upgrade the new one writes graphs that the old one cannot read, or answers less than the window could have. So the process that the client
starts keeps only the pipes, and the server runs behind it as its child. Before a question is handed on, the installed program is compared
with the one that the child was started with. If it is another one, a new child is started beside the old one and gets the client's own
handshake again. When it has answered that, it gets the questions from then on. The old one ends once the new one has answered a call of a
tool and it has none left itself; until then it can take over again. If the new one does not start, the old one goes on. A server that dies
leaves what it had to answer to the program that is installed by then, if that is another one. The instructions of a server are part of the handshake: an open window keeps the first ones.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from importlib.metadata import Distribution, PackageNotFoundError, distributions
from pathlib import Path
from typing import IO, Any, NamedTuple

import code_intel

#: Seconds that a new server has for its handshake. It takes about two.
HANDSHAKE_S = 20.0
#: Seconds that a server which is not needed any more has to end by itself once its pipe is closed.
END_S = 5.0
#: Seconds between two looks at an installation that is not at its end, while no server is there.
LOOK_S = 0.05

Message = dict[str, Any]


class Installed(NamedTuple):
    """What tells one installation from another. The version does not: it is the same for each commit that is installed from git."""

    record: str | None  # of RECORD, the digest of every installed file; None without an installation, or in the middle of one
    source: str | None  # of direct_url.json, the commit; a package from an index has none
    graphs: tuple[str, ...]  # what makes stored graphs those of another version: all that tells it in an editable checkout


def installed() -> Installed:
    try:
        package = _package()
        record, source = (_digest(package.read_text(name)) for name in ("RECORD", "direct_url.json"))
    except (PackageNotFoundError, OSError):
        record = source = None
    try:
        graphs = tuple(sorted(os.listdir(Path(code_intel.__file__).parents[1] / "pipeline" / "graph_changes")))
    except OSError:
        graphs = ()
    return Installed(record, source, graphs)


def _package() -> Distribution:
    """Also in an environment that was made anew with another Python, as by ``uv tool upgrade --python``: its folder is another one then."""
    folders = [*sys.path, *map(str, Path(sys.prefix).glob("lib/python*/site-packages"))]
    if (found := next(iter(distributions(name="code-intel", path=folders)), None)) is None:
        raise PackageNotFoundError("code-intel")
    return found


def _digest(text: str | None) -> str | None:
    return hashlib.sha256(text.encode()).hexdigest() if text is not None else None


def _packages() -> int:
    """Changes when a package comes or goes beside ours, as one that the new program needs and that is installed after it."""
    with contextlib.suppress(PackageNotFoundError, OSError):
        return os.stat(Path(str(_package().locate_file("")))).st_mtime_ns
    return 0


class _Writer:
    """Writes lines into a pipe, in a thread of its own: who has a line to say never waits for who reads there."""

    def __init__(self, pipe: IO[bytes]) -> None:
        self._pipe = pipe
        self._lines: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def write(self, line: bytes) -> None:
        self._lines.put(line)

    def close(self) -> None:
        """After the lines that are there."""
        self._lines.put(None)

    def _write(self) -> None:
        while (line := self._lines.get()) is not None:
            with contextlib.suppress(OSError, ValueError):  # nobody reads there any more: the end of the other pipe says so
                self._pipe.write(line)
                self._pipe.flush()
        with contextlib.suppress(OSError, ValueError):
            self._pipe.close()


class _Server:
    """One server and what it was started from."""

    def __init__(self, command: list[str], program: Installed, packages: int) -> None:
        self.program, self.packages = program, packages
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert self.process.stdin is not None and self.process.stdout is not None
        self.output, self.input = self.process.stdout, _Writer(self.process.stdin)
        self.open: dict[str, bytes] = {}  # the client's questions that it has yet to answer, by their ids
        self.has_answered = False  # a call of a tool: a ping or the list of the tools does not show that it can read the graph
        self.asked = ""  # the id of our own question
        self.until = 0.0  # when its handshake has to be done
        self.tools: Any = None

    def ask(self, question: Message) -> None:
        """A question of our own, one at a time."""
        self.asked = f"code-intel-{question['method']}"
        self.input.write(_line({**question, "id": self.asked}))

    def end(self) -> int:
        """Close its pipe, by which it ends; stop it if it does not. Returns the exit code, as a shell gives it."""
        self.input.close()
        for stop in (self.process.terminate, self.process.kill):
            try:
                self.process.wait(END_S)
                break
            except subprocess.TimeoutExpired:
                stop()
        code = self.process.wait()
        return code if code >= 0 else 128 - code


class Connection:
    """What the client is connected with. Threads only read and write; what they read comes to :meth:`_serve`, which alone knows who has
    which question, so nothing here is changed by two at once."""

    _server: _Server  # the one that gets the questions

    def __init__(self, command: list[str]) -> None:
        self._command = command
        # who said something (None: the client), and what (None: its end)
        self._said: queue.SimpleQueue[tuple[_Server | None, bytes | None] | _Stopped] = queue.SimpleQueue()
        self._client = _Writer(sys.stdout.buffer)
        self._running: list[_Server] = []
        self._new: _Server | None = None  # one that has its handshake yet to do
        self._held: list[tuple[str, bytes]] = []  # the questions that came meanwhile
        self._old: list[_Server] = []  # those that have a question to answer yet, or whose successor has not answered one
        self._failed: tuple[Installed, int] | None = None  # what was installed when a new server did not start
        self._handshake: Message = {}
        self._told: Message = {}  # what the client was told in it
        self._ready: bytes | None = None
        self._listing: set[str] = set()  # the ids of the client's questions for the tools
        self._tools: Any = None  # the tools that the client knows
        self._closed = False  # the client asks nothing any more
        self._half_since = 0.0  # when an installation was first seen that is not at its end, with no server there

    def run(self) -> int:
        """Serve until the client goes away or the server ends. Returns the exit code."""
        self._hear_signals()
        number = 0
        try:
            self._server = self._start(installed(), _packages())
            threading.Thread(target=self._read, args=(sys.stdin.buffer, None), daemon=True).start()
            code = self._serve()
            self._client.close()
            threading.Thread(target=self._say_the_end_of, args=(self._client.thread,), daemon=True).start()
            while self._client.thread.is_alive():
                self._next()
        except _Stopped as stopped:
            number = stopped.args[0]
            code = 128 + number
        for server in self._running:
            server.process.send_signal(number or signal.SIGTERM)
        for server in self._running:
            server.end()
        return code

    def _hear_signals(self) -> None:
        """The first signal ends the connection. Each one after it goes on to the servers: a client can send SIGINT, which a server that is
        at work does not hear, and then SIGTERM.

        Python runs a handler when the main thread takes its next step. If a signal comes just before that thread falls asleep, nothing wakes
        it. But the number of each signal is written into this pipe at once, whatever any thread does: so a thread that reads it is told."""
        comes, goes = os.pipe()
        os.set_blocking(goes, False)
        signal.set_wakeup_fd(goes, warn_on_full_buffer=False)
        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            signal.signal(getattr(signal, name), lambda *_: None)  # else the system ends us, and the servers stay

        def hear() -> None:
            self._said.put(_Stopped(*os.read(comes, 1)))
            while number := os.read(comes, 1):
                for server in [*self._running]:
                    server.process.send_signal(number[0])

        threading.Thread(target=hear, daemon=True).start()

    def _next(self, seconds: float | None = None) -> tuple[_Server | None, bytes | None]:
        """What is said next. queue.Empty when it takes longer than that."""
        said = self._said.get(timeout=seconds)
        if isinstance(said, _Stopped):
            raise said
        return said

    def _say_the_end_of(self, thread: threading.Thread) -> None:
        thread.join()
        self._said.put((None, None))

    def _start(self, program: Installed, packages: int) -> _Server:
        server = _Server(self._command, program, packages)
        self._running.append(server)
        threading.Thread(target=self._read, args=(server.output, server), daemon=True).start()
        return server

    def _read(self, pipe: IO[bytes], who: _Server | None) -> None:
        with contextlib.suppress(OSError, ValueError):  # what cannot be read has ended
            for line in iter(pipe.readline, b""):
                if who is None or line.endswith(b"\n"):  # else the server died while it wrote: another one gets the question
                    self._said.put((who, line))
        self._said.put((who, None))

    def _serve(self) -> int:
        while True:
            left = self._new.until - time.monotonic() if self._new is not None else None
            if left is None and self._server not in self._running and not (self._closed and self._old):  # nobody is there to answer
                if self._closed or not self._told or self._ready is None:
                    return self._server.end()
                now = installed()  # one look for both questions: it can come to its end between two
                if self._is_another(now):
                    self._renew(now)
                    continue
                if not self._is_half(now):
                    return self._server.end()
                self._half_since = self._half_since or time.monotonic()
                if time.monotonic() > self._half_since + HANDSHAKE_S:
                    print(
                        f"code-intel: its server ended during an installation, which has not come to its end in {HANDSHAKE_S:.0f} s",
                        file=sys.stderr,
                    )
                    return self._server.end()
                left = LOOK_S
            if left is not None and left <= 0:  # only a new one has an end to its time here
                self._does_not_start()
                continue
            try:
                who, line = self._next(left)
            except queue.Empty:
                continue
            if who is not None and line is not None:
                self._from_server(who, line)
            elif line is not None:
                self._from_client(line)
            elif who is None:
                self._close()
            else:
                self._ended(who)

    def _close(self) -> None:
        """The client asks nothing any more. What it asked is answered, however long that takes, as by a server without us."""
        self._closed = True
        if self._new is not None:
            self._does_not_start()
        for server in self._running:
            server.input.close()

    # -- what the client says ------------------------------------------------------------------------------------------

    def _from_client(self, line: bytes) -> None:
        message = _message(line)
        method, asked = message.get("method"), _id(message.get("id"))
        if method == "notifications/cancelled":
            self._cancelled(message.get("params"), line)
        elif method is None or asked is None:
            if method == "notifications/initialized":
                self._ready = line
            self._server.input.write(line)  # an answer, too: our server asks the client nothing, so none can be for an old one
        elif method == "initialize" or (method == "ping" and self._server in self._running):
            if method == "initialize":
                self._handshake = message
            self._hand_on(asked, line)
        else:
            if method == "tools/list":
                self._listing.add(asked)
            is_there = self._server in self._running  # else the loop looks for another one
            if is_there and self._new is None and self._told and self._ready is not None and self._is_another(now := installed()):
                self._renew(now)
            if self._new is not None or not is_there:
                self._held.append((asked, line))
            else:
                self._hand_on(asked, line)

    def _hand_on(self, asked: str, line: bytes) -> None:
        self._server.open[asked] = line
        self._server.input.write(line)

    def _cancelled(self, params: object, line: bytes) -> None:
        """A cancelled question need not be answered: nobody waits for it any more."""
        asked = _id(params.get("requestId")) if isinstance(params, dict) else None
        self._listing.discard(asked or "")
        if any(held == asked for held, _ in self._held):
            self._held = [(held, text) for held, text in self._held if held != asked]
            return
        server = next((each for each in self._old if asked in each.open), self._server)
        server.input.write(line)
        if asked is not None:
            server.open.pop(asked, None)
        self._let_go()

    def _is_another(self, now: Installed) -> bool:
        if now == self._server.program or self._is_half(now):
            return False
        return self._failed is None or self._failed != (now, _packages())

    def _is_half(self, now: Installed) -> bool:
        """In the middle of an installation."""
        return now.record is None and self._server.program.record is not None

    # -- a new server --------------------------------------------------------------------------------------------------

    def _renew(self, program: Installed) -> None:
        """Start one, and give it the client's own handshake, with the version of the protocol that the client was told."""
        packages, self._half_since = _packages(), 0.0
        try:
            self._new = new = self._start(program, packages)
        except OSError:
            self._failed = program, packages
            return
        new.until = time.monotonic() + HANDSHAKE_S
        params = {**self._handshake.get("params", {}), "protocolVersion": self._told.get("protocolVersion")}
        new.ask({**self._handshake, "params": params})

    def _greeted(self, new: _Server, message: Message) -> None:
        if "method" in message or message.get("id") != new.asked:
            return  # it has not taken over: what it says by itself is for nobody
        result = message.get("result")
        if new.asked != "code-intel-tools/list":
            if not isinstance(result, dict) or result.get("protocolVersion") != self._told.get("protocolVersion") or self._ready is None:
                return self._does_not_start()
            new.input.write(self._ready)
            return new.ask({"jsonrpc": "2.0", "method": "tools/list"})
        if not isinstance(result, dict) or installed() != new.program:  # the second: what it has loaded may be of two programs
            return self._does_not_start()
        new.tools = result.get("tools")
        self._new = None
        if self._server in self._running:
            self._old.append(self._server)
        self._goes_on_with(new)

    def _does_not_start(self) -> None:
        assert self._new is not None
        new, self._new = self._new, None
        self._failed = new.program, new.packages
        self._stop(new)
        self._goes_on_with(self._server)

    def _goes_on_with(self, server: _Server) -> None:
        self._server = server
        if server not in self._running:
            return  # what is held waits for the one that the loop looks for
        held, self._held = self._held, []
        for asked, line in held:
            self._hand_on(asked, line)
        if self._tools is not None and server.tools not in (None, self._tools):  # a new list costs the client what is cached of its prompt
            self._client.write(_line({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}))

    def _let_go(self) -> None:
        """End the old servers that nobody needs any more."""
        for server in [each for each in self._old if self._server.has_answered and not each.open]:
            self._old.remove(server)
            self._stop(server)

    def _stop(self, server: _Server) -> None:
        threading.Thread(target=server.end, daemon=True).start()

    # -- what a server says --------------------------------------------------------------------------------------------

    def _from_server(self, server: _Server, line: bytes) -> None:
        message = _message(line)
        if server is self._new:
            return self._greeted(server, message)
        if server is not self._server and server not in self._old:
            return None
        asked = _id(message.get("id")) if "method" not in message else None
        if asked is not None:
            question = server.open.pop(asked, None)
            server.has_answered = server.has_answered or (question is not None and _message(question).get("method") == "tools/call")
            line = self._answered(server, asked, message, line)
        self._client.write(line)
        return self._let_go()

    def _answered(self, server: _Server, asked: str, message: Message, line: bytes) -> bytes:
        result = message.get("result")
        if not self._told and asked == _id(self._handshake.get("id")) and isinstance(result, dict):
            self._told = result
            result.setdefault("capabilities", {}).setdefault("tools", {})["listChanged"] = True  # said when a new server has others
            return _line(message)
        if asked in self._listing:
            self._listing.discard(asked)
            if isinstance(result, dict):
                self._tools = server.tools = result.get("tools")
        return line

    def _ended(self, server: _Server) -> None:
        """A server has ended. What it had to answer goes to another one: to its successor, also to one that is yet to start, or from one that
        has not answered a call yet back to the one before it. Without another the connection ends (:meth:`_serve`), and the client sees that."""
        self._running.remove(server)
        self._stop(server)  # its pipe, and what the system keeps of it
        if server is self._new:
            return self._does_not_start()
        if server in self._old:
            self._old.remove(server)
        elif server is self._server and self._old and not server.has_answered:
            self._failed = server.program, server.packages
            self._goes_on_with(self._old.pop())
        else:
            if server is self._server:
                self._held = [*server.open.items(), *self._held]
            return None
        for asked, line in server.open.items():
            self._hand_on(asked, line)
        return None


class _Stopped(BaseException):
    """By a signal, whose number it holds."""


def _message(line: bytes) -> Message:
    try:
        found = json.loads(line)
    except (ValueError, RecursionError):
        return {}  # the server says what is wrong with it
    return found if isinstance(found, dict) else {}


def _line(message: Message) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


def _id(value: object) -> str | None:
    """1 and "1" are two ids."""
    return json.dumps(value) if value is not None else None
