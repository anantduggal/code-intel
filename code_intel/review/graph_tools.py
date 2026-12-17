"""The review's graph as a few read-only tools a model can call while it reviews (``code-intel review --graph-tools``).

A reviewing agent pulls context from a code graph as it reads a change: who calls this function, what it calls, what
else names this type, what a change here reaches, which files change with this one, how these lines came to be.
These tools answer those questions from code-intel's graph of the change's head, and from git history up to the
change's base.

The graph is never loaded twice: a large repository's head graph is most of a review's memory. So there are two
halves:
- :class:`GraphTools`, in the review process, answers from the review's own index (``report.context.hix``) on a
  thread behind a unix socket in a private temporary folder;
- codex starts :func:`relay` (``python -m code_intel.review.graph_tools relay``) as its one MCP server: a stdio server
  with the allowed tools only, each forwarding its call to that socket. It holds no graph, so it starts at once.

Read only. The tools read the in-memory index, and history is read with ``git log`` of the base commit, never the head
or anything after it, so a review cannot see its change's future. The relay writes one line to its log when it starts
and one per call, tagged with its draw: that is how the review counts the calls of each draw
(``stats.graph_tool_calls``) and tells a server that never came up from a model that never asked
(``stats.graph_tools_started``). Each call's line carries its time in milliseconds, end to end as the relay saw it
(``stats.graph_tool_ms``): the drill-down timer.

Each reply is capped (:data:`MAX_LINES`, :data:`MAX_CHARS`) and says how much it left out, so one call on a hub
cannot fill the model's context. The tool functions take an :class:`~code_intel.review.checks.Index`, so any server
holding one can offer them.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code_intel.review.checks import Index

SERVER = "code_intel"
#: The folder the socket and the call log go in (a fresh subfolder per review); default: the system temp folder.
DIR_ENV = "CODE_INTEL_GRAPH_TOOLS_DIR"
#: The allowed tools, in the order the model sees them. Nothing else is served: no writes, no build, no network.
TOOLS = ("lookup", "callers", "callees", "references", "impact", "cochange", "line_history")
MAX_LINES = 40
MAX_CHARS = 4000
MAX_DEPTH = 3
#: Commits read for co-change, and the most files a commit may touch to count (a bulk change says nothing).
COCHANGE_COMMITS = 100
COCHANGE_MAX_FILES = 50
GIT_TIMEOUT = 20
#: What codex waits for the relay to start, and for one call. The relay loads no graph: it starts in about the time
#: Python takes to import the MCP library.
STARTUP_TIMEOUT_S = 30
TOOL_TIMEOUT_S = 60
#: Each tool says WHEN to call it, not only what it returns: how a tool is described decides whether a model uses it.
DESCRIPTIONS = {
    "lookup": "Find where a name is defined: a bare name (total), Class.method or an id, with file:line. Call it first "
    "for any name in the diff you cannot place.",
    "callers": "Who calls this function, with file:line, across the whole repository. Call it whenever a changed "
    "function's signature, return value, exceptions or behaviour changed: every caller must still fit.",
    "callees": "What this function calls. Call it to check what a changed function assumes about the code it relies on.",
    "references": "Everything that names this symbol: calls, imports, subclasses, implementations, type uses. Call it "
    "for a changed class, type, constant or module, where callers alone miss uses.",
    "impact": "What a change to this symbol reaches: its callers and theirs, up to 3 calls away, nearest first, tests "
    "marked. Call it to judge how far a change spreads and whether any test reaches it.",
    "cochange": "Files that changed in the same commits as this file, up to the change's base. Call it to find a "
    "sibling file the change should also have touched.",
    "line_history": "The commits that shaped lines start..end of a file, up to the change's base, newest first. Call it "
    "before calling a change a regression, to see why the lines were as they were.",
}
INSTRUCTIONS = """code-intel's graph of the change's head, read only: who calls what, across the whole repository, \
not only the diff. Use it before you claim anything about code outside the diff, and cite what it returned.

