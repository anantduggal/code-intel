"""Graph snapshots of a git ref (or the working tree) for review.

A review compares two graphs: the code before the change and the code after it. Each side is built in memory
from the files of one tree, with the stages a review reads (symbols, imports, calls, heritage, types, entry
points, dead code) and without the slow, repo-global ones (communities, processes, coupling, the database, search
indexes). A ref is read with ``git archive`` into a scratch folder, so the working tree is never touched; the
folder goes when the review ends, also when it is stopped (:mod:`code_intel.review.scratch`).

Prefer an exact cached tree, then update the PR base or the nearest cached ancestor of a missing base. A side whose graph is cached
has no folder: its lines are read from git, unless git writes a file otherwise than it holds it.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import json
import logging
import os
import pickle
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple, Self

from code_intel.freshness.made_here import MadeHere, digest_of
from code_intel.freshness.revisions import STATE_DIR, LinkedState, RevisionStore, graph_dir, make_state_dir
from code_intel.git_settings import without_writing
from code_intel.gitref import unknown
from code_intel.graph import GraphReader, KnowledgeGraph
from code_intel.review.children import run_git
from code_intel.review.scratch import PREFIX, STALE_AFTER_S, ScratchDir, stop_waits
from code_intel.review.sources import WORKTREE, Snapshot, WorkingFiles, converted_root, one_line_end, read_listed, stored
from code_intel.review.sources import read_blob as read_blob
from code_intel.review.sources import read_file as read_file
from pipeline import checker
from pipeline.build_memory import Loading, build_collection_interval
from pipeline.languages.rust_cargo import LENT_LOCKS, LINKS
from pipeline.parse_cache import release_build_trees, with_parse_session
from pipeline.repo_files import RepoReads, noted, noting_reads
from pipeline.scan import hidden_among, leads_out
from pipeline.source import read_source, source_utf8

if TYPE_CHECKING:
    from pipeline.build import RepoPlan
    from pipeline.scan import ScanContext
    from pipeline.ts_real_paths import TsSource

logger = logging.getLogger(__name__)

OWN_DIR = ".code-intel/"  # code-intel's own output folder: never part of a reviewed tree
_CACHE_VERSION = "review-snapshot-2"


#: Options that keep a user's git settings (colours, path prefixes, columns, hunk context, external tools, a search of
#: the submodules, which git refuses beside ``--untracked``) out of output that is parsed.
PLAIN_GIT = {
    "diff": ("--no-color", "--no-ext-diff", "--no-textconv", "--no-relative", "--src-prefix=a/", "--dst-prefix=b/",
             "--inter-hunk-context=0", "--submodule=short", "--diff-algorithm=default"),
    "blame": ("--no-textconv",),
    "grep": ("--no-color", "--no-column", "--no-heading", "--no-break", "--full-name", "--no-recurse-submodules"),
}
#: A clone that lacks files fetches them when git needs one, and a fetch can end with tidying up the user's repository.
_NO_TIDYING = ("-c", "gc.auto=0", "-c", "maintenance.auto=false")
#: The same for a setting that has no option: with this one, git writes a blank line of the context without its sign.
PLAIN_SETTINGS = {"diff": ("-c", "diff.suppressBlankEmpty=false")}


class GitTooSlow(subprocess.TimeoutExpired, RuntimeError):
    """A git call that ran over its time: a failure of git like any other, for who asks for either."""

    def __str__(self) -> str:
        return f"git {self.cmd} ran longer than {self.timeout:g} seconds"


def git(repo: Path, *args: str, check: bool = True, binary: bool = False, stdin: str | None = None,
        timeout: float = 120, ok: tuple[int, ...] = (0,), env: Mapping[str, str] | None = None) -> str | bytes:
    """Run git in *repo*; ``--`` guards are the caller's job for paths, refs are validated by rev-parse first. Text
    output replaces the bytes it cannot decode, as worktree reads do: a file in another encoding must not stop a
    review. No hook of the repository runs: a diff of the open folder can start one. *ok*: the exit codes that are no failure."""
    plain = ["-c", "core.hooksPath=/dev/null", *PLAIN_SETTINGS.get(args[0], ()), args[0], *PLAIN_GIT.get(args[0], ())]
    try:
        res = run_git(["git", *plain, *args[1:]], cwd=repo,
                             input=stdin.encode() if stdin is not None else None, timeout=timeout,
                             env=os.environ | dict(env) if env else None)
    except subprocess.TimeoutExpired:
        raise GitTooSlow(args[0], timeout) from None
    if check and res.returncode not in ok:
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {res.stderr.decode(errors='replace').strip()[:300]}")
    return res.stdout if binary else one_line_end(res.stdout.decode(errors="replace"))


def diff_of_open_files(repo: Path, *args: str) -> str:
    """``git diff`` of the open folder with a commit, by :func:`git`, which leaves the index of the repository as it is."""
    with without_writing(repo) as env:
        return str(git(repo, "diff", *args, env=env))


def resolve_ref(repo: Path, ref: str) -> str:
    """The commit sha of *ref*; refuses option-looking refs (a ref is never passed through as an option)."""
    if ref.startswith("-"):
        raise ValueError(f"refusing ref that looks like an option: {ref!r}")
    out = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", check=False)
    sha = str(out).strip()
    if not sha:
        raise ValueError(f"unknown git ref: {unknown(repo, ref)}")
    return sha


def tree_id(repo: Path, sha: str) -> str:
    return str(git(repo, "rev-parse", f"{sha}^{{tree}}")).strip()


def tracked_at(repo: Path, sha: str) -> list[str]:
    """The files of one side of a change: a commit's, or those of the working tree."""
    if sha == WORKTREE:
        return tracked_worktree(repo)
    out = str(git(repo, "ls-tree", "-r", "-z", "--name-only", sha))
    return [f for f in out.split("\x00") if f]


#: ``git archive`` applies a repository's smudge filters. Git LFS's fetches each large file, and fails without the
#: network or a login; a review reads source, so it takes LFS pointer files as they are stored.
LFS_AS_STORED = ("-c", "filter.lfs.required=false", "-c", "filter.lfs.smudge=cat", "-c", "filter.lfs.process=")


