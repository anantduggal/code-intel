"""One tracked-file scan per repository, and include/exclude path patterns.

Pattern shapes (gitignore-like; paths are repo-relative with forward slashes):

- ``vendor/`` -- a directory with this name at any depth; ``/vendor/`` -- only at the repository root.
- ``src/gen/**``, ``**/migrations/**``, ``/tools/*.py`` -- a path glob anchored at the root (it contains a ``/``
  other than a trailing one). ``**`` matches any number of directories, ``*`` and ``?`` stay inside one.
- ``*_pb2.py``, ``*.min.js`` -- a basename glob (no ``/``), matched against the file name at any depth.

Lines in an ``--exclude-file`` are patterns too; blank lines and ``#`` comments are skipped.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import subprocess
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code_intel.repo_top import git_env
from pipeline.file_state import FileState, file_state, stamp
from pipeline.source import read_source

if TYPE_CHECKING:
    from code_intel.repo_config import RepoConfig, RepoSpec

logger = logging.getLogger(__name__)


def _glob_to_regex(glob: str) -> str:
    out = []
    i = 0
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


@lru_cache(maxsize=1024)
def compile_pattern(pattern: str) -> re.Pattern[str]:
    """A regex that matches a repo-relative path (or any of its parent directories) for *pattern*."""
    p = pattern.strip().replace("\\", "/")
    if not p:
        raise ValueError("empty pattern")
    anchored = p.startswith("/")
    p = p.lstrip("/")
    is_dir = p.endswith("/")
    p = p.rstrip("/")
    if "/" not in p and not anchored:
        # basename glob, or a directory name at any depth
        body = _glob_to_regex(p)  # like gitignore, "docs" names a file or a directory; "docs/" only a directory
        return re.compile(rf"(?:^|.*/){body}/.*" if is_dir else rf"(?:^|.*/){body}(?:/.*)?$")
    body = _glob_to_regex(p)
    return re.compile(rf"^{body}/.*" if is_dir else rf"^{body}(?:/.*)?$")


class PathFilter:
    """Keeps a path when it matches an include pattern (if any are given) and no exclude pattern."""

    def __init__(self, exclude: Iterable[str] = (), include: Iterable[str] = (), *, counting: bool = True) -> None:
        self.exclude = tuple(dict.fromkeys(p.strip() for p in exclude if p.strip()))
        self.include = tuple(dict.fromkeys(p.strip() for p in include if p.strip()))
        self._ex = [(p, compile_pattern(p)) for p in self.exclude]
        self._in = [compile_pattern(p) for p in self.include]
        self.counts: Counter[str] = Counter()  # pattern (or "<not included>") -> paths dropped
        self._counting = counting

    def __call__(self, rel_path: str) -> bool:
        return self.keep(rel_path)

    def keep(self, rel_path: str, count: bool = True) -> bool:
        """True if *rel_path* is kept; dropped paths are counted per pattern unless *count* is False."""
        count = count and self._counting
        rel = rel_path.replace("\\", "/").lstrip("/")
        if self._in and not any(r.match(rel) for r in self._in):
            if count:
                self.counts["<not included>"] += 1
            return False
        for pattern, rx in self._ex:
            if rx.match(rel):
                if count:
                    self.counts[pattern] += 1
                return False
        return True

    def __bool__(self) -> bool:
        return bool(self.exclude or self.include)

    def fingerprint(self) -> str | None:
        """Stable id of the pattern set (None when there are no patterns), stored in the build manifest."""
        if not self:
            return None
        blob = "\n".join(["exclude", *sorted(self.exclude), "include", *sorted(self.include)])
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    def uncounted(self) -> PathFilter:
        """These patterns, dropping paths without counting them (another walk over the same files counts them)."""
        return PathFilter(self.exclude, self.include, counting=False)

    def summary(self) -> dict[str, int]:
        """Paths dropped so far, per pattern (``"<not included>"`` for include misses), sorted by pattern."""
        return dict(sorted(self.counts.items()))


#: why a path that :func:`leads_out` names was not read
LINKED = "a path leads out of the repository or to a file git ignores (or gives no answer about)"


def leads_out(root: Path, names: Iterable[str]) -> list[str]:
    """Those of *names* (paths under *root*) that a symbolic link, the file's own or a folder's, takes out of the
    repository, or to a file in it that git ignores or gives no answer about. They are not read: a repository may link
    to anything on the machine, a key or another project, and what is read here is stored in a graph and shown to a
    model."""
    names = list(names)
    led = _followed(root, names)
    return [n for n in names if n in led and led[n][1]]


def _followed(root: Path, names: list[str]) -> dict[str, tuple[str, bool]]:
    """Where each of *names* that goes through a link or a ".." leads, and whether :func:`leads_out` names it."""
    base = os.path.realpath(root)
    linked = {"": False}  # path -> where it leads has to be looked up: it goes through a link or a "..", or is absolute

    def under_link(path: str) -> bool:
        below = []
        while path not in linked:
            above = os.path.dirname(path)
            if above == path:  # "/" or "//"
                linked[path] = True
                break
            below.append(path)
            path = above
        found = linked[path]
        for step in reversed(below):
            found = linked[step] = found or os.path.basename(step) == ".." or os.path.islink(os.path.join(base, step))
        return found

    target = {n: os.path.realpath(os.path.join(base, n)) for n in names if under_link(n)}
    out = [n for n, path in target.items() if not _is_under(path, base)]
    top = _top(base) if out else base
    out = [n for n in out if not _is_under(target[n], top)]
    inside = {target[n] for n in target.keys() - set(out)}
    ignored = _ignored(base, sorted(inside)) if inside else set()
    return {n: (path, n in out or path in ignored) for n, path in target.items()}


def _ignored(base: str, paths: Iterable[str]) -> set[str]:
    """Those of *paths* that are not to be read: git ignores them, they are its own (``.git/config`` can hold a
    password), or it gives no answer. Each repository is asked about its own files, all in one call; one that lies in
    *base*'s, such as a submodule, is a file of the repository around it, which is asked about it next."""
    home = repository_of(base)
    ignored: set[str] = set()
    about = {p: p for p in paths}  # what is asked about for a path: itself, then the repository that holds it
    while about:
        repositories: dict[str | None, set[str]] = {}
        holds = {folder: repository_of(folder) for folder in {os.path.dirname(name) for name in about.values()}}
        for name in about.values():
            repositories.setdefault(holds[os.path.dirname(name)], set()).add(name)
        said = {top: _said_ignored(top, base, names) for top, names in repositories.items()}
        around = {}
        for path, name in about.items():
            top = holds[os.path.dirname(name)]
            if name in said[top]:
                ignored.add(path)
            elif top is not None and not (home and _same_file(top, home)):
                around[path] = top
        about = around
    return ignored


