"""What a Go module has promised to those outside: read from its go.mod, its folders and the release tags in the repository.

A module is released by a tag (go.dev/ref/mod, "Mapping versions to commits"), and "a version is considered unstable if its major
version is 0 or it has a pre-release suffix. Unstable versions are not subject to compatibility requirements" ("Versions"). Nobody
outside can import a package `main` or one below an `internal` folder, nor fetch a module whose path begins with no domain
(`module shop`), and nobody was promised what no release has.

The releases of a program are for those who run it. Its packages can be imported, too, but nobody was told so: a module that has a `main` and
nowhere offers itself as a library promises only the packages that it shows by their import path.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable
from functools import cached_property
from pathlib import Path, PurePosixPath

from code_intel.review.snapshot import WORKTREE, git, read_blob, resolve_ref
from code_intel.review.word_search import lines_matching
from pipeline.languages.go_build import build_condition, build_rank, head_of
from pipeline.languages.go_modules import is_unlisted, module_path, version_order
from pipeline.languages.go_surface import Place, Surface

_GIT_ERRORS = (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError, IndexError)
_MAJOR = re.compile(r"(?:/|^gopkg\.in/.*\.)v(\d+)$")  # `example.com/shop/v2`, `gopkg.in/yaml.v3`
_FETCHED = re.compile(r"(?!-)[a-z\d-]*\.[a-z\d.-]*(?:/|$)")  # "it must contain at least one dot" ("Module paths and versions")
_RELEASE = re.compile(r"v(\d+)\.\d+\.\d+")  # neither a pre-release nor anything after a `+`
_SAMPLES = ("example", "examples", "_example", "_examples", "tutorials")
_LISTS = (
    ":(exclude)go.mod",
    ":(exclude)*/go.mod",
    ":(exclude)*go.sum",
    ":(exclude)*go.work",
    ":(exclude)*go.work.sum",
)  # what a module takes


def _first_path(module: str) -> str:
    """The path of a module without its version: `example.com/shop` of `example.com/shop/v2`, and of `gopkg.in/yaml.v3` the `gopkg.in/yaml`."""
    return re.sub(r"[/.]v\d+$", "", module) if _MAJOR.search(module) else module


def _as_written(module: str) -> str:
    """What finds the path of a module in a text, in any of its versions."""
    return rf"{re.escape(_first_path(module))}(?:[/.]v\d+)?"


def in_words(names: Iterable[str]) -> str:
    *first, last = dict.fromkeys(names)
    return f"{', '.join(first)} and {last}" if first else last


def embeds(what: str, elsewhere: Iterable[str]) -> str:
    """Why the source on this machine does not tell all that a type has, and what brings the answer."""
    return f"{what} embeds {in_words(f'`{name}`' for name in elsewhere)}, and `go mod download` brings the source of that"


def unread(place: Place) -> str:
    return f"`{place.path}` has a syntax error"


class GoReleases:
    """The Go modules of a repository at a commit, as far as others can depend on them. What git says is asked once for each module and folder."""

    def __init__(self, repo: Path, commit: str, change: str | None = None, after: Callable[[str], str] | None = None) -> None:
        """``change``: the commit of a change to it, WORKTREE for one that is not committed; ``after``: the text of a file as the
        change leaves it, "" for none."""
        self.repo, self.commit, self.change, self._after = repo, commit, change or commit, after
        self._modules: dict[str, tuple[str, str]] = {}
        self._releases: dict[tuple[str, str], list[str]] = {}
        self._importable: dict[str, bool] = {}
        self._shown: dict[tuple[str, str], frozenset[str] | None] = {}  # module -> see _shown_by
        self._heads: dict[str, int] = {}  # see _lines_before_the_package
        self._surfaces: dict[str, Surface] = {}
        self._unreadable = False
        self._why = ""  # why the source of a release does not answer the last question
        self.having: dict[tuple[str, str], str] = {}  # folder and name -> the release that promised it

    def promised(self, file_path: str, name: str) -> bool | None:
        """Whether a release from v1 on promised others that ``name``, which the file exports, stays: a name of its package,
        `Order.Total` for a field or method of a type, "" for the package itself. None where this clone cannot tell, see
        :attr:`unknown`."""
        folder = str(PurePosixPath(file_path).parent)
        module, above = self._module_of(folder)
        if not self._can_be_imported(file_path) or not _FETCHED.match(module):
            return False
        if self._after is not None and module_path(self._after(f"{above}go.mod")) not in ("", module):
            return False  # the next major version, say: others have the old path and its releases until they choose the new one
        releases = self.releases_of(folder)
        if self._unreadable:
            return None
        if not releases:
            return None if self._cut_off or not self._has_tags else False
        if not self._is_offered(folder):
            return False
        self._why, inside = "", "" if folder == "." else folder
        for release in releases:
            if self._had(release, inside, name):
                self.having[inside, name] = release
                return True
        return None if self._why or self._unreadable or self._cut_off else False  # one that is cut off may lack a later release

    def builds(self, file_path: str, name: str) -> tuple[str, ...]:
        """The build_condition of each declaration of a promised name in its release; that of every build where a type has it from
        another one."""
        folder = file_path.rpartition("/")[0]
        return tuple(self._surface_of(self.having[folder, name]).package(folder).builds.get(name, ("",)))

    def released(self, file_path: str, name: str) -> Surface:
        """The packages as they stand in the release that promised a name."""
        return self._surface_of(self.having[file_path.rpartition("/")[0], name])

    def releases_of(self, folder: str) -> list[str]:
        """The tags of the stable releases that count, of the module that the folder belongs to: the highest before the change, and
        those inside it, as in a review of all since a release: they may be without the name already, or have promised it."""
        module, above = at = self._module_of(folder)
        if at not in self._releases and not self._unreadable:
            tags = _stable(self._tags, module, above)
            try:
                named = _blobs(self.repo, [f"refs/tags/{tag}:{above}go.mod" for tag in tags])
                # one without a go.mod is of the module if it is in its history: go.mod came later there
                mine = [
                    tag
                    for tag, said in zip(tags, named, strict=True)
                    if (self._tags[tag] if said is None else module_path(said.decode(errors="replace")) == module)
                ]
                self._releases[at] = [*[tag for tag in mine if tag not in self._inside][:1], *(tag for tag in mine if tag in self._inside)]
            except _GIT_ERRORS:
                self._unreadable = True
        return self._releases.get(at, [])

    def _module_of(self, folder: str) -> tuple[str, str]:
        """The path of the module that the folder belongs to, and what the folder of its go.mod puts before a file; "" for none."""
        if folder not in self._modules:
            above = "" if folder == "." else f"{folder}/"
            if said := module_path(self._at(f"{above}go.mod")):
                self._modules[folder] = said, above
            else:
                self._modules[folder] = self._module_of(str(PurePosixPath(folder).parent)) if folder != "." else ("", "")
        return self._modules[folder]

    @cached_property
    def _tags(self) -> dict[str, bool]:
        """The tags that are no later than the change, each with whether the history of the commit or the change has it: many projects
        tag on a branch for each version only."""
        form, until, after = "--format=%(refname:strip=2) %(*committerdate:unix) %(committerdate:unix)", float("inf"), []
        if self.change != WORKTREE:  # which comes after everything
            until, after = (
                float(str(git(self.repo, "rev-list", "-1", "--timestamp", self.change)).split()[0]),
                [f"--no-contains={self.change}"],
            )
        dated = (line.split() for line in str(git(self.repo, "for-each-ref", form, *after, "refs/tags")).splitlines())
        found = dict.fromkeys((said[0] for said in dated if len(said) > 1 and int(said[1]) <= until), False)
        return found | dict.fromkeys([*self._merged(self.commit), *self._inside], True)

    @cached_property
    def _inside(self) -> frozenset[str]:
        """Those that the change contains and the commit does not."""
        return frozenset(self._merged("HEAD" if self.change == WORKTREE else self.change)) - {*self._merged(self.commit)}

    def _merged(self, commit: str) -> list[str]:
        return str(git(self.repo, "tag", "--merged", commit)).split()

    @property
    def unknown(self) -> str:
        """Why this clone cannot tell what was promised, and what brings the answer."""
        if self._unreadable:
            return "git could not read the files of a release"
        if self._why:
            return self._why
        if self._cut_off:
            return "this clone is cut off, and `git fetch --tags --unshallow` brings all its releases"
        return "this clone has no tags, and if the project has releases, `git fetch --tags` brings them"

    @cached_property
    def _cut_off(self) -> bool:
        """Such a clone has the tags that somebody asked for, and may lack others."""
        return str(git(self.repo, "rev-parse", "--is-shallow-repository")).strip() == "true"

    @cached_property
    def _has_tags(self) -> bool:
        return bool(self._tags) or bool(str(git(self.repo, "tag", "--list")).strip())

    def _is_offered(self, folder: str) -> bool:
        """Whether its module tells others to import the package of a folder."""
        module, above = at = self._module_of(folder)
        if at not in self._shown:
            self._shown[at] = self._shown_by(module, above) if self._is_run(module, above) else None
        shown = self._shown[at]
        return shown is None or "/".join(filter(None, (module, f"{folder}/".removeprefix(above).strip("./")))) in shown

    def _is_run(self, module: str, above: str) -> bool:
        """Whether a module has a program for those who fetch it: in its first folder, below `cmd` (go.dev/doc/modules/layout), or in another one that
        a text says how to install. Any other is there for its own work, as is one that only `go run` compiles, and an example."""
        beside = set[str]()
        for path, _line, _text in lines_matching(
            self.repo, self.commit, ("-E", "-e", "^package main([^a-zA-Z0-9_]|$)"), f":(glob){above}**/*.go"
        ):
            at = PurePosixPath(path)
            if {"internal", "vendor", *_SAMPLES} & set(at.parts[:-1]) or at.name.endswith("_test.go") or is_unlisted(str(at.parent)):
                continue
            first, _called, cgo = head_of(self._at(path))
            if self._module_of(str(at.parent)) == (module, above) and build_rank(build_condition(path, first, cgo)):
                folder = path.removeprefix(above).rpartition("/")[0]
                if not folder or "cmd" in folder.split("/"):
                    return True
                beside.add(folder)
        named = [re.compile(rf"\bgo (?:install|run|get)\b.*{_as_written(module)}/{re.escape(folder)}(?![\w/-])") for folder in beside]
        return any(each.search(said) for _path, said in self._texts(module) for each in named) if named else False

    def _texts(self, module: str) -> list[tuple[str, str]]:
        """The lines that name a module and are no code: each with its file, any but one of Go or one that lists what a module takes."""
        found = lines_matching(self.repo, self.commit, ("-F", "-e", _first_path(module)), ".", ":(exclude)*.go", *_LISTS)
        return [(path, said) for path, _line, said in found]

    def _shown_by(self, module: str, above: str) -> frozenset[str] | None:
        """The packages of a module that its texts, the comments of its code and its examples tell others to import; None where it offers itself as a
        whole: by how to fetch it, by its page of documentation, or by the import of its first package. It may do so under the path that it had before
        its second version."""
        own, end = _as_written(module), r"(?![\w-]|/[\w.-]*\w|\.\w)"
        page = rf"(?:pkg\.go\.dev|godoc\.org)/(?:badge/)?{own}"
        offers = re.compile(
            rf"{page}(?:\.svg)?{end}|\bgo get\b.*[\s\"'`]{own}(?:/\.\.\.|{end})|(?:^\W*|\brequire\W+){own}\s+v\d+\.\d", re.MULTILINE
        )
        # `import "a/b"`, or a line of a longer one: `b "a/b"`, in a comment as well
        imports = re.compile(rf'(?:\bimport\b[^"]*|^[\s/*>#|`]*(?:[\w.]+\s+)?)"{own}(/[^"\s]*)?"')
        pages, quoted = re.compile(rf"{page}(/[\w./-]*\w)"), re.compile(rf'"{own}(/[^"\s]*)?"')
        shown = set[str]()
        for _path, said in self._texts(module):
            if offers.search(said):
                return None
            shown.update(imports.findall(said), pages.findall(said))
        examples = {path for path, _line, _text in lines_matching(self.repo, self.commit, ("-e", "^func Example"), "*_test.go")}
        for path, line, said in lines_matching(self.repo, self.commit, ("-F", "-e", _first_path(module)), "*.go"):
            at = PurePosixPath(path)
            if self._module_of(str(at.parent)) == (module, above) and (
                {*_SAMPLES} & set(at.parts) or at.name.startswith("example") or path in examples
            ):
                shown.update(quoted.findall(said))
            elif imports.search(said) and (said.lstrip().startswith(("//", "*")) or line <= self._lines_before_the_package(path)):
                shown.update(imports.findall(said))
        return None if "" in shown else frozenset(f"{module}{package.rstrip('/')}" for package in shown)

    def _lines_before_the_package(self, path: str) -> int:
        if path not in self._heads:
            self._heads[path] = head_of(self._at(path))[0].count("\n")
        return self._heads[path]

    def _can_be_imported(self, file_path: str) -> bool:
        if file_path not in self._importable:
            folder = PurePosixPath(file_path).parent  # what `./...` passes over is not offered to anybody, though it can be imported
            closed = bool({"internal", "vendor"} & set(folder.parts)) or is_unlisted(str(folder) if folder.parts else "")
            self._importable[file_path] = not closed and head_of(self._at(file_path))[1] != "main"
        return self._importable[file_path]

    def _had(self, release: str, folder: str, name: str) -> bool:
        """Whether the package of that folder had the name as it was released, as far as git can read it: a clone that left out old
        files may not reach its origin. Then nothing more is asked."""
        if self._unreadable:
            return False
        try:
            package = self._surface_of(release).package(folder)
            of, _, member = name.rpartition(".")
            if not name or name in package.names:
                return bool(package.names)
            if not of or of.partition(".")[0] not in package.names:
                return self._not_hidden(release, of or name, package.unreadable)
            has = self._surface_of(release).members(package, of)
        except (*_GIT_ERRORS, KeyError):
            self._unreadable = True
            return False
        if member not in has.found and has.elsewhere:
            self._why = embeds(f"`{of}` of {release}", has.elsewhere)
        return member in has.found or self._not_hidden(release, member, has.unreadable)

    def _not_hidden(self, release: str, word: str, unreadable: dict[str, Place]) -> bool:
        """Never true; says so where a name that is not there may stand in what cannot be read."""
        if word in unreadable:
            self._why = f"{unread(unreadable[word])} in {release}"
        return False

    def _surface_of(self, release: str) -> Surface:
        if release not in self._surfaces:
            files = _Released(self.repo, resolve_ref(self.repo, f"refs/tags/{release}"))
            self._surfaces[release] = Surface(None, files.names, files.read)
        return self._surfaces[release]

    def _at(self, path: str) -> str:
        return (read_blob(self.repo, self.commit, path) or b"").decode(errors="replace")


class _Released:
    """The files of a release, those of a folder asked for at once."""

    def __init__(self, repo: Path, sha: str) -> None:
        listed = (entry.partition("\t") for entry in str(git(repo, "ls-tree", "-r", "-z", "--full-tree", sha)).split("\0"))
        self.repo, self._read = repo, dict[str, bytes]()
        self.names = {path: said.split()[2] for said, _, path in listed if said.startswith("100")}  # no link, no submodule

    def read(self, path: str) -> bytes:
        if path not in self._read:
            beside = [each for each in self.names if _group(each) == _group(path)]
            found = zip(beside, _blobs(self.repo, [self.names[each] for each in beside]), strict=True)
            self._read.update((each, said) for each, said in found if said is not None)
        return self._read[path]


def _group(path: str) -> str:
    """What is asked for together: the Go files of a folder, every go.mod."""
    folder, _, name = path.rpartition("/")
    return folder if name.endswith(".go") else f"/{name}"


def _blobs(repo: Path, names: Iterable[str]) -> list[bytes | None]:
    """What git stores under these names, None for one that is not there; asked at once and with the time limit of every question to
    git, as a clone without old files asks its origin for them, which may not answer."""
    said = git(repo, "cat-file", "--batch", binary=True, stdin="".join(f"{name}\n" for name in names))
    assert isinstance(said, bytes)
    out: list[bytes | None] = []
    while said:
        head, _, said = said.partition(b"\n")
        if head.endswith(b" missing"):
            out.append(None)
            continue
        size = int(head.split()[2])
        out.append(said[:size])
        said = said[size + 1 :]
    return out


def _stable(tags: Iterable[str], module: str, folder: str) -> list[str]:
    """The tags of stable releases, the highest first. Such a tag has the folder of the module in front, but not a last folder `v2` that only stands
    for the major version; and a version from 2 on is one of the module only where its path says so."""
    major = _MAJOR.search(module)
    wanted = int(major[1]) if major is not None else None
    prefix = folder[: -len(f"v{wanted}/")] if f"/{folder}".endswith(f"/v{wanted}/") else folder
    found = []
    for tag in tags:
        version = _RELEASE.fullmatch(tag.removeprefix(prefix)) if tag.startswith(prefix) else None
        if version is not None and int(version[1]) == (wanted if wanted is not None else 1) >= 1:
            found.append(tag)
    return sorted(found, key=lambda tag: version_order(tag.removeprefix(prefix)), reverse=True)
