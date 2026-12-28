"""The whole change for a model that reviews it: in one question where the model can hold it, else in as many as it takes.

The agent review picks the files in scope before it passes their diff to this planner:

- **Room.** What a model holds stands in ``prices.toml`` (``context``). A share of it is for the change (:data:`SHARE`); the
  rest is for what the model looks up and writes.
- **Parts.** A longer change is packed into parts of whole files, in git's order, so that a folder's files stay together. A file
  longer than a part is cut before a definition. Each part is a question of its own, and all are asked at the same time
  (:func:`code_intel.review.llm.issues_pass`). Each says which files the other parts change, and at which definitions.
- **Not written by a person.** Lock files (:data:`LOCK_FILES`) and what the project itself marks as generated
  (``linguist-generated`` in ``.gitattributes``) come last. They are read where the last part has room, and else named. A
  file's format says nothing of who wrote it: a long file of any other name is read whole.
- **A line longer than a part.** Its beginning is read, and the review names the file.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from code_intel.review.linemap import parse_unified
from code_intel.review.price import load_prices
from code_intel.review.snapshot import WORKTREE, git


def fence_for(text: str) -> str:
    """The fence around *text* in a question, longer than any that stands in it: a change of a Markdown file has one, and it would end there."""
    return "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))


#: The names of lock files, in lower case, as GitHub knows them (github-linguist).
LOCK_FILES = frozenset(tomllib.loads(Path(__file__).with_name("linguist.toml").read_text(encoding="utf-8"))["lock"])
#: One part in how many of what a model holds is for the change. A review looks up about twice as much as the change is long
#: (36 reviews of 12 changes), and keeps its question, the answers of its tools and its own text in one conversation.
SHARE = 4
CHARS_PER_TOKEN = 3  # code has more tokens than prose: a part must fit, so the count is on the safe side
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$")
_HUNK_LINES = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_START = re.compile(r"[\w@#/<]")  # how a definition starts, with its decorators, attributes and comment; a closing bracket does not


@dataclass(frozen=True)
class Patch:
    """The diff of one file, as git writes it."""

    path: str
    text: str
    old_path: str | None = field(default=None, compare=False, repr=False)
    new_path: str | None = field(default=None, compare=False, repr=False)
    has_textual_hunk: bool = field(default=False, compare=False, repr=False)


@dataclass
class Whole:
    """A change in parts: the diff of each, what each is told of the others, and the files that no part holds, with the reason."""

    parts: list[str] = field(default_factory=list)
    paths: list[list[str]] = field(default_factory=list)  # the files of each part
    others: list[str] = field(default_factory=list)  # "" when there is only one part
    unread: dict[str, str] = field(default_factory=dict)  # also those of which only the beginning is in a part


def unread_notices(unread: Mapping[str, str]) -> list[str]:
    """Disclose the files that the question builder deliberately omitted or shortened."""
    return [f"{path} was not read whole: {why}" for path, why in unread.items()]


def room(model: str) -> int:
    """The characters of a change that one question to *model* holds. A model that the list does not have holds as much as the
    smallest one there."""
    held = {name: price["context"] for name, price in load_prices().items()}
    return held.get(model, min(held.values())) * CHARS_PER_TOKEN // SHARE


def patches(diff: str) -> list[Patch]:
    """The files of a diff, in its order. Every line of a file's text starts with a sign, so this start is git's own."""
    texts = [t for t in re.split(r"(?m)^(?=diff --git )", diff) if t.strip()]
    files = [parse_unified(t).files for t in texts]
    return [
        Patch(file.new_path or file.old_path or "", text, file.old_path, file.new_path, any(h.added or h.removed for h in file.hunks))
        if (file := (parsed[0] if parsed else None)) is not None
        else Patch("", text)
        for parsed, text in zip(files, texts, strict=True)
    ]


def written_by_tools(repo: Path, head_sha: str, paths: list[str]) -> dict[str, str]:
    """Which of *paths* no person wrote, and how we know. What the project says of a file goes before its name."""
    if not paths:
        return {}
    source = [] if head_sha == WORKTREE else [f"--source={head_sha}"]
    names = "\0".join(paths) + "\0"
    try:
        said = str(git(repo, "check-attr", *source, "-z", "--stdin", "linguist-generated", stdin=names))
    except RuntimeError:  # a git before 2.40 reads the checkout's attributes only
        said = str(git(repo, "check-attr", "-z", "--stdin", "linguist-generated", stdin=names))
    fields = said.split("\0")
    marked = dict(zip(fields[0::3], fields[2::3], strict=False))
    out = {}
    for path in paths:
        mark = marked.get(path, "unspecified")
        if mark in ("set", "true"):
            out[path] = "generated, as the project's .gitattributes says"
        elif mark == "unspecified" and PurePosixPath(path).name.lower() in LOCK_FILES:
            out[path] = "a lock file"
    return out


def patch_attributes(repo: Path, base: str, head: str, files: Sequence[Patch]) -> tuple[dict[str, str], dict[str, str]]:
    """Generated and lock names on each side of a move or deletion."""
    before = written_by_tools(repo, base, [file.old_path for file in files if file.old_path and file.old_path != file.new_path])
    after = written_by_tools(repo, head, [file.path for file in files])
    return before, after


def split(
    repo: Path,
    head_sha: str,
    diff: str,
    size: int,
    opens_files: bool = False,
    *,
    tools: Mapping[str, str] | None = None,
    describe: bool = True,
) -> Whole:
    """*diff* in parts of at most *size* characters. *opens_files*: the model that gets them can read the repository."""
    files = patches(diff)
    if tools is None:
        tools = written_by_tools(repo, head_sha, [f.path for f in files])
    out = Whole()
    last = size  # the characters in the part that is being filled; full before the first one
    for file in files:
        if file.path in tools:
            continue
        for text in cut_file(file.text, size):
            if len(text) > size:  # one line is longer than all that a question holds
                text = text[: size - 80] + "\n\\ this line goes on, and is not shown here to its end\n"
                out.unread[file.path] = "a line of it is longer than a question holds: only its beginning was read"
            if last + len(text) > size:
                out.parts.append("")
                out.paths.append([])
                last = 0
            out.parts[-1] += text
            out.paths[-1] += [file.path] if file.path not in out.paths[-1] else []
            last += len(text)
    for file in sorted((f for f in files if f.path in tools), key=lambda f: len(f.text)):
        if not out.parts and len(file.text) <= size:  # nothing else changed: then these files are the change
            out.parts, out.paths, last = [""], [[]], 0
        if last + len(file.text) <= size:
            out.parts[-1] += file.text
            out.paths[-1].append(file.path)
            last += len(file.text)
        else:
            out.unread[file.path] = tools[file.path]
    out.others = (
        [_others(files, tools, out, n, opens_files) for n in range(len(out.parts))]
        if describe and len(out.parts) > 1
        else [""] * len(out.parts)
    )
    return out


def side_by_side(
    repo: Path,
    head_sha: str,
    diff: str,
    count: int,
    aside: Mapping[str, Mapping[str, int]],
    most: int,
    *,
    tools: Mapping[str, str] | None = None,
    describe: bool = True,
    exact: bool = False,
) -> Whole:
    """*diff* in at most *count* parts of about the same length, for as many readers who can open the project. Files that lie beside each other stay together, in git's
    order. *aside*: the files that belong to others, a test or a page of the docs, each with how much it has to do with each file: it goes where the code is that it
    is about, or else where there is most room. What no person wrote comes last, and only where a part has at most *most* characters with it."""
    files = patches(diff)
    if tools is None:
        tools = written_by_tools(repo, head_sha, [f.path for f in files])
    own = [f for f in files if f.path not in tools and f.path not in aside] or [f for f in files if f.path not in tools]
    size = sum(len(f.text) for f in own) // count + 1
    edit_room = size if exact else None
    while len(held := _filled(own, size, edit_room=edit_room)) > count:
        size += size // 20 + 1
    lengths = [sum(len(text) for _, text in part) for part in held]
    rest = sorted((f for f in files if f not in own), key=lambda f: (f.path in tools, -len(f.text)))
    out, full = Whole(), sum(len(f.text) for f in files if f.path not in tools) * 3 // 2 // count  # no part gets all of the tests
    for file in rest:
        near = aside.get(file.path, {})
        links = [sum(near.get(path, 0) for path in {path for path, _ in part}) for part in held]
        n = min(range(len(held)), key=lambda n: (lengths[n] + len(file.text) > full, -links[n], lengths[n]))
        if file.path in tools and lengths[n] + len(file.text) > most:
            out.unread[file.path] = tools[file.path]
            continue
        held[n].append((file.path, file.text))
        lengths[n] += len(file.text)
    order = {file.path: n for n, file in enumerate(files)}
    for part in held:
        part.sort(key=lambda one: order[one[0]])  # the pieces of one file keep their order
    if edit_room is not None:
        _join_parts_without_textual_edits(held)
    for part in held:
        out.parts.append("".join(text for _, text in part))
        out.paths.append(list(dict.fromkeys(path for path, _ in part)))
    out.others = [_others(files, tools, out, n, True) for n in range(len(held))] if describe and len(held) > 1 else [""] * len(held)
    return out


def _has_textual_change(text: str) -> bool:
    return any(file.has_textual_hunk for file in patches(text))


def _join_parts_without_textual_edits(parts: list[list[tuple[str, str]]]) -> None:
    """Keep metadata-only changes with the nearest part that has textual edits."""
    combined: list[list[tuple[str, str]]] = []
    leading: list[tuple[str, str]] = []
    for part in parts:
        if any(_has_textual_change(text) for _, text in part):
            combined.append(leading + part)
            leading = []
        elif combined:
            combined[-1].extend(part)
        else:
            leading.extend(part)
    parts[:] = combined or ([leading] if leading else [])


def _filled(files: Sequence[Patch], size: int, *, edit_room: int | None = None) -> list[list[tuple[str, str]]]:
    """The files in parts of at most *size* characters, one after the other; a file that is longer is cut. A single line that is longer stands whole."""
    out, last = list[list[tuple[str, str]]](), size
    for file in files:
        for text in cut_file(file.text, size, edit_room=edit_room):
            if last + len(text) > size:
                out.append([])
                last = 0
            out[-1].append((file.path, text))
            last += len(text)
    return out


def about(diff: str, paths: set[str], size: int) -> str:
    """*diff* for a model that checks what was said of *paths*: all of it where it fits in *size* characters; else the files of
    *paths* first, then as many others as fit whole, and the names of the rest."""
    if len(diff) <= size:
        return diff
    out, held, missing = [], 0, []
    for file in sorted(patches(diff), key=lambda f: (f.path not in paths, len(f.text))):
        for text in cut_file(file.text, size) if file.path in paths else [file.text]:
            if held + len(text) <= size:
                out.append(text)
                held += len(text)
            elif file.path not in missing:
                missing.append(file.path)
    return "".join(out) + "".join(f"# not shown here, or not all of it: {path}\n" for path in missing)


def lines_in(part: str, path: str) -> str:
    """The lines of the changed file *path* that *part* shows, first to last; of a deleted file those that it had."""
    hunks = [m for file in patches(part) if file.path == path for row in _rows(file.text) if (m := _HUNK_LINES.match(row))]
    if not hunks:
        return ""
    gone = all(m[3] == "0" for m in hunks)
    first, count = (1, 2) if gone else (3, 4)
    last = int(hunks[-1][first]) + max(int(hunks[-1][count] or 1), 1) - 1
    return f"{hunks[0][first]}-{last}" + (" as it was before" if gone else "")


def _others(files: list[Patch], tools: Mapping[str, str], whole: Whole, n: int, opens_files: bool) -> str:
    """What part *n* is told of the rest: every other file, how much of it changes, and at which definitions; and of a file
    that is cut, which of its lines the other parts hold."""
    paths = whole.paths
    lines = [
        f"## The other parts of this change\nThis is part {n + 1} of {len(paths)} of one change. The parts are reviewed at the same "
        "time, each by itself. The other ones change the files below, at the places named"
        + ("; you can open them as they are after the change" if opens_files else "")
        + ". A problem between this part and another one is yours to report."
    ]
    texts = dict[str, str]()  # a file of a very large change comes in pieces, each as a diff of its own
    for file in files:
        texts[file.path] = texts.get(file.path, "") + file.text
    for file in [Patch(path, text) for path, text in texts.items()]:
        if file.path in tools:
            continue
        if file.path in paths[n]:
            rest = [lines_in(part, file.path) for k, part in enumerate(whole.parts) if k != n and file.path in paths[k]]
            lines += [f"- {file.path} goes on in the other parts, at its lines {', '.join(rest)}"] if rest else []
            continue
        rows = _rows(file.text)
        hunks = [m for row in rows if (m := HUNK.match(row))]
        places = list(dict.fromkeys(place for m in hunks if (place := " ".join(m[3].split())[:80])))
        added, gone = (sum(row.startswith(sign) and not row.startswith(sign * 3) for row in rows) for sign in "+-")
        lines.append(f"- {file.path} (+{added} -{gone})" + (f": {'; '.join(places)}" if places else ""))
    return "\n".join(lines)


def cut_file(text: str, size: int, *, edit_room: int | None = None) -> list[str]:
    """One file's diff in pieces of at most *size* characters, each with the file's head: whole hunks, and a hunk that is longer than
    a piece cut before a definition."""
    if len(text) <= size:
        return [text]
    head, *hunks = re.split(r"(?m)^(?=@@ )", text)
    out, piece = [], head
    for hunk in (part for h in hunks for part in _cut(h, max(size - len(head), 1), edit_room=edit_room)):
        if piece != head and len(piece) + len(hunk) > size:
            out.append(piece)
            piece = head
        piece += hunk
    return [*out, piece]


def _rows(text: str) -> list[str]:
    """The lines of a diff with their ends. Only a line feed ends one: Python's ``splitlines`` also cuts at a form feed and others."""
    return [row for row in re.split(r"(?<=\n)", text) if row]


