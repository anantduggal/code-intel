"""The pull request as the model gets it.

It has what a reviewer has who sees a pull request and not the project: what its author says, the diff, and the code around each change, but for a part of a large
change, of which the agent opens that code itself; without a graph the changed files, whole. No finding of code-intel is in it: what the program noticed stands
below (:mod:`code_intel.review.one_reader`)."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property, partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from code_intel.advanced.budget import estimate_tokens_for_chars
from code_intel.review import cited
from code_intel.review.checks import is_test_path
from code_intel.review.llm import _issue_row, issues_prompt
from code_intel.review.snapshot import tracked_at
from code_intel.review.sources import WORKTREE, read_blob, read_listed
from code_intel.review.whole import (
    CHARS_PER_TOKEN,
    HUNK,
    LOCK_FILES,
    Patch,
    Whole,
    _has_textual_change,
    patches,
    room,
    side_by_side,
    split,
    written_by_tools,
)
from code_intel.skills.install import front_matter
from pipeline.doc_paths import is_docs
from pipeline.frameworks.context import language_for_path
from pipeline.test_paths import is_python_test
from pipeline.test_paths import is_test_path as is_language_test

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.model import Report


@dataclass
class Questions:
    texts: list[str]  # one, or one for each part of a change that the model cannot hold in one (:func:`code_intel.review.whole.split`)
    whole: Whole = field(default_factory=Whole)  # those parts, and the files whose change is in none, or not all of it


#: Tokens of a change, with the code around it, up to which one reader with the graph gets it whole, and in how many parts a longer one is read at most.
#: Each reader may read as much, whatever the length of what stands in front of him: a change of 100 lines left 69,000 tokens to look around with, one of 1,800 lines 40,000, and
#: whoever had the long one named as many bugs as who had the short one (ten reviews of ten changes). So each part gets the room of a review of its own.
ONE_READER, MOST_READERS = 22_000, 3


@dataclass
class _ScopeFiles:
    paths: Callable[[], Collection[str]]
    source: Callable[[str], bytes | None]

    @cached_property
    def code_folders(self) -> set[str]:
        folders: set[str] = set()
        for path in self.paths():
            folder = path.rpartition("/")[0]
            if folder and folder not in folders and language_for_path(path) and not _is_test_change(path, tuple(folder.split("/"))):
                folders.add(folder)
        return folders


def scope_files(repo: Path, report: Report) -> tuple[_ScopeFiles, _ScopeFiles]:
    """Use the two reviewed versions' file lists and source, including when the graphs came from cache."""
    if (ctx := report.context) is not None:
        return _ScopeFiles(lambda: ctx.base.files, ctx.base.source), _ScopeFiles(lambda: ctx.head.files, ctx.head.source)

    def at(sha: str) -> _ScopeFiles:
        paths = partial(tracked_at, repo, sha)
        if sha == WORKTREE:
            files = frozenset(paths())
            return _ScopeFiles(lambda: files, lambda name: read_listed(repo, name, files))
        return _ScopeFiles(paths, partial(read_blob, repo, sha))

    return at(report.base_sha), at(report.head_sha)


def scoped_patches(
    files: Sequence[Patch],
    before: Mapping[str, str],
    after: Mapping[str, str],
    layout: Collection[str] = (),
    *,
    source: tuple[_ScopeFiles, _ScopeFiles] | None = None,
) -> tuple[str, dict[str, str]]:
    """A move stays in scope when either side belongs to the review."""
    kept: list[Patch] = []
    omitted: dict[str, str] = {}
    base, head = source or (None, None)
    for file in files:
        new = _scope_reason(file.new_path, after, head) if file.new_path is not None else None
        old = new
        if file.old_path is not None and (file.old_path != file.new_path or (new == "documentation" and file.old_path.endswith(".md"))):
            old = _scope_reason(file.old_path, before, base)
        if file.old_path is None:
            old = new
        if file.new_path is None:
            new = old
        if old and new:
            omitted[file.path] = new
        elif file.old_path == file.new_path and file.path in layout:
            omitted[file.path] = "layout-only"
        else:
            kept.append(file)
    return ("".join(file.text for file in kept) if any(file.has_textual_hunk for file in kept) else ""), omitted


