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

A model that lacks a function to judge a place names it, and one call has to give it: ``context`` answers with the whole code, then with a
line for each thing that it uses and that uses it, nearest first (:mod:`code_intel.review.code_of`). Every other reply is a list (:data:`MAX_LINES`,
:data:`MAX_CHARS`). Each says what it left out and how to get it, so one call on a hub cannot fill the model's context.
"""

from __future__ import annotations

import importlib
import io
import json
import os
import re
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import Future, wait
from contextlib import contextmanager, nullcontext, suppress
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import partial, wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from code_intel.advanced.budget import estimate_tokens
from code_intel.constants import RUNS
from code_intel.review.children import current, on_its_own, run_git
from code_intel.review.scratch import stop_waits

if TYPE_CHECKING:
    from code_intel.review.checks import Context, Index
    from code_intel.review.model import Report

SERVER = "code_intel"
#: The folder the socket and the call log go in (a fresh subfolder per review); default: the system temp folder.
DIR_ENV = "CODE_INTEL_GRAPH_TOOLS_DIR"
#: The longest socket path used: sun_path holds 104 bytes on macOS and 108 on Linux.
MAX_SOCKET_PATH = 100
#: The allowed tools, in the order the model sees them. Nothing else is served: no writes, no build, no network.
TOOLS = ("review_context", "context", "callers", "search", "impact", "coupling", "why")
#: Only for who is asked for it: the reader hands in an issue the moment it is proven, so a stop does not take it away.
FOUND = "found"
#: And only for a reader who has no other way to the project: which files there are (:mod:`code_intel.review.one_reader`).
FILES = "files"
#: What the change alters in the graph: the reader looks at it when it wants to.
CHANGES = "changes"
REACHES = (
    "CALLS",
    "IMPORTS",
    "EXTENDS",
    "IMPLEMENTS",
    "USES_TYPE",
    "RENDERS",
    "USES_HOOK",
)  # as checks.REACHES, which the relay does not load
HANDED_OVER = "REFERENCES"  # as a value: in a list of steps, a table of handlers. No check counts it as a use, a reader wants to see it
#: How long the calls of one draw get an answer, from the first one on: a reader that goes on asking ends without an answer of its own. No
#: number of calls says that: with a project open to it a model looks up 48 things in the middle, many at once.
ASKING_SECONDS = 300
NO_MORE = "No more calls: what there was for them is used up. Decide now with what you have; where the code that decides is still missing, say which."
#: What comes before the answer where each issue is handed in by itself and the answer names none (:mod:`code_intel.review.one_reader`); also when nothing else is taken any more.
HAND_IN_FIRST = "hand in with found(..) what you have found and not handed in yet"
_WIDE_USED = "There is no room left for a wide answer. Ask for exact file and line ranges in the rounds that are left."
A_TURN = 1.0  # seconds without a question: the next one comes from another turn of the model, those of one turn follow each other at once. Only for what no script asks
ROOM = "what it may read"
COST = "what a review may cost"
_TOO_LITTLE = 2_000  # tokens: with less room no answer worth a turn fits
_CUT = "[cut here: there is no room for more]"
SOON_OVER = 60  # seconds before that, each answer says so: a model has no clock
#: What one call can ask at once, and the room that the code of all of them has together.
MOST_AT_ONCE = 8
MAX_PLACE_LINES = 200
ROOM_TOKENS = 12_000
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
#: So long an answer can take: the review says that there is none yet before codex gives the call up. The answer that came just when codex did so ended the
#: server, and with it every tool of the run. The review alone decides that, for it has to know what the agent heard; the relay waits a little longer, for the
#: case that the review says nothing at all.
ANSWER_WITHIN, RELAY_WAITS_MORE = TOOL_TIMEOUT_S - 10, 5
LATE = (
    f"No answer within {ANSWER_WITHIN} seconds. It comes with your next answer, as soon as it is ready; the other tools answer meanwhile."
)
#: Each tool says WHEN to call it, not only what it returns: how a tool is described decides whether a model uses it.
_THE_REST = "your answer names only those that you have not handed in."
DESCRIPTIONS = {
    "review_context": "Every flag code-intel raises on this change (graph checks, contract and field changes, design "
    "drift, rules), each with its proof and the code involved, ranked. Its first page is already in your prompt; "
    "call it again for a flag's next page (flag=<id>, page=2) or a flag that did not fit.",
    "context": "Give me the code of X: all of it, with line numbers; then a line for each thing that it uses and for each that uses it, "
    "nearest first. X is a function, method or class; a field, key, column or constant (then the lines "
    'where it stands); a file (then what is in it); a place such as "shop/cart.py:120-180" (then also where that is defined which these lines use); or, where you do not know the name, what it '
    'does, in a few words ("handler of domain events"). Call it for each piece of code that '
    "a claim hangs on and that you have not seen, before you say that you cannot tell. Ask for all that you need at once, as a list of up to "
    f"{MOST_AT_ONCE}: one call answers them together.",
    "callers": "Who uses X, with file:line and the text of each place, across the whole repository: calls first, then who renders it, hands "
    "it on, extends it or names it as a type. Call it whenever a changed function's "
    "signature, return value, exceptions or behaviour changed: every caller must still fit. X can be a list of up to "
    f"{MOST_AT_ONCE} names.",
    "search": "Where a text stands, in every file of the project: each line that matches a regular expression (Perl's), with the function around "
    "it. path: only this folder, or files that match this pattern (`*.py`). Call it for what no name leads to: a table, a setting, a key, a "
    "message, a route, a part of a name.",
    "impact": 'What a change to X reaches, by depth (max_depth up to 3). direction "callers": everything that depends '
    'on X (calls, imports, subclasses, type uses), tests marked; "callees": what X calls and what those call, with '
    'code; "both". Call it to judge how far a change spreads, up and down.',
    "coupling": "Files that changed in the same commits as this file, up to the change's base. Call it to find a "
    "sibling file the change should also have touched.",
    FOUND: "Hand in one issue, as soon as it is proven, beside your next questions: then it counts, also if your time ends before you have "
    "written the answer. Call it once for each issue, with the fields of the answer (new: false for one that the base already had); "
    + _THE_REST,
    FILES: "Which files of the project there are: below a folder, or whose path matches a pattern (`shop/**/*.py`); all of them without a path. Call it to find a "
    "test, a settings file or a neighbour whose name you do not know.",
    CHANGES: "What this change alters in the graph of the project: each function, type and field that it adds, alters or takes away; who uses it, now and "
    "before; what it uses now and did not before. It shows where the change reaches beyond its own lines.",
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
    "\n\nYou can query code-intel's graph of the change's head with its tools: review_context, context, callers, search (a pattern in all files), "
    "impact (direction callers, callees or both; max_depth up to 3), coupling and why. context gives the whole code of what you name, "
    "and a line for each thing that it uses and that uses it. Fetch with it each function, field or place that a claim hangs on and that you have not seen: "
    '"I cannot tell" is an answer only after that. review_context\'s answer for '
    "this change is already in this prompt: the flags code-intel raises, ranked, with their proof and code. Read it first. "
    "Call review_context again only for a flag's next page (flag=<id>, page=2) or a flag that did not fit. Confirm "
    "every claim about code outside the diff with callers, impact or context, and cite what the tool returned (its path and "
    "line) in the evidence. A claim about code outside the diff that cites no code-intel result is marked UNVERIFIED."
)
#: A site a reply shows: ``(path:line)``, as :func:`where` writes it, or a range, ``(path:first-last)`` or ``at path:first-last``, as
#: review_context and context write the lines of the code they show.
_SITE = re.compile(r"(?:\(| at )([^()\s]+):(\d+)(?:-(\d+))?(?=\)|$)", re.MULTILINE)
#: The most tokens review_context may spend on one reply, whatever a draw asks: its code blocks are the biggest replies.
MAX_REVIEW_CONTEXT_TOKENS = 24_000


# -- the answers (in the review process) ------------------------------------------------------------------------------


def capped(lines: list[str], head: str = "", *, most: int = MAX_LINES, chars: int = MAX_CHARS, there: int | None = None) -> str:
    """*head* and as many of *lines* as fit *most* and *chars*, then how many were left out. *there*: how many there are, where *lines*
    are only the first ones."""
    there = len(lines) if there is None else there
    out: list[str] = [head] if head else []
    size = len(head)
    for n, line in enumerate(lines):
        if n >= most or size + len(line) + 1 > chars:
            out.append(f"... {there - n} more")
            break
        out.append(line)
        size += len(line) + 1
    else:
        out += [f"... {there - len(lines)} more"] if there > len(lines) else []
    return "\n".join(out)


def where(ix: Index, node_id: str) -> str:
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


def resolve(ix: Index, symbol: str, side: str = "head", apart: Collection[tuple[str, int]] = (), room: int = 0) -> tuple[str | None, str]:
    """The node id of the definition that *symbol* names, by the server's rules (:mod:`code_intel.review.names`), and what is to be said
    beside the answer; or None and what to say in its place, with the candidates when there are several. *side* names the graph in the reply
    (head or base). *apart*: the lines that are told already. *room*: for the lines of a name that is no symbol (:func:`code_intel.review.code_of.no_symbol`)."""
    from code_intel.review.code_of import file_request, no_symbol  # not at the top: the relay loads this file and answers nothing itself

    found, said = ix.names.find(symbol.strip())
    if len(found) == 1:
        return found[0], said
    if found:
        return None, capped([where(ix, i) for i in found], f"`{symbol}` names {len(found)} symbols; ask again with one id:")
    path, _ = file_request(symbol) or (symbol.strip(), False)
    if files := ix.names.files(path):
        return (
            None,
            f"`{path}` is a file, and no function or class: ask for something in it. context shows what that is: {', '.join(files[:20])}",
        )
    return None, said or no_symbol(ix, symbol, side, apart, room)


def beside(said: str) -> str:
    """What :func:`resolve` has to say of the name, below the answer."""
    return f"\n\n{said}" if said else ""


def linked(ix: Index, sid: str, direction: str, types: tuple[str, ...]) -> list[tuple[str, str]]:
    edges = ix.used_by(sid) if direction == "in" else ix.uses(sid)
    ends = {(e.source_id if direction == "in" else e.target_id, str(e.type)) for e in edges if str(e.type) in types}
    return sorted((o for o in ends if o[0] != sid), key=lambda o: (ix.file_of(o[0]), o[0], o[1]))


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
        rows = _walk(ix, sid, depth, lambda n: [s for s, _ in linked(ix, n, "in", (*REACHES, HANDED_OVER))])
        tests = sum(looks_like_test_path(ix.file_of(n)) for _, n in rows)
        lines = [f"{d}  {'test ' if looks_like_test_path(ix.file_of(n)) else ''}{where(ix, n)}" for d, n in rows]
        parts.append(capped(lines, f"{where(ix, sid)}: {len(rows)} dependents within {depth} ({tests} in tests)"))
    if direction != "callers":
        rows = _walk(ix, sid, depth, lambda n: [t for t, _ in linked(ix, n, "out", RUNS)])
        lines = [entry for d, n in rows for entry in (f"{d}  {where(ix, n)}", *_code(ix, n))]
        parts.append(capped(lines, f"{where(ix, sid)}: calls or renders {len(rows)} symbols within {depth}"))
    return "\n\n".join(parts) + beside(why)


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    proc = run_git(["git", "-C", str(repo), *args], timeout=GIT_TIMEOUT, env=env)
    if proc.returncode:
        raise ValueError(io.TextIOWrapper(io.BytesIO(proc.stderr)).read().strip()[-300:] or f"git {args[0]} failed")
    return io.TextIOWrapper(io.BytesIO(proc.stdout)).read()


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
    head = f"{where(base_ix, sid)} at the change's base, newest first:"
    return capped(lines, head) if lines else f"No history for `{sid}` up to the change's base."


def answer(
    report: Report,
    repo: Path,
    tool: str,
    args: dict[str, Any],
    of: int = 1,
    altered: Callable[[], str] | None = None,
) -> str:
    """One tool call, by name, as the relay forwards it. An unknown tool or a bad argument is an answer, not an error:
    the model reads it and asks again. *of*: among so many names one that is asked by itself shares the room
    of the call. *altered*: what the change alters in the graph."""
    from code_intel.review.code_of import (
        callers,
        context,
        is_taken_away,
        search,
    )  # not at the top: the relay loads this file and answers nothing itself

    ctx = report.context
    if ctx is None:
        return "No graph for this review."
    ix, base = ctx.hix, report.base_sha

    def there(name: str, read: Callable[[], str]) -> str:
        return _of_before_alone(ctx, name) or read()

    calls: dict[str, Callable[..., str]] = {
        "review_context": lambda tokens=12000, flag=None, page=1: _review_context(report, tokens, flag, page),
        "context": lambda symbol, include=None: _each(symbol, lambda one, of: there(one, lambda: context(ix, one, include, of=of)), of),
        "callers": lambda symbol: _each(
            symbol,
            lambda one, of: there(
                one, lambda: callers(ix, one, of=of, told=ctx.told, had=ctx.had, constants=ctx.constants, is_gone=is_taken_away(ctx, one))
            ),
            of,
        ),
        "search": lambda pattern, path="": search(ix, pattern, path),
        FILES: lambda path="": _files(ix, path),
        CHANGES: altered or (lambda: "Not offered here."),
        "impact": lambda symbol, max_depth=3, direction="callers", include=None: impact(ix, symbol, max_depth, direction),
        "coupling": lambda file_path, scope=None, include_hints=True: coupling(repo, base, file_path),
        "why": lambda symbol, max_commits=8, history=True, token_budget=None: why(ctx.bix, repo, base, symbol, max_commits),
    }
    if tool not in calls:
        return f"No tool `{tool}`. The tools: {', '.join(TOOLS)}."
    try:
        return calls[tool](**args)
    except Exception as exc:  # noqa: BLE001 -- the relay would say that there is no graph; so the model asks on, and the review tells that one failed
        return f"{tool} could not answer: {type(exc).__name__}: {exc}"


def _files(ix: Index, path: str) -> str:
    """The files that a *path* means, as everywhere where one is written (:func:`code_intel.review.word_search.files_meant`)."""
    from code_intel.review.word_search import files_meant  # the relay does not search

    found = sorted(files_meant(path.strip(), ix.snap.files))
    return (
        capped(found, f"{len(found)} files:", most=1_000, chars=ROOM_TOKENS * 4) if found else f"No file of the project matches `{path}`."
    )


def _each(symbol: str | list[str], ask: Callable[[str, int], str], of: int) -> str:
    """The answer for a name, one *of* so many; for several, one after the other, each below its name. *ask* hears how many share the room."""
    if isinstance(symbol, str):
        return ask(symbol, of)
    now, later = _names(symbol)
    more = [_not_answered(later)] if later else []
    return "\n\n".join([*(f"=== {name}\n{ask(name, len(now))}" for name in now), *more]) or "Give a name, or a list of names."


def _names(symbol: list[str]) -> tuple[list[str], list[str]]:
    """The first distinct names and any that need another call."""
    names = list(dict.fromkeys(symbol))
    return names[:MOST_AT_ONCE], names[MOST_AT_ONCE:]


def _not_answered(later: list[str]) -> str:
    return f"Not answered, for {MOST_AT_ONCE} fit in one call; ask again: {', '.join(later)}"


def _within(text: str, tokens: int) -> str:
    if estimate_tokens(text) <= tokens:
        return text
    end = text.rfind("\n", 0, max(tokens * 4 - len(_CUT), 0))
    return f"{text[:end]}\n{_CUT}" if end > 0 else _CUT


class _ReplyPart(NamedTuple):
    text: str
    wide: bool = True
    omitted: str = ""
    names: Collection[str] = ()  # those of several that it answers, each below its name


def _of_before_alone(ctx: Context, name: str) -> str:
    """Where *name* asks for a file, or for lines of one, that the change takes away: how to read it as it was."""
    from code_intel.review.code_of import file_request  # the relay does not use the graph

    path, is_old = file_request(name) or ("", True)
    if is_old or path in (matches := ctx.hix.names.files(path)):
        return ""
    before = ctx.bix.names.file(path)
    if not before or (matches and before != path):
        return ""
    return f'`{before}` exists before the change only. To read it, ask context("{before}:b1-{MAX_PLACE_LINES}").'


def _range_parts(ix: Index, path: str, first: int, last: int, of: int, *, is_old: bool, begin: int) -> list[_ReplyPart]:
    from code_intel.review.code_of import place_context, place_lines  # the relay does not use the graph

    parts = [_ReplyPart(place_lines(ix, path, first, last, is_old=is_old, begin=begin), False)]
    extra = place_context(ix, path, first, last, of, is_old=is_old)
    if extra:
        side = "base " if is_old else ""
        omitted = f"More context for `{path}` ({side}lines {first}-{last}) was left out for want of wide answer room."
        parts.append(_ReplyPart(extra, omitted=omitted))
    return parts


def _requested_places(report: Report, tool: str, args: dict[str, Any]) -> dict[str, Callable[[], list[_ReplyPart]]]:
    """Line requests on either side and old-only file notices, which do not depend on wide answer room."""
    from code_intel.review.code_of import column, named_place  # the relay does not use the graph

    ctx, symbol = report.context, args.get("symbol")
    accepted = {"symbol", "include"} if tool == "context" else {"symbol"}
    if ctx is None or args.keys() - accepted:
        return {}
    if isinstance(symbol, str):
        names = [symbol]
    elif isinstance(symbol, list) and all(isinstance(name, str) for name in symbol):
        names, _ = _names(symbol)
    else:
        return {}
    out: dict[str, Callable[[], list[_ReplyPart]]] = {}
    for name in names:
        if note := _of_before_alone(ctx, name):
            out[name] = lambda note=note: [_ReplyPart(note, False)]
        elif tool == "context":
            for ix, is_old in ((ctx.hix, False), (ctx.bix, True)):
                if (place := named_place(ix, name, is_old=is_old)) is not None:
                    out[name] = partial(_range_parts, ix, *place, len(names), is_old=is_old, begin=column(ix, name, is_old=is_old))
    return out


def _with_places(
    tools: GraphTools,
    tool: str,
    args: dict[str, Any],
    places: dict[str, Callable[[], list[_ReplyPart]]],
    has_room: bool,
) -> tuple[list[_ReplyPart], list[str], list[str]]:
    """Mixed replies and the names they left unanswered. Exact ranges and old-only notices do not spend wide answer room."""
    symbol = args["symbol"]
    if isinstance(symbol, str):
        return places[symbol](), [], []
    names, later = _names(symbol)
    parts: list[_ReplyPart] = []
    no_room: list[str] = []
    for name in names:
        if name in places:
            first, *extra = places[name]()
            parts.append(_ReplyPart(f"=== {name}\n{first.text}", False))
            parts.extend(extra)
        elif has_room:
            text = answer(tools.report, tools.repo, tool, {**args, "symbol": name}, len(names))
            parts.append(_ReplyPart(f"=== {name}\n{text}", names=[name]))
        else:
            no_room.append(name)
    if no_room:
        parts.append(_ReplyPart(f"{_WIDE_USED}\nNot shown: {', '.join(no_room)}.", False))
    if later:
        parts.append(_ReplyPart(_not_answered(later), False))
    return parts, no_room, later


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


def asked_as(call: Mapping[str, Any]) -> str:
    """A call as the agent wrote it: ``impact(symbol="total")``."""
    return f"{call['tool']}({', '.join(f'{name}={json.dumps(value, ensure_ascii=False)}' for name, value in call['args'].items())})"


def shortly(text: str) -> str:
    return text if len(text) <= 150 else f"{text[:150]}..)"


def unheard(calls: Collection[dict[str, Any]]) -> list[dict[str, Any]]:
    """Those of the *calls* of one agent whose answer it never got. Who asked twice and heard it once has it."""
    heard = {asked_as(call) for call in calls if call["in_time"]}
    return [call for call in calls if call.get("late") and asked_as(call) not in heard]


class _Reply(NamedTuple):
    """An answer as it was worked out: nothing of it is booked before it goes out."""

    parts: list[_ReplyPart]
    gone: str = ""  # what there was no more of
    not_shown: Collection[str] = ()


class _Went(NamedTuple):
    """What went out of an answer."""

    text: str
    gone: str = ""  # ROOM where there was none for a part of it
    not_shown: Collection[str] = ()


@dataclass(eq=False)
class _Question:
    """One question of an agent, until it has heard the answer."""

    tool: str
    args: dict[str, Any]
    reply: Future[_Reply]
    noted: list[dict[str, Any]] = field(default_factory=list)  # what the review keeps of it: one for each time that it was asked

    def as_noted(self, went: _Went, chars: int) -> dict[str, Any]:
        reply = self.reply.result()
        gone = reply.gone or went.gone
        said = {"chars": chars, "first": went.text.split("\n", 1)[0][:200], "in_time": not gone} | ({"used_up": gone} if gone else {})
        not_shown = [*went.not_shown, *reply.not_shown]
        return said | ({"not_shown": not_shown} if not_shown else {})

    def note(self, said: dict[str, Any]) -> None:
        """Its length counts once, however often it was asked."""
        for n, call in enumerate(self.noted):
            for key in ("late", "used_up", "not_shown"):
                call.pop(key, None)
            call.update(said | ({"chars": 0} if n else {}))


#: What the review keeps of a call whose answer nobody has heard.
LATE_CALL = {"chars": 0, "first": LATE, "in_time": False, "late": True}


def serve_one(tools: GraphTools, rfile: Any, wfile: Any) -> None:
    """Read one forwarded call (a JSON line) from *rfile*, write its answer (a JSON line) to *wfile*, and keep the
    sites it showed under the call's draw. What nobody takes is not given: it comes with the next answer."""
    request = json.loads(rfile.readline())
    draw, args = int(request.get("draw") or 0), request.get("args") or {}
    # an issue that is handed in asks nothing: alone it is no round of questions
    with nullcontext() if request["tool"] == FOUND else tools.a_call(draw):
        text, take_back = _served(tools, draw, request["tool"], args)
        text = "\n\n".join(filter(None, (text, tools.board.new(tools._place))))
    try:
        wfile.write((json.dumps({"text": text}) + "\n").encode())
    except OSError:  # the agent has ended, or its relay has given up
        take_back()