def _said_ignored(top: str | None, base: str, paths: set[str]) -> set[str]:
    """Those of *paths*, files of the repository at *top*, that git does not say it holds or would take: all of them
    when it gives no answer. None where there is no repository (*top* None). In a *base* that is itself ignored git
    calls every file so, and those in it do not count: whoever names that folder wants it read."""
    env = git_env()
    if top is None:
        if "GIT_DIR" not in os.environ:
            return set()
        env.update({name: os.path.abspath(os.environ[name]) for name in ("GIT_DIR", "GIT_WORK_TREE") if name in os.environ})
    folder = top or base
    own = {p for p in paths if ".git" in os.path.relpath(p, folder).lower().split(os.sep)}
    asked: dict[str, str] = {}
    for path in {*paths.difference(own), base}:
        name = os.path.relpath(path, folder)
        if path == base and (name == os.curdir or name.startswith(os.pardir)):
            continue
        for spelled in {name, unicodedata.normalize("NFC", name)}:  # the form in which git on a Mac knows a name
            if spelled == name or _same_file(os.path.join(folder, spelled), path):
                asked[f"./{spelled}"] = path  # with "./" no name can be a pattern to git
    # a disk that takes two spellings for one file, whatever the repository was told about it
    either_case = ["-c", "core.ignorecase=true"] if _same_file(folder, folder.swapcase()) else []
    command = ["git", *either_case, "check-ignore", "-z", "--stdin"]
    try:
        res = subprocess.run(command, cwd=folder, env=env, input=os.fsencode("\0".join(asked)), capture_output=True, check=False)
    except OSError:  # no git
        return paths
    if res.returncode not in (0, 1):
        return paths
    said = {asked[name] for name in os.fsdecode(res.stdout).split("\0") if name}
    if base in said:
        said = {p for p in said if not _is_under(p, base)}
    return own | (said & paths)


