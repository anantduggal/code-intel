"""Graph snapshots of a git ref (or the working tree) for review.

A review compares two graphs: the code before the change and the code after it. Each side is built in memory
from the files of one tree, with the stages a review reads (symbols, imports, calls, heritage, types, entry
points, dead code) and without the slow, repo-global ones (communities, processes, coupling, KuzuDB, search
indexes). A ref is read with ``git archive`` into a scratch folder, so the working tree is never touched; the
folder goes when the review ends, also when it is stopped (:mod:`code_intel.review.scratch`).

Built snapshots are cached by tree id under ``<cache_dir>/<tree>.pickle``: the base side of a PR is built once.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import pickle
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Self

from code_intel.graph import KnowledgeGraph
from code_intel.review.scratch import ScratchDir

if TYPE_CHECKING:
    from pipeline.build import RepoPlan
    from pipeline.ts_real_paths import TsSource

logger = logging.getLogger(__name__)

WORKTREE = "WORKTREE"  # pseudo-ref: the files on disk, staged or not
OWN_DIR = ".code-intel/"  # code-intel's own output folder: never part of a reviewed tree
_CACHE_VERSION = "review-snapshot-1"


@dataclass
class Snapshot:
    """One side of a review: its graph plus the source text the checks quote."""

    ref: str
    sha: str  # commit sha, or WORKTREE
    root: Path  # folder holding the files of this side (scratch for a ref, the repo for WORKTREE)
    graph: KnowledgeGraph
    files: list[str] = field(default_factory=list)
    repo: Path | None = None  # the git repository, to read a file back once the scratch copy is gone
    _lines: dict[str, list[str]] = field(default_factory=dict, repr=False)
    _known: frozenset[str] | None = field(default=None, repr=False, compare=False)  # self.files, to test membership

    def lines(self, rel_path: str) -> list[str]:
        """Source lines of a file of this side ([] when it is absent or unreadable)."""
        if rel_path not in self._lines:
            try:
                self._lines[rel_path] = (self.root / rel_path).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                self._lines[rel_path] = self._from_git(rel_path)
        return self._lines[rel_path]

    def _from_git(self, rel_path: str) -> list[str]:
        known = getattr(self, "_known", None)  # a snapshot pickled before the field has none
        if known is None:
            known = self._known = frozenset(self.files)
        if self.repo is None or self.sha in (WORKTREE, "") or len(self.sha) < 40 or rel_path not in known:
            return []
        data = read_blob(self.repo, self.sha, rel_path)
        return data.decode("utf-8", errors="replace").splitlines() if data is not None else []

    def line(self, rel_path: str, lineno: int | None) -> str:
        ls = self.lines(rel_path)
        if lineno is None or not (1 <= lineno <= len(ls)):
            return ""
        return ls[lineno - 1]


#: blob readers kept open, one per (repository, commit): a review reads two sides, a gate a few reviews at once. Past
#: this many, idle ones close (a long-running server reviews many commits); a reader in use is never closed
MAX_READERS = 8
_READERS: dict[tuple[str, str], _Blobs] = {}
_READERS_LOCK = threading.Lock()


class _Blobs:
    """The files of one commit, read through one ``git cat-file --batch`` process. A side whose scratch copy is gone
    (a cached snapshot) reads back every file a check scans: one ``git show`` each took ~10 ms, minutes on a large
    repository. Not on the snapshot, which is pickled."""

    def __init__(self, repo: Path, sha: str) -> None:
        self.sha = sha
        self.lock = threading.Lock()
        self.proc = subprocess.Popen(
            ["git", "cat-file", "--batch"], cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )

    def read(self, rel_path: str) -> bytes | None:
        """The file's bytes at the commit; None when git says it is absent there or not a file. Raises OSError when
        the process fails or ends mid-object: its stream is then out of step, and the reader must go."""
        if self.proc.stdin is None or self.proc.stdout is None:
            raise OSError("git cat-file has no pipes")
        with self.lock:
            self.proc.stdin.write(f"{self.sha}:{rel_path}\n".encode())
            self.proc.stdin.flush()
            header = self.proc.stdout.readline().split()  # "<oid> <type> <size>", or "<name> missing"
            if not header:
                raise OSError("git cat-file ended")
            if len(header) != 3 or not header[2].isdigit():
                return None
            size = int(header[2])
            data = self.proc.stdout.read(size + 1)  # the content, then a newline of the protocol's own
            if len(data) != size + 1:
                raise OSError("git cat-file ended mid-object")
        return data[:-1] if header[1] == b"blob" else None

    def close(self) -> None:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def read_blob(repo: Path, sha: str, rel_path: str) -> bytes | None:
    """*rel_path*'s bytes at commit *sha*: None only when git says it is absent there or not a file. A reader that
    fails mid-read is dropped and the read retried once on a fresh one; past that, one ``git show`` reads it."""
    if "\n" in rel_path:  # the batch protocol is line-based
        return None
    for _ in range(2):
        reader = _reader(repo, sha)
        try:
            return reader.read(rel_path)
        except (OSError, ValueError):
            _drop(repo, sha, reader)
    res = subprocess.run(["git", "show", f"{sha}:{rel_path}"], cwd=repo, capture_output=True, timeout=60, check=False)
    return res.stdout if res.returncode == 0 else None


def _reader(repo: Path, sha: str) -> _Blobs:
    key = (str(repo), sha)
    with _READERS_LOCK:
        reader = _READERS.get(key)
        if reader is None or reader.proc.poll() is not None:
            reader = _READERS[key] = _Blobs(repo, sha)
            idle = [(k, r) for k, r in _READERS.items() if r is not reader and r.lock.acquire(blocking=False)]
            for k, r in idle[: max(0, len(_READERS) - MAX_READERS)]:  # the oldest idle ones
                del _READERS[k]
                r.close()
            for _, r in idle:  # a thread that took a closed one before this fails its write, and retries afresh
                r.lock.release()
        return reader


def _drop(repo: Path, sha: str, reader: _Blobs) -> None:
    with _READERS_LOCK:
        if _READERS.get((str(repo), sha)) is reader:
            del _READERS[(str(repo), sha)]
    reader.proc.kill()
    reader.proc.wait()


atexit.register(lambda: [r.close() for r in list(_READERS.values())])


def git(repo: Path, *args: str, check: bool = True, binary: bool = False, stdin: str | None = None,
        timeout: float = 120) -> str | bytes:
    """Run git in *repo*; ``--`` guards are the caller's job for paths, refs are validated by rev-parse first. Text
    output replaces the bytes it cannot decode, as worktree reads do: a file in another encoding must not stop a
    review."""
    res = subprocess.run(["git", *args], cwd=repo, capture_output=True, check=False, text=not binary,
                         errors=None if binary else "replace", input=stdin, timeout=timeout)
    if check and res.returncode != 0:
        err = res.stderr if isinstance(res.stderr, str) else res.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {err.strip()[:300]}")
    return res.stdout


def resolve_ref(repo: Path, ref: str) -> str:
    """The commit sha of *ref*; refuses option-looking refs (a ref is never passed through as an option)."""
    if ref.startswith("-"):
        raise ValueError(f"refusing ref that looks like an option: {ref!r}")
    out = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", check=False)
    sha = str(out).strip()
    if not sha:
        raise ValueError(f"unknown git ref: {ref!r}")
    return sha


def tree_id(repo: Path, sha: str) -> str:
    return str(git(repo, "rev-parse", f"{sha}^{{tree}}")).strip()


def tracked_at(repo: Path, sha: str) -> list[str]:
    out = str(git(repo, "ls-tree", "-r", "-z", "--name-only", sha))
    return [f for f in out.split("\x00") if f]


#: ``git archive`` applies a repository's smudge filters. Git LFS's fetches each large file, and fails without the
#: network or a login; a review reads source, so it takes LFS pointer files as they are stored.
LFS_AS_STORED = ("-c", "filter.lfs.required=false", "-c", "filter.lfs.smudge=cat", "-c", "filter.lfs.process=")


def extract(repo: Path, sha: str, dest: Path) -> None:
    """Write the files of commit *sha* under *dest* (streamed ``git archive``; only regular files, no symlinks,
    nothing outside *dest*; Git LFS files as their pointers). A failure raises with git's own reason."""
    errors = tempfile.TemporaryFile()  # not a pipe: git's stderr is read after the archive, so it can never block
    proc = subprocess.Popen(["git", *LFS_AS_STORED, "archive", "--format=tar", sha], cwd=repo, stdout=subprocess.PIPE,
                            stderr=errors, env=os.environ | {"GIT_LFS_SKIP_SMUDGE": "1"})
    assert proc.stdout is not None
    root = dest.resolve()
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for m in tar:
                if not m.isfile():
                    continue
                target = (root / m.name).resolve()
                if m.name.startswith("/") or root not in target.parents:
                    continue
                src = tar.extractfile(m)
                if src is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
        while proc.stdout.read(1 << 16):  # git pads past tar's end marker; closing early kills it with SIGPIPE
            pass
    except Exception as exc:  # noqa: BLE001 -- held, then re-raised as it is unless git's own reason says why
        read_error: Exception | None = exc
    else:
        read_error = None
    finally:  # a stop (SIGTERM's SystemExit, Ctrl-C) passes through: nothing raised here may replace it
        proc.stdout.close()
        failed = proc.wait(timeout=300) != 0
        errors.seek(0)
        why = " ".join(errors.read().decode(errors="replace").split())[-300:]  # one line
        errors.close()
    if failed:
        raise RuntimeError(f"git archive {sha[:12]} failed: {why or 'no reason given'}") from read_error
    if read_error is not None:
        raise read_error