def _worked_out(tools: GraphTools, draw: int, tool: str, args: dict[str, Any]) -> _Reply:
    places = _requested_places(tools.report, tool, args) if tool in ("context", "callers") else {}
    if gone := tools.used_up(draw, wide=not places):
        return _Reply([], gone)
    if not places:
        symbol = args.get("symbol")
        names = _names(symbol)[0] if isinstance(symbol, list) and all(isinstance(one, str) for one in symbol) else ()
        return _Reply([_ReplyPart(answer(tools.report, tools.repo, tool, args, altered=tools.altered), names=names)])
    wide_gone = tools.used_up(draw)
    parts, no_room, later = _with_places(tools, tool, args, places, not wide_gone)
    return _Reply(parts, wide_gone if no_room else "", [*no_room, *later])


def _served(tools: GraphTools, draw: int, tool: str, args: dict[str, Any]) -> tuple[str, Callable[[], None]]:
    """What the agent hears to one call, and how to take it back. Each is worked out on a thread of its own, which ends with the review: what is not ready in
    time comes with the next answer."""
    begun, asked = time.monotonic(), {"tool": tool, "args": args}
    if tool == FOUND:
        text = tools.hand_in(draw, args)
        tools.keep(draw, begun, asked | {"chars": len(text), "first": text, "in_time": False})
        text, _went, take_back = _goes_out(tools, draw, text)
        return text, take_back
    before = tools.asked_before(draw, tool, args)
    one = before or _Question(tool, args, on_its_own(partial(copy_context().run, partial(_worked_out, tools, draw, tool, args))))
    if one.reply not in wait([one.reply], begun + ANSWER_WITHIN - time.monotonic()).done:
        text, _went, take_back = _goes_out(tools, draw, LATE)
        one.noted.append(tools.keep(draw, begun, asked | LATE_CALL))
        tools.wait_for(draw, one)
        return text, take_back
    refused = _WIDE_USED if (one.reply.result().gone or tools.used_up(draw)) in ("", ROOM) else tools.no_more
    text, went, take_back = _goes_out(tools, draw, refused, None if before else one, [one] if before else [])
    of_others = sum(len(each.text) for other, each in went.items() if before or other is not one)
    heard = went.get(one, _Went("", ROOM))._replace(text=text)
    one.noted.append(tools.keep(draw, begun, asked | one.as_noted(heard, len(text) - of_others)))
    return text, take_back


