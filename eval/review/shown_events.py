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
  ``sed -n``, ``head``, ``tail -n +K`` and ``git blame``; ``sed -n``, ``head``, ``tail``, ``cat`` and ``nl`` narrow a
  stream; a ``grep -n``/``rg -n`` places the numbered rows it printed; a ``git diff`` (or ``git show`` of the head)
  the rows of each hunk it printed, on both sides. A leading shell keyword or wrapper (``then``, ``!``, ``time``,
  ``timeout 5``, ``env X=1``, ``{``) is the command after it.

A span is claimed only for lines that reached the model. A runner shows the model the two ends of a long output and
drops the middle, so when a reply was saved cut, how much of a long read the model saw is not in the record:

- by default (``--output-bytes 0``) only the lines inside the saved prefix are credited, walking the reads in output
  order and stopping at any other output: a strict lower bound, since a runner shows at least that much;
- ``--output-bytes N`` credits the runner's budget instead: ``N/2`` bytes at each end, read as lines of
  ``max(LINE_BYTES, 2 x the saved prefix's mean line)`` bytes. That is an assumption about line lengths past the
  prefix, recorded in the manifest's ``cap``. One runner version tried (a coding CLI's 0.178.0, for the model its draws
  used) budgets 10,000 tokens, counted as bytes / 4, so ``N`` = 40000; a real tokenizer's ~3 bytes per token would
  leave ~15,000 bytes per end, which the 160-byte line floor still covers for source code.

Either way the lines left uncredited make their file partial (``long_output``).

A draw saved in format 2 (``"tool_events_format": 2``, eval/review/README.md) is exact instead: each reply is what
the model saw and ``reply_cut`` says where the runner cut it. A whole reply is whole however long; a cut one is
credited with its two ends, its tail placed by the output's line count, and what the runner dropped is proved
unshown, so length alone makes nothing ``cut`` or ``long_output``. Diff rows at the top of a cut diff's tail, above
any file header, are ``unplaced`` (``diff_tail``) unless the change's own diff (``--diff``) places them. A
runner's own file reads (``file_read`` events) are placed by their numbered lines.

``partial`` is true when the record cannot rule out a line anywhere, with each reason counted in ``reasons``:

- ``cut``: an MCP reply, or a command output whose places come from its text (grep rows over several files, diff
  rows), was saved cut at :data:`CUT` characters (a grep of one named file saved cut leaves only that file in doubt);
- ``unplaced``: code printed from files the record does not name: a file named by a variable or a glob, ``xargs``, a
  python/node/ruby script that printed, a diff of another commit saved cut, a grep over several files without ``-n``,
  a ``$(...)`` whose output may be printed, and any program not known to show no code that printed (tests, linters,
  build tools, a shell running a script file; past a counter too, unless the output holds only counts, since a
  counter does not count stderr): the reader defaults to doubt, as it does for an event type it does
  not know, and only a program on its list of ones that print names, counts or state (``ls``, ``find``, ``wc``,
  ``git status``, ...) keeps the draw whole;
- ``relative_path``: a read named a path relative to a working directory the record does not say: after a ``cd`` to
  home, ``-``, a variable, or above where the command started (``cd`` to a named folder is followed, back out of a
  subshell too, as is a ``cwd`` the event saved);
- ``absolute_path``: a path is still absolute with no ``--root`` to make it the repo's, so no gold can match it;
- ``no_events``: the draw saved no tool events, or each only as its type (no command, no reply);
- ``events_bare``: some tool events were saved that way, or a command without its output (its reads are then credited
  with nothing, like a read saved cut with an empty prefix, and their files are in doubt);
- ``unknown_events``: an event of a type this reader does not know, which may have shown code;
- ``reads_not_saved``: the draw's own file reads are counted, not saved (a Claude draw's).
- ``bad_reply_cut``: a format-2 ``reply_cut`` that does not fit its reply (or is missing): that event is read as
  unsaved.

``reason_detail`` says where each draw-wide ``cut`` and ``unplaced`` came from: ``cut:mcp:<tool>``, ``cut:git diff``,
``cut:grep``; ``unplaced:script:<prog>``, ``unplaced:program:<prog>`` (``program:git cat-file``), ``unplaced:xargs``,
``unplaced:find_exec``, ``unplaced:nested_shell``, ``unplaced:shell_script``, ``unplaced:command_substitution``,
``unplaced:named_by_variable``, ``unplaced:grep_unnumbered``, ``unplaced:other_commit_cut``, ... So a read-out can tell
which source to scope next, and which program to read rather than doubt.

``partial_paths`` lists the repo paths whose unshown lines are unknown for reasons that touch only that file, with
the reasons counted in ``path_reasons``: ``long_output``, ``cut`` (a grep of that file alone, saved cut), and
``unplaced`` for a named file printed with no place
(``tail -n 30 f``, ``head -n -K f``, ``sed -n '/x/,/y/p' f``, a later file of a ``sed`` or ``cat`` stream, ``cat f |
awk ...``, ``cat f | grep x``, ``git show rev:f``, ``git blame`` with no range, ``awk``/``perl``/``jq`` on ``f``, a
diff of another commit saved whole: its files). A bug in any other file can still be called never shown.

Model-free, stdlib only. Only spans are written, never code.

usage: python -m eval.review.shown_events DRAW.json [--injected REVIEW_CONTEXT.txt] [--root PREFIX] --out manifest.json
       python -m eval.review.shown_events --batch draws.jsonl   # one {"draw", "out", "injected"?, "root"?} per line
       [--output-bytes N] [--cut N]   # the runner's output budget (0: strict prefix) and the saver's cut
       [--diff DIFF]   # the change's own diff ("diff" per batch line): format 2 places a cut diff's tail by it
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
from itertools import pairwise
from pathlib import Path
from typing import Any

from eval.review.draw_valid import Call
from eval.review.mcp_places import ALIASES, reply_places

