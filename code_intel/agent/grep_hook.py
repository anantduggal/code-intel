"""Claude Code PostToolUse hook for Grep: add the code graph's view of each hit to the agent's context.

Agents grep. In our A/B runs they never called a code-intel MCP tool unprompted. Instead of waiting for them to
adopt one, this hook brings graph answers to the tool they already use. After each Grep it adds:

- for each hit line: the symbol the hit is in, and the callee the graph resolves at that line. This is how
  ``self.fail(`` in ``Choice.convert`` becomes ``ParamType.fail``, not ``Context.fail``.
- for an identifier in the pattern: its definitions, and the callers the graph resolved for each. These include
  calls through ``self``, ``super()`` and subclasses, which grep alone cannot tell apart.

Rules this script keeps:
- **Fast.** Standard library only; it never imports code_intel. It reads the sidecar SQLite index written by
  ``code_intel.agent.grep_index``. Run it as ``python -I -S grep_hook.py --index <path>``.
- **Of the code as it is now.** Every indexed file must still have the size and mtime, or else the digest, that the graph saw,
  and git must hold the same files. Where not, the graph and this index are brought up to date first, and the hook waits
  for that. When it takes longer than Claude Code waits for a hook, this Grep gets nothing and the next one has it.
- **Silent when it has nothing to add**, and silent on any error: a hook must never break the agent's Grep.
- **Bounded output**, at about 3,000 characters.

``CODE_INTEL_HOOK_LOG=<file>`` appends one JSON line per call (latency, hits, size), for measurement. It is off by
default.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shlex
import sqlite3
import sys
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterator

MAX_HITS = 80  # hit lines examined
MAX_HIT_LINES = 40  # hit lines annotated
MAX_CHARS = 3000
MAX_IDENTS = 3
MAX_DEFS = 4
MAX_CALLERS = 8
MISSING = "missing"
WAIT_S = 8  # for an update; ``setup`` gives the hook 10 seconds
# The tables of the index, which code_intel.agent.grep_index writes. An index names its format by this text, so one with other
# tables is never read. When a column comes to mean something else, say so here in a comment of the SQL.
SCHEMA = """
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE files (path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, sha256 TEXT, waited INTEGER);
CREATE TABLE defs (path TEXT, start INTEGER, end INTEGER, qual TEXT, kind TEXT, sid TEXT);
CREATE TABLE calls (path TEXT, line INTEGER, caller TEXT, caller_qual TEXT, callee TEXT, callee_path TEXT,
                    callee_qual TEXT, uncertain INTEGER);
