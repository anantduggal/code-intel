"""Check proposed deletions against a local checkout with its dependencies already installed.

    python -m eval.dead.polyglot --repo ./shop --compile 'go build ./...' --compile 'go vet ./...' \
        --tests 'go test ./...' --library cart.go:42:unused

Only run against code you trust. The commands run in temporary copies, with no shell expansion.
"""

from __future__ import annotations

import argparse
import json
import shlex
from dataclasses import asdict
from pathlib import Path

from eval.dead.polyglot.declarations import Claim
from eval.dead.polyglot.deletion import Checks, grade


def _claim(value: str) -> Claim:
    try:
        file, line, name = value.rsplit(":", 2)
        number = int(line)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected FILE:LINE:NAME") from exc
    if not file or Path(file).is_absolute() or ".." in Path(file).parts or number < 1 or not name:
        raise argparse.ArgumentTypeError("expected a repository-relative file, positive line and identifier")
    return Claim(file, number, name)


def _command(value: str) -> tuple[str, ...]:
    args = tuple(shlex.split(value))
    if not args:
        raise argparse.ArgumentTypeError("expected a command")
    return args


def main(argv: list[str] | None = None) -> None:
    """Write one JSON verdict per unique claim and abort on a failing control."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--compile", action="append", required=True, type=_command, help="repeat for additional compiler checks")
    parser.add_argument("--tests", required=True, type=_command)
    parser.add_argument("--library", action="store_true", help="separate externally visible declarations from dead code")
    parser.add_argument("claims", metavar="FILE:LINE:NAME", nargs="+", type=_claim)
    args = parser.parse_args(argv)
    checks = Checks(tuple(args.compile), args.tests, library=args.library)
    for result in grade(args.repo, args.claims, checks):
        print(json.dumps(asdict(result)), flush=True)


if __name__ == "__main__":
    main()
