"""What the author did on purpose is no issue of the review: whoever found a point hands it in with the author's words that want just that, and here it is looked up
whether the author wrote them.

The author's words can only take a finished point out of the issues, never one of the worst grade or without a grade, and only words that the pull request brings along: its description, and the comments, the docstrings
and the lines of the docs that it adds. A test shows what the code does and not that somebody wants it; what stood in the project before says nothing of this change,
also where the change moves it. The program collects these words, and it looks in them for those that a point names.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping, Sequence
from operator import itemgetter
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, NamedTuple

from code_intel.constants import NodeKind
from code_intel.review import checks
from code_intel.review.accepted import words_of
from code_intel.review.crosscheck import QUOTE_MIN
from code_intel.review.own_code import docstring
from code_intel.review.severity import SEVERITIES, UNGRADED
from code_intel.review.word_search import lines_matching
from pipeline.languages.grammars import syntax_tree
from pipeline.source import parse_python
from pipeline.test_paths import is_test_path, is_test_place

if TYPE_CHECKING:
    from tree_sitter import Node as Syntax

    from code_intel.review.checks import Context
    from code_intel.review.issues import Issue

_DOCS = frozenset({".md", ".mdx", ".rst", ".adoc"})
_STAY = (SEVERITIES[0], UNGRADED)  # what nobody graded can be as bad as anything
_WORD = re.compile(r"\w+")
_BESIDE = 5  # lines before and behind a quote: so far a sentence goes on that has its beginning or its end in it
_NUMBER = re.compile(r"(?:^|(?<=\s))[+-]?b?\d+ \| ")  # before a line of the change, as the question and the tools show it
_SENTENCE = re.compile(r"(?<=[.!?:;])\s+")
_TEXTS = ("string", "concatenated_string")  # as the grammar of Python calls them
#: What begins and ends a comment: it is no word of it, and stands between two lines of one sentence.
_MARKS = re.compile(r"""^\s*(?:#+!?|//+!?|/\*+!?|\*+/|\*(?=\s|$)|\"{3}|'{3})\s*|\s*(?:\*+/|\"{3}|'{3})\s*$""")


class Words(NamedTuple):
    """Something that the author wrote, and where: ``description``, or a file with its lines."""

    at: str
    text: str
    lines: tuple[str, ...] = ()  # one below the other, from *at* on
    whole: str = ""  # of a quote: the sentences that it is from
    written: str = ""  # of a quote: the author's own text for it. *text* is the reader's copy, with the marks and the breaks of a comment
    rule: str = ""  # the rule that it is, where a finding was held against the author's rules (code_intel.review.author_rules)


def collected(ctx: Context, description: str) -> list[Words]:
    """All that the pull request says itself, with what stood in the project before: who looks up a quote asks for the sentences of that alone (:func:`_stood_before`)."""
    said = words_of(description)
    out, run = [Words("description", said)] if said else [], list[tuple[str, int, str]]()
    lines = [(path, line, text) for path in sorted(ctx.added_by_file) for line, text in _added_words(ctx, path)]
    for path, line, text in [*lines, ("", 0, "")]:
        if run and (path, line) != (run[-1][0], run[-1][1] + 1):
            texts = tuple(text for *_, text in run)
            if len(one := " ".join(texts)) >= QUOTE_MIN:
                out.append(Words(f"{run[0][0]}:{run[0][1]}", one, texts))
            run = []
        run.append((path, line, text))
    return out


def as_handed_in(ctx: Context, issues: Sequence[Issue], description: str) -> dict[int, Words]:
    """Which of the *issues*, by their place in the list, the author wants so, by the words that they were handed in with (``Issue.meant``), and where these stand. None of
    the worst grade or without a grade; none with words that stand nowhere, or that stood in the project before."""
    words = collected(ctx, description) if issues else []
    return _of_this_change(ctx, {n: _there(ctx, issue.meant, words) for n, issue in enumerate(issues) if issue.severity not in _STAY})


def _there(ctx: Context, quote: str, words: Sequence[Words]) -> Words | None:
    """The *quote* and where the author says it; None where it stands nowhere, or is too short to tell. By its words alone: who copies them from the change copies the
    marks of a comment and its breaks with them, or the number that a review writes before each line, and these are not in *words*."""
    for text in dict.fromkeys((quote, _NUMBER.sub(" ", quote))):  # the author can have written what looks like such a number
        said = _plain(text).strip()
        if len(said) < QUOTE_MIN or (there := next((one for one in words if said in _plain(one.text)), None)) is None:
            continue
        written = _as_written(said, there.text)
        if not there.lines:
            return Words(there.at, _flat(text), written=written)
        first, last = _span(said, there.lines)
        near = there.lines[max(first - _BESIDE, 0) : last + 1 + _BESIDE]
        old = _old(ctx, near)
        left = " ".join(line for line in near if line not in old)
        path, _, line = there.at.rpartition(":")
        return Words(f"{path}:{int(line) + first}", _flat(text), whole=_whole(said, left) if said in _plain(left) else "", written=written)
    return None


def _as_written(said: str, text: str) -> str:
    """The words *said* as they stand in the *text*, with the signs between and around them."""
    found = re.search(r"[^\w\s]*\b" + r"\W+".join(said.split()) + r"\b[^\w\s]*", text)
    return _flat(found[0]) if found else ""


def _span(said: str, parts: Sequence[str]) -> tuple[int, int]:
    """The first and the last of the *parts* in which *said* stands, which is somewhere in all of them together."""
    begins, place, inside = _plain(" ".join(parts)).index(said), 1, list[int]()
    for n, part in enumerate(parts):
        if size := len(_plain(part)) - 2:  # its words, without the blanks around them
            if place < begins + len(said) and place + size > begins:
                inside.append(n)
            place += size + 1
    return inside[0], inside[-1]


def _whole(said: str, text: str) -> str:
    """The sentences of the *text* in which *said* stands. A half of a new one can be a half of an old one, too."""
    parts = _SENTENCE.split(text)
    first, last = _span(said, parts)
    return " ".join(parts[first : last + 1])


def _of_this_change(ctx: Context, said: Mapping[int, Words | None]) -> dict[int, Words]:
    return {
        n: one for n, one in said.items() if one is not None and (one.at == "description" or not _stood_before(ctx, one.whole or one.text))
    }


def _added_words(ctx: Context, path: str) -> Iterable[tuple[int, str]]:
    """The lines of a comment, a docstring or the docs that the change adds to the file, without what marks them as such; none of a test."""
    added = ctx.added_by_file[path]
    if not added or _is_test(ctx, path):
        return
    for line, text in _lines_with_words(ctx, path):
        if line in added and (bare := _MARKS.sub("", text).strip()) and not _is_test(ctx, path, line):
            yield line, bare


def _is_test(ctx: Context, path: str, line: int | None = None) -> bool:
    """Whether a file is a test's; or the *line*, by the code around it, as in Rust. What stands in no definition belongs to the one below it."""
    if is_test_path(path) or is_test_place(path) or checks.is_test_path(path):
        return True
    if line is None:
        return False
    spans = [one for one in ctx.hix.spans_in(path) if one[2].kind != NodeKind.FILE]
    if around := [node for first, last, node in spans if first <= line <= last]:
        return any(map(ctx.hix.is_test, around))
    beside = min((one for one in spans if one[0] > line), key=itemgetter(0), default=None) or max(spans, key=itemgetter(1), default=None)
    return beside is not None and ctx.hix.is_test(beside[2])


def _lines_with_words(ctx: Context, path: str) -> list[tuple[int, str]]:
    """Each line of the file with the comment or the docstring on it, or all of it in the docs. None where no grammar reads the file."""
    lines = ctx.head.lines(path)
    if PurePosixPath(path).suffix in _DOCS:
        return [(n, text) for n, line in enumerate(lines, 1) if (text := line.strip())]
    if (tree := syntax_tree(path, "\n".join(lines).encode(), in_part=True)) is None:
        return []
    said: dict[int, list[str]] = {}
    documents = _docstrings(lines) if ctx.head.is_python(path) else set()
    stack: list[Syntax] = [tree.root_node]
    while stack:
        node = stack.pop()
        is_document = node.type in _TEXTS and tuple(node.start_point) in documents
        if not (is_document or "comment" in node.type):
            stack.extend(reversed(node.children))
            continue
        for n, part in enumerate((node.text or b"").decode(errors="replace").split("\n"), node.start_point.row + 1):
            said.setdefault(n, []).append(part.strip())
    return [(n, text) for n, parts in sorted(said.items()) if (text := " ".join(filter(None, parts)))]


def _docstrings(lines: Sequence[str]) -> set[tuple[int, int]]:
    """Where a text begins that Python itself takes for the ``__doc__`` of a module, a class or a function: the row and the byte in it, from 0."""
    try:
        tree = parse_python("\n".join(lines))
    except (SyntaxError, ValueError):
        return set()
    owners = (one for one in ast.walk(tree) if isinstance(one, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef))
    return {(said.lineno - 1, said.col_offset) for one in owners if (said := docstring(one)) is not None}


def _stood_before(ctx: Context, quote: str) -> bool:
    """Whether a sentence of the *quote* stood anywhere in the project before, with whatever breaks between its lines: then the author has not said it of this change.
    A break goes through no word, so the files are read that have the longest words of the sentence, each of them somewhere."""
    for sentence in (one for one in _SENTENCE.split(quote) if len(one) >= QUOTE_MIN):
        longest = sorted(set(_WORD.findall(sentence)), key=lambda word: (-len(word), word))[:3]
        look = ["-F", "--all-match", *(arg for word in longest for arg in ("-e", word))]
        paths = {path for path, *_ in lines_matching(*ctx.base.where_git_looks, look)} if longest else ()
        if any(_plain(sentence) in _plain(" ".join(ctx.base.lines(path))) for path in paths):
            return True
    return False


def _old(ctx: Context, texts: Iterable[str]) -> set[str]:
    """Which of the *texts* stood in the project before: in some line, or in an old file of the change with other breaks. One that is too short to tell belongs to
    what stands beside it."""
    texts = {text for text in texts if len(text) >= QUOTE_MIN}
    before = [_plain(" ".join(ctx.base.lines(path))) for path in ctx.removed_by_file]
    old = {text for text in texts if any(_plain(text) in all_ for all_ in before)}
    rest = sorted(texts - old)
    for k in range(0, len(rest), 200):  # so many go into one command
        part = rest[k : k + 200]
        rows = lines_matching(*ctx.base.where_git_looks, ["-F", *(arg for text in part for arg in ("-e", text))])
        old |= {text for text in part if any(text in row for *_, row in rows)}
    return old


def _plain(text: str) -> str:
    """Its words alone, one blank around each."""
    return f" {' '.join(_WORD.findall(text))} "


def _flat(text: str) -> str:
    return " ".join(text.split())
