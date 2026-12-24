"""The review's graph as read-only tools a model calls while it reviews (``code-intel review --graph-tools``).

A reviewing agent pulls context from a code graph as it reads a change: every flag code-intel raises, who calls this
function and what it calls (a few levels up and down), what a change here reaches, which files change with this one,
why these lines are as they are. The tools carry the names and arguments of code-intel's MCP server (review_context,
context, callers, impact, coupling, why), so a model and a skill learn one vocabulary for both.

The graph is never loaded twice: a large repository's head graph is most of a review's memory. So there are two
halves:
- :class:`GraphTools`, in the review process, answers from the review's own report (its index of the head,
  ``report.context.hix``) on a thread behind a unix socket in a private folder;
- codex starts :func:`relay` (``python -P -m code_intel.review.graph_tools relay``) as its one MCP server: a stdio server
  with the allowed tools only, each forwarding its call to that socket. It holds no graph, so it starts at once.

Read only. The tools read the in-memory index, and history is read with ``git log`` of the base commit, never the head
or anything after it, so a review cannot see its change's future. Measured per draw: the relay logs its start and
each call with its milliseconds (``stats.graph_tools_started``, ``graph_tool_calls``, ``graph_tool_ms``), and the
review side keeps the ``path:line`` sites each reply showed (``graph_tool_sites``), so a citation can be checked
against what the tools returned.

Each reply is capped (:data:`MAX_LINES`, :data:`MAX_CHARS`) and says how much it left out, so one call on a hub
cannot fill the model's context.
"""

from __future__ import annotations

import importlib
import json
import os
import re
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

from code_intel.constants import RUNS

if TYPE_CHECKING:
    from code_intel.review.checks import Index
    from code_intel.review.model import Report

SERVER = "code_intel"
#: The folder the socket and the call log go in (a fresh subfolder per review); default: the system temp folder.
DIR_ENV = "CODE_INTEL_GRAPH_TOOLS_DIR"
#: The longest socket path used: sun_path holds 104 bytes on macOS and 108 on Linux.
MAX_SOCKET_PATH = 100
#: The allowed tools, in the order the model sees them. Nothing else is served: no writes, no build, no network.
TOOLS = ("review_context", "context", "callers", "impact", "coupling", "why")
REACHES = (
    "CALLS",
    "IMPORTS",
    "EXTENDS",
    "IMPLEMENTS",
    "USES_TYPE",
    "RENDERS",
    "USES_HOOK",
)  # as checks.REACHES, which the relay does not load
MAX_LINES = 40
MAX_CHARS = 4000
MAX_DEPTH = 3
CODE_LINES = 3
#: Commits read for coupling and why, and the most files a commit may touch to count (a bulk change says nothing).
MAX_COMMITS = 100
COUPLING_MAX_FILES = 50
GIT_TIMEOUT = 20
#: How codex approves a call to these tools. ``codex exec`` cannot ask anyone, so a tool that needs approval is
#: rejected before the call reaches the relay: measured on 5 public reviews, the relay started every time and got no
#: call. The tools only read, so every call is approved.
APPROVAL = "approve"
#: What codex waits for the relay to start, and for one call. The relay loads no graph: it starts in about the time
#: Python takes to import the MCP library.
STARTUP_TIMEOUT_S = 30
TOOL_TIMEOUT_S = 60
#: Each tool says WHEN to call it, not only what it returns: how a tool is described decides whether a model uses it.
DESCRIPTIONS = {
    "review_context": "Every flag code-intel raises on this change (graph checks, contract and field changes, design "
    "drift, rules), each with its proof and the code involved, ranked. Its first page is already in your prompt; "
    "call it again for a flag's next page (flag=<id>, page=2) or a flag that did not fit.",
    "context": "Tell me about X: where it is defined (file:line), its first lines of code, its callers and callees, "
    "its parents and subclasses. Call it for any name in the diff you need to place.",
    "callers": "Who calls X, with file:line, across the whole repository. Call it whenever a changed function's "
    "signature, return value, exceptions or behaviour changed: every caller must still fit.",
    "impact": 'What a change to X reaches, by depth (max_depth up to 3). direction "callers": everything that depends '
    'on X (calls, imports, subclasses, type uses), tests marked; "callees": what X calls and what those call, with '
    'code; "both". Call it to judge how far a change spreads, up and down.',
    "coupling": "Files that changed in the same commits as this file, up to the change's base. Call it to find a "
    "sibling file the change should also have touched.",
    "why": "The commits that shaped X's lines, up to the change's base, newest first. Call it before calling a "
    "change a regression, to see why the code was as it was.",
}
INSTRUCTIONS = """code-intel's graph of the change's head, read only: who calls what across the whole repository, \
not only the diff, and every flag code-intel raises. review_context's answer for the change is already in the \
prompt: read it first. Confirm every claim about code outside the diff with these tools, and cite \
what they returned (its path and line).

Worked example. The diff makes `def total(items)` in shop/cart.py raise ValueError on an empty list.
1. review_context's answer in the prompt flags the new exception: callers of total may not catch it.
2. callers("total") returns `shop/api.py:checkout:Function  (shop/api.py:12)`: one caller.
3. Read shop/api.py near line 12: checkout passes the cart's items unchecked and does not catch ValueError.
4. The finding cites both: "checkout (shop/api.py:12) calls total, which now raises ValueError on an empty cart;
   callers lists it as the only caller, and it does not catch the error."
"""
#: Follows every prompt of a draw that has the tools. The prompt already carries review_context's answer
#: (:func:`code_intel.review.llm.review_context_block`), so a draw that never calls a tool still saw code-intel.
GRAPH_NOTE = (
    "\n\nYou can query code-intel's graph of the change's head with its tools: review_context, context, callers, "
    "impact (direction callers, callees or both; max_depth up to 3), coupling and why. review_context's answer for "
    "this change is already in this prompt: the flags code-intel raises, ranked, with their proof and code. Read it first. "
    "Call review_context again only for a flag's next page (flag=<id>, page=2) or a flag that did not fit. Confirm "
    "every claim about code outside the diff with callers, impact or context, and cite what the tool returned (its path and "
    "line) in the evidence. A claim about code outside the diff that cites no code-intel result is marked UNVERIFIED."
)
#: A site a reply shows: ``(path:line)``, as :func:`_where` writes it, or a range ``(path:first-last)``, as
#: review_context writes the lines of the code it shows.
_SITE = re.compile(r"\(([^()\s]+):(\d+)(?:-(\d+))?\)")
#: The most tokens review_context may spend on one reply, whatever a draw asks: its code blocks are the biggest replies.
MAX_REVIEW_CONTEXT_TOKENS = 24_000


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


