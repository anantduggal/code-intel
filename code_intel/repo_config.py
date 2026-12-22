"""``.code-intel.toml``: which repositories to index and how (stdlib ``tomllib`` only).

Merge order: built-in defaults < ``.code-intel.toml`` < CLI overrides. Unknown keys are warnings, not errors,
so a config written for a newer version still loads. Example::

    [[repos]]
    name = "api"
    path = "backend"            # relative to the config file
    languages = ["python"]      # default ["auto"]

    [[repos]]
    name = "web"
    path = "frontend"
    mount = "web/"              # graph path prefix; default "" for one repo, "<name>/" for several

    [exclude]
    patterns = ["vendor/", "**/migrations/**", "*_pb2.py"]

With no config file, the repository at the start directory is the only repo (mount ``""``), which is exactly
what ``code-intel build --repo PATH`` has always done.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from pipeline.scan import leads_out

logger = logging.getLogger(__name__)

CONFIG_FILENAME = ".code-intel.toml"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Sections later commits give typed accessors to; their keys are validated here.
_SECTION_KEYS: dict[str, frozenset[str]] = {
    "exclude": frozenset({"patterns"}),
    "include": frozenset({"patterns"}),
    "languages": frozenset({"enabled", "disabled"}),
    "dead_code": frozenset({"roots", "alive_decorators", "alive_patterns"}),  # pipeline/dead_code.py _dead_code_config
    "entry_points": frozenset({"metadata_decorators", "decorators"}),
    "coupling": frozenset({"bot_author_patterns"}),
    "community": frozenset({"strip_prefixes"}),
    "typescript": frozenset({"layers", "workspaces"}),
    "flags": frozenset({"providers"}),
    "api_clients": frozenset({"styles", "client_objects"}),
    "mcp": frozenset({"tools"}),  # opt-in MCP tools by name or group (code_intel/advanced/mcp.py)
    "frameworks": frozenset({"enabled", "disabled"}),
}
_REPO_KEYS = frozenset({"name", "path", "mount", "languages", "role", "display_name", "include", "exclude"})


class ConfigError(ValueError):
    """The configuration cannot be used (bad type, missing key, clashing mounts)."""


@dataclass(frozen=True)
class RepoSpec:
    """One repository as configured (paths not yet validated; see ``code_intel.workspace``)."""

    name: str
    path: Path
    mount: str | None = None
    languages: tuple[str, ...] = ("auto",)
    role: str = ""
    display_name: str = ""
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepoConfig:
    repos: tuple[RepoSpec, ...]
    exclude: tuple[str, ...] = ()
    include: tuple[str, ...] = ()
    languages_enabled: tuple[str, ...] = ()
    languages_disabled: tuple[str, ...] = ()
    sections: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    source: Path | None = None
    legacy: bool = False
    warnings: tuple[str, ...] = ()

    def section(self, name: str) -> Mapping[str, Any]:
        """The raw table for *name* (empty if absent)."""
        return self.sections.get(name, MappingProxyType({}))


def _strs(value: Any, where: str) -> tuple[str, ...]:
    """``value`` as strings: none for a missing value, one for a lone string; anything but strings is an error."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, Sequence) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where} must be a list of strings")
    return tuple(value)


def _unknown_keys(given: Iterable[str], known: Iterable[str], what: str) -> list[str]:
    """A warning for each key of ``given`` that is not ``known``, in sorted order."""
    return [f"{what} {key!r} (ignored)" for key in sorted(set(given) - set(known))]


def _repo_name(raw: Mapping[str, Any], path: str, index: int, where: str) -> str:
    """The repo's ``name``; without one, the last part of its path, or ``repo<N>``. It must match _NAME_RE."""
    name = raw.get("name") or Path(path).name or f"repo{index + 1}"
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ConfigError(f"{where}: name {name!r} must match {_NAME_RE.pattern}")
    return name


def _repo_spec(raw: Any, base: Path, index: int, warnings: list[str]) -> RepoSpec:
    """The ``index``-th ``[[repos]]`` table as a spec; its unknown keys are added to ``warnings``."""
    where = f"[[repos]] #{index + 1}"
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{where} must be a table")
    warnings.extend(_unknown_keys(raw, _REPO_KEYS, f"{where}: unknown key"))
    path = raw.get("path")
    if not isinstance(path, str) or not path:
        raise ConfigError(f"{where}: 'path' is required")
    name = _repo_name(raw, path, index, where)
    mount = raw.get("mount")
    if mount is not None and not isinstance(mount, str):
        raise ConfigError(f"{where}: 'mount' must be a string")
    return RepoSpec(
        name=name,
        path=(base / path).resolve(),
        mount=mount,
        languages=_strs(raw.get("languages"), f"{where} languages") or ("auto",),
        role=str(raw.get("role", "")),
        display_name=str(raw.get("display_name", "")),
        include=_strs(raw.get("include"), f"{where} include"),
        exclude=_strs(raw.get("exclude"), f"{where} exclude"),
    )


