"""The first step of a review: a model reads the pull request alone.

It has what a reviewer has who sees a pull request and not the project: what its author says, the diff, and the changed files, whole. Nothing that
code-intel knows is in its question, so a review is never worse for having the code graph: what this step finds stays, and the graph adds what
cannot be seen from here (:mod:`code_intel.review.flows`). It needs no graph, so it is asked at once, while the graph is built."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.advanced.budget import estimate_tokens
from code_intel.review import cited
from code_intel.review.after import one_list
from code_intel.review.checks import is_test_path
from code_intel.review.issues import Issue, as_said
from code_intel.review.llm import _answer_rows, _ask, _issue_row, _readable, issues_prompt
from code_intel.review.whole import CHARS_PER_TOKEN, HUNK, Whole, patches, room, side_by_side, split, written_by_tools
from pipeline.doc_paths import is_docs

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.model import Report


@dataclass
class Questions:
    texts: list[str]  # one, or one for each part of a change that the model cannot hold in one (:func:`code_intel.review.whole.split`)
    whole: Whole = field(default_factory=Whole)  # those parts, and the files whose change is in none, or not all of it
    shown: set[str] = field(default_factory=set)  # the files that stand in them whole


#: Tokens of a change, with the code around it, up to which one reader with the graph gets it whole, and in how many parts a longer one is read at most.
#: Each reader may read as much, whatever the length of what stands in front of him: a change of 100 lines left 69,000 tokens to look around with, one of 1,800 lines 40,000, and
#: whoever had the long one named as many bugs as who had the short one (ten reviews of ten changes). So each part gets the room of a review of its own.
ONE_READER, MOST_READERS = 22_000, 3


def questions(repo: Path, report: Report, change: str, says: str, model: str, *, near: bool = False) -> Questions:
    """*change*: the text of the diff. *says*: what its author writes about it. The changed files stand below the diff, the shortest first, as many as
    there is room for. *near*, for a reader who can look at the rest himself: of each file only the code around what is changed (:func:`near_the_change`), and of a
    large change each reader gets a part."""
    whole = split(repo, report.head_sha, change, room(model))
    out = _questions(repo, report, whole, says, model, near)
    if not near or (ctx := report.context) is None or len(out.texts) != 1:
        return out
    if not whole.unread.keys().isdisjoint(
        whole.paths[0]
    ):  # one line is longer than all that a question holds: one reader gets its beginning, and that is told
        return out
    tools = written_by_tools(repo, report.head_sha, whole.paths[0])  # that no person wrote is no work for one more reader
    others = estimate_tokens(says + numbered("".join(file.text for file in patches(whole.parts[0]) if file.path in tools)))
    count = min(math.ceil((estimate_tokens(out.texts[0]) - others) / ONE_READER), MOST_READERS)
    if count < 2:
        return out
    whole = side_by_side(repo, report.head_sha, change, count, _aside(ctx), ONE_READER * CHARS_PER_TOKEN)
    return _questions(repo, report, whole, says, model, near)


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


def _questions(repo: Path, report: Report, whole: Whole, says: str, model: str, near: bool) -> Questions:
    lines_of = cited.sides(report, repo)
    said = f"{issues_prompt(facts=False, form='brief')}\n\n## What the author says\n{says.strip() or '(nothing)'}\n"
    out = Questions([], whole)
    tools = written_by_tools(repo, report.head_sha, [path for paths in whole.paths for path in paths])
    for diff, paths, others in zip(whole.parts, whole.paths, whole.others, strict=True):
        shown = numbered(diff) if near else diff
        text = "\n".join([said, f"## The diff\n{shown}", *([others] if others else []), ""])
        if near and report.context is not None:
            around = near_the_change(report.context, [path for path in paths if path not in tools], room(model) - len(shown))
            out.texts.append(
                text + (around if len(whole.parts) == 1 else "")
            )  # who reads a part of a large change opens what he needs himself
            continue
        files = {path: _numbered(lines) for path in paths if path not in tools and _is_text(lines := lines_of("head", path))}
        left = room(model) - len(diff)
        for path, code in sorted(files.items(), key=lambda one: len(one[1])):
            if len(code) <= left:
                left -= len(code)
                text += f"\n## {path}, whole, after the change\n{code}\n"
                out.shown.add(path)
        out.texts.append(text)
    named = {path for paths in whole.paths for path in paths}
    out.texts = [on_one_line(text, named) for text in out.texts]
    return out


LONGEST = 150  # lines of a function that stands whole around a change; of a longer one those next to the change
AROUND = 40  # lines to either side there, and
AROUND_TEXT = 12  # where no symbol of the graph is around, as in a settings file
MOST_AROUND = 100_000  # characters for all of it: the reader needs room to look


def numbered(diff: str) -> str:
    """The diff with the number of each line in front: in the new file, and with a b, as in an answer, in the old one."""
    out, inside, old, new = list[str](), False, 0, 0
    for row in diff.split("\n"):  # and at no other sign that a line of the project can hold
        if hunk := HUNK.match(row):
            inside, old, new = True, int(hunk[1]), int(hunk[2])
        elif row.startswith("diff --git "):
            inside = False
        elif inside and row[:1] == "-":
            row, old = f"-b{old} | {row[1:]}", old + 1
        elif inside and row[:1] in ("+", " "):
            row, old, new = f"{row[0]}{new} | {row[1:]}", old + (row[0] == " "), new + 1
        out.append(row)
    return "\n".join(out)


def near_the_change(ctx: Context, paths: Sequence[str], most: int = MOST_AROUND) -> str:
    """Of each of the changed files the functions that the change alters, as they are now, without what the diff shows already. The shortest first, as many as *most* characters
    hold; the others are named."""
    out, left = dict[str, str](), list[str]()
    for path in paths:
        one = ctx.diff.by_new().get(path)
        lines = ctx.hix.snap.lines(path) if one is not None and one.old_path is not None else []  # a new file stands in the diff, whole
        if one is None or not _is_text(lines):
            continue
        in_diff = {n for hunk in one.hunks for n in range(hunk.new_start, hunk.new_start + hunk.new_len)}
        shown = {n for hunk in one.hunks for at in (hunk.added or (hunk.new_start,)) for n in _around(ctx, path, at) if 0 < n <= len(lines)}
        if shown <= in_diff:
            continue
        rows, last = list[str](), 0
        for n in sorted(shown):
            rows += ["..."] * (n > last + 1) + [f"{n} | {lines[n - 1]}"]
            last = n
        out[path] = f"\n## {path}, the code around the change, after it\n" + "\n".join([*rows, *["..."] * (last < len(lines))]) + "\n"
    held, most = 0, min(most, MOST_AROUND)
    for path in sorted(out, key=lambda path: len(out[path])):
        if (held := held + len(out[path])) > most:
            left.append(path)
    more = f"\n## No room for the code around the changes in\n{', '.join(path for path in out if path in left)}\n" if left else ""
    return "".join(text for path, text in out.items() if path not in left) + more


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


def answers(asked: Questions, model: str, complete: Callable[[str, str], str]) -> list[str | Exception]:
    """An answer to each question, all asked at the same time, or why it has none that can be read. Where none has one, the first error ends the review."""
    if not asked.texts:
        return []  # nobody could read a file of it (Questions.whole.unread)
    [said], _ = _ask(_readable(complete, _rows), asked.texts, model, 1)
    return said


def _rows(answer: str) -> list[dict[str, object]] | None:
    """The points of an answer; None where it is none, also where none of them has a sentence: then it says something in another form."""
    rows = _answer_rows(answer)
    return rows if not rows or any(row.get(key) for row in rows for key in SENTENCE) else None


#: Where a point has its sentence (:func:`code_intel.review.llm._issue_row`).
SENTENCE = ("what", "title", "body", "description", "message", "explanation")


def issues(said: Sequence[str | Exception], report: Report, repo: Path, model: str, *, named: bool = True) -> list[Issue]:
    """What the answers name, the worst of each part first; each with the code that stands at the places that it cites. *named*: with the function that each stands in, for which the files are parsed: never beside the building of a graph, which keeps its parsed
    files in one place for all threads."""
    lines_of, parts = cited.sides(report, repo), list[list[dict[str, Any]]]()
    for answer in (one for one in said if isinstance(one, str)):
        claims = [claim_of(row, lines_of) for row in _rows(answer) or []]
        parts.append([claim for claim in claims if claim is not None])
    found = [(n, claim) for row in zip_longest(*parts) for n, claim in enumerate(row) if claim is not None]
    claims = [claim for _, claim in found]
    answer = as_said(report, cited.named(repo, report, claims) if named else claims, model)
    for issue, (n, _) in zip(answer.issues, found, strict=True):
        issue.asking = n
    one_list(answer)  # what two parts say of one place is one
    return answer.issues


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
