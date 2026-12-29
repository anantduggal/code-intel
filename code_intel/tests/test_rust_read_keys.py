"""Compare the declarations the Rust tracer touches with what an update can invalidate."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping, ValuesView
from contextlib import contextmanager
from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.rust import Item, Module, Resolver, Use, of_a_module, of_a_type
from pipeline.languages.rust_calls import CallTracer
from pipeline.languages.rust_update import METHODS, TRAITS
from pipeline.what_was_read import Entry

pytest.importorskip("tree_sitter_rust")


class Observed(defaultdict[str, set[Entry]]):
    """Follow the file (or macro) being traced, even during a nested lookup with a private set of reads."""

    def __init__(self) -> None:
        super().__init__(set)
        self.owner = ""
        self.lookups: list[tuple[Module, str]] = []
        self.touched: dict[str, dict[Item | Module | Use, set[str]]] = defaultdict(lambda: defaultdict(set))
        self.names: dict[str, set[tuple[Module, str]]] = defaultdict(set)
        self.imports: dict[Entry, set[Entry]] = defaultdict(set)
        self.globs: dict[str, set[str]] = defaultdict(set)
        self.macro_users: dict[str, set[str]] = defaultdict(set)
        self.macro_imports: dict[str, set[Use]] = defaultdict(set)
        self.methods: dict[str, dict[Item, set[Entry]]] = defaultdict(lambda: defaultdict(set))
        self.rules: set[str] = set()
        self.heads: set[str] = set()

    def dependencies(self, tracer: CallTracer) -> None:
        # Walk the inverse of Kept._along_uses, from each name read to what can change it.
        self.heads = set(tracer.st.heads)
        self.rules = {path for path, head in tracer.st.heads.items() if head.rules}
        # A rule gets the caller's scope, even through another macro. Check each step against the
        # places actually recorded for Kept.also_read before crediting any import of the caller.
        for macro in self.touched.keys() & tracer.macro_users.keys():
            todo = [macro]
            while todo:
                via = todo.pop()
                for frame in tracer.macro_users.get(via, {}).values():
                    path = frame.caller.partition(":")[0]
                    places = tracer.macro_places.get(path, set())
                    if (via, tracer._place_of_names(frame)) not in places:
                        continue
                    if frame.caller not in self.macro_users[macro]:
                        self.macro_users[macro].add(frame.caller)
                        todo.append(frame.caller)
                    self.macro_imports[macro].update(frame.uses)
        for use in tracer.st.uses:
            dest = of_a_module(use.module)
            if use.glob:
                for target in tracer.res.targets_of(use):
                    if target[0] != "external":
                        source = target[1] if target[0] == "module" else target[1].module
                        self.globs[dest].add(of_a_module(source))
            else:
                self.imports[dest, use.name].update(tracer.res.stands_on(use))

    def expanded(self, path: str) -> set[Entry]:
        found = set(self[path])
        todo = list(found)
        while todo:
            entry = module, name = todo.pop()
            more = (self.imports.get(entry, set()) | {(other, name) for other in self.globs.get(module, ())}) - found
            found.update(more)
            todo.extend(more)
        return found

    def __getitem__(self, path: str) -> set[Entry]:
        self.owner = path
        return super().__getitem__(path)

    def missing(self) -> Iterator[str]:
        for path, queries in self.names.items():
            for module, name in queries:
                if (of_a_module(module.real), name) not in self[path]:
                    yield f"{path} looked up {module.qual}::{name}"
        for path, seen in self.touched.items():
            covered = self.expanded(path)
            for obj, attrs in seen.items():
                module = obj.module if isinstance(obj, (Item, Use)) else obj
                if module.file == path.partition(":")[0]:
                    continue
                where = of_a_module(module.real)
                if isinstance(obj, Module):
                    # Location, crate and gates are keys of the entire file (_Place.key, Records.stand_elsewhere).
                    if module.file not in self.heads:
                        yield f"{path} read {module.qual} with no recorded module location"
                    for attr in attrs:
                        if attr.startswith("name=") and (where, attr[5:]) not in covered:
                            yield f"{path} read {module.qual}::{attr[5:]}"
                    tables = attrs & {"uses", "children", "doubles", "child_scopes", "public_children", "own", "own_uses"}
                    if not tables or (where, TRAITS) in self[path]:
                        continue
                    yield f"{path} read {module.qual} {sorted(tables)}"
                elif isinstance(obj, Use):
                    if obj not in self.macro_imports[path] and covered.isdisjoint({(where, obj.name), (where, TRAITS)}):
                        yield f"{path} read use {module.qual}::{obj.name} {sorted(attrs)}"
                else:
                    # A change to macro rules invalidates all files. A macro also depends on its callers via Kept.also_read.
                    if obj.kind == "macro" and module.file in self.rules:
                        continue
                    if attrs == {"kind"} and obj.node_id in self.macro_users.get(path, ()):
                        continue
                    keys = {(where, obj.name), of_a_type(obj.owner or obj.name), (METHODS, obj.name)}
                    if attrs == {"name"}:
                        # Renaming a trait also changes the identity of each method declared by it.
                        keys.update(self.methods[path].get(obj, ()))
                    if obj.trait:
                        keys.add(of_a_type(obj.trait))
                    if attrs == {"kind"} or obj.kind == "trait":
                        keys.add((where, TRAITS))
                    if covered.isdisjoint(keys):
                        yield f"{path} read {obj.node_id} {sorted(attrs)}"


@contextmanager
def observe_reads() -> Iterator[list[Observed]]:
    """Collect independently of the production recorder. Check the result after removing all hooks."""
    observed: list[Observed] = []
    trace, lookup = CallTracer.run, Resolver._in_module
    extensions, link = CallTracer._extensions, CallTracer._link_type_uses

    def run(tracer: CallTracer) -> None:
        seen = Observed()
        observed.append(seen)
        tracer.reads_of = seen

        class Items(Mapping[str, list[Item]]):
            def __init__(self, module: Module, items: dict[str, list[Item]]) -> None:
                self.module, self.items_by_name = module, items

            def __len__(self) -> int:
                return len(self.items_by_name)

            def __iter__(self) -> Iterator[str]:
                seen.names[seen.owner].add((self.module, TRAITS))
                return iter(self.items_by_name)

            def values(self) -> ValuesView[list[Item]]:
                seen.names[seen.owner].add((self.module, TRAITS))
                return self.items_by_name.values()

            def __getitem__(self, name: str) -> list[Item]:
                # The item table is a defaultdict. Preserve the absence of a name on get().
                # macro_rules! names, even on a miss, are covered by Kept.has_other_macros.
                if not name.endswith("!") or self.module.file not in tracer.st.heads:
                    seen.touched[seen.owner][self.module].add("name=" + name)
                if name not in self.items_by_name:
                    raise KeyError(name)
                return self.items_by_name[name]

        def read(obj: Item | Module | Use, attr: str) -> object:
            if seen.owner:
                if seen.lookups:
                    # A name includes its re-exports and globs. _along_uses propagates changes to this outer key.
                    seen.names[seen.owner].add(seen.lookups[0])
                else:
                    if attr == "items" and isinstance(obj, Module):
                        return Items(obj, object.__getattribute__(obj, attr))
                    seen.touched[seen.owner][obj].add(attr)
            return object.__getattribute__(obj, attr)

        def in_module(res: Resolver, module: Module, name: str, requester: Module, *, macro: str, ns: str):
            seen.lookups.append((module, name))
            try:
                return (yield from lookup(res, module, name, requester, macro=macro, ns=ns))
            finally:
                seen.lookups.pop()

        def link_types(self: CallTracer) -> None:
            seen.owner = ""  # merging already-resolved links, after the last macro
            link(self)

        # This index is built once over the project. Its consumers query it by method name.
        class Methods(dict[str, list[tuple]]):
            def get(self, name, default=None):
                assert (METHODS, name) in seen[seen.owner]
                result = super().get(name, default)
                for trait, _ in result or ():
                    seen.methods[seen.owner][trait].add((METHODS, name))
                return result

        def index(self: CallTracer) -> Methods:
            owner, seen.owner = seen.owner, ""
            try:
                return Methods(extensions(self))
            finally:
                seen.owner = owner

        with pytest.MonkeyPatch.context() as patch:
            for cls in Item, Module, Use:
                patch.setattr(cls, "__getattribute__", read)
            patch.setattr(Resolver, "_in_module", in_module)
            patch.setattr(CallTracer, "_extensions", index)
            patch.setattr(CallTracer, "_link_type_uses", link_types)
            trace(tracer)
        seen.dependencies(tracer)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CallTracer, "run", run)
        yield observed


def test_cross_file_reads_have_keys(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "mod buyer; mod store; mod stock;\n",
        "src/stock.rs": "pub fn cost() -> u32 { 1 }\n",
        "src/store.rs": "pub use crate::stock::cost;\n",
        "src/buyer.rs": "pub fn buy() -> u32 { crate::store::cost() }\n",
    }
    with observe_reads() as observed:
        build_graph(tmp_path, files)
    (seen,) = observed
    assert not list(seen.missing())
    seen["src/buyer.rs"].remove(("src/lib.rs store", "cost"))
    assert any("cost" in error for error in seen.missing())