def repository_of(folder: str) -> str | None:
    """The top of the repository that *folder* lies in."""
    return next((at for at in (folder, *map(str, Path(folder).parents)) if os.path.lexists(os.path.join(at, ".git"))), None)


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _is_under(path: str, folder: str) -> bool:
    """Whether *folder* is *path* or a folder above it, as the disk sees it: one folder can have several spellings
    (letter case, Unicode form), and git, a link and the caller need not use the same one."""
    at = os.stat(folder)
    for above in (path, *map(str, Path(path).parents)):
        try:
            if os.path.samestat(os.stat(above), at):
                return True
        except OSError:
            continue  # a broken link: the folders above its target still tell
    return False


@lru_cache(maxsize=128)  # an answer asks file by file
def _top(root: str) -> str:
    """The repository's own root: *root* may be a folder of it, which may link to the folders beside it."""
    try:
        res = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root, env=git_env(), capture_output=True, text=True, check=False)
    except OSError:
        return root  # no git: the folder is all there is
    return res.stdout.removesuffix("\n") if res.returncode == 0 and res.stdout.strip() else root


#: folders a walk of the disk does not enter
_SKIP_DIRS = frozenset({".venv", "node_modules", ".git", "__pycache__", ".mypy_cache"})


def files_named(name: str, root: Path) -> list[Path]:
    """The files called *name* anywhere under *root*, committed or not, without those that git ignores. One may be a
    link: ``pipeline.repo_files`` says whether it is to be read."""
    found: list[str] = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        if name in files:
            found.append(os.path.relpath(os.path.join(folder, name), root))
    base = os.path.realpath(root)
    at = {os.path.join(base, f): f for f in found}
    left = {at[path] for path in _ignored(base, list(at))}
    return [root / f for f in found if f not in left]


def read_file(root: Path, rel_path: str, *, source: bool = False, fresh: bool = False) -> bytes | None:
    """*rel_path*'s bytes on disk; None when it is absent or unreadable, or a link leads where :func:`leads_out` says.
    For a path that does not come from a list that function has been through, such as one a model wrote.
    Pass source=True for parser input, with fresh=True when it must come directly from disk."""
    try:
        if leads_out(root, [rel_path]):
            return None
        path = root / rel_path
        return read_source(path, fresh=fresh) if source else path.read_bytes()
    except (OSError, ValueError):  # ValueError: a null character
        return None


def _ls_files(root: Path, *options: str) -> list[str]:
    # a name can be any bytes on Linux: decoded as the file system functions do, not as text
    result = subprocess.run(["git", "ls-files", "-z", *options], cwd=root, capture_output=True, check=True)
    return [os.fsdecode(f) for f in result.stdout.split(b"\0") if f]


def _source_files(root: Path) -> list[str]:
    """What a build reads: every file that git holds, and every new one that it does not ignore, whether or not anybody has
    added it yet. Another repository that lies in the folder is one entry to git, ending in "/", and is not read. Nor is a new
    file whose name is no text (Linux allows any bytes), since the graph stores names as text."""
    return _listed(root)[0]