def _as_hunk(old: int, new: int, place: str, rows: list[str]) -> str:
    olds, news = (sum(row[:1] in (sign, " ") for row in rows) for sign in "-+")
    return f"@@ -{old},{olds} +{new},{news} @@{place}\n" + "".join(rows)


def _cut(hunk: str, size: int, *, edit_room: int | None = None) -> list[str]:
    """A hunk in hunks of at most *size* characters (a single longer line stays whole), with line numbers that are right."""
    first, *rows = _rows(hunk)
    m = HUNK.match(first)
    if len(hunk) <= size or m is None:
        return [hunk]
    old, new, out = int(m[1]), int(m[2]), []
    while rows:
        place = "" if out else m[3]
        n = _best_cut(rows, size - len(f"@@ -{old},{len(rows)} +{new},{len(rows)} @@{place}\n"))  # as long as its first line can be
        if edit_room is not None and n < len(rows):
            n = _between_edits(rows, n, edit_room)
        taken, rows = rows[:n], rows[n:]
        out.append(_as_hunk(old, new, place, taken))
        old += sum(row[:1] in ("-", " ") for row in taken)
        new += sum(row[:1] in ("+", " ") for row in taken)
    return out


def _between_edits(rows: list[str], cut: int, room: int) -> int:
    """Keep a replacement together when it fits into one reader's share."""
    if rows[cut].startswith("\\"):
        cut += 1  # the no-newline marker belongs to the preceding row
    first = end = cut
    while first > 0 and rows[first - 1][:1] in ("-", "+", "\\"):
        first -= 1
    while end < len(rows) and rows[end][:1] in ("-", "+", "\\"):
        end += 1
    edit = rows[first:end]
    return (first or end) if {"-", "+"} <= {row[:1] for row in edit} and sum(map(len, edit)) <= room else cut


def _best_cut(rows: list[str], size: int) -> int:
    """How many of *rows* fit in *size* characters, cut before the outermost definition in the second half of that room; at least
    one row."""
    held = fits = half = 0
    for row in rows:
        held += len(row)
        if held > size and fits:
            break
        fits += 1
        half += held <= size // 2
    if fits == len(rows):
        return fits
    best, depth = fits, None
    for n in range(max(half, 1), fits + 1):
        code = rows[n][1:].rstrip()
        indent = len(code) - len(code.lstrip())
        if code and not rows[n - 1][1:].strip() and _START.match(code.lstrip()) and (depth is None or indent <= depth):
            best, depth = n, indent
    return best
