"""How bad a remark is for the people who use the code: high, medium or low, with half a sentence why.

It says nothing about how well the remark is proven: that is :attr:`code_intel.review.issues.Issue.proof`. A typo can be proven and
a loss of data only claimed.

Two things make it: what the person who meets it sees, and how ordinary the input is that brings it about.

- high: a wrong result without a word, a crash, lost data or a security hole, in an ordinary use.
- medium: one of these in a special but real use; or an error message, a refused valid input or a clear slowdown in an ordinary one.
- low: everything else that is true.

One of code-intel's own rules has its grade from what a person sees when the rule is right (:data:`SEEN_BY_RULE`); a model's remark
from the model, which is asked by the rule above (:func:`ask`). A remark without a grade is never guessed about: it is "not graded"
and stands above the low ones.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from code_intel.review.issues import Issue

UNGRADED = "not graded"
#: Worst first: the order in which a review lists its remarks.
SEVERITIES = ("high", "medium", UNGRADED, "low")

#: The key that a model gives each issue. It stands before the confidence, which says something else.
KEY = '"severity": "<high|medium|low>", '


def ask(most: int | None = None) -> str:
    """The rule, as a model is asked by it, and the order of its answer: at most *most* issues, where there is a limit."""
    limit = f", at most {most}" if most is not None else ""
    return (
        "Severity comes from two things: what the person who meets it sees, and how ordinary the input is that brings it about. "
        "high = a wrong result without a word, a crash, lost data or a security hole, in an ordinary use; medium = one of these in a "
        "special but real use, or an error message, a refused valid input or a clear slowdown in an ordinary use; low = everything "
        "else that is true. How certain you are stands in the confidence alone. "
        f"List the issues worst first{limit}: high, then medium, then low, and within each the worse one first."
    )


#: What a person sees when a rule of code-intel's is right -> how bad that is.
_SEEN = {
    "the code raises an error": "high",
    "the result is wrong": "high",
    "code outside this repository breaks": "medium",
    "others have to wait": "medium",
    "the framework does not work as written": "medium",
    "nothing yet: the change is less complete or less clear": "low",
}
_ERROR, _WRONG, _OTHERS, _WAIT, _FRAMEWORK, _NOTHING = _SEEN
#: Every rule of :data:`code_intel.review.model.RULES` that is code-intel's own.
SEEN_BY_RULE = {
    "broken-call": _ERROR,
    "removed-still-referenced": _ERROR,
    "member-became-value": _ERROR,
    "public-api-break": _OTHERS,
    "override-drift": _WRONG,
    "untested-hub-change": _NOTHING,
    "logic-flip": _WRONG,
    "undoes-recent-fix": _WRONG,
    "field-contract": _ERROR,
    "required-field": _ERROR,
    "new-dead-code": _NOTHING,
    "description-contradiction": _NOTHING,
    "description-unclaimed-change": _NOTHING,
    "description-claim-unmet": _NOTHING,
    "description-tests": _NOTHING,
    "test-regression": _WRONG,
    "repo-rule-unmet": _NOTHING,
    "description-why": _NOTHING,
    "readds-fixed-code": _WRONG,
    "async-contract": _ERROR,
    "blocking-in-async": _WAIT,
    "swallowed-exception": _WRONG,
    "read-then-unconditional-write": _WRONG,
    "design-drift": _NOTHING,
    "unchecked-none": _ERROR,
    "framework-rule": _FRAMEWORK,
}


def of_rule(rule: str) -> tuple[str, str]:
    """The severity of what a rule of code-intel's own finds, and why."""
    seen = SEEN_BY_RULE.get(rule)
    return (_SEEN[seen], seen) if seen is not None else (UNGRADED, "")


def said(word: object) -> str:
    """The severity that a model named; a word that is none of them counts as none."""
    grade = str(word or "").strip().lower()
    return grade if grade in SEVERITIES else UNGRADED


def worst_first(issues: Iterable[Issue]) -> list[Issue]:
    """By severity; the order within one severity stays."""
    return sorted(issues, key=lambda i: SEVERITIES.index(i.severity))
