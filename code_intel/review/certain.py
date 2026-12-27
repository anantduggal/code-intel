"""What the code graph is certain of in a change: a call that no longer fits what it calls, a name that is gone and still used.
A model that has the graph checks each: one is an issue when it is confirmed by a line of the project."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from typing import TYPE_CHECKING

from code_intel.review.checks import (
    ALL_CHECKS,
    check_hub_changes,
    check_new_dead_code,
    check_override_drift,
    check_public_api,
    run_checks,
)
from code_intel.review.engine import _merge
from code_intel.review.fields import check_field_contracts
from code_intel.review.issues import Issue, from_graph
from code_intel.review.model import Finding, Report
from code_intel.review.required_fields import check_required_fields

if TYPE_CHECKING:
    from code_intel.review.checks import Context

#: These find no error, whatever they find, only what somebody has to look at. So nobody reads it here, and the search for the tests that reach
#: each changed function would be most of the work.
_NO_ERROR = (check_public_api, check_override_drift, check_hub_changes, check_new_dead_code)
_CHECKS = (*(check for check in ALL_CHECKS if check not in _NO_ERROR), check_field_contracts, check_required_fields)


def certain(ctx: Context, rules_off: Collection[str] = ()) -> list[Issue]:
    """The errors that the checks find, but for those of *rules_off*, as the issues of a review with the graph have them, the worst first."""
    checked = [f for each in run_checks(ctx, _CHECKS) if each.rule not in rules_off and (f := _without_doubt(each)) is not None]
    return from_graph(Report("", "", "", "", findings=_merge(checked)), with_model=True, every_place=True)[0]


def _without_doubt(f: Finding) -> Finding | None:
    """A finding with every place, and with the lines alone that the graph is sure of. The others are errors as well, and somebody has to look at them."""
    if not f.doubtful:
        return replace(f, evidence=f.places, more=[])
    left = [e for e in f.places if f"{e.path}:{e.line}" not in f.doubtful]
    sites = f.facts.get("sites", len(f.places))
    title = f.title.replace(f"{sites} reference(s)", f"{sites - len(f.doubtful)} reference(s)")
    return replace(f, evidence=left, more=[], title=title) if left else None