def _listed(root: Path) -> tuple[list[str], frozenset[str]]:
    """The :func:`_source_files`, and those of them whose changes the user hides from git: one question to git for both."""
    try:
        entries = _ls_files(root, "-v", "--cached", "--others", "--exclude-standard")
    except subprocess.CalledProcessError as exc:  # git refuses to look at the disk, as with core.bare: the index still answers
        entries = _ls_files(root, "-v")
        _say_not_known(root, os.fsdecode(exc.stderr).strip())
        return [entry[2:] for entry in entries], hidden_among(entries)
    # '?' marks the new ones; dict, for a file in conflict has an entry for each side
    names = {entry[2:]: entry.startswith("?") for entry in entries}
    return [name for name, new in names.items() if not name.endswith("/") and not (new and printable(name) != name)], hidden_among(entries)


def hidden_among(entries: Iterable[str]) -> frozenset[str]:
    """Of the entries of ``git ls-files -v`` the names with a mark that hides changes: S is skip-worktree, a small letter assume
    unchanged."""
    return frozenset(entry[2:] for entry in entries if entry[:1] == "S" or entry[:1].islower())


def _ignored_files(root: Path) -> set[str]:
    """Those that git ignores, a folder ignored as a whole as one entry; none is known where git refuses to look for them."""
    try:
        return set(_ls_files(root, "--others", "--ignored", "--exclude-standard", "--directory"))
    except subprocess.CalledProcessError as exc:
        if repository_of(os.path.realpath(root)):  # a review can supply a list of files outside a checkout
            _say_not_known(root, os.fsdecode(exc.stderr).strip())
        return set()


@lru_cache(maxsize=128)  # several stages ask, and it is said once
def _say_not_known(root: Path, why: str) -> None:
    logger.warning("Files that git does not hold in %s are not known: %s", root, why)


def tracked_files(root: Path) -> list[str]:
    """All files of the repository under *root* (:func:`_source_files`), without those :func:`leads_out` names."""
    names = _source_files(root)
    led = _followed(root, names)
    return [f for f in names if f not in led or not led[f][1]]


def held(root: Path, names: Iterable[str]) -> list[str]:
    """Those of *names*, paths under *root* found by a look at the disk, that are the repository's: a build takes source only
    from those. In a folder without a repository nobody can say, and all count that no link takes out of it."""
    names = list(names)
    try:
        listed = set(_source_files(root))
    except (OSError, subprocess.CalledProcessError):
        listed = set() if repository_of(os.path.realpath(root)) else set(names)
    names = [n for n in names if n in listed]
    left = set(leads_out(root, names))
    return [n for n in names if n not in left]


def left_out(roots: Iterable[Path | None], scanner: Scanner, verbose: bool = False, refused: Iterable[Path] = ()) -> str:
    """The line that names what a build of *roots* did not read for the reason in ``LINKED``, all of it when
    *verbose*; "" when there is nothing. *scanner*: the build's, which has listed the files. *refused*: what its stages asked for
    besides the files git holds."""
    names: list[str] = []
    present = [r for r in roots if r is not None and r.is_dir()]
    rest = list(refused)
    for root in present:
        try:
            out = scanner.led_out(root)
        except (OSError, subprocess.CalledProcessError):
            out = []  # not a git repository: the walk of it says so
        out += sorted({p.relative_to(root).as_posix() for p in rest if p.is_relative_to(root)}.difference(out))
        rest = [p for p in rest if not p.is_relative_to(root)]
        names += [f"{root.name}/{n}" for n in out] if len(present) > 1 else out
    names += sorted({os.path.relpath(p, present[0]) for p in rest}) if present else []  # "extends": "../../base.json"
    shown = printable(", ".join(names)) if verbose else some(names, "--verbose")
    return f"Not read, {LINKED}: {shown}" if names else ""


