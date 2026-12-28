"""What each module of a Rust project gives out under a name of its own: by ``pub use inner::Price``, ``pub use inner::total as sum``,
``pub use inner as api`` and ``pub use inner::*`` (Rust reference, Use declarations and Visibility). The lookup of a path follows it
(``code_intel/mcp/given_out.py``), as the compiler does: ``axum::Router`` is defined in ``axum::routing``.

It is kept on the node of the file that the module stands in, as ``{module: {name: [what stands there, with its whole path]}}``: once for what
all may use, once for what only the same crate may (``pub(crate) use``). The path of a module ends in ``::``: a function can have the same one. A crate that ``Cargo.toml`` renames is a name of its own, too.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, NamedTuple

from code_intel.constants import GIVES_OUT, IN_CRATE, OTHER_CRATES, TO_ALL, VARIANTS
from pipeline.languages.rust import _TYPE_KINDS, Crate, Module

if TYPE_CHECKING:
    from code_intel.graph import KnowledgeGraph
    from pipeline.languages.rust import Item, Resolver, Use, _RepoState

#: (name, the namespace it is in: a module and a function can have one name) -> what stands there, with its whole path
_Names = defaultdict[tuple[str, str], set[str]]


class _Module(NamedTuple):
    own: _Names  # what is written in it
    given: _Names  # what its `use`s give


def note_names_given_out(graph: KnowledgeGraph, st: _RepoState, resolver: Resolver) -> None:
    modules = [m for root in resolver.root_of.values() for m in _with_all_below(root)]
    outside = Module(Crate("", "", "lib", "", ""), (), "")
    for_all = _given(graph, modules, resolver, lambda _: outside)
    in_crate = _given(graph, modules, resolver, resolver.crate_root, of_other_crates=for_all)
    kept: dict[str, dict[str, dict[str, dict[str, list[str]]]]] = defaultdict(lambda: defaultdict(dict))  # file -> for whom -> module
    for m in modules:
        everybody, crate = _by_name(for_all[id(m)].given), _by_name(in_crate[id(m)].given)
        if everybody:
            kept[m.file][TO_ALL][m.qual] = everybody
        if only := {name: more for name, all_ in crate.items() if (more := sorted({*all_} - {*everybody.get(name, ())}))}:
            kept[m.file][IN_CRATE][m.qual] = only
    for root in resolver.root_of.values():
        libs = {name: resolver.extern(root, name) for name in root.crate.deps}
        if named := {
            name: [f"{lib[1].qual}::"] for name, lib in sorted(libs.items()) if lib and lib[0] == "module" and lib[1].qual != name
        }:
            kept[root.file][OTHER_CRATES][root.qual] = named
    for file, names in kept.items():
        node = graph.get_node(f"{file}:{file.rsplit('/', 1)[-1]}:File")
        if node is not None:
            node.metadata = {
                **(node.metadata or {}),
                GIVES_OUT: {to: dict(sorted(by_module.items())) for to, by_module in sorted(names.items())},
            }
    note_variants(graph, st)


def note_variants(graph: KnowledgeGraph, st: _RepoState) -> None:
    for item in st.items.values():
        enum = graph.get_node(item.node_id) if item.kind == "enum" and item.variants else None
        if enum is not None:
            enum.metadata = {**(enum.metadata or {}), VARIANTS: list(item.variants)}


def _with_all_below(root: Module) -> Iterator[Module]:
    seen, todo = {id(root)}, [root]
    while todo:
        module = todo.pop()
        yield module
        below = [
            m for name in module.children for m in module.named(name) if id(m) not in seen
        ]  # a file can be two modules, by ``#[path]``
        seen |= {id(m) for m in below}
        todo += below


def _by_name(names: _Names) -> dict[str, list[str]]:
    found: dict[str, set[str]] = defaultdict(set)
    for (name, _), targets in names.items():
        found[name] |= targets
    return {name: sorted(targets) for name, targets in sorted(found.items()) if targets}


def _given(
    graph: KnowledgeGraph,
    modules: list[Module],
    resolver: Resolver,
    seen_from: Callable[[Module], Module],
    of_other_crates: dict[int, _Module] | None = None,
) -> dict[int, _Module]:
    """By module: the names in it for who stands in the module ``seen_from`` it. Two modules can give out each other's names,
    ``pub use super::*``, so a glob is followed until no module gets a new one."""
    own = {id(m): _own(graph, m, None) for m in modules}
    shown = {id(m): _Module(_own(graph, m, seen_from(m)), defaultdict(set)) for m in modules}
    globs: dict[int, list[_Module]] = defaultdict(list)
    hidden: dict[int, set[tuple[str, str]]] = {}  # names that a glob does not bring in: the module has one of its own
    variants: dict[int, _Names] = defaultdict(lambda: defaultdict(set))
    for m in modules:
        named, there = shown[id(m)].given, seen_from(m)
        hidden[id(m)] = {*own[id(m)]}
        for use in m.uses:
            if use.glob:
                for target in _targets(resolver, use, "type") if use.visible_from(there) else ():
                    if target[0] == "module" and id(target[1]) in own:
                        others = shown if of_other_crates is None or target[1].crate is m.crate else of_other_crates
                        globs[id(m)].append(others[id(target[1])])
                    elif target[0] == "item" and target[1].kind == "enum":
                        for name in target[1].variants:
                            variants[id(m)][name, "value"] |= {f"{path}::{name}" for path in _path_of(graph, target[1])}
                continue
            for kind, path in (found for target in _targets(resolver, use, "type", "value", "macro") for found in _paths(graph, target)):
                hidden[id(m)].add((use.name, kind))
                if use.name != "_" and use.visible_from(there) and path.removesuffix("::") != f"{m.qual}::{use.name}":
                    named[use.name, kind].add(path)
        for key, paths in shown[id(m)].own.items():  # ``#[macro_export]`` puts a macro into the crate's first module
            if key[1] == "macro":
                named[key] |= paths - {f"{m.qual}::{key[0]}!"}
    for key, names in variants.items():
        for name, paths in names.items():
            if name not in hidden[key]:
                shown[key].given[name] |= paths
    grows = True
    while grows:
        grows = False
        for key, sources in globs.items():
            given = shown[key].given
            for name, paths in [entry for source in sources for names in source for entry in names.items()]:
                if name not in hidden[key] and not paths <= given[name]:
                    given[name] |= paths
                    grows = True
    return shown


def _targets(resolver: Resolver, use: Use, *spaces: str) -> list[tuple]:
    """What the path of a `use` is in each of these namespaces, and under each `cfg`."""
    found: list[tuple] = []

    def ask() -> None:
        for space in spaces:
            target = resolver.resolve(use.module, use.path, macro="!" if space == "macro" else "", ns="any" if space == "macro" else space)
            if target is not None and not any(
                target[0] == other[0] and target[1] is other[1] and target[2:] == other[2:] for other in found
            ):
                found.append(target)

    resolver.with_each_choice(ask)
    return found


def _own(graph: KnowledgeGraph, m: Module, seen_from: Module | None) -> _Names:
    """What is written in the module itself, and seen from there; all of it for None."""
    names: _Names = defaultdict(set)
    for written, items in m.items.items():
        for item in items:
            if item.kind == "macro":  # it has a path only where it is exported (reference, Path-based scope), or by a `use`
                is_seen = m.parent is None and m.crate.macro_exports.get(item.name) is item
            else:
                is_seen = item.scope is None or (seen_from is not None and item.module.lets_see(item.scope, seen_from))
            if seen_from is None or is_seen:
                names[written.rstrip("!"), _space(item)] |= _path_of(graph, item)
    for name, child in m.children.items():
        if seen_from is None or name in m.public_children or m.lets_see(m.child_scopes.get(name, ()), seen_from):
            names[name, "type"].add(f"{child.qual}::")
    return names


def _space(item: Item) -> str:
    return "type" if item.kind in _TYPE_KINDS else "macro" if item.kind == "macro" else "value"


def _path_of(graph: KnowledgeGraph, item: Item) -> set[str]:
    node = graph.get_node(item.node_id)
    return {node.qualified_name} if node is not None and node.qualified_name else set()


def _paths(graph: KnowledgeGraph, target: tuple) -> Iterator[tuple[str, str]]:
    """The namespace and the whole path of what a `use` leads to; nothing for what is in none of the project's crates."""
    if target[0] == "external":
        return
    if target[0] == "module":
        yield "type", f"{target[1].qual}::"
    elif target[0] == "variant":
        yield from (("value", f"{path}::{target[2]}") for path in _path_of(graph, target[1]))
    else:
        yield from ((_space(target[1]), path) for path in _path_of(graph, target[1]))
