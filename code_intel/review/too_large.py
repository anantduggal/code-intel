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
from code_intel.review.users_outside import head_used_outside
from code_intel.review.ways.links import Links, altered, block, has_parser
from code_intel.review.whole import Patch, cut_file, patches
from code_intel.review.written import said_in

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.ways.links import Around, Thing

#: Changed lines that one review reads. A project that wants another number says it in ``.code-intel.toml``: ``[review] most_lines``.
MOST_LINES = 2_000
MOST_TOKENS = 40 * MOST_LINES  # of their text: a line of code has about ten, and one of a table or of packed code thousands
_SMALL = 300  # characters: a file is not cut into smaller pieces
SCOPE_EXCLUSION = "outside the review scope"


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
    excluded: dict[str, str] = field(default_factory=dict)  # a changed file outside the review scope -> its kind

    def said(self) -> list[str]:
        """What stands at the top of the review."""
        if not self.unread:
            return []
        files = [f"{path} ({much})" for path, much in self.unread.items()]
        more = f" and {len(files) - 60} more, which the JSON names" if files[60:] else ""
        return [
            f"{self.lines:,} changed lines, more than one review can judge well: split it. Not read by the model: {', '.join(files[:60])}{more}"
        ]

    def scope_notes(self) -> list[str]:
        """Intentional exclusions describe the review scope rather than an incomplete result."""
        kinds: dict[str, list[str]] = defaultdict(list)
        for path, kind in sorted(self.excluded.items()):
            kinds[kind].append(path.replace("\n", "␤").replace("\r", "␍"))
        notes = []
        for kind, paths in sorted(kinds.items()):
            count = len(paths)
            names = ", ".join(paths[:5])
            more = f" and {count - 5} more" if count > 5 else ""
            files = f"a {kind} file" if count == 1 else f"{count} {kind} files"
            notes.append(f"The review skipped {files} ({names}{more}).")
        return notes

    def scope_unread(self) -> dict[str, str]:
        """The full list for the existing unread map in the JSON report."""
        return {path: f"{SCOPE_EXCLUSION} ({kind} file)" for path, kind in sorted(self.excluded.items())}


def is_too_large(change: str, tools: Mapping[str, str], most: int) -> bool:
    """*tools*: the files that no person wrote, and how we know (:func:`code_intel.review.whole.written_by_tools`)."""
    return _too_many([patch for patch in patches(change) if patch.path not in tools], most)


def read_of(
    change: str,
    tools: Mapping[str, str],
    most: int,
    ctx: Context | None = None,
    links: Around | None = None,
    *,
    scope_filtered: bool = False,
    weights: Mapping[str, list[tuple[range, int]]] | None = None,
) -> Read:
    """All of it, where that is not too much; else what most other code hangs on. Without a graph (*ctx*, *links*) nobody knows that: then git's order
    decides, tests last."""
    same = _says_the_same(ctx, tools) if ctx is not None and not scope_filtered else ()
    out = dict(tools) | dict.fromkeys(same, "it says the same in another place or layout")
    written = [patch for patch in patches(change) if patch.path not in out]
    lines = sum(_lines(patch.text) for patch in written)
    if not _too_many(written, most):
        return Read(change, lines)
    pieces = [piece for patch in written for piece in _smaller(patch, max(most // 4, 1))]
    hangs_on = weights if weights is not None else _hangs_on(ctx, links) if ctx is not None and links is not None else {}

    def weight(piece: Patch) -> int:
        there = in_the_change(piece.text)[piece.path]
        return sum(many for span, many in hangs_on.get(piece.path, ()) if not there.isdisjoint(span))

    scores = [weight(piece) for piece in pieces]
    taken, left, room = set[int](), most, MOST_TOKENS
    for n in sorted(range(len(pieces)), key=lambda n: (-scores[n], is_test_path(pieces[n].path), n)):
        if (many := _lines(pieces[n].text)) <= left and (size := estimate_tokens(pieces[n].text)) <= room:
            taken.add(n)
            left, room = left - many, room - size
    if not taken:  # each is too much by itself, such as one line of packed code: the beginning of the smallest is read (whole.split)
        taken.add(min(range(len(pieces)), key=lambda n: len(pieces[n].text)))
    unread = Counter[str]()
    for n, piece in enumerate(pieces):
        if n not in taken:
            unread[piece.path] += _lines(piece.text)
    held = {pieces[n].path for n in taken}
    said = {path: f"{many} changed lines{' of it' if path in held else ''}" for path, many in unread.items()}
    there = {patch.path for patch in patches(change)}
    return Read("".join(pieces[n].text for n in sorted(taken)), lines, said | {path: why for path, why in out.items() if path in there})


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


def _says_the_same(ctx: Context, known: Collection[str], *, same_path_only: bool = False) -> list[str]:
    """The files that only moved, or were laid out in another way: their syntax trees are the same."""
    out = []
    for f in ctx.diff.files:
        if f.new_path is None or f.old_path is None or f.new_path in known or not has_parser(f.new_path):
            continue
        if same_path_only and f.new_path != f.old_path:
            continue
        before, after = ("\n".join(side.lines(path)) for side, path in ((ctx.base, f.old_path), (ctx.head, f.new_path)))
        if (tree := said_in(f.new_path, after)) is not None and tree == said_in(f.old_path, before):
            out.append(f.new_path)
    return out


def reader_weights(ctx: Context) -> Mapping[str, list[tuple[range, int]]]:
    """The same selection weights as Around, before rendering any linked user."""
    things = [(thing.node, lines) for thing in altered(ctx) if (lines := _span(ctx, thing))]
    used = head_used_outside(ctx, {node.id for node, _ in things})
    links = Links(ctx.hix)
    out: defaultdict[str, list[tuple[range, int]]] = defaultdict(list)
    for node, lines in things:
        out[node.file_path].append((lines, len(links.users(node.id)) + (node.id in used)))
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
