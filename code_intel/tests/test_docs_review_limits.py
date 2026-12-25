"""The limits that docs/review.md names are the ones the review works with."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.qa import test_runs as runs
from code_intel.review import (
    anchor,
    backend,
    crosscheck,
    data_sites,
    design,
    facts,
    issues,
    llm,
    package_contracts,
    peers,
    unit_pass,
    unit_review,
    verify,
)

PAGE = Path(__file__).resolve().parents[2] / "docs" / "review.md"
WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}


LIMITS = [
    ("are at most {} facts", facts.BLOCK_CAP),
    ("the riskiest first (at most {})", llm.WALK_MAX),
    ("next most likely up to {},", llm.FILL_TO),
    ("reaches a changed symbol within {} calls", verify.CLAIM_HOPS),
    ("{} lines either side of its place at the base and the head", crosscheck.RADIUS),
    ("up to {} turns", backend.AGENT_TURNS),
    ("DESIGN NOTES, at most {}:", design.MAX_NOTES),
    ("they fit the unit's {} tokens", unit_review.UNIT_TOKENS),
    ("the call line and the {word} lines after it", unit_review.CALL_AFTER),
    ("At most {} callers,", unit_review.MAX_CALLERS),
    ("callers, {} callees and", unit_review.MAX_CALLEES),
    ("callees and {} tests are shown", unit_review.MAX_TESTS),
    ("A body over {} tokens keeps", unit_review.BODY_TOKENS),
    ("each changed line with {} lines around it", unit_review.CHANGE_CONTEXT),
    ("A change with more than {} units", unit_pass.MAX_UNITS),
    ("is made once more after {} seconds", unit_pass.UNIT_RETRY_WAIT),
    ("or at least {} characters of one", unit_pass.QUOTE_MIN),
    ("Unit calls and verify calls run up to {} at once", unit_pass.UNIT_WORKERS),
    ("lies within {} lines of a changed hunk", anchor.CONTEXT),
    ("up to {word} other calls of each", peers.SIBLINGS),
    ("A name with more than {} other places is named, not listed", data_sites.COMMON),
    ("a call site, to depth {}, outside test code", issues.DEPTH),
    ("the {} nearest are listed per symbol", facts.MAX_CALLERS),
    ("code-intel's selection finds (the {} closest)", facts.MAX_TESTS),
    ("On a repository of more than {} tracked files", runs.BIG_REPO),
    ("its own calls (at most {} functions,", package_contracts.MAX_FUNCTIONS),
    ("functions, about {} tokens)", package_contracts.UNIT_TOKENS),
    ("contracts, about {} tokens at most", package_contracts.CHANGE_TOKENS),
]


@pytest.mark.parametrize(("sentence", "limit"), LIMITS, ids=[s for s, _ in LIMITS])
def test_a_limit_in_the_review_docs_is_the_one_in_the_code(sentence: str, limit: float) -> None:
    said = sentence.format(f"{limit:,g}" if limit < 1_000 else f"{int(limit):,}", word=WORDS.get(int(limit)))
    page = " ".join(PAGE.read_text(encoding="utf-8").split())
    assert said in page, (
        f"docs/review.md does not say {said!r}: the code has {limit}; change the page, or this row if the sentence was reworded"
    )