CREATE TABLE names (name TEXT, sid TEXT, path TEXT, start INTEGER, kind TEXT, n_callers INTEGER);
"""

HIT = re.compile(r"^(.+?):(\d+):")
STOP = {
    "def",
    "class",
    "self",
    "cls",
    "import",
    "from",
    "return",
    "async",
    "await",
    "lambda",
    "None",
    "True",
    "False",
    "and",
    "not",
    "for",
    "with",
    "yield",
    "raise",
    "except",
    "elif",
    "else",
    "while",
    "pass",
    "print",
    "super",
}


def idents(pattern: str) -> list[str]:
    """Identifiers a regex pattern names (``\\.fail\\(`` -> fail, ``def (get|set)_value`` -> none: too short)."""
    p = re.sub(r"\\[a-zA-Z]", " ", pattern or "")  # \b \s \w \d ...
    p = re.sub(r"\\.", " ", p)
    out: list[str] = []
    for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", p):
        if len(t) >= 3 and t not in STOP and t not in out:
            out.append(t)
    return out


class Index:
    def __init__(self, path: str, root: str):
        self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.meta = dict(self.con.execute("SELECT k, v FROM meta"))
        self.root = root
        self._moved: dict[str, bool] = {}
        # From the folder of the index, so that a project can be moved or copied with both. An index from before holds a whole
        # path, and lies beside its graph.
        db = self.meta.get("db", "")
        self.db = os.path.join(os.path.dirname(os.path.abspath(path)), os.path.basename(db) if os.path.isabs(db) else db)

    def behind(self) -> bool:
        """Whether the graph was built again, a file changed, came or went, or git names other files, since this index was made. Of the
        files only those that a question waits for (code_intel.freshness.current.waited_for)."""
        if self.meta.get("format") != SCHEMA:
            return True
        try:
            built = os.stat(graph_file(self.db))
        except OSError:
            return True
        if f"{built.st_size}:{built.st_mtime_ns}" != self.meta.get("graph_stamp"):
            return True
        if any(not self._as_read(*row) for row in self.con.execute("SELECT path, size, mtime_ns, sha256 FROM files WHERE waited")):
            return True
        return names_digest(with_endings(files_of(self.root), json.loads(self.meta["waits"]))) != self.meta.get("names")

    def _as_read(self, rel: str, size: int, mtime_ns: int, sha256: str) -> bool:
        path = os.path.join(self.root, rel)
        if sha256 == MISSING:  # git names it, and it was not on disk
            return not os.path.exists(path)
        try:
            now = os.stat(path)
            if now.st_mtime_ns == mtime_ns and now.st_size == size:
                return True
            import hashlib

            with open(path, "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest() == sha256
        except OSError:
            return False

    def holds(self, rel: str) -> bool:
        """Whether the index knows the lines of the file as it is now."""
        return self.con.execute("SELECT 1 FROM files WHERE path = ?", (rel,)).fetchone() is not None and not self.moved(rel)

    def moved(self, rel: str) -> bool:
        """Whether the file was edited since and nobody waits for that, so that its lines stand elsewhere now."""
        if rel not in self._moved:
            row = self.con.execute("SELECT path, size, mtime_ns, sha256 FROM files WHERE path = ? AND NOT waited", (rel,)).fetchone()
            self._moved[rel] = row is not None and not self._as_read(*row)
        return self._moved[rel]

    def enclosing(self, rel: str, line: int):
        return self.con.execute(
            "SELECT qual, kind, start, sid FROM defs WHERE path = ? AND start <= ? AND end >= ? ORDER BY start DESC LIMIT 1",
            (rel, line, line),
        ).fetchone()

    def callees(self, rel: str, line: int) -> list[str]:
        return [
            callee + (" (uncertain)" if uncertain else "")
            for callee, uncertain in self.con.execute(
                "SELECT callee_qual, min(uncertain) FROM calls WHERE path = ? AND line = ? GROUP BY callee_qual ORDER BY callee_qual",
                (rel, line),
            )
        ]

    def n_callers(self, sid: str) -> int:
        r = self.con.execute("SELECT n_callers FROM names WHERE sid = ?", (sid,)).fetchone()
        return int(r[0]) if r else 0


def _rel(path: str, cwd: str, root: str) -> str | None:
    full = os.path.normpath(os.path.join(cwd, path))
    rel = os.path.relpath(full, root)
    return None if rel.startswith("..") else rel.replace(os.sep, "/")


def hit_lines(idx: Index, content: str, cwd: str) -> tuple[list[str], dict]:
    by_file: dict[str, list[int]] = {}
    order: list[str] = []
    n = 0
    for raw in content.splitlines():
        m = HIT.match(raw)
        if not m:
            continue
        n += 1
        if n > MAX_HITS:
            break
        rel = _rel(m.group(1), cwd, idx.root)
        if rel is None:
            continue
        if rel not in by_file:
            by_file[rel] = []
            order.append(rel)
        ln = int(m.group(2))
        if ln not in by_file[rel]:
            by_file[rel].append(ln)
    out: list[str] = []
    stats = {"hits": n, "annotated": 0, "resolved": 0}
    for rel in order:
        if not idx.holds(rel):
            continue
        rows: list[str] = []
        for ln in by_file[rel]:
            enc = idx.enclosing(rel, ln)
            cal = idx.callees(rel, ln)
            if enc and enc[2] == ln:
                rows.append(f"  {ln}: def {enc[0]} ({idx.n_callers(enc[3])} resolved callers)")
            elif enc or cal:
                where = f"in {enc[0]}" if enc else "module level"
                rows.append(f"  {ln}: {where}" + (f" -> calls {', '.join(cal)}" if cal else ""))
                stats["resolved"] += bool(cal)
        if rows:
            out.append(rel)
            out.extend(rows)
            stats["annotated"] += len(rows)
        if stats["annotated"] >= MAX_HIT_LINES:
            break
    return out, stats


def ident_lines(idx: Index, pattern: str) -> list[str]:
    out: list[str] = []
    for name in idents(pattern)[:8]:
        if len([x for x in out if x.startswith("`")]) >= MAX_IDENTS:
            break
        rows = idx.con.execute(
            "SELECT sid, path, start, kind, n_callers, (path LIKE '%test%') AS t FROM names WHERE name = ? "
            "ORDER BY t, n_callers DESC, path LIMIT ?",
            (name, MAX_DEFS + 1),
        ).fetchall()
        rows = [row for row in rows if not idx.moved(row[1])]
        if not rows:
            continue
        total = idx.con.execute("SELECT count(*) FROM names WHERE name = ?", (name,)).fetchone()[0]
        out.append(f"`{name}`: {total} definition(s) in the graph" + (f", showing the first {MAX_DEFS}" if total > MAX_DEFS else ""))
        for sid, path, start, kind, n, _t in rows[:MAX_DEFS]:
            qual = sid.rsplit(":", 1)[0][len(path) + 1 :]
            found = idx.con.execute(
                "SELECT caller_qual, path, min(line), uncertain FROM calls c WHERE callee = ? AND uncertain = "  # its first sure call
                "(SELECT min(uncertain) FROM calls WHERE callee = c.callee AND caller = c.caller) "
                "GROUP BY caller ORDER BY path, min(line)",
                (sid,),
            )
            callers = list(itertools.islice((row for row in found if not idx.moved(row[1])), MAX_CALLERS))
            line = f"- {path}:{qual} ({kind}, line {start}): {n} resolved caller(s)"
            if callers:
                line += ": " + "; ".join(f"{cq} ({cp}:{cl}{', uncertain' if doubt else ''})" for cq, cp, cl, doubt in callers)
                if n > len(callers):
                    line += f"; +{n - len(callers)} more"
            out.append(line)
    return out


def graph_file(db: str) -> str:
    """The graph's file for the index's ``db``, found as code_intel.freshness.revisions.graph_dir finds it but
    without importing code_intel: in ``graphs/<rev>/`` when ``CURRENT`` names a revision that exists, else beside
    ``db`` (a legacy state directory, or a ``db`` inside a revision)."""
    folder = os.path.dirname(db)
    try:
        with open(os.path.join(folder, "CURRENT"), encoding="utf-8") as fh:
            rev = os.path.join(folder, "graphs", str(json.load(fh)["rev"]))
        if os.path.isdir(rev):
            folder = rev
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return os.path.join(folder, "graph.db")


def link_beside(index_path: str, lock: str) -> str:
    """The first link that could lead a write beside the index elsewhere, else "": as
    code_intel.freshness.revisions.refuse_links finds it, but without importing code_intel. In a folder that is not ours,
    which the user gave with ``--db``, only our two files are asked."""
    folder = os.path.dirname(os.path.abspath(index_path))
    if not folder.endswith(".code-intel"):
        return next(filter(os.path.islink, (index_path, lock)), "")
    paths = (os.path.join(at, name) for at, folders, files in os.walk(folder) for name in folders + files)
    return folder if os.path.islink(folder) else next(filter(os.path.islink, paths), "")


def files_of(root: str) -> list[str]:
    """The project's files as code_intel.pipeline's scan lists them: those that git holds, and new ones that it does not ignore.
    None where git gives no answer."""
    import subprocess

    ask = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "ls-files",
        "-z",
        "--cached",
        "--others",
        "--exclude-standard",
    ]  # no program of the project's
    try:
        said = subprocess.run(ask, cwd=root, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return sorted({os.fsdecode(name) for name in said.split(b"\0") if name})


def with_endings(names: list[str], endings: list[str] | None) -> list[str]:
    """Those that a question waits for: also each without an ending, since only its first line says what it is."""
    return names if endings is None else [name for name in names if os.path.splitext(name)[1] in {"", *endings}]


def names_digest(names: list[str]) -> str:
    import hashlib

    return hashlib.sha256(b"\0".join(map(os.fsencode, names))).hexdigest()


def hold(lock: str) -> int | None:
    """The lock of the update, or None while another one has it. The system keeps it for as long as a process has the file open,
    and gives it back however that one ends, so nobody has to find out whether an update is still alive."""
    import fcntl  # as the other imports in here: only an update needs it, and the hook starts for each Grep

    held = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(held)
        return None
    return held


def _begin(command: list[str], held: int, folder: str) -> subprocess.Popen[bytes]:
    """Start the update and give it the lock."""
    import subprocess

    os.ftruncate(held, 0)
    nowhere = subprocess.DEVNULL
    return subprocess.Popen(command, stdin=nowhere, stdout=nowhere, stderr=nowhere, start_new_session=True, cwd=folder, pass_fds=(held,))


def bring_up_to_date(idx: Index, index_path: str, wait_s: float | None = None) -> bool:
    """Have the graph and this index brought up to date with the files, and wait. Whether they are. One that takes longer goes on
    for the next Grep, and Greps that run together share one."""
    lock = os.path.splitext(index_path)[0] + ".refreshing"
    if "db" not in idx.meta or link_beside(index_path, lock):
        return False
    until = time.monotonic() + (WAIT_S if wait_s is None else wait_s)
    command = [sys.executable, "-P", "-m", "code_intel.agent.grep_index"]  # this one, never a program that a file names
    command += ["--db", idx.db, "--out", index_path]
    update, waited = None, False
    try:
        while True:
            held = hold(lock) if update is None or update.poll() is not None else None
            if held is not None:  # nobody updates: it is done, was ended before its end, or nobody has begun
                try:
                    if not Index(index_path, idx.root).behind():
                        return True
                    if waited and os.fstat(held).st_size:  # it says that it failed
                        return False
                    update = _begin(command, held, os.path.dirname(lock) or ".")
                finally:
                    os.close(held)
            waited = True
            if time.monotonic() > until:
                return False
            time.sleep(0.02)
    except OSError:
        return False


def _arguments(words: list[str]) -> tuple[list[str], list[str], bool]:
    """Patterns and operands of rg, grep or git grep, without running any of the shell input."""
    patterns: list[str] = []
    operands: list[str] = []
    numbered = False
    lines = True
    args = iter(words[2:] if words[0] == "git" else words[1:])
    for word in args:
        if word == "--":
            operands.extend(args)
            break
        if word in ("-e", "--regexp"):
            patterns.append(next(args, ""))
        elif word.startswith("--regexp="):
            patterns.append(word.partition("=")[2])
        elif word.startswith("-e") and len(word) > 2:
            patterns.append(word[2:])
        elif word in ("-f", "--file") or word.startswith(("-f", "--file=")):
            return [], [], False  # the pattern is in another file
        elif (word == "--color" and words[0] == "rg") or word in (
            "-A",
            "-B",
            "-C",
            "-m",
            "-g",
            "-t",
            "-T",
            "-j",
            "--after-context",
            "--before-context",
            "--context",
            "--max-count",
            "--glob",
            "--iglob",
            "--type",
            "--type-not",
            "--include",
            "--exclude",
            "--exclude-dir",
            "--max-depth",
            "--threads",
            "--sort",
            "--sortr",
        ):
            next(args, None)
        elif word in ("--files-with-matches", "--files-without-match", "--files-without-matches", "--count", "--quiet"):
            lines = False
        elif word in ("--line-number", "--no-line-number"):
            numbered = word == "--line-number"
        elif re.fullmatch(r"-[a-zA-Z]+", word):
            numbered |= "n" in word
            lines &= not any(c in word for c in "lcq") and (words[0] == "rg" or "L" not in word)
        elif not word.startswith("-"):
            if not patterns:
                patterns.append(word)
            else:
                operands.append(word)
    if not patterns and operands:
        patterns.append(operands.pop(0))
    return patterns, operands, numbered and lines


def _commands(command: str) -> Iterator[str]:
    """Leave here-document data, including any unmatched quotes, out of the shell input."""
    lines = iter(command.splitlines(keepends=True))
    for line in lines:
        yield line
        for marker in re.finditer(r"""(?<!<)<<-?[ \t]*(['"]?)(\w+)\1""", line):
            for body in lines:
                if body.lstrip("\t").rstrip("\r\n") == marker[2]:
                    break


def _steps(command: str) -> Iterator[list[str]]:
    """Read completed steps. Neither data fed into a command nor a filter of its output is a search."""
    if "<<" in command:
        command = "".join(_commands(command))
    if '"$(' in command:
        # shlex keeps a quoted command substitution in one word. Expose its parentheses, leaving literals alone.
        command = re.sub(r"""'[^']*'|"(\$\([^"\n]*\))["]""", lambda m: m[1] or m[0], command)
    reader = shlex.shlex(command.replace("\\\n", ""), posix=True, punctuation_chars=";&|()<>\n")
    reader.whitespace, reader.whitespace_split = " \t\r", True
    words: list[str] = []
    piped = False
    try:
        for word in itertools.chain(reader, [";"]):
            if word and not word.strip("<>&") and ("<" in word or ">" in word):
                if words and words[-1].isdigit():
                    words.pop()
                next(reader, None)
                continue
            if not word or word.strip(";&|()\n"):
                words.append(word)
                continue
            if piped and not words and not word.strip():
                continue
            if not piped and words:
                while words and (
                    words[0] in ("!", "time", "command", "do", "then", "if", "else", "{") or re.match(r"[a-zA-Z_]\w*=", words[0])
                ):
                    words.pop(0)
                if words:
                    yield words
            words = []
            piped = word.strip() in ("|", "|&")
    except ValueError:
        return  # an unfinished quote in a later command


def _directory(cwd: str, path: str) -> str:
    if re.search(r"[$~*?\x60]", path) or path == "-" or (not cwd and not os.path.isabs(path)):
        return ""
    return os.path.normpath(os.path.join(cwd, path))


def _search(command: str, cwd: str, stdout: str, handler: str) -> tuple[str, str, str] | None:
    """Of several matching handlers only the first answers."""
    searches = []
    for words in _steps(command):
        folder = cwd
        if words[0] == "cd":
            cwd = _directory(cwd, words[1]) if len(words) == 2 else ""
            continue
        program = words[0]
        if words[:2] == ["git", "-C"] and words[3:4] == ["grep"]:
            program = "git-C"
            folder = _directory(cwd, words[2])
            words = ["git", *words[3:]]
        if program in ("grep", "rg", "/usr/bin/grep", "egrep", "fgrep") or words[:2] == ["git", "grep"]:
            patterns, paths, numbered = _arguments(words)
            if patterns:
                searches.append((program, folder, patterns, paths, numbered))
    if not searches or (handler and handler != searches[0][0]):
        return None
    pattern = " ".join(p for _, _, patterns, _, _ in searches for p in patterns)
    if not idents(pattern):
        return None
    _, folder, _, paths, _ = searches[0]
    names = [name.casefold() for _, _, patterns, _, numbered in searches if numbered for p in patterns for name in idents(p)]
    if not folder or not names or any(at != folder for _, at, *_ in searches):
        return pattern, folder, ""  # no line numbers, or relative paths from different folders
    if len(searches) == 1 and len(paths) == 1:
        stdout = re.sub(r"(?m)^(?=\d+:)", lambda _: paths[0] + ":", stdout)
    # Other steps may print locations too. Never execute a search pattern as a Python regex.
    hits = []
    for line in stdout.splitlines():
        if match := HIT.match(line):
            code = line[match.end() :].casefold()
            if any(name in code for name in names):
                hits.append(line)
    return pattern, folder, "\n".join(hits)


def annotate(data: dict, index_path: str, wait_s: float | None = None, handler: str = "") -> tuple[str, dict]:
    tool = data.get("tool_name")
    if tool not in ("Grep", "Bash"):
        return "", {}
    ti = data.get("tool_input") or {}
    tr = data.get("tool_response")
    if isinstance(tr, str):
        tr = {"content": tr}
    tr = tr or {}
    # realpath: on macOS /var is /private/var, and the hook's cwd and CLAUDE_PROJECT_DIR may spell it differently
    cwd = os.path.realpath(data.get("cwd") or os.getcwd())
    root = os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or cwd)
    pattern = ti.get("pattern") or ""
    if tool == "Bash":
        search = _search(ti.get("command", ""), cwd, tr.get("stdout", tr.get("content", "")), handler)
        if not search:
            return "", {}
        pattern, cwd, content = search
        tr = {"content": content, "mode": "content"}
    if not os.path.exists(index_path):
        return "", {}
    idx = Index(index_path, root)
    if idx.behind():
        if not bring_up_to_date(idx, index_path, wait_s):
            return "", {"behind": True}
        idx = Index(index_path, root)
    mode = tr.get("mode") or ti.get("output_mode") or "files_with_matches"
    il = ident_lines(idx, pattern)
    if tool == "Bash" and not il:
        return "", {}
    parts: list[str] = []
    stats: dict = {"mode": mode}
    if mode == "content" and isinstance(tr.get("content"), str):
        hl, st = hit_lines(idx, tr["content"], cwd)
        stats.update(st)
        if hl:
            parts.append("code-intel graph, per hit: the symbol it is in, and what the call on that line resolves to:")
            parts.extend(hl)
    stats["idents"] = sum(1 for x in il if x.startswith("`"))
    if il:
        parts.append(
            "code-intel graph, definitions named in the pattern and their resolved callers (calls through "
            "self, super() and subclasses included; dynamic calls may be missing):"
        )
        parts.extend(il)
    if not parts:
        return "", stats
    text = "\n".join(parts)
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 40].rsplit("\n", 1)[0] + "\n(code-intel annotations truncated)"
    return text, stats


def main(argv: list[str]) -> int:
    t0 = time.perf_counter()
    index_path = ""
    if "--index" in argv:
        index_path = os.path.expandvars(argv[argv.index("--index") + 1])
    text, stats = "", {}
    try:
        # ``setup`` leaves it out. With it a test does not depend on how fast its machine is.
        wait_s = float(argv[argv.index("--wait") + 1]) if "--wait" in argv else None
        data = json.load(sys.stdin)
        handler = argv[argv.index("--search") + 1] if "--search" in argv else ""
        text, stats = annotate(data, index_path, wait_s, handler)
        if text:
            sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}))
    except Exception as e:  # noqa: BLE001 -- a hook must never break the agent's Grep
        stats = {"error": f"{type(e).__name__}: {e}"[:200]}
    log = os.environ.get("CODE_INTEL_HOOK_LOG")
    if log:
        try:
            with open(log, "a") as fh:
                fh.write(json.dumps({"ms": round((time.perf_counter() - t0) * 1000, 2), "chars": len(text), **stats}) + "\n")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