def _scope_reason(name: str, tools: Mapping[str, str], side: _ScopeFiles | None = None) -> str | None:
    path = PurePosixPath(name)
    if path.name.lower() in LOCK_FILES:
        return "lock"
    if name in tools:
        return "generated"
    if path.suffix == ".snap" or "__snapshots__" in path.parts[:-1]:
        return "test"
    if path.suffix == ".md" and side is not None and not is_docs(path.stem.upper()):
        folder = path.parent
        if {"doc", "docs"}.isdisjoint(part.lower() for part in folder.parts) and (
            str(folder) in side.code_folders or str(folder.parent) in side.code_folders
        ):
            return None
        # The Agent Skills format uses both keys in its leading YAML block.
        # https://agentskills.io/specification#frontmatter
        raw = side.source(name) or b""
        if raw.startswith((b"---\n", b"---\r\n")):
            meta = front_matter(raw.decode("utf-8", errors="replace").replace("\r\n", "\n"))
            if {"name", "description"} <= meta.keys():
                return None
    if path.suffix == ".mdx" or is_docs(path.stem if path.suffix == ".txt" else name):
        return "documentation"
    return "test" if _is_test_change(name, path.parts[:-1]) else None


def _is_test_change(name: str, folders: tuple[str, ...]) -> bool:
    language = language_for_path(name)
    if language is None:
        return any(folder in {"test", "tests", "__tests__", "testdata"} for folder in folders)
    if "testdata" in folders:
        return True
    return is_python_test(name) if language == "python" else is_language_test(name)


def questions(
    repo: Path,
    report: Report,
    change: str,
    says: str,
    model: str,
    *,
    filtered: bool = False,
    tools: Mapping[str, str] | None = None,
    readers: int | None = None,
) -> Questions:
    """*change*: the text of the diff. *says*: what its author writes about it. Below the diff stands of each changed file the code around
    what is changed (:func:`near_the_change`), for the agent can open the rest, and of a large change each agent gets a part. Where there is no graph to ask, the files
    stand there whole, the shortest first, as many as there is room for."""
    if tools is None:
        tools = written_by_tools(repo, report.head_sha, [file.path for file in patches(change)])
    whole = split(repo, report.head_sha, change, room(model), tools=tools)
    ctx = report.context
    whole, around = _more_readers(repo, report, change, says, model, whole, tools, filtered=filtered)
    if readers is not None and (len(whole.parts) != readers or any(not _has_textual_change(part) for part in whole.parts)):
        aside = _aside(ctx) if ctx is not None else {}
        divided = side_by_side(repo, report.head_sha, change, readers, aside, ONE_READER * CHARS_PER_TOKEN, tools=tools, exact=True)
        if len(divided.parts) != 1 or len(whole.parts) != 1:
            whole, around = divided, None
    return _questions(repo, report, whole, says, model, filtered=filtered, tools=tools, around=around)


def reader_count(repo: Path, report: Report, change: str, says: str, model: str, tools: Mapping[str, str]) -> int:
    """Count the readers of today's unfiltered change without formatting any question."""
    whole = split(repo, report.head_sha, change, room(model), tools=tools, describe=False)
    whole, _ = _more_readers(repo, report, change, says, model, whole, tools, describe=False)
    return len(whole.parts)


def _more_readers(
    repo: Path,
    report: Report,
    change: str,
    says: str,
    model: str,
    whole: Whole,
    tools: Mapping[str, str],
    *,
    filtered: bool = False,
    describe: bool = True,
) -> tuple[Whole, NearChange | None]:
    if (ctx := report.context) is None or len(whole.parts) != 1 or not whole.unread.keys().isdisjoint(whole.paths[0]):
        return whole, None
    part = whole.parts[0]
    shown = _numbered_size(part)
    around = _near_plan(ctx, [path for path in whole.paths[0] if path not in tools], room(model) - shown)
    # The formatter keeps one newline between the diff, optional part description, and the source around it.
    others = whole.others[0]
    question_size = len(_intro(says, filtered)) + shown + (len(others) + 1 if others else 0) + 1 + around.size
    generated_size = _numbered_size("".join(file.text for file in patches(part) if file.path in tools))
    tokens = estimate_tokens_for_chars(question_size) - estimate_tokens_for_chars(len(says) + generated_size)
    count = min(math.ceil(tokens / ONE_READER), MOST_READERS)
    if count < 2:
        return whole, around
    return side_by_side(
        repo, report.head_sha, change, count, _aside(ctx), ONE_READER * CHARS_PER_TOKEN, tools=tools, describe=describe
    ), None