def open_tree(repo: Path, into: Path) -> str:
    """The open folder as a tree of git's: every file as it stands, tracked or new, none that git ignores, and a link as a link. Of
    a file whose changes the user hides from git (``git update-index --skip-worktree``, ``--assume-unchanged``), or that cannot be
    read, it is what git holds. Nothing is written into the repository: git works on a copy of the index, and what it does not hold
    yet goes to the folder *into*."""
    into.mkdir(parents=True, exist_ok=True)
    index, mine, held = (into.parent / f"{into.name}.index", *(_git_path(repo, name) for name in ("index", "objects")))
    if mine.exists():
        shutil.copy2(mine, index)  # with its time: git looks again at a file that changed in the same moment as the index
    env = {"GIT_INDEX_FILE": str(index), "GIT_OBJECT_DIRECTORY": str(into), "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(held)}
    # Git LFS keeps a copy of each file that it is given in the repository, and so does git the second file of a split index; a
    # warning about line ends would end it
    plain = ("-c", "filter.lfs.clean=cat", *LFS_AS_STORED, "-c", "core.safecrlf=false", "-c", "core.fsmonitor=false",
             "-c", "core.splitIndex=false")

    def ask(*args: str, stdin: str | None = None) -> str:
        return str(git(repo, *plain, *args, stdin=stdin, env=env))

    named = ask("diff-files", "--name-only", "--relative", "-z") + ask("ls-files", "--others", "--exclude-standard", "-z")
    take = [f for f in dict.fromkeys(named.split("\0")) if f and not f.startswith(OWN_DIR) and _can_be_taken(repo / f)]
    ask("update-index", "--add", "--remove", "--replace", "-z", "--stdin", stdin="".join(f"{f}\0" for f in take))
    return ask("write-tree", "--missing-ok").strip()


def _git_path(repo: Path, name: str) -> Path:
    return (repo / str(git(repo, "rev-parse", "--git-path", name)).removesuffix("\n")).resolve()


def _can_be_taken(file: Path) -> bool:
    """A link, a file that can be read, or one that is gone. No folder: that is a repository of its own."""
    return file.is_symlink() or not file.exists() or (file.is_file() and os.access(file, os.R_OK))


def _inside(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    """*member* as Python's own rule for archives takes it, or None, which leaves it out, where it leads out of *dest*."""
    try:
        return tarfile.data_filter(member, dest)
    except tarfile.FilterError:
        return None


def _held(repo: Path, sha: str) -> dict[str, str]:
    """Content IDs by regular file path. The archive snapshot does not expand links or submodules."""
    rows = (row.partition("\t") for row in str(git(repo, "ls-tree", "-r", "-z", sha)).split("\0") if row)
    files = {}
    for said, _, path in rows:
        mode, _, content = said.split()
        if mode.startswith("100"):
            files[path] = content
    return files


def lent_locks(repo: Path, names: Collection[str], read: dict[str, bytes | None] | None = None) -> dict[str, bytes]:
    """The Cargo.lock beside each Cargo.toml of a side, whose files are *names*, that has none there, as it lies in the user's folder: many
    libraries let git ignore theirs, and it alone says which version of another crate a build has. Whether it fits what this side asks for the builder finds
    out (``rust_cargo.LENT_LOCKS``). *read*: those that are read already. The sides of a review are lent the same: cargo can write one meanwhile, and the
    second side starts from the graph of the first."""
    read = read if read is not None else {}
    beside = (name.removesuffix("Cargo.toml") + "Cargo.lock" for name in names if name == "Cargo.toml" or name.endswith("/Cargo.toml"))
    for name in (lent := [name for name in sorted(beside) if name not in names]):
        if name not in read:
            is_one = (repo / name).is_file() and not (repo / name).is_symlink()  # git can hold a link, which leads to a file as it is now
            read[name] = read_file(repo, name) if is_one else None
    found = {name: data for name in lent if (data := read[name]) is not None}
    return {name: data for name, data in found.items() if not any(each.startswith(f"{name}/") for each in names)}  # a folder of the side


@contextlib.contextmanager
def _lent(root: Path, locks: Mapping[str, bytes], links: Collection[str]) -> Iterator[None]:
    """Whoever builds a graph of *root* inside takes the text of these files from here, whatever lies there by now: they are no part of the side.
    *links*: see :func:`links_of`."""
    lent, lie_elsewhere = LENT_LOCKS.set({root / name: data.decode(errors="replace") for name, data in locks.items()}), LINKS.set([root / name for name in links])
    try:
        yield
    finally:
        LINKS.reset(lie_elsewhere)
        LENT_LOCKS.reset(lent)


def links_of(repo: Path, sha: str) -> list[str]:
    """What a side has that is no file of its own: a link, and a commit of another repository, as in a submodule."""
    if sha == WORKTREE:
        named = _rows(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        return [name for name in named if (repo / name).is_symlink() or (repo / name).is_dir()]
    rows = (row.partition("\t") for row in _rows(repo, "ls-tree", "-r", "-z", sha))
    return [path for said, _, path in rows if not said.startswith("100")]


def _of_locks(version: str, locks: Mapping[str, bytes]) -> str:
    """What graphs are kept under, which git's trees do not say: the code that made them, and the locks that a side was lent."""
    if not locks:
        return version
    said = hashlib.sha256(version.encode())
    for name, data in locks.items():
        said.update(name.encode(errors="surrogateescape") + b"\0" + hashlib.sha256(data).digest())
    return said.hexdigest()[: len(version)]


def _rows(repo: Path, *args: str, check: bool = True) -> list[str]:
    """What git lists with ``-z``, in whatever encoding a name is."""
    said = git(repo, *args, binary=True, check=check)
    assert isinstance(said, bytes)
    return [os.fsdecode(row) for row in said.split(b"\0") if row]


def _files_of(repo: Path, tree: str) -> set[str]:
    """The files of a commit as git lists them, which opens none. No submodule is one."""
    rows = (row.partition("\t") for row in _rows(repo, "ls-tree", "-r", "-z", tree))
    return {path for said, _, path in rows if said.split()[1] == "blob"}


def _settings(repo: Path) -> Iterator[tuple[str, str]]:
    """Git's settings as it reads them in *repo*, those of its own environment too, with what they include in its place. No archive needs
    those of the branches, and there can be more than an environment holds."""
    rows = (row.partition("\n") for row in _rows(repo, "config", "--list", "-z"))
    return ((key, value if end else "true") for key, end, value in rows if key.partition(".")[0] not in ("include", "includeif", "branch"))


@contextlib.contextmanager
def _nothing_left_out(repo: Path, beside: Path) -> Iterator[Mapping[str, str]]:
    """The environment in which ``git archive`` also writes what a project keeps from its releases. The file ``info/attributes`` of git's
    folder has the last word on that (gitattributes(5)), and that folder is the user's. So git gets one of its own under *beside*: links to
    all that is in the user's, and this one file with one line more. The settings would not all be those of the user's folder there, for
    some are given for a place: git gets them as it reads them in that one. They can hold a password, so they are written nowhere."""
    theirs = (repo / str(git(repo, "rev-parse", "--git-common-dir")).removesuffix("\n")).resolve()
    # what git reads before all other settings, and of this one file alone: the form of the repository
    form = ("--file", str(theirs / "config"), "--no-includes", "-z", "--get-regexp", r"^(core\.repositoryformatversion|extensions\..*)$")
    keys = [row.partition("\n") for row in _rows(repo, "config", *form, check=False)]
    with tempfile.TemporaryDirectory(prefix=PREFIX, dir=beside) as folder:
        own = Path(folder)
        (own / "info").mkdir()
        for there in (*theirs.iterdir(), *(theirs / "info").glob("*")):
            if (name := there.relative_to(theirs)).as_posix() not in ("HEAD", "config", "config.worktree", "info", "info/attributes"):
                (own / name).symlink_to(there)
        head = str(git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)).strip()
        (own / "HEAD").write_text(f"{head or 'ref: refs/heads/none'}\n")
        parts = ((*key.split(".", 1), json.dumps(value if end else "true", ensure_ascii=False)) for key, end, value in keys)
        of_its_form = "".join(f"[{section}]\n\t{name} = {value}\n" for section, name, value in parts if name != "worktreeconfig")
        (own / "config").write_text(of_its_form)
        attributes = theirs / "info/attributes"
        (own / "info/attributes").write_bytes((attributes.read_bytes() if attributes.is_file() else b"") + b"\n* -export-ignore\n")
        env = {"GIT_DIR": str(own), "GIT_COMMON_DIR": str(own), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        if top := str(git(repo, "rev-parse", "--show-toplevel", check=False)).removesuffix("\n"):  # none of a bare repository
            env["GIT_WORK_TREE"] = top
        settings = list(_settings(repo))
        for number, (key, value) in enumerate(settings):
            env |= {f"GIT_CONFIG_KEY_{number}": key, f"GIT_CONFIG_VALUE_{number}": value}
        yield env | {"GIT_CONFIG_COUNT": str(len(settings))}


def extract(repo: Path, sha: str, dest: Path, links: bool = False, *, paths: Collection[str] | None = None) -> dict[str, str]:
    """Write the literal *paths* (all files if None) of commit *sha* under *dest* (streamed ``git archive``; only regular files, no symlinks, or with
    *links* those that stay inside; nothing outside *dest*; Git LFS files as their pointers). A failure raises with git's
    own reason. Gives the name that git would have for what was written, by path: another one than git holds it under where
    a filter, a line end or an encoding made another text of it. Git makes archives for releases, and leaves out what a project keeps from
    them (``export-ignore``: often its tests and scripts): that is written by a second one. A disk can refuse a name, as a Mac's does one
    that is no UTF-8: that file alone is left out, as by git's own checkout, and has "" for its content."""
    selected = set(paths) if paths is not None else None
    if selected is not None and not selected:
        return {}
    names, seen = _extract(repo, sha, dest, links, selected, paths=sorted(selected) if selected else ())
    if left_out := (_files_of(repo, sha) if selected is None else selected) - seen:
        with _nothing_left_out(repo, dest.parent) as env:
            names |= _extract(repo, sha, dest, links, left_out, env, paths=sorted(left_out) if selected is not None else ())[0]
    return names


def _extract(
    repo: Path,
    sha: str,
    dest: Path,
    links: bool,
    only: Set[str] | None = None,
    env: Mapping[str, str] = MappingProxyType({}),
    *,
    paths: Sequence[str] = (),
) -> tuple[dict[str, str], set[str]]:
    """What one archive writes, of all files or *only* of these, and all names in it."""
    names: dict[str, str] = {}
    seen: set[str] = set()
    kind = "sha256" if len(sha) == 64 else "sha1"
    # the commit's tree: of the commit itself git also writes the id, and that alone, with no file behind it, is an archive that Python
    # calls broken; and it rewrites the files marked ``export-subst``
    tree = f"{sha}^{{tree}}"
    # Git's stderr is read after its archive. A temporary file cannot fill a pipe while Git is writing.
    with tempfile.TemporaryFile() as errors:
        command = ["git", *LFS_AS_STORED, *_NO_TIDYING, "--literal-pathspecs", "archive", "--format=tar", tree]
        if paths:
            command.extend(("--", *paths))
        try:
            proc = subprocess.Popen(
                command, cwd=repo, stdout=subprocess.PIPE, stderr=errors, env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1", **env}
            )
        except OSError as error:
            if len(paths) < 2 or (error.errno != errno.E2BIG and getattr(error, "winerror", None) != 206):
                raise
            # A large repository can give every file another representation. Split the literal pathspecs to fit argv.
            mid = len(paths) // 2
            first, first_seen = _extract(repo, sha, dest, links, only, env, paths=paths[:mid])
            last, last_seen = _extract(repo, sha, dest, links, only, env, paths=paths[mid:])
            return first | last, first_seen | last_seen
        assert proc.stdout is not None
        root = os.path.realpath(dest)
        inside: dict[str, bool] = {}  # by folder: whether it stands under the root, wherever links on the way lead
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                for m in tar:
                    seen.add(m.name)
                    if only is not None and m.name not in only:
                        continue
                    try:
                        if links and m.issym():
                            tar.extract(m, root, filter=_inside)
                        if not m.isfile():
                            continue
                        target = os.path.normpath(os.path.join(root, m.name))
                        folder = os.path.dirname(target)
                        if folder not in inside:
                            if stands_inside := Path(os.path.realpath(folder)).is_relative_to(root):
                                os.makedirs(folder, exist_ok=True)  # refused for its name: the same for each file in it
                            inside[folder] = stands_inside
                        if not inside[folder] or os.path.islink(target):
                            continue
                        src = tar.extractfile(m)
                        if src is None:
                            continue
                        name = hashlib.new(kind, b"blob %d\0" % m.size, usedforsecurity=False)
                        with open(target, "wb") as out:
                            while chunk := src.read(1 << 20):
                                name.update(chunk)
                                out.write(chunk)
                        names[m.name] = name.hexdigest()
                        if m.mode & 0o100:  # git holds of a file's mode only whether it can be run
                            os.chmod(target, 0o755)
                    except OSError as refusal:
                        if refusal.errno != errno.EILSEQ:
                            raise
                        names[m.name] = ""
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
        if failed:
            raise RuntimeError(f"git archive {sha[:12]} failed: {why or 'no reason given'}") from read_error
        if read_error is not None:
            raise read_error
    return names, seen


def laid_out(snap: Snapshot) -> Path:
    """The folder of a side with its files in it, written now where nobody needed it before."""
    if snap.repo is not None and snap.sha != WORKTREE and not snap.root.exists():
        snap.root.mkdir()  # not its parents: they are gone when the review is over
        extract(snap.repo, snap.sha, snap.root)
    return snap.root


@build_collection_interval()
@noting_reads
@with_parse_session
def build_graph(root: Path, files: list[str] | None, log: Callable[[str], None] = lambda _m: None, judged: bool = True) -> KnowledgeGraph:
    """The review stages over the files under *root* (``files`` = tracked list; None lists them with git), with its
    TS/JS at its real paths, as ``code-intel build --repo`` builds it."""
    from code_intel.review.link_order import in_order
    from pipeline.api_client_mapper import match_api_calls
    from pipeline.dead_code import detect_dead_code
    from pipeline.entry_points import detect_entry_points
    from pipeline.heritage import analyze_heritage
    from pipeline.type_analyzer import analyze_types

    ts, plans = _plans(root, files, log)
    lang = ts.build_languages(plans)
    graph, symtab = lang.graph, lang.symtab
    graph = detect_entry_points(graph, root)
    match_api_calls(graph)
    graph = analyze_heritage(graph, symtab, root)
    graph = analyze_types(graph, symtab, root)
    release_build_trees()
    in_order(graph)  # as an update ends, so that both name the same first users
    return detect_dead_code(graph, root, judged=judged)


def _scan_of(root: Path, files: list[str] | None) -> ScanContext:
    """What the stages read *root* with, and what they note goes by it."""
    from pipeline.scan import build_scan_context

    scan = build_scan_context(root)
    if files is not None:
        scan.scanner._cache[root.resolve()] = list(files)
    noted().scanner, noted().root = scan.scanner, root
    return scan


def parsed_languages(snap: Snapshot) -> frozenset[str]:
    """The language plug-ins that parsed *snap*: installed, enabled, and run where its files are. Planned the way
    :func:`build_graph` plans, without parsing anything."""
    return snap.languages if snap.languages is not None else _languages(laid_out(snap), snap.files)


def _languages(root: Path, files: list[str]) -> frozenset[str]:
    return frozenset(p.id for plan in _plans(root, files)[1] for p in plan.plugins)


def _plans(
    root: Path, files: list[str] | None, log: Callable[[str], None] = lambda _m: None
) -> tuple[TsSource, list[RepoPlan]]:
    """Where the build reads TS/JS, and every language's plan: the one choice build_graph and parsed_languages share."""
    from pipeline.build import legacy_plans
    from pipeline.languages import load_plugins
    from pipeline.scan import disabled_languages
    from pipeline.ts_real_paths import ts_source

    scan = _scan_of(root, files)
    plugins = load_plugins()
    disabled = disabled_languages(scan, {p.id for p in plugins})
    ts, scan = ts_source(root, None, plugins, disabled, scan)
    return ts, legacy_plans(root, ts.root, plugins, disabled=disabled, scan=scan, log=log)


#: The code that builds or holds a snapshot's graph: a change to any of it makes a cached snapshot stale. The review's
#: own logic (its checks, facts, prompts, verifier) reads a snapshot and is not here, so two versions of the review
#: share one cached build of the same tree: a paired comparison of a review change costs no second build.
_GRAPH_CODE = ("pipeline", "code_intel/graph", "code_intel/graph.py", "code_intel/repo_config.py",
               "code_intel/models.py", "code_intel/constants.py", "code_intel/review/snapshot.py",
               "code_intel/review/link_order.py", "code_intel/review/built.py", "code_intel/review/refresh.py", "code_intel/db.py",
               "code_intel/freshness/refresh.py", "code_intel/freshness/delta.py")


def _code_version() -> str:
    """Changes when the code that builds a snapshot's graph changes, so stale cached snapshots are not reused. It hashes
    the files' contents, not their times, so two checkouts of the same code (two jobs, two arms) share a cache."""
    h = hashlib.sha256(_CACHE_VERSION.encode())
    pkg = Path(__file__).resolve().parents[2]
    for sub in _GRAPH_CODE:
        root = pkg / sub
        for p in sorted(root.rglob("*.py")) if root.is_dir() else [root] if root.is_file() else []:
            h.update(f"{p.relative_to(pkg).as_posix()}:".encode() + hashlib.sha256(p.read_bytes()).digest())
    for said in checker.asked():  # what they say is in the graph
        h.update(said.encode() + b"\0")
    return h.hexdigest()[:12]


#: So many graphs the folder of a project keeps, those that were used last, whatever version of code-intel wrote them. A review uses two, so these
#: are the last three reviews, or a base with five heads. One that is gone is built from the nearest that is there, for a sixth of a whole
#: build (this project: 5 s and 31), and each takes 30 MB here and 280 in a large project.
KEPT_GRAPHS = 6
_KEPT_GRAPH = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})-[0-9a-f]{12}\.pickle")
_OLD_WRITER = re.compile(r"tmp[a-z0-9_]{8}")  # the folder of a writer before it had the lock of a :class:`ScratchDir`


REVIEW_CACHE = "review-cache"


def review_cache(repo: Path) -> Path:
    """The folder in a project that its reviews keep graphs in. This one has a limit; one that a caller names is the caller's."""
    return repo / STATE_DIR / REVIEW_CACHE


def _notes_for(repo: Path, cache: Path | None) -> MadeHere | None:
    """What says which graphs in *cache* were made here. None for a folder that the caller names: what lies there is the caller's word. By how
    the folder is called, not by where it leads: a branch can bring a link."""
    if cache is None:
        return None
    place = Path(os.path.abspath(cache))
    in_the_project = place.name == REVIEW_CACHE and place.parent.name == STATE_DIR and place.parent.parent.resolve() == repo.resolve()
    return MadeHere(repo) if in_the_project or _has_a_limit(repo, cache) else None


def _has_a_limit(repo: Path, cache: Path) -> bool:
    """Whether it is that folder itself: where a link leads, nothing may change, not even the time of a file."""
    return cache.resolve() == review_cache(repo.resolve())


def _end_old_graphs(cache: Path, used: Set[str]) -> None:
    """Delete all graphs but the :data:`KEPT_GRAPHS` used last and the ``used`` ones, and what killed writers left. Nothing else."""
    try:
        with os.scandir(cache) as entries:
            there = [(e.stat(follow_symlinks=False).st_mtime, e) for e in entries]
        graphs = [e for _at, e in sorted(there, key=lambda each: -each[0]) if _KEPT_GRAPH.fullmatch(e.name) and e.is_file(follow_symlinks=False)]
        for old in graphs[KEPT_GRAPHS:]:
            if old.name not in used:
                os.unlink(old)
        for at, left in there:
            day_old = _OLD_WRITER.fullmatch(left.name) and at < time.time() - STALE_AFTER_S[False]
            if day_old and left.is_dir(follow_symlinks=False) and {*os.listdir(left)} <= {"graph"}:
                shutil.rmtree(left)
    except OSError as exc:  # another review did it in this moment, or the folder can only be read
        logger.info("review cache not cleared (%s)", exc)


#: A graph, and what its build asked for besides source files (:class:`pipeline.repo_files.RepoReads`).
_Built = tuple[KnowledgeGraph, RepoReads]


class _Kept(NamedTuple):
    """What the cache holds of a commit. ``files`` are all paths written for it. ``converted`` are the ones whose
    archive bytes differ from their blobs. ``languages``: see :func:`parsed_languages`. ``judged``: see :meth:`SnapshotBuilder.at`."""

    graph: KnowledgeGraph
    asked: dict[str, dict[str, list[str]]]
    files: list[str]
    languages: list[str]
    converted: list[str]
    judged: bool


@dataclass(frozen=True)
class _Seed:
    """A graph to start from."""

    name: str
    graph: KnowledgeGraph
    asked: RepoReads
    differ: Set[str]  # the files that are not as it read them
    judged: bool  # False: what runs and what does not is found out again on it, as on the graph of a build, which found it on joined links


class Side(NamedTuple):
    """One commit of a review. ``asked``: the files besides its source whose text or presence decided links (``tsconfig.json``)."""

    graph: KnowledgeGraph
    files: list[str]
    seconds: float
    asked: dict[str, dict[str, list[str]]]
    languages: list[str] | None = None
    kept_as: str = ""  # the name of its file in the cache
    refused: Sequence[str] = ()  # files that it lacks, for this disk cannot hold their names
    converted: tuple[str, ...] | None = None  # files in the partial archive, None when root holds the complete tree
    judged: bool = False


class SnapshotBuilder:
    """Builds (and caches) the snapshots of one repository."""

    def __init__(
        self,
        repo: Path,
        cache_dir: Path | None = None,
        log: Callable[[str], None] = lambda _m: None,
        loading: Loading = contextlib.nullcontext,
        *,
        ready: Path | None = None,
    ):
        """The caller may already have the head graph in the database at ``ready``."""
        self.repo = repo.resolve()
        self._ready = ready
        self._loading = loading
        self.log = log
        self.cache_dir = cache_dir
        self._scratch = ScratchDir.create()  # removed by close(), also when SIGTERM ends the review
        self._used: set[str] = set()  # graphs in the cache
        # the open files, their hidden ones, the folder they lie in and the locks that this was lent
        self._open: tuple[list[str], frozenset[str], Path, Mapping[str, bytes]] | None = None
        self._version = _code_version()
        self._locks: dict[str, bytes | None] = {}  # read of the user's folder: `lent_locks`

    def close(self) -> None:
        self._scratch.remove_in_background()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def at(self, ref: str, *, seed: Snapshot | None = None, judged: bool = True, ready: Path | None = None) -> Snapshot:
        """A side of the review, from *seed* where that is the other one. *judged*: whether the graph has to say who is dead, which takes seconds in a
        large project. One that does not say it is kept with that word, and who needs it finds it out once and keeps that."""
        if ref == WORKTREE:
            files, hidden, root, locks = self._open or self._open_files()
            # what differs is asked last: what somebody saves meanwhile differs, too
            kept = root if self._open else None
            links = links_of(self.repo, WORKTREE) if locks else []
            starts = _starts(self._start(seed, WORKTREE, judged, kept), self.repo, WORKTREE, self.cache_dir, _of_locks(self._version, locks), root, files,
                             _notes_for(self.repo, self.cache_dir), _refusing(self.log), kept=kept, ready=ready, lent=locks, links=links)
            with _lent(root, locks, links):
                graph, asked = _derive(self.repo, WORKTREE, root, files, starts, self.log, judged)
            if self._open:  # the copy has of each file what is to be read, also of those that the user hides
                return Snapshot(ref, WORKTREE, root, graph, files, asked=asked, kept=True, judged=judged)
            copied = self.repo if root != self.repo else None
            return Snapshot(ref, WORKTREE, root, graph, files, copied=copied, hidden=hidden, asked=asked, judged=judged)
        sha = resolve_ref(self.repo, ref)
        root = self._scratch.path / sha
        side = commit_side(
            self.repo, sha, root, self.cache_dir, self._version, self.log, self._start(seed, sha, judged), judged, self._loading, ready=ready,
            on_disk=self._locks,
        )
        self._end_old_graphs(side)
        return self._snapshot(ref, sha, side)

    def keep_open_files(self) -> None:
        """Take the open files as they are now: what is edited from here on is no part of the graph, whenever that is built."""
        self._open = self._open_files(copy=True)

    def _open_files(self, copy: bool = False) -> tuple[list[str], frozenset[str], Path, Mapping[str, bytes]]:
        files, hidden = sorted(set(tracked_worktree(self.repo))), hidden_files(self.repo)
        locks = lent_locks(self.repo, set(files), self._locks)
        if not hidden and not copy:
            return files, hidden, self.repo, locks
        # the parsers read the folder, so what the user hides from git takes a copy too
        root = lay_out(self.repo, self._scratch.path / "working-files", as_links=True)
        return files, hidden, root, locks

    def _start(self, seed: Snapshot | None, sha: str, judged: bool, kept: Path | None = None) -> _Seed | None:
        """The graph of another side, for that of *sha* to start from; none of open files, which change. *judged*: whether that one has to say
        who is dead. *kept*: see :func:`differing`."""
        if seed is None or seed.sha == WORKTREE:
            return None
        return _Seed(seed.sha[:12], seed.graph, seed.asked, differing(self.repo, seed.sha, sha, kept), seed.judged or not judged)

    def _end_old_graphs(self, *sides: Side) -> None:
        self._used |= {side.kept_as for side in sides}
        if self.cache_dir is not None and _has_a_limit(self.repo, self.cache_dir):
            _end_old_graphs(self.cache_dir, self._used)

    def _snapshot(self, ref: str, sha: str, side: Side) -> Snapshot:
        languages = frozenset(side.languages) if side.languages is not None else None
        return Snapshot(ref, sha, self._scratch.path / sha, side.graph, side.files, repo=self.repo, asked=RepoReads.from_json(side.asked),
                        languages=languages, refused=tuple(side.refused),
                        converted=frozenset(side.converted) if side.converted is not None else None, judged=side.judged)

    def pair(self, base: str, head: str) -> tuple[Snapshot, Snapshot, dict[str, float]]:
        """Both sides of a review, and each side's build seconds (``graphs_at_once`` 1 when they built in parallel).

        Build the base first so even a cache-free review can update its head.
        Explicit parallel mode remains available for comparing independent builds."""
        if os.environ.get("CODE_INTEL_REVIEW_AT_ONCE") != "1" or WORKTREE in (base, head):
            return self._in_turn(base, head)
        shas = [resolve_ref(self.repo, ref) for ref in (base, head)]
        if shas[0] == shas[1]:
            return self._in_turn(base, head)
        procs: list[tuple[str, subprocess.Popen[bytes], Path]] = []
        try:
            for sha in shas:
                with stop_waits():  # else one that runs and is not noted yet outlives the review
                    procs.append(self._start_side(sha))
            before, after = (self._finish_side(*p) for p in procs)
        except BaseException:  # stopped (SIGTERM's SystemExit) or a side failed: no side outlives the review's scratch
            with stop_waits():  # another stop would leave the sides that are still to be ended
                for _sha, proc, _work in procs:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            raise
        self._end_old_graphs(before, after)
        return (self._snapshot(base, shas[0], before), self._snapshot(head, shas[1], after),
                {"base_graph_s": before.seconds, "head_graph_s": after.seconds, "graphs_at_once": 1})

    def _start_side(self, sha: str) -> tuple[str, subprocess.Popen[bytes], Path]:
        work = self._scratch.path / f"side-{sha}"
        work.mkdir(parents=True, exist_ok=True)
        args = {"repo": str(self.repo), "sha": sha, "root": str(self._scratch.path / sha),
                "cache_dir": str(self.cache_dir) if self.cache_dir else "", "version": self._version}
        (work / "args.json").write_text(json.dumps(args))
        here = str(Path(__file__).resolve().parents[2])  # this code-intel, first on the worker's path
        env = os.environ | {"PYTHONPATH": os.pathsep.join(filter(None, [here, os.environ.get("PYTHONPATH", "")]))}
        # -P: modules come from the installation, never from the folder it starts in, which may be the one under review
        argv = [sys.executable, "-P", "-m", "code_intel.review.side", str(work / "args.json"), str(work / "side.pickle")]
        return sha, subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE), work

    def _finish_side(self, sha: str, proc: subprocess.Popen[bytes], work: Path) -> Side:
        _, err = proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"building the graph of {sha[:12]} failed (rc {proc.returncode}): "
                               f"{err.decode(errors='replace').strip()[-400:]}")
        with open(work / "side.pickle", "rb") as f:
            return Side(*GraphReader(f).load())

    def _in_turn(self, base: str, head: str) -> tuple[Snapshot, Snapshot, dict[str, float]]:
        sides: list[Snapshot] = []
        secs: dict[str, float] = {"graphs_at_once": 0}
        for name, ref, ready in (("base", base, None), ("head", head, self._ready)):
            t = time.perf_counter()
            sides.append(self.at(ref, seed=sides[0] if sides else None, ready=ready))
            secs[f"{name}_graph_s"] = round(time.perf_counter() - t, 3)
        return sides[0], sides[1], secs

    def from_dir(self, root: Path, files: list[str], label: str = "TREE") -> Snapshot:
        """A snapshot of a folder that is not a commit (a mutated copy of a tree, for tests and evaluations)."""
        return Snapshot(label, label, root, build_graph(root, files, self.log), files, judged=True)

    def scratch(self) -> Path:
        return self._scratch.path



