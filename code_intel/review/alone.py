"""The first step of a review: a model reads the pull request alone.

It has what a reviewer has who sees a pull request and not the project: what its author says, the diff, and the changed files, whole. Nothing that
code-intel knows is in its question, so a review is never worse for having the code graph: what this step finds stays, and the graph adds what
cannot be seen from here (:mod:`code_intel.review.flows`). It needs no graph, so it is asked at once, while the graph is built. A large pull request is read
in parts, side by side (:mod:`code_intel.review.shares`)."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import groupby, zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.review import cited
from code_intel.review.issues import Issue, _once, as_said
from code_intel.review.linemap import parse_unified
from code_intel.review.llm import OF_A_CHANGE, Asks, _answer_rows, _ask, _issue_row, _readable, issues_prompt
from code_intel.review.shares import ROOM, File, Piece, Share, numbered, shares
from code_intel.review.whole import Whole, patches, room, split, written_by_tools

if TYPE_CHECKING:
    from code_intel.review.model import Report


#: What a part is asked for. It has few functions, so it goes through each of them; and what would fill the list of a whole change is, from each of six parts, a
#: list of guesses.
A_PART = Asks(walk=None, fill=2)


@dataclass
class Questions:
    texts: list[str]  # one, or one for each part of a large change
    whole: Whole = field(default_factory=Whole)  # those parts, and the files whose change is in none, or not all of it
    shown: set[str] = field(default_factory=set)  # the files that stand in them whole
    in_one: list[str] = field(default_factory=list)  # what would be asked if nobody shared the files out


def questions(repo: Path, report: Report, change: str, says: str, model: str) -> Questions:
    """*change*: the text of the diff. *says*: what its author writes about it. The changed files stand below the diff, the shortest first, as many as
    there is room for. Where they are more than one reader goes through well, each part has the diff and the text of its own files."""
    whole, lines_of = split(repo, report.head_sha, change, room(model)), cited.sides(report, repo)
    out = Questions([], Whole(unread=whole.unread))
    tools = written_by_tools(repo, report.head_sha, [path for paths in whole.paths for path in paths])
    for diff, paths, others in zip(whole.parts, whole.paths, whole.others, strict=True):
        said = [_asks(says, OF_A_CHANGE), f"## The diff\n{diff}", *([others] if others else []), ""]
        lines = {path: found for path in paths if path not in tools and _is_text(found := lines_of("head", path))}
        files, shown = {path: numbered(found) for path, found in lines.items()}, dict[str, str]()
        left = room(model) - len(diff)
        for path, code in sorted(files.items(), key=lambda one: len(one[1])):
            if len(code) <= left:
                left -= len(code)
                shown[path] = code
        out.in_one.append("\n".join(said) + _whole(shown))
        parts = list[Share]()
        if sum(map(len, files.values())) > ROOM:
            of = dict.fromkeys(paths, "")
            for patch in patches(diff):
                of[patch.path] += patch.text
            old = {f.new_path: f.old_path for f in parse_unified(diff).files if f.new_path and f.old_path}
            before = {path: lines_of("base", path) or lines_of("base", old.get(path, path)) for path in paths if path not in tools}
            was = {path: found for path, found in before.items() if _is_text(found)}
            parts = shares([File(path, lines.get(path, []), was.get(path, []), of[path], path in shown) for path in paths], tools, ROOM)
        if len(parts) < 2:
            if parts:  # tests and prose for which there is no room are read by the diff
                shown = {path: code for path, code in shown.items() if any(piece.path == path and piece.code for piece in parts[0].pieces)}
            _add(out, "\n".join(said) + _whole(shown), diff, paths, others)
            out.shown |= shown.keys()
            continue
        for n, part in enumerate(parts):
            out.whole.lines |= {(len(out.texts), piece.path): piece.lines for piece in part.pieces if piece.lines}
            out.shown |= {piece.path for piece in part.pieces if piece.code and not piece.lines}
            own = "".join(piece.diff for piece in part.pieces)
            said = [_asks(says, A_PART), f"## The diff\n{own or NOTHING}", *([others] if others else []), ""]
            code = "".join(_shown(_which(piece), piece.code) for piece in part.pieces if piece.code)
            around = [_to_compare(part), _what_else(parts, n, paths), _yours(part, len(parts))]
            text = "\n".join(said) + code + "".join(f"\n{one}\n" for one in around if one)
            _add(out, text, own, [piece.path for piece in part.pieces], others)
    return out


def _add(out: Questions, text: str, diff: str, paths: list[str], others: str) -> None:
    out.texts.append(text)
    out.whole.parts.append(diff)
    out.whole.paths.append(paths)
    out.whole.others.append(others)


#: The diff of a part of a long file in which nothing is changed.
NOTHING = "(The change alters none of your lines. Report what goes wrong in them by what it alters elsewhere, and nothing else; no issue is a good answer.)"


def _asks(says: str, asks: Asks) -> str:
    return f"{issues_prompt(facts=False, form='brief', asks=asks)}\n\n## What the author says\n{says.strip() or '(nothing)'}\n"


def _whole(files: dict[str, str]) -> str:
    return "".join(_shown(f"{path}, whole", code) for path, code in files.items())


def _shown(what: str, code: str) -> str:
    return f"\n## {what}, after the change\n{code}\n"


def _to_compare(part: Share) -> str:
    """The hunks of others that a part has beside its own."""
    rows = [f"### {path}\n{''.join(hunk.text for hunk in hunks)}" for path, hunks in groupby(part.beside, key=lambda hunk: hunk.path)]
    why = "Your files use what these hunks change, or they use what your files change. Other readers judge them; they are here to compare."
    return "\n".join(["## From other files of this change", why, *rows]).rstrip("\n") if rows else ""


def _what_else(parts: Sequence[Share], n: int, paths: Sequence[str]) -> str:
    """The names of all that part *n* does not have: the files of the others with their changed functions, and those that no person wrote."""
    owned = {piece.path for part in parts for piece in part.pieces}
    rows = [f"- {_named(piece)}" for k, part in enumerate(parts) if k != n for piece in part.pieces if piece.diff]
    rows += [f"- {path} (no person wrote it)" for path in paths if path not in owned]
    return "\n".join(["## What else this change alters", *rows]) if rows else ""


def _which(piece: Piece) -> str:
    return f"{piece.path}, lines {piece.lines}" if piece.lines else f"{piece.path}, whole"


def _named(piece: Piece) -> str:
    """The file of a *piece*, and the functions in it that the change alters."""
    where = f"{piece.path}, lines {piece.lines}" if piece.lines else piece.path
    return f"{where}: {', '.join(piece.functions)}" if piece.functions else where


def _yours(part: Share, many: int) -> str:
    """What a part is asked to do, behind all that it is to read."""
    whole = [piece.path for piece in part.pieces if piece.code and not piece.lines]
    cut = [_which(piece) for piece in part.pieces if piece.lines]
    only = [piece.path for piece in part.pieces if not piece.code]
    has = [
        ("the files that stand here whole", whole),
        ("of a longer file these lines", cut),
        ("these, of which the diff alone is here", only),
    ]
    mine = "; ".join(f"{what}: {', '.join(paths)}" for what, paths in has if paths)
    functions = [_named(piece) for piece in part.pieces if piece.functions]
    return (
        f"## Your part\n{many} readers look at this change at the same time, each at some of its files. Yours are {mine}. "
        + (f"The changed functions in them: {'; '.join(functions)}. " if functions else "")
        + "Walk the changed functions of THESE files, each of them, and report the problems whose cause or whose harm lies in them. One cause that shows at several places is one point: name the places in its sentence. What the others have is "
        "named so that you know what else changed; what lies in those files alone is for the other readers. Answer with the one JSON object."
    )


def _is_text(lines: list[str]) -> bool:
    return bool(lines) and not any("\0" in line for line in lines)


def answers(asked: Questions, model: str, complete: Callable[[str, str], str]) -> list[str | Exception]:
    """An answer to each question, all asked at the same time, or why it has none that can be read: none is asked twice. Where none has one, the first error ends
    the review."""
    if not asked.texts:
        return []  # nobody could read a file of it (Questions.whole.unread)
    [said], _ = _ask(_readable(complete, _rows), asked.texts, model, 1, at_once=len(asked.texts))
    return said


def _rows(answer: str) -> list[dict[str, object]] | None:
    """The points of an answer; None where it is none, also where none of them has a sentence: then it says something in another form."""
    rows = _answer_rows(answer)
    return rows if not rows or any(row.get(key) for row in rows for key in SENTENCE) else None


#: Where a point has its sentence (:func:`code_intel.review.llm._issue_row`).
SENTENCE = ("what", "title", "body", "description", "message", "explanation")


def issues(said: Sequence[str | Exception], report: Report, repo: Path, model: str, *, named: bool = True) -> list[Issue]:
    """What the answers name, the worst of each part first; each with the code that stands at the places that it cites. *named*: with the function that each stands in, for which the files are parsed: never beside the building of a graph, which keeps its parsed
    files in one place for all threads. What two parts say in the same words of the same line is one; two faults can lie a line apart, and no reader saw both."""
    lines_of, parts = cited.sides(report, repo), list[list[dict[str, Any]]]()
    for answer in (one for one in said if isinstance(one, str)):
        claims = [claim_of(row, lines_of) for row in _rows(answer) or []]
        parts.append([claim for claim in claims if claim is not None])
    found = [(n, claim) for row in zip_longest(*parts) for n, claim in enumerate(row) if claim is not None]
    claims = [claim for _, claim in found]
    answer = as_said(report, cited.named(repo, report, claims) if named else claims, model)
    for issue, (n, _) in zip(answer.issues, found, strict=True):
        issue.asking = n
    return _once(answer.issues, answer) if len(parts) > 1 else answer.issues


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
