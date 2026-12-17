"""A review's memory grows with the change it reviews, not with a constant per file."""

from __future__ import annotations

import tracemalloc

from code_intel.review.engine import review

VENDORED = "".join(f"def f{i}(x):\n    return f{i - 1}(x) + 1 if x else {i}\n\n\n" for i in range(1, 25))


def test_a_review_of_a_change_that_adds_many_files_stays_small(git_repo):
    """Memory grows with the change, not with a constant per file: a change vendoring a tree of new files once held
    ten million line numbers per file and took a 40 GB machine down."""
    repo = git_repo("vendor")
    repo.write("pkg/__init__.py", "")
    repo.commit("an empty package")
    for i in range(12):
        repo.write(f"pkg/vendored_{i}.py", f"def f0(x):\n    return x\n\n\n{VENDORED}")
    repo.commit("vendor 12 modules")
    tracemalloc.start()
    try:
        report = review(repo.path, "HEAD~1..HEAD")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(report.changed) == 12 * 25 and peak < 64 * 2**20