def _goes_out(
    tools: GraphTools, draw: int, said: str, own: _Question | None = None, again: Sequence[_Question] = ()
) -> tuple[str, dict[_Question, _Went], Callable[[], None]]:
    """The answer to its *own* question, or to one that it asks *again*, else *said*; behind it what the agent has asked for before and what is ready by now. What
    went out of each is booked here, and how to take it back comes with it."""
    late = [*again, *tools.ready(draw)]
    text, went, paid = tools.gave(draw, own, late)
    for one in late:
        if one not in went:
            tools.wait_for(draw, one)
    if own in went or any(one in went for one in again):
        said = ""
        if (left := tools.left(draw)) is not None and left < SOON_OVER:
            text += f"\n\n[About {max(left, 0):.0f} seconds are left for questions. Ask for the last that you need in one call, then {tools.first}write your answer.]"
    text, shown = "\n\n".join(filter(None, (said, text))), tools.saw(draw, sites(text))
    for one, each in went.items():
        one.note(one.as_noted(each, len(each.text)))

    def take_back() -> None:
        tools.take_back(draw, paid, shown)
        for one in went:
            one.note(LATE_CALL)
            tools.wait_for(draw, one)

    return text, went, take_back


@dataclass
class Clock:
    """How long the calls of one draw get an answer, from the first one on; and, where it is given, with how much text. Each turn sends all that was read
    before once more, so that counts in it."""

    seconds: float = ASKING_SECONDS
    tokens: int | None = None  # the question and all answers; when they are used up one more turn is answered
    question: int = 0  # of these the question's
    again: float = 0.0  # what a token costs that is sent once more, where a new one costs 1: each turn takes so much of all before it