def _code(ix: Index, node_id: str, n: int = CODE_LINES) -> list[str]:
    node = ix.nodes.get(node_id)
    if node is None or not node.start_line:
        return []
    lines = ix.snap.lines(node.file_path)[node.start_line - 1 : node.start_line - 1 + n]
    return [f"    | {line.rstrip()}" for line in lines]


def resolve(ix: Index, symbol: str, side: str = "head") -> tuple[str | None, str]:
    """``(node id, "")`` for a node id, a qualified name (``Cart.total``) or a bare name that names one symbol; else
    ``(None, why)``, with the candidates when there are several. *side* names the graph in the reply (head or base)."""
    from code_intel.review.checks import qual_of

    if symbol in ix.symbols:
        return symbol, ""
    found = sorted(n.id for n in ix.by_name.get(symbol.rsplit(".", 1)[-1], []) if qual_of(n.id).endswith(symbol))
    if len(found) == 1:
        return found[0], ""
    if not found:
        return None, _no_symbol(ix, symbol, side)
    return None, capped([_where(ix, i) for i in found], f"`{symbol}` names {len(found)} symbols; ask again with one id:")


def _no_symbol(ix: Index, symbol: str, side: str) -> str:
    """Why *symbol* names nothing. A model also asks for fields, columns and keys, which the graph does not hold;
    told so, it searches the files for them instead of guessing. For ``Owner.member`` with a known owner, says where
    the owner is, so the model reads it there."""
    owner, _, member = symbol.rpartition(".")
    oid = resolve(ix, owner, side)[0] if owner else None
    held = f" `{owner}` is {_where(ix, oid)}, and it defines no symbol named `{member}`." if oid else ""
    new = " A symbol new in this change has no history before it." if side == "base" else ""
    return (
        f"No symbol named `{symbol}` in the change's {side}.{held}{new} A field, attribute, column, key, table or "
        "config name is not a symbol: search the files for it."
    )


