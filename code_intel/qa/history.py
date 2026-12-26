"""The fix that wrote a line which a change takes away although it is still needed.

That a change touches what a fix wrote is no finding: the fix mostly stays in effect. Of 36 such warnings on 108 real changes one was of use, and
that one for a value that was still read. So the fix is named only with a finding that shows the break: a function, a parameter or a field that
goes, or takes something else, while other code uses it as it was. The finding says in one sentence more which commit wrote the line, and when. It
gets no evidence more: each piece of that is a place that breaks, and the line that goes is none. Nor does it get graver or surer.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from code_intel.models import Node
from code_intel.review.checks import Context, class_id_of
from code_intel.review.describe import Reason, why_of_lines
from code_intel.review.model import Finding


def name_the_fix(ctx: Context, findings: Iterable[Finding]) -> None:
    """Adds to each finding of a proven break who wrote the line that goes, if a fix did. Git is asked once for each file."""
    repo, breaks = ctx.base.repo, [f for f in findings if f.severity == "error"]
    if repo is None or not breaks:
        return  # a folder without a history, or nothing to add to
    was = {new: old for old, new in ctx.renamed.items()}
    comes = {text.strip() for changed in ctx.diff.files for hunk in changed.hunks for text in hunk.added.values()}
    broken: dict[str, dict[int, list[Finding]]] = defaultdict(lambda: defaultdict(list))
    for f in breaks:
        path, line = (f.path, f.line) if f.side == "LEFT" else _in_the_base(ctx, was, f)
        # It goes if the change takes it away and adds it nowhere: a definition may only have moved, or have lost a parameter on another line
        if line is not None and line in ctx.removed_by_file.get(path, ()) and ctx.base.line(path, line).strip() not in comes:
            broken[path][line].append(f)
    for path, lines in broken.items():
        for reason in why_of_lines(ctx.ancestry(repo), path, sorted(lines), blocks=len(lines)):
            for line in reason.lines if reason.is_code_fix else ():
                for f in lines[line]:
                    f.facts["written_by"] = said = _said(reason, path, line)
                    f.message += f" {said}"


def _in_the_base(ctx: Context, was: dict[str, str], f: Finding) -> tuple[str, int | None]:
    """(path, line) where the definition begins in the base that *f* is about and on whose first line it stands in the head; no line if there is none."""
    new = next((n for n in ctx.hix.by_file.get(f.path, ()) if n.start_line == f.line and f.symbol in _names_of(n, was)), None)
    old = ctx.bix.symbols.get(was.get(new.id, new.id)) if new is not None else None
    return (old.file_path, old.start_line) if old is not None else ("", None)


def _names_of(new: Node, was: dict[str, str]) -> tuple[str | None, ...]:
    """What a finding about the definition *new* can have as its symbol: its id, the one it had, and for a constructor its class."""
    return new.id, was.get(new.id), class_id_of(new) if new.name == "__init__" else None


def _said(commit: Reason, path: str, line: int) -> str:
    """In the words of the commit: what its subject calls a fix can have been something else, so it is not called one here."""
    at = f"{path}:{line} before this change"
    return f'The line that goes, {at}, was written on {commit.written} by {commit.sha[:8]} "{commit.subject[:80]}".'