def _quiet(_message: str) -> None:
    pass


def _refusing(log: Callable[[str], None]) -> Callable[[str], None]:
    return lambda name: log(f"Not used, for it was not made here: {name}")


def commit_side(repo: Path, sha: str, root: Path, cache_dir: Path | None, version: str,
                log: Callable[[str], None] = _quiet, seed: _Seed | None = None, judged: bool = True,
                loading: Loading = contextlib.nullcontext, *, ready: Path | None = None,
                on_disk: dict[str, bytes | None] | None = None) -> Side:
    """One commit of *repo*: its files, its graph (read from *cache_dir*, or built from its files, which are extracted into *root*
    then) and the seconds that took. A module function, so a worker process can run it for one side of a review. *judged*: see
    :meth:`SnapshotBuilder.at`. *on_disk*: see :func:`lent_locks`."""
    t = time.perf_counter()
    held = _held(repo, sha)
    locks = lent_locks(repo, held, on_disk)
    version = _of_locks(version, locks)
    path = cache_dir / f"{tree_id(repo, sha)}-{version}.pickle" if cache_dir is not None else None
    notes, refuse = _notes_for(repo, cache_dir), _refusing(log)
    kept = _load(path, repo, notes, refuse, loading) if path is not None else None
    if kept is not None:
        try:
            changed = RepoReads.from_json(kept.asked).changed_folders(None, external_only=True)
        except OSError:
            kept = None
        else:
            if changed:
                kept = None
    if kept is not None:
        log(f"Review graph cache hit for {sha[:12]}")
    if kept is not None and (kept.judged or not judged):
        there = set(kept.files) & held.keys()  # what was laid out, and what this commit still holds
        converted: tuple[str, ...] | None = None
        refused_files: tuple[str, ...] = ()
        if not root.exists():
            changed = there.intersection(kept.converted)
            converted = ()
            if changed:
                dest = converted_root(root)
                dest.mkdir(exist_ok=True)
                materialized = extract(repo, sha, dest, paths=changed)
                converted = tuple(file for file, digest in materialized.items() if digest)
                refused_files = tuple(sorted(changed - set(converted)))
                there.difference_update(refused_files)
        return Side(
            kept.graph,
            [f for f in held if f in there],
            round(time.perf_counter() - t, 3),
            kept.asked,
            kept.languages,
            path.name if path is not None else "",
            refused_files,
            converted,
            kept.judged,
        )
    links, written = links_of(repo, sha) if locks else [], dict[str, str]()
    if not root.exists():
        root.mkdir(parents=True)
        written = extract(repo, sha, root)
    files = [f for f in held if (root / f).is_file()]  # no link, and no commit of another repository
    if kept is not None:  # this graph has all but the dead-code judgment
        starts: Iterable[_Seed] = [_Seed("the cache", kept.graph, RepoReads.from_json(kept.asked), frozenset(), judged=False)]
        kept_files, different = kept.files, kept.converted
    else:
        starts = _starts(seed, repo, sha, cache_dir, version, root, files, notes, refuse, ready=ready, lent=locks, links=links)
        kept_files = files
        different = [f for f in files if written.get(f) != held[f]]
    with _lent(root, locks, links):
        graph, asked = _derive(repo, sha, root, files, starts, log, judged)
    kept = _Kept(graph, asked.to_json(), kept_files, sorted(_languages(root, files)), different, judged)
    if path is not None and not graph.unanswered and all(written.values()):  # else the next review asks again
        _keep(kept, path, notes)
    refused = [path for path, content in written.items() if not content]
    return Side(
        kept.graph, files, round(time.perf_counter() - t, 3), kept.asked, kept.languages, path.name if path is not None else "", refused,
        judged=judged,
    )


