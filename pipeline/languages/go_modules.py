"""Where Go itself has the source of the modules that a project's go.mod names, so that their types can be read.

Nothing is fetched and `go` is not started. A module is looked for as `go build` does (go.dev/ref/mod): in the project's own
`vendor` folder where there is one ("Vendoring"), else in the download folder ("Module cache"), in the version that go.mod
names after its `replace` lines. Only `.go` files in the folder of that one module are read, and no link out of it is followed.
A `replace` with a folder counts where the folder is in the project: its packages are the project's own.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath

from pipeline import repo_files

_TOKEN = re.compile(r"""//.*|"(?:\\.|[^"\\])*"|`[^`]*`|[()]|=>|[^\s()"`]+""")  # go.dev/ref/mod, "Lexical elements"
_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-([\w.-]+))?(?:\+[\w.-]+)?")


@dataclass
class ModFile:
    """What a go.mod or a go.work says about other modules."""

    requires: dict[str, str] = field(default_factory=dict)  # module path -> version
    replaces: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)  # (path, version or "") -> what stands for it
    uses: list[str] = field(default_factory=list)  # the folders of the modules that a go.work joins


def read_mod_file(written: str) -> ModFile:
    said, verb = ModFile(), ""
    for line in written.splitlines():
        words = [w.strip('"`') for w in _TOKEN.findall(line) if not w.startswith("//")]
        if words[-1:] == ["("]:
            verb = words[0]
        elif words == [")"]:
            verb = ""
        elif words:
            told, rest = (verb, words) if verb else (words[0], words[1:])
            if told == "require" and len(rest) == 2:
                said.requires[rest[0]] = _later(rest[1], said.requires.get(rest[0], ""))
            elif told == "replace" and "=>" in rest:
                at = rest.index("=>")
                old, new = [*rest[:at], ""], [*rest[at + 1 :], ""]
                said.replaces[old[0], old[1]] = new[0], new[1]
            elif told == "use" and len(rest) == 1:
                said.uses.append(rest[0])
    return said


_MODULE = re.compile(r"""^\s*module\s+["`]?([^\s"`]+)""", re.M)
_GO_LINE = re.compile(r"^go\s+1\.(\d+)", re.M)


def module_path(written: str) -> str:
    """The path that a go.mod gives its module; "" for none."""
    said = _MODULE.search(written)
    return said[1] if said is not None else ""


def oldest_go(written: str) -> int:
    """The N of the oldest Go 1.N that a module allows; 0 when its go.mod does not say."""
    said = _GO_LINE.search(written)
    return int(said[1]) if said is not None else 0


def is_unlisted(rel_dir: str) -> bool:
    """Whether ``./...`` leaves a directory's package out (it can still be imported)."""
    return any(part == "testdata" or part.startswith((".", "_")) for part in PurePosixPath(rel_dir).parts)


def _later(a: str, b: str) -> str:
    """The later of two versions: of all that are asked for, Go takes that one ("Minimal version selection")."""
    return max(a, b, key=version_order)


def version_order(version: str) -> tuple:
    """Versions in the order of semver.org, 11. One before a release comes before it."""
    m = _VERSION.fullmatch(version)
    if m is None:
        return ()
    before = [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in m[4].split(".")] if m[4] else []
    return (*map(int, m.group(1, 2, 3)), not before, before)


