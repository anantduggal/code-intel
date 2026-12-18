"""What a reviewer with tools put in front of itself, read from its own saved tool events: the manifest that
``python -m eval.review.miss_stage --manifest`` reads. Without it, a file the model read on its own, or a place a
tool's reply named, counts as never shown, and the stage tool's CONTEXT is overstated for every reviewer with tools.

Each span in ``shown`` is a run of lines with what showed it (``by``):

- ``mcp_reply``: a code-intel MCP reply names the place (:func:`eval.review.mcp_places.reply_places`, or a
  ``(path:line)`` site in it);
- ``review_context``: review_context's answer names it as a ``(path:line)`` or ``(path:first-last)`` site, injected in
  the prompt (``--injected``) or returned by the tool;
- ``file_read``: the model printed those lines itself. The range follows the whole pipe, since only the last stage
  reaches the screen: ``nl -ba f | sed -n '30,80p'`` shows lines 30-80, not the file. Sources are ``cat``, ``nl``,
  ``sed -n``, ``head``, ``tail -n +K`` and ``git blame``; ``sed -n``, ``head``, ``tail -n +K``, ``cat`` and ``nl``
  narrow a stream; the numbered lines a ``grep -n``/``rg -n`` printed; the hunks of a diff a command printed
  (``git diff``, ``git show``, both sides).

``partial`` is true when the record cannot rule a line out, with each reason counted in ``reasons``:

- ``cut``: a reply or command output was saved cut at :data:`CUT` characters, where its places come from its text;
- ``unplaced``: a command printed code with nothing to place it: ``grep`` without ``-n``, ``tail`` of the last lines,
  ``git show <rev>:<path>``, a stage that reshapes a file's lines (``awk``, ``cut``, ...), or a script run on a named
  file;
- ``relative_path``: a read named a path relative to a working directory the record does not say: after a ``cd`` to
  home, ``-``, a variable, or above where the command started (``cd`` to a named folder is followed, as is a
  ``cwd`` the event saved);
- ``no_events``: the draw saved no tool events, or each only as its type (no command, no reply);
- ``events_bare``: some events were saved that way;
- ``reads_not_saved``: the draw's own file reads are counted, not saved (a Claude draw's).

Model-free, stdlib only. Only spans are written, never code.

usage: python -m eval.review.shown_events DRAW.json [--injected REVIEW_CONTEXT.txt] [--root PREFIX] --out manifest.json
       python -m eval.review.shown_events --batch draws.jsonl   # one {"draw", "out", "injected"?, "root"?} per line
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import shlex
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eval.review.draw_valid import Call
from eval.review.mcp_places import ALIASES, reply_places

J = dict[str, Any]
FORMAT = "code-intel.shown-events/1"
#: A saved reply this long was cut there: what followed is not in the record.
CUT = 2000
#: The last line of a read that runs to the end of its file.
TO_END = 10**9
#: The tools of code-intel's MCP server and of the review's graph tools (a Codex ``tool_call`` of one of these is one).
CODE_INTEL_TOOLS = frozenset(
    {"search", "query", "callers", "context", "impact", "review_context", "detect_changes", "diff_impact", "coupling", "why", "cypher"}
)
SHELLS = frozenset({"bash", "sh", "zsh"})
#: Print a file's lines as they are.
_WHOLE = frozenset({"cat", "nl", "bat", "less", "more"})
#: Show no code of the lines they read.
_QUIET = frozenset({"wc", "true", "echo", "printf", "test", "["})
#: Run a script: code they print cannot be placed.
_SCRIPTS = frozenset({"python", "python3", "awk", "gawk", "perl", "ruby", "node", "jq"})
_SITE = re.compile(r"\(([^()\s]+):(\d+)(?:-(\d+))?\)")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_NUMBERED = re.compile(r"^(?:(?P<path>[^:\s]+)[:-])?(?P<line>\d+)[:-]")
_NL = re.compile(r"^\s*(\d+)\t")
_SED = re.compile(r"^\s*(\d+)(?:\s*,\s*(\d+|\$))?\s*p\s*$")
_SOURCE = re.compile(r"[\w./-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|kt|rb|c|h|cc|cpp|hpp|cs|php|swift|scala|toml|cfg|ini|ya?ml|json)\b")
_REDIRECT = re.compile(r"^[<>&]+$|^&>")


# -- the draw's events -----------------------------------------------------------------------------------------------


def _args(raw: Any) -> J:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def script_of(command: Any) -> str:
    """The shell script a saved command ran: the ``-c`` script of ``bash -lc '<script>'`` (as a string or an argv
    list), else the command itself."""
    if isinstance(command, list):
        argv = [str(a) for a in command]
    else:
        try:
            argv = shlex.split(str(command or ""))
        except ValueError:
            return str(command or "")
    if len(argv) >= 3 and argv[0].rsplit("/", 1)[-1] in SHELLS and argv[1] in ("-c", "-lc", "-ic"):
        return argv[2]
    return shlex.join(argv) if isinstance(command, list) else str(command or "")


def events_of(draw: J) -> tuple[list[Call], list[tuple[str, str, str]], str | None, bool]:
    """(code-intel MCP calls, (script, output, cwd) of each command, what of the events the record lacks, file reads
    saved) of one draw JSON: a Codex draw's ``tool_events`` (``cwd`` when an event saved one), or a Claude draw's
    ``mcp_items`` with replies (its other tools are counted, not saved).

    An event saved without its content (a bare type string, a command with no ``command``, a call with no ``reply``)
    showed the model something the record does not hold: ``no_events`` when every event is so, ``events_bare`` when
    some are. Either way an unshown line is not proved unshown."""
    events = draw.get("tool_events")
    if isinstance(events, list):
        found: list[Call] = []
        commands: list[tuple[str, str, str]] = []
        bare = 0
        for e in events:
            if not isinstance(e, dict):
                bare += 1
                continue
            kind, tool, reply = str(e.get("type") or ""), str(e.get("tool") or ""), str(e.get("reply") or "")
            if kind == "command_execution":
                if e.get("command") is None:
                    bare += 1
                    continue
                commands.append((script_of(e.get("command")), reply, str(e.get("cwd") or "")))
            elif kind == "mcp_tool_call" or (kind == "tool_call" and ALIASES.get(tool, tool) in CODE_INTEL_TOOLS):
                if "reply" not in e:
                    bare += 1
                    continue
                found.append(Call("mcp", tool, _args(e.get("arguments")), True, reply, "completed"))
        return found, commands, ("no_events" if bare == len(events) else "events_bare") if bare else None, True
    items = draw.get("mcp_items")
    if isinstance(items, list) and any(isinstance(i, dict) and "reply" in i for i in items):
        whole = [i for i in items if isinstance(i, dict) and "reply" in i]
        found = [
            Call("mcp", str(i.get("tool") or ""), _args(i.get("arguments")), not i.get("error"), str(i.get("reply") or ""), "completed")
            for i in whole
        ]
        return found, [], "events_bare" if len(whole) < len(items) else None, False
    return [], [], "no_events", False


# -- what a shell command put on the screen ----------------------------------------------------------------------------


@dataclass
class Shown:
    """What one command showed: head-side spans (path, first, last) and base-side ones, whether its output placed
    them (so a cut output hides some), and whether it printed code it gives no place for."""

    head: list[tuple[str, int, int]] = field(default_factory=list)
    base: list[tuple[str, int, int]] = field(default_factory=list)
    from_output: bool = False
    unplaced: bool = False
    relative: bool = False  # a read relative to a working directory the record does not say


@dataclass
class _Stream:
    """The lines flowing through a pipe: lines first..last of one file."""

    path: str
    first: int = 1
    last: int = TO_END
    offset: int | None = None  # nl/cat -n numbered each line: file line = number + offset (None: no numbers)


def _words(script: str) -> list[str]:
    lexer = shlex.shlex(script.replace("\n", " ; "), posix=True, punctuation_chars=";&|<>()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return script.split()


def _pipelines(script: str) -> Iterator[tuple[list[list[str]], bool]]:
    """Each pipeline of *script* (split on ``;``, ``&&``, ``||``, newlines), as its stages' argv with redirections
    dropped (a file read on stdin kept as an argument), and whether its output went to a file, not the screen."""
    stages: list[list[str]] = [[]]
    to_file = False
    words = _words(script)
    i = 0
    while i < len(words):
        w = words[i]
        if w in (";", "&&", "||", "&", "(", ")", ";;"):
            if any(stages):
                yield [s for s in stages if s], to_file
            stages, to_file = [[]], False
        elif w in ("|", "|&"):
            stages.append([])
            to_file = False
        elif _REDIRECT.match(w):
            fd = stages[-1].pop() if stages[-1] and stages[-1][-1] in ("1", "2") and w.startswith(">") else ""
            if w == "<" and i + 1 < len(words):
                stages[-1].append(words[i + 1])
            elif w in (">", ">>", ">|", "&>", "&>>") and fd != "2":
                to_file = True  # stdout to a file: nothing of this stage reaches the screen
            i += 1  # the redirection's target
        else:
            stages[-1].append(w)
        i += 1
    if any(stages):
        yield [s for s in stages if s], to_file


def _count(args: Sequence[str], default: int = 10) -> tuple[int, bool]:
    """``head``/``tail``'s line count, and whether it is ``+K`` (from line K on)."""
    for n, a in enumerate(args):
        if a in ("-n", "--lines") and n + 1 < len(args):
            value = args[n + 1]
        elif a.startswith("--lines="):
            value = a.removeprefix("--lines=")
        elif a.startswith("-n") and len(a) > 2:
            value = a[2:]
        elif a[:1] in ("-", "+") and a[1:].isdigit():
            value = a
        else:
            continue
        if value.lstrip("-+").isdigit():
            return int(value.lstrip("-+")), value.startswith("+")
    return default, False