def _load(path: Path, repo: Path, notes: MadeHere | None = None, refuse: Callable[[str], None] = _quiet,
          loading: Loading = contextlib.nullcontext) -> _Kept | None:
    """The graph that is kept at *path*. One that ``notes`` do not hold is not opened, and ``refuse`` hears its name."""
    try:
        with path.open("rb") as f:
            if notes is not None:
                if not notes.holds(path.name, digest_of(f)):
                    refuse(path.name)
                    return None
                f.seek(0)
            with loading():
                kept = _Kept(*GraphReader(f).load())
        # one of another form ends here; notes that do not come back as they are would say that nothing was asked for
        as_we_write_them = RepoReads.from_json(kept.asked).to_json() == kept.asked
        frozenset(kept.languages)
        files_are_known = isinstance(kept.files, list) and isinstance(kept.converted, list) and set(kept.converted) <= set(kept.files)
        if isinstance(kept.graph, KnowledgeGraph) and as_we_write_them and files_are_known:
            if _has_a_limit(repo, path.parent):
                with contextlib.suppress(OSError):  # a folder that can only be read
                    os.utime(path)  # by which the graphs used last are known
            return kept
    except FileNotFoundError:
        return None
    except (OSError, pickle.UnpicklingError, EOFError, AttributeError, ImportError, TypeError, ValueError) as exc:
        logger.info("Skipping unreadable review cache %s (%s)", path, exc)
    return None


