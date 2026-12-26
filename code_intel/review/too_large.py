"""A change that is too large for one review: which of it is read, and what is said of the rest.

Above :data:`MOST_LINES` changed lines nobody can judge a pull request well, a person or a model. The review of such a one says so first and asks for it to
be split. It reads as many lines as it can judge, those first that most other code hangs on, and names every file that it did not read. What nobody
wrote does not count and is not read then: lock files, what the project marks as generated, a file that only moved, and one that says the same in
another layout."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.advanced.budget import estimate_tokens
from code_intel.constants import NodeKind
from code_intel.repo_config import ConfigError, load_repo_config
from code_intel.review.checks import is_test_path
from code_intel.review.code_view import changed_in, in_the_change
from code_intel.review.shares import is_nobodys
from code_intel.review.ways.links import block, has_parser
from code_intel.review.whole import Patch, cut_file, patches
from code_intel.review.written import said_in

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.ways.links import Around, Thing

#: Changed lines that one review reads. A project that wants another number says it in ``.code-intel.toml``: ``[review] most_lines``.
MOST_LINES = 3_000
MOST_TOKENS = 40 * MOST_LINES  # of their text: a line of code has about ten, and one of a table or of packed code thousands
_NAMED = 200  # files in one list of a question, for a change can have thousands
_SMALL = 300  # characters: a file is not cut into smaller pieces


def most_lines(repo: Path) -> int:
    """The changed lines that a review of this project reads."""
    try:
        said = load_repo_config(repo).section("review").get("most_lines", MOST_LINES)
    except ConfigError:  # the build says what is wrong with it
        return MOST_LINES
    return said if isinstance(said, int) and said > 0 else MOST_LINES


@dataclass
class Read:
    """What a review reads of a change."""

    text: str
    lines: int = 0  # changed ones that somebody wrote
    unread: dict[str, str] = field(default_factory=dict)  # a file that is not in the text, or not all of it -> how much of it
    tools: Collection[str] = ()  # the files that no person wrote

    def said(self) -> list[str]:
        """What stands at the top of the review."""
        if not self.unread:
            return []
        files = [f"{path} ({much})" for path, much in self.unread.items()]
        more = f" and {len(files) - 60} more, which the JSON names" if files[60:] else ""
        return [
            f"{self.lines:,} changed lines, more than one review can judge well: split it. Not read by the model: {', '.join(files[:60])}{more}"
        ]


def not_in(text: str, unread: Mapping[str, str]) -> tuple[str, str]:
    """Of the files that are not in the *text* of a change, or not all of them, for a question: the names of those that are not in it, and of those of which
    a part is, each with how much is missing, or why it is not read."""
    held = {patch.path for patch in patches(text)}

    def named(is_held: bool) -> str:
        files = [f"{path} ({much})" for path, much in unread.items() if (path in held) is is_held]
        return ", ".join(files[:_NAMED]) + (f" and {len(files) - _NAMED} more" if files[_NAMED:] else "")

    return named(False), named(True)


def is_too_large(change: str, tools: Mapping[str, str], most: int) -> bool:
    """*tools*: the files that no person wrote, and how we know (:func:`code_intel.review.whole.written_by_tools`)."""
    return _too_many([patch for patch in patches(change) if patch.path not in tools], most)


def read_of(change: str, tools: Mapping[str, str], most: int, ctx: Context | None = None, links: Around | None = None) -> Read:
    """All of it, where that is not too much; else what most other code hangs on. Where nothing says that, code that comes new or anew goes first,
    in git's order; then the rest, the shortest files first; and data last: so neither a long table nor much that is deleted keeps out what somebody wrote."""
    out = dict(tools) | dict.fromkeys(_says_the_same(ctx, tools) if ctx is not None else (), "it says the same in another place or layout")
    written = [patch for patch in patches(change) if patch.path not in out]
    lines = sum(_lines(patch.text) for patch in written)
    if not _too_many(written, most):
        return Read(change, lines, tools=tools)
    pieces = [piece for patch in written for piece in _smaller(patch, max(most // 4, 1))]
    hangs_on = _hangs_on(ctx, links) if ctx is not None and links is not None else {}

    def weight(piece: Patch) -> int:
        there = in_the_change(piece.text)[piece.path]
        return sum(many for span, many in hangs_on.get(piece.path, ()) if not there.isdisjoint(span))

    weights = [weight(piece) for piece in pieces]
    taken, left, room = set[int](), most, MOST_TOKENS
    lengths, of_file = [_lines(piece.text) for piece in pieces], {patch.path: _lines(patch.text) for patch in written}

    def turn(n: int) -> tuple[int, bool, int, int]:
        path = pieces[n].path
        added, _removed = changed_in(pieces[n].text)
        is_new_code = bool(added) and has_parser(path) and not is_test_path(path)
        return -weights[n], is_nobodys(path, tools), 0 if is_new_code else of_file[path], n

    for n in sorted(range(len(pieces)), key=turn):
        if (many := lengths[n]) <= left and (size := estimate_tokens(pieces[n].text)) <= room:
            taken.add(n)
            left, room = left - many, room - size
    if not taken:  # each is too much by itself, such as one line of packed code: the beginning of the smallest is read (whole.split)
        taken.add(min(range(len(pieces)), key=lambda n: len(pieces[n].text)))
    unread = Counter[str]()
    for n, piece in enumerate(pieces):
        if n not in taken:
            unread[piece.path] += lengths[n]
    held = {pieces[n].path for n in taken}
    said = {path: f"{many} changed lines{' of it' if path in held else ''}" for path, many in unread.items()}
    there = {patch.path for patch in patches(change)}
    return Read(
        "".join(pieces[n].text for n in sorted(taken)), lines, said | {path: why for path, why in out.items() if path in there}, tools
    )


def _too_many(written: list[Patch], most: int) -> bool:
    return sum(_lines(patch.text) for patch in written) > most or sum(estimate_tokens(patch.text) for patch in written) > MOST_TOKENS


def _lines(text: str) -> int:
    return sum(map(len, changed_in(text)))


def _smaller(patch: Patch, lines: int) -> list[Patch]:
    """One file in pieces of at most so many changed lines, between its hunks and before a definition."""
    size, out = len(patch.text), [patch]
    while size > _SMALL and any(_lines(piece.text) > lines for piece in out):
        size = size * 2 // 3
        out = [Patch(patch.path, text) for text in cut_file(patch.text, size)]
    return out


def _says_the_same(ctx: Context, known: Collection[str]) -> list[str]:
    """The files that only moved, or were laid out in another way: their syntax trees are the same."""
    out = []
    for f in ctx.diff.files:
        if f.new_path is None or f.old_path is None or f.new_path in known or not has_parser(f.new_path):
            continue
        before, after = ("\n".join(side.lines(path)) for side, path in ((ctx.base, f.old_path), (ctx.head, f.new_path)))
        if (tree := said_in(f.new_path, after)) is not None and tree == said_in(f.old_path, before):
            out.append(f.new_path)
    return out


def _hangs_on(ctx: Context, links: Around) -> Mapping[str, list[tuple[range, int]]]:
    """For each file the things that are altered in it, with their lines, and how much other code uses each."""
    out: defaultdict[str, list[tuple[range, int]]] = defaultdict(list)
    for thing in links.things:
        out[thing.node.file_path].append((_span(ctx, thing), len(links.users(thing.node.id)) + (thing.node.id in links.used)))
    return out


def _span(ctx: Context, thing: Thing) -> range:
    if thing.side != "head" or thing.node.kind == NodeKind.FILE:
        return range(0)
    first, last = block(ctx.hix, thing.node.id)
    return range(first, last + 1)