J = dict[str, Any]
FORMAT = "code-intel.shown-events/2"
#: A saved reply this long was cut there: what followed is not in the record. It must match the runner that saves.
CUT = 2000
#: The cut of a record that saved each reply whole, or as the runner cut it (format 2): never reached.
NEVER = 1 << 62
#: The runner's output budget in bytes, both ends together; 0: credit only the saved prefix (a strict lower bound).
OUTPUT_BYTES = 0
#: The least mean line length assumed past the saved prefix when crediting a budget.
LINE_BYTES = 160
#: The last line of a read that runs to the end of its file.
TO_END = 10**9
#: The tools of code-intel's MCP server and of the review's graph tools (a Codex ``tool_call`` of one of these is one).
CODE_INTEL_TOOLS = frozenset(
    {
        "search",
        "query",
        "callers",
        "context",
        "impact",
        "review_context",
        "detect_changes",
        "diff_impact",
        "coupling",
        "why",
        "cypher",
        "sql",
    }
)
#: The event types that put something in front of the model.
TOOL_EVENTS = frozenset({"command_execution", "mcp_tool_call", "tool_call"})
#: The event types known to show no code of the repo: the model's own messages, plans, edits, and web searches.
OTHER_EVENTS = frozenset({"agent_message", "reasoning", "todo_list", "error", "file_change", "web_search", "user_message", "plan_update"})
SHELLS = frozenset({"bash", "sh", "zsh"})
#: Print a file's lines as they are, with the options that take a value.
_WHOLE = {
    "cat": frozenset(),
    "nl": frozenset({"-b", "-d", "-f", "-h", "-i", "-l", "-n", "-s", "-v", "-w"}),
    "bat": frozenset({"-l", "--language", "-r", "--line-range", "--style", "--theme"}),
    "less": frozenset(),
    "more": frozenset(),
}
#: Show no code of the lines they read.
_QUIET = frozenset({"wc", "true", "false", "echo", "printf", "test", "["})
#: Run a script that may print any file: code they print cannot be placed.
_SCRIPTS = frozenset({"python", "python3", "ruby", "node"})
#: Run a script over the files it names: what they print is from those files, unplaced.
_FILTERS = frozenset({"awk", "gawk", "perl", "jq", "cut", "sort", "uniq", "tr", "column"})
#: Filters whose first operand is their program, not a file (unless ``-f``/``-e`` gave it).
_PROGRAM_FIRST = frozenset({"awk", "gawk", "perl", "jq"})
#: Filter options that take a value.
_FILTER_OPTS = frozenset({"-F", "-v", "-f", "-e", "-E", "-d", "-c", "-b", "-k", "-t", "-o", "-T", "-S", "-s", "-w", "--arg"})
#: Words that lead a command without being it.
_KEYWORDS = frozenset({"if", "then", "do", "else", "elif", "while", "until", "!", "time", "nohup", "command", "exec", "builtin", "{"})
#: Run the command after them, with the options that take a value.
_WRAPPERS = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "ionice": frozenset({"-c", "-n", "--class", "--classdata"}),
}
#: Programs known to print no code of the repo: names, counts, state, and shell words that print nothing. Any other
#: program that printed may have printed code from any file (tests, linters, build tools, scripts), so it puts the draw
#: in doubt, as an event of an unknown type does.
_NO_CODE_PROGS = frozenset(
    {
        *("ls", "find", "fd", "tree", "du", "df", "stat", "file", "pwd", "realpath", "readlink", "basename", "dirname"),
        *("which", "whereis", "type", "hash", "date", "uname", "whoami", "id", "hostname", "printenv", "nproc", "ps"),
        *("mkdir", "rmdir", "rm", "cp", "mv", "touch", "chmod", "ln", "sleep", "cmp", "sha256sum", "shasum", "md5sum"),
        *("cksum", "tokei", "cloc", "pip", "pip3", "clear", "tput", "jobs", "kill", "wait", "trap", "ulimit", "umask"),
        *("exit", "return", "export", "set", "unset", "shopt", "alias", "unalias", "popd", "dirs", "read", "local"),
        *("declare", "shift", "break", "continue", ":", "for", "case", "select", "function", "[["),
    }
)
#: Arguments that ask a program about itself, not the repo.
_ABOUT = frozenset({"--version", "-V", "--help", "-h", "version", "help"})
#: git commands that print no code of the repo (unless asked for a patch).
_GIT_NO_CODE = frozenset(
    {
        *("status", "log", "branch", "rev-parse", "remote", "config", "ls-files", "ls-tree", "rev-list", "tag"),
        *("describe", "merge-base", "shortlog", "reflog", "fetch", "checkout", "switch", "add", "commit", "restore"),
        *("reset", "init", "worktree", "stash", "name-rev", "for-each-ref", "show-ref", "count-objects", "help"),
        *("version", "clean", "mv", "rm", "pull", "cherry", "merge", "rebase", "cherry-pick"),
    }
)
_PATCH = frozenset({"-p", "--patch", "-u"})
_CLOSERS = frozenset({"fi", "done", "esac", "}"})
#: Shell operators, longest first: a run of punctuation is split into them (``);`` is ``)`` then ``;``).
_OPERATORS = ("&>>", "<<<", "&&", "||", ";;", "|&", ">>", "&>", ">&", "<&", "<<", ">|", ";", "&", "|", "(", ")", "<", ">")
_PUNCT = frozenset(";&|<>()")
_OPEN, _CLOSE = "\x00(", "\x00)"  # a subshell's start and end, as _pipelines yields them
_FILLER = "\x00lines"  # output lines of a known count that show no code (head's "==> f <==" headers)
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SITE = re.compile(r"\(([^()\s]+):(\d+)(?:-(\d+))?\)")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_NUMBERED = re.compile(r"^(?:(?P<path>[^:\s]+)[:-])?(?P<line>\d+)[:-]")
_NL = re.compile(r"^\s*(\d+)\t")
_SED = re.compile(r"^\s*(\d+)(?:\s*,\s*(\d+|\$))?\s*p\s*$")
_SOURCE = re.compile(r"[\w./-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|kt|rb|c|h|cc|cpp|hpp|cs|php|swift|scala|toml|cfg|ini|ya?ml|json)\b")
_REDIRECT = re.compile(r"^[<>&]+$|^&>")

Span = tuple[str, int, int]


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


@dataclass(frozen=True)
class View:
    """What a runner showed the model of an output it cut (format 2): the output's first characters, its last, and its
    line count. What it dropped between them is proved unshown."""

    head: str
    tail: str
    lines: int

    @property
    def head_lines(self) -> int:
        """Output lines 1..h reached the model (a line the cut went through counts)."""
        return self.head.count("\n") + (bool(self.head) and not self.head.endswith("\n"))

    @property
    def tail_lines(self) -> int:
        """Output lines L - t + 1..L reached the model."""
        return self.tail.count("\n") + (bool(self.tail) and not self.tail.endswith("\n"))

    @property
    def text(self) -> str:
        """The rows the model saw, with the head's last row ended so the tail's first is a row of its own."""
        return self.head + ("\n" if self.head and not self.head.endswith("\n") else "") + self.tail


def view_of(reply: str, cut: Any) -> View | None:
    """The runner's view of a reply saved in format 2: None when it showed the whole output. Raises ValueError when
    ``reply_cut`` does not fit the reply (the ends longer than it, a line count shorter than an end's)."""
    if cut is None:
        return None
    if not isinstance(cut, dict):
        raise ValueError("reply_cut")
    h, t, n = (cut.get(k) for k in ("head", "tail", "lines"))
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (h, t, n)):
        raise ValueError("reply_cut")
    assert isinstance(h, int) and isinstance(t, int) and isinstance(n, int)
    if h + t > len(reply):
        raise ValueError("reply_cut")
    view = View(reply[:h], reply[len(reply) - t :] if t else "", n)
    if n < max(view.head_lines, view.tail_lines):
        raise ValueError("reply_cut")
    return view


@dataclass
class Events:
    """One draw's saved tool events, as the manifest reads them."""

    calls: list[Call] = field(default_factory=list)  # code-intel MCP calls, each reply as the model saw it
    commands: list[tuple[str, str | None, str, View | None]] = field(default_factory=list)  # script, output, cwd, cut
    reads: list[tuple[str, str, View | None]] = field(default_factory=list)  # a runner's own file reads: path, reply, cut
    gaps: Counter[str] = field(default_factory=Counter)  # what the record lacks
    saved: bool = False  # the draw's own file reads are saved (its shell commands, or file_read events)
    exact: bool = False  # format 2: each reply is what the model saw, and a runner's cut says where it sits


def events_of(draw: J) -> Events:
    """The tool events of one draw JSON: a Codex draw's ``tool_events`` (``cwd`` when an event saved one), or a
    Claude draw's ``mcp_items`` with replies (its other tools are counted, not saved). A draw marked
    ``"tool_events_format": 2`` is exact: each ``reply`` is what the model saw, ``reply_cut`` says where the runner cut
    it (null: it showed all of it), and ``file_read`` events are the runner's own file reads.

    A tool event saved without its content (a bare type string, a command with no ``command``, a call with no
    ``reply``) showed the model something the record does not hold: ``no_events`` when every tool event is so,
    ``events_bare`` when some are, or when a command kept its command line but not its output. In format 2 a
    ``reply_cut`` that does not fit its reply (or is missing) is ``bad_reply_cut``: that event is read as unsaved. An
    event of a type neither known to show code nor known not to is ``unknown_events``. Known non-tool events do not
    count."""
    gaps: Counter[str] = Counter()
    events = draw.get("tool_events")
    if isinstance(events, list):
        out = Events(saved=True, exact=draw.get("tool_events_format") == 2)
        tools = empty = no_output = 0
        for e in events:
            kind = str(e.get("type") or "") if isinstance(e, dict) else str(e)
            tool = str(e.get("tool") or "") if isinstance(e, dict) else ""
            if kind not in TOOL_EVENTS and not (out.exact and kind == "file_read"):
                gaps["unknown_events"] += kind not in OTHER_EVENTS
                continue
            if kind == "tool_call" and isinstance(e, dict) and ALIASES.get(tool, tool) not in CODE_INTEL_TOOLS:
                continue
            tools += 1
            if not isinstance(e, dict) or (kind == "command_execution" and e.get("command") is None):
                empty += 1
                continue
            reply = None if "reply" not in e else str(e.get("reply") or "")
            view: View | None = None
            if out.exact and reply is not None:
                try:
                    view = view_of(reply, e["reply_cut"] if "reply_cut" in e else {})
                except ValueError:
                    gaps["bad_reply_cut"] += 1
                    reply = None  # where the cut sits is not known: read as an event without its output
            if kind == "command_execution":
                no_output += "reply" not in e
                out.commands.append((script_of(e.get("command")), reply, str(e.get("cwd") or ""), view))
            elif reply is None:
                empty += "reply" not in e
            elif kind == "file_read":
                out.reads.append((str(e.get("path") or ""), reply, view))
            else:
                text = view.text if view else reply
                out.calls.append(Call("mcp", tool, _args(e.get("arguments")), True, text, "completed"))
        if tools and empty == tools:
            gaps["no_events"] += 1
        elif empty or no_output:
            gaps["events_bare"] += 1
        out.gaps = +gaps
        return out
    items = draw.get("mcp_items")
    if isinstance(items, list) and any(isinstance(i, dict) and "reply" in i for i in items):
        whole = [i for i in items if isinstance(i, dict) and "reply" in i]
        found = [
            Call("mcp", str(i.get("tool") or ""), _args(i.get("arguments")), not i.get("error"), str(i.get("reply") or ""), "completed")
            for i in whole
        ]
        gaps["events_bare"] += len(whole) < len(items)
        return Events(calls=found, gaps=+gaps)
    gaps["no_events"] += 1
    return Events(gaps=gaps)