class Scripts:
    """The scripts of the model in one run of codex, as codex writes them down while it works (``codex exec --json``). A script asks its questions one after the other or at
    once, and what comes after its end is asked by the next one, however soon: a quick model answers in less than :data:`A_TURN`. codex 0.147 writes down none."""

    def __init__(self, events: Path) -> None:
        self._events, self._read, self._begun, self.ended = events, 0, 0, 0

    def running(self) -> bool:
        """Whether one is at work now, by all that is written down by now; *ended* says then how many are through."""
        with suppress(OSError, ValueError), self._events.open("rb") as said:
            said.seek(self._read)
            lines = said.read()
            whole = lines[: lines.rfind(b"\n") + 1]  # the last line can be half written
            self._read += len(whole)
            for line in whole.splitlines():
                if b'"tool_call"' in line and ((event := json.loads(line)).get("item") or {}).get("type") == "tool_call":
                    self._begun += event["type"] == "item.started"
                    self.ended += event["type"] == "item.completed"
        return self._begun > self.ended


class _Server(socketserver.ThreadingUnixStreamServer):
    request_queue_size = 128  # calls that come at one moment: a relay makes up to 40, and beyond 5 the system refused them


@dataclass
class _Paid:
    """What one answer took of what an agent may read, in tokens, and whether its last round follows from that."""

    wide: int = 0
    exact: int = 0
    ends: bool = False


