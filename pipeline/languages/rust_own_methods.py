"""Which methods a type of another crate has itself. Rust takes these before a trait's (Rust Reference, method-call expressions), so a method that
the project gives such a type (`impl Creator for Arc<T>`) is run by `Arc::new(..)` only if the type has none of that name.

std's stand in ``rust_std_methods.txt`` (tools/rust_std_methods.py). Another crate's are read from its source, where cargo has it on this machine, in
the version and with the features that the package gets (rust_crate_source.py)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import tomllib
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import cached_property, lru_cache, partial
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import quote, unquote

from pipeline import file_state, repo_files
from pipeline.cargo_home import CheckedCrate, cargo_home, checks
from pipeline.languages.rust_cargo import DEP_TABLES, LENT_LOCKS, LINKS, Cargo, Lock
from pipeline.languages.rust_cfg import features_of, holds, needed_features
from pipeline.languages.rust_crate_source import CrateSource, SourceFile, files_of
from pipeline.languages.rust_heads import STD, Impl, Method, head_of
from pipeline.languages.rust_requirements import fits, is_asked_for, is_of_crates_io
from pipeline.what_was_read import Answers, Reads

if TYPE_CHECKING:
    from pipeline.languages.rust_calls import Ty

_LIST = Path(__file__).with_name("rust_std_methods.txt")
_MOST_CRATES = 4  # from one that gives a type of another as its own to the next


class Own(NamedTuple):
    """A method that a type has itself."""

    takes: tuple[bool, ...] | None  # its `self` as references to the type, each True for a `&mut`; None for another type of `self`
    is_sure: bool  # False: only for some of the types that this one can be, `Box<dyn Any>`


#: Whether a type has a trait, by the trait's last name; None where nobody can say.
Meets = Callable[["Ty", str], bool | None]


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


_TAKES: dict[str, tuple[bool, ...] | None] = {"=": (), "&": (False,), "&mut": (True,)}


class _StdType(NamedTuple):
    path: str
    traits: frozenset[str]  # of those that an impl below asks for, the ones that it has whatever its arguments are
    impls: tuple[Impl, ...]


@lru_cache(maxsize=1)
def _std_aliases() -> dict[str, tuple[str, str, str]]:
    """`AtomicU64`: its path, `Atomic` and what stands in its brackets."""
    found = {}
    for line in _LIST.read_text(encoding="utf-8").splitlines():
        path, _is, of = line.partition(" is ")
        if of and not line.startswith(" "):
            found[path.rsplit("::", 1)[-1]] = (path, *of.rstrip(">").partition("<")[::2])
    return found


def _with_args(ty: Ty, path: tuple[str, ...], args: tuple) -> Ty:
    from pipeline.languages.rust_calls import Ty as Made  # a cycle: that module asks this one

    return ty if (path, args) == (ty.path, ty.args) else Made("ext", path=path, args=args)


def _without_alias(ty: Ty) -> Ty:
    """`Atomic<u64>` for std's `AtomicU64`."""
    from pipeline.languages.rust_calls import Ty as Made  # a cycle: that module asks this one

    _path, of, arg = _std_aliases().get(ty.last, ("", "", ""))
    return ty if not of else Made("ext", path=("std", of), args=(Made("ext", path=(arg,)),) if arg else ())


@lru_cache(maxsize=1)
def _std_types() -> dict[str, list[_StdType]]:
    """The types of std by their last name."""
    found: dict[str, list[_StdType]] = defaultdict(list)
    title, impls, head = "", list[Impl](), ""
    for line in [*_LIST.read_text(encoding="utf-8").splitlines()[1:], ""]:
        if line.startswith("    "):
            words = (word.rsplit("|", 2) for word in line.split())
            impls.append(
                Impl(head_of(head), {name: Method(takes != ".", _TAKES.get(takes), _version(since)) for name, takes, since in words})
            )
        elif line.startswith("  "):
            head = line.strip()
        else:
            if title and " is " not in title:
                path, _is, traits = title.partition(" = ")
                found[path.rsplit("::", 1)[-1]].append(_StdType(path, frozenset(traits.split()), tuple(impls)))
            title, impls = line, []
    return dict(found)


def _is(written, ty: Ty | None, params: Mapping[str, tuple[str, ...]], meets: Meets) -> bool | None:
    """Whether what an impl writes for an argument is this type; None where nobody can say."""
    if written is not None and written[0] == "path" and len(written[1]) == 1 and (asked := params.get(written[1][0])) is not None:
        # what does not meet them can still do so behind a reference, and our types do not say if an argument is one: `Cell<&String>::get`
        return True if not asked or (ty is not None and all(meets(ty, trait) for trait in asked)) else None
    if written is None or ty is None:
        return None
    if written[0] == "behind":
        return False if _is(written[1], ty, params, meets) is False else None
    if written[0] == "bound":
        if ty.kind != "bound":
            return None if ty.kind == "ext" and len(ty.path) == 1 else False
        names = {path[1][-1] for path in written[1]} - {"Send", "Sync"}
        has = {*(trait.name for trait in ty.traits), *ty.outside} - {"Send", "Sync"}
        return names == has if ty.is_dyn else None
    if written[0] != "path":
        return None
    if ty.kind == "bound":
        return False if ty.is_dyn else None
    if ty.kind != "ext" or ty.last != written[1][-1]:
        return False
    # one last name is one type where it is std's on both sides: two crates can each have a `Bytes`
    is_std_s = ty.last in _std_types() and (len(ty.path) == 1 or ty.path[0] in STD)
    said = [is_std_s or None, *(_is(arg, ty.arg(i), params, meets) for i, arg in enumerate(written[2]))]
    return False if False in said else None if None in said else True