def _linked(ix: Index, sid: str, direction: str, types: tuple[str, ...]) -> list[tuple[str, str]]:
    edges = ix.used_by(sid) if direction == "in" else ix.uses(sid)
    ends = {(e.source_id if direction == "in" else e.target_id, str(e.type)) for e in edges if str(e.type) in types}
    return sorted((o for o in ends if o[0] != sid), key=lambda o: (ix.file_of(o[0]), o[0], o[1]))


def callers(ix: Index, symbol: str) -> str:
    """The functions that call *symbol*, with their files and lines, then those that only may call it."""
    sid, why = resolve(ix, symbol)
    if sid is None:
        return why
    rows = _linked(ix, sid, "in", RUNS)
    may = sorted({e.source_id for e in ix.may_call.get(sid, ())} - {sid, *(n for n, _ in rows)}, key=lambda n: (ix.file_of(n), n))
    lines = [_where(ix, n) for n, _ in rows] + [f"{_where(ix, n)} may call it: nothing says what its value is" for n in may]
    return capped(lines, f"{_where(ix, sid)}: {len(rows)} callers" + (f", {len(may)} that may call it" if may else ""))


def context(ix: Index, symbol: str, include: list[str] | None = None) -> str:
    """Where *symbol* is, its first lines of code, its callers and callees, and (a class) its parents and subclasses
    and the code that uses it as a type. *include* is accepted for the server's signature; everything is shown."""
    del include
    sid, why = resolve(ix, symbol)
    if sid is None:
        return why
    lines = [*_code(ix, sid, 2 * CODE_LINES)]
    for label, direction, types in (
        ("callers", "in", RUNS),
        ("callees", "out", RUNS),
        ("subclasses", "in", ("EXTENDS", "IMPLEMENTS")),
        ("parents", "out", ("EXTENDS",)),
        ("used as a type by", "in", ("USES_TYPE",)),
    ):
        rows = _linked(ix, sid, direction, types)
        if rows:
            lines.append(f"{label} ({len(rows)}):")
            lines += [f"  {_where(ix, n)}" for n, _ in rows[:10]] + ([f"  ... {len(rows) - 10} more"] if len(rows) > 10 else [])
    return capped(lines, _where(ix, sid))


def _walk(ix: Index, sid: str, depth: int, step: Callable[[str], list[str]]) -> list[tuple[int, str]]:
    seen, frontier, rows = {sid}, [sid], []
    for hop in range(1, depth + 1):
        nxt = sorted({n for f in frontier for n in step(f)} - seen, key=lambda n: (ix.file_of(n), n))
        seen.update(nxt)
        rows += [(hop, n) for n in nxt]
        frontier = nxt
    return rows


def impact(ix: Index, symbol: str, max_depth: int = 3, direction: str = "callers") -> str:
    """What a change to *symbol* reaches, nearest first, up to *max_depth* (at most :data:`MAX_DEPTH`): its dependents
    (*direction* "callers": every reference edge, tests marked), what it calls ("callees", with code), or "both"."""
    from search.symbols import looks_like_test_path

    if direction not in ("callers", "callees", "both"):
        return f"direction is callers, callees or both, not {direction!r}."
    sid, why = resolve(ix, symbol)
    if sid is None:
        return why
    depth = max(1, min(int(max_depth), MAX_DEPTH))
    parts = []
    if direction != "callees":
        rows = _walk(ix, sid, depth, lambda n: [s for s, _ in _linked(ix, n, "in", REACHES)])
        tests = sum(looks_like_test_path(ix.file_of(n)) for _, n in rows)
        lines = [f"{d}  {'test ' if looks_like_test_path(ix.file_of(n)) else ''}{_where(ix, n)}" for d, n in rows]
        parts.append(capped(lines, f"{_where(ix, sid)}: {len(rows)} dependents within {depth} ({tests} in tests)"))
    if direction != "callers":
        rows = _walk(ix, sid, depth, lambda n: [t for t, _ in _linked(ix, n, "out", RUNS)])
        lines = [entry for d, n in rows for entry in (f"{d}  {_where(ix, n)}", *_code(ix, n))]
        parts.append(capped(lines, f"{_where(ix, sid)}: calls {len(rows)} symbols within {depth}"))
    return "\n\n".join(parts)


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT, env=env, check=False)
    if proc.returncode:
        raise ValueError(proc.stderr.strip()[-300:] or f"git {args[0]} failed")
    return proc.stdout