Worked example. The diff makes `def total(items)` in shop/cart.py raise ValueError on an empty list.
1. callers("total") returns `shop/api.py:checkout:Function  (shop/api.py:12)`: one caller.
2. Read shop/api.py near line 12: checkout passes the cart's items unchecked and does not catch ValueError.
3. The finding cites both: "checkout (shop/api.py:12) calls total, which now raises ValueError on an empty cart;
   callers lists it as the only caller, and it does not catch the error."
"""
#: Said once to a draw whose relay started but which made no call, before it answers again.
REPROMPT = (
    "\n\nYou have not used code-intel's graph tools yet. Before you answer, confirm what you claim about code "
    "outside the diff with them (callers, references, impact) and cite what they return; then answer as asked above."
)
GRAPH_NOTE = (
    "\n\nYou can also ask code-intel's graph of the change's head, with its tools: lookup (a name to its definitions), "
    "callers, callees, references (everything that names a symbol), impact (what a change reaches), cochange (files "
    "that change with a file) and line_history (how lines came to be). Use them for the walk: they are faster and "
    "more complete than grep for who calls what, also across files the diff does not touch."
)


# -- the answers (in the review process) ------------------------------------------------------------------------------


def capped(lines: list[str], head: str = "") -> str:
    """*head* and as many of *lines* as fit :data:`MAX_LINES` and :data:`MAX_CHARS`, then how many were left out."""
    out: list[str] = [head] if head else []
    size = len(head)
    for n, line in enumerate(lines):
        if n >= MAX_LINES or size + len(line) + 1 > MAX_CHARS:
            out.append(f"... {len(lines) - n} more")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def _where(ix: Index, node_id: str) -> str:
    node = ix.nodes.get(node_id)
    if node is None:
        return node_id
    line = f":{node.start_line}" if node.start_line else ""
    return f"{node_id}  ({node.file_path}{line})"


def resolve(ix: Index, symbol: str) -> tuple[str | None, str]:
    """``(node id, "")`` for a node id, a qualified name (``Cart.total``) or a bare name that names one symbol; else
    ``(None, why)``, with the candidates when there are several."""
    from code_intel.review.checks import qual_of

    if symbol in ix.symbols:
        return symbol, ""
    found = sorted({n.id for (qual, _kind), nodes in ix.by_qual.items() if qual == symbol for n in nodes})
    found = found or sorted(n.id for n in ix.by_name.get(symbol.rsplit(".", 1)[-1], []) if qual_of(n.id).endswith(symbol))
    if len(found) == 1:
        return found[0], ""
    if not found:
        return None, f"No symbol named `{symbol}` in the change's head. lookup finds definitions by name."
    return None, capped([_where(ix, i) for i in found], f"`{symbol}` names {len(found)} symbols; ask again with one id:")


def lookup(ix: Index, name: str) -> str:
    """The definitions *name* names: a bare name, a qualified name, or a node id."""
    from code_intel.review.checks import qual_of

    bare = name.rsplit(".", 1)[-1]
    ids = sorted({n.id for n in ix.by_name.get(bare, []) if qual_of(n.id).endswith(name)} | ({name} & ix.symbols.keys()))
    if not ids:
        return f"No definition named `{name}` in the change's head."
    return capped([_where(ix, i) for i in ids], f"{len(ids)} definition(s) named `{name}`:")


def _edges(ix: Index, symbol: str, direction: str, types: tuple[str, ...]) -> str:
    sid, why = resolve(ix, symbol)
    if sid is None:
        return why
    edges = ix.incoming.get(sid, []) if direction == "in" else ix.outgoing.get(sid, [])
    other = [(e.source_id if direction == "in" else e.target_id, str(e.type)) for e in edges if str(e.type) in types]
    rows = sorted({o for o in other if o[0] != sid}, key=lambda o: (ix.file_of(o[0]), o[0]))
    label = {"in": "who names it", "out": "what it names"}[direction]
    lines = [f"{kind:>10}  {_where(ix, nid)}" for nid, kind in rows]
    return capped(lines, f"{_where(ix, sid)}: {len(rows)} ({label}, {'/'.join(types)})")


def callers(ix: Index, symbol: str) -> str:
    """The functions that call *symbol*, with their files and lines."""
    return _edges(ix, symbol, "in", ("CALLS",))


def callees(ix: Index, symbol: str) -> str:
    """The functions *symbol* calls."""
    return _edges(ix, symbol, "out", ("CALLS",))


def references(ix: Index, symbol: str) -> str:
    """Everything that names *symbol*: calls, imports, subclasses, implementations and type uses."""
    return _edges(ix, symbol, "in", ("CALLS", "IMPORTS", "EXTENDS", "IMPLEMENTS", "USES_TYPE"))


def impact(ix: Index, symbol: str, depth: int = 2) -> str:
    """What a change to *symbol* reaches: its callers, theirs, up to *depth* (at most :data:`MAX_DEPTH`) calls away,
    nearest first, tests marked."""
    from search.symbols import looks_like_test_path

    sid, why = resolve(ix, symbol)
    if sid is None:
        return why
    depth = max(1, min(int(depth), MAX_DEPTH))
    seen, frontier, rows = {sid}, [sid], []
    for hop in range(1, depth + 1):
        nxt = sorted({e.source_id for f in frontier for e in ix.callers(f)} - seen)
        seen.update(nxt)
        rows += [(hop, n) for n in nxt]
        frontier = nxt
    tests = sum(looks_like_test_path(ix.file_of(n)) for _, n in rows)
    lines = [f"{hop}  {'test ' if looks_like_test_path(ix.file_of(n)) else ''}{_where(ix, n)}" for hop, n in rows]
    return capped(lines, f"{_where(ix, sid)}: reaches {len(rows)} callers within {depth} calls ({tests} in tests)")


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT, env=env, check=False)
    if proc.returncode:
        raise ValueError(proc.stderr.strip()[-300:] or f"git {args[0]} failed")
    return proc.stdout


def cochange(repo: Path, base: str, file: str) -> str:
    """The files that changed in the same commits as *file*, in the last :data:`COCHANGE_COMMITS` commits that touched
    it up to the change's base (never the change itself or later)."""
    shas = _git(repo, "log", "--format=%H", f"-n{COCHANGE_COMMITS}", base, "--", file).split()
    if not shas:
        return f"No commit touched `{file}` up to the change's base."
    together: Counter[str] = Counter()
    counted = 0
    for block in _git(repo, "show", "--name-only", "--format=@%H", "--no-renames", *shas).split("@")[1:]:
        files = [f for f in block.splitlines()[1:] if f.strip()]
        if len(files) > COCHANGE_MAX_FILES or file not in files:
            continue
        counted += 1
        together.update(f for f in files if f != file)
    lines = [f"{n:>4}  {f}" for f, n in together.most_common()]
    return capped(
        lines,
        f"`{file}` changed in {counted} commits up to the base (bulk commits left out); the files that changed with it, most often first:",
    )


