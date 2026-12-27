"""Which lines do not fit any more what the change altered: ``diff-impact`` judges how each calls it (:mod:`code_intel.pr.verdict`), and
:mod:`code_intel.review.contract_changes` what each does with that which a function of Python gives back now, and :mod:`code_intel.review.other_types`
who relies on what a type was. Only these are claimed: of the rest
:mod:`code_intel.review.ways.relying` asks."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING

from code_intel.pr.breaking import Broken, broken_lines
from code_intel.review.checks import is_test_path, qual_of
from code_intel.review.contract_changes import changed_contracts
from code_intel.review.other_types import of_another_type
from code_intel.review.snapshot import working_files
from code_intel.review.sources import WORKTREE, as_lines, read_listed
from code_intel.review.ways import BREAKS, RELIES, Place

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.ways.links import Around


def _broken(ctx: Context) -> list[Broken]:
    """The judge reads the files of a working tree as they are at that moment, and the review has them as they were when it began."""
    head = ctx.head
    repo = ctx.base.repo or head.repo or head.copied or head.root
    own = ctx.base.root.parent  # both sides of a review lie in it, and it is gone when the review is over
    found = broken_lines(
        ctx.hix, repo, ctx.diff, own if ctx.base.sha != WORKTREE and own.is_dir() else None, ctx.names if head.sha != WORKTREE else None
    )
    if head.sha != WORKTREE:
        return found
    files = working_files(repo)

    def is_edited(path: str) -> bool:
        return as_lines((read_listed(repo, path, files) or b"").decode("utf-8", "replace")) != head.lines(path)

    if any(f.new_path and is_edited(f.new_path) for f in ctx.diff.files):
        raise RuntimeError("the files of the change were edited while the review read them")
    return [one for one in found if not is_edited(one.path)]


def places(ctx: Context, links: Around) -> Iterator[Place]:
    """One claim for a line, whatever it uses of what changed."""
    said: defaultdict[tuple[str, int], dict[str, tuple[bool, str]]] = defaultdict(dict)
    for one in _broken(ctx):
        said[one.path, one.line][one.of] = (True, one.why)
    for one in of_another_type(ctx, links):
        said[one.path, one.line].setdefault(one.of, (one.is_sure, one.why))
    called = set(said)  # of these it is judged how they call it, of the others only what they do with what comes back
    for node, change in changed_contracts(ctx):
        for at in change.at_risk if change.kind != "raises" else ():  # what is not raised here any more can be raised by what this calls
            if at.line and not is_test_path(at.path):
                is_sure = (at.path, at.line) not in change.has_a_default
                said[at.path, at.line].setdefault(node.id, (is_sure, f"it {change.what} (line {change.line}), and {at.note}"))
    links.broken.update(said)
    for (path, line), whys in sorted(said.items()):  # each line by itself: only the first of a place has its note above it
        by_why: defaultdict[tuple[bool, str], list[str]] = defaultdict(list)
        for of, why in sorted(whys.items()):
            by_why[why].append(f"`{qual_of(of)}`")
        claim = "; ".join(
            f"{'does' if is_sure else 'may'} not fit {' and '.join(dict.fromkeys(names))} any more: {why}"
            for (is_sure, why), names in by_why.items()
        )
        kind = BREAKS if (path, line) in called else RELIES
        yield Place(path, (line,), f"{claim}. Does it break here?", 1, min(whys), kind, claims=claim)