def printable(text: str) -> str:
    """*text* for a terminal, which refuses the bytes of a file name that are no UTF-8: they are written out."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def some(names: list[str], option: str, most: int = 10) -> str:
    """The first names of a list for people; *option* is the one that gives them all."""
    return printable(", ".join(names[:most])) + (f" and {len(names) - most} more ({option} names all)" if len(names) > most else "")


class Scanner:
    """Caches one tracked-file scan per repository root, and one state per file, for the whole build."""

    def __init__(self) -> None:
        self._cache: dict[Path, list[str]] = {}
        self._out: dict[Path, list[str]] = {}
        self._hidden: dict[Path, frozenset[str]] = {}
        self._led: dict[Path, dict[str, tuple[str, bool]]] = {}
        self._ignored: dict[Path, set[str]] = {}
        self._states: dict[Path, FileState | None] = {}
        self._stamps: dict[Path, tuple[int, int, int, int] | None] = {}  # of the files in _states, taken just before

    @property
    def roots(self) -> tuple[Path, ...]:
        """All repositories scanned for this build, including a separate frontend."""
        return tuple(self._cache)

    def files(self, root: Path) -> list[str]:
        """Tracked files under *root* that no link takes out. Later calls reuse the lists."""
        key = root.resolve()
        if key not in self._cache:
            names, self._hidden[key] = _listed(key)
            led = _followed(key, names)
            self._led[root] = led
            self._out[key] = [f for f in names if f in led and led[f][1]]
            self._cache[key] = [f for f in names if f not in led or not led[f][1]]
        return self._cache[key]

    def holds(self, root: Path, files: list[str]) -> None:
        """*root* is no checkout, where git would be asked, but the *files* of a commit."""
        self._cache[root.resolve()], self._ignored[root.resolve()] = list(files), set()

    def led_out(self, root: Path) -> list[str]:
        """The files under *root* that a link takes out: not among :meth:`files`."""
        self.files(root)
        return list(self._out[root.resolve()])

    def hidden(self, root: Path) -> frozenset[str]:
        """The files under *root* whose changes the user hides from git, as they were marked when :meth:`files` listed them, which is
        before any of them is read."""
        self.files(root)
        return self._hidden[root.resolve()]

    def leads_out(self, root: Path, name: str) -> bool:
        """Whether :func:`leads_out` names *name*. git is asked once for each place to which a link leads: a file may
        become a link, or a link lead elsewhere, while the build runs."""
        if root not in self._led:
            with contextlib.suppress(subprocess.CalledProcessError, OSError):  # no repository
                self.files(root)
        led, base = self._led.setdefault(root, {}), os.path.realpath(root)
        target = os.path.realpath(os.path.join(base, name))
        if target == os.path.join(base, name) and not os.path.isabs(name):
            return False
        if name not in led or led[name][0] != target:
            led[name] = target, bool(leads_out(root, [name]))
        return led[name][1]

    def ignored(self, root: Path) -> set[str]:
        """Files under *root* that git ignores: no source file, but a stage may read one (a generated ``pyproject.toml``). A
        folder that git ignores as a whole is one entry, ending in ``/``."""
        key = root.resolve()
        if key not in self._ignored:
            self._ignored[key] = _ignored_files(key)
        return self._ignored[key]

    def state(self, path: Path, stored: FileState | None = None) -> FileState | None:
        """``path``'s state (:func:`pipeline.file_state.file_state`) when the build first asked, before it parsed the
        file: an edit made during the build then differs from it, and the next update reads the file again."""
        if path not in self._states:
            self._stamps[path] = stamp(path)
            self._states[path] = file_state(path, stored)
        return self._states[path]

    def touched(self, path: Path) -> bool:
        """Whether the file was written, came or went after the build first asked for its state, whatever it holds now."""
        return path in self._stamps and stamp(path) != self._stamps[path]


def read_pattern_file(path: Path) -> list[str]:
    """Patterns from a file: one per line, blank lines and ``#`` comments skipped."""
    out = []
    for line in path.read_text().splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