# -- what a shell command put on the screen ----------------------------------------------------------------------------


@dataclass
class Shown:
    """What one command showed: head-side spans (path, first, last) and base-side ones; whether its output placed
    them (so a cut output hides some); whether it printed code from files the record does not name; whether a read
    was relative to a folder the record does not say; and the files whose unshown lines are unknown, with why."""

    head: list[Span] = field(default_factory=list)
    base: list[Span] = field(default_factory=list)
    from_output: bool = False
    unplaced: bool = False
    relative: bool = False
    partial_paths: dict[str, set[str]] = field(default_factory=dict)
    order: list[Span | None] = field(default_factory=list)  # range-placed reads in output order; None: other output
    cut_paths: set[str] = field(default_factory=set)  # files whose rows alone placed lines from the output
    cut_by: set[str] = field(default_factory=set)  # what placed lines from the output (a cut save then hides some)
    why: set[str] = field(default_factory=set)  # why it printed code from files the record does not name

    @property
    def long_output(self) -> bool:
        return any("long_output" in why for why in self.partial_paths.values())


@dataclass
class _Stream:
    """The lines flowing through a pipe: lines first..last of one file."""

    path: str
    first: int = 1
    last: int = TO_END
    offset: int | None = None  # nl/cat -n numbered each line: file line = number + offset (None: no numbers)


def _split_ops(word: str) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(word):
        op = next((o for o in _OPERATORS if word.startswith(o, i)), word[i])
        out.append(op)
        i += len(op)
    return out


def _words(script: str) -> list[str]:
    lexer = shlex.shlex(script.replace("\n", " ; "), posix=True, punctuation_chars=";&|<>()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return script.split()
    return [op for w in words for op in (_split_ops(w) if w and set(w) <= _PUNCT else [w])]


def _pipelines(script: str) -> Iterator[tuple[list[list[str]], bool]]:
    """Each pipeline of *script* (split on ``;``, ``&&``, ``||``, newlines), as its stages' argv with redirections
    dropped (a file read on stdin kept as an argument), and whether its output went to a file, not the screen. A
    subshell's ``(`` and ``)`` come as pipelines of their own (:data:`_OPEN`, :data:`_CLOSE`)."""
    stages: list[list[str]] = [[]]
    to_file = False
    words = _words(script)
    i = 0
    while i < len(words):
        w = words[i]
        if w in (";", "&&", "||", "&", "(", ")", ";;"):
            if any(stages):
                yield [s for s in stages if s], to_file
            if w in ("(", ")"):
                yield [[_OPEN if w == "(" else _CLOSE]], False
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


def _bare(argv: Sequence[str]) -> list[str]:
    """*argv* without the keywords, wrappers and assignments that lead it (``then``, ``!``, ``time``, ``timeout 5``,
    ``env -i X=1``, ``nice -n 5``, ``stdbuf -oL``, ``X=1``, ``{``); empty for a closing word (``fi``, ``done``, ``}``)
    and for ``command -v``."""
    i = 0
    while i < len(argv):
        w = argv[i]
        if w == "command" and argv[i + 1 : i + 2] in (["-v"], ["-V"]):
            return []  # looks a command up: prints its path
        if w in _KEYWORDS or _ASSIGN.match(w):
            i += 1
        elif w in _WRAPPERS:
            i += 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 2 if argv[i] in _WRAPPERS[w] else 1
            if w == "timeout":
                i += 1  # its duration
        else:
            break
    rest = list(argv[i:])
    return [] if rest and rest[0] in _CLOSERS else rest


def _runs_another(argv: Sequence[str]) -> str | None:
    """Why a stage runs other commands on files the record does not name (``xargs``, ``parallel``, ``find -exec``, a
    nested ``sh -c``, ``eval``, ``watch``), or None: what those print cannot be placed."""
    prog = argv[0].rsplit("/", 1)[-1]
    if prog in ("xargs", "parallel", "eval", "watch"):
        return prog
    if prog == "find" and any(a in ("-exec", "-execdir", "-ok", "-okdir") for a in argv[1:]):
        return "find_exec"
    if prog in SHELLS:  # a nested script, or a script file (or stdin) run as commands
        return "nested_shell" if any(a in ("-c", "-lc", "-ic") for a in argv[1:]) else "shell_script"
    if prog in ("source", ".") and not (len(argv) == 2 and argv[1].endswith("/activate")):  # a venv's prints nothing
        return "shell_script"
    return None


def _no_code(argv: Sequence[str]) -> bool:
    """Whether a command is known to print no code of the repo (see :data:`_NO_CODE_PROGS`)."""
    argv = _bare(argv)
    if not argv:
        return True
    prog, args = argv[0].rsplit("/", 1)[-1], argv[1:]
    about = _ABOUT - {"version", "help"} if prog in _SCRIPTS else _ABOUT  # a script file may be named "version"
    if prog in _NO_CODE_PROGS or prog in _QUIET or prog in ("source", ".") or (args and all(a in about for a in args)):
        return not _runs_another(argv)  # find -exec, or a sourced script other than a venv's activate
    if prog == "git":
        operands = _operands(args, frozenset({"-C", "-c", "--git-dir", "--work-tree"}))
        return bool(operands) and operands[0] in _GIT_NO_CODE and not any(a in ("-p", "--patch", "-L") or a.startswith("-L") for a in args)
    return False


def _unknown(prog: str, args: Sequence[str], *, first: bool) -> str | None:
    """Why a pipe stage may print code from files the record does not name by being a program this reader does not
    read: ``script:<prog>`` for an interpreter (python names no file in ``python -m pytest``), ``program:<prog>`` for
    any other (tests, linters, build tools); None for one it reads or knows to show none."""
    if prog in ("git", "grep", "egrep", "rg") or _no_code([prog, *args]):
        return None
    if prog in _SCRIPTS:
        return f"script:{prog}"
    if prog in _WHOLE or prog in _FILTERS or prog in ("sed", "head", "tail", "tee"):
        return None  # read as a source, or as a stage that narrows or reshapes its stream
    if first and prog == "diff":
        return None
    return f"program:{prog}"


#: A row a counter prints: ``wc``'s one to four counts and its file (or ``total``), ``grep -c``'s ``path:count``. A
#: numbered code row (``41\treturn x``, a linter's ``41 |``) is not one.
_COUNT_ROW = re.compile(r"^\s*(?:\d+(?:[ \t]+\d+){0,3}(?:[ \t]+(?:total|[^\s()]*[./][^\s()]*))?|[^\s:()]+:\d+)\s*$")


def _counted(stages: Sequence[Sequence[str]], output: str | None) -> bool:
    """Whether a later stage of the pipe counts or tests its input instead of printing it (``| wc -l``, ``| grep -q``),
    and the saved *output* (None: not saved) holds only what a counter prints. A counter counts only stdout: an earlier
    stage's stderr, a traceback quoting the line it failed on, reaches the screen past it."""
    counter = False
    for argv in stages:
        prog = argv[0].rsplit("/", 1)[-1]
        counter |= prog in _QUIET or (prog in ("grep", "egrep", "rg") and any(a in _NO_CODE for a in argv[1:]))
    return counter and output is not None and all(_COUNT_ROW.match(r) for r in output.splitlines() if r.strip())


_HEREDOC = re.compile(r"(?<![<\w])<<(-?)\s*(?:(\\)|(['\"]))?([A-Za-z_][\w.-]*)(?(3)\3)")


def _heredocs(script: str) -> tuple[str, list[str]]:
    """*script* without its here-documents' bodies (they are input, not commands), and the bodies bash expands (the
    delimiter not quoted, by quotes or a backslash): a ``$(...)`` in one runs."""
    lines: list[str] = []
    live: list[str] = []
    pending: list[tuple[str, bool, bool]] = []  # (delimiter, tabs stripped, expands)
    body: list[str] = []
    for line in script.split("\n"):
        if pending:
            delim, tabs, expands = pending[0]
            if (line.lstrip("\t") if tabs else line).strip() == delim:
                pending.pop(0)
                if expands:
                    live.append("\n".join(body))
                body = []
            else:
                body.append(line)
            continue
        lines.append(line)
        pending.extend((m[4], bool(m[1]), not (m[2] or m[3])) for m in _HEREDOC.finditer(line))
    if pending and pending[0][2]:
        live.append("\n".join(body))  # never closed: the rest is its body
    return "\n".join(lines), live


#: A command or process substitution, once masked: its output may hold code (CODE_SUB) or is known to hold none
#: (NO_CODE_SUB). Each has a ``$``, so as a file name it names no file the record can place.
CODE_SUB, NO_CODE_SUB = "$\x00code", "$\x00nocode"


def _close(script: str, i: int, depth: int) -> int:
    """The index just past the parenthesis that closes *depth* open ones, from *i* on."""
    while i < len(script) and depth:
        depth += {"(": 1, ")": -1}.get(script[i], 0)
        i += 1
    return i


def _mask(script: str, *, quoted: bool = True) -> tuple[str, bool]:
    """*script* with each ``$(...)``, backquote, ``<(...)`` and ``>(...)`` bash runs replaced by one word, CODE_SUB or
    NO_CODE_SUB by whether its command may print code, and whether any may. What a command inside one prints goes
    into the command around it, not to the screen, so no read inside one is credited: only what the outer command
    prints can be. Arithmetic ``$((...))`` becomes ``0``. Nothing inside single quotes runs, nor ``<(`` inside double
    quotes; *quoted*: whether quotes count at all (not in a here-document's body)."""
    out: list[str] = []
    code = False
    i, single, double = 0, False, False
    while i < len(script):
        c = script[i]
        if quoted and c == "\\" and not single:
            out.append(script[i : i + 2])  # an escaped character is literal
            i += 2
            continue
        if quoted and c == "'" and not double:
            single = not single
        elif quoted and c == '"' and not single:
            double = not double
        elif not single and script.startswith("$((", i):
            out.append("0")
            i = _close(script, i + 3, 2)
            continue
        elif not single and (script.startswith("$(", i) or (not double and script.startswith(("<(", ">("), i)) or c == "`"):
            if c == "`":
                k = script.find("`", i + 1)
                body, j = (script[i + 1 :], len(script)) if k < 0 else (script[i + 1 : k], k + 1)
            else:
                j = _close(script, i + 2, 1)
                body = script[i + 2 : j - 1] if script[j - 1 : j] == ")" else script[i + 2 : j]
            inner, may = _mask(body)
            may = may or not all(_no_code(argv) for stages, _ in _pipelines(inner) for argv in stages if argv[0] not in (_OPEN, _CLOSE))
            out.append(CODE_SUB if may else NO_CODE_SUB)
            code |= may
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out), code