def _operands(args: Sequence[str], takes_value: frozenset[str]) -> list[str]:
    """The arguments that are not options, nor the value of an option in *takes_value*."""
    out: list[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
        elif a in takes_value:
            skip = True
        elif not a.startswith("-") or a == "-":
            out.append(a)
    return out


_HEAD_OPTS = frozenset({"-n", "--lines", "-c", "--bytes"})
_GREP_OPTS = frozenset({"-A", "-B", "-C", "-m", "-e", "-f", "-g", "-t", "-T", "--glob", "--type", "--type-not", "--max-count", "--context"})
_NO_CODE = frozenset({"-c", "-l", "-L", "--count", "--files-with-matches", "--files-without-match", "--files", "-q", "--quiet"})


def _sed_ranges(args: Sequence[str]) -> tuple[list[tuple[int, int]] | None, list[str]]:
    """``sed -n``'s printed line ranges (None if its script is not plain ``a,bp`` ranges) and its file arguments."""
    scripts: list[str] = []
    files: list[str] = []
    rest = list(args)
    while rest:
        a = rest.pop(0)
        if a in ("-e", "--expression") and rest:
            scripts.append(rest.pop(0))
        elif a.startswith("-"):
            continue
        elif not scripts:
            scripts.append(a)
        else:
            files.append(a)
    ranges: list[tuple[int, int]] = []
    for piece in (p for s in scripts for p in s.split(";") if p.strip()):
        m = _SED.match(piece)
        if not m:
            return None, files
        first = int(m[1])
        ranges.append((first, TO_END if m[2] == "$" else int(m[2] or first)))
    return (ranges or None), files


#: Stands for a working directory the record does not say: a path under it is placed nowhere.
_UNKNOWN_DIR = "\x00cwd"


def _join(cwd: str, path: str) -> str:
    path = path.strip().strip("'\"")
    if cwd.startswith(_UNKNOWN_DIR) and not path.startswith("/"):
        return f"{_UNKNOWN_DIR}/{path}"  # not normalised: ".." must not climb out of an unknown folder
    return posixpath.normpath(posixpath.join(cwd, path)) if cwd else posixpath.normpath(path)


def _cd(cwd: str, args: Sequence[str]) -> str:
    """The working directory after ``cd`` *args*: :data:`_UNKNOWN_DIR` for home, ``-``, a variable, or above where the
    command started (repo paths cannot reach it)."""
    target = args[0] if args else ""
    if not target or target.startswith(("~", "-")) or "$" in target or "`" in target:
        return _UNKNOWN_DIR
    if cwd.startswith(_UNKNOWN_DIR) and not target.startswith("/"):
        return _UNKNOWN_DIR
    new = _join(cwd, target)
    return _UNKNOWN_DIR if new == ".." or new.startswith("../") else ("" if new == "." else new)


def shown_by_command(script: str, output: str, cwd: str = "") -> Shown:
    """The lines one shell command put on the screen, from its script and its saved output (the last stage's). *cwd*:
    where it ran, if the event saved it (else the repo's folder)."""
    out = Shown()
    for stages, to_file in _pipelines(script):
        if stages[0][0] in ("cd", "pushd"):
            cwd = _cd(cwd, stages[0][1:])
            continue
        if not to_file:
            _Pipe(script, output, cwd, out).run(stages)
    for rows in (out.head, out.base):
        kept = [s for s in rows if not s[0].startswith(_UNKNOWN_DIR)]
        out.relative |= len(kept) < len(rows)
        rows[:] = kept
    return out


@dataclass
class _Pipe:
    script: str
    output: str
    cwd: str
    out: Shown

    def run(self, stages: list[list[str]]) -> None:
        last = len(stages) - 1
        stream: _Stream | None = None
        if any(argv[0].rsplit("/", 1)[-1] == "xargs" for argv in stages):
            self.out.unplaced |= bool(self.output.strip())  # files named by the stream: not in the record
            return None
        for n, argv in enumerate(stages):
            prog, args = argv[0].rsplit("/", 1)[-1], argv[1:]
            if prog == "git":
                return self.git(args)
            if prog in ("grep", "egrep", "rg"):
                return self.grep(args, None if n == 0 else stream, source=n == 0)
            if n == 0:
                stream = self.source(prog, args, piped=last > 0)
            elif stream is not None:
                stream = self.narrow(prog, args, stream)
            if stream is None:
                return None
        if stream is not None:
            self.out.head.append((stream.path, stream.first, stream.last))
        return None

    def source(self, prog: str, args: list[str], *, piped: bool) -> _Stream | None:
        """The first stage of a pipe: the lines of one file it reads (several files, unpiped, are spans of their own)."""
        files: list[str] = []
        ranges: list[tuple[int, int]] | None = [(1, TO_END)]
        if prog in _WHOLE:
            files = [a for a in _operands(args, frozenset({"-w", "-s", "-v", "-i"})) if a != "-"]
        elif prog == "sed" and "-n" in args:
            ranges, files = _sed_ranges(args)
        elif prog in ("head", "tail"):
            files = _operands(args, _HEAD_OPTS)
            count, plus = _count(args)
            if prog == "head":
                ranges = [(1, count)]
            elif plus:
                ranges = [(count, TO_END)]
            else:
                ranges = None  # the last lines of a file of unknown length
        elif prog in _SCRIPTS:  # a script that names a file and printed something: code, perhaps, with no place
            text = " ".join(args) + (self.script if "<<" in self.script else "")
            self.out.unplaced |= bool(self.output.strip()) and bool(_SOURCE.search(text))
            return None
        if not files:
            return None
        if ranges is None:
            self.out.unplaced |= bool(self.output.strip())
            return None
        if len(files) == 1 and len(ranges) == 1:
            numbered = prog == "nl" or (prog == "cat" and "-n" in args)
            return _Stream(_join(self.cwd, files[0]), *ranges[0], offset=0 if numbered else None)
        if piped:
            self.out.unplaced |= bool(self.output.strip())
        else:
            self.out.head.extend((_join(self.cwd, f), a, b) for f in files for a, b in ranges)
        return None

    def narrow(self, prog: str, args: list[str], s: _Stream) -> _Stream | None:
        """A later stage of a pipe: the lines of the stream it passes on (None: none placed)."""
        if prog in ("cat", "nl"):
            numbers = prog == "nl" or "-n" in args  # numbered from the stream's first line on
            return _Stream(s.path, s.first, s.last, s.first - 1 if numbers and s.offset is None else s.offset)
        if prog == "sed" and "-n" in args:
            ranges, files = _sed_ranges(args)
            if ranges is not None and not files and len(ranges) == 1:
                a, b = ranges[0]
                return _Stream(s.path, s.first + a - 1, s.last if b == TO_END else min(s.last, s.first + b - 1), s.offset)
        elif prog == "head":
            count, _ = _count(args)
            return _Stream(s.path, s.first, min(s.last, s.first + count - 1), s.offset)
        elif prog == "tail":
            count, plus = _count(args)
            if plus:
                return _Stream(s.path, s.first + count - 1, s.last, s.offset)
            if s.last < TO_END:
                return _Stream(s.path, max(s.first, s.last - count + 1), s.last, s.offset)
        elif prog in _QUIET:
            return None
        self.out.unplaced |= bool(self.output.strip())  # a stage that reshapes the lines, or keeps lines it does not say
        return None

    def grep(self, args: list[str], stream: _Stream | None, *, source: bool) -> None:
        """The lines a grep printed, placed by the numbers it (or an ``nl`` before it) put in front of each line. With
        ``-n``, a row with no number is another command's output (the saved output is the whole script's)."""
        rows = [r for r in self.output.splitlines() if r.strip() and r != "--"]
        if not rows or any(a in _NO_CODE for a in args):
            return
        flagged = any(a in ("-n", "--line-number") or (a[:1] == "-" and a[1:2] != "-" and "n" in a[1:]) for a in args)
        if source:
            operands = _operands(args, _GREP_OPTS)
            files = operands if "-e" in args or "-f" in args else operands[1:]
            single = files[0] if len(files) == 1 else ""
            found = [m for r in rows if (m := _NUMBERED.match(r))]
            # numbered by -n, or every row is "path:line:" as a grep with line numbers on by default prints
            if not flagged and not (len(found) == len(rows) and all(m["path"] for m in found)):
                self.out.unplaced = True
                return
            self.out.from_output = True
            for m in found:
                path = m["path"] or single
                if path:
                    self.out.head.append((_join(self.cwd, path), int(m["line"]), int(m["line"])))
            self.out.unplaced |= any(not (m["path"] or single) for m in found)
            return
        if stream is None:
            return
        if stream.offset is None and not flagged:
            self.out.unplaced = True  # the matching lines, with no number to place them
            return
        self.out.from_output = True
        for r in rows:  # a row with no number is another command's output: the saved output is the whole script's
            if stream.offset is not None and (m := _NL.match(r)):
                k = int(m[1]) + stream.offset
                self.out.head.append((stream.path, k, k))
            elif flagged and (m := _NUMBERED.match(r)) and not m["path"]:
                k = stream.first + int(m["line"]) - 1
                self.out.head.append((stream.path, k, k))

    def git(self, args: list[str]) -> None:
        """``git diff``/``show``/``log -p`` print hunks (both sides); ``git blame`` a file; ``git grep -n`` placed
        lines; ``git show <rev>:<path>`` a whole file at some revision (not placed)."""
        operands = _operands(args, frozenset({"-C", "-c", "--git-dir", "--work-tree"}))
        if not operands:
            return
        sub = operands[0]
        rest = args[args.index(sub) + 1 :]
        if sub == "grep":
            return self.grep(rest, None, source=True)
        if sub == "blame":
            files = _operands(rest, frozenset({"-L"}))
            span = next((rest[i + 1] for i, a in enumerate(rest[:-1]) if a == "-L"), None)
            span = span or next((a[2:] for a in rest if a.startswith("-L") and len(a) > 2), "1,")
            m = re.fullmatch(r"(\d+),(\d*)", span)
            if not files or not m:
                self.out.unplaced |= bool(self.output.strip())
                return None
            self.out.head.append((_join(self.cwd, files[-1]), int(m[1]), int(m[2]) if m[2] else TO_END))
            return None
        if sub == "show" and any(":" in a for a in _operands(rest, frozenset())):
            self.out.unplaced |= bool(self.output.strip())
            return None
        if sub in ("diff", "show") or (sub == "log" and {"-p", "--patch"} & set(rest)):
            self.out.from_output = True
            _hunks(self.output, self.out)
        return None


def _hunks(diff: str, out: Shown) -> None:
    old = new = None
    for row in diff.splitlines():
        if row.startswith("--- "):
            old = None if row[4:] == "/dev/null" else row[4:].removeprefix("a/")
        elif row.startswith("+++ "):
            new = None if row[4:] == "/dev/null" else row[4:].removeprefix("b/")
        elif m := _HUNK.match(row):
            for path, side, start, count in ((old, out.base, m[1], m[2]), (new, out.head, m[3], m[4])):
                k = 1 if count is None else int(count)
                if path and k:
                    side.append((path, int(start), int(start) + k - 1))


# -- the manifest ------------------------------------------------------------------------------------------------------


def _clean(path: str, root: str) -> str:
    """*path* relative to the repo: quotes, a leading ``./`` and the *root* prefix of an absolute path dropped."""
    path = path.strip().strip("'\"")
    root = root.rstrip("/") + "/" if root else ""
    if root and path.startswith(root):
        path = path[len(root) :]
    while path.startswith("./"):
        path = path[2:]
    return "" if path in (".", "") else path


def _sites(text: str) -> Iterator[tuple[str, int, int]]:
    for m in _SITE.finditer(text):
        yield m[1], int(m[2]), int(m[3] or m[2])


def manifest(draw: J, injected: str = "", root: str = "") -> J:
    """The ``shown`` spans and ``partial`` flag of one draw, with the reasons counted and its commands tallied."""
    spans: set[tuple[str, str, int, int, str]] = set()
    reasons: Counter[str] = Counter()
    tally: Counter[str] = Counter()

    def add(path: str, side: str, first: int, last: int, by: str) -> None:
        path = _clean(path, root)
        if path:
            spans.add((path, side, first, max(first, last), by))

    if injected and draw.get("review_context_in_prompt", True):
        for path, a, b in _sites(injected):
            add(path, "head", a, b, "review_context")
    found, commands, missing, reads = events_of(draw)
    if missing:
        reasons[missing] += 1
    if missing != "no_events" and not reads:
        reasons["reads_not_saved"] += 1
    for call in found:
        if not call.ok:
            continue
        if len(call.text) >= CUT:
            reasons["cut"] += 1
        if ALIASES.get(call.tool, call.tool) == "review_context":
            for path, a, b in _sites(call.text):
                add(path, "head", a, b, "review_context")
            continue
        for p in reply_places(call):
            if p.line is not None:
                add(p.path, "head", p.line, p.end or p.line, "mcp_reply")
        for path, a, b in _sites(call.text):
            add(path, "head", a, b, "mcp_reply")
    for script, output, cwd in commands:
        s = shown_by_command(script, output, cwd)
        tally["placed" if s.head or s.base else "unplaced" if s.unplaced or s.relative else "other"] += 1
        if s.unplaced:
            reasons["unplaced"] += 1
        if s.relative:
            reasons["relative_path"] += 1
        if s.from_output and len(output) >= CUT:
            reasons["cut"] += 1
        for side, rows in (("head", s.head), ("base", s.base)):
            for path, a, b in rows:
                add(path, side, a, b, "file_read")
    return {
        "format": FORMAT,
        "shown": [{"path": p, "side": side, "start": a, "end": b, "by": by} for p, side, a, b, by in sorted(spans)],
        "partial": bool(reasons),
        "reasons": dict(sorted(reasons.items())),
        "calls": len(found),
        "commands": dict(sorted(tally.items())),
    }


# -- command line ------------------------------------------------------------------------------------------------------


def _one(draw: str, out: str, injected: str | None, root: str) -> J:
    m = manifest(json.loads(Path(draw).read_text()), Path(injected).read_text() if injected else "", root)
    _write(Path(out), json.dumps(m, indent=1) + "\n")
    return m


def summary(manifests: Iterable[J]) -> J:
    """Counts only: draws, partial draws by reason, spans by what showed them, commands by kind."""
    ms = list(manifests)
    by: Counter[str] = Counter(s["by"] for m in ms for s in m["shown"])
    reasons: Counter[str] = Counter(r for m in ms for r in m["reasons"])
    commands: Counter[str] = Counter()
    for m in ms:
        commands.update(m["commands"])
    return {
        "draws": len(ms),
        "partial": sum(m["partial"] for m in ms),
        "partial_by_reason": dict(sorted(reasons.items())),
        "spans_by": dict(sorted(by.items())),
        "commands": dict(sorted(commands.items())),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="What a reviewer with tools showed itself: miss_stage's --manifest, model-free.")
    ap.add_argument("draw", nargs="?", help="one draw's JSON (tool_events, or mcp_items)")
    ap.add_argument("--injected", help="the review_context text injected into this draw's prompt, if any")
    ap.add_argument("--root", default="", help="a path prefix to strip (the repo's folder in absolute paths)")
    ap.add_argument("--out", help="where the manifest goes")
    ap.add_argument("--batch", help='JSON lines, one draw each: {"draw", "out", "injected"?, "root"?}')
    a = ap.parse_args(argv)
    if a.batch:
        jobs = [json.loads(line) for line in Path(a.batch).read_text().splitlines() if line.strip()]
        ms = [_one(j["draw"], j["out"], j.get("injected"), j.get("root", a.root)) for j in jobs]
    elif a.draw and a.out:
        ms = [_one(a.draw, a.out, a.injected, a.root)]
    else:
        ap.error("give a DRAW and --out, or --batch")
    print(json.dumps(summary(ms)))
    return 0


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


if __name__ == "__main__":
    raise SystemExit(main())
