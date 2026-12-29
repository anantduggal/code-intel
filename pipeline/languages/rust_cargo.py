"""The Cargo inputs used by Rust crate discovery and method lookup, and what an update must compare before reusing their work."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from contextvars import ContextVar
from functools import cached_property
from pathlib import Path
from typing import NamedTuple

from pipeline import repo_files
from pipeline.cargo_home import cargo_home
from pipeline.file_state import FOLDER, MISSING, MIXED, UNREAD, as_read
from pipeline.what_was_read import Entry, Reads

DEP_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")

#: The text of each Cargo.lock that is no part of the code which is read, but was lent to it: a review takes one that git ignores from the user's folder,
#: and it can be of another branch. It counts where it has all that is asked for (`OwnMethods`); any other is taken at its word. None for a build, which reads
#: the folder; a review reads no lock there that is neither lent nor a file of the side: cargo can have written it a moment ago.
LENT_LOCKS: ContextVar[Mapping[Path, str] | None] = ContextVar("lent_locks", default=None)
#: What the code that a lock was lent to has of git's and is no file of its own: a submodule, or a link, whose packages nobody sees here.
LINKS: ContextVar[Collection[Path]] = ContextVar("links", default=())


def _project(text: str) -> tuple[dict, str | None]:
    """The manifest both discovery and dependency lookup see. Version selection comes from the lock alone."""
    data = tomllib.loads(text)
    project = {k: v for k, v in data.items() if k in ("lib", "bin", "example", "test", "bench", "features")}
    if isinstance(package := data.get("package"), dict):
        project["package"] = {k: v for k, v in package.items() if k in ("name", "build")}

    def requests(table: dict) -> dict:
        result = {}
        for section in DEP_TABLES:
            if not isinstance(entries := table.get(section), dict):
                continue
            result[section] = {
                name: {k: v for k, v in spec.items() if k in ("workspace", "package", "features", "default-features")}
                if isinstance(spec, dict)
                else {}
                for name, spec in entries.items()
            }
        return result

    project.update(requests(data))
    if isinstance(targets := data.get("target"), dict):
        project["target"] = {key: requests(value) for key, value in targets.items() if isinstance(value, dict)}
    if "workspace" in data:
        workspace = data["workspace"]
        project["workspace"] = requests(workspace) if isinstance(workspace, dict) else workspace
    return project, _pin_text(text)


def _pin_text(text: str) -> str | None:
    pin = re.search(r'^\s*rust-version\s*=\s*"([^"]*)"', text, re.MULTILINE)
    return pin[1] if pin else None


def _locked(text: str) -> tuple[dict[str, list[tuple[str, str]]], dict[tuple[str, str], list[str]]]:
    """An in-repository package is looked up by name alone, with the empty string for its version."""
    packages: dict[str, list[tuple[str, str]]] = defaultdict(list)
    gets: dict[tuple[str, str], list[str]] = {}
    written = tomllib.loads(text).get("package")
    for package in written if isinstance(written, list) else []:
        if not isinstance(package, dict) or not isinstance(package.get("dependencies", []), list):
            raise ValueError("invalid package in Cargo.lock")
        name, version = str(package.get("name")), str(package.get("version"))
        if package.get("source"):
            packages[name].append((version, str(package["source"])))
        gets[name, version if package.get("source") else ""] = [str(line) for line in package.get("dependencies", ())]

    return dict(packages), gets


def is_manifest(path: str) -> bool:
    return path.rpartition("/")[2] == "Cargo.toml" and path.partition("/")[0] not in ("target", "vendor")


def same_cargo(root: Path, notes: repo_files.RepoReads, paths: Iterable[str]) -> bool:
    """Only verified edits whose complete Rust input is the same. A review has no file states to check against."""
    current = repo_files.noted().at_start
    if current is None:
        return False
    home = cargo_home(os.environ)
    for name in paths:
        path = root / name
        if path.name not in ("Cargo.toml", "Cargo.lock") or not path.is_relative_to(root) or ".." in path.parts or path.is_symlink():
            return False
        state = as_read(current.get(name))
        if state is None or state in (FOLDER, MISSING, MIXED, UNREAD):
            return False
        try:
            if path.resolve(strict=True) != path:
                return False
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != state.sha256:
                return False
            if path.name == "Cargo.lock":
                if not repo_files.same_for_update(
                    notes,
                    "rust",
                    name,
                    _locked,
                    home,
                    data,
                    lambda answer, path=path, name=name: Lock(path.parent, *answer).matches(name, notes),
                ):
                    return False
            elif not repo_files.same_for_update(notes, "rust", name, _project, home, data):
                return False
        except (OSError, ValueError, RuntimeError):
            return False
    return True


class Cargo:
    """One build's Rust inputs. Discovery, pin and method lookups share the very answers checked on an update."""

    def __init__(self, root: Path, log: Callable[[str], None]) -> None:
        self.root, self.log = root, log
        self.home = cargo_home(os.environ)
        self._manifests: dict[Path, tuple[dict, str | None]] = {}
        self._locks: dict[Path, Lock] = {}
        self._choices: dict[tuple[Path, tuple[str, str], str], tuple[Choice, str]] = {}
        self._complete = True

    def choice(self, lock: Lock, asking: tuple[str, str], package: str, reads: Reads) -> Choice:
        key = lock.place, asking, package
        if key not in self._choices:
            answer = lock.choice(asking, package)
            path = (lock.place / "Cargo.lock").relative_to(self.root).as_posix()
            self._choices[key] = answer, json.dumps([path, *asking, package, answer.digest()])
        choice, question = self._choices[key]
        reads.now.add((repo_files.LOCK_READ, question))
        return choice

    def take_queries(self, asked: dict[str, set[Entry]]) -> dict[str, list[str]] | None:
        """Move the checks into the manifest. Never infer that an unattributed request had no users."""
        queries = {(repo_files.LOCK_READ, row) for _, row in self._choices.values()}
        locks: dict[str, list[str]] = {}
        if queries:
            unaccounted = queries.copy()
            for caller, seen in asked.items():
                if found := seen & queries:
                    locks[caller] = sorted(row for _, row in found)
                    seen -= found
                    unaccounted -= found
            if unaccounted:
                return None
        return locks if self._complete else None

    def manifest(self, place: Path) -> tuple[dict, str | None]:
        if place not in self._manifests:
            path = place / "Cargo.toml"
            file = repo_files.settings(self.root, path, most=None)
            if file is None:
                self._manifests[place] = {}, None
                return self._manifests[place]
            try:
                self._manifests[place] = file.ask_for_update(_project, self.home)
            except tomllib.TOMLDecodeError as exc:
                self._manifests[place] = {}, file.ask_for_update(_pin_text, self.home)
                self.log(f"Skipping unreadable manifest {path.relative_to(self.root)}: {exc}")
        return self._manifests[place]

    @cached_property
    def _locks_in_git(self) -> frozenset[Path]:
        return frozenset(repo_files.named(self.root, "Cargo.lock"))

    def lock(self, place: Path) -> Lock:
        """As it is written. Whether one that was lent counts is for who asks it (`OwnMethods`)."""
        if place not in self._locks:
            path, lent = place / "Cargo.lock", LENT_LOCKS.get()
            try:
                if lent is None or (path not in lent and path in self._locks_in_git):
                    file = repo_files.settings(self.root, path, most=None)
                    self._locks[place] = Lock(place, *file.ask_for_update(_locked, self.home)) if file else Lock(place, {}, {})
                else:
                    self._locks[place] = Lock(place, *_locked(lent.get(path, "")))
            except ValueError:
                self._complete = False
                self._locks[place] = Lock(place, {}, {})
        return self._locks[place]


