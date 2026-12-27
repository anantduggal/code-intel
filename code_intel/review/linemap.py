"""The textual side of a review: which lines changed, and where an unchanged line moved to.

``git diff -U0 -M`` gives every hunk exactly; from it a review knows the removed lines (base side), the added lines
(head side), and an exact base→head line map for every line outside a hunk.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.review.snapshot import OWN_DIR, WORKTREE, diff_of_open_files, git, working_files
from code_intel.review.sources import WorkingFiles, as_lines, read_listed

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    removed: dict[int, str] = field(default_factory=dict)  # base line -> text
    added: dict[int, str] = field(default_factory=dict)  # head line -> text

    def edits(self) -> Iterator[tuple[list[str], dict[int, str]]]:
        """Each edit by itself, also where lines that stay stand between two: the lines that go, and those that come in their place."""
        old, new = self.old_start, self.new_start
        while old < self.old_start + self.old_len or new < self.new_start + self.new_len:
            was, now = list[str](), dict[int, str]()
            while old in self.removed:
                was.append(self.removed[old])
                old += 1
            while new in self.added:
                now[new] = self.added[new]
                new += 1
            if was or now:
                yield was, now
            else:
                old, new = old + 1, new + 1


@dataclass
class FileDiff:
    old_path: str | None  # None for an added file
    new_path: str | None  # None for a deleted file
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.old_path is None:
            return "added"
        if self.new_path is None:
            return "deleted"
        return "renamed" if self.old_path != self.new_path else "modified"

    @property
    def removed_lines(self) -> set[int]:
        return {ln for h in self.hunks for ln in h.removed}

    @property
    def added_lines(self) -> set[int]:
        return {ln for h in self.hunks for ln in h.added}

    def map_line(self, old_line: int) -> int | None:
        """Head line of base line *old_line*, or None when that line was removed or rewritten."""
        if self.new_path is None:
            return None
        offset = 0
        for h in self.hunks:
            old_end = h.old_start + h.old_len - 1 if h.old_len else h.old_start  # -U0 pure add: old_start is the line before
            if h.old_len and h.old_start <= old_line <= old_end:
                return None
            if (h.old_len and old_line > old_end) or (not h.old_len and old_line > h.old_start):
                offset += h.new_len - h.old_len
            else:
                break
        return old_line + offset

    def hunk_for_old(self, old_line: int) -> Hunk | None:
        for h in self.hunks:
            if h.old_len and h.old_start <= old_line < h.old_start + h.old_len:
                return h
        return None


@dataclass
class Diff:
    base: str
    head: str
    files: list[FileDiff] = field(default_factory=list)

    def by_new(self) -> dict[str, FileDiff]:
        return {f.new_path: f for f in self.files if f.new_path}

    def by_old(self) -> dict[str, FileDiff]:
        return {f.old_path: f for f in self.files if f.old_path}

    def changed_paths(self) -> set[str]:
        return {p for f in self.files for p in (f.old_path, f.new_path) if p}

    def map_line(self, old_path: str, old_line: int) -> tuple[str | None, int | None]:
        """(head path, head line) of a base location; an untouched file maps to itself."""
        fd = self.by_old().get(old_path)
        if fd is None:
            return old_path, old_line
        return fd.new_path, fd.map_line(old_line)


def _quote(p: str) -> str:
    """A path as git writes it: in quotes, byte by byte, when it has anything but plain characters."""
    short = dict(zip(b'\a\b\t\n\v\f\r"\\', 'abtnvfr"\\', strict=True))
    out = "".join(f"\\{short[b]}" if b in short else chr(b) if 32 <= b < 127 else f"\\{b:03o}" for b in p.encode())
    return p if out == p else f'"{out}"'


def _unquote(p: str) -> str:
    """The path that git wrote so. Bytes that are no UTF-8 are written out, ``caf\\xe9.py``: a path goes to terminals, files and models, which
    take none of these, and no graph has such a file on a Mac. What the change says of it is reviewed from the diff."""
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1").decode("utf-8", "backslashreplace")
    return p


_BOTH = re.compile(r'''("a/(?:[^"\\]|\\.)*"|a/.+?) ("b/(?:[^"\\]|\\.)*"|b/.+)$''')


def named(both: str) -> tuple[str | None, str | None]:
    """The two names of a file in ``diff --git a/.. b/..``. Of a file that did not move they are the same, so a name with " b/" in it is read, too."""
    name = both[2 : 2 + (len(both) - 5) // 2]
    if both == f"a/{name} b/{name}":
        return name, name
    m = _BOTH.match(both)
    return (_unquote(m[1]).removeprefix("a/"), _unquote(m[2]).removeprefix("b/")) if m else (None, None)


def parse_unified(text: str, base: str = "", head: str = "") -> Diff:
    """Parse ``git diff -U0`` output (also handles regular unified diffs)."""
    diff = Diff(base, head)
    cur: FileDiff | None = None
    hunk: Hunk | None = None
    old_no = new_no = 0
    for raw in as_lines(text):
        if raw.startswith("diff --git "):
            cur = FileDiff(old_path=None, new_path=None)
            diff.files.append(cur)
            hunk = None
            cur.old_path, cur.new_path = named(raw[len("diff --git "):])
            continue
        if cur is None:
            continue
        if hunk is None or raw[:1] not in ("+", "-", " ", "\\"):
            if raw.startswith("new file mode"):
                cur.old_path = None
                continue
            if raw.startswith("deleted file mode"):
                cur.new_path = None
                continue
            if raw.startswith("rename from "):
                cur.old_path = _unquote(raw[len("rename from "):])
                continue
            if raw.startswith("rename to "):
                cur.new_path = _unquote(raw[len("rename to "):])
                continue
        if raw.startswith("--- ") and hunk is None:
            p = _unquote(raw[4:].rstrip("\t"))
            cur.old_path = None if p == "/dev/null" else (p.removeprefix("a/"))
            continue
        if raw.startswith("+++ ") and hunk is None:
            p = _unquote(raw[4:].rstrip("\t"))
            cur.new_path = None if p == "/dev/null" else (p.removeprefix("b/"))
            continue
        m = _HUNK.match(raw)
        if m:
            o, ol, n, nl = int(m.group(1)), int(m.group(2) or 1), int(m.group(3)), int(m.group(4) or 1)
            hunk = Hunk(o, ol, n, nl)
            cur.hunks.append(hunk)
            old_no, new_no = o, n
            continue
        if hunk is None:
            continue
        if raw.startswith("-"):
            hunk.removed[old_no] = raw[1:]
            old_no += 1
        elif raw.startswith("+"):
            hunk.added[new_no] = raw[1:]
            new_no += 1
        elif raw.startswith(" "):
            old_no += 1
            new_no += 1
    return diff


def git_diff(repo: Path, base_sha: str, head: str) -> Diff:
    """The diff base → head (a commit sha, or WORKTREE for the files on disk, untracked ones included)."""
    args = ["-U0", "-M", "--end-of-options", base_sha]
    text = diff_of_open_files(repo, *args) if head == WORKTREE else str(git(repo, "diff", *args, head))
    diff = parse_unified(text, base_sha, head)
    if head == WORKTREE:
        known = diff.changed_paths()
        new = [rel for rel in new_files(repo) if rel not in known]
        files = working_files(repo) if new else WorkingFiles(())
        for rel in new:
            data = read_listed(repo, rel, files)  # None: unreadable, or behind a link not to follow; it is named, not shown
            lines = as_lines(data.decode("utf-8", errors="replace")) if data is not None else []
            h = Hunk(0, 0, 1, len(lines), added={i + 1: t for i, t in enumerate(lines)})
            diff.files.append(FileDiff(None, rel, [h]))
    return diff


def new_files(repo: Path) -> list[str]:
    """The files of the working tree that git does not hold yet and does not ignore."""
    out = str(git(repo, "ls-files", "-z", "--others", "--exclude-standard"))
    return [f for f in out.split("\x00") if f and not f.startswith(OWN_DIR) and (repo / f).is_file()]


def new_file_text(name: str, data: bytes) -> str:
    """A new file as ``git diff`` writes one, with the line ends that git's own answers are read with."""
    to = _quote(f"b/{name}")
    head = f"diff --git {_quote(f'a/{name}')} {to}\nnew file mode 100644\n"
    if b"\0" in data[:8000]:  # as git tells a binary file
        return f"{head}Binary files /dev/null and {to} differ\n"
    if not data:
        return head
    *lines, last = data.decode("utf-8", errors="replace").replace("\r\n", "\n").split("\n")
    count = len(lines) + bool(last)
    end = "\t" if " " in name else ""
    body = "".join(f"+{line}\n" for line in lines) + (f"+{last}\n\\ No newline at end of file\n" if last else "")
    return f"{head}--- /dev/null\n+++ {to}{end}\n@@ -0,0 +1{f',{count}' if count > 1 else ''} @@\n{body}"