class OtherModules:
    """The packages of the modules that the go.mod files of a project name."""

    def __init__(self, root: Path | None, mod_files: Mapping[str, str]) -> None:
        """``root``: where the `vendor` folders are; None for what is not checked out. ``mod_files``: repository-relative
        directory -> the text of its go.mod or go.work."""
        self._versions: dict[str, tuple[str, str]] = {}  # module path -> the module to read for it, and its version
        self._vendored: dict[str, Path] = {}  # package -> its `vendor` folder, as modules.txt lists them
        self._files: dict[str, list[Path]] = {}
        self._own = set(filter(None, map(module_path, mod_files.values())))
        for where in mod_files if root is not None else ():
            if root is not None and repo_files.is_file(root, (vendor := root / where / "vendor") / "modules.txt"):
                listed = repo_files.read_text(root, vendor / "modules.txt", errors="replace").splitlines()
                self._vendored |= {line.strip(): vendor for line in listed if line.strip() and not line.startswith("#")}
        for said in map(read_mod_file, mod_files.values()):
            for path, version in said.requires.items():
                path_read, version_read = said.replaces.get((path, version)) or said.replaces.get((path, "")) or (path, version)
                known = self._versions.get(path)
                if known is None or _later(version_read, known[1]) != known[1]:
                    self._versions[path] = path_read, version_read

    @cached_property
    def _downloads(self) -> Path | None:
        return download_folder(os.environ)

    def names(self, package: str) -> bool:
        """Whether a go.mod or a `vendor` folder says that the package is of another module, on this machine or not."""
        parts = package.split("/")
        for module in ("/".join(parts[:n]) for n in range(len(parts), 0, -1)):  # the one with the longest path holds it
            if module in self._own or module in self._versions:
                return module not in self._own and self._versions[module][1] != ""  # without a version: replaced by a folder
        return package in self._vendored

    def files(self, package: str) -> list[Path]:
        """The `.go` files of a package, without its tests; none where Go has it nowhere on this machine."""
        if package not in self._files:
            self._files[package] = self._look_for(package)
        return self._files[package]

    def said_of(self, package: str) -> Iterator[bytes]:
        """What tells the files of a package from others under the same import path: a download never changes, and its folder has the module's
        version in its name, however deep in it the package is; of a `vendor` folder it is the text."""
        for file in self.files(package):
            if self._downloads is not None and file.is_relative_to(self._downloads):
                yield f"{file.relative_to(self._downloads).as_posix()} {file.stat().st_size}\n".encode()
            else:
                yield f"{file.name}\n".encode() + file.read_bytes()

    def text(self, package: str) -> bytes:
        return b"\n".join(file.read_bytes() for file in self.files(package))

    def _look_for(self, package: str) -> list[Path]:
        if not _is_path(package):
            return []
        if (vendor := self._vendored.get(package)) is not None and repo_files.look_in(vendor / package, fixed=False):
            return _go_files(vendor / package, vendor)
        parts = package.split("/")
        for n in range(len(parts), 0, -1):  # the module with the longest path that holds the package
            path, version = self._versions.get("/".join(parts[:n]), ("", ""))
            if version and _is_path(path) and _VERSION.fullmatch(version) and self._downloads is not None:
                module = self._downloads / f"{_escaped(path)}@{_escaped(version)}"
                if repo_files.look_in(module, fixed=True) and module.resolve().is_relative_to(self._downloads.resolve()):
                    if found := _go_files(module.joinpath(*parts[n:]), module):
                        return found
        return []


def _is_path(path: str) -> bool:
    """Whether this can be an import path from another module, and leads nowhere else on the disk."""
    return bool(path) and not path.startswith("/") and "\\" not in path and not {"", ".", ".."} & set(path.split("/"))


def _go_files(folder: Path, module: Path) -> list[Path]:
    try:
        inside = module.resolve()
        here = folder.resolve().is_relative_to(inside)
        with os.scandir(folder) as entries:  # which says what each is without another question to the disk
            named = [e for e in entries if e.name.endswith(".go") and not e.name.endswith("_test.go") and e.name[0] not in "._"]
        found = (Path(e.path) for e in named if (here and e.is_file() if not e.is_symlink() else _is_file_inside(Path(e.path), inside)))
        return sorted(f for f in found if os.access(f, os.R_OK))
    except OSError:
        return []


def _is_file_inside(link: Path, inside: Path) -> bool:
    return link.is_file() and link.resolve().is_relative_to(inside)


def _escaped(path: str) -> str:
    """As the download folder spells it: `!` and the small letter for a capital one (`module.EscapePath`)."""
    return re.sub(r"[A-Z]", lambda m: f"!{m[0].lower()}", path)


def download_folder(environ: Mapping[str, str]) -> Path | None:
    """GOMODCACHE, else `pkg/mod` in the first folder of GOPATH, else in `~/go` (`go help environment`); each from the
    environment or as `go env -w` wrote it."""
    written = _env_file(environ)
    if cache := environ.get("GOMODCACHE") or written.get("GOMODCACHE"):
        return Path(cache) if Path(cache).is_absolute() else None
    gopath = (environ.get("GOPATH") or written.get("GOPATH") or "").split(os.pathsep)[0]
    if gopath:
        return Path(gopath, "pkg/mod") if Path(gopath).is_absolute() else None
    try:
        return Path.home() / "go/pkg/mod"
    except RuntimeError:  # nobody's home
        return None


def _env_file(environ: Mapping[str, str]) -> dict[str, str]:
    """What `go env -w` wrote: the file GOENV names, else `go/env` in the user's configuration folder (os.UserConfigDir)."""
    named = environ.get("GOENV", "")
    if named == "off":
        return {}
    home = environ.get("HOME", "")
    if sys.platform == "darwin":
        config = home and f"{home}/Library/Application Support"
    else:
        config = environ.get("XDG_CONFIG_HOME") or (home and f"{home}/.config")
    where = named or (config and f"{config}/go/env")
    try:
        lines = Path(where).read_text().splitlines() if where and PurePosixPath(Path(where).as_posix()).name else []
    except (OSError, UnicodeDecodeError):
        return {}
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