class Choice(NamedTuple):
    """One resolution, including other possible sources and the dependencies used to infer features."""

    available: bool
    selected: tuple[str, str] | None
    candidates: list[tuple[str, str]]
    local: list[tuple[str, str] | None]
    dependencies: list[str]

    def digest(self) -> str:
        return hashlib.sha256(repr(self).encode()).hexdigest()


class Lock(NamedTuple):
    """A workspace and the contents of its Cargo.lock."""

    place: Path
    packages: dict[str, list[tuple[str, str]]]
    gets: dict[tuple[str, str], list[str]]

    def matches(self, name: str, notes: repo_files.RepoReads) -> bool:
        if notes.rust_locks is None:
            return False
        for row in {row for rows in notes.rust_locks.values() for row in rows}:
            path, caller, version, package, before = json.loads(row)
            if path == name and self.choice((caller, version), package).digest() != before:
                return False
        return True

    def choice(self, asking: tuple[str, str], package: str) -> Choice:
        selected = self.version_for(asking, package)
        dependencies = self.gets.get((package, selected[0]), []) if selected else []
        return Choice(
            bool(self.packages), selected, self.packages.get(package, []), sorted(self.versions_here(package), key=repr), dependencies
        )

    def given(self, asking: tuple[str, str], package: str) -> list[tuple[str, str]]:
        """The versions of a dependency, and their sources, that a package gets here; where it gets none yet all that somebody gets: cargo keeps to those that
        a lock has."""
        lines = [line.split(" ") for line in self.gets.get(asking, ())]
        # `rand`, `rand 0.8.5`, `rand 0.8.5 (registry+https://..)`: as much as tells them apart
        gets = [tuple(word.strip("()") for word in more) for name, *more in lines if name == package]
        return [one for one in self.packages.get(package, ()) if not gets or any(one[: len(more)] == more for more in gets)]

    def versions_here(self, package: str) -> set[tuple[str, str] | None]:
        """Those that the packages of the repository get of a dependency."""
        asking = [each for each, lines in self.gets.items() if not each[1] and any(line.split(" ")[0] == package for line in lines)]
        return {self.version_for(each, package) for each in asking}

    def version_for(self, asking: tuple[str, str], package: str) -> tuple[str, str] | None:
        """The version and the source of a dependency; None where the lock names several for the one that asks."""
        versions = self.packages.get(package, [])
        lines = [line.split(" ") for line in self.gets.get(asking, ()) if line.split(" ")[0] == package]
        if len(lines) == 1:  # `rand`, `rand 0.8.5`, `rand 0.8.5 (registry+https://..)`: as much as tells them apart
            _name, *more = lines[0]
            versions = [one for one in versions if one[: len(more)] == tuple(word.strip("()") for word in more)]
        return versions[0] if len(versions) == 1 else None