def line_history(repo: Path, base: str, file: str, start: int, end: int) -> str:
    """The commits that shaped lines *start* to *end* of *file*, newest first, up to the change's base."""
    start, end = int(start), int(end)
    if start < 1 or end < start:
        return "start and end are line numbers, 1 <= start <= end."
    log = _git(repo, "log", "-n10", "--no-patch", "--date=short", "--format=%h %ad %an: %s", f"-L{start},{end}:{file}", base)
    lines = [line for line in log.splitlines() if line.strip()]
    return (
        capped(lines, f"`{file}` lines {start}-{end}, up to the change's base, newest first:")
        if lines
        else (f"No history for `{file}` lines {start}-{end} up to the change's base (a new file, or new lines).")
    )


def answer(ix: Index, repo: Path, base: str, tool: str, args: dict[str, Any]) -> str:
    """One tool call, by name, as the relay forwards it. An unknown tool or a bad argument is an answer, not an error:
    the model reads it and asks again."""
    calls: dict[str, Callable[..., str]] = {
        "lookup": lambda name: lookup(ix, name),
        "callers": lambda symbol: callers(ix, symbol),
        "callees": lambda symbol: callees(ix, symbol),
        "references": lambda symbol: references(ix, symbol),
        "impact": lambda symbol, depth=2: impact(ix, symbol, depth),
        "cochange": lambda file: cochange(repo, base, file),
        "line_history": lambda file, start, end: line_history(repo, base, file, start, end),
    }
    if tool not in calls:
        return f"No tool `{tool}`. The tools: {', '.join(TOOLS)}."
    try:
        return calls[tool](**args)
    except (TypeError, ValueError, subprocess.TimeoutExpired) as exc:
        return f"{tool} could not answer: {exc}"