def on_one_line(text: str, paths: Iterable[str]) -> str:
    """The *text* of a question with these names of files, each on one line."""
    for path in paths:
        text = text.replace(path, path.replace("\n", "␤").replace("\r", "␍")) if "\n" in path or "\r" in path else text
    return text


def _aside(ctx: Context) -> dict[str, dict[str, int]]:
    """The changed tests and pages of the docs, each with how many links it has to each other file of the change."""
    changed = [path for one in ctx.diff.files if (path := one.new_path or one.old_path)]
    out = {path: Counter[str]() for path in changed if is_test_path(path) or is_docs(path)}
    for path in changed:
        for node in ctx.hix.by_file.get(path, ()) if path not in out else ():
            for edge in ctx.hix.used_by(node.id):
                if (who := ctx.hix.file_of(edge.source_id)) in out:
                    out[who][path] += 1
    return {path: dict(found) for path, found in out.items()}


def _intro(says: str, filtered: bool) -> str:
    said = f"{issues_prompt(facts=False, form='brief')}\n\n## What the author says\n{says.strip() or '(nothing)'}\n"
    focus = (
        "Review the code and settings changes below, with tests, documentation, lockfiles, and generated files left out.\n"
        if filtered
        else ""
    )
    return said + "\n## The diff\n" + focus


def _questions(
    repo: Path,
    report: Report,
    whole: Whole,
    says: str,
    model: str,
    *,
    filtered: bool = False,
    tools: Mapping[str, str] | None = None,
    around: NearChange | None = None,
) -> Questions:
    lines_of = cited.sides(report, repo)
    intro = _intro(says, filtered)
    out = Questions([], whole)
    if tools is None:
        tools = written_by_tools(repo, report.head_sha, [path for paths in whole.paths for path in paths])
    for diff, paths, others in zip(whole.parts, whole.paths, whole.others, strict=True):
        shown = numbered(diff)
        text = intro + shown + (f"\n{others}" if others else "") + "\n"
        if report.context is not None:
            if len(whole.parts) == 1:
                plan = (
                    around
                    if around is not None
                    else _near_plan(report.context, [path for path in paths if path not in tools], room(model) - len(shown))
                )
                text += plan.render()
            out.texts.append(text)
            continue
        files = {path: _numbered(lines) for path in paths if path not in tools and _is_text(lines := lines_of("head", path))}
        left = room(model) - len(diff)
        for path, code in sorted(files.items(), key=lambda one: len(one[1])):
            if len(code) <= left:
                left -= len(code)
                text += f"\n## {path}, whole, after the change\n{code}\n"
        out.texts.append(text)
    named = {path for paths in whole.paths for path in paths}
    out.texts = [on_one_line(text, named) for text in out.texts]
    return out


LONGEST = 150  # lines of a function that stands whole around a change; of a longer one those next to the change
AROUND = 40  # lines to either side there, and
AROUND_TEXT = 12  # where no symbol of the graph is around, as in a settings file
MOST_AROUND = 100_000  # characters for all of it: the reader needs room to look


def _numbering(diff: str) -> Iterator[tuple[str, str]]:
    inside, old, new = False, 0, 0
    for row in diff.split("\n"):
        prefix = ""
        if hunk := HUNK.match(row):
            inside, old, new = True, int(hunk[1]), int(hunk[2])
        elif row.startswith("diff --git "):
            inside = False
        elif inside and row[:1] == "-":
            prefix, old = f"-b{old} | ", old + 1
        elif inside and row[:1] in ("+", " "):
            prefix, old, new = f"{row[0]}{new} | ", old + (row[0] == " "), new + 1
        yield row, prefix


def numbered(diff: str) -> str:
    """The diff with the number of each line in front, with b for lines on the old side."""
    return "\n".join(prefix + row[1:] if prefix else row for row, prefix in _numbering(diff))


def _numbered_size(diff: str) -> int:
    return sum(len(row) + (len(prefix) - 1 if prefix else 0) + 1 for row, prefix in _numbering(diff)) - 1


@dataclass(frozen=True)
class NearBlock:
    header: str
    lines: list[str]
    numbers: list[int]
    size: int

    def render(self) -> str:
        rows, last = list[str](), 0
        for n in self.numbers:
            if n > last + 1:
                rows.append("...")
            rows.append(f"{n} | {self.lines[n - 1]}")
            last = n
        if last < len(self.lines):
            rows.append("...")
        return self.header + "\n".join(rows) + "\n"