def build_graph(root: Path, files: list[str] | None, log: Callable[[str], None] = lambda _m: None) -> KnowledgeGraph:
    """The review stages over the files under *root* (``files`` = tracked list; None lists them with git), with its
    TS/JS at its real paths, as ``code-intel build --repo`` builds it."""
    from pipeline.dead_code import detect_dead_code
    from pipeline.entry_points import detect_entry_points
    from pipeline.heritage import analyze_heritage
    from pipeline.type_analyzer import analyze_types

    ts, plans = _plans(root, files, log)
    lang = ts.build_languages(plans)
    graph, symtab = lang.graph, lang.symtab
    graph = detect_entry_points(graph, root)
    graph = analyze_heritage(graph, symtab, root)
    graph = analyze_types(graph, symtab, root)
    graph = detect_dead_code(graph, root)
    return graph


def parsed_languages(snap: Snapshot) -> frozenset[str]:
    """The language plug-ins that parsed *snap*: installed, enabled, and run where its files are. Planned the way
    :func:`build_graph` plans, without parsing anything."""
    return frozenset(p.id for plan in _plans(snap.root, snap.files)[1] for p in plan.plugins)


def _plans(
    root: Path, files: list[str] | None, log: Callable[[str], None] = lambda _m: None
) -> tuple[TsSource, list[RepoPlan]]:
    """Where the build reads TS/JS, and every language's plan: the one choice build_graph and parsed_languages share."""
    from pipeline.build import legacy_plans
    from pipeline.languages import load_plugins
    from pipeline.scan import build_scan_context
    from pipeline.ts_real_paths import ts_source

    scan = build_scan_context(root)
    if files is not None:
        scan.scanner._cache[root.resolve()] = list(files)
    plugins = load_plugins()
    disabled: set[str] = set(getattr(scan.config, "languages_disabled", ()) or ())
    ts, scan = ts_source(root, None, plugins, disabled, scan)
    return ts, legacy_plans(root, ts.root, plugins, disabled=disabled, scan=scan, log=log)