def differing(repo: Path, before: str, after: str, kept: Path | None = None) -> set[str]:
    """The files that differ between two commits or trees, or a commit and the open files, those of the copy under *kept* if there is one:
    an edit that somebody has taken back since is in it. Both sides of a rename matter."""
    # never run Git under the exported scratch tree
    args = ("--name-only", "--no-renames", "-z", before)
    if after != WORKTREE:
        return set(str(git(repo, "diff", *args, after, "--")).split("\0")) - {""}
    with without_writing(repo, kept) as env:
        names, new = (str(git(repo, *ask, env=env)) for ask in (("diff", *args, "--"), ("ls-files", "--others", "--exclude-standard", "-z")))
    return {*names.split("\0"), *new.split("\0")} - {""}


def _last_used(graph: Path) -> float:
    with contextlib.suppress(OSError):  # it can go at any time
        return graph.stat().st_mtime
    return 0.0


def _starts(seed: _Seed | None, repo: Path, sha: str, cache: Path | None, version: str, root: Path, files: list[str],
            notes: MadeHere | None, refuse: Callable[[str], None], kept: Path | None = None, ready: Path | None = None,
            lent: Collection[str] = (), links: Collection[str] = ()) -> Iterator[_Seed]:
    """What the graph can start from: the one that is handed over, if it is just this one, then the other side of the review, and where no
    update leads from that, the nearest that is kept. *lent*: the locks of this side that are no part of it. A build takes such a one at its
    word, or came before it, so its graph is not just this one. *links*: of this side (:func:`links_of`). Whether the lock fits is found out again where one is new."""
    if ready is not None and notes is not None and not lent and (handed := _handed_over(ready, root, files, notes, refuse)) is not None:
        yield handed
    if seed is not None:
        yield _asking_the_lock(seed, lent, links)
    if cache is not None and (near := _nearest(repo, sha, cache, version, root, files, notes, refuse, kept, lent)) is not None:
        yield _asking_the_lock(near, lent, links)