def serve_one(tools: GraphTools, rfile: Any, wfile: Any) -> None:
    """Read one forwarded call (a JSON line) from *rfile* and write its answer (a JSON line) to *wfile*."""
    request = json.loads(rfile.readline())
    text = answer(tools.ix, tools.repo, tools.base, request["tool"], request.get("args") or {})
    wfile.write((json.dumps({"text": text}) + "\n").encode())


class GraphTools:
    """The answering half: a unix-socket server on a thread of the review process, for the relays codex starts.

    ``with GraphTools(report.context.hix, repo, report.base_sha) as tools:`` then, per codex run,
    ``tools.overrides(draw)`` for its ``-c`` arguments and, after it, ``tools.draw(draw)`` for what it called."""

    def __init__(self, ix: Index, repo: Path, base: str):
        self.ix, self.repo, self.base = ix, Path(repo), base
        self.folder: Path | None = None
        self._server: socketserver.ThreadingUnixStreamServer | None = None
        self._lock = threading.Lock()
        self._draws = 0
        self.records: list[dict[str, Any]] = []

    @property
    def socket(self) -> Path:
        assert self.folder is not None
        return self.folder / "s"

    @property
    def log(self) -> Path:
        assert self.folder is not None
        return self.folder / "calls.log"

    def __enter__(self) -> GraphTools:
        # CODE_INTEL_GRAPH_TOOLS_DIR: where the private folder goes, for a jail that must expose it to codex's relay
        self.folder = Path(tempfile.mkdtemp(prefix="ci-gt-", dir=os.environ.get(DIR_ENV) or None))
        if len(str(self.socket)) > 100:  # sun_path holds 104 bytes on macOS, 108 on Linux
            shutil.rmtree(self.folder)
            self.folder = Path(tempfile.mkdtemp(prefix="ci-gt-", dir="/tmp"))
        tools = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                serve_one(tools, self.rfile, self.wfile)

        self._server = socketserver.ThreadingUnixStreamServer(str(self.socket), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True, name="graph-tools").start()
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)

    def next_draw(self) -> int:
        """A new draw number: each codex run gets its own, so draws that run at once count apart."""
        with self._lock:
            self._draws += 1
            return self._draws

    def record(self, draw: int, *, reprompted: bool) -> None:
        """Keep what *draw* did, once its codex run (and any re-prompt) is over."""
        with self._lock:
            self.records.append({"draw": draw, **self.draw(draw), "reprompted": reprompted})

    def needs_reprompt(self, draw: int) -> bool:
        """A draw whose relay came up and was never called: say once that the tools are there."""
        seen = self.draw(draw)
        return seen["started"] and not seen["calls"]

    def stats(self) -> dict[str, Any]:
        """The JSON report's ``stats`` keys, one entry per draw in draw order."""
        records = sorted(self.records, key=lambda r: r["draw"])
        return {
            "graph_tool_calls": [r["calls"] for r in records],
            "graph_tool_ms": [r["ms"] for r in records],
            "graph_tools_started": [r["started"] for r in records],
            "graph_tools_reprompts": sum(r["reprompted"] for r in records),
        }

    def overrides(self, draw: int) -> list[str]:
        """The ``codex exec -c`` values that give one run the relay as its only MCP server, with the allowed tools."""
        args = ["-m", __name__, "relay", "--socket", str(self.socket), "--log", str(self.log), "--draw", str(draw)]
        package_root = str(Path(__file__).resolve().parents[2])  # so the relay imports this code-intel
        key = f"mcp_servers.{SERVER}"
        return [
            f"{key}.command={json.dumps(sys.executable)}",
            f"{key}.args={json.dumps(args)}",
            f"{key}.env={{PYTHONPATH={json.dumps(package_root)}}}",
            f"{key}.enabled_tools={json.dumps(list(TOOLS))}",
            f"{key}.startup_timeout_sec={STARTUP_TIMEOUT_S}",
            f"{key}.tool_timeout_sec={TOOL_TIMEOUT_S}",
        ]

    def draw(self, draw: int) -> dict[str, Any]:
        """What the relay of *draw* logged: whether it started, its calls by tool, and each call's milliseconds."""
        started, calls, ms = False, Counter(), {}
        if self.log.exists():
            for line in self.log.read_text().splitlines():
                tag, event, *rest = line.split(" ")
                if tag != str(draw):
                    continue
                if event == "started":
                    started = True
                elif event == "call" and len(rest) == 2:
                    calls[rest[0]] += 1
                    ms.setdefault(rest[0], []).append(float(rest[1]))
        return {"started": started, "calls": dict(sorted(calls.items())), "ms": dict(sorted(ms.items()))}