class Board:
    """What agents that work side by side on one change have handed in: each sees what the others found."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._issues: list[tuple[int, dict[str, Any]]] = []
        self._seen: list[int] = []  # of each agent: how many of them it was shown

    def join(self) -> int:
        with self._lock:
            self._seen.append(0)
            return len(self._seen) - 1

    def add(self, who: int, issue: dict[str, Any]) -> None:
        with self._lock:
            self._issues.append((who, issue))

    def new(self, who: int) -> str:
        """What the others handed in since *who* was told last; "" where that is nothing."""
        with self._lock:
            since, self._seen[who] = self._issues[self._seen[who] :], len(self._issues)
        rows = [
            f"- {one.get('path')}:{one.get('line')} {' '.join(str(one.get('what') or '').split())[:300]}" for by, one in since if by != who
        ]
        return "\n".join(("The other has handed in by now:", *rows)) if rows else ""


class GraphTools:
    """The answering half: a unix-socket server on a thread of the review process, for the relays codex starts.

    ``with GraphTools(report, repo) as tools:`` then, per codex run, ``draw = tools.next_draw()``,
    ``tools.overrides(draw)`` for its ``-c`` arguments and, after it, ``tools.record(draw, ...)``."""

    def __init__(
        self,
        report: Report,
        repo: Path,
        offered: Collection[str] = TOOLS,
        clock: Clock | None = None,
        altered: Callable[[], str] | None = None,
        board: Board | None = None,
    ):
        """*offered*: the tools that the model sees. *clock*: how long they answer; it can be set while they do. *altered*: what the change alters in the graph.
        *board*: what it shares with others that work on the same change."""
        self.board = board or Board()
        self._place = self.board.join()
        self.altered = altered
        self.clock = clock or Clock()
        self.report, self.repo, self.offered = (
            report,
            Path(repo),
            [tool for tool in (*TOOLS, CHANGES, FILES, FOUND) if tool in offered],
        )
        self.folder: Path | None = None
        self._server: socketserver.ThreadingUnixStreamServer | None = None
        self._lock = threading.Lock()
        self._draws = 0
        self._sites: dict[int, set[str]] = {}
        self._since: dict[int, float] = {}  # draw -> when it asked first
        self._open: Counter[int] = Counter()  # draw -> its calls that wait for their answer
        self._counted: set[int] = set()  # draws whose turn has asked something by now
        self._quiet: dict[int, float] = {}  # draw -> when it got the last one
        self._scripts: dict[int, Scripts] = {}  # draw -> what codex writes down of it
        self._through: Counter[int] = Counter()  # draw -> how many scripts had ended when its turn began
        self._turns: Counter[int] = Counter()
        self._given: Counter[int] = Counter()  # draw -> the tokens of its wide answers
        self._exact: Counter[int] = Counter()  # draw -> those of the lines that it asked for by their numbers
        self._resent: dict[int, float] = defaultdict(float)  # draw -> what its turns took by sending these once more
        self._ends: dict[int, int] = {}  # draw -> its last turn, once all that it may read is used up
        self._again: dict[int, float] = {}  # draw -> what its turns took by sending all once more, in tokens
        self.records: list[dict[str, Any]] = []
        self.asked: dict[int, list[dict[str, Any]]] = {}  # draw -> its calls, in order
        self._late: defaultdict[int, list[_Question]] = defaultdict(list)  # draw -> what it asked and has heard no answer to
        self.issues: dict[int, list[dict[str, Any]]] = {}  # draw -> what it handed in
        self.answers: dict[int, list[str]] = {}  # draw -> what it was told
        self.first = f"{HAND_IN_FIRST}, and " if FILES in offered else ""
        self.no_more = f"{NO_MORE} found(..) alone is still taken: {self.first}write your answer." if self.first else NO_MORE
        self.on_call: Callable[[], None] = lambda: None  # hears of each call that was answered

    @property
    def socket(self) -> Path:
        assert self.folder is not None
        return self.folder / "s"

    @property
    def log(self) -> Path:
        assert self.folder is not None
        return self.folder / "calls.log"

    @property
    def events(self) -> Path:
        """Where codex writes down what it does, for a run of which nobody keeps that."""
        assert self.folder is not None
        return self.folder / "events.jsonl"

    def __enter__(self) -> GraphTools:
        # CODE_INTEL_GRAPH_TOOLS_DIR: where the private folder goes, for a jail that must expose it to codex's relay
        chosen = os.environ.get(DIR_ENV) or None
        self.folder = Path(tempfile.mkdtemp(prefix="ci-gt-", dir=chosen))
        if len(os.fsencode(self.socket)) > MAX_SOCKET_PATH:  # a letter can take several bytes
            shutil.rmtree(self.folder)
            self.folder = None
            if chosen:  # never move out of the folder a jail exposes: the relay could not reach the socket
                raise ValueError(
                    f"{DIR_ENV}={chosen} is too long for the graph tools' socket path (at most {MAX_SOCKET_PATH} "
                    "bytes in all): give a shorter folder"
                )
            self.folder = Path(tempfile.mkdtemp(prefix="ci-gt-", dir="/tmp"))  # the system's own temp folder was too long
        tools, children = self, current.get()

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                if children is None:
                    serve_one(tools, self.rfile, self.wfile)
                else:
                    children.call(serve_one, tools, self.rfile, self.wfile)

        try:
            self._server = _Server(str(self.socket), Handler)
        except OSError:
            self.__exit__()  # nobody else does it for what did not begin
            raise
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True, name="graph-tools").start()
        return self

    def __exit__(self, *_exc: object) -> None:
        with stop_waits():  # a second Ctrl-C, too: nobody else removes the folder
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

    def listen(self, draw: int, events: Path) -> None:
        """*events*: the file into which codex will write what it does in *draw*."""
        self._scripts[draw] = Scripts(events)

    def _begins(self, draw: int) -> bool:
        """Whether the call that comes now belongs to another turn of the model than the last one."""
        if (scripts := self._scripts.get(draw)) is not None:
            is_running, was, self._through[draw] = scripts.running(), self._through[draw], scripts.ended
            if scripts.ended > was or is_running:
                return scripts.ended > was
        return not self._open[draw] and time.monotonic() - self._quiet.get(draw, -A_TURN) >= A_TURN

    @contextmanager
    def a_call(self, draw: int) -> Iterator[None]:
        """While a call of *draw* is answered. It belongs to the same turn as the last one, or begins the next."""
        with self._lock:
            if self._begins(draw):
                self._counted.discard(draw)
            if draw not in self._counted:
                self._counted.add(draw)
                self._turns[draw] += 1
                self._again[draw] = self._again.get(draw, 0.0) + self.clock.again * (self.clock.question + self._given[draw])
                self._resent[draw] += self.clock.again * self._exact[draw]
            self._open[draw] += 1
        try:
            yield
        finally:
            with self._lock:
                self._open[draw], self._quiet[draw] = self._open[draw] - 1, time.monotonic()

    def _room(self, draw: int, tokens: int) -> int:
        """Of *tokens*, how many the next wide answers may have."""
        return int(tokens - self.clock.question - self._given[draw] - self._again.get(draw, 0.0))

    def _left(self, draw: int, tokens: int) -> int:
        """Of *tokens*, how many are left when the lines that were asked for by their numbers count as well."""
        return max(int(self._room(draw, tokens) - self._exact[draw] - self._resent[draw]), 0)

    def used_up(self, draw: int, *, wide: bool = True) -> str:
        """What there is no more of for this call of *draw*, "" where it still gets an answer."""
        with self._lock:
            now, most = time.monotonic(), self.clock
            if now - self._since.setdefault(draw, now) > most.seconds:
                return f"its {most.seconds:.0f} seconds"
            if self._turns[draw] > self._ends.get(draw, self._turns[draw]):
                return COST
            return ROOM if wide and most.tokens is not None and self._room(draw, most.tokens) <= 0 else ""

    def left(self, draw: int) -> float | None:
        """The seconds in which calls of *draw* still get an answer; None before the first one."""
        with self._lock:
            since = self._since.get(draw)
            return None if since is None else self.clock.seconds - (time.monotonic() - since)

    def hand_in(self, draw: int, issue: dict[str, Any]) -> str:
        with self._lock:
            self.issues.setdefault(draw, []).append(issue)
            self.board.add(self._place, issue)
            return f"Noted, {len(self.issues[draw])} in all."

    def wait_for(self, draw: int, one: _Question) -> None:
        """Its answer goes out with a later one, and once: the same question can have been asked twice at one moment."""
        with self._lock:
            same = next((other for other in self._late[draw] if (other.tool, other.args) == (one.tool, one.args)), None)
            if same is None:
                self._late[draw].append(one)
            else:
                same.noted += one.noted

    def asked_before(self, draw: int, tool: str, args: dict[str, Any]) -> _Question | None:
        """The same question of *draw*, where it has heard no answer to it yet: it is not worked out twice."""
        with self._lock:
            before = next((one for one in self._late[draw] if (one.tool, one.args) == (tool, args)), None)
            if before is not None:
                self._late[draw].remove(before)
            return before

    def ready(self, draw: int) -> list[_Question]:
        """What *draw* has asked for before, and can hear now: each was let in when it was asked."""
        with self._lock:
            ready = [one for one in self._late[draw] if one.reply.done() and one.reply.exception() is None and one.reply.result().parts]
            self._late[draw] = [one for one in self._late[draw] if one not in ready]
            return ready

    def gave(self, draw: int, own: _Question | None, late: list[_Question]) -> tuple[str, dict[_Question, _Went], _Paid]:
        """The answer to its *own* question with the *late* ones behind it, what went out of each, and what all of it took. Explicit file ranges go out in full, and a
        wide answer as far as there is room, what was asked for first before the others; a late one of which nothing has room waits on. All of it was paid for: when what
        the draw may read is used up, one more turn gets answers like the others, and nothing that names its lines was refused by then."""
        with self._lock:
            most, said, paid, went = self.clock, "", _Paid(), dict[_Question, _Went]()
            asked = [*late, own] if own is not None else late
            parts = [(one, part) for one in asked for part in one.reply.result().parts]
            body = [part.text for _one, part in parts]
            if most.tokens is not None:
                # it can be gone since this one was let in: others of the same turn were answered first
                share = max(self._room(draw, most.tokens), 0)
                wide = sum(part.wide for _one, part in parts)
                for n, (_one, part) in enumerate(parts):
                    if part.wide:
                        text = _within(part.text, share // wide)
                        if part.omitted and text == _CUT:
                            body[n] = part.omitted
                            wide -= 1
                            continue
                        share, wide = share - estimate_tokens(text), wide - 1
                        body[n] = text
            for one in asked:
                of_it = [(part, text) for (each, part), text in zip(parts, body, strict=True) if each is one]
                if any(text != _CUT for _part, text in of_it) or (of_it and one is own):
                    cut = [(part, text) for part, text in of_it if text != part.text]
                    not_shown = [name for part, text in cut for name in part.names if text.partition(f"=== {name}\n")[2] in ("", _CUT)]
                    gone = ROOM if not_shown or any(text == _CUT for _part, text in of_it) else ""
                    went[one] = _Went("\n\n".join(text for _part, text in of_it if text), gone, not_shown)
                    paid.wide += sum(estimate_tokens(text) for part, text in of_it if part.wide and text != part.omitted)
                    paid.exact += sum(estimate_tokens(text) for part, text in of_it if not part.wide)
            if not went:
                return "", went, paid
            texts = [went[own].text] if own in went else []
            for one in late:
                if one in went:
                    name = f"=== {shortly(asked_as(vars(one)))}, which you asked for before"
                    texts.append(f"{name}\n{went[one].text}")
                    paid.wide += estimate_tokens(name)
            self._given[draw] += paid.wide
            self._exact[draw] += paid.exact
            if most.tokens is not None:
                if (room := self._left(draw, most.tokens)) < _TOO_LITTLE and draw not in self._ends:
                    self._ends[draw], paid.ends = self._turns[draw] + 1, True
                more = self._ends[draw] - self._turns[draw] if draw in self._ends else None
                is_last = more is not None and more <= 0
                said = f"This was the last round: {self.first}write your answer now." if is_last else f"Tokens of answers left: {room:,}."
                if more == 1:  # said before it, for afterwards nothing can be asked any more
                    said += (
                        f" The next round of questions is the last one: ask all that is still open, and then {self.first}write your answer."
                    )
            text = "\n\n".join(filter(None, texts))
            self.answers.setdefault(draw, []).append(text)
            return f"{text}\n\n[{said}]" if said else text, went, paid

    def take_back(self, draw: int, paid: _Paid, shown: set[str]) -> None:
        """Nobody has heard an answer: what was *paid* for it and the places that it alone has *shown*."""
        with self._lock:
            self._given[draw] -= paid.wide
            self._exact[draw] -= paid.exact
            self._sites[draw] -= shown
            if paid.ends:
                self._ends.pop(draw, None)

    def saw(self, draw: int, found: set[str]) -> set[str]:
        """Those of them that no answer has shown before."""
        with self._lock:
            seen = self._sites.setdefault(draw, set())
            new = found - seen
            seen |= found
            return new

    def keep(self, draw: int, begun: float, said: dict[str, Any]) -> dict[str, Any]:
        """Note one call: when it came, in seconds from the first one of its draw, how long its answer took, and what was asked."""
        with self._lock:
            since = begun - self._since.get(draw, begun)
            call = {"at": round(since, 2), "took": round(time.monotonic() - begun, 3), **said}
            self.asked.setdefault(draw, []).append(call)
        if not call.get("late"):
            self.on_call()
        return call

    def overrides(self, draw: int) -> list[str]:
        """The ``codex exec -c`` values that give one run the relay as its only MCP server, with the allowed tools."""
        # -P: modules come from the installation, never from the folder it starts in, which may be the one under review
        args = ["-P", "-m", __name__, "relay", "--socket", str(self.socket), "--log", str(self.log), "--draw", str(draw)]
        args += ["--one"] if FILES in self.offered else []
        package_root = str(Path(__file__).resolve().parents[2])  # so the relay imports this code-intel
        key = f"mcp_servers.{SERVER}"
        return [
            f"{key}.command={json.dumps(sys.executable)}",
            f"{key}.args={json.dumps(args)}",
            f"{key}.env={{PYTHONPATH={json.dumps(package_root)}}}",
            f"{key}.enabled_tools={json.dumps(self.offered)}",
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
            s.settimeout(ANSWER_WITHIN + RELAY_WAITS_MORE)
            s.connect(sock)
            s.sendall((json.dumps({"tool": tool, "args": args, "draw": draw}) + "\n").encode())
            return json.loads(s.makefile().readline())["text"]
    except TimeoutError:
        return LATE
    except (OSError, ValueError, KeyError) as exc:
        return f"The graph is not reachable ({type(exc).__name__}: {exc}); read the files instead."


#: What the server says of itself to the agent of :mod:`code_intel.review.one_reader`, whose question says how to look.
FOR_ONE = """code-intel's graph of the project as it is with the change, read only: who calls what across the whole repository, and any line of any file."""


