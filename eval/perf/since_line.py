"""Cost of the "since the last report" line (decision 0028): what one push adds to ``code-intel pr``.

    python eval/perf/since_line.py

Times the work the line adds on a push: write the previous report's state, read it back from the comment, compare
it with the new report, and write the new state. Two sizes: a typical pull request (40 changed symbols, 40 outside
callers, 40 findings) and the cap, where every list holds ``MAX_ITEMS`` entries. Prints the median and the maximum
of 50 runs each, and the state line's size. No graph, network or API request is involved.
"""

from __future__ import annotations

import statistics
import sys
import time
from typing import Any

from code_intel.pr.since import MAX_ITEMS, read_state, since_line, state_comment

RUNS = 50


def report(n: int, salt: str = "") -> dict[str, Any]:
    """A report with n changed symbols and n outside callers, and min(n, 100) failing findings."""
    return {
        "changed": [{"id": f"pkg/mod{i % 50}.py:fn{i}{salt}:Function", "name": f"fn{i}{salt}"} for i in range(n)],
        "outside_callers": [{"id": f"pkg/use{i}.py:caller{i}{salt}:Function"} for i in range(n)],
        "findings": [{"id": f"{i:012x}{salt}", "severity": "error"} for i in range(min(n, 100))],
        "checks": {"schema": "code-intel.review/1", "notes": []},
        "counts": {"affected": n * 3},
    }


def main() -> None:
    # the typical push changes every symbol (salt), so each list is compared in full; at the cap nothing changes
    for label, n, salt in (("typical", 40, "x"), ("at the cap", MAX_ITEMS, "")):
        previous, current = report(n), report(n, salt)
        times = []
        for _ in range(RUNS):
            start = time.perf_counter()
            line = state_comment(previous, "a" * 40)
            since_line(read_state(line), current, "b" * 40)
            state_comment(current, "b" * 40)
            times.append((time.perf_counter() - start) * 1000)
        print(f"{label}: n={n} median {statistics.median(times):.2f} ms, max {max(times):.2f} ms over {RUNS}; state line {len(line)} chars")
    print(f"python {sys.version.split()[0]}")


if __name__ == "__main__":
    main()