def coupling(repo: Path, base: str, file_path: str) -> str:
    """The files that changed in the same commits as *file_path*, in the last :data:`MAX_COMMITS` commits that touched
    it up to the change's base (never the change itself or later)."""
    shas = _git(repo, "log", "--format=%H", f"-n{MAX_COMMITS}", base, "--", file_path).split()
    if not shas:
        return f"No commit touched `{file_path}` up to the change's base."
    together: Counter[str] = Counter()
    counted = 0
    for block in _git(repo, "show", "--name-only", "--format=@%H", "--no-renames", *shas).split("@")[1:]:
        files = [f for f in block.splitlines()[1:] if f.strip()]
        if len(files) > COUPLING_MAX_FILES or file_path not in files:
            continue
        counted += 1
        together.update(f for f in files if f != file_path)
    lines = [f"{n:>4}  {f}" for f, n in together.most_common()]
    return capped(
        lines,
        f"`{file_path}` changed in {counted} commits up to the base (bulk commits left out); the "
        "files that changed with it, most often first:",
    )


def why(base_ix: Index | None, repo: Path, base: str, symbol: str, max_commits: int = 8) -> str:
    """The commits that shaped *symbol*'s lines as they were at the change's base, newest first. A symbol the change
    adds has no history there."""
    if base_ix is None:
        return "No base graph: why needs the review's graph of the base."
    sid, reason = resolve(base_ix, symbol, "base")
    if sid is None:
        return reason
    node = base_ix.nodes[sid]
    if not node.start_line or not node.end_line:
        return f"`{sid}` has no line range in the base graph."
    log = _git(
        repo,
        "log",
        f"-n{max(1, int(max_commits))}",
        "--no-patch",
        "--date=short",
        "--format=%h %ad %an: %s",
        f"-L{node.start_line},{node.end_line}:{node.file_path}",
        base,
    )
    lines = [line for line in log.splitlines() if line.strip()]
    head = f"{_where(base_ix, sid)} at the change's base, newest first:"
    return capped(lines, head) if lines else f"No history for `{sid}` up to the change's base."


def answer(report: Report, repo: Path, tool: str, args: dict[str, Any]) -> str:
    """One tool call, by name, as the relay forwards it. An unknown tool or a bad argument is an answer, not an error:
    the model reads it and asks again."""
    ctx = report.context
    if ctx is None:
        return "No graph for this review."
    ix, base = ctx.hix, report.base_sha
    calls: dict[str, Callable[..., str]] = {
        "review_context": lambda tokens=12000, flag=None, page=1: _review_context(report, tokens, flag, page),
        "context": lambda symbol, include=None: context(ix, symbol, include),
        "callers": lambda symbol: callers(ix, symbol),
        "impact": lambda symbol, max_depth=3, direction="callers", include=None: impact(ix, symbol, max_depth, direction),
        "coupling": lambda file_path, scope=None, include_hints=True: coupling(repo, base, file_path),
        "why": lambda symbol, max_commits=8, history=True, token_budget=None: why(ctx.bix, repo, base, symbol, max_commits),
    }
    if tool not in calls:
        return f"No tool `{tool}`. The tools: {', '.join(TOOLS)}."
    try:
        return calls[tool](**args)
    except (TypeError, ValueError, subprocess.TimeoutExpired) as exc:
        return f"{tool} could not answer: {exc}"


def _review_context(report: Report, tokens: int, flag: str | None, page: int) -> str:
    # By module name, not ``from code_intel.review import``: that reads the package's attribute first, so a module
    # put in sys.modules (a test's stand-in) is bypassed once the real one has been imported.
    name = "code_intel.review.review_context"
    try:
        review_context = importlib.import_module(name)
    except ModuleNotFoundError as e:
        if e.name != name:
            raise  # review_context is here but cannot import what it needs: a real error, not a missing module
        return "review_context is not in this code-intel; start from context and impact on the changed symbols."
    budget = min(int(tokens), MAX_REVIEW_CONTEXT_TOKENS)
    return review_context.markdown(review_context.build(report, tokens=budget, flag=flag, page=int(page)))