def relay(sock: str, log: str, draw: int, *, one: bool = False) -> Any:
    """The stdio MCP server codex starts: the allowed tools, each forwarded to the review's socket and logged."""
    from anyio import to_thread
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

    mcp = FastMCP("code-intel review graph", instructions=FOR_ONE if one else INSTRUCTIONS)

    def offered(**how: Any) -> Callable[[Callable[..., str]], Callable[..., str]]:
        """A tool whose calls wait on threads of their own. On the server's own thread one held up all that were asked beside it, also past the time that codex gives a
        call; and one that it had given up ended the server: every later call of the run heard "Transport closed"."""

        def add(answers: Callable[..., str]) -> Callable[..., str]:
            @wraps(answers)
            async def waits(*args: Any, **more: Any) -> str:
                return await to_thread.run_sync(partial(answers, *args, **more), abandon_on_cancel=True)

            mcp.tool(annotations=read_only, **how)(waits)
            return answers

        return add

    @offered(description=DESCRIPTIONS["review_context"])
    def review_context(tokens: int = 12000, flag: str | None = None, page: int = 1) -> str:
        return forward("review_context", tokens=tokens, flag=flag, page=page)

    @offered(description=DESCRIPTIONS["context"])
    def context(symbol: str | list[str], include: list[str] | None = None) -> str:
        return forward("context", symbol=symbol, include=include)

    @offered(description=DESCRIPTIONS["callers"])
    def callers(symbol: str | list[str]) -> str:
        return forward("callers", symbol=symbol)

    @offered(description=DESCRIPTIONS["search"])
    def search(pattern: str, path: str = "") -> str:
        return forward("search", pattern=pattern, path=path)

    @offered(description=DESCRIPTIONS[CHANGES])
    def changes() -> str:
        return forward(CHANGES)

    @offered(name=FILES, description=DESCRIPTIONS[FILES])
    def files_of(path: str = "") -> str:
        return forward(FILES, path=path)

    @offered(description=DESCRIPTIONS["impact"])
    def impact(symbol: str, max_depth: int = 3, direction: str = "callers") -> str:
        return forward("impact", symbol=symbol, max_depth=max_depth, direction=direction)

    @offered(description=DESCRIPTIONS["coupling"])
    def coupling(file_path: str) -> str:
        return forward("coupling", file_path=file_path)

    @offered(description=DESCRIPTIONS["why"])
    def why(symbol: str, max_commits: int = 8) -> str:
        return forward("why", symbol=symbol, max_commits=max_commits)

    by_itself = "it is the only way to hand one in: your answer names none."

    @offered(name=FOUND, description=DESCRIPTIONS[FOUND].replace(_THE_REST, by_itself) if one else DESCRIPTIONS[FOUND])
    def hand_in(  # as loosely as an answer is read: an issue that is refused here is lost when the run is ended
        path: str,
        line: int | str,
        what: str,
        severity: str = "",
        confidence: float | str | None = None,
        chain: str = "",
        comes_from: str = "",
        evidence: list[str] | str | None = None,
        fix: str = "",
        worst: str = "",
        new: bool = True,
        who: list[str] | str | None = None,
        meant: list[str] | str | None = None,
    ) -> str:
        said = {
            "path": path,
            "line": line,
            "what": what,
            "worst": worst,
            "who": who,
            "severity": severity,
            "confidence": confidence,
            "chain": chain,
            "new": new,
        } | ({"meant": " ".join(meant) if isinstance(meant, list) else meant} if meant else {})
        proof = [evidence] if isinstance(evidence, str) else evidence or []
        return forward(FOUND, **said, **{"from": comes_from, "evidence": proof, "fix": fix})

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
    r.add_argument("--one", action="store_true", help="for the agent of one_reader, whose question says how to look")
    args = ap.parse_args(argv)
    relay(args.socket, args.log, args.draw, one=args.one).run(transport="stdio")


if __name__ == "__main__":
    main()
