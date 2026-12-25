"""Which methods a type of another crate has itself. Rust takes these before a trait's (Rust Reference, method-call expressions), so a method that
the project gives such a type (`impl Creator for Arc<T>`) is run by `Arc::new(..)` only if the type has none of that name.

std's stand in ``rust_std_methods.txt`` (tools/rust_std_methods.py). Another crate's are read from its source, where cargo has it on this machine, in
the version and with the features that the package gets (rust_crate_source.py)."""

from __future__ import annotations

import os
import re
import tomllib
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import lru_cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from pipeline import repo_files
from pipeline.languages.rust_cfg import features_of, holds, needed_features
from pipeline.languages.rust_crate_source import CrateSource, SourceFile, files_of
from pipeline.languages.rust_heads import STD, Impl, Method, head_of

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


class OwnMethods:
    """What the types of other crates have themselves, for the packages of one repository. ``meets`` is asked for the traits of the other types."""

    def __init__(self, root: Path, meets: Meets, environ: Mapping[str, str] = os.environ) -> None:
        self._root, self._others_meet, self._environ = root, meets, environ
        repo_files.look_for("Cargo.lock", "rust-toolchain", "rust-toolchain.toml")
        self._sources: dict[tuple[Path, str, str, str, _Asks], tuple[CrateSource, dict, str] | None] = {}
        self._locks: dict[Path, _Lock] = {}
        self._manifests: dict[Path, dict] = {}
        self._files: dict[Path, list[SourceFile]] = {}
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
        if found is not None and not is_followed and len(found.lock.versions_here(found.package)) > 1:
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
                if least is None and (text := self._text(place / "Cargo.toml")):
                    written_there = re.search(r'^\s*rust-version\s*=\s*"([^"]*)"', text, re.MULTILINE)
                    least = _version(written_there[1]) if written_there is not None else None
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
        if package is None or lock is None:
            return None
        asking = manifest.get("package")
        asks = _asked_for(package, manifest, [self._manifest(place) for place in self._upward(folder)], {"default", *needs})
        return _Dependency(lock, (str(asking.get("name")) if isinstance(asking, dict) else "", ""), package, asks)

    def _lock_of(self, folder: str) -> _Lock | None:
        """The Cargo.lock beside the Cargo.toml of the workspace, the first one above that says it is one, else beside the package's own."""
        places = self._upward(folder)
        place = next((each for each in places if "workspace" in self._manifest(each)), places[0])
        if place not in self._locks:
            self._locks[place] = _Lock(self._text(place / "Cargo.lock"), place)
        return self._locks[place] if self._locks[place].packages else None

    def _source(self, lock: _Lock, asking: tuple[str, str], package: str, asks: _Asks) -> tuple[CrateSource, dict, str] | None:
        """The source of a dependency, its Cargo.toml and its version, if cargo has it here."""
        locked = lock.version_for(asking, package)
        if locked is None:
            return None
        at = lock.place, package, *locked, asks
        if at not in self._sources:
            folder = _folder(package, *locked, lock.place, self._environ)
            manifest = _toml(_read(folder / "Cargo.toml")) if folder is not None else {}
            known = _known_of_the_build(manifest, asks, lock.gets.get((package, locked[0]), []))
            self._sources[at] = (
                (CrateSource(self._files_of(folder), partial(holds, known)), manifest, locked[0]) if folder is not None else None
            )
        return self._sources[at]

    def _impls(
        self,
        lock: _Lock,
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

    def _files_of(self, folder: Path) -> list[SourceFile]:
        if folder not in self._files:  # one reading, whatever features each package asks for
            self._files[folder] = files_of(folder)
        return self._files[folder]

    def _manifest(self, folder: Path) -> dict:
        if folder not in self._manifests:
            self._manifests[folder] = _toml(self._text(folder / "Cargo.toml"))
        return self._manifests[folder]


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


def _dependencies(manifest: dict, shared: Mapping[str, object]) -> Iterator[tuple[str, str, list[dict]]]:
    """Each dependency that a Cargo.toml writes: its name there, its package, and the tables that say more of it, that of the workspace too."""
    targets = manifest.get("target")
    for table in (manifest, *(targets.values() if isinstance(targets, dict) else ())):
        for kind in ("dependencies", "dev-dependencies", "build-dependencies"):
            written = table.get(kind) if isinstance(table, dict) else None
            for name, asked in written.items() if isinstance(written, dict) else ():
                both = (asked, shared.get(name)) if isinstance(asked, dict) and asked.get("workspace") else (asked,)
                tables = [each for each in both if isinstance(each, dict)]
                yield name, next((str(each["package"]) for each in tables if "package" in each), name), tables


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
    workspaces = [each["workspace"].get("dependencies") for each in around if isinstance(each.get("workspace"), dict)]
    shared = next((each for each in workspaces if isinstance(each, dict)), {})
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


def _known_of_the_build(manifest: dict, asks: _Asks, gets: list[str]) -> dict[tuple[str, str], bool]:
    """What a project's build of a crate surely has and has not: a feature that it asks for is on, with those that this one turns on; off is one that
    needs an optional dependency which Cargo.lock does not give the crate (``gets``), and so nobody has turned on; a dependency is built without its
    tests."""
    written = _feature_lists(manifest)
    optional = {name: of for name, of, tables in _dependencies(manifest, {}) if any(each.get("optional") for each in tables)}
    turns_on = features_of(written)
    on = _turned_on(written, asks.names)
    has = {line.split(" ")[0] for line in gets}
    absent = {name for name, package in optional.items() if package not in has}
    needs = {
        name: {re.split(r"/", f.removeprefix("dep:"))[0] for each in (name, *turns_on[name]) for f in written[each] if "?/" not in f}
        for name in written
    }
    off = {name for name in (*written, *optional) if (needs.get(name, set()) | ({name} - written.keys())) & absent}
    return {
        ("test", ""): False,
        ("doc", ""): False,
        ("doctest", ""): False,
        **{("feature", name): False for name in off - on},
        **{("feature", name): True for name in on},
    }


class _Lock:
    """A Cargo.lock: each package with its versions, where they come from, and what each gets of the others."""

    def __init__(self, text: str, place: Path) -> None:
        self.place = place
        self.packages: dict[str, list[tuple[str, str]]] = defaultdict(list)
        self.gets: dict[tuple[str, str], list[str]] = {}  # a package and its version, "" for one of the repository
        written = _toml(text).get("package")
        for package in written if isinstance(written, list) else []:
            name, version = str(package.get("name")), str(package.get("version"))
            if package.get("source"):
                self.packages[name].append((version, str(package["source"])))
            self.gets[name, version if package.get("source") else ""] = [str(line) for line in package.get("dependencies", ())]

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


class _Dependency(NamedTuple):
    lock: _Lock
    asking: tuple[str, str]  # who gets it: a package and its version, "" for one of the repository
    package: str
    asks: _Asks


def cargo_home(environ: Mapping[str, str]) -> Path | None:
    """CARGO_HOME, else `~/.cargo` (The Cargo Book, Cargo Home)."""
    if home := environ.get("CARGO_HOME"):
        return Path(home) if Path(home).is_absolute() else None
    try:
        return Path.home() / ".cargo"
    except RuntimeError:  # nobody's home
        return None


def _folder(package: str, version: str, where: str, place: Path, environ: Mapping[str, str]) -> Path | None:
    """The folder with the source of a package: `cargo vendor`'s beside Cargo.lock, else in cargo's home."""
    found = [place / "vendor" / f"{package}-{version}", place / "vendor" / package]
    home = cargo_home(environ)
    if home is not None and where.startswith("git+"):
        of = re.sub(r"\.git$", "", re.split(r"[?#]", where)[0]).rsplit("/", 1)[-1]
        commit = where.rsplit("#", 1)[-1][:7]
        checkouts = home / "git" / "checkouts"
        repo_files.look_in(checkouts, fixed=False)  # so that an update sees one come
        inside = [checkout / commit for checkout in sorted(checkouts.glob(f"{of}-*"))]
        found += [path.parent for folder in inside if repo_files.look_in(folder, fixed=True) for path in sorted(folder.rglob("Cargo.toml"))]
    elif home is not None:
        registries = home / "registry" / "src"
        repo_files.look_in(registries, fixed=False)
        found += [registry / f"{package}-{version}" for registry in sorted(registries.glob("*"))]
    return next((path for path in found if repo_files.look_in(path, fixed=True) and _is_of(path, package, version)), None)


def _is_of(folder: Path, package: str, version: str) -> bool:
    written = _toml(_read(folder / "Cargo.toml")).get("package")
    return isinstance(written, dict) and written.get("name") == package and written.get("version") in (version, {"workspace": True})
