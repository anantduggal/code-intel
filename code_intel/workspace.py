"""The resolved set of repositories in one graph, and where each one is mounted.

Every graph path (node ``file_path``, the first part of an id) is ``<mount><path inside the repo>``. A single repo
is mounted at ``""`` so its ids are exactly what they have always been; several repos default to ``"<name>/"``.
The legacy two-repo build mounts the frontend at ``"frontend/"``.

The workspace is saved next to the graph as ``workspace.json`` so servers and tools can map graph paths back to
repositories and files without re-reading the config.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from code_intel.repo_config import ConfigError, RepoConfig, RepoSpec

SIDECAR = "workspace.json"
_SCHEMA = 1


def normalize_mount(mount: str) -> str:
    """``""`` or ``"a/b/"``: forward slashes, no leading slash, one trailing slash, no ``.``/``..`` parts."""
    m = mount.replace("\\", "/").strip()
    if m in ("", ".", "./", "/"):
        return ""
    if m.startswith("/"):
        raise ConfigError(f"mount {mount!r} must be relative")
    parts = [p for p in m.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ConfigError(f"mount {mount!r} must not contain '.' or '..'")
    return "/".join(parts) + "/"


@dataclass(frozen=True)
class RepoMount:
    """One repository of the workspace: its config, its directory on disk, and its mount in graph paths."""

    spec: RepoSpec
    root: Path
    mount: str

    @property
    def name(self) -> str:
        """The repo's name from the config."""
        return self.spec.name


class Workspace:
    """Repositories with validated, non-overlapping mounts."""

    def __init__(self, repos: tuple[RepoMount, ...]) -> None:
        if not repos:
            raise ConfigError("a workspace needs at least one repository")
        self.repos = repos
        # Longest mount first, so nested-looking prefixes resolve to the most specific repo.
        self._by_mount = sorted(repos, key=lambda r: len(r.mount), reverse=True)

    # -- construction --------------------------------------------------------------------------------------

    @classmethod
    def from_config(cls, cfg: RepoConfig, check_dirs: bool = True) -> Workspace:
        """Mount every configured repo (one repo at the root, several at ``<name>/`` unless set) and validate."""
        single = len(cfg.repos) == 1
        mounts = []
        for spec in cfg.repos:
            mount = normalize_mount(spec.mount if spec.mount is not None else ("" if single else f"{spec.name}/"))
            mounts.append(RepoMount(spec=spec, root=spec.path, mount=mount))
        ws = cls(tuple(mounts))
        ws.validate(check_dirs=check_dirs, strict_root=not cfg.legacy)
        return ws

    def validate(self, check_dirs: bool = True, strict_root: bool = True) -> None:
        """Raise ConfigError for two root mounts, nested mounts, missing directories or (strict) a root-repo name clash.

        The checks run in that order and the first failure is raised; ``check_dirs=False`` skips the last two.
        """
        roots = [r for r in self.repos if r.mount == ""]
        _at_most_one_root(roots)
        mounted = [r for r in self.repos if r.mount]
        _no_nested_mounts(mounted)
        if check_dirs:
            _directories_exist(self.repos)
            if roots and strict_root:
                _no_clash_with_root(roots[0], mounted)

    # -- lookups ---------------------------------------------------------------------------------------------

    @property
    def names(self) -> tuple[str, ...]:
        """Repo names in config order."""
        return tuple(r.name for r in self.repos)

    def get(self, name: str) -> RepoMount:
        """The repo called *name*; KeyError if there is none."""
        for r in self.repos:
            if r.name == name:
                return r
        raise KeyError(name)

    def mount_of_path(self, graph_path: str) -> RepoMount | None:
        """The repo whose mount is the longest prefix of *graph_path* (the root mount matches anything left)."""
        for r in self._by_mount:
            if r.mount == "" or graph_path.startswith(r.mount):
                return r
        return None

    def repo_of(self, graph_path: str) -> str | None:
        """Repo name for a graph path or node id (ids start with the graph path)."""
        r = self.mount_of_path(graph_path)
        return r.name if r else None

    def graph_path(self, repo: str, rel_path: str) -> str:
        """Graph path of *rel_path* inside *repo*."""
        return self.get(repo).mount + PurePosixPath(rel_path).as_posix()

    def abs_path(self, graph_path: str) -> Path:
        """The file on disk for a graph path."""
        r = self.mount_of_path(graph_path)
        if r is None:
            raise KeyError(graph_path)
        return r.root / graph_path[len(r.mount) :]

    # -- sidecar ---------------------------------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """The ``workspace.json`` form (see from_dict)."""
        return {
            "schema": _SCHEMA,
            "repos": [
                {
                    "name": r.name,
                    "mount": r.mount,
                    "root": str(r.root),
                    "languages": list(r.spec.languages),
                    "role": r.spec.role,
                    "display_name": r.spec.display_name,
                }
                for r in self.repos
            ],
        }

    def save_sidecar(self, out_dir: Path) -> Path:
        """Write ``workspace.json`` into *out_dir* atomically; return its path."""
        path = out_dir / SIDECAR
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=1) + "\n")
        tmp.replace(path)
        return path

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Workspace:
        """Rebuild a workspace from its ``workspace.json`` form; ConfigError on an unknown schema."""
        if data.get("schema") != _SCHEMA:
            raise ConfigError(f"unsupported {SIDECAR} schema: {data.get('schema')!r}")
        repos = []
        for r in data["repos"]:
            spec = RepoSpec(
                name=r["name"],
                path=Path(r["root"]),
                mount=r["mount"],
                languages=tuple(r.get("languages", ("auto",))),
                role=r.get("role", ""),
                display_name=r.get("display_name", ""),
            )
            repos.append(RepoMount(spec=spec, root=Path(r["root"]), mount=normalize_mount(r["mount"])))
        return cls(tuple(repos))

    @classmethod
    def load_sidecar(cls, out_dir: Path) -> Workspace | None:
        """The saved workspace next to a graph, or None for graphs built before workspaces existed."""
        path = out_dir / SIDECAR
        if not path.is_file():
            return None
        return cls.from_dict(json.loads(path.read_text()))


def _at_most_one_root(roots: list[RepoMount]) -> None:
    if len(roots) > 1:
        raise ConfigError(f"only one repo can be mounted at the root: {', '.join(r.name for r in roots)}")


def _no_nested_mounts(mounted: list[RepoMount]) -> None:
    """No mount is a prefix of another repo's (an equal mount counts); the first such pair, in config order, is named."""
    for a in mounted:
        for b in mounted:
            if a is not b and b.mount.startswith(a.mount):
                raise ConfigError(f"mount {b.mount!r} ({b.name}) is inside mount {a.mount!r} ({a.name})")


def _directories_exist(repos: tuple[RepoMount, ...]) -> None:
    for r in repos:
        if not r.root.is_dir():
            raise ConfigError(f"repo {r.name!r}: directory not found: {r.root}")


def _no_clash_with_root(root: RepoMount, mounted: list[RepoMount]) -> None:
    """A mount's first folder must not already exist in the root repo (file or folder): the two would share paths."""
    for r in mounted:
        top = r.mount.split("/")[0]
        if (root.root / top).exists():
            raise ConfigError(f"mount {r.mount!r} ({r.name}) clashes with {top!r} in the root repo {root.name!r}; set a different mount")