#: The code that builds or holds a snapshot's graph: a change to any of it makes a cached snapshot stale. The review's
#: own logic (its checks, facts, prompts, verifier) reads a snapshot and is not here, so two versions of the review
#: share one cached build of the same tree: a paired comparison of a review change costs no second build.
_GRAPH_CODE = ("pipeline", "code_intel/graph", "code_intel/graph.py", "code_intel/review/snapshot.py")


def _code_version() -> str:
    """Changes when the code that builds a snapshot's graph changes, so stale cached snapshots are not reused. It hashes
    the files' contents, not their times, so two checkouts of the same code (two jobs, two arms) share a cache."""
    h = hashlib.sha256(_CACHE_VERSION.encode())
    pkg = Path(__file__).resolve().parents[2]
    for sub in _GRAPH_CODE:
        root = pkg / sub
        for p in sorted(root.rglob("*.py")) if root.is_dir() else [root] if root.is_file() else []:
            h.update(f"{p.relative_to(pkg).as_posix()}:".encode() + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()[:12]


#: Base and head build at once only for a tree of at most this many files. A build's memory grows with the tree: a
#: 43,000-file repository peaked at 26-32 GB per side, so two at once could exhaust the machine. Above it they build
#: in turn. CODE_INTEL_REVIEW_AT_ONCE=1 or 0 forces either way.
AT_ONCE_MAX_FILES = 10_000


class SnapshotBuilder:
    """Builds (and caches) the snapshots of one repository."""

    def __init__(self, repo: Path, cache_dir: Path | None = None, log: Callable[[str], None] = lambda _m: None):
        self.repo = repo.resolve()
        self.cache_dir = cache_dir
        self.log = log
        self._scratch = ScratchDir.create()  # removed by close(), also when SIGTERM ends the review
        self._version = _code_version()

    def close(self) -> None:
        self._scratch.remove()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def at(self, ref: str) -> Snapshot:
        if ref == WORKTREE:
            files = sorted(set(tracked_worktree(self.repo)))
            return Snapshot(ref, WORKTREE, self.repo, build_graph(self.repo, files, self.log), files)
        sha = resolve_ref(self.repo, ref)
        graph, files, _ = commit_side(self.repo, sha, self._scratch.path / sha, self.cache_dir, self._version, self.log)
        return Snapshot(ref, sha, self._scratch.path / sha, graph, files, repo=self.repo)

    def pair(self, base: str, head: str) -> tuple[Snapshot, Snapshot, dict[str, float]]:
        """Both sides of a review, and each side's build seconds (``graphs_at_once`` 1 when they built in parallel).

        Two commits build at once, each in its own ``python -m code_intel.review.side`` process: the builds are
        independent and CPU-bound, so a large repository's review waits about one build instead of two, for the
        graphs :meth:`at` builds. A working tree, one commit twice, or a tree too large for two builds' memory
        (:data:`AT_ONCE_MAX_FILES`) builds here, in turn. A side that fails raises with its process's reason."""
        shas = [ref if ref == WORKTREE else resolve_ref(self.repo, ref) for ref in (base, head)]
        if WORKTREE in shas or shas[0] == shas[1] or not self._at_once(shas[1]):
            return self._in_turn(base, head)
        procs: list[tuple[str, subprocess.Popen[bytes], Path]] = []
        try:
            for sha in shas:
                procs.append(self._start_side(sha))
            (bgraph, bfiles, bsecs), (hgraph, hfiles, hsecs) = (self._finish_side(*p) for p in procs)
        except BaseException:  # stopped (SIGTERM's SystemExit) or a side failed: no side outlives the review's scratch
            for _sha, proc, _work in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            raise
        return (Snapshot(base, shas[0], self._scratch.path / shas[0], bgraph, bfiles, repo=self.repo),
                Snapshot(head, shas[1], self._scratch.path / shas[1], hgraph, hfiles, repo=self.repo),
                {"base_graph_s": bsecs, "head_graph_s": hsecs, "graphs_at_once": 1})

    def _at_once(self, sha: str) -> bool:
        """Whether two builds of the tree at *sha* fit at once: by its size, unless CODE_INTEL_REVIEW_AT_ONCE says."""
        forced = os.environ.get("CODE_INTEL_REVIEW_AT_ONCE", "")
        if forced in ("0", "1"):
            return forced == "1"
        return len(tracked_at(self.repo, sha)) <= AT_ONCE_MAX_FILES

    def _start_side(self, sha: str) -> tuple[str, subprocess.Popen[bytes], Path]:
        work = self._scratch.path / f"side-{sha}"
        work.mkdir(parents=True, exist_ok=True)
        args = {"repo": str(self.repo), "sha": sha, "root": str(self._scratch.path / sha),
                "cache_dir": str(self.cache_dir) if self.cache_dir else "", "version": self._version}
        (work / "args.json").write_text(json.dumps(args))
        here = str(Path(__file__).resolve().parents[2])  # this code-intel, first on the worker's path
        env = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, [here, os.environ.get("PYTHONPATH", "")]))}
        argv = [sys.executable, "-m", "code_intel.review.side", str(work / "args.json"), str(work / "side.pickle")]
        return sha, subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE), work

    def _finish_side(self, sha: str, proc: subprocess.Popen[bytes], work: Path) -> tuple[KnowledgeGraph, list[str], float]:
        _, err = proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"building the graph of {sha[:12]} failed (rc {proc.returncode}): "
                               f"{err.decode(errors='replace').strip()[-400:]}")
        with open(work / "side.pickle", "rb") as f:
            return pickle.load(f)

    def _in_turn(self, base: str, head: str) -> tuple[Snapshot, Snapshot, dict[str, float]]:
        sides: list[Snapshot] = []
        secs: dict[str, float] = {"graphs_at_once": 0}
        for name, ref in (("base", base), ("head", head)):
            t = time.perf_counter()
            sides.append(self.at(ref))
            secs[f"{name}_graph_s"] = round(time.perf_counter() - t, 3)
        return sides[0], sides[1], secs

    def from_dir(self, root: Path, files: list[str], label: str = "TREE") -> Snapshot:
        """A snapshot of a folder that is not a commit (a mutated copy of a tree, for tests and evaluations)."""
        return Snapshot(label, label, root, build_graph(root, files, self.log), files)

    def scratch(self) -> Path:
        return self._scratch.path



