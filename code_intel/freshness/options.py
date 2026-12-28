"""What a graph was built with, kept beside it: whoever updates it later has to build the same graph."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from code_intel.freshness.revisions import DATABASE, STATE_DIR, folder_of, graph_dir, state_dir_of
from code_intel.repo_config import find_config
from pipeline.fingerprint import BuildManifest

_FILE = "build_options.json"


@dataclass(frozen=True)
class BuildOptions:
    """The options of ``code-intel build`` that decide what is in the graph. Paths are absolute: the next build may start in
    another folder. ``--repo`` is in the manifest, and ``--db`` is where this lies. ``--enrich`` is left out on purpose: it
    asks services outside of this machine, which nobody but the user starts."""

    frontend: str = ""
    exclude: tuple[str, ...] = ()
    exclude_file: str = ""
    config: str = ""
    no_language: tuple[str, ...] = ()
    #: The project, where the graph does not lie in the project's own ``.code-intel/``; "" where it does, since that project can
    #: be moved, copied or linked, and its graph with it.
    repo: str = ""

    @classmethod
    def given(
        cls,
        frontend: str,
        exclude: Sequence[str],
        exclude_file: Path | None,
        config: Path | None,
        no_language: Sequence[str],
        repo: Path,
        state_dir: Path,
    ) -> BuildOptions:
        paths = (str(Path(path).resolve()) if path else "" for path in (frontend, exclude_file, config))
        frontend, patterns, configuration = paths
        folder = folder_of(state_dir.absolute())
        beside = folder.name == STATE_DIR and folder.parent.resolve() == repo.resolve()
        return cls(frontend, tuple(exclude), patterns, configuration, tuple(no_language), "" if beside else str(repo.resolve()))

    @classmethod
    def of(cls, graph: Path) -> BuildOptions:
        """Those of the graph in folder ``graph``. For one from before they were kept: what its manifest says of them. It does not
        say which patterns came from the project's configuration, which may have changed since, so where there is one that
        decides alone."""
        try:
            kept = json.loads((graph / _FILE).read_text())
            options = cls(
                kept["frontend"], tuple(kept["exclude"]), kept["exclude_file"], kept["config"], tuple(kept["no_language"]), kept["repo"]
            )
            if options.repo or not (options.frontend or options.exclude_file or options.config):
                return options
            own = _own_project(state_dir_of(graph.absolute() / DATABASE))
            manifest = BuildManifest.load(graph)
            if own and manifest and manifest.repo_root and str(own) != manifest.repo_root:
                return options._moved(Path(manifest.repo_root), own)
            return options
        except (OSError, ValueError, KeyError, TypeError):
            manifest = BuildManifest.load(graph)
        if manifest is None:
            return cls()
        own = _own_project(state_dir_of(graph.absolute() / DATABASE))
        repo = "" if own is not None else manifest.repo_root or ""
        project = own or Path(repo)
        if find_config(project) is not None:
            return cls(manifest.frontend_root or "", repo=repo)
        patterns = (pattern for pattern in manifest.excluded.get("be", {}) if pattern != "<not included>")
        return cls(manifest.frontend_root or "", tuple(patterns), no_language=tuple(manifest.languages_off or ()), repo=repo)

    def _moved(self, old: Path, new: Path) -> BuildOptions:
        """Only paths inside the copied tree move with it. An external frontend stays external."""

        def here(path: str) -> str:
            return str(new / Path(path).relative_to(old)) if path and Path(path).is_relative_to(old) else path

        return BuildOptions(here(self.frontend), self.exclude, here(self.exclude_file), here(self.config), self.no_language)

    def save(self, graph: Path) -> None:
        (graph / _FILE).write_text(json.dumps(asdict(self)))

    def arguments(self) -> list[str]:
        """These, as arguments of ``code-intel build``."""
        arguments = [part for pattern in self.exclude for part in ("--exclude", pattern)]
        arguments += [part for language in self.no_language for part in ("--no-language", language)]
        for option, path in (("--frontend", self.frontend), ("--exclude-file", self.exclude_file), ("--config", self.config)):
            arguments += [option, path] if path else []
        return arguments


def _own_project(state_dir: Path) -> Path | None:
    """The project in whose ``.code-intel/`` the graph lies."""
    folder = folder_of(state_dir)
    project = folder.parent
    return project if folder.name == STATE_DIR and ((project / ".git").exists() or find_config(project) is not None) else None


def project_of(db: str | Path, given: str | Path | None = None) -> Path | None:
    """The project on this machine that the graph at ``db`` is of, or would be of. When it is not here, the one where the user
    says that it is (``given``), and None without one."""
    db = Path(db).absolute()
    options = BuildOptions.of(graph_dir(db))
    project = Path(options.repo) if options.repo else _own_project(state_dir_of(db))
    if project is not None and project.is_dir():
        return project
    return Path(given).absolute() if given is not None and Path(given).is_dir() else None