def _named(path: str) -> bool:
    """Whether *path* names one file as written: no variable, command, glob or home to expand."""
    return not any(c in path for c in "$`*?[{~")


def _count(args: Sequence[str], default: int = 10) -> tuple[int, str] | None:
    """``head``/``tail``'s line count and its sign: ``+`` (from line K on), ``-`` (all but the last K, for head),
    or ``""`` (K lines); None when it counts bytes."""
    for n, a in enumerate(args):
        if a in ("-c", "--bytes") or a.startswith(("-c", "--bytes=")):
            return None
        if a in ("-n", "--lines") and n + 1 < len(args):
            value = args[n + 1]
        elif a.startswith("--lines="):
            value = a.removeprefix("--lines=")
        elif a.startswith("-n") and len(a) > 2:
            value = a[2:]
        elif a[:1] in ("-", "+") and a[1:].isdigit():  # head -5, tail -5, tail +5
            return int(a[1:]), "+" if a[0] == "+" else ""
        else:
            continue
        if value.lstrip("-+").isdigit():
            return int(value.lstrip("-+")), value[0] if value[0] in "+-" else ""
    return default, ""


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


def _sed_quiet(args: Sequence[str]) -> bool:
    """Whether a ``sed`` runs with ``-n``, alone or in a cluster (``-En``, ``-ne``)."""
    return any(a in ("--quiet", "--silent") or (a[:1] == "-" and a[1:2] != "-" and "n" in a[1:]) for a in args)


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