def _asking_the_lock(seed: _Seed, lent: Collection[str], links: Collection[str]) -> _Seed:
    """One that goes is asked for by its name (``rust_own_methods``)."""
    return seed if seed.differ.isdisjoint(links) else replace(seed, differ=seed.differ | set(lent))


def _handed_over(ready: Path, root: Path, files: list[str], notes: MadeHere, refuse: Callable[[str], None]) -> _Seed | None:
    """The graph in the database *ready*, which ``pr`` has of the open code, if that is the code that it asks a review of. It counts no
    more than any other that is kept: it was made here, with these options, and what it read is what the *files* under *root* hold. Only as
    it is: no update starts from it."""
    from code_intel.review.built import usable

    for name, differ, load in usable([graph_dir(ready)], root, files, notes, refuse):
        if not differ and (start := load()) is not None and not start[1].changed_folders(root):
            graph, asked, judged = start
            return _Seed(name, graph, asked, differ, judged)
    return None


def _nearest(repo: Path, sha: str, cache: Path, version: str, root: Path, files: list[str], notes: MadeHere | None,
             refuse: Callable[[str], None], kept: Path | None, lent: Collection[str]) -> _Seed | None:
    """Of all graphs kept for this repository, of reviews and of builds, the one from which the fewest files differ, whatever commit it is
    of: an update goes in any direction. In the graph of a build the locks that are *lent* differ."""
    from code_intel.review.built import usable

    found: list[tuple[str, set[str], Callable[[], tuple[KnowledgeGraph, RepoReads, bool] | None]]] = []
    for path in sorted(cache.glob(f"*-{version}.pickle"), key=_last_used, reverse=True):  # of two that are as near, the one used last
        tree = path.name.split("-", 1)[0]
        with contextlib.suppress(RuntimeError, subprocess.CalledProcessError):  # git holds that commit no more
            found.append((f"tree {tree[:12]}", differing(repo, tree, sha, kept), functools.partial(_loaded, path, repo, notes, refuse)))
    if notes is not None and _has_a_limit(repo, cache):
        builds = RevisionStore(cache.parent).reuse_order() if cache.parent.is_dir() else []
        found += ((name, differ.union(lent), load) for name, differ, load in usable(builds, root, files, notes, refuse))
    for name, differ, load in sorted(found, key=lambda each: len(each[1])):
        if (start := load()) is not None:
            graph, asked, judged = start
            return _Seed(name, graph, asked, differ, judged)
    return None