def _sections(data: Mapping[str, Any], warnings: list[str]) -> dict[str, Mapping[str, Any]]:
    """The known tables of ``data``, each a read-only copy; their unknown keys are added to ``warnings``."""
    sections: dict[str, Mapping[str, Any]] = {}
    for name, keys in _SECTION_KEYS.items():
        table = data.get(name)
        if table is None:
            continue
        if not isinstance(table, Mapping):
            raise ConfigError(f"[{name}] must be a table")
        warnings.extend(_unknown_keys(table, keys, f"[{name}]: unknown key"))
        sections[name] = MappingProxyType(dict(table))
    return sections


def _repos(raw_repos: Any, base: Path, default_repo: Path, warnings: list[str]) -> tuple[RepoSpec, ...]:
    """The ``[[repos]]`` tables as specs, or ``default_repo`` alone when the config has no ``repos`` key. Names must be
    unique."""
    if raw_repos is None:
        return (RepoSpec(name=_default_name(default_repo), path=default_repo.resolve()),)
    if not isinstance(raw_repos, list) or not raw_repos:
        raise ConfigError("[[repos]] must be a non-empty array of tables")
    repos = tuple(_repo_spec(r, base, i, warnings) for i, r in enumerate(raw_repos))
    names = [r.name for r in repos]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ConfigError(f"duplicate repo names: {', '.join(dupes)}")
    return repos


def _section_strs(sections: Mapping[str, Mapping[str, Any]], name: str, key: str) -> tuple[str, ...]:
    """``[name] key`` as strings (see _strs)."""
    return _strs(sections.get(name, {}).get(key), f"[{name}] {key}")


def parse_config(data: Mapping[str, Any], base: Path, default_repo: Path, source: Path | None = None) -> RepoConfig:
    """Build a :class:`RepoConfig` from a parsed TOML mapping; relative paths resolve against *base*.

    The warnings are logged once the tables and repos are read: a bad table or repo raises before any is logged, a
    bad pattern or language list after.
    """
    warnings = _unknown_keys(data, {*_SECTION_KEYS, "repos"}, "unknown top-level key")
    sections = _sections(data, warnings)
    repos = _repos(data.get("repos"), base, default_repo, warnings)
    for w in warnings:
        logger.warning("%s: %s", source or CONFIG_FILENAME, w)
    return RepoConfig(
        repos=repos,
        exclude=_section_strs(sections, "exclude", "patterns"),
        include=_section_strs(sections, "include", "patterns"),
        languages_enabled=_section_strs(sections, "languages", "enabled"),
        languages_disabled=_section_strs(sections, "languages", "disabled"),
        sections=MappingProxyType(sections),
        source=source,
        warnings=tuple(warnings),
    )


def _default_name(path: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]", "-", path.resolve().name).lstrip("._-")
    return name or "repo"


def find_config(start: Path) -> Path | None:
    """``.code-intel.toml`` in *start*, if present. One that is a link out of the repository is not read; ``--config``
    names a file anywhere."""
    candidate = start / CONFIG_FILENAME
    return candidate if candidate.is_file() and not leads_out(start, [CONFIG_FILENAME]) else None


def load_repo_config(
    start: Path,
    explicit: Path | None = None,
    *,
    exclude: Sequence[str] = (),
    repos: Sequence[tuple[str | None, Path]] = (),
) -> RepoConfig:
    """Load the config for a build started at *start* (the ``--repo`` path).

    *explicit* is a ``--config`` path (must exist). CLI *exclude* patterns are appended to the file's, and CLI
    *repos* (``[NAME=]PATH`` pairs) replace the file's repo list.
    """
    path = explicit if explicit is not None else find_config(start)
    if explicit is not None and not explicit.is_file():
        raise ConfigError(f"config file not found: {explicit}")
    if path is None:
        cfg = parse_config({}, start.resolve(), start)
    else:
        cfg = parse_config(_read_toml(path), path.parent.resolve(), start, source=path)
    if repos:
        cfg = replace(cfg, repos=_cli_repos(repos))
    if exclude:
        cfg = replace(cfg, exclude=cfg.exclude + tuple(exclude))
    return cfg


def _read_toml(path: Path) -> dict[str, Any]:
    """The parsed file, read as UTF-8 as TOML requires; bytes that are not UTF-8, or a syntax error, become a
    ConfigError that names the file."""
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _cli_repos(repos: Sequence[tuple[str | None, Path]]) -> tuple[RepoSpec, ...]:
    """The ``repos`` argument's (name or None, path) pairs as specs; a relative path resolves against the working
    directory, and a missing name comes from the path, as in ``[[repos]]``."""
    return tuple(_repo_spec({"path": str(path), "name": name}, Path.cwd(), i, []) for i, (name, path) in enumerate(repos))


def legacy_frontend_config(repo: Path, frontend: Path) -> RepoConfig:
    """The two-repo layout of ``build --repo BE --frontend FE``: repo names ``be``/``fe``, FE mounted at ``frontend/``.

    Keeps legacy graphs byte-identical: backend ids unprefixed, frontend ids under ``frontend/``.
    """
    return RepoConfig(
        repos=(
            RepoSpec(name="be", path=repo.resolve(), mount="", languages=("python",)),
            RepoSpec(name="fe", path=frontend.resolve(), mount="frontend/", languages=("typescript",)),
        ),
        legacy=True,
    )