def _cap(order: list[Span | None], output: str, *, whole: bool, cut: int, output_bytes: int) -> tuple[list[Span], set[str]]:
    """The lines of a command's range-placed reads (*order*, in output order; None for other output) that the model is
    credited with, and the files some of whose read lines are not. A whole saved output reached the model whole. A cut
    one is credited from its start (and, with a budget, its end), read by read, stopping at any other output or at a
    read whose length is unknown: the saved prefix's lines with no budget; ``output_bytes / 2`` bytes at each end with
    one, as lines of ``max(LINE_BYTES, 2 x the prefix's mean line)`` bytes."""
    spans = [s for s in order if s is not None and s[0] != _FILLER]
    if whole or not spans:
        return spans, set()
    prefix = output[:cut]
    saved = prefix.count("\n")  # complete lines in the saved prefix
    head_n, tail_n = saved, 0
    if output_bytes:
        line = max(LINE_BYTES, 2 * len(prefix) / saved if saved else len(prefix) or LINE_BYTES)
        head_n = max(saved, int(output_bytes // 2 / line))
        tail_n = int((output_bytes - output_bytes // 2) / line)
    size = [None if s is None or s[2] >= TO_END else s[2] - s[1] + 1 for s in order]
    taken = [0] * len(order)
    kept: list[Span] = []
    left = head_n
    for i, s in enumerate(order):
        if s is None or left <= 0:
            break
        n = size[i]
        take = left if n is None else min(left, n)
        if s[0] != _FILLER:
            kept.append((s[0], s[1], s[1] + take - 1))
        taken[i] += take
        left -= take
        if n is None:
            break  # what follows a read to the end of its file starts at an unknown line of the output
    left = tail_n
    for i in reversed(range(len(order))):
        s, n = order[i], size[i]
        if s is None or n is None or left <= 0:
            break
        take = min(left, n - taken[i])
        if take > 0 and s[0] != _FILLER:
            kept.append((s[0], s[2] - take + 1, s[2]))
        if take > 0:
            taken[i] += take
        left -= take
    short = {s[0] for s, n, t in zip(order, size, taken, strict=True) if s is not None and s[0] != _FILLER and (n is None or t < n)}
    return (kept, short) if short else (spans, set())


def _seen(order: list[Span | None], view: View) -> tuple[list[Span], set[str]]:
    """The lines of a command's range-placed reads (*order*, in output order; None for other output) that a runner
    showed: output lines 1..h and L - t + 1..L (format 2), each placed by the read it falls in, and the files some of
    whose shown lines may be left uncredited.

    A read's stated range is only an upper bound (a file can end first), so a read is placed for the head only from
    the output's start (assuming the reads before it printed in full) and for the tail only from its end (assuming
    the reads after it did): either way a read really sat at or before that place on its side, so the lines credited
    are a subset of the lines shown. The places are exact, and what lies between the two ends is proved unshown, only
    when the stated sizes add up to the line count (every read printed its whole range) or the command printed one
    read of unknown length and nothing else, whose length the line count then gives. Otherwise every read is in doubt:
    a length worked out from the line count past another stated range would credit lines never shown."""
    reads = [i for i, s in enumerate(order) if s is not None and s[0] != _FILLER]
    if not reads:
        return [], set()
    total, h = view.lines, min(view.head_lines, view.lines)
    first_tail = max(total - view.tail_lines + 1, 1)
    size = [None if s is None or s[2] >= TO_END else s[2] - s[1] + 1 for s in order]
    unknown = [i for i, n in enumerate(size) if n is None]
    known = sum(n for n in size if n is not None)
    exact = not unknown and known == total
    if unknown == reads and len(reads) == 1 and total - known >= 1:  # the one read, of unknown length: L gives it
        size[reads[0]] = total - known
        exact = True
    start: list[int | None] = [None] * len(order)  # placed from the output's start
    end: list[int | None] = [None] * len(order)  # placed from its end
    pos = 1
    for i, n in enumerate(size):
        start[i] = pos
        if n is None:
            break
        pos += n
    pos = total
    for i in reversed(range(len(order))):
        end[i] = pos
        if size[i] is None:
            break
        pos -= size[i] or 0
    kept: list[Span] = []
    for i in reads:
        s, a, b, n = order[i], start[i], end[i], size[i]
        assert s is not None
        if a is not None and h >= a:  # the head reaches into this read
            k = h - a + 1 if n is None else min(h - a + 1, n)
            kept.append((s[0], s[1], s[1] + k - 1))
        if b is not None and n is not None and first_tail <= b:  # the tail reaches back into it
            k = min(b - first_tail + 1, n)
            kept.append((s[0], s[1] + n - k, s[1] + n - 1))
    return kept, set() if exact else {s[0] for i in reads if (s := order[i]) is not None}


def shown_by_command(
    script: str,
    output: str,
    cwd: str = "",
    *,
    saved: bool = True,
    cut: int = CUT,
    output_bytes: int = OUTPUT_BYTES,
    view: View | None = None,
    change: str = "",
) -> Shown:
    """The lines one shell command put on the screen, from its script and its saved output (the last stage's). *cwd*:
    where it ran, if the event saved it (else the repo's folder). *saved*: whether its output was saved at all.
    *output_bytes*: the runner's output budget (0: credit only the saved prefix of a cut output). *view*: where a
    runner cut the output it showed (format 2; *output* is then the reply, and nothing is cut at *cut*). *change*: the
    change's own diff, which places the rows a runner's cut left at the top of a diff's tail."""
    out = Shown()
    if view is not None:
        output, cut = view.text, NEVER
    pipe = _Pipe(script, output, saved, cwd, out, cut, view, change)
    commands, bodies = _heredocs(script)
    commands, _ = _mask(commands)
    words = _words(commands)
    if pipe.printed and (
        any(_mask(b, quoted=False)[1] for b in bodies)  # an unquoted here-document prints its $(...)'s output
        or any(w == "<<<" and CODE_SUB in v for w, v in pairwise(words))  # so does a here-string
        or any(CODE_SUB in w and "=" in w for w in words)  # kept in a variable a later echo may print
    ):
        pipe.flag("command_substitution")
    stack: list[str] = []
    for stages, to_file in _pipelines(commands):
        first = _bare(stages[0])
        if stages[0][0] == _OPEN:
            stack.append(pipe.cwd)
        elif stages[0][0] == _CLOSE:
            pipe.cwd = stack.pop() if stack else pipe.cwd  # a subshell's cd ends with it
        elif first and first[0] in ("cd", "pushd"):
            pipe.cwd = _cd(pipe.cwd, first[1:])
        elif not to_file and first:
            before = len(out.order)
            pipe.run([first, *stages[1:]])
            if len(out.order) == before:
                out.order.append(None)  # output that is not a placed read: how long it was is unknown
    if view is not None:
        kept, short = _seen(out.order, view)
    else:
        kept, short = _cap(out.order, output, whole=saved and len(output) < cut, cut=cut, output_bytes=output_bytes)
    if short or view is not None:
        ranged = {s for s in out.order if s is not None}
        out.head = [s for s in out.head if s not in ranged] + kept
        for path in short:
            out.partial_paths.setdefault(path, set()).add("long_output")
    for rows in (out.head, out.base):
        placed = [s for s in rows if not s[0].startswith(_UNKNOWN_DIR)]
        out.relative |= len(placed) < len(rows)
        rows[:] = placed
    for path in [p for p in out.partial_paths if p.startswith(_UNKNOWN_DIR)]:
        del out.partial_paths[path]
        out.relative = True
    return out


@dataclass
class _Pipe:
    script: str
    output: str
    saved: bool
    cwd: str
    out: Shown
    cut: int = CUT
    view: View | None = None  # where a runner cut the output (format 2)
    change: str = ""  # the change's own diff, which places the rows at the top of a cut diff's tail

    @property
    def printed(self) -> bool:
        """Whether the command printed anything (an output not saved may have)."""
        return not self.saved or bool(self.output.strip())

    def flag(self, why: str) -> None:
        """Code printed from files the record does not name, and why (counted in the manifest's ``reason_detail``)."""
        self.out.unplaced = True
        self.out.why.add(why)

    def unsure(self, path: str) -> None:
        """A named file printed with nothing to place its lines: its unshown lines are unknown."""
        if self.printed:
            self.out.partial_paths.setdefault(_join(self.cwd, path), set()).add("unplaced")

    def run(self, stages: list[list[str]]) -> None:
        stages = [s for s in (stages[0], *(_bare(s) for s in stages[1:])) if s]
        last = len(stages) - 1
        stream: _Stream | None = None
        launcher = next((why for argv in stages if (why := _runs_another(argv))), None)
        if launcher:
            if self.printed:
                self.flag(launcher)  # it ran commands on files the record does not name
            return None
        for n, argv in enumerate(stages):
            if argv[0].rsplit("/", 1)[-1] in ("echo", "printf") and any(CODE_SUB in a for a in argv[1:]) and self.printed:
                self.flag("command_substitution")  # it prints what a command that may print code printed
            if why := _unknown(argv[0].rsplit("/", 1)[-1], argv[1:], first=n == 0):
                if self.printed and not _counted(stages[n + 1 :], self.output if self.saved else None):
                    self.flag(why)  # a program not known to show no code: what it printed may be any file's
                return None
        for n, argv in enumerate(stages):
            prog, args = argv[0].rsplit("/", 1)[-1], argv[1:]
            if prog == "git":
                return self.git(args)
            if prog in ("grep", "egrep", "rg"):
                if any(later[0].rsplit("/", 1)[-1] in _QUIET for later in stages[n + 1 :]):
                    return None  # counted, not printed
                return self.grep(args, None if n == 0 else stream, source=n == 0)
            if n == 0:
                stream = self.source(prog, args, piped=last > 0)
            elif stream is not None:
                stream = self.narrow(prog, args, stream)
            if stream is None:
                return None
        if stream is not None:
            self.read(stream.path, stream.first, stream.last)
        return None

    def read(self, path: str, first: int, last: int) -> None:
        span = (_join(self.cwd, path), first, last)
        self.out.head.append(span)
        self.out.order.append(span)

    def source(self, prog: str, args: list[str], *, piped: bool) -> _Stream | None:
        """The first stage of a pipe: the lines of one file it reads (several files, unpiped, are spans of their own)."""
        files: list[str] = []
        ranges: list[tuple[int, int]] | None = [(1, TO_END)]
        one_stream = False  # sed reads several files as one stream: its line numbers run on across them
        if prog in _WHOLE:
            files = [a for a in _operands(args, _WHOLE[prog]) if a != "-"]
        elif prog == "sed":
            if any(a.startswith(("-i", "--in-place")) for a in args):
                return None  # edits the files in place: prints nothing
            if _sed_quiet(args):
                ranges, files = _sed_ranges(args)
                one_stream = "-s" not in args and "--separate" not in args
            else:  # prints every line, edited: unplaced
                ranges, files = None, _sed_ranges(args)[1]
        elif prog == "diff":  # two named files' lines, by its own hunk rows (a folder's files are not named)
            files, ranges = _operands(args, frozenset({"-U", "--unified", "-C", "--context", "-x", "--exclude", "-L", "--label"})), None
            if any(a in ("-r", "--recursive") for a in args) or not all(_SOURCE.fullmatch(f) or not _named(f) for f in files):
                if self.printed:
                    self.flag("program:diff")
                return None
        elif prog in ("head", "tail"):
            files = _operands(args, _HEAD_OPTS)
            count = _count(args)
            if count is None or count[1] == "-" or (prog == "tail" and count[1] != "+"):
                ranges = None  # bytes, all but the last lines, or the last lines of a file of unknown length
            else:
                ranges = [(1, count[0])] if prog == "head" else [(count[0], TO_END)]
        elif prog in _FILTERS:  # it prints from the files it names, reshaped
            operands = [] if prog == "tr" else _operands(args, _FILTER_OPTS)
            if prog in _PROGRAM_FIRST and not any(a in ("-f", "-e", "-E") or a.startswith("-e") for a in args):
                operands = operands[1:]
            if not all(_named(a) for a in operands):
                if self.printed:
                    self.flag("named_by_variable")
                return None
            files, ranges = [a for a in operands if _SOURCE.fullmatch(a)], None
        if not files:
            return None
        if not all(_named(f) for f in files):
            if self.printed:  # which files, the record does not say
                self.flag("command_substitution" if any(CODE_SUB in f for f in files) else "named_by_variable")
            return None
        if ranges is None:
            for f in files:
                self.unsure(f)
            return None
        if one_stream and len(files) > 1:
            for f in files[1:]:
                self.unsure(f)  # past the first file, a stream line is not that file's line
            files = files[:1]
            if piped:
                return None
        if len(files) == 1 and len(ranges) == 1:
            numbered = prog == "nl" or (prog == "cat" and "-n" in args)
            return _Stream(files[0], *ranges[0], offset=0 if numbered else None)
        if piped:
            for f in files:
                self.unsure(f)
            return None
        quiet = any(a in ("-q", "--quiet", "--silent") for a in args)
        headers = prog in ("head", "tail") and not quiet and (len(files) > 1 or "-v" in args or "--verbose" in args)
        for k, f in enumerate(files):
            if headers:  # "==> f <==", after a blank line from the second file on
                self.out.order.append((_FILLER, 1, 1 if k == 0 else 2))
            for a, b in ranges:
                self.read(f, a, b)
        return None

    def narrow(self, prog: str, args: list[str], s: _Stream) -> _Stream | None:
        """A later stage of a pipe: the lines of the stream it passes on (None: none placed)."""
        new: _Stream | None = None
        if prog in ("cat", "nl"):
            numbers = prog == "nl" or "-n" in args  # numbered from the stream's first line on
            new = _Stream(s.path, s.first, s.last, s.first - 1 if numbers and s.offset is None else s.offset)
        elif prog == "sed" and _sed_quiet(args):
            ranges, files = _sed_ranges(args)
            if ranges is not None and not files and len(ranges) == 1:
                a, b = ranges[0]
                new = _Stream(s.path, s.first + a - 1, s.last if b == TO_END else min(s.last, s.first + b - 1), s.offset)
        elif prog in ("head", "tail"):
            count = _count(args)
            if count is not None and count[1] != "-":
                k, sign = count
                if prog == "head":
                    new = _Stream(s.path, s.first, min(s.last, s.first + k - 1), s.offset)
                elif sign == "+":
                    new = _Stream(s.path, s.first + k - 1, s.last, s.offset)
                elif s.last < TO_END:
                    new = _Stream(s.path, max(s.first, s.last - k + 1), s.last, s.offset)
        elif prog in _QUIET:
            return None
        if new is None:
            self.unsure(s.path)  # a stage that reshapes the lines, or keeps lines it does not say
            return None
        return new if new.first <= new.last else None  # a range past the stream's end prints nothing

    def grep(self, args: list[str], stream: _Stream | None, *, source: bool) -> None:
        """The lines a grep printed, placed by the numbers it (or an ``nl`` before it) put in front of each line. With
        ``-n``, a row with no number is another command's output (the saved output is the whole script's)."""
        if any(a in _NO_CODE for a in args):
            return
        rows = [r for r in self.output.splitlines() if r.strip() and r != "--"]
        flagged = any(a in ("-n", "--line-number") or (a[:1] == "-" and a[1:2] != "-" and "n" in a[1:]) for a in args)
        if self.view is not None:
            rows = self.cut_rows(self.view)
        if source:
            operands = _operands(args, _GREP_OPTS)
            files = operands if "-e" in args or "-f" in args else operands[1:]
            recursive = any(a in ("-r", "-R", "--recursive") or (a[:1] == "-" and a[1:2] != "-" and ("r" in a or "R" in a)) for a in args)
            one = len(files) == 1 and _named(files[0]) and bool(_SOURCE.fullmatch(files[0])) and not recursive
            single = files[0] if one else ""  # one file, not a folder: rows without a path are its
            if not self.saved or not rows:
                if not self.saved:  # what it printed is not in the record
                    if single:
                        self.unsure(single)
                    else:
                        self.flag("grep_unsaved")
                return
            found = [m for r in rows if (m := _NUMBERED.match(r))]
            # numbered by -n, or every row is "path:line:" as a grep with line numbers on by default prints
            if not flagged and not (len(found) == len(rows) and all(m["path"] for m in found)):
                if single:
                    self.unsure(single)
                else:
                    self.flag("grep_unnumbered")
                return
            if single and all(not m["path"] for m in found):
                self.out.cut_paths.add(_join(self.cwd, single))  # one file's rows: a cut save leaves only it in doubt
            else:
                self.out.from_output = True
                self.out.cut_by.add("grep")
            hits: dict[str, list[int]] = {}
            for m in found:
                if path := m["path"] or single:
                    hits.setdefault(_join(self.cwd, path), []).append(int(m["line"]))
            for path, numbers in hits.items():
                self.out.head.extend(_runs(path, numbers))  # adjacent rows as one span
            if any(not (m["path"] or single) for m in found):
                self.flag("grep_rows_without_path")
            return
        if stream is None or not self.printed:
            return
        if (stream.offset is None and not flagged) or not self.saved:
            self.unsure(stream.path)  # the matching lines, with no number (or no record) to place them
            return
        path = _join(self.cwd, stream.path)
        self.out.cut_paths.add(path)  # the stream is one file's
        for r in rows:  # a row with no number is another command's output: the saved output is the whole script's
            if stream.offset is not None and (m := _NL.match(r)):
                k = int(m[1]) + stream.offset
                self.out.head.append((path, k, k))
            elif flagged and (m := _NUMBERED.match(r)) and not m["path"]:
                k = stream.first + int(m["line"]) - 1
                self.out.head.append((path, k, k))

    def cut_rows(self, view: View) -> list[str]:
        """A grep's rows as a runner that cut its output showed them (format 2). A runner cuts by characters, so the
        head's last row and the tail's first may be fragments, and a fragment of a row's path or number names a wrong
        place ("500:" from "5500:"). The head's last row is kept only when its place parses whole; the tail's first
        only when its path is one the other rows name or, with no path, its number lies between theirs. A row dropped
        so is never a row without a path: it is the one row the cut went through."""
        whole = [r for r in view.head.split("\n") if r.strip() and r != "--"]
        if whole and view.head and not view.head.endswith("\n") and not _place(whole[-1]):
            whole.pop()
        tail = [r for r in view.tail.split("\n") if r.strip() and r != "--"]
        if not tail:
            return whole
        first, rest = _place(tail[0]), tail[1:]
        before = [q for r in whole if (q := _place(r))]
        after = [q for r in rest if (q := _place(r))]
        keep = first is not None and (
            any(q[0] == first[0] for q in before + after)
            if first[0]
            else not any(q[0] for q in before + after)
            and (not before or before[-1][1] < first[1])
            and (not after or first[1] < after[0][1])
        )
        return whole + tail[:1] * keep + rest

    def diff_tail(self, view: View) -> None:
        """A diff a runner cut: the head's rows placed as any diff's, the tail's from its first file header on. Rows
        above that header have no file or hunk to place them, unless the tail is found in the change's own diff, whose
        rows place them; else they are code the record cannot place (``diff_tail``). The dropped middle is unshown."""
        _hunks(view.head, self.out)
        at = self.change.find(view.tail) if self.change and view.tail else -1
        if at >= 0 and self.change.find(view.tail, at + 1) < 0:  # found once in the change's diff: its rows place it
            rows = _diff_rows(self.change)
            first = self.change.count("\n", 0, at)
            seen: dict[tuple[str, str], list[int]] = {}
            for old, o, new, n in rows[first : first + view.tail_lines]:
                if old and o is not None:
                    seen.setdefault((old, "base"), []).append(o)
                if new and n is not None:
                    seen.setdefault((new, "head"), []).append(n)
            for (path, side), lines in seen.items():
                (self.out.base if side == "base" else self.out.head).extend(_runs(path, lines))
            return
        rows = view.tail.split("\n")
        header = min(
            next((k for k, r in enumerate(rows) if r.startswith("diff --git ")), len(rows)),
            next((k for k, r in enumerate(rows[:-1]) if r.startswith("--- ") and rows[k + 1].startswith("+++ ")), len(rows)),
        )
        if any(r.strip() for r in rows[:header]):
            self.flag("diff_tail")
        _hunks("\n".join(rows[header:]), self.out)

    def git(self, args: list[str]) -> None:
        """``git diff`` (and ``git show`` of the head) print the change's hunks, placed by the rows saved, on both
        sides; ``git blame`` a file; ``git grep -n`` placed lines. A diff of another commit (``git show <rev>``,
        ``git log -p``) and a file at a revision (``git show <rev>:<path>``) have that commit's line numbers: their
        files are unsure."""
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
            if not files or not _named(files[-1]):
                if self.printed:
                    self.flag("named_by_variable")
            elif not m:
                self.unsure(files[-1])
            else:
                self.read(files[-1], int(m[1]), int(m[2]) if m[2] else TO_END)
            return None
        revs = _operands(rest[: rest.index("--")] if "--" in rest else rest, frozenset())
        whole = self.saved and len(self.output) < self.cut
        if sub == "show" and any(":" in r for r in revs):  # a file at a revision
            for r in revs:
                if ":" in r and _named(r.split(":", 1)[1]):
                    self.unsure(r.split(":", 1)[1])
            return None
        if sub == "diff" or (sub == "show" and all(r == "HEAD" for r in revs)):
            self.out.from_output = True
            self.out.cut_by.add(f"git {sub}")
            if self.view is not None:
                self.diff_tail(self.view)
                return None
            for path in _hunks(self.output, self.out):
                if not whole:
                    self.out.partial_paths.setdefault(path, set()).add("long_output")  # its hunk went on past the save
            return None
        line_log = sub == "log" and any(a.startswith("-L") for a in rest)  # a range's history, with its lines
        history = sub in ("show", "log", "reflog", "whatchanged") or (sub == "stash" and "show" in rest)
        printed_patch = history and any(r.startswith(("diff --git ", "diff --cc ", "@@ ", "@@@ ")) for r in self.output.splitlines())
        if printed_patch or (sub in ("show", "log") and (any(a in _PATCH for a in rest) or line_log or sub == "show")):
            # a patch, by its options or by what it printed (-U5, --cc, --patch-with-stat print one with no -p)
            if not self.printed:
                return None
            if whole:
                for path in _diff_paths(self.output):
                    self.unsure(path)
            else:
                self.flag("other_commit_cut")  # its files past the save are not in the record
            return None
        if self.printed and (sub not in _GIT_NO_CODE or any(a in ("-p", "--patch") for a in rest)):
            self.flag(f"program:git {sub}")  # a git command not known to show no code (cat-file -p, add -p, ...)
        return None


def _runs(path: str, lines: list[int]) -> list[Span]:
    out: list[Span] = []
    for k in sorted(set(lines)):
        if out and out[-1][2] == k - 1:
            out[-1] = (path, out[-1][1], k)
        else:
            out.append((path, k, k))
    return out


def _diff_paths(diff: str) -> set[str]:
    return {row[6:] for row in diff.splitlines() if row.startswith(("--- a/", "+++ b/"))}


def _hunks(diff: str, out: Shown) -> set[str]:
    """Each hunk's lines on both sides, placed by the rows the output holds (a diff cut by ``| head`` shows only
    those), counted by its header so a removed ``-- x`` row cannot end it. Returns the files whose last hunk the output
    ended inside."""
    old = new = None
    seen: dict[tuple[str, str], list[int]] = {}
    left_old = left_new = 0
    o = n = 0
    for row in diff.splitlines():
        if left_old > 0 or left_new > 0:  # inside a hunk: its header says how many rows each side has
            tag = row[:1] or " "
            if tag in " -" and old:
                seen.setdefault((old, "base"), []).append(o)
            if tag in " +" and new:
                seen.setdefault((new, "head"), []).append(n)
            if tag in " -":
                o, left_old = o + 1, left_old - 1
            if tag in " +":
                n, left_new = n + 1, left_new - 1
            if tag not in " -+\\":
                left_old = left_new = 0  # not a hunk row: the hunk was cut short
            else:
                continue
        if row.startswith("--- "):
            old = None if row[4:] == "/dev/null" else row[4:].removeprefix("a/")
        elif row.startswith("+++ "):
            new = None if row[4:] == "/dev/null" else row[4:].removeprefix("b/")
        elif m := _HUNK.match(row):
            o, n = int(m[1]), int(m[3])
            left_old = 1 if m[2] is None else int(m[2])
            left_new = 1 if m[4] is None else int(m[4])
    for (path, side), lines in seen.items():
        (out.base if side == "base" else out.head).extend(_runs(path, lines))
    return {p for p in (old, new) if p} if left_old > 0 or left_new > 0 else set()


def _place(row: str) -> tuple[str, int] | None:
    """A grep or ``nl`` row's (path or "", line number), or None when it has none."""
    if m := _NUMBERED.match(row):
        return m["path"] or "", int(m["line"])
    return ("", int(m[1])) if (m := _NL.match(row)) else None


def _diff_rows(diff: str) -> list[tuple[str | None, int | None, str | None, int | None]]:
    """Each line of a whole diff as (base path, base line, head path, head line): a context row has both, a removed
    row the base's, an added row the head's, a header neither. Counted by each hunk's header, as :func:`_hunks`."""
    rows: list[tuple[str | None, int | None, str | None, int | None]] = []
    old = new = None
    left_old = left_new = o = n = 0
    for row in diff.split("\n"):
        if left_old > 0 or left_new > 0:
            tag = row[:1] or " "
            if tag in " -+":
                rows.append((old, o if tag in " -" else None, new, n if tag in " +" else None))
                if tag in " -":
                    o, left_old = o + 1, left_old - 1
                if tag in " +":
                    n, left_new = n + 1, left_new - 1
                continue
            if tag != "\\":
                left_old = left_new = 0
        rows.append((None, None, None, None))
        if row.startswith("--- "):
            old = None if row[4:] == "/dev/null" else row[4:].removeprefix("a/")
        elif row.startswith("+++ "):
            new = None if row[4:] == "/dev/null" else row[4:].removeprefix("b/")
        elif m := _HUNK.match(row):
            o, n = int(m[1]), int(m[3])
            left_old = 1 if m[2] is None else int(m[2])
            left_new = 1 if m[4] is None else int(m[4])
    return rows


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


def manifest(draw: J, injected: str = "", root: str = "", *, cut: int = CUT, output_bytes: int = OUTPUT_BYTES, change: str = "") -> J:
    """The ``shown`` spans, ``partial`` flag and ``partial_paths`` of one draw, with the reasons counted, the output
    cap's assumption recorded and its commands tallied. *change*: the change's own diff (format 2 places the rows at
    the top of a cut diff's tail with it)."""
    spans: set[tuple[str, str, int, int, str]] = set()
    reasons: Counter[str] = Counter()
    detail: Counter[str] = Counter()  # what each draw-wide reason came from: which tool's reply, which command
    unsure: dict[str, set[str]] = {}
    tally: Counter[str] = Counter()

    def repo_path(path: str) -> str:
        """*path* as the repo's, "" for none; an absolute path with no root to strip is counted: no gold can match it."""
        path = _clean(path, root)
        if path.startswith("/") and not root:
            reasons["absolute_path"] += 1
        return path

    def add(path: str, side: str, first: int, last: int, by: str) -> None:
        if path := repo_path(path):
            spans.add((path, side, first, max(first, last), by))

    if injected and draw.get("review_context_in_prompt", True):
        for path, a, b in _sites(injected):
            add(path, "head", a, b, "review_context")
    ev = events_of(draw)
    found, gaps = ev.calls, ev.gaps
    limit = NEVER if ev.exact else cut  # an exact record's replies are what the model saw: none was cut by the saver
    reasons.update(gaps)
    if "no_events" not in gaps and not ev.saved:
        reasons["reads_not_saved"] += 1
    for path, reply, view in ev.reads:  # a runner's own file reads: numbered lines, one run of them
        numbered: list[int] = []
        for part, end in ((view.head, "last"), (view.tail, "first")) if view else ((reply, ""),):
            nums = [int(m[1]) for r in part.split("\n") if (m := _NL.match(r))]
            if end == "last" and len(nums) >= 2 and nums[-1] != nums[-2] + 1:
                nums[-1] = nums[-2] + 1  # the row the cut went through, its number cut short: the row after the one before
            if end == "first" and len(nums) >= 2 and nums[0] != nums[1] - 1:
                nums[0] = nums[1] - 1  # the tail's first row, cut through its number: the row before the next
            numbered += nums
        for _, a, b in _runs(path, numbered):
            add(path, "head", a, b, "file_read")
        if not numbered and reply.strip() and (repo := repo_path(path)):
            unsure.setdefault(repo, set()).add("unplaced")  # it showed lines with no numbers to place them
    for call in found:
        if not call.ok:
            continue
        if len(call.text) >= limit:
            reasons["cut"] += 1
            detail[f"cut:mcp:{ALIASES.get(call.tool, call.tool)}"] += 1
        if ALIASES.get(call.tool, call.tool) == "review_context":
            for path, a, b in _sites(call.text):
                add(path, "head", a, b, "review_context")
            continue
        for p in reply_places(call):
            if p.line is not None:
                add(p.path, "head", p.line, p.end or p.line, "mcp_reply")
        for path, a, b in _sites(call.text):
            add(path, "head", a, b, "mcp_reply")
    for script, output, cwd, view in ev.commands:
        s = shown_by_command(
            script, output or "", cwd, saved=output is not None, cut=limit, output_bytes=output_bytes, view=view, change=change
        )
        tally["placed" if s.head or s.base else "unplaced" if s.unplaced or s.relative or s.partial_paths else "other"] += 1
        reasons["unplaced"] += s.unplaced
        detail.update(f"unplaced:{why}" for why in s.why)
        reasons["relative_path"] += s.relative
        cut_saved = output is not None and len(output) >= limit
        reasons["cut"] += s.from_output and cut_saved
        if s.from_output and cut_saved:
            detail.update(f"cut:{by}" for by in s.cut_by)
        if cut_saved:
            for path in s.cut_paths:
                s.partial_paths.setdefault(path, set()).add("cut")
        for side, rows in (("head", s.head), ("base", s.base)):
            for path, a, b in rows:
                add(path, side, a, b, "file_read")
        for path, why in s.partial_paths.items():
            if (repo := repo_path(path)) and not (root and repo.startswith("/")):  # with a root, an absolute one is another tree
                unsure.setdefault(repo, set()).update(why)
    reasons = +reasons
    mode = "exact" if ev.exact else "bytes" if output_bytes else "strict"
    return {
        "format": FORMAT,
        "events_format": 2 if ev.exact else 1,
        "shown": [{"path": p, "side": side, "start": a, "end": b, "by": by} for p, side, a, b, by in sorted(spans)],
        "partial": bool(reasons),
        "reasons": dict(sorted(reasons.items())),
        "partial_paths": sorted(unsure),
        "path_reasons": dict(sorted(Counter(r for why in unsure.values() for r in why).items())),
        "reason_detail": dict(sorted(detail.items())),
        "cap": {"mode": mode, "output_bytes": output_bytes, "line_bytes": LINE_BYTES, "cut": cut},
        "calls": len(found),
        "commands": dict(sorted(tally.items())),
    }


# -- command line ------------------------------------------------------------------------------------------------------


def _one(draw: str, out: str, injected: str | None, root: str, cut: int, output_bytes: int, change: str | None = None) -> J:
    text = Path(injected).read_text() if injected else ""
    diff = Path(change).read_text() if change else ""
    m = manifest(json.loads(Path(draw).read_text()), text, root, cut=cut, output_bytes=output_bytes, change=diff)
    _write(Path(out), json.dumps(m, indent=1) + "\n")
    return m


def summary(manifests: Iterable[J]) -> J:
    """Counts only: draws, partial draws by reason, draws with partial paths by reason, spans by what showed them,
    commands by kind, and the output cap each draw was read under."""
    ms = list(manifests)
    by: Counter[str] = Counter(s["by"] for m in ms for s in m["shown"])
    reasons: Counter[str] = Counter(r for m in ms for r in m["reasons"])
    path_reasons: Counter[str] = Counter(r for m in ms for r in m.get("path_reasons", {}))
    commands: Counter[str] = Counter()
    for m in ms:
        commands.update(m["commands"])
    caps = Counter(f"{m['cap']['mode']}:{m['cap']['output_bytes']}" for m in ms if "cap" in m)
    detail: Counter[str] = Counter(k for m in ms for k in m.get("reason_detail", {}))
    return {
        "draws": len(ms),
        "partial": sum(m["partial"] for m in ms),
        "partial_by_reason": dict(sorted(reasons.items())),
        "with_partial_paths": sum(bool(m.get("partial_paths")) for m in ms),
        "partial_paths_by_reason": dict(sorted(path_reasons.items())),
        "spans_by": dict(sorted(by.items())),
        "commands": dict(sorted(commands.items())),
        "cap": dict(sorted(caps.items())),
        "reason_detail": dict(sorted(detail.items())),  # draws with each source of a draw-wide reason
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="What a reviewer with tools showed itself: miss_stage's --manifest, model-free.")
    ap.add_argument("draw", nargs="?", help="one draw's JSON (tool_events, or mcp_items)")
    ap.add_argument("--injected", help="the review_context text injected into this draw's prompt, if any")
    ap.add_argument("--root", default="", help="a path prefix to strip (the repo's folder in absolute paths)")
    ap.add_argument("--out", help="where the manifest goes")
    ap.add_argument("--batch", help='JSON lines, one draw each: {"draw", "out", "injected"?, "root"?}')
    ap.add_argument("--output-bytes", type=int, default=OUTPUT_BYTES, help="the runner's output budget in bytes (0: strict)")
    ap.add_argument("--cut", type=int, default=CUT, help="the length the saver cut replies at")
    ap.add_argument("--diff", help="the change's own diff (format 2: places the rows at the top of a cut diff's tail)")
    a = ap.parse_args(argv)
    if a.batch:
        jobs = [json.loads(line) for line in Path(a.batch).read_text().splitlines() if line.strip()]
        ms = [
            _one(j["draw"], j["out"], j.get("injected"), j.get("root", a.root), a.cut, a.output_bytes, j.get("diff", a.diff)) for j in jobs
        ]
    elif a.draw and a.out:
        ms = [_one(a.draw, a.out, a.injected, a.root, a.cut, a.output_bytes, a.diff)]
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
