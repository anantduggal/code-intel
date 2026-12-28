"""Read history locally. When git needs a missing blob, fetch that path's missing versions together."""

from __future__ import annotations

import os
import re
import selectors
import subprocess
import threading
import time
from collections.abc import Generator
from contextlib import closing
from functools import partial
from pathlib import Path

from code_intel.advanced.gitutil import GitError, _text, git_env, run_git_bytes
from code_intel.git_settings import NO_NET
from code_intel.review import children

_MISSING = re.compile(r"fatal: (?:unable to read|Cannot read blob|could not fetch) ([0-9a-f]{40,64})\b")


class History:
    """One question, including the parallel log and blame. Only the explicit fetch uses the user's git settings."""

    def __init__(self, cwd: Path, path: str, seconds: float, git_dir: Path | None = None, rev: str | None = None):
        self.cwd, self.path, self.git_dir, self.rev = cwd, path, git_dir, rev or "HEAD"
        self._seconds = seconds
        self._deadline: float | None = None
        self._lock = threading.Lock()
        self._asked: set[str] = set()
        self.failure = ""

    def _left(self) -> float:
        if self._deadline is None:
            return float("inf")  # Local reads keep their individual timeouts until the first fetch.
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise GitError("Git history took too long.", timed_out=True)
        return left

    def _local(self, *args: str, timeout: float, ok: tuple[int, ...] = (0,)) -> bytes:
        # Older git ignores GIT_NO_LAZY_FETCH. It must not be able to start a transport on a local read either.
        offline = NO_NET | {"GIT_ALLOW_PROTOCOL": ""}
        return run_git_bytes(self.cwd, *args, git_dir=self.git_dir, timeout=min(timeout, self._left()), more_env=offline, ok=ok)

    def read(self, *args: str, timeout: float) -> bytes:
        tried: set[str] = set()
        while True:
            try:
                return self._local(*args, timeout=timeout)
            except GitError as exc:
                missing = _MISSING.search(str(exc))
                if not missing or missing[1] in tried or os.environ.get("GIT_NO_LAZY_FETCH") == "1":
                    raise
                oid = missing[1]
            tried.add(oid)
            with self._lock:
                if self.failure:
                    raise GitError(self.failure)
                if oid in self._asked:  # the other reader fetched it while this one was waiting
                    continue
                if self._deadline is None:
                    self._deadline = time.monotonic() + self._seconds
                try:
                    self._bring(oid, args)
                except GitError as exc:
                    self.failure = str(exc)
                    raise

    def text(self, *args: str, timeout: float) -> str:
        return _text(self.read(*args, timeout=timeout))

    def _versions(self, path: str) -> set[str]:
        rows = self._local(
            "rev-list", "--objects", "--missing=print", "--full-history", self.rev, "--", f":(literal){path}", timeout=self._left()
        )
        return {row[1:].decode("ascii") for row in rows.splitlines() if row.startswith(b"?")}

    def _diff_objects(self, args: tuple[str, ...]) -> set[str]:
        # A diff needs the two endpoints together, not the intervening history of every caller and callee.
        span = args[args.index("--end-of-options") + 1 :]
        only_moves = ("--diff-filter=AD",) if "--name-status" in args else ()
        raw = self._local(
            "diff",
            "--no-ext-diff",
            "--raw",
            "--no-abbrev",
            "--no-renames",
            "-z",
            *only_moves,
            "--end-of-options",
            *span,
            timeout=self._left(),
        )
        changed = {oid for header in raw.split(b"\0")[::2] for oid in header.split()[2:4]}
        # A pathspec can hide an endpoint commit that did not itself change the paths. Filter by the diff IDs instead.
        return self._missing_at(changed, *span[:2])

    def _missing_at(self, changed: set[bytes], *revs: str) -> set[str]:
        rows = self._local("rev-list", "--no-walk", "--objects", "--no-object-names", "--missing=print", *revs, timeout=self._left())
        return {row[1:].decode("ascii") for row in rows.splitlines() if row.startswith(b"?") and row[1:] in changed}

    def _log_fields(self) -> Generator[bytes, None, None]:
        """Read NUL-delimited fields only until we know the commit. Closing the iterator ends the Git group."""
        argv = ["git", "log", "-m", "--no-renames", "--diff-filter=DM", "--raw", "--no-abbrev", "--format=%H", "-z", self.rev]
        env = git_env(self.git_dir) | NO_NET | {"GIT_ALLOW_PROTOCOL": ""}
        try:
            with children.Children() as group:
                proc = group.git(argv, cwd=self.cwd, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                assert proc.stdout
                with proc.stdout, selectors.DefaultSelector() as ready:
                    ready.register(proc.stdout, selectors.EVENT_READ)
                    tail = b""
                    while ready.select(self._left()):
                        chunk = os.read(proc.stdout.fileno(), 8192)
                        if not chunk:
                            if proc.wait(timeout=self._left()) or tail:
                                raise GitError("Git could not read the rename history.")
                            return
                        fields = (tail + chunk).split(b"\0")
                        tail = fields.pop()
                        yield from fields
        except subprocess.TimeoutExpired as exc:
            raise GitError("Git history took too long.", timed_out=True) from exc
        except OSError as exc:
            raise GitError("Git could not read the rename history.") from exc
        raise GitError("Git history took too long.", timed_out=True)

    def _before_rename(self, oid: bytes) -> set[str]:
        # Git compares the new file with every deletion before it knows the old name. Group by commit,
        # including comparisons against each parent of a merge. Only the next miss identifies the older path.
        commit = b""
        deleted: dict[bytes, bytes] = {}
        with closing(self._log_fields()) as rows:
            for row in rows:
                if not row.lstrip().startswith(b":"):
                    if row != commit:
                        if oid in deleted:
                            break
                        commit = row
                        deleted.clear()
                    continue
                name = next(rows)
                old, _, status = row.split()[2:]
                if status == b"D":
                    deleted[old] = name
                elif old == oid:
                    deleted = {oid: name}
                    break
        if oid not in deleted:
            return set()
        if len(deleted) == 1:  # A lone predecessor already gives us the earlier path.
            return self._versions(os.fsdecode(deleted[oid]))
        return self._missing_at(set(deleted), commit.decode("ascii") + "^@")

    def _bring(self, oid: str, args: tuple[str, ...]) -> None:
        config = self._local("config", "--type=bool", "--get-regexp", r"^remote\..*\.promisor$", "^true$", timeout=self._left(), ok=(0, 1))
        if not config:
            raise GitError("Git is missing file contents and has no remote for them.")
        remote = os.fsdecode(config.splitlines()[0]).removeprefix("remote.").removesuffix(".promisor true")
        gone = self._diff_objects(args) if args[0] == "diff" else self._versions(self.path)
        if args[0] != "diff" and oid not in gone:
            gone = self._before_rename(oid.encode())
        gone.add(oid)
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
        env.pop("GIT_WORK_TREE", None)
        env.pop("GIT_DIR", None)
        if self.git_dir:
            env["GIT_DIR"] = str(self.git_dir)
        argv = [
            "git",
            "-c",
            "fetch.negotiationAlgorithm=noop",
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--recurse-submodules=no",
            "--filter=blob:none",
            "--no-auto-maintenance",
            "--quiet",
            "--stdin",
            "--",
            remote,
        ]
        # A timed-out git can leave its transport running. Own the whole process group until it exits.
        run = partial(children.run_git, argv, cwd=self.cwd, env=env, input=("\n".join(sorted(gone)) + "\n").encode(), timeout=self._left())
        try:
            done = children.Children().call(run)
        except subprocess.TimeoutExpired as exc:
            raise GitError("The remote did not send the missing file history in time.", timed_out=True) from exc
        except OSError as exc:
            raise GitError("Git could not start the history fetch.") from exc
        if done.returncode:
            raise GitError("Git could not fetch the missing file history from the remote.")
        self._asked.update(gone)