@dataclass(frozen=True)
class NearChange:
    blocks: list[NearBlock]
    missing: str

    @property
    def size(self) -> int:
        return sum(block.size for block in self.blocks) + len(self.missing)

    def render(self) -> str:
        return "".join(block.render() for block in self.blocks) + self.missing


def near_the_change(ctx: Context, paths: Sequence[str], most: int = MOST_AROUND) -> str:
    """The source around a diff, without the lines the diff already contains."""
    return _near_plan(ctx, paths, most).render()


def _near_plan(ctx: Context, paths: Sequence[str], most: int) -> NearChange:
    """Select the source around a diff using the same character lengths used to render it."""
    out: dict[str, NearBlock] = {}
    changed = ctx.diff.by_new()
    for path in paths:
        one = changed.get(path)
        lines = ctx.hix.snap.lines(path) if one is not None and one.old_path is not None else []
        if one is None or not _is_text(lines):
            continue
        in_diff = {n for hunk in one.hunks for n in range(hunk.new_start, hunk.new_start + hunk.new_len)}
        shown = {n for hunk in one.hunks for at in (hunk.added or (hunk.new_start,)) for n in _around(ctx, path, at) if 0 < n <= len(lines)}
        if shown <= in_diff:
            continue
        numbers = sorted(shown)
        header = f"\n## {path}, the code around the change, after it\n"
        gaps = sum(n > last + 1 for last, n in zip([0, *numbers], numbers))
        gaps += numbers[-1] < len(lines)
        size = len(header) + sum(len(str(n)) + 4 + len(lines[n - 1]) for n in numbers) + gaps * len("...\n")
        out[path] = NearBlock(header, lines, numbers, size)
    held, cap = 0, min(most, MOST_AROUND)
    left = set()
    for path in sorted(out, key=lambda path: out[path].size):
        if (held := held + out[path].size) > cap:
            left.add(path)
    missing = f"\n## No room for the code around the changes in\n{', '.join(path for path in out if path in left)}\n" if left else ""
    return NearChange([block for path, block in out.items() if path not in left], missing)


def _around(ctx: Context, path: str, line: int) -> Iterable[int]:
    """The lines of the function around the *line*, or of what else of the graph is around it, with the line that opens its class."""
    around = [(first, last, node) for first, last, node in ctx.hix.spans_in(path) if first <= line <= last]
    inner = min([one for one in around if one[2].kind in cited.RUN] or around, key=lambda one: one[1] - one[0], default=None)
    if inner is None:
        return range(line - AROUND_TEXT, line + AROUND_TEXT + 1)
    first, last, _ = inner
    opens = {outer for outer, end, _node in around if outer < first and end >= last}
    if last - first < LONGEST:
        return {*opens, *range(first, last + 1)}
    return {*opens, *range(first, first + 5), *range(max(first, line - AROUND), min(last, line + AROUND) + 1)}


def _numbered(lines: list[str]) -> str:
    return "\n".join(f"{n} | {line}" for n, line in enumerate(lines, 1))


def _is_text(lines: list[str]) -> bool:
    return bool(lines) and not any("\0" in line for line in lines)


#: Where a point has its sentence (:func:`code_intel.review.llm._issue_row`).
SENTENCE = ("what", "title", "body", "description", "message", "explanation")


def claim_of(row: dict[str, Any], lines_of: Callable[[str, str], list[str]]) -> dict[str, Any] | None:
    """One point as the review has it. Whatever the model wrote where words or a number belong is text here, and a row without a sentence is told by all that
    it says: so no point is lost for its form. None for a row that says nothing."""
    cites = row.get("evidence")
    said = {key: as_words(value) for key, value in row.items() if key != "evidence"}
    claim = cited.placed(_issue_row(said | {"evidence": cites if isinstance(cites, list) else []}), lines_of)
    claim["what"] = str(claim["what"] or "; ".join(f"{key}: {value}" for key, value in said.items() if value not in (None, "")))
    return claim if claim["what"] else None


def as_words(value: object) -> str | float | None:
    """A value of an answer as words. A number, true, false and none stay, but for a number that is no line and no grade: JSON has them without an end."""
    if value is None or isinstance(value, str | int) or (isinstance(value, float) and math.isfinite(value)):
        return value
    if isinstance(value, dict):
        return "; ".join(f"{key}: {as_words(one)}" for key, one in value.items())
    return " ".join(str(as_words(one)) for one in value) if isinstance(value, list) else str(value)
