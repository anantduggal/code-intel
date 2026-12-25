"""Preview the combined changelog, check one pull request, or apply it in a release checkout."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

LOG = Path("CHANGELOG.md")
CHANGES = Path("changes")


def unreleased(lines: list[str]) -> int:
    """Where the full list begins. What stands above it, the short version, is written by hand."""
    start = next((i for i, line in enumerate(lines) if line.rstrip() == "## Unreleased"), None)
    if start is None:
        raise ValueError("CHANGELOG.md has no Unreleased section")
    return start


def full_list(commit: str) -> list[str]:
    log = subprocess.run(["git", "show", "--end-of-options", f"{commit}:{LOG}"], capture_output=True, check=True).stdout
    lines = log.decode().splitlines(keepends=True)
    return lines[unreleased(lines) :]


def check_pr(base: str, head: str = "HEAD") -> None:
    """Require this PR to add one entry without modifying the notes it inherited. It may also write in the short version."""
    result = subprocess.run(
        ["git", "diff", "--no-renames", "--name-status", "-z", "--end-of-options", base, head, "--", str(LOG), str(CHANGES)],
        capture_output=True,
        text=True,
        check=True,
    )
    match result.stdout.split("\0"):
        case [*log, "A", name, ""] if Path(name).parent == CHANGES and Path(name).suffix == ".md":
            if not log or (log == ["M", str(LOG)] and full_list(base) == full_list(head)):
                return
    raise ValueError(
        "Add one changes/<name>.md and leave existing entries unchanged. In CHANGELOG.md only what stands above '## Unreleased' is written by hand."
    )


def check_merge(open_heads: set[str]) -> None:
    """GitHub merges the PR tip (second parent) into the tested base (first parent)."""
    history = subprocess.run(
        ["git", "rev-list", "--first-parent", "HEAD^1..HEAD^2"], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    # Skip the PR's own tip. A stacked PR owns the commits above the nearest open parent.
    for commit in history[1:]:
        if commit in open_heads:
            check_pr(commit, "HEAD^2")
            return
    check_pr("HEAD^1")


def render() -> tuple[str, list[Path]]:
    """Validate the whole batch before changing the release checkout."""
    if LOG.is_symlink() or CHANGES.is_symlink():
        raise ValueError("The changelog and changes directory must not be symbolic links.")
    lines = LOG.read_bytes().decode().splitlines(keepends=True)
    start = unreleased(lines)
    sections = {}
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## "):
            break
        if lines[i].startswith("### "):
            sections[lines[i][4:].strip()] = i

    entries: dict[str, list[str]] = defaultdict(list)
    paths = sorted(CHANGES.iterdir()) if CHANGES.exists() else []
    for path in paths:
        if path.suffix != ".md" or path.is_symlink() or not path.is_file():
            raise ValueError(f"{path} must be a regular Markdown file")
        section, _, text = path.read_text(encoding="utf-8").partition("\n")
        bullet = text.strip()
        if section not in sections:
            raise ValueError(f"{path} must start with one of {', '.join(sections)}")
        first, _, rest = bullet.partition("\n")
        if (
            not first.startswith("- ")
            or not first[2:].strip()
            or any(line.strip() and not line.startswith("  ") for line in rest.splitlines())
        ):
            raise ValueError(f"{path} needs one '- ' bullet with indented continuation lines")
        entries[section].append(bullet + "\n")
    for section, bullets in entries.items():
        lines[sections[section]] += "".join(bullets)
    return "".join(lines), paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--base", help="check the PR diff against this commit")
    mode.add_argument("--pull-request", action="store_true", help="check a GitHub merge with open PR commit IDs on stdin")
    mode.add_argument("--apply", action="store_true", help="update CHANGELOG.md and consume the entries in a release checkout")
    args = parser.parse_args()
    try:
        if args.pull_request:
            check_merge(set(sys.stdin.read().splitlines()))
        elif args.base:
            check_pr(args.base)
        text, paths = render()
        if args.base or args.pull_request:
            return 0
        if not args.apply:
            sys.stdout.write(text)
        elif paths:
            with tempfile.TemporaryDirectory(dir=LOG.parent) as folder:
                staged = Path(folder) / LOG.name
                staged.write_bytes(text.encode())
                os.replace(staged, LOG)
            for path in paths:
                path.unlink()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
