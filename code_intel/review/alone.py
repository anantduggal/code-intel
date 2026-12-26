"""The first step of a review: a model reads the pull request alone.

It has what a reviewer has who sees a pull request and not the project: what its author says, the diff, and the changed files, whole. Nothing that
code-intel knows is in its question, so a review is never worse for having the code graph: what this step finds stays, and the graph adds what
cannot be seen from here (:mod:`code_intel.review.flows`). It needs no graph, so it is asked at once, while the graph is built. A large pull request is read
in parts, side by side (:mod:`code_intel.review.shares`)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import groupby, zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.review import cited
from code_intel.review.backend import CODEX_MODEL
from code_intel.review.issues import Issue, _once, as_said
from code_intel.review.linemap import parse_unified
from code_intel.review.llm import AT_ONCE, OF_A_CHANGE, WALK_MAX, Asks, _answer_rows, _ask, _issue_row, _readable, issues_prompt
from code_intel.review.shares import (
    FOR_ALL,
    IN_ALL,
    MOST_PARTS,
    ROOM,
    WITH_THE_DIFF,
    File,
    Piece,
    Share,
    Shared,
    is_beside,
    is_nobodys,
    numbered,
    shares,
)
from code_intel.review.too_large import not_in
from code_intel.review.whole import Whole, patches, room, split, written_by_tools

if TYPE_CHECKING:
    from code_intel.review.model import Report


#: What a part is asked for. It has few functions, so it goes through each of them; and what would fill the list of a whole change is, from each of six parts, a
#: list of guesses. Its files stand there whole, with every old problem in them: six parts told 55 of these for 8 new ones.
A_PART = Asks(
    walk=None,
    fill=2,
    old="Look at the lines that the change takes away, too: where they did the same, the problem is an old one, and its sentence does not say that it happens now. An old problem in the "
    'lines that this change alters, or that it makes worse, is reported too, marked "new": false. Of the old ones that it leaves as they are, report only those that are high by '
    "the rule of severity below, at most three, the worst, marked the same: data that is lost or wrong without a word, a secret or money at risk, a crash, in an ordinary use. "
    "A smaller one of these is not written at all, however sure you are of it.",
)
#: What the reader of the whole diff is asked for, beside the parts: what is wrong in one file alone is theirs.
OF_THE_WHOLE = Asks(
    walk=WALK_MAX,
    fill=1,
    old="Look at the lines that the change takes away, too: where they did the same, the problem is an old one, and it is for those who read the files.",
)


@dataclass
class Questions:
    texts: list[str]  # one, or one for each part of a large change, and one more on its whole diff where that is too long for all the parts
    whole: Whole = field(default_factory=Whole)  # those parts, and the files whose change is in none, or not all of it
    shown: set[str] = field(default_factory=set)  # the files that stand in them whole
    in_one: list[str] = field(default_factory=list)  # what would be asked if nobody shared the files out
    included: set[str] = field(default_factory=set)  # files whose diff or source appears in a question, even partly


def questions(repo: Path, report: Report, change: str, says: str, model: str, unread: Mapping[str, str] | None = None) -> Questions:
    """*change*: the text of the diff. *says*: what its author writes about it. The changed files stand below the diff, the shortest first, as many as
    there is room for. Where they are more than one reader goes through well, each part has the text of its own files, and the diff of all of them where that is not
    long; CODEX_MODEL gets one question. *unread*: the files of the change that are not in its text, or not all of them, for it is too large: each question names them."""
    whole, lines_of = split(repo, report.head_sha, change, room(model)), cited.sides(report, repo)
    out = Questions([], Whole(unread=whole.unread))
    texts = max(len(whole.parts), 1)  # a change that no question holds is several already: they share the number of parts and the room
    tools = written_by_tools(repo, report.head_sha, [path for paths in whole.paths for path in paths])
    for diff, paths, others in zip(whole.parts, whole.paths, whole.others, strict=True):
        said = [_asks(says, OF_A_CHANGE), f"## The diff\n{diff}", *([others] if others else []), ""]
        lines = {path: found for path in paths if path not in tools and _is_text(found := lines_of("head", path))}
        files, shown = {path: numbered(found) for path, found in lines.items()}, dict[str, str]()
        left = room(model) - len(diff)
        written = [patch for patch in patches(diff) if not is_nobodys(patch.path, tools)]
        by_people = "".join(patch.text for patch in written)
        is_for_all = len(by_people) <= FOR_ALL
        diffs = len(by_people) * (MOST_PARTS // texts if is_for_all else 1)
        in_all = max(min(IN_ALL // texts, WITH_THE_DIFF // texts - diffs), left)  # no less than one question has
        for path, code in sorted(files.items(), key=lambda one: len(one[1])):
            if len(code) <= left:
                left -= len(code)
                shown[path] = code
        missing = _not_here(change, unread or {})
        out.in_one.append("\n".join(said) + _whole(shown) + missing)
        shared = Shared([], [])
        # CODEX_MODEL is four times as dear, and nobody has measured it in parts
        if model != CODEX_MODEL and texts <= MOST_PARTS // 2 and sum(map(len, files.values())) > ROOM:
            of = dict.fromkeys(paths, "")
            for patch in patches(diff):
                of[patch.path] += patch.text
            old = {f.new_path: f.old_path for f in parse_unified(diff).files if f.new_path and f.old_path}
            before = {path: lines_of("base", path) or lines_of("base", old.get(path, path)) for path in paths if path not in tools}
            was = {path: found for path, found in before.items() if _is_text(found)}
            shared = shares(
                [File(path, lines.get(path, []), was.get(path, []), of[path]) for path in paths], tools, ROOM, in_all, MOST_PARTS // texts
            )
        parts = shared.parts
        if len(parts) < 2:
            _add(out, out.in_one[-1], diff, paths, others)
            out.shown |= shown.keys()
            continue
        for n, part in enumerate(parts):
            changed = {path: list(pieces) for path, pieces in groupby((p for p in part.pieces if p.diff), key=lambda piece: piece.path)}
            out.whole.lines |= {(len(out.texts), path): _lines(pieces) for path, pieces in changed.items() if pieces[0].of}
            out.shown |= {piece.path for piece in part.pieces if piece.code and not piece.of}
            own = "".join(piece.diff for piece in part.pieces)
            said = [_asks(says, A_PART), f"## The diff\n{by_people if is_for_all else own}", *([others] if others else []), ""]
            code = "".join(_shown(_which(piece), piece.code) for piece in part.pieces if piece.code)
            out.included.update(piece.path for piece in part.pieces if piece.code)
            if is_for_all:
                out.included.update(patch.path for patch in written)
            else:
                out.included.update(hunk.path for hunk in part.beside)
            around = [
                "" if is_for_all else _to_compare(part),
                _what_else(shared, n, paths, is_for_all),
                _yours(part, len(parts), is_for_all),
            ]
            text = "\n".join(said) + code + missing + "".join(f"\n{one}\n" for one in around if one)
            _add(out, text, own, list(changed), others)
        code = [patch for patch in patches(diff) if not is_nobodys(patch.path, tools) and not is_beside(patch.path)]
        if code and texts == 1 and not is_for_all:
            of_code = "".join(patch.text for patch in code)
            rest = [f"- {path}" for path in paths if all(path != patch.path for patch in code)]
            said = [
                _asks(says, OF_THE_WHOLE),
                f"## The diff of the code\n{of_code}",
                *(["## What else this change alters", *rest] if rest else []),
            ]
            _add(out, "\n".join(said) + f"\n{missing}\n{THE_WORST.format(many=len(parts))}", of_code, [], others)
    return out


def _not_here(change: str, unread: Mapping[str, str]) -> str:
    """What a reader is told of the changed files that stand in no question, or not whole: one took such a file for missing."""
    gone, in_part = not_in(change, unread)
    said = ""
    if gone:
        said = f"The change alters these as well, and nobody reads them in this step: {gone}. They are there: say of none of them that it is missing, or what it lacks.\n"
    if in_part:
        said += f"Of these files a part is read, and nobody reads the rest of what changed in them: {in_part}. Judge the part that you have, and say of nothing else in them that it is missing.\n"
    return said and f"\n## What of the change is not here\n{said}"


def _add(out: Questions, text: str, diff: str, paths: list[str], others: str) -> None:
    out.texts.append(text)
    out.whole.parts.append(diff)
    out.whole.paths.append(paths)
    out.whole.others.append(others)
    out.included.update(paths)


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


def _what_else(shared: Shared, n: int, paths: Sequence[str], is_for_all: bool) -> str:
    """The names of all that part *n* does not have: the files of the others with their changed functions, where it has not the diff *for all*, those that no person
    wrote, and what stays as it was of a file that is cut."""
    others = [piece for k, part in enumerate(shared.parts) if k != n for piece in part.pieces]
    rows = [f"- {_named(piece)}" for piece in others if piece.diff and not is_for_all]
    rows += [f"- {path} (no person wrote it)" for path in paths if not any(p.path == path for part in shared.parts for p in part.pieces)]
    still = sorted((piece for piece in [*others, *shared.unchanged] if not piece.diff), key=lambda piece: (piece.path, piece.first))
    rows += [f"- {path}, lines {_lines(list(p))}: not changed" for path, p in groupby(still, key=lambda piece: piece.path)]
    return "\n".join(["## What else this change alters", *rows]) if rows else ""


def _lines(pieces: Sequence[Piece]) -> str:
    """Which lines these *pieces* of one file are: ``1-420, 900-1100 of 2100``."""
    return f"{', '.join(f'{piece.first}-{piece.last}' for piece in pieces)} of {pieces[0].of}"


def _where(piece: Piece) -> str:
    return f"{piece.path}, lines {_lines([piece])}" if piece.of else piece.path


def _which(piece: Piece) -> str:
    return _where(piece) if piece.of else f"{piece.path}, whole"


def _named(piece: Piece) -> str:
    """The file of a *piece*, and the functions in it that the change alters."""
    return f"{_where(piece)}: {', '.join(piece.functions)}" if piece.functions else _where(piece)


#: What each part that has the whole diff is asked before it goes to its own files. A fault between two files belongs to no part alone, and of fifteen serious points two were
#: said by more than one part: so each of them looks for the worst one.
WORST = """First answer one question on the whole diff above, whatever files are yours: what is the worst that this change does to somebody who updates to it, or who uses \
it, and through which line? That is the first issue of your list, also where all of it lies in the files of others; where the change harms nobody, there is none. Then """

#: The same where the diff is too long for each part: one more reader has it, and no file. Six copies of it would cost more than all the files.
THE_WORST = """## Your question
{many} other readers go through the functions of this change at the same time, each through those of its own files. You have the diff of all \
their code together, for what none of them can see. Answer one question: what is the worst that this change does to somebody who updates to it, or who uses it, and through which line? Put \
together what it does in one file and what it does in another. That is the first issue of your list. The next worst can follow, three in all, each of them high by the rule of \
severity; where the change harms nobody, there is none. The line of an issue is the one that goes wrong, and its evidence the changed line that leads there. Of a file you see only what changed: what only a line that is not here could settle is no issue of yours. Answer with \
the one JSON object."""


def _yours(part: Share, many: int, is_for_all: bool) -> str:
    """What a part is asked to do, behind all that it is to read."""
    whole = [piece.path for piece in part.pieces if piece.code and not piece.of]
    cut = [_where(piece) + ("" if piece.diff else " (not changed)") for piece in part.pieces if piece.code and piece.of]
    only = [_where(piece) for piece in part.pieces if not piece.code]
    has = [
        ("the files that stand here whole", whole),
        ("of a longer file these lines", cut),
        ("these, of which the diff alone is here", only),
    ]
    mine = "; ".join(f"{what}: {', '.join(paths)}" for what, paths in has if paths)
    functions = [_named(piece) for piece in part.pieces if piece.functions]
    each, rest = "some of its files", "What the others have is named so that you know what else changed"
    if is_for_all:
        each, rest = (
            "the whole diff above and at some of its files",
            "The diff of the other files is there so that you know what else changed",
        )
    return (
        f"## Your part\n{many} readers look at this change at the same time, each at {each}. Yours are {mine}. "
        + (f"The changed functions in them: {'; '.join(functions)}. " if functions else "")
        + (f"{WORST}walk" if is_for_all else "Walk")
        + " the changed functions of THESE files, each of them, and report the problems whose cause or whose harm lies in them. One cause that shows at several places is one point: name the places in its sentence. "
        f"{rest}; what lies in those files alone is for the other readers. Answer with the one JSON object."
    )


def _is_text(lines: list[str]) -> bool:
    return bool(lines) and not any("\0" in line for line in lines)


def answers(asked: Questions, model: str, complete: Callable[[str, str], str]) -> list[str | Exception]:
    """An answer to each question, asked side by side, or why it has none that can be read: none is asked twice. Where none has one, the first error ends
    the review."""
    if not asked.texts:
        return []  # nobody could read a file of it (Questions.whole.unread)
    many = len(
        asked.texts
    )  # more than the parts and the one with the whole diff there are only of a change that no question holds: these run as before
    [said], _ = _ask(_readable(complete, _rows), asked.texts, model, 1, at_once=many if many <= MOST_PARTS + 1 else AT_ONCE)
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