def _loaded(path: Path, repo: Path, notes: MadeHere | None, refuse: Callable[[str], None]) -> tuple[KnowledgeGraph, RepoReads, bool] | None:
    kept = _load(path, repo, notes, refuse)
    return (kept.graph, RepoReads.from_json(kept.asked), kept.judged) if kept is not None else None


@build_collection_interval()  # a graph that is taken as it is, too: its links are made from the stored ones
@noting_reads
def _derive(repo: Path, sha: str, root: Path, files: list[str], seeds: Iterable[_Seed],
            log: Callable[[str], None], judged: bool = True) -> _Built:
    reason = "no kept graph to start from"
    for seed in seeds:
        if not seed.differ and not seed.asked.changed_folders(root):
            log(f"Review graph taken from {seed.name}")
            if seed.judged:
                return seed.graph, seed.asked
            from pipeline.dead_code import detect_dead_code

            _scan_of(root, files)
            return detect_dead_code(seed.graph, root, judged=judged), noted().notes().merge(seed.asked)
        from code_intel.review.refresh import update

        result = update(seed.differ, seed.graph, seed.asked, root, files, log, judged)
        if isinstance(result, KnowledgeGraph):
            log(f"Review graph refreshed from {seed.name} to {sha[:12]}")
            return result, noted().notes().merge(seed.asked)
        reason = result.reason
    message = f"Full review build for {sha[:12]} ({reason})"
    logger.info(message)
    log(message)
    return build_graph(root, files, log, judged), noted().notes()


