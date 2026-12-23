"""Build one side of a review in its own process: ``python -P -m code_intel.review.side ARGS.json OUT.pickle``.

:meth:`code_intel.review.snapshot.SnapshotBuilder.pair` starts two of these, one per commit, so the base and head
graphs build at once. A plain ``python -m`` process, not multiprocessing: it never re-runs the caller's main script
(a caller reading its code from stdin made every multiprocessing worker die at start), and its stderr is the reason
when it fails. ARGS.json holds ``{repo, sha, root, cache_dir, version}``; OUT.pickle receives the fields of
:class:`code_intel.review.snapshot.Side`.
"""

from __future__ import annotations

import json
import pickle
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    from code_intel.review.snapshot import commit_side

    args = json.loads(Path(argv[0]).read_text())
    cache = Path(args["cache_dir"]) if args["cache_dir"] else None
    side = commit_side(Path(args["repo"]), args["sha"], Path(args["root"]), cache, args["version"])
    with open(argv[1], "wb") as f:
        pickle.dump(tuple(side), f, protocol=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