def sites(text: str) -> set[str]:
    """The sites a reply showed: ``path:line``, or ``path:first-last`` for a range of lines."""
    return {f"{m.group(1)}:{m.group(2)}" + (f"-{m.group(3)}" if m.group(3) else "") for m in _SITE.finditer(text)}


def serve_one(tools: GraphTools, rfile: Any, wfile: Any) -> None:
    """Read one forwarded call (a JSON line) from *rfile*, write its answer (a JSON line) to *wfile*, and keep the
    sites it showed under the call's draw."""
    request = json.loads(rfile.readline())
    text = answer(tools.report, tools.repo, request["tool"], request.get("args") or {})
    tools.saw(int(request.get("draw") or 0), sites(text))
    wfile.write((json.dumps({"text": text}) + "\n").encode())


class GraphTools:
    """The answering half: a unix-socket server on a thread of the review process, for the relays codex starts.

    ``with GraphTools(report, repo) as tools:`` then, per codex run, ``draw = tools.next_draw()``,
    ``tools.overrides(draw)`` for its ``-c`` arguments and, after it, ``tools.record(draw, ...)``."""

    def __init__(self, report: Report, repo: Path):
        self.report, self.repo = report, Path(repo)
        self.folder: Path | None = None
        self._server: socketserver.ThreadingUnixStreamServer | None = None
        self._lock = threading.Lock()
        self._draws = 0
        self._sites: dict[int, set[str]] = {}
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
        chosen = os.environ.get(DIR_ENV) or None
        self.folder = Path(tempfile.mkdtemp(prefix="ci-gt-", dir=chosen))
        if len(str(self.socket)) > MAX_SOCKET_PATH:
            shutil.rmtree(self.folder)
            self.folder = None
            if chosen:  # never move out of the folder a jail exposes: the relay could not reach the socket
                raise ValueError(
                    f"{DIR_ENV}={chosen} is too long for the graph tools' socket path (at most {MAX_SOCKET_PATH} "
                    "bytes in all): give a shorter folder"
                )
            self.folder = Path(tempfile.mkdtemp(prefix="ci-gt-", dir="/tmp"))  # the system's own temp folder was too long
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

    def saw(self, draw: int, found: set[str]) -> None:
        with self._lock:
            self._sites.setdefault(draw, set()).update(found)

    def overrides(self, draw: int) -> list[str]:
        """The ``codex exec -c`` values that give one run the relay as its only MCP server, with the allowed tools."""
        # -P: modules come from the installation, never from the folder it starts in, which may be the one under review
        args = ["-P", "-m", __name__, "relay", "--socket", str(self.socket), "--log", str(self.log), "--draw", str(draw)]
        package_root = str(Path(__file__).resolve().parents[2])  # so the relay imports this code-intel
        key = f"mcp_servers.{SERVER}"
        return [
            f"{key}.command={json.dumps(sys.executable)}",
            f"{key}.args={json.dumps(args)}",
            f"{key}.env={{PYTHONPATH={json.dumps(package_root)}}}",
            f"{key}.enabled_tools={json.dumps(list(TOOLS))}",
            f"{key}.default_tools_approval_mode={json.dumps(APPROVAL)}",
            f"{key}.required=true",  # else codex asks the model before the relay is up, and also when it never comes up
            f"{key}.startup_timeout_sec={STARTUP_TIMEOUT_S}",
            f"{key}.tool_timeout_sec={TOOL_TIMEOUT_S}",
        ]

    def draw(self, draw: int) -> dict[str, Any]:
        """What the relay of *draw* logged (whether it started, its calls by tool, each call's milliseconds, the tool it
        called first) and the sites its replies showed."""
        started, calls, ms, first = False, Counter(), {}, None
        if self.folder is not None and self.log.exists():
            for line in self.log.read_text().splitlines():
                tag, event, *rest = line.split(" ")
                if tag != str(draw):
                    continue
                if event == "started":
                    started = True
                elif event == "call" and len(rest) == 2:
                    first = first or rest[0]
                    calls[rest[0]] += 1
                    ms.setdefault(rest[0], []).append(float(rest[1]))
        with self._lock:
            seen = sorted(self._sites.get(draw, ()))
        return {
            "started": started,
            "calls": dict(sorted(calls.items())),
            "ms": dict(sorted(ms.items())),
            "first": first,
            "sites": seen,
        }

    def record(self, draw: int) -> None:
        """Keep what *draw* did, once its codex run is over."""
        entry = {"draw": draw, **self.draw(draw)}
        with self._lock:
            self.records.append(entry)

    def stats(self) -> dict[str, Any]:
        """The JSON report's ``stats`` keys, one entry per draw in draw order, and two counts over the draws: the ones
        whose relay came up and that never called a tool (``graph_tools_idle``: valid draws, since the prompt carries
        review_context's answer), and the ones whose first call was not review_context (``graph_tools_not_first``)."""
        records = sorted(self.records, key=lambda r: r["draw"])
        return {
            "graph_tool_calls": [r["calls"] for r in records],
            "graph_tool_ms": [r["ms"] for r in records],
            "graph_tool_sites": [r["sites"] for r in records],
            "graph_tools_started": [r["started"] for r in records],
            "graph_tool_first": [r["first"] for r in records],
            "graph_tools_idle": sum(r["started"] and not r["calls"] for r in records),
            "graph_tools_not_first": sum(r["first"] not in (None, "review_context") for r in records),
        }