def _keep(kept: _Kept, path: Path, notes: MadeHere | None = None) -> None:
    try:
        make_state_dir(path.parent.parent)
        path.parent.mkdir(exist_ok=True)
        # Concurrent PRs can share a base. Never share a half-written temporary file.
        scratch = ScratchDir.create(path.parent)  # which first removes those of writers that were killed
        try:
            tmp = scratch.path / "graph"
            with tmp.open("wb") as f:
                pickle.dump(tuple(kept), f, protocol=5)
            if notes is not None:
                notes.note(path.name, digest_of(tmp))
            tmp.replace(path)
        finally:
            scratch.remove()
    except LinkedState as exc:
        logger.warning("The review's graph is not kept for the next review: %s", exc)
    except OSError as exc:
        logger.info("review cache not written (%s)", exc)


def tracked_worktree(repo: Path) -> list[str]:
    """Tracked files plus untracked, non-ignored ones (a new file in a PR is usually not committed yet)."""
    out = str(git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    files = [f for f in out.split("\x00") if f and not f.startswith(OWN_DIR) and (repo / f).is_file()]
    outside = set(leads_out(repo, files))
    return [f for f in files if f not in outside]


def hidden_files(repo: Path) -> frozenset[str]:
    """The files whose changes the user hides from git (``git update-index --skip-worktree``, ``--assume-unchanged``), as people do with a
    password or a setting of their own in a file of the project. No part of the change, and nobody is shown it: a review of open edits
    takes what git holds of them. Every reader of the working tree asks here."""
    # as bytes: a name can hold a carriage return. A folder that belongs to another user, as in a container, git does not read without a
    # setting, since the repository's own settings could start a program. This reads the index alone, and starts none
    said = git(repo, "-c", "safe.directory=*", "-c", "core.fsmonitor=false", "ls-files", "-v", "-z", binary=True)
    rows = os.fsdecode(said if isinstance(said, bytes) else said.encode()).split("\0")
    # one that a sparse checkout leaves out is not on the disk
    return frozenset(name for name in hidden_among(rows) if (repo / name).is_file())


def working_files(repo: Path) -> WorkingFiles:
    """:func:`tracked_worktree`, for :func:`~code_intel.review.sources.read_listed`."""
    return WorkingFiles(tracked_worktree(repo), hidden_files(repo))


class NamedFiles:
    """The files of a folder that an option names. Whatever repository a file is in, this one or another: of a change that the user hides
    from git it is what git holds, and one that git ignores is not read."""

    def __init__(self, *, ignored: bool = False) -> None:
        self._ignored = ignored  # those that git ignores are read, too, as installed packages are
        self._listed: dict[Path, WorkingFiles] = {}

    def read(self, path: Path) -> bytes | None:
        path = path.resolve()
        top = next((at for at in path.parents if (at / ".git").exists()), None)
        if top is None:
            return read_source(path, fresh=True)
        if top not in self._listed:
            self._listed[top] = working_files(top)
        files, name = self._listed[top], path.relative_to(top).as_posix()
        if (hidden := files.is_hidden(top, name)) is not None:
            data = stored(top, hidden)
            return source_utf8(hidden, data) if data is not None else None
        return read_source(path, fresh=True) if self._ignored else read_listed(top, name, files)


def lay_out(repo: Path, into: Path, *, as_links: bool = False) -> Path:
    """The files of the working tree as a review reads them, written under *into*: tracked and new ones, none that git ignores, none behind
    a link that leads out and none that cannot be read; of a hidden change what git holds. *as_links*: a link is one here, too, as it is written and
    also one to a folder, for a graph that is to be the one of the folder itself; else the file that it leads to stands in its place."""
    files = working_files(repo)
    links = [name for name in {*files, *_linked_folders(repo)} - files.hidden if (repo / name).is_symlink()] if as_links else []
    for name in files.difference(links):
        _lay_down(repo, name, files, into)
    for name in sorted(links, reverse=True):  # git still lists the files of a folder that became a link and is not committed: these stand there then
        leads, to = os.readlink(repo / name), into / name
        if not os.path.lexists(to):
            to.parent.mkdir(parents=True, exist_ok=True)
            to.symlink_to(os.path.relpath(leads, (repo / name).parent) if os.path.isabs(leads) else leads)
    here = Path(os.path.realpath(into))
    for to in (into / name for name in links if (into / name).is_symlink()):
        if not (end := Path(os.path.realpath(to))).exists() or not end.is_relative_to(here):  # git ignores what it leads to
            to.unlink()
            _lay_down(repo, to.relative_to(into).as_posix(), files, into)
    return into


def _lay_down(repo: Path, name: str, files: WorkingFiles, into: Path) -> None:
    data = read_listed(repo, name, files, raw=True)
    if data is not None:  # it can be gone since, as an editor's own files
        (into / name).parent.mkdir(parents=True, exist_ok=True)
        (into / name).write_bytes(data)


def _linked_folders(repo: Path) -> list[str]:
    """The links to folders that git holds or would take, but for those that lead out: :func:`tracked_worktree` has none, for they are no files."""
    out = str(git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    links = [name for name in out.split("\x00") if name and (repo / name).is_symlink() and (repo / name).is_dir()]
    outside = set(leads_out(repo, links))
    return [name for name in links if name not in outside]
