"""One tracked-file scan per repository, and include/exclude path patterns.

Pattern shapes (gitignore-like; paths are repo-relative with forward slashes):

- ``vendor/`` -- a directory with this name at any depth; ``/vendor/`` -- only at the repository root.
- ``src/gen/**``, ``**/migrations/**``, ``/tools/*.py`` -- a path glob anchored at the root (it contains a ``/``
  other than a trailing one). ``**`` matches any number of directories, ``*`` and ``?`` stay inside one.
- ``*_pb2.py``, ``*.min.js`` -- a basename glob (no ``/``), matched against the file name at any depth.

Lines in an ``--exclude-file`` are patterns too; blank lines and ``#`` comments are skipped.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code_intel.repo_config import RepoConfig, RepoSpec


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


def tracked_files(root: Path) -> list[str]:
    """All files tracked by git under *root* (one ``git ls-files -z``)."""
    result = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True)
    return [f for f in result.stdout.split("\x00") if f]


class Scanner:
    """Caches one tracked-file scan per repository root for the whole build."""

    def __init__(self) -> None:
        self._cache: dict[Path, list[str]] = {}

    def files(self, root: Path) -> list[str]:
        """Tracked files under *root*; git runs once per root, later calls reuse the list."""
        key = root.resolve()
        if key not in self._cache:
            self._cache[key] = tracked_files(key)
        return self._cache[key]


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
) -> ScanContext:
    """Patterns from ``.code-intel.toml`` (or ``--config``), ``--exclude`` and ``--exclude-file``.

    Global ``[exclude]`` / ``[include]`` patterns apply to every repository; a repo's own ``exclude`` /
    ``include`` (in ``[[repos]]``) apply to that repository (here: the ``--repo`` one).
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