def _quiet(_message: str) -> None:
    pass


def commit_side(repo: Path, sha: str, root: Path, cache_dir: Path | None, version: str,
                log: Callable[[str], None] = _quiet) -> tuple[KnowledgeGraph, list[str], float]:
    """One commit of *repo*, extracted into *root*: its files, its graph (built, or read from *cache_dir*) and the
    seconds that took. A module function, so a worker process can run it for one side of a review."""
    t = time.perf_counter()
    if not root.exists():
        root.mkdir(parents=True)
        extract(repo, sha, root)
    files = [f for f in tracked_at(repo, sha) if (root / f).is_file()]  # export-ignore'd files are absent
    return _cached(repo, sha, root, files, cache_dir, version, log), files, round(time.perf_counter() - t, 3)


def _cached(repo: Path, sha: str, root: Path, files: list[str], cache_dir: Path | None, version: str,
            log: Callable[[str], None]) -> KnowledgeGraph:
    if cache_dir is None:
        return build_graph(root, files, log)
    key = f"{tree_id(repo, sha)}-{version}"
    path = cache_dir / f"{key}.pickle"
    if path.exists():
        try:
            with open(path, "rb") as f:
                return pickle.load(f)
        except (OSError, pickle.UnpicklingError, EOFError, AttributeError, ImportError, TypeError) as exc:
            # a corrupt cache file, or one written by code whose classes changed: rebuild it
            logger.info("review cache %s unreadable (%s); rebuilding", path, exc)
    graph = build_graph(root, files, log)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as f:
            pickle.dump(graph, f, protocol=5)
        tmp.replace(path)
    except OSError as exc:
        logger.info("review cache not written (%s)", exc)
    return graph


def tracked_worktree(repo: Path) -> list[str]:
    """Tracked files plus untracked, non-ignored ones (a new file in a PR is usually not committed yet)."""
    out = str(git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    return [f for f in out.split("\x00") if f and not f.startswith(OWN_DIR) and (repo / f).is_file()]
