"""What a Go module has promised to those outside: read from its go.mod, its folders and the release tags in the repository.

A module is released by a tag (go.dev/ref/mod, "Mapping versions to commits"), and "a version is considered unstable if its major
version is 0 or it has a pre-release suffix. Unstable versions are not subject to compatibility requirements" ("Versions"). Nobody
outside can import a package `main` or one below an `internal` folder, nor fetch a module whose path begins with no domain
(`module shop`), and nobody was promised what no release has.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable
from functools import cache, cached_property
from pathlib import Path, PurePosixPath

from code_intel.review.snapshot import WORKTREE, git, read_blob, resolve_ref
from pipeline.languages.engine import Grammar
from pipeline.languages.go_build import build_condition, build_rank, head_of
from pipeline.languages.go_modules import version_order
from pipeline.languages.go_parse import parse_go, top_level

_MODULE = re.compile(r"""^\s*module\s+["`]?([^\s"`]+)""", re.M)
_GIT_ERRORS = (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError, IndexError)
_MAJOR = re.compile(r"(?:/|^gopkg\.in/.*\.)v(\d+)$")  # `example.com/shop/v2`, `gopkg.in/yaml.v3`
_FETCHED = re.compile(r"(?!-)[a-z\d-]*\.[a-z\d.-]*(?:/|$)")  # "it must contain at least one dot" ("Module paths and versions")
_RELEASE = re.compile(r"v(\d+)\.\d+\.\d+")  # neither a pre-release nor anything after a `+`


@cache
def _grammar() -> Grammar:
    from pipeline.languages.go import SPEC  # not at the top: a review of another language does without the Go plug-in

    return Grammar(SPEC)


def declared(files: Iterable[tuple[str, bytes]]) -> frozenset[str]:
    """The names that a package declares: from the files of its folder, without its tests, the programs beside it, and what only a
    build with `-tags` compiles."""
    names: set[str] = set()
    for path, source in files:
        head, package, cgo = head_of(source.decode(errors="replace"))
        if not path.endswith("_test.go") and package != "main" and build_rank(build_condition(path, head, cgo)):
            names |= top_level(parse_go(_grammar(), source).root_node, source)
    return frozenset(names)


class GoReleases:
    """The Go modules of a repository at a commit, as far as others can depend on them. What git says is asked once for each module and folder."""

    def __init__(self, repo: Path, commit: str, change: str | None = None, after: Callable[[str], str] | None = None) -> None:
        """``change``: the commit of a change to it, WORKTREE for one that is not committed; ``after``: the text of a file as the
        change leaves it, "" for none."""
        self.repo, self.commit, self.change, self._after = repo, commit, change or commit, after
        self._modules: dict[str, tuple[str, str]] = {}
        self._releases: dict[tuple[str, str], list[str]] = {}
        self._importable: dict[str, bool] = {}
        self._declared: dict[tuple[str, str], frozenset[str]] = {}
        self._unreadable = False

    def promised(self, file_path: str, name: str) -> bool | None:
        """Whether a release from v1 on promised others that ``name``, a function or type which the file exports,
        stays; None where this clone cannot tell, see :attr:`unknown`."""
        folder = str(PurePosixPath(file_path).parent)
        module, above = self._module_of(folder)
        if not self._can_be_imported(file_path) or not _FETCHED.match(module):
            return False
        if self._after is not None and _module_in(self._after(f"{above}go.mod")) not in ("", module):
            return False  # the next major version, say: others have the old path and its releases until they choose the new one
        releases = self.releases_of(folder)
        if self._unreadable:
            return None
        if not releases:
            return None if self._cut_off or not self._has_tags else False
        for release in releases:
            if (names := self._declared_in(release, folder)) is None or name in names:
                return None if names is None else True
        return None if self._cut_off else False  # a clone that is cut off may lack a later release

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
                    if (self._tags[tag] if said is None else _module_in(said.decode(errors="replace")) == module)
                ]
                self._releases[at] = [*[tag for tag in mine if tag not in self._inside][:1], *(tag for tag in mine if tag in self._inside)]
            except _GIT_ERRORS:
                self._unreadable = True
        return self._releases.get(at, [])

    def _module_of(self, folder: str) -> tuple[str, str]:
        """The path of the module that the folder belongs to, and what the folder of its go.mod puts before a file; "" for none."""
        if folder not in self._modules:
            above = "" if folder == "." else f"{folder}/"
            if said := _module_in(self._at(f"{above}go.mod")):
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

    def _can_be_imported(self, file_path: str) -> bool:
        if file_path not in self._importable:
            inside = any(folder.name == "internal" for folder in PurePosixPath(file_path).parents)
            self._importable[file_path] = not inside and head_of(self._at(file_path))[1] != "main"
        return self._importable[file_path]

    def _declared_in(self, release: str, folder: str) -> frozenset[str] | None:
        """What the package of that folder declared as it was released; None where git cannot read it, as in a clone that left
        out old files and does not reach its origin. Then nothing more is asked."""
        if (release, folder) not in self._declared and not self._unreadable:
            try:
                sha = resolve_ref(self.repo, f"refs/tags/{release}")
                listed = str(git(self.repo, "ls-tree", "-z", "--full-tree", sha, "--", *([f"{folder}/"] if folder != "." else [])))
                files = {
                    path: said.split()[2]
                    for said, _, path in (entry.partition("\t") for entry in listed.split("\0"))
                    if said.startswith("100") and path.endswith(".go")
                }  # regular files
                sources = zip(files, _blobs(self.repo, files.values()), strict=True)
                self._declared[release, folder] = declared((path, said) for path, said in sources if said is not None)
            except _GIT_ERRORS:
                self._unreadable = True
        return self._declared.get((release, folder)) if not self._unreadable else None

    def _at(self, path: str) -> str:
        return (read_blob(self.repo, self.commit, path) or b"").decode(errors="replace")


def _module_in(written: str) -> str:
    """The path that a go.mod gives its module; "" for none."""
    said = _MODULE.search(written)
    return said[1] if said is not None else ""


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