# -- the relay (the MCP server codex starts) --------------------------------------------------------------------------


def _ask(sock: str, draw: int, tool: str, args: dict[str, Any]) -> str:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(TOOL_TIMEOUT_S)
            s.connect(sock)
            s.sendall((json.dumps({"tool": tool, "args": args, "draw": draw}) + "\n").encode())
            return json.loads(s.makefile().readline())["text"]
    except (OSError, ValueError, KeyError) as exc:
        return f"The graph is not reachable ({type(exc).__name__}: {exc}); read the files instead."


def relay(sock: str, log: str, draw: int) -> Any:
    """The stdio MCP server codex starts: the allowed tools, each forwarded to the review's socket and logged."""
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    #: What each tool is, for a client that decides by annotations which calls need approval: it reads, changes nothing
    #: and reaches nothing outside the review.
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

    def note(event: str) -> None:
        with open(log, "a") as f:  # one short write per line: lines from relays that run at once do not interleave
            f.write(f"{draw} {event}\n")

    def forward(tool: str, **args: Any) -> str:
        start = time.perf_counter()
        text = _ask(sock, draw, tool, {k: v for k, v in args.items() if v is not None})
        note(f"call {tool} {(time.perf_counter() - start) * 1000:.1f}")
        return text

    mcp = FastMCP("code-intel review graph", instructions=INSTRUCTIONS)

    @mcp.tool(description=DESCRIPTIONS["review_context"], annotations=read_only)
    def review_context(tokens: int = 12000, flag: str | None = None, page: int = 1) -> str:
        return forward("review_context", tokens=tokens, flag=flag, page=page)

    @mcp.tool(description=DESCRIPTIONS["context"], annotations=read_only)
    def context(symbol: str, include: list[str] | None = None) -> str:
        return forward("context", symbol=symbol, include=include)

    @mcp.tool(description=DESCRIPTIONS["callers"], annotations=read_only)
    def callers(symbol: str) -> str:
        return forward("callers", symbol=symbol)

    @mcp.tool(description=DESCRIPTIONS["impact"], annotations=read_only)
    def impact(symbol: str, max_depth: int = 3, direction: str = "callers") -> str:
        return forward("impact", symbol=symbol, max_depth=max_depth, direction=direction)

    @mcp.tool(description=DESCRIPTIONS["coupling"], annotations=read_only)
    def coupling(file_path: str) -> str:
        return forward("coupling", file_path=file_path)

    @mcp.tool(description=DESCRIPTIONS["why"], annotations=read_only)
    def why(symbol: str, max_commits: int = 8) -> str:
        return forward("why", symbol=symbol, max_commits=max_commits)

    note("started")
    return mcp


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="python -P -m code_intel.review.graph_tools")
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("relay", help="the stdio MCP server codex starts")
    r.add_argument("--socket", required=True)
    r.add_argument("--log", required=True)
    r.add_argument("--draw", type=int, required=True)
    args = ap.parse_args(argv)
    relay(args.socket, args.log, args.draw).run(transport="stdio")


if __name__ == "__main__":
    main()