class _Pin(NamedTuple):
    """The version of Rust that builds a project, as far as it says so."""

    exact: tuple[int, ...] | None  # rust-toolchain
    least: tuple[int, ...] | None  # `rust-version` in Cargo.toml

    def has(self, since: tuple[int, ...]) -> bool | None:
        if self.exact is not None:
            return since[: len(self.exact)] <= self.exact
        return True if self.least is None or since[: len(self.least)] <= self.least else None


#: What cargo is told in a folder, in its `.cargo`; that can have a `[patch]`, too (The Cargo Book, "Configuration").
_CONFIGS = ("config", "config.toml")


class OwnMethods:
    """What the types of other crates have themselves, for the packages of one repository. ``meets`` is asked for the traits of the other types."""

    def __init__(self, cargo: Cargo, meets: Meets, reads: Reads) -> None:
        self._cargo, self._root, self._others_meet, self._reads = cargo, cargo.root, meets, reads
        repo_files.look_for(
            "Cargo.lock",
            "rust-toolchain",
            "rust-toolchain.toml",
            *(_CONFIGS if LENT_LOCKS.get() else ()),
        )
        for link in LINKS.get():
            *above, name = link.relative_to(self._root).parts
            repo_files.look_for_module("/".join([*above, name.split(".", 1)[0]]))  # where it goes, the lock is asked again
        self._sources: Answers[tuple[Path, str, str, str, _Asks], tuple[CrateSource, dict, str] | None] = Answers(reads)
        self._judged: dict[Path, Lock] = {}  # of those that were lent
        self._built: dict[Path, set[Path]] = {}  # by the place of such a lock the folders of the packages that are surely built with it
        self._crates: dict[tuple[Path, str, str, str], tuple[Path | None, dict]] = {}
        self._wholes: dict[Path, dict] = {}
        self._wished: dict[Path, list[tuple[str, dict]]] = {}
        self._files: dict[tuple[Path, str | None], tuple[str, list[SourceFile], str]] = {}
        self._pins: dict[str, _Pin] = {}

    def of(
        self,
        ty: Ty,
        name: str,
        folder: str,
        deps: Mapping[str, str],
        *,
        by_path: bool,
        is_followed: bool = True,
        under: Iterable[str] = (),
    ) -> list[Own] | None:
        """The methods ``name`` that a type of another crate has itself, `[]` where it is known to have none, None where that is not known.
        ``folder``: of the package that asks; ``deps``: the dependencies of the project, by the name that its code uses. ``by_path``: `HashMap::new()`, where what
        the path does not write is what the method asks for; else `map.new()`, which no function without a `self` answers. ``under``: the `cfg`s of the
        code that asks."""
        if len(ty.path) == 1 or ty.path[0] in STD:
            ty = _without_alias(ty)
            types = self._std_impls(ty)
            return None if types is None else self._fitting(types, ty, name, folder, by_path=by_path, is_std=True)
        found = self._crate(ty.path[0], folder, deps, needed_features(under))
        if (
            found is not None
            and not is_followed
            and len(self._cargo.choice(found.lock, found.asking, found.package, self._reads).local) > 1
        ):
            return None  # two packages of the repository get two versions, and which one hands the type on is not known
        read = self._impls(*found, ty.path[1:], name, ty.args) if found is not None else None
        if read is None:
            return None
        asked = _with_args(ty, read.in_std or ty.path, read.args)
        if read.in_std:
            return self.of(asked, name, folder, deps, by_path=by_path)
        return self._fitting(read.impls, asked, name, folder, by_path=by_path, is_std=False, by_alias=read.by_alias)

    @staticmethod
    def is_std(ty: Ty) -> bool:
        return (
            ty.kind == "ext"
            and bool(ty.path)
            and (ty.path[0] in STD if len(ty.path) > 1 else ty.last in _std_types() or ty.last in _std_aliases())
        )

    @staticmethod
    def _of_std(ty: Ty) -> list[_StdType]:
        """The types of std that this one can be."""
        ty = _without_alias(ty)
        named, path = _std_types().get(ty.last, []), "::".join(("std", *ty.path[1:]))
        return [one for one in named if one.path == path] or named

    def _std_impls(self, ty: Ty) -> list[tuple[Impl, ...]] | None:
        return [one.impls for one in self._of_std(ty)] or None

    def _meets(self, ty: Ty, trait: str) -> bool | None:
        if self.is_std(ty):
            types = self._of_std(ty)
            return (bool(types) and all(trait in one.traits for one in types)) or None
        return self._others_meet(ty, trait)

    def _fitting(
        self, types: list[tuple[Impl, ...]], ty: Ty, name: str, folder: str, *, by_path: bool, is_std: bool, by_alias: bool = False
    ) -> list[Own]:
        found, lacking = [], False
        for impls in types:
            here = []
            for impl in impls:
                method = impl.methods.get(name)
                if method is None or not (method.has_self or by_path):
                    continue
                said = [method.is_sure or None, None if impl.head.is_open else True, self._pin(folder).has(method.since)]
                for i, written in enumerate(impl.head.args):
                    arg = ty.arg(i)
                    # nothing written is what this method asks for in a path, but not by an alias, which can have a default. Behind arguments that are
                    # written it is the default, which is known of std. Written and not read, `Fix::<5>`, is not known
                    is_it = (
                        True
                        if i >= len(ty.args) and (is_std if ty.args else by_path and not by_alias)
                        else _is(written, arg, impl.head.params, self._meets)
                    )
                    # in a crate the name can be another one of the same type: `type Body = Full<Bytes>`
                    said.append(
                        None if is_it is False and not is_std and not (written[0] == "path" and written[1][-1] in _std_types()) else is_it
                    )
                if False not in said:
                    here.append(Own(method.takes, None not in said))
            found += here
            lacking |= not here
        return [own._replace(is_sure=False) for own in found] if lacking else found

    def _pin(self, folder: str) -> _Pin:
        if folder not in self._pins:
            exact = least = None
            for place in self._upward(folder):
                for file in ("rust-toolchain.toml", "rust-toolchain"):
                    if exact is None and (text := self._text(place / file)):
                        channel = re.search(r'channel\s*=\s*"([^"]*)"', text)
                        written = channel[1] if channel is not None else text.strip()
                        exact = _version(written) if re.match(r"\d+\.\d+", written) else None
                if least is None and (written_there := self._cargo.manifest(place)[1]) is not None:
                    least = _version(written_there)
            self._pins[folder] = _Pin(exact, least)
        return self._pins[folder]

    def _upward(self, folder: str) -> list[Path]:
        parts = [part for part in folder.split("/") if part]
        return [self._root.joinpath(*parts[:n]) for n in range(len(parts), -1, -1)]

    def _text(self, path: Path) -> str:
        try:
            return repo_files.read_text(self._root, path, errors="replace") if path.is_file() else ""
        except OSError:
            return ""

    def gives(self, glob: tuple[str, ...], name: str, folder: str, deps: Mapping[str, str]) -> bool | None:
        """Whether a `use wire::prelude::*` surely brings a type of this name and its own (CrateSource.has_a_type); None where nobody here can say."""
        found = self._crate(glob[0], folder, deps)
        read = self._source(*found) if found is not None else None
        return read[0].has_a_type((*glob[1:], name)) if read is not None else None

    @staticmethod
    def has_std(path: tuple[str, ...]) -> bool:
        """Whether this is a type of std, by its path."""
        written = "::".join(("std", *path[1:]))
        return any(one.path == written for one in _std_types().get(path[-1], ())) or _std_aliases().get(path[-1], ("",))[0] == written

    def _crate(self, name: str, folder: str, deps: Mapping[str, str], needs: frozenset[str] = frozenset()) -> _Dependency | None:
        package, manifest, lock = deps.get(name), self._manifest(self._root / folder), self._lock_of(folder)
        if package is None:
            return None
        caller = _asking(manifest)
        if self._is_lent(lock.place) and self._root / folder not in self._built.get(
            lock.place, ()
        ):  # cargo builds that package with another one
            return None
        if not self._cargo.choice(lock, caller, package, self._reads).available:
            return None
        asks = _asked_for(package, manifest, [self._manifest(place) for place in self._upward(folder)], {"default", *needs})
        return _Dependency(lock, caller, package, asks)

    @cached_property
    def _folders_of_packages(self) -> frozenset[Path]:
        return frozenset(path.parent for path in repo_files.named(self._root, "Cargo.toml"))

    @cached_property
    def _packages_below(self) -> Mapping[Path, list[Path]]:
        return self._by_place(self._folders_of_packages)

    @cached_property
    def _links_below(self) -> Mapping[Path, list[Path]]:
        return self._by_place(LINKS.get())

    def _by_place(self, paths: Iterable[Path]) -> Mapping[Path, list[Path]]:
        """By each folder that they lie in or are: many small crates can have a lock each, and none asks for all the others."""
        found = defaultdict[Path, list[Path]](list)
        for path in paths:
            for place in self._upward(path.relative_to(self._root).as_posix()):
                found[place].append(path)
        return found

    @cached_property
    def _has_what_is_not_read(self) -> bool:
        """A member from beside, `package.workspace = "../rust"`, or a link where cargo reads what it builds: a Cargo.toml, or what is in `.cargo`."""
        if any(link.name in ("Cargo.toml", ".cargo") or link.parent.name == ".cargo" for link in LINKS.get()):
            return True
        packages = (self._whole(folder).get("package") for folder in self._folders_of_packages)
        return any("workspace" in package for package in packages if isinstance(package, dict))

    def _lock_of(self, folder: str) -> Lock:
        return self._lock_at(self._place_of(folder))

    def _place_of(self, folder: str) -> Path:
        """Where the lock of a package lies: beside the Cargo.toml of the workspace, the first one above that says it is one, else beside its own."""
        places = self._upward(folder)
        return next((each for each in places if "workspace" in self._manifest(each)), places[0])

    @staticmethod
    def _is_lent(place: Path) -> bool:
        return place / "Cargo.lock" in (LENT_LOCKS.get() or ())

    def _lock_at(self, place: Path) -> Lock:
        """One that was lent counts where it has all that is asked for; else it is as if there were none."""
        lock = self._cargo.lock(place)
        if not self._is_lent(place):
            return lock
        if place not in self._judged:
            with self._reads.apart() as read:  # each file that asks the lock would note every crate that it was judged by
                self._judged[place] = lock if lock.gets and self._has_all(lock) else Lock(place, {}, {})
            folders = sorted(folder for kind, folder in read if kind == repo_files.FOLDER_READ)
            repo_files.noted().rust_folders[(place / "Cargo.lock").relative_to(self._root).as_posix()] = folders
        return self._judged[place]

    def _has_all(self, lock: Lock) -> bool:
        """Whether a lock that was lent, which can be of another branch, has all that the project asks for now, so that cargo keeps its versions: for each
        package whose lock it is a version of each dependency that this one asks for, and each crate that a feature needs which somebody turns on. Else
        cargo writes another one, and that can have another version of any crate. One that has a fork counts for nothing, either: whether a `[patch]` that is
        gone by now brought it, it does not say. Nor does one count where a Cargo.toml says something that is not read here."""
        written = _toml((LENT_LOCKS.get() or {})[lock.place / "Cargo.lock"])
        own = {(str(each.get("name")), str(each.get("version"))) for each in _list_of(written, "package") if not each.get("source")}
        # one that says no version is of an old format; cargo 1.100 refuses any other
        if written.get("version") not in (None, 3, 4) or len(dict(own)) < len(own):
            return False  # or two of the repository have one name: which of them gets what is not told apart here
        above = self._upward(lock.place.relative_to(self._root).as_posix())
        files = [
            self._whole(place / folder, name)
            for place in above
            for folder, name in (("", "Cargo.toml"), *((".cargo", each) for each in _CONFIGS))
        ]
        if not _from_elsewhere(files).isdisjoint(lock.packages) or any("paths" in each for each in files):
            return False
        if not all(map(is_of_crates_io, chain(*lock.packages.values()))):
            return False
        if not all(lock.given(each, line.split(" ")[0]) for each, lines in lock.gets.items() if each[1] for line in lines):
            return False  # a crate of crates.io gets a folder: a `[patch]` was there
        if self._has_what_is_not_read:
            return False
        surely = self._surely_built_with(lock.place)
        if surely is None or not {(_asking(self._whole(folder))[0], self._version_of(folder)) for folder in surely} <= own:
            return False  # a new package of the project, or a new version of one: cargo chooses anew for it
        self._built[lock.place] = surely
        turned_on = list[tuple[str, tuple[str, str], tuple[str, ...]]]()  # a package, its version and source, and features of it
        for folder in self._who_asks(lock.place):
            manifest = self._whole(folder)
            if not manifest or any(old in table for table in _tables(manifest) for old in ("dev_dependencies", "build_dependencies")):
                return False  # marks of a merge; the spelling of old editions
            around = [self._whole(place) for place in self._upward(folder.relative_to(self._root).as_posix())]
            needed = {kind: manifest.get(kind) for kind in ("dependencies", "build-dependencies")}
            always = {
                of for _name, of, tables in _dependencies(needed, _shared(around)) if not any(each.get("optional") for each in tables[:1])
            }
            for package, said in self._wishes(folder):
                if "path" in said:
                    if not self._is_there(package, said):
                        return False  # what that one asks for is not known here, or cargo builds nothing
                    continue
                given = [one for one in lock.given(_asking(manifest), package) if is_asked_for(said, one[0])]
                if not given or (package in always and any(self._crate_here(lock, package, one)[0] is None for one in given)):
                    return False  # each build needs this one, and cargo has none here: nobody has built with this lock
                asks = _asked_for(package, manifest, around, _feature_lists(manifest))
                turned_on += [(package, one, asks.names) for one in given]
        return self._has_what_features_need(lock, turned_on)

    def _has_what_features_need(self, lock: Lock, turned_on: list[tuple[str, tuple[str, str], tuple[str, ...]]]) -> bool:
        """Of a crate whose source is not here nothing is asked: one for some systems, for the tests, or one that only a feature brings."""
        seen = set[tuple[str, tuple[str, str], tuple[str, ...]]]()
        while turned_on:
            if (at := turned_on.pop()) in seen:
                continue
            seen.add(at)
            package, locked, names = at
            _source, manifest = self._crate_here(lock, package, locked)
            gets, lists = lock.gets.get((package, locked[0]), []), _feature_lists(manifest)
            on = _turned_on(lists, names)
            if on & _off_without(manifest, gets):
                return False
            has = {line.split(" ")[0] for line in gets}
            packages = {name: of for name, of, _tables in _dependencies(manifest, {})}
            for each in (each for feature in on for each in lists.get(feature, ())):
                name, _slash, feature = each.partition("/")
                if feature and (of := packages.get(name.removesuffix("?"))) in has:
                    turned_on += [(str(of), one, (feature,)) for one in lock.given((package, locked[0]), str(of))]
        return True

    def _who_asks(self, place: Path) -> set[Path]:
        """The folders of the packages whose lock lies in a ``place`` (`_place_of`), and of those that they need by a `path`, wherever these are."""
        below = self._packages_below.get(place, ())
        found, todo = set[Path](), [folder for folder in below if self._workspace_of(folder) == place]
        while todo:
            if (folder := todo.pop()) in self._folders_of_packages and folder not in found:
                found.add(folder)
                todo += [Path(os.path.normpath(str(said["path"]))) for _package, said in self._wishes(folder) if "path" in said]
        return found

    def _surely_built_with(self, place: Path) -> set[Path] | None:
        """The folders of packages that the lock in a ``place`` has to have: the one there, the members that its workspace names, and what these need by a
        `path`. None where one of them is not in the repository, as in a submodule: cargo builds nothing where a pattern means nobody, so there is one that is
        not seen here. A package that only lies there, a fixture or `fuzz/`, need not be in the lock."""
        workspace = self._whole(place).get("workspace")
        members = [str(each) for each in _list_of(workspace, "members")]
        named, left_out = (
            [Path(os.path.normpath(place / str(each))) for each in _list_of(workspace, key)] for key in ("members", "exclude")
        )
        links = [link.relative_to(place).as_posix() for link in self._links_below.get(place, ())]
        found, todo = set[Path](), [place] if "package" in self._whole(place) else []
        for each in members:
            if set("*?[").isdisjoint(each):
                todo.append(Path(os.path.normpath(place / each)))
                if todo[-1] not in self._folders_of_packages:
                    return None
                continue
            parts, below = os.path.normpath(each).split("/"), self._packages_below.get(place, ())
            fit = [folder for folder in below if folder != place and _pattern(parts).fullmatch(folder.relative_to(place).as_posix())]
            ways = [_pattern(parts[:n]) for n in range(1, len(parts) + 1)]  # to a member, which can lie below a link
            if not fit or any(way.fullmatch(link) for way in ways for link in links):
                return None
            # one that is named, or lies below one, is a member all the same
            todo += [each for each in fit if any(map(each.is_relative_to, named)) or not any(map(each.is_relative_to, left_out))]
        while todo:
            if (folder := todo.pop()) in self._folders_of_packages and folder not in found:
                found.add(folder)
                todo += [Path(os.path.normpath(str(said["path"]))) for _package, said in self._wishes(folder) if "path" in said]
        return found

    def _is_there(self, package: str, said: dict) -> bool:
        """Whether the package that is needed by a `path` lies there, under this name and in a version that is asked for."""
        if (folder := Path(os.path.normpath(str(said["path"])))) not in self._folders_of_packages:
            return False
        version = self._version_of(folder)
        return (
            version is not None
            and _asking(self._whole(folder))[0] == package
            and ("version" not in said or fits(str(said["version"]), version))
        )

    def _version_of(self, folder: Path) -> str | None:
        """What a package of the repository says of its own version; None where that is not read."""
        package, workspace = (
            self._whole(place).get(key) for place, key in ((folder, "package"), (self._workspace_of(folder), "workspace"))
        )
        version = package.get("version", "0.0.0") if isinstance(package, dict) else None
        if isinstance(version, dict):  # `version.workspace = true`
            shared = workspace.get("package") if isinstance(workspace, dict) else None
            version = shared.get("version") if isinstance(shared, dict) else None
        return version if isinstance(version, str) else None

    def _workspace_of(self, folder: Path) -> Path:
        return self._place_of(folder.relative_to(self._root).as_posix())

    def _wishes(self, folder: Path) -> list[tuple[str, dict]]:
        """What is said of each dependency of the package in a folder, by its package: by the workspace where that is asked, whatever stands beside it (The
        Cargo Book, "Inheriting a dependency from a workspace"), else by its own Cargo.toml. A `path` begins where it is written."""
        if folder not in self._wished:
            within, wished = folder.relative_to(self._root).as_posix(), list[tuple[str, dict]]()
            for _name, package, tables in _dependencies(self._whole(folder), _shared([self._whole(each) for each in self._upward(within)])):
                said, place = tables[-1] if tables else {}, folder if len(tables) < 2 else self._place_of(within)
                wished.append((package, {**said, "path": place / str(said["path"])} if "path" in said else said))
            self._wished[folder] = wished
        return self._wished[folder]

    def _crate_here(self, lock: Lock, package: str, locked: tuple[str, str]) -> tuple[Path | None, dict]:
        """The folder with the source of a locked package and its Cargo.toml, if cargo has it here."""
        at = lock.place, package, *locked
        if at not in self._crates:
            text, folder = "", _vendor(lock.place, package, locked[0], self._reads)
            if folder is None:
                name = _lookup(package, *locked)
                folder = _installed(name, self._cargo.home, CheckedCrate())
                state = "missing"
                if folder is not None:
                    text = _read(folder / "Cargo.toml")
                    state = _marked(folder, name, self._cargo.home, text, CheckedCrate())
                    if not state or _read(folder / "Cargo.toml") != text:  # cargo may finish installing during the read
                        state = _digest(text)
                # a crate that cargo has marked complete is asked for by its mark, any other by all that was read of it
                repo_files.note_crate(name if ":" in state else f"{name}{_ITS_MANIFEST}", state, self._reads)
            else:
                text = _read(folder / "Cargo.toml")
            self._crates[at] = folder, _toml(text)
        return self._crates[at]

    def _source(self, lock: Lock, asking: tuple[str, str], package: str, asks: _Asks) -> tuple[CrateSource, dict, str] | None:
        """The source of a dependency, its Cargo.toml and its version, if cargo has it here."""
        choice = self._cargo.choice(lock, asking, package, self._reads)
        locked = choice.selected
        if locked is None:
            return None

        def read() -> tuple[CrateSource, dict, str] | None:
            folder = _vendor(lock.place, package, locked[0], self._reads)
            name = None
            if folder is None:
                name = _lookup(package, *locked)
                folder = _installed(name, self._cargo.home, CheckedCrate())
                if folder is None:
                    repo_files.note_crate(name, "missing", self._reads)
                    return None
            text, files, state = self._files_of(folder, name)
            if name is not None:
                repo_files.note_crate(name, state, self._reads)
            manifest = _toml(text)
            known = _known_of_the_build(manifest, asks, choice.dependencies)
            return CrateSource(files, partial(holds, known)), manifest, locked[0]

        return self._sources.of((lock.place, package, *locked, asks), read)

    def _impls(
        self,
        lock: Lock,
        asking: tuple[str, str],
        package: str,
        asks: _Asks,
        path: tuple[str, ...],
        name: str,
        args: tuple,
        steps: int = 0,
        by_alias: bool = False,
    ) -> _Read | None:
        """What the type at a path of a dependency has under a name (CrateSource.impls), also where the path is another name of a type, there or in a
        dependency of that one: reqwest gives `url::Url` as its own."""
        found = self._source(lock, asking, package, asks)
        if found is None:
            return None
        source, manifest, version = found
        impls = source.impls(path, name)
        if impls is not None:
            return _Read(impls, args, by_alias)
        lead = source.leads_to(path) if steps < _MOST_CRATES else None
        if lead is None:
            return None
        if lead.args is not None:
            by_alias = True
            args = tuple(args[i] if i is not None and i < len(args) else None for i in lead.args)
        if not lead.is_outside:
            return self._impls(lock, asking, package, asks, lead.path, name, args, steps + 1, by_alias)
        if lead.path[0] in STD:
            return _Read([], args, by_alias, in_std=lead.path)
        more = next((of for key, of, _asked in _dependencies(manifest, {}) if key.replace("-", "_") == lead.path[0]), None)
        if more is None:
            return None
        asks = _asked_for(more, manifest, [], asks.names)
        return self._impls(lock, (package, version), more, asks, lead.path[1:], name, args, steps + 1, by_alias)

    def _files_of(self, folder: Path, name: str | None) -> tuple[str, list[SourceFile], str]:
        # All feature sets must reuse the state observed with these files. Cargo may finish installing during the read.
        key = folder, name
        if key not in self._files:
            manifest = folder / "Cargo.toml"
            text = _read(manifest)
            before = _marked(folder, name, self._cargo.home, text, CheckedCrate()) if name is not None else ""
            files = files_of(folder)
            state = ""
            if name is not None:
                if before and before == _marked(folder, name, self._cargo.home, _read(manifest), CheckedCrate()):
                    state = before
                else:
                    state = _state(text, files)
            self._files[key] = text, files, state
        return self._files[key]

    def _manifest(self, folder: Path) -> dict:
        return self._cargo.manifest(folder)[0]

    def _whole(self, folder: Path, name: str = "Cargo.toml") -> dict:
        """All that is written there, versions and sources, too. Only a lock that a review was lent is judged by it: no build reads Rust anew for these."""
        if (path := folder / name) not in self._wholes:
            self._wholes[path] = _toml(self._text(path))
        return self._wholes[path]