class LineIndex:
    """Sorted ranges -> owner lookups (innermost symbol containing a line)."""

    def __init__(self, spans: list[tuple[int, int, str]]):
        self.spans = sorted(spans, key=lambda s: (s[0], -s[1]))
        self.starts = [s[0] for s in self.spans]

    def owners(self, line: int) -> list[str]:
        i = bisect_right(self.starts, line)
        return [sid for (a, b, sid) in self.spans[:i] if a <= line <= b]


def diff_texts(files: dict[str, tuple[str | None, str | None]]) -> Diff:
    """A :class:`Diff` from before/after texts by path (None = absent), without git (evaluations, tests)."""
    import difflib

    chunks: list[str] = []
    for path, (old, new) in sorted(files.items()):
        a = [] if old is None else as_lines(old)
        b = [] if new is None else as_lines(new)
        chunks.append(f"diff --git a/{path} b/{path}")
        if old is None:
            chunks.append("new file mode 100644")
        if new is None:
            chunks.append("deleted file mode 100644")
        chunks.append("--- /dev/null" if old is None else f"--- a/{path}")
        chunks.append("+++ /dev/null" if new is None else f"+++ b/{path}")
        chunks.extend(list(difflib.unified_diff(a, b, n=0, lineterm=""))[2:])
    return parse_unified("\n".join(chunks) + "\n")