@dataclass
class ScanContext:
    """The build's one scan per repository plus the path filters of the (up to two) legacy repos."""

    be: PathFilter = field(default_factory=PathFilter)
    fe: PathFilter = field(default_factory=PathFilter)
    scanner: Scanner = field(default_factory=Scanner)
    config: Any = None  # the RepoConfig the filters came from (None when built without one)
    fe_is_root: bool = False  # the TS/JS walk ("fe") reads the root repository itself: build --repo's own TS/JS

    def fingerprint(self) -> str | None:
        """Stored in the manifest: a different pattern set forces a full build."""
        parts = [self.be.fingerprint(), self.fe.fingerprint()]
        if not any(parts):
            return None
        return hashlib.sha256("|".join(p or "" for p in parts).encode()).hexdigest()[:16]

    def _filter(self, side: str) -> PathFilter:
        """The root's patterns also cover its own TS/JS; uncounted there, since the root's walk counts every drop."""
        if side == "be":
            return self.be
        return self.be.uncounted() if self.fe_is_root else self.fe

    def walk_kwargs(self, side: str, root: Path) -> dict[str, Any]:
        """``files=`` / ``path_filter=`` for ``walk_repo`` (side "be") or ``walk_ts_repo`` (side "fe")."""
        flt = self._filter(side)
        try:
            files: list[str] | None = self.scanner.files(root)
        except (subprocess.CalledProcessError, OSError):
            files = None  # let the walker list (and report) on its own, exactly as without a shared scan
        return {"files": files, "path_filter": flt if flt else None}

    def source_predicate(self, side: str, base: Callable[[str], bool]) -> Callable[[str], bool]:
        """*base* (a source-type check for change detection) narrowed by the side's filter, without counting."""
        flt = self._filter(side)
        if not flt:
            return base
        return lambda p: base(p) and flt.keep(p, count=False)

    def ts_of_root(self) -> ScanContext:
        """This context for a build of the root repository's own TS/JS: the root's patterns for it too. The pattern
        fingerprint stays the root's: the manifest records the TS/JS layout on its own (``ts_at_real_paths``)."""
        return replace(self, fe_is_root=True)

    def excluded(self) -> dict[str, dict[str, int]]:
        """Dropped-path counts per side (``be``/``fe``), only the sides that dropped something (for the build report)."""
        return {k: v for k, v in (("be", self.be.summary()), ("fe", self.fe.summary())) if v}


def build_scan_context(
    repo_path: Path,
    exclude: Iterable[str] = (),
    exclude_file: Path | None = None,
    config: Path | None = None,
    scanner: Scanner | None = None,
) -> ScanContext:
    """Patterns from ``.code-intel.toml`` (or ``--config``), ``--exclude`` and ``--exclude-file``.

    Global ``[exclude]`` / ``[include]`` patterns apply to every repository; a repo's own ``exclude`` /
    ``include`` (in ``[[repos]]``) apply to that repository (here: the ``--repo`` one). ``scanner``: with the files as somebody has just
    listed them.
    """
    from code_intel.repo_config import load_repo_config

    patterns = list(exclude) + (read_pattern_file(exclude_file) if exclude_file else [])
    cfg = load_repo_config(repo_path, config, exclude=patterns)
    # With several [[repos]] these are the first repository's filters; `build` gives each repository its own
    # context (repo_scan_context).
    first = cfg.repos[0]
    return ScanContext(
        be=PathFilter(cfg.exclude + first.exclude, cfg.include + first.include),
        fe=PathFilter(cfg.exclude, cfg.include),
        scanner=scanner or Scanner(),
        config=cfg,
    )


def repo_scan_context(cfg: RepoConfig, spec: RepoSpec, scanner: Scanner | None = None) -> ScanContext:
    """One repository of a several-repository build: the global patterns plus its own, for all its languages."""
    flt = PathFilter(cfg.exclude + spec.exclude, cfg.include + spec.include)
    return ScanContext(be=flt, fe=PathFilter(flt.exclude, flt.include), scanner=scanner or Scanner(), config=cfg)


def disabled_languages(scan: ScanContext, known: set[str], excluded: Iterable[str] = ()) -> set[str]:
    """Apply one language policy to a checkout and to its exported review tree."""
    enabled = set(getattr(scan.config, "languages_enabled", ()) or ())
    disabled = set(getattr(scan.config, "languages_disabled", ()) or ())
    excluded = set(excluded)
    unknown = sorted((excluded | enabled) - known)
    if unknown:
        raise ValueError(f"unknown language(s) {', '.join(unknown)}; known: {', '.join(sorted(known))}")
    return disabled | excluded | (known - enabled if enabled else set())
