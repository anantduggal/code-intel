"""What reading a Go package gives, as a text that a later build takes over instead of reading the package again.

It is taken over only under a key of all that reading depends on, as in the build cache of the `go` command: there is no list of changes
after which it is wrong, so none can be missing from one. What reading asks while it goes on (the name of an imported package, what a dot
import brings) stands in the text with the answer, and is asked again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Set
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.languages.go_types import EitherOf, FuncOf, GoType, InterfaceOf, ListOf, ParamOf, StructOf, TypeRef

if TYPE_CHECKING:
    from pipeline.languages.go import FileRead, FolderRead, Given, GoPackage, TypeInfo


_Held = TypeVar("_Held")


@dataclass(frozen=True)
class Item:
    """A file to read, with all that is known of it before."""

    path: str  # graph path
    abs_path: Path
    source: bytes
    ipath: str  # the import path of its folder; the external tests of a package (`package x_test`) have it, too
    rank: int  # build_rank
    generated: bool = False
    condition: str = ""  # build_condition
    release: int = 0
    own: bool = True  # see `declarations`; not one of another module


def digest_of(*parts: Any) -> str:
    return hashlib.blake2b(json.dumps(parts, sort_keys=True).encode(), digest_size=16).hexdigest()


def key_of(items: Iterable[Item], hides: Mapping[str, Iterable[str]]) -> str:
    """Of all that reading the files of one import path depends on, but for what it asks. ``hides``: the builtin types that a package
    declares anew, by import path."""
    files = [
        (i.path, hashlib.blake2b(i.source, digest_size=16).hexdigest(), i.ipath, i.rank, i.generated, i.condition, i.release, i.own)
        for i in items
    ]
    return digest_of(files, {path: sorted(names) for path, names in sorted(hides.items())})


class _Types:
    """Each type once, by its place in a list: what it is made of stands before it."""

    def __init__(self) -> None:
        self.said: list[tuple] = []
        self._at: dict[tuple, int] = {}
        self._met: dict[int, int] = {}  # by object, as one signature stands in several tables; all of them outlive this

    def __call__(self, t: GoType | None) -> int:
        if t is None:
            return -1
        found = self._met.get(id(t))
        if found is None:
            made = self._made(t)
            found = self._at.get(made)
            if found is None:
                found = self._at[made] = len(self.said)
                self.said.append(made)
            self._met[id(t)] = found
        return found

    def _made(self, t: GoType) -> tuple:
        if isinstance(t, TypeRef):
            return ("T", t.pkg, t.name, self.all(t.args), t.keys)
        if isinstance(t, ParamOf):
            return ("P", t.index)
        if isinstance(t, ListOf):
            return ("L", self(t.elem), self(t.key), t.plain)
        if isinstance(t, FuncOf):
            return ("F", self.all(t.results), self.all(t.params), t.variadic, self.all(t.type_params), t.plain)
        if isinstance(t, StructOf):
            return ("S", tuple([(name, self(x)) for name, x in t.fields]), self.all(t.embedded), tuple(sorted(t.plain)), t.embeds_unknown)
        if isinstance(t, InterfaceOf):
            return ("I", tuple([(name, self(f), key) for name, f, key in t.methods]), self.all(t.embedded), t.node_ids)
        return ("E", self.all(t.types))

    def all(self, types: Iterable[GoType | None]) -> tuple[int, ...]:
        return tuple([self(t) for t in types])


def _types_of(said: list[list]) -> Callable[[int], Any]:
    done: list[GoType] = []

    def of(i: int) -> Any:
        return done[i] if i >= 0 else None

    def each(found: list[int]) -> tuple:
        return tuple([done[i] if i >= 0 else None for i in found])

    for kind, *made in said:
        if kind == "T":
            pkg, name, args, keys = made
            done.append(TypeRef(pkg, name, each(args), tuple(keys)))
        elif kind == "P":
            done.append(ParamOf(made[0]))
        elif kind == "L":
            done.append(ListOf(of(made[0]), of(made[1]), made[2]))
        elif kind == "F":
            results, params, variadic, own, plain = made
            done.append(FuncOf(each(results), each(params), variadic, each(own), plain))
        elif kind == "S":
            done.append(StructOf(tuple([(name, of(i)) for name, i in made[0]]), each(made[1]), frozenset(made[2]), made[3]))
        elif kind == "I":
            methods = tuple([(name, of(i), (key[0], key[1])) for name, i, key in made[0]])
            done.append(InterfaceOf(methods, each(made[1]), tuple(made[2])))
        else:
            done.append(EitherOf(each(made[0])))
    return of


class _Nodes(dict[str, int]):
    """Each node once, by its place in a list. The path that an id begins with is the number of the file; "" is no node."""

    def __init__(self, paths: Iterable[str]) -> None:
        super().__init__({"": -1})
        self.said: list[str] = []
        self._paths = {path: str(i) for i, path in enumerate(paths)}

    def __missing__(self, node_id: str) -> int:
        path, _colon, rest = node_id.partition(":")
        found = self[node_id] = len(self.said)
        self.said.append(f"{self._paths[path]}:{rest}")
        return found


def _nodes_of(said: list[str], paths: list[str]) -> list[str]:
    split = [each.partition(":") for each in said]
    return [*(f"{paths[int(at)]}:{rest}" for at, _colon, rest in split), ""]  # "" is the last, as -1 says


def as_text(read: FolderRead, *, own: bool = True) -> str:
    """``own``: of the project. For a package of another module nobody asks in which order it declares its names."""
    t, n = _Types(), _Nodes(part.file.path for part in read.files)
    at = {id(part.file): i for i, part in enumerate(read.files)}
    once = [{} if own else _once(package, read.files, at) for package in read.packages.values()]
    said_once = [{name: [i, t(x), *key] for name, (i, x, *key) in names.items()} for names in once]
    files = [_of_file(part, t, n, frozenset().union(*once)) for part in read.files]
    packages = [_of_package(package, at, t, n, names) for package, names in zip(read.packages.values(), once, strict=True)]
    names = {path: [name, may_be] for path, (name, may_be) in read.names.items()}
    dots = [[own_path, path, said] for (own_path, path), said in read.dots.items()]
    return json.dumps([names, dots, t.said, n.said, said_once, files, packages], separators=(",", ":"))


def _once(package: GoPackage, files: list[FileRead], at: Mapping[int, int]) -> dict[str, tuple]:
    """The functions and methods that one file declares and that every table says the same of: name -> the number of that file, the type,
    and of a method its signature. Not those that an interface asks for, which have no build_rank."""
    found: dict[str, tuple] = {}
    for name, declared in package.declared.items():
        given, type_name, _dot, method = package.given.get(name, ()), *name.rpartition(".")
        if len(declared) != 1 or len(given) != 1 or given[0].source or package.func_types.get(name) is not given[0].written:
            continue
        file, info = given[0].file, package.types.get(type_name)
        node_id = f"{file.path}:{name}:{NodeKind.METHOD if type_name else NodeKind.FUNCTION}"
        by_name = info.methods.get(method) if info is not None else package.funcs.get(name)
        if (
            by_name != node_id
            or declared[0] != (node_id, file.condition)
            or package.ranks.get(name) != file.rank
            or name in package.tagged_funcs
        ):
            continue
        i = at[id(file)]
        if not type_name:
            found[name] = (i, given[0].written)
        elif node_id in files[i].sigs and node_id not in files[i].of_interfaces:
            found[name] = (i, given[0].written, *files[i].sigs[node_id])
    return found


def _tell_once(read: FolderRead, package: GoPackage, once: Mapping[str, list], t: Callable[[int], Any]) -> None:
    from pipeline.languages.go import Given  # it needs this module

    for name, (i, written, *key) in once.items():
        part, made = read.files[i], t(written)
        file, (type_name, _dot, method) = part.file, name.rpartition(".")
        node_id = f"{file.path}:{name}:{NodeKind.METHOD if type_name else NodeKind.FUNCTION}"
        if type_name:
            package.types[type_name].methods[method] = node_id
            part.sigs[node_id] = (key[0], key[1])
        else:
            package.funcs[name] = node_id
            file.func_types[name] = made
        package.func_types[name] = made
        package.given[name] = [Given(file, written=made)]
        package.declared[name] = [(node_id, file.condition)]
        package.ranks[name] = file.rank


def _of_file(part: FileRead, t: _Types, n: _Nodes, once: Set[str]) -> list:
    file = part.file
    return [
        file.path,
        file.package.import_path,
        [file.imports, file.either, file.dot_imports, dict(sorted(file.dots.items())), file.unlisted, sorted(file.declares)],  # from sets
        {name: t(x) for name, x in file.func_types.items() if name not in once},
        [[*start, name] for start, name in file.in_place.items()],
        [n[node.id] for node, _parent_id in part.nodes],
        # what declares each: a node before it, the file, or a method's type, which stands elsewhere
        [-2 if parent_id == file.path else n[parent_id] for _node, parent_id in part.nodes],
        [[n[node_id], *key] for node_id, key in part.sigs.items() if node_id.split(":")[1] not in once],
        [n[node_id] for node_id in part.in_place],
        t.all(part.written_in_place),
        [n[node_id] for node_id in part.of_interfaces],
        part.alias_keys,
        [[start, n[node_id], t(x)] for start, (node_id, x) in part.local_types.items()],
        [[type_name, name, n[node_id]] for type_name, name, node_id in part.members],
        [[name, path, at] for (name, path), at in file.imports_at.items()],
    ]


def _of_package(package: GoPackage, at: Mapping[int, int], t: _Types, n: _Nodes, once: Container[str]) -> list:
    places = {id(given): [name, i] for name, all_given in package.given.items() for i, given in enumerate(all_given)}

    def other(table: Mapping[str, _Held]) -> Iterator[tuple[str, _Held]]:
        return ((name, held) for name, held in table.items() if name not in once)

    assert not package.var_types, "what waits for a question is no part of what reading gives"
    return [
        package.import_path,
        package.name,
        sorted(package.hides),
        package.files,
        package.held,
        dict(other(package.ranks)),
        {name: n[node_id] for name, node_id in other(package.funcs)},
        {name: n[node_id] for name, node_id in package.tagged_funcs.items()},
        {name: [[n[node_id], condition] for node_id, condition in found] for name, found in other(package.declared)},
        {name: t(x) for name, x in other(package.func_types)},
        {name: _of_info(name, info, t, n, once) for name, info in package.types.items()},
        {name: [[rank, condition, t(x)] for rank, condition, x in found] for name, found in package.aliased.items()},
        {name: [[at[id(file)], t(x), is_alias] for file, x, is_alias in found] for name, found in package.shapes.items()},
        {name: [[at[id(g.file)], t(g.written), *_of_value(g)] for g in all_given] for name, all_given in other(package.given)},
        {name: [places[id(given)] for given in values] for name, values in package.var_values.items()},
    ]


def _of_info(name: str, info: TypeInfo, t: _Types, n: _Nodes, once: Container[str]) -> list:
    methods = {method: n[node_id] for method, node_id in info.methods.items() if f"{name}.{method}" not in once}
    return [n[info.node_id], info.kind, methods, t(info.underlying), t.all(info.embedded), t.all(info.bounds), info.plain]


def _of_value(given: Given) -> tuple[int, ...]:
    """Where the value stands, whose text is that of the file."""
    return (given.at, len(given.source), *given.start, given.result) if given.source else ()


def of_text(said: str, items: Mapping[str, Item], still: Callable[..., bool], node: Callable[[str], Node | None]) -> FolderRead | None:
    """What was read, unless ``still`` says that a question has another answer now, or a node is gone. ``items``: the files by path."""
    from pipeline.languages.go import FileRead, FolderRead, Given, GoFile, GoPackage, TypeInfo  # they need this module

    names, dots, types, node_ids, said_once, files, packages = json.loads(said)
    read = FolderRead(names={path: (name, may_be) for path, (name, may_be) in names.items()}, dots={(a, b): d for a, b, d in dots})
    if not still(read.names, read.dots):
        return None
    t, n = _types_of(types), _nodes_of(node_ids, [file[0] for file in files])
    for import_path, name, hides, *_tables in packages:
        read.packages[import_path] = GoPackage(import_path, name, hides=frozenset(hides))

    for (
        path,
        import_path,
        meant,
        func_types,
        in_place,
        nodes,
        parents,
        sigs,
        places,
        written,
        of_interfaces,
        alias_keys,
        local_types,
        members,
        imports_at,
    ) in files:
        item = items[path]
        imports, either, dot_imports, brought, unlisted, declares = meant
        file = GoFile(
            path=path, abs_path=item.abs_path, package=read.packages[import_path], imports=imports, either=either, dot_imports=dot_imports,
            dots=brought, unlisted=unlisted, declares=frozenset(declares), is_test=path.endswith("_test.go"), rank=item.rank,
            generated=item.generated, condition=item.condition, release=item.release,
            func_types={name: t(i) for name, i in func_types.items()},
            in_place={(line, column): name for line, column, name in in_place},
            imports_at={(name, path): at for name, path, at in imports_at},
        )  # fmt: skip
        part = FileRead(
            file,
            sigs={n[i]: (params, results) for i, params, results in sigs},
            in_place=[n[i] for i in places],
            written_in_place=[t(i) for i in written],
            of_interfaces=[n[i] for i in of_interfaces],
            alias_keys=[(alias, key) for alias, key in alias_keys],
            local_types={start: (n[at], t(i)) for start, at, i in local_types},
            members=[(type_name, name, n[i]) for type_name, name, i in members],
        )
        for i, parent in zip(nodes, parents, strict=True):
            if (each := node(n[i])) is None:
                return None
            part.nodes.append((each, path if parent == -2 else n[parent]))
        read.files.append(part)

    file_of = [part.file for part in read.files]

    def given_by(at: int, written: int, *value: int) -> Given:
        if not value:
            return Given(file_of[at], written=t(written))
        start, size, line, column, result = value
        return Given(file_of[at], items[file_of[at].path].source[start : start + size], (line, column), result, t(written), start)

    for (
        import_path,
        _name,
        _hides,
        in_files,
        held,
        ranks,
        funcs,
        tagged,
        declared,
        func_types,
        infos,
        aliased,
        shapes,
        given,
        values,
    ) in packages:
        package = read.packages[import_path]
        package.files, package.ranks = in_files, ranks
        package.held = {name: (a, b, c) for name, (a, b, c) in held.items()}
        package.funcs = {name: n[i] for name, i in funcs.items()}
        package.tagged_funcs = {name: n[i] for name, i in tagged.items()}
        package.declared = {name: [(n[i], condition) for i, condition in found] for name, found in declared.items()}
        package.func_types = {name: t(i) for name, i in func_types.items()}
        for name, (at, kind, methods, underlying, embedded, bounds, plain) in infos.items():
            own = {method: n[i] for method, i in methods.items()}
            package.types[name] = TypeInfo(n[at], NodeKind(kind), own, t(underlying), tuple(map(t, embedded)), tuple(map(t, bounds)), plain)
        package.aliased = {name: [(rank, condition, t(i)) for rank, condition, i in found] for name, found in aliased.items()}
        package.shapes = {name: [(file_of[at], t(i), is_alias) for at, i, is_alias in found] for name, found in shapes.items()}
        package.given = {name: [given_by(*each) for each in found] for name, found in given.items()}
        package.var_values = {name: [package.given[of][i] for of, i in found] for name, found in values.items()}
    for package, once in zip(read.packages.values(), said_once, strict=True):
        _tell_once(read, package, once, t)
    return read
