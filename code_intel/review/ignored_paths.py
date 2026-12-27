"""Which deleted paths are ignored by the reviewed head's own Git rules."""

from __future__ import annotations

import os
from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from code_intel.repo_top import git_env
from code_intel.review.children import current, run_git
from code_intel.review.scratch import scratch_folder
from code_intel.review.snapshot import WORKTREE, git, working_files
from code_intel.review.sources import read_blob, read_listed

if TYPE_CHECKING:
    from code_intel.review.linemap import Diff
    from code_intel.review.sources import Snapshot


def ignored_deleted(repo: Path, diff: Diff, snapshot: Snapshot | None = None) -> set[str]:
    """Ask Git with only the head's applicable .gitignore files, even when its checkout is elsewhere."""
    paths = sorted({file.old_path for file in diff.files if file.old_path and file.new_path is None})
    if not paths or not diff.head:
        return set()
    rules = sorted({str(folder / ".gitignore") for path in paths for folder in PurePosixPath(path).parents})
    if diff.head == WORKTREE:
        if snapshot is not None:
            contents = {name: snapshot.source(name) for name in rules if not (snapshot.root / name).is_symlink()}
        else:
            files = working_files(repo)
            contents = {name: read_listed(repo, name, files) for name in rules if not (repo / name).is_symlink()}
    elif snapshot is not None and snapshot.repo is None:
        contents = {name: snapshot.source(name) for name in rules if not (snapshot.root / name).is_symlink()}
    else:
        # git itself skips symlinked .gitignore files. Ask the commit for their modes before reading its blobs.
        held = git(repo, "--literal-pathspecs", "ls-tree", "-z", diff.head, "--", *rules, binary=True)
        assert isinstance(held, bytes)
        entries = (entry.partition("\t") for entry in os.fsdecode(held).split("\0") if entry)
        contents = {name: read_blob(repo, diff.head, name) for mode, _, name in entries if mode.startswith("100")}
    present = {name: data for name, data in contents.items() if data}
    if not present:
        return set()
    # A private work tree keeps local and global excludes, index state and other checkout contents out of the decision.
    env = {name: value for name, value in git_env().items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    children = current.get()
    using_scratch = children.using_scratch() if children is not None else nullcontext()
    with using_scratch, scratch_folder() as root:
        run_git(["git", "init", "--quiet", "--template="], cwd=root, env=env, timeout=30).check_returncode()
        for name, data in present.items():
            if children is not None:
                children.check()
            file = root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        result = run_git(
            ["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "--no-index", "-z", "--stdin"],
            cwd=root,
            env=env,
            input=os.fsencode("".join(f"./{path}\0" for path in paths)),
            timeout=30,
        )
        if result.returncode not in (0, 1):
            result.check_returncode()
    return {name.removeprefix("./") for name in os.fsdecode(result.stdout).split("\0") if name}
