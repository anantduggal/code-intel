"""The first step of a review: a model reads the pull request alone.

It has what a reviewer has who sees a pull request and not the project: what its author says, the diff, and the changed files, whole. Nothing that
code-intel knows is in its question, so a review is never worse for having the code graph: what this step finds stays, and the graph adds what
cannot be seen from here (:mod:`code_intel.review.flows`). It needs no graph, so it is asked at once, while the graph is built."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.review import cited
from code_intel.review.after import one_list
from code_intel.review.issues import Issue, as_said
from code_intel.review.llm import _answer_rows, _ask, _issue_row, _readable, issues_prompt
from code_intel.review.whole import Whole, room, split, written_by_tools

if TYPE_CHECKING:
    from code_intel.review.model import Report


@dataclass
class Questions:
    texts: list[str]  # one, or one for each part of a change that the model cannot hold in one (:func:`code_intel.review.whole.split`)
    whole: Whole = field(default_factory=Whole)  # those parts, and the files whose change is in none, or not all of it
    shown: set[str] = field(default_factory=set)  # the files that stand in them whole


def questions(repo: Path, report: Report, change: str, says: str, model: str) -> Questions:
    """*change*: the text of the diff. *says*: what its author writes about it. The changed files stand below the diff, the shortest first, as many as
    there is room for."""
    whole, lines_of = split(repo, report.head_sha, change, room(model)), cited.sides(report, repo)
    said = f"{issues_prompt(facts=False, form='brief')}\n\n## What the author says\n{says.strip() or '(nothing)'}\n"
    out = Questions([], whole)
    tools = written_by_tools(repo, report.head_sha, [path for paths in whole.paths for path in paths])
    for diff, paths, others in zip(whole.parts, whole.paths, whole.others, strict=True):
        text = "\n".join([said, f"## The diff\n{diff}", *([others] if others else []), ""])
        files = {path: _numbered(lines) for path in paths if path not in tools and _is_text(lines := lines_of("head", path))}
        left = room(model) - len(diff)
        for path, code in sorted(files.items(), key=lambda one: len(one[1])):
            if len(code) <= left:
                left -= len(code)
                text += f"\n## {path}, whole, after the change\n{code}\n"
                out.shown.add(path)
        out.texts.append(text)
    return out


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