# -- the relay (the MCP server codex starts) --------------------------------------------------------------------------


def _ask(sock: str, tool: str, args: dict[str, Any]) -> str:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(TOOL_TIMEOUT_S)
            s.connect(sock)
            s.sendall((json.dumps({"tool": tool, "args": args}) + "\n").encode())
            return json.loads(s.makefile().readline())["text"]
    except (OSError, ValueError, KeyError) as exc:
        return f"The graph is not reachable ({type(exc).__name__}: {exc}); read the files instead."


def relay(sock: str, log: str, draw: int) -> Any:
    """The stdio MCP server codex starts: the allowed tools, each forwarded to the review's socket and logged."""
    from mcp.server.fastmcp import FastMCP

    def note(event: str) -> None:
        with open(log, "a") as f:  # one short write per line: lines from relays that run at once do not interleave
            f.write(f"{draw} {event}\n")

    def forward(tool: str, **args: Any) -> str:
        start = time.perf_counter()
        text = _ask(sock, tool, args)
        note(f"call {tool} {(time.perf_counter() - start) * 1000:.1f}")
        return text

    mcp = FastMCP("code-intel review graph", instructions=INSTRUCTIONS)

    @mcp.tool(description=DESCRIPTIONS["lookup"])
    def lookup(name: str) -> str:
        return forward("lookup", name=name)

    @mcp.tool(description=DESCRIPTIONS["callers"])
    def callers(symbol: str) -> str:
        return forward("callers", symbol=symbol)

    @mcp.tool(description=DESCRIPTIONS["callees"])
    def callees(symbol: str) -> str:
        return forward("callees", symbol=symbol)

    @mcp.tool(description=DESCRIPTIONS["references"])
    def references(symbol: str) -> str:
        return forward("references", symbol=symbol)

    @mcp.tool(description=DESCRIPTIONS["impact"])
    def impact(symbol: str, depth: int = 2) -> str:
        return forward("impact", symbol=symbol, depth=depth)

    @mcp.tool(description=DESCRIPTIONS["cochange"])
    def cochange(file: str) -> str:
        return forward("cochange", file=file)

    @mcp.tool(description=DESCRIPTIONS["line_history"])
    def line_history(file: str, start: int, end: int) -> str:
        return forward("line_history", file=file, start=start, end=end)

    note("started")
    return mcp


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m code_intel.review.graph_tools")
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("relay", help="the stdio MCP server codex starts")
    r.add_argument("--socket", required=True)
    r.add_argument("--log", required=True)
    r.add_argument("--draw", type=int, required=True)
    args = ap.parse_args(argv)
    relay(args.socket, args.log, args.draw).run(transport="stdio")


if __name__ == "__main__":
    main()
