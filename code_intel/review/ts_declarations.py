"""Resolve type declarations outside the program graph without executing package code."""

from __future__ import annotations

import json
import posixpath
import re
from pathlib import PurePosixPath

from code_intel.review.sources import Snapshot, SnapshotFiles
from pipeline.scan import read_file
from pipeline.ts_framework_paths import _locked
from pipeline.ts_modules import _PACKAGE, ModuleResolver, _allows, _export, _join, _parents


class Declarations:
    """One snapshot owns the resolutions, including its own tsconfig, locks and package names."""

    def __init__(self, side: Snapshot) -> None:
        self.side = side
        self.files = SnapshotFiles(side)
        self.sources: dict[str, bytes] = {}
        self.packages: dict[str, tuple[str, str]] = {}

    def _read(self, path: str) -> bytes | None:
        if path.startswith("/") or ".." in PurePosixPath(path).parts or "\\" in path:
            return None
        if path in self.files.files:
            return self.side.source(path)
        for root in self.packages:
            if path.startswith(root + "/") and "node_modules" not in PurePosixPath(path[len(root) + 1 :]).parts:
                return read_file(self.side.repo or self.side.home, path)
        return None

    def _file(self, path: str) -> str | None:
        stem, ext = posixpath.splitext(path)
        if path.endswith((".d.ts", ".d.mts", ".d.cts")):
            names = [path]
        elif ext in (".js", ".mjs", ".cjs"):
            names = [stem + {".js": ".d.ts", ".mjs": ".d.mts", ".cjs": ".d.cts"}[ext]]
        else:
            names = [path + ".d.ts", path + "/index.d.ts"]
        for name in names:
            if name in self.sources:
                return name
            if source := self._read(name):
                self.sources[name] = source
                return name
        return None

    def resolve(self, resolver: ModuleResolver, path: str, spec: str) -> str | None:
        if spec.startswith("."):
            relative = _join(posixpath.dirname(path), spec)
            return self._file(relative) if relative else None
        for candidate in resolver.places(spec, path):
            if hit := self._file(candidate):
                return hit
        match = _PACKAGE.match(spec)
        if not match:
            return None
        package = match[0]
        subpath = spec[match.end() :].lstrip("/")
        for folder in _parents(path):
            root = posixpath.join(folder, "node_modules", package)
            manifest = root + "/package.json"
            raw = self.side.source(manifest) if manifest in self.files.files else read_file(self.side.repo or self.side.home, manifest)
            if raw is None:
                if hit := self._file(posixpath.join(root, subpath or "index")):
                    return hit
                continue
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                return None
            if not isinstance(data, dict) or data.get("name", package) != package:
                return None
            version = data.get("version")
            home, project = resolver._scope(posixpath.dirname(path))
            for group in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                deps = (project or {}).get(group)
                if isinstance(deps, dict) and isinstance(wanted := deps.get(package), str):
                    if not _allows(wanted, version):
                        return None
                    break
            else:
                wanted = ""
            for directory in _parents(posixpath.join(home, "package.json")):
                locked = _locked(self.files, directory, home, package, wanted)
                if locked is not None:
                    if locked != version:
                        return None
                    break
            else:
                locked = None
            # A range can describe different installations on the two sides. Only a pin
            # identifies an untracked declaration, including its relative re-exports.
            if isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.+-]+)?", version) and version == (locked or wanted):
                self.packages[root] = package, version
            if "exports" in data:
                entries = _export(data["exports"], "./" + subpath if subpath else ".", frozenset({"types", "import", "default"}))
            elif subpath:
                entries = [subpath]
            else:
                entries = [data.get("types") or data.get("typings") or data.get("main") or "index"]
            for entry in entries:
                if isinstance(entry, str) and (target := _join(root, entry)) and target.startswith(root + "/"):
                    if hit := self._file(target):
                        return hit
            return None
        return None