class _Asks(NamedTuple):
    features: frozenset[str]
    takes_default: bool

    @property
    def names(self) -> tuple[str, ...]:
        return (*self.features, *(("default",) if self.takes_default else ()))


class _Read(NamedTuple):
    """What the source of a crate says of a type under one name, and the arguments that the type has there, None for one that is written and not read; or
    its path in std."""

    impls: list[tuple[Impl, ...]]
    args: tuple
    by_alias: bool  # by a `type`, which can have another default for an argument that is not written
    in_std: tuple[str, ...] = ()


def _toml(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _tables(manifest: dict) -> list[dict]:
    """Where a Cargo.toml can write dependencies: for all systems, and for each of some."""
    targets = manifest.get("target")
    return [manifest, *(each for each in (targets.values() if isinstance(targets, dict) else ()) if isinstance(each, dict))]


def _dependencies(manifest: dict, shared: Mapping[str, object]) -> Iterator[tuple[str, str, list[dict]]]:
    """Each dependency that a Cargo.toml writes: its name there, its package, and the tables that say more of it, that of the workspace too."""
    for table in _tables(manifest):
        for kind in DEP_TABLES:
            written = table.get(kind)
            for name, asked in written.items() if isinstance(written, dict) else ():
                both = (asked, shared.get(name)) if isinstance(asked, dict) and asked.get("workspace") else (asked,)
                tables = [{"version": each} if isinstance(each, str) else each for each in both if isinstance(each, (str, dict))]
                yield name, next((str(each["package"]) for each in tables if "package" in each), name), tables


def _shared(around: list[dict]) -> dict:
    """What the workspace says of dependencies, of the Cargo.toml of each folder above a package."""
    workspaces = [each["workspace"].get("dependencies") for each in around if isinstance(each.get("workspace"), dict)]
    return next((each for each in workspaces if isinstance(each, dict)), {})


#: What a pattern in `members` can have, `crates/*`, `crates/**/tool`; one with a set, `crate[ab]`, names nobody here.
_PATTERN = re.compile(r"/\*\*/|\*\*/|\*\*|\*|\?|[^*?/]+|/")
_SIGNS = {"/**/": "/(?:.*/)?", "**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


def _pattern(parts: list[str]) -> re.Pattern[str]:
    return re.compile(_PATTERN.sub(lambda sign: _SIGNS.get(sign[0]) or re.escape(sign[0]), "/".join(parts)))


def _list_of(table: object, key: str) -> list:
    found = table.get(key) if isinstance(table, dict) else None
    return found if isinstance(found, list) else []


def _asking(manifest: dict) -> tuple[str, str]:
    package = manifest.get("package")
    return str(package.get("name")) if isinstance(package, dict) else "", ""


def _from_elsewhere(files: list[dict]) -> set[str]:
    """The packages that a `[patch]` or a `[replace]` in one of these files puts something else in the place of (The Cargo Book, "Overriding Dependencies"):
    `"wire:0.1.0"`, `"https://example.org#wire"`."""
    patches = [
        entries for each in files if isinstance(patch := each.get("patch"), dict) for entries in patch.values() if isinstance(entries, dict)
    ]
    replaced = [spec for each in files if isinstance(each.get("replace"), dict) for spec in each["replace"]]
    return {str(said.get("package", name)) if isinstance(said, dict) else name for entries in patches for name, said in entries.items()} | {
        re.split(r"[:@]", spec.rpartition("#")[2])[0] for spec in replaced
    }


def _feature_lists(manifest: dict) -> dict[str, list[str]]:
    table = manifest.get("features")
    lists = table.items() if isinstance(table, dict) else ()
    return {name: [f for f in more if isinstance(f, str)] for name, more in lists if isinstance(more, list)}


def _turned_on(lists: dict[str, list[str]], names: Iterable[str]) -> set[str]:
    """These features, and those that they turn on in the same package."""
    turns_on = features_of(lists)
    return {more for name in names for more in (name, *turns_on.get(name, ()))}


def _asked_for(package: str, manifest: dict, around: list[dict], on: Iterable[str]) -> _Asks:
    """The features that a package asks its dependency for: where it names it, and in those of its own features that are ``on``, `net = ["wire/far"]`.
    ``around``: the Cargo.toml of each folder above it, one of which is the workspace's."""
    shared = _shared(around)
    features, takes_default, names = set[str](), False, set[str]()
    for name, of, tables in _dependencies(manifest, shared):
        if of == package:
            names.add(name)
            features.update(str(feature) for each in tables for feature in each.get("features", ()))
            takes_default |= not any(each.get("default-features") is False for each in tables)
    lists = _feature_lists(manifest)
    for each in (each for feature in _turned_on(lists, on) for each in lists.get(feature, ())):
        name, _slash, feature = each.partition("/")
        if feature and name.removesuffix("?") in names:
            features.add(feature)
    return _Asks(frozenset(features), takes_default)


def _off_without(manifest: dict, gets: list[str]) -> set[str]:
    """The features of a crate that need an optional dependency which Cargo.lock does not give it."""
    written = _feature_lists(manifest)
    optional = {name: of for name, of, tables in _dependencies(manifest, {}) if any(each.get("optional") for each in tables)}
    turns_on = features_of(written)
    has = {line.split(" ")[0] for line in gets}
    absent = {name for name, package in optional.items() if package not in has}
    needs = {
        name: {re.split(r"/", f.removeprefix("dep:"))[0] for each in (name, *turns_on[name]) for f in written[each] if "?/" not in f}
        for name in written
    }
    return {name for name in (*written, *optional) if (needs.get(name, set()) | ({name} - written.keys())) & absent}


def _known_of_the_build(manifest: dict, asks: _Asks, gets: list[str]) -> dict[tuple[str, str], bool]:
    """What a project's build of a crate surely has and has not: a feature that it asks for is on, with those that this one turns on; off is one that
    needs an optional dependency which Cargo.lock does not give the crate (``gets``), and so nobody has turned on; a dependency is built without its
    tests."""
    on = _turned_on(_feature_lists(manifest), asks.names)
    return {
        ("test", ""): False,
        ("doc", ""): False,
        ("doctest", ""): False,
        **{("feature", name): False for name in _off_without(manifest, gets) - on},
        **{("feature", name): True for name in on},
    }


class _Dependency(NamedTuple):
    lock: Lock
    asking: tuple[str, str]  # who gets it: a package and its version, "" for one of the repository
    package: str
    asks: _Asks


def _vendor(place: Path, package: str, version: str, reads: Reads) -> Path | None:
    found = [place / "vendor" / f"{package}-{version}", place / "vendor" / package]
    return next((path for path in found if repo_files.look_in(path, fixed=True, caller=reads) and _is_of(path, package, version)), None)


def _lookup(package: str, version: str, where: str) -> str:
    """The installed source Cargo.lock asks for, without the home directory or the remote URL."""
    parts = [package, version]
    if where.startswith("git+"):
        of = re.sub(r"\.git$", "", re.split(r"[?#]", where)[0]).rsplit("/", 1)[-1]
        revision = where.rsplit("#", 1)[-1]
        parts += [of, revision if re.fullmatch("[0-9a-f]{40}", revision) else revision[:7]]
    return repo_files.CARGO + "/".join(quote(part, safe="") for part in parts)


#: Behind the name of a source of which nothing but its Cargo.toml was read.
_ITS_MANIFEST = "/Cargo.toml"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _installed(name: str, home: Path | None, checked: CheckedCrate, previous: str = "") -> Path | None:
    if home is None:
        return None
    package, version, *git = map(unquote, name.removeprefix(repo_files.CARGO).split("/"))
    if git:
        of, commit = git
        checkouts = home / "git" / "checkouts"
        checked.folders.add(checkouts)
        found: list[Path] = []
        for checkout in sorted(checkouts.glob(f"{of}-*")):
            folder = checkout / commit[:7]
            checked.files.add(folder / ".cargo-ok")
            checked.files.add(folder / ".git/HEAD")
            for path in sorted(folder.rglob("*")):
                if path.name == "Cargo.toml":
                    found.append(path.parent)
                elif path.is_dir():
                    checked.folders.add(path)
    else:
        registries = home / "registry" / "src"
        checked.folders.add(registries)
        found = [registry / f"{package}-{version}" for registry in sorted(registries.glob("*"))]
    for path in found:
        checked.files.add(path / "Cargo.toml")
        if path.is_dir() and _is_of(path, package, version, previous):
            return path
    return None


def _stamps(paths: set[Path]) -> str:
    cutoff = time.time_ns() - file_state.CLOCK_TICK_NS
    stamps = [file_state.stamp(path) for path in sorted(paths)]
    # Even recent stamps can differ during one read. Never reuse them as proof of an unchanged installation.
    recent = any(stamp is None or max(stamp[2:]) > cutoff for stamp in stamps)
    return ("recent-" if recent else "") + hashlib.sha256(repr(stamps).encode()).hexdigest()


def _marked(folder: Path, name: str, home: Path | None, text: str, checked: CheckedCrate) -> str:
    """Cargo marks completed, immutable installations. A checkout's marker belongs to the pinned commit."""
    if home is None:
        return ""
    relative = folder.relative_to(home)
    if relative.parts[:2] == ("git", "checkouts"):
        checkout = home.joinpath(*relative.parts[:4])
        marker, head = checkout / ".cargo-ok", checkout / ".git/HEAD"
        revision = name.rsplit("/", 1)[-1]
        if len(revision) != 40 or not marker.is_file() or _read(head).strip() != revision:
            return ""
        checked.files.add(head)
    else:
        marker = folder / ".cargo-ok"
        try:
            record = json.loads(_read(marker))
        except ValueError:
            return ""
        if not isinstance(record, dict) or type(record.get("v")) is not int or record["v"] != 1:
            return ""
    checked.files.update((marker, folder / "Cargo.toml"))
    return ":".join((hashlib.sha256(text.encode()).hexdigest(), quote(relative.as_posix()), _stamps(checked.files)))


def _state(text: str, files: list[SourceFile]) -> str:
    """Cargo can have created the directory and manifest without having finished unpacking the source."""
    held = hashlib.sha256()
    for file in files:
        held.update(repr(file.module).encode(errors="surrogatepass"))
        held.update(hashlib.sha256(file.whole.encode()).digest())
    return hashlib.sha256(text.encode()).hexdigest() + held.hexdigest()


def check_crate(name: str, previous: str) -> CheckedCrate:
    home = cargo_home(os.environ)
    cache, key = checks.get(), (home, name, previous)
    if cache is not None and key in cache:
        return cache[key]
    checked = _check(name, previous, home)
    if cache is not None:
        cache[key] = checked
    return checked


def _check(name: str, previous: str, home: Path | None) -> CheckedCrate:
    checked = CheckedCrate()
    if home is None:
        return checked
    if name.endswith(_ITS_MANIFEST):
        folder = _installed(name.removesuffix(_ITS_MANIFEST), home, checked, previous)
        if folder is not None:
            checked.state = _digest(_read(folder / "Cargo.toml"))
        return checked
    # A marked checkout can hold a workspace. Remember which package won instead of walking its tree again.
    _, _, where = previous.partition(":")
    if where:
        place, _, stamps = where.partition(":")
        relative = Path(unquote(place))
        if relative.is_absolute() or ".." in relative.parts:
            return checked
        folder = home / relative
        git = relative.parts[:2] == ("git", "checkouts")
        root = home.joinpath(*relative.parts[:4]) if git else folder
        checked.files.update((folder / "Cargo.toml", root / ".cargo-ok"))
        if git:
            checked.files.add(root / ".git/HEAD")
        if stamps and not stamps.startswith("recent-") and stamps == _stamps(checked.files):
            checked.state = previous
        else:
            text = _read(folder / "Cargo.toml")
            now = _marked(folder, name, home, text, checked)
            if now and now.rpartition(":")[0] == previous.rpartition(":")[0]:
                checked.state = previous
            else:
                checked.state = "changed"
        return checked
    folder = _installed(name, home, checked, previous)
    if folder is not None:
        text = _read(folder / "Cargo.toml")
        checked.state = _marked(folder, name, home, text, checked)
        if not checked.state:
            checked.state = _state(text, files_of(folder))
            source = folder / "src"
            checked.folders.update((folder, source))
            checked.folders.update(path for path in source.rglob("*") if path.is_dir())
    return checked


def _is_of(folder: Path, package: str, version: str, previous: str = "") -> bool:
    text = _read(folder / "Cargo.toml")
    # The selected manifest already answered this exact package and version question.
    if previous and previous.startswith(hashlib.sha256(text.encode()).hexdigest()):
        return True
    written = _toml(text).get("package")
    return isinstance(written, dict) and written.get("name") == package and written.get("version") in (version, {"workspace": True})
