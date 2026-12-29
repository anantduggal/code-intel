"""Rust: crates from Cargo manifests, the module tree from ``mod`` declarations, definitions from tree-sitter-rust.

Crates: every tracked ``Cargo.toml`` with a ``[package]`` gives its lib (``[lib]`` or ``src/lib.rs``), bins
(``src/main.rs``, ``src/bin/*``, ``[[bin]]``), and its tests/, examples/, benches/ and build script as crate roots.
Files are placed in the module tree by following ``mod x;`` from each root (``x.rs`` / ``x/mod.rs``, non-mod-rs
directories, ``#[path]``); a file no root reaches keeps a module path guessed from its location (metadata
``orphan``).

Graph model (ids follow the ``{path}:{symbol}:{kind}`` shape; in-file nesting is written with dots):

  Function   ``{path}:{name}:Function``; in an inline ``mod m {}`` ``{path}:m.{name}:Function``; a fn nested in a fn
             body ``{path}:{outer}.{name}:Function``; ``macro_rules!`` ``{path}:{name}!:Function`` (metadata macro)
  Method     ``{path}:{Type}.{name}:Method`` for ``impl Type``, ``{path}:<{Type} as {Trait}>.{name}:Method`` for
             ``impl Trait for Type``, ``{path}:{Trait}.{name}:Method`` for a trait's own (default or required)
             methods. DEFINES comes from the type or trait node when it is found in the crate.
  Class      struct, union;  Enum  enum;  Interface  trait;  TypeAlias  type;  Constant  const, static (associated
             consts of an impl: ``{Type}.{name}``)

Qualified names are Rust paths, ``{crate}::{module}::{item}`` (``{crate}::{module}::<{Type} as {Trait}>::{name}``
for trait-impl methods), so the symbol table's bare name is the item name. A second definition with the same id in
one file (``#[cfg(unix)]`` / ``#[cfg(windows)]`` twins) gets a ``#2`` suffix, the next ``#3``.
"""

from __future__ import annotations

import logging
import re
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Container, Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypeVar

from code_intel.constants import MAKES_SELF, EdgeType, NodeKind
from code_intel.dispatch import DISPATCHES, OTHERS_FIT
from code_intel.graph import nth_base
from code_intel.models import Edge, Node, Sealed
from pipeline import repo_files
from pipeline.languages.base import BaseLanguagePlugin
from pipeline.languages.engine import Grammar, LanguageSpec, text
from pipeline.languages.rust_cfg import Gates, can_hold_together, features_of
from pipeline.languages.rust_fields import field_id, one_line
from pipeline.languages.rust_unfold import Blank, InCall, Unfolder, definitions_in, without
from pipeline.languages.rust_update import Kept, named_paths, rules_in
from pipeline.source import read_source
from pipeline.symbol_names import DefinitionIds
from pipeline.what_was_read import Answers, Entry, Reads, Watched

if TYPE_CHECKING:
    from tree_sitter import Node as SyntaxNode
    from tree_sitter import Tree

    from pipeline.languages.rust_cargo import Cargo
    from pipeline.languages.rust_records import Declared, Head

logger = logging.getLogger(__name__)

SPEC = LanguageSpec(
    id="rust",
    extensions=frozenset({".rs"}),
    grammar_module="tree_sitter_rust",
    queries=(),
    default_excludes=("target/", "vendor/"),
)

_CFG_TEST = re.compile(r"cfg\s*\(\s*test\s*\)")
_MACRO_USE = re.compile(r"macro_use\b")
_MACRO_EXPORT = re.compile(r"macro_export\b")
_PROC_MACRO = re.compile(r"proc_macro(?:(_attribute)|_derive\s*\(\s*(\w+)\b.*\))?\s*\Z", re.DOTALL)
_TEST_ATTRS = re.compile(r"^(?:[\w:]+::)?(?:test|bench|rstest|test_case|quickcheck)\b")
_SOURCE_CAP = 4000
#: The types of Rust's prelude that hold a value of another type, each as its owner (https://doc.rust-lang.org/std/prelude/#prelude-contents).
_OWNS = frozenset({"Option", "Result", "Box", "Vec"})

# item node type -> (NodeKind, internal kind)
_TYPE_ITEMS = {
    "struct_item": (NodeKind.CLASS, "struct"),
    "union_item": (NodeKind.CLASS, "union"),
    "enum_item": (NodeKind.ENUM, "enum"),
    "trait_item": (NodeKind.INTERFACE, "trait"),
    "type_item": (NodeKind.TYPE_ALIAS, "alias"),
}
_ITEM_TYPES = frozenset({
    "function_item", "function_signature_item", "struct_item", "union_item", "enum_item", "trait_item", "type_item",
    "const_item", "static_item", "macro_definition", "mod_item", "impl_item", "foreign_mod_item", "use_declaration",
    "extern_crate_declaration",
})
# the word that each of them has (Rust Reference, items)
_ITEM_WORD = re.compile(rb"\b(?:fn|struct|union|enum|trait|type|const|static|macro_rules|mod|impl|extern|use)\b")
_USE = re.compile(rb"\buse\b")


# -- crates and modules --------------------------------------------------------------------------------------------


@dataclass
class Crate:
    name: str  # the name paths use: lib name, bin name ('-' -> '_')
    package: str
    kind: str  # lib | bin | test | example | bench | build
    root: str  # graph path of the crate root file
    manifest_dir: str  # graph path of the package directory ("" at the repository root)
    deps: dict[str, str] = field(default_factory=dict)  # extern name -> package name
    macro_imports: list[tuple[str, set[str] | None]] = field(default_factory=list)  # #[macro_use] extern crate
    macro_exports: dict[str, Item] = field(default_factory=dict)
    std_prelude: bool = True
    features: dict[str, frozenset[str]] = field(default_factory=dict)  # each feature of the package -> those that it turns on
    reads: Reads = field(default_factory=Reads, repr=False)  # what is looked up of its declarations, one for all crates of the project


@dataclass(eq=False)
class Module(metaclass=Sealed):
    crate: Crate
    path: tuple[str, ...]  # segments below the crate root
    file: str  # graph path of the file holding the module (its own file, or the file of an inline block)
    parent: Module | None = None
    children: dict[str, Module] = field(default_factory=dict)
    inline: bool = False
    items: dict[str, list[Item]] = field(default_factory=lambda: defaultdict(list))
    cfg: tuple[str, ...] = ()  # cfg(...) gates on the `mod` declarations that lead here
    uses: list[Use] = field(default_factory=list)  # module-level `use` bindings (incl. `pub use` re-exports)
    macro_use: bool = False  # declared `#[macro_use] mod x`: its macros stay visible after the declaration
    public_children: set[str] = field(default_factory=set)  # visibility belongs to the binding, not the file
    child_scopes: dict[str, tuple[str, ...]] = field(default_factory=dict)  # of each `mod x` that is not `pub`: the module that sees it
    child_scope_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)  # written restrictions, before resolving their path
    within: Module | None = None  # of the items in a block of a function: what stands around them (`inside_block`)
    own: dict[str, list[Item]] = field(default_factory=dict)  # those items
    own_uses: list[Use] = field(default_factory=list)  # and the `use`s beside them
    gates: tuple[str, ...] = ()  # the `cfg`s of its declaration and of its file
    doubles: dict[str, list[Module]] = field(default_factory=dict)  # name -> the modules declared under it beside the one in `children`
    is_shared: bool = False  # its file has a further `mod` line, often in another crate; ``crate`` and ``path`` are of the first

    def named(self, name: str) -> list[Module]:
        """The modules declared in this one under a name: more than one where a `cfg` picks the file."""
        return [self.children[name], *self.doubles.get(name, ())] if name in self.children else []

    @property
    def qual(self) -> str:
        return "::".join((self.crate.name, *self.path))

    @property
    def real(self) -> Module:
        return self if self.within is None else self.within.real

    def inside_block(self) -> Module:
        """The module in which the items of a block in a function look up their names: the block's items and `use`s first, then this one. It has no
        name, so `self`, `super` and `crate` mean here what they mean in this one (Rust Reference, scopes of names: item scopes)."""
        return replace(self, within=self, own=defaultdict(list), own_uses=[])

    def lets_see(self, scope: tuple[str, ...], requester: Module) -> bool:
        """Whether ``requester`` stands in the module ``scope`` of this crate, or below it."""
        return requester.crate is self.crate and requester.path[:len(scope)] == scope


@dataclass(eq=False)
class Use(metaclass=Sealed):
    """One binding of a ``use`` tree: ``use a::{b::C as D, e::*}`` -> (D, a::b::C), (*, a::e)."""

    name: str  # the local name ("*" for a glob, "_" for an anonymous import)
    path: tuple[str, ...]  # segments; a leading "" is a global path (``::serde``)
    glob: bool
    module: Module  # the scope it is resolved in
    file: str  # graph path of the file it is written in
    line: int
    #: ("module", Module) | ("item", Item) | ("variant", Item, name) | ("external", segs), and what else it is under another `cfg`: `Resolver.targets_of`
    targets: list[tuple] | None = None
    public: bool = False  # `pub use`: a re-export (a library's public API, dead-code roots)
    scope: tuple[str, ...] | None = None  # restricted visibility, relative to the crate root
    block: tuple[int, int] | None = None  # in a function: the bytes of the block it is written in, where it holds
    gates: tuple[str, ...] = ()  # the `cfg`s of its attributes

    def visible_from(self, requester: Module) -> bool:
        # Rust Reference, items.use.visibility and vis.access: a private binding is visible in the
        # defining module and its descendants. pub(in ...) moves that boundary to an ancestor.
        if self.public:
            return True
        return self.module.lets_see(self.scope if self.scope is not None else self.module.path, requester)


def said_twice(given: Iterable[tuple[Module, str | None] | None]) -> bool:
    """Whether what several `cfg`s give is not one type by its text and the module that this is read in."""
    return len({(id(one[0]), one[1]) if one is not None else None for one in given}) > 1


Borrows = tuple[bool, ...]


@dataclass(eq=False)  # one is no other, however alike
class Item(metaclass=Sealed):
    name: str
    kind: str  # fn | struct | union | enum | trait | alias | const | static | macro | method | assoc_const
    node_id: str
    module: Module
    owner: str | None = None  # self type (impl members) or trait name (trait members)
    trait: str | None = None  # trait name, for members of `impl Trait for Type`
    members: dict[str, list[Item]] = field(default_factory=lambda: defaultdict(list))  # types/traits: assoc items
    traits: list[Item] = field(default_factory=list)  # types: module traits implemented for it
    owner_item: Item | None = None  # impl/trait members: the resolved self type or trait
    other_owners: list[Item] = field(default_factory=list)  # impl members: what the self type is under another `cfg`
    gates: tuple[str, ...] = ()  # the `cfg`s of its attributes
    # signature data for call resolution (L3); type texts are resolved in `module`
    ret: str | None = None  # return type text
    call_slots: tuple[str | None, ...] = ()  # own type parameters in declaration order, None for a const slot
    params: list[tuple[str | None, str | None]] = field(default_factory=list)  # (binding name, type text)
    generics: dict[str, list[str]] = field(default_factory=dict)  # type parameter -> bound texts (impl + own)
    fields: dict[str, str] = field(default_factory=dict)  # structs: field (or tuple index) -> type text
    supertraits: list[str] = field(default_factory=list)  # traits: bound texts after `trait T:`
    deref: tuple[Module, str] | None = None  # types with `impl Deref`: (impl module, Target type text)
    either: set[str] = field(default_factory=set)  # types: the fields, the `type X = ..` of impls, and "*" for the `Deref`, that are two types
    alias_of: str | None = None  # type aliases: the aliased type text
    self_text: str | None = None  # impl members: the impl's self type text (``Foo<U>``)
    variants: dict[str, dict[str, str]] = field(default_factory=dict)  # enums: variant -> field (or index) -> type
    assoc: dict[str, tuple[Module, str]] = field(default_factory=dict)  # impl `type X = T;` -> (impl module, text)
    impl_trait: Item | None = None
    owner_by_name: bool = False  # methods: nothing leads from their impl to the type; it is the only one of its name in the crate
    trait_path: tuple[str, ...] | None = None  # methods of an impl of a trait: the trait as it is written there
    receiver: Borrows | None = None  # methods: () for `self`, (False,) for `&self`; None for `self: Pin<..>` and without a self
    trait_impls: dict[int, set[Borrows]] = field(default_factory=dict)  # types: the id of a trait in `traits` -> for `T`, `&T`, `&mut T`
    blanket_members: dict[str, Item] | None = None  # methods from the same impl of a trait for a type parameter
    await_output: tuple[Module, str] | None = None
    for_outside: bool = False  # traits: one of its impls is for a type of another crate or for a type parameter
    assoc_bounds: dict[str, list[str]] = field(default_factory=dict)  # traits: `type X: B + C;` -> bound texts
    scope: tuple[str, ...] | None = None  # not `pub`: the module that sees it, with all below, relative to the crate root
    scope_path: tuple[str, ...] = ()  # the written restriction, interpreted at each placement of a shared file
    maybe_pub: bool = False  # a macro writes it, or gets its words, and nobody says whether it has a `pub` then
    ext_key: str | None = None  # methods of impls on types outside the workspace: their key in st.ext_impls
    is_macro: bool = False  # functions of a crate of macros: `#[proc_macro]`, `#[proc_macro_attribute]`, `#[proc_macro_derive(..)]`
    around: tuple[tuple[str, tuple[str, ...]], ...] = ()  # functions and methods: (kind, attributes) of each impl and mod around
    block: tuple[str, tuple[str, ...]] | None = None  # functions of an `extern "abi"` block: the abi, the types it declares
    holds: tuple[int, int] | None = None  # what a function declares: the bytes of the block it stands in, where its name holds
    behind: int = 0  # and a macro there: only behind its own end (Rust Reference, textual scope)
    inner_attributes: list[tuple[str, int]] = field(default_factory=list)  # types: (attribute, line) of each on a field or a variant
    part_gates: dict[str, list[tuple[str, ...]]] = field(default_factory=dict)  # each declaration of a field or variant under cfg


def _noted(name: str) -> property:
    """What other declarations put into an item, its members, its traits, or what it belongs to: who reads it has asked for all that its type says (`of_a_type`)."""

    def get(item: Item) -> object:
        item.module.crate.reads.now.add(("", item.owner or item.name))  # `of_a_type`: it is asked very often
        return item.__dict__[name]

    def put(item: Item, value: object) -> None:
        vars(item)[name] = value

    return property(get, put)


def of_a_type(name: str) -> Entry:
    """The entry of the types and traits with this last name, of the project or of another crate: their members and impls."""
    return "", name


def of_a_module(module: Module) -> str:
    """The first part of the entry of a name in a module."""
    return f"{module.crate.root} {'::'.join(module.path)}"


for _link in ("members", "traits", "owner_item", "other_owners", "deref", "either", "assoc", "impl_trait", "trait_impls", "await_output", "for_outside"):
    setattr(Item, _link, _noted(_link))


Resolved = (tuple[Literal["module"], Module] | tuple[Literal["item"], Item]
            | tuple[Literal["variant"], Item, str] | tuple[Literal["external"], tuple[str, ...]])


@dataclass
class RustFile:
    path: str  # graph path
    abs_path: Path
    rel: str  # repository-relative path
    module: Module | None = None
    mod_rs: bool = True
    orphan: bool = False
    is_test: bool = False
    blanks: list[Blank] = field(default_factory=list)  # what is taken out of its text, so that the items in macro calls stand like the others
    in_calls: list[InCall] = field(default_factory=list)  # those items

    def gates_at(self, byte: int) -> tuple[str, ...]:
        """The `cfg`s that a macro call puts on the item there."""
        return tuple(gate for call in self.in_calls if call.start <= byte < call.end for gate in call.gates)

    def macro_at(self, byte: int) -> str | None:
        """The macro that gets the item there: of a call in a call the inner one."""
        return next((call.macro for call in reversed(self.in_calls) if call.start <= byte < call.end), None)

    def read(self) -> bytes:
        return without(read_source(self.abs_path), self.blanks)


_ONE_BORROW = re.compile(r"\s*&\s*(?:'\w+\s*)?(mut\b)?")


def borrows(text: str | None) -> Borrows:
    """The references in front of a type, a `self` or an expression's operator, the outer one first: `&'a mut T` is (True,), True for `mut`."""
    found, at = [], 0
    while m := _ONE_BORROW.match(text or "", at):
        found.append(m[1] is not None)
        at = m.end()
    return tuple(found)


def _gates(attributes: Iterable[str]) -> tuple[str, ...]:
    """The build conditions of the attributes, including cfgs applied by cfg_attr."""
    out = []
    for attribute in attributes:
        if re.match(r"cfg\s*\(", attribute):
            out.append(attribute)
        elif (conditional := re.fullmatch(r"cfg_attr\s*\((.*)\)", attribute, re.DOTALL)) is not None:
            parts = _args(conditional[1])
            if len(parts) > 1 and (gates := _gates(parts[1:])):
                out.append(f"cfg(any(not({parts[0]}), all({', '.join(gates)})))")
    return tuple(out)


def _any(test: Callable[[str], object], texts: Iterable[str]) -> bool:
    """Whether ``test`` (a pattern's match, search or fullmatch) accepts one of ``texts``: an attribute or cfg check."""
    return any(test(t) for t in texts)


def _norm(s: str) -> str:
    """Type/trait text for an id: whitespace collapsed, '::' written as '.' (ids are split on ':')."""
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s*::\s*", ".", s)
    return re.sub(r"\s*([<>(),&\[\];])\s*", r"\1", s).replace(":", ".")


def _crate_ident(name: str) -> str:
    return name.replace("-", "_")


def _dep_table(table: dict, workspace_deps: dict) -> dict[str, str]:
    out = {}
    for key, spec in (table or {}).items():
        pkg = key
        if isinstance(spec, dict):
            if spec.get("workspace") and isinstance(workspace_deps.get(key), dict):
                pkg = workspace_deps[key].get("package", key)
            pkg = spec.get("package", pkg)
        out[_crate_ident(key)] = pkg
    return out


def discover_crates(manifests: dict[str, dict], files: set[str]) -> list[Crate]:
    """Crates of every package manifest (``{manifest dir: parsed Cargo.toml}``), roots that exist in ``files``.

    Order: lib, bins, build script, tests, examples, benches; packages in path order. A file reachable from two
    crates keeps the first.
    """
    workspace_deps: dict = {}
    for data in manifests.values():
        ws = data.get("workspace")
        if isinstance(ws, dict) and isinstance(ws.get("dependencies"), dict):
            workspace_deps.update(ws["dependencies"])
    crates: list[Crate] = []
    for mdir in sorted(manifests):
        data = manifests[mdir]
        pkg = data.get("package")
        if not isinstance(pkg, dict) or not isinstance(pkg.get("name"), str):
            continue
        pname = pkg["name"]
        prefix = f"{mdir}/" if mdir else ""
        deps: dict[str, str] = {}
        for section in ("dependencies", "dev-dependencies", "build-dependencies"):
            deps.update(_dep_table(data.get(section), workspace_deps))
        for target in (data.get("target") or {}).values():
            if isinstance(target, dict):
                for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                    deps.update(_dep_table(target.get(section), workspace_deps))

        features = features_of(data.get("features"))

        def add(name: str, kind: str, rel_root: str, prefix=prefix, pname=pname, mdir=mdir, deps=deps, features=features) -> None:
            root = _normpath(prefix + rel_root)
            if root in files and not any(c.root == root for c in crates):
                crates.append(Crate(_crate_ident(name), pname, kind, root, mdir, dict(deps), features=features))

        lib = data.get("lib") if isinstance(data.get("lib"), dict) else {}
        lib_name = lib.get("name", pname)
        add(lib_name, "lib", lib.get("path", "src/lib.rs"))
        lib_crate = next((c for c in crates if c.package == pname and c.kind == "lib"), None)
        if lib_crate is not None:
            deps[lib_crate.name] = pname  # bins, tests, examples and benches see their own package's lib
        for b in data.get("bin") or []:
            if isinstance(b, dict) and b.get("name"):
                add(b["name"], "bin", b.get("path") or f"src/bin/{b['name']}.rs")
                add(b["name"], "bin", f"src/bin/{b['name']}/main.rs")
        add(pname, "bin", "src/main.rs")
        build = pkg.get("build")
        add("build_script_build", "build", build if isinstance(build, str) else "build.rs")
        for section, kind, folder in (("test", "test", "tests"), ("example", "example", "examples"),
                                      ("bench", "bench", "benches")):
            for t in data.get(section) or []:
                if isinstance(t, dict) and t.get("name"):
                    add(t["name"], kind, t.get("path") or f"{folder}/{t['name']}.rs")
        auto_bins = sorted(f for f in files if f.startswith(prefix + "src/bin/"))
        for f in auto_bins:
            rest = f[len(prefix + "src/bin/"):]
            if rest.endswith(".rs") and "/" not in rest:
                add(rest[:-3], "bin", f"src/bin/{rest}")
            elif rest.count("/") == 1 and rest.endswith("/main.rs"):
                add(rest.split("/")[0], "bin", f"src/bin/{rest}")
        for kind, folder in (("test", "tests"), ("example", "examples"), ("bench", "benches")):
            for f in sorted(x for x in files if x.startswith(f"{prefix}{folder}/")):
                rest = f[len(f"{prefix}{folder}/"):]
                if rest.endswith(".rs") and "/" not in rest:
                    add(rest[:-3], kind, f"{folder}/{rest}")
                elif rest.count("/") == 1 and rest.endswith("/main.rs"):
                    add(rest.split("/")[0], kind, f"{folder}/{rest}")
    return crates


# -- the plug-in ---------------------------------------------------------------------------------------------------


@dataclass
class MacroAttribute(metaclass=Sealed):
    """A name in `#[name]` or `#[derive(name)]`, and what the attribute stands on: a node, or the type of an `impl` by its path."""

    on: str | tuple[str, ...]
    module: Module
    path: str
    line: int
    at: int


@dataclass(frozen=True)
class _Block(metaclass=Sealed):
    """An `impl` block, or the body of a trait. Of the things that a name in its head means under several `cfg`s, those count that some
    build has together with it."""

    module: Module
    gates: tuple[str, ...] = ()  # the `cfg`s that it stands under, written on it and around it
    is_test: bool = False
    head: str = field(default="", compare=False)  # an impl's: the type that it is for, as it is written
    generics: dict[str, list[str]] = field(default_factory=dict, compare=False)  # an impl's own type parameters -> their bounds

    @property
    def asker(self) -> tuple[Crate | None, str, tuple[str, ...]]:
        return self.module.crate if self.is_test else None, self.module.crate.package, self.gates


@dataclass(frozen=True)
class ForAParameter(metaclass=Sealed):
    """`impl<T: Named> Tag for T`, or `for &T`: the trait's path, the bounds of T, and the methods that stand in it."""

    module: Module
    trait: tuple[str, ...]
    bounds: list[str]
    members: dict[str, Item]


@dataclass
class _RepoState:
    cargo: Cargo | None = None
    files: dict[str, RustFile] = field(default_factory=dict)  # graph path -> file
    reads: Reads = field(default_factory=Reads)  # what is looked up of the declarations
    heads: dict[str, Head] = field(default_factory=dict)  # graph path -> what the text of the file says alone
    crates: list[Crate] = field(default_factory=list)
    modules: dict[str, Module] = field(default_factory=dict)  # graph path of a module's own file -> module
    items: dict[str, Item] = field(default_factory=dict)  # node id -> item
    # impl members: (node id, the impl, self type name, self type path, trait path or None)
    impl_links: list[tuple[str, _Block, str, tuple[str, ...] | None, tuple[str, ...] | None]] = field(default_factory=list)
    impls: list[tuple[_Block, tuple[str, ...] | None, tuple[str, ...] | None, Borrows]] = field(default_factory=list)  # the last: `for &T`
    blankets: list[ForAParameter] = field(default_factory=list)  # `impl<T: Named> Tag for T`
    uses: list[Use] = field(default_factory=list)  # every binding, module- and function-level
    bodies: dict[str, list[tuple[str, int, int]]] = field(default_factory=lambda: defaultdict(list))  # path -> callers
    derefs: list[tuple[_Block, tuple[str, ...] | None, str, str]] = field(default_factory=list)
    update: Kept | None = None  # what this update leaves as it was
    unsure_methods: dict[str, str] = field(default_factory=dict)  # methods that a call without a link may mean: why (rust_unplaced.py)
    fn_items: dict[str, list[Item]] = field(default_factory=lambda: defaultdict(list))  # fn node id -> what its body declares
    resolver: Resolver | None = None
    assoc_links: list[tuple[_Block, tuple[str, ...] | None, str, tuple[str, ...] | None, str, str]] = field(default_factory=list)
    # workspace methods on types outside it (`impl SinkError for io::Error`): self type's last segment -> name -> items
    ext_impls: dict[str, dict[str, list[Item]]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(list)))
    fn_uses: dict[str, list[Use]] = field(default_factory=lambda: defaultdict(list))  # fn node id -> its body's uses
    # name -> (crate root, rules, generates a test, row separator of a table macro or None)
    fn_macros: dict[str, list[tuple[str, list, bool, str | None]]] = field(default_factory=dict)
    macro_attributes: dict[str, list[MacroAttribute]] = field(default_factory=lambda: defaultdict(list))  # by file
    macro_defs: list[tuple[str, int]] = field(default_factory=list)  # (macro node id, start byte): bodies walked in L3
    item_macros: dict[tuple[str, int], tuple[str, Module, bool]] = field(default_factory=dict)  # macro call in no function -> file, module, is a test
    in_item_macros: set[str] = field(default_factory=set)  # their words, `deref_to!(Id, Cart)`, and those of a macro with `Deref` in it: an impl


class _Texts:
    """The files that are read, each when it is asked for: its tree and text with the items of its macro calls in the open. ``at_once``: those that
    changed; ``definitions``: of the macros that the others write, which say how such a call is read."""

    def __init__(self, parse: Callable[[bytes], Tree], places: dict[str, Path], at_once: list[str], definitions: dict[str, list]) -> None:
        self._parse, self._places = parse, places
        self.written: dict[str, bytes] = {}
        self._trees: dict[str, Tree] = {}
        for path in at_once:
            self._read(path)
        self.definitions = {path: definitions_in(self._trees[path].root_node) if path in self._trees else definitions.get(path, []) for path in places}
        self._unfolder = Unfolder(parse, self.definitions)
        self._open: dict[str, tuple[SyntaxNode, bytes]] = {}

    def _read(self, path: str) -> None:
        try:
            self.written[path] = read_source(self._places[path])
        except OSError:
            return
        self._trees[path] = self._parse(self.written[path])

    def of(self, path: str, rf: RustFile | None = None) -> tuple[SyntaxNode, bytes]:
        """``rf``: to be told what is taken out of the text."""
        if path not in self._open:
            if path not in self._trees:
                self._read(path)
            source, tree, blanks, in_calls = self._unfolder.unfold(path, self.written[path], self._trees.pop(path))
            self._open[path] = tree.root_node, source
            if rf is not None:
                rf.blanks, rf.in_calls = blanks, in_calls
        return self._open[path]

    def take(self, path: str) -> tuple[SyntaxNode, bytes]:
        """The last reader gets the opened file. Earlier passes no longer need either text."""
        opened = self.of(path)
        del self._open[path], self.written[path]
        return opened


class RustPlugin(BaseLanguagePlugin):
    id = "rust"
    display_name = "Rust"
    extensions = SPEC.extensions
    maturity = "L3"
    grammar_module = SPEC.grammar_module
    import_statements = frozenset({"use_declaration"})

    def __init__(self) -> None:
        self._grammar = Grammar(SPEC)
        self._repos: dict[str, _RepoState] = {}

    def owns(self, rel_path: str) -> bool:
        p = PurePosixPath(rel_path)
        if p.suffix != ".rs":
            return False
        return not (p.parts[0] in ("target", "vendor") if len(p.parts) > 1 else False)

    def state(self, ctx) -> _RepoState:
        return self._repos.setdefault(f"{ctx.name}\0{ctx.root}", _RepoState())

    # -- parse ---------------------------------------------------------------------------------------------------
    def parse(self, graph, symtab, ctx):
        st = self.state(ctx)
        mount = ctx.mount
        file_nodes = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE
                      and n.file_path.startswith(mount)}
        rs = sorted(p for p in file_nodes if self.owns(p[len(mount):]))
        if not rs:
            return graph
        ctx.log(f"Parsing {len(rs)} Rust files...")
        rel_files = {p[len(mount):] for p in file_nodes}
        manifests: dict[str, dict] = {}
        from pipeline.languages.rust_cargo import Cargo, is_manifest  # only a Rust project needs the crate reader

        st.cargo = Cargo(ctx.root, ctx.log)
        repo_files.look_for("Cargo.toml")
        for rel in sorted(filter(is_manifest, rel_files)):
            folder = rel.rpartition("/")[0]
            # A lock need not be part of the walk. On an ordinary edit its prior answer carries over.
            if ctx.before is None:
                st.cargo.lock(ctx.root / folder)
            manifests[folder] = st.cargo.manifest(ctx.root / folder)[0]
        crates = discover_crates(manifests, {p[len(mount):] for p in rs})
        for c in crates:
            c.root, c.reads = mount + c.root, st.reads
        st.crates = crates
        from pipeline.languages.rust_records import digest_of  # a cycle: it holds the classes of this module

        st.update = Kept(ctx, [crate.root for crate in crates if crate.kind == "build"])
        texts = self._read_files(st, ctx, rs, mount)
        self._place_files(st, mount)
        macros = digest_of(repr([(path, head.rules, rf.module.crate.root) for path, head in st.heads.items() if head.rules and (rf := st.files[path]).module]))
        if (kept := st.update.fn_macros(macros)) is not None:
            st.fn_macros = kept
        else:
            self._collect_fn_macros(st, texts)
        for path in sorted(st.files):
            rf = st.files[path]
            declared = st.update.declared(rf, st, macros)
            if declared is None:
                root, source = texts.take(path)
                emit = partial(self._emit_file, rf=rf, fnode=file_nodes[path], root=root, source=source)
                declared = st.update.records.written(rf, st, macros, emit)
                del emit, root, source
            declared.put_into(graph, symtab, st)
        self._link_impls(graph, st)
        st.update.settle(st.heads, st)
        st.ext_impls = Watched(st.ext_impls, st.reads, of_a_type)
        orphans = sum(1 for f in st.files.values() if f.orphan)
        ctx.log(f"Parsed {len(st.files)} Rust files: {len(crates)} crates, {len(st.items)} definitions"
                + (f", {orphans} files outside every crate's module tree" if orphans else ""))
        return graph

    # -- calls ---------------------------------------------------------------------------------------------------
    def trace_calls(self, graph, symtab, ctx):
        """CALLS from every recorded body (pipeline/languages/rust_calls.py)."""
        st = self._repos.pop(f"{ctx.name}\0{ctx.root}", None)
        if st is None or not st.files or st.resolver is None:
            return graph
        from pipeline.languages.rust_calls import trace_calls

        try:
            stats = trace_calls(self, graph, st, ctx)
            ctx.log("Rust calls: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
            from pipeline.languages.rust_roots import mark_roots

            roots = mark_roots(graph, st, ctx.root)  # after the calls: functions and methods join dead code (decision 0060)
            ctx.log("Rust dead-code roots: " + ", ".join(f"{k} {v}" for k, v in sorted(roots.items())))
        finally:
            st.resolver = None  # the resolver points back to this state
        return graph

    # -- imports -------------------------------------------------------------------------------------------------
    def resolve_imports(self, graph, symtab, ctx):
        """IMPORTS: file -> the file defining each used item or module (re-exports followed to the definition);
        file -> one ExternalModule per external crate. Uses inside function bodies count for their file."""
        st = self.state(ctx)
        if not st.files:
            return graph
        res = st.resolver or Resolver(st)
        seen_edges: set[tuple[str, str]] = set()
        externals: set[str] = set()
        stats: dict[str, int] = defaultdict(int)
        read = st.update.changed if st.update is not None and st.update.says_the_same else None
        for use in st.uses:
            if read is not None and use.file not in read:
                continue
            targets = res.targets_of(use)
            src_id = f"{use.file}:{use.file.rsplit('/', 1)[-1]}:File"
            meta = {"language": "rust", "path": "::".join(use.path), "name": use.name, "line": use.line}
            if use.glob:
                meta["glob"] = True
            if not targets:
                stats["unresolved"] += 1
            for target in targets:
                if target[0] == "external":
                    crate = next((s for s in target[1] if s), "")
                    if not crate:
                        continue
                    ext_id = f"<external>:{crate}:ExternalModule"
                    if crate not in externals:
                        externals.add(crate)
                        graph.add_node(Node(id=ext_id, name=crate, kind=NodeKind.EXTERNAL_MODULE, file_path="<external>"))
                    key = (src_id, ext_id)
                    stats["external"] += 1
                else:
                    dst = res.target_file(target)
                    if dst is None or dst == use.file:
                        stats["same_file"] += 1
                        continue
                    key = (src_id, f"{dst}:{dst.rsplit('/', 1)[-1]}:File")
                    stats["first_party"] += 1
                if key not in seen_edges:
                    seen_edges.add(key)
                    graph.add_edge(Edge(source_id=key[0], target_id=key[1], type=EdgeType.IMPORTS, metadata=meta))
        from pipeline.languages.rust_given_out import note_names_given_out, note_variants  # it takes the module tree from here

        if read is None or st.update is None:
            note_names_given_out(graph, st, res)
        else:
            st.update.take_over_imports(graph)
            note_variants(graph, st)
        ctx.log("Rust imports: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items()))
                + f"; {len(seen_edges)} edges, {len(externals)} external crates")
        return graph

    # files ------------------------------------------------------------------------------------------------------
    def _read_files(self, st: _RepoState, ctx, paths: list[str], mount: str) -> _Texts:
        """The files and their heads: of those that did not change the kept ones, as long as the macros of the project are what they were."""
        from pipeline.languages.rust_records import Head  # a cycle: it holds the classes of this module

        assert st.update is not None
        kept, st.files, st.heads = st.update.kept_heads, {}, {}
        texts = _Texts(self._grammar.parse, {path: ctx.root / path[len(mount):] for path in paths}, [path for path in paths if path not in kept], {path: head.definitions for path, head in kept.items()})
        for path in paths:
            if path not in kept and path not in texts.written:  # it cannot be read
                continue
            rf = st.files[path] = RustFile(path, ctx.root / path[len(mount):], path[len(mount):])
            if path in kept:
                rf.blanks, rf.in_calls = [Blank(*each) for each in kept[path].blanks], [InCall(*each) for each in kept[path].in_calls]
                st.heads[path] = kept[path]
                continue
            root, source = texts.of(path, rf)
            st.heads[path] = Head(
                rules_in(source, root),
                texts.definitions[path],
                self._mod_decls(rf, root, source),
                [tuple(each) for each in rf.blanks],
                [tuple(each) for each in rf.in_calls],
                list(named_paths(texts.written[path])),
            )
        if kept and st.update.has_other_macros(st.heads):
            st.update.forget()
            return self._read_files(st, ctx, paths, mount)
        return texts

    # module tree ------------------------------------------------------------------------------------------------
    def _place_files(self, st: _RepoState, mount: str) -> None:
        for crate in st.crates:
            rf = st.files.get(crate.root)
            if rf is None or rf.module is not None:
                continue
            root = Module(crate, (), crate.root)
            rf.module, rf.mod_rs, rf.is_test = root, True, crate.kind in ("test", "bench")
            st.modules[crate.root] = root
            queue = [rf]
            while queue:
                cur = queue.pop(0)
                for name, path_attr, inline, cfg_test, cfgs, macro_use in st.heads[cur.path].modules:
                    child = self._child_file(st, cur, name, path_attr, inline)
                    if child is None:
                        continue
                    parent = self._inline_module(cur.module, tuple(inside for inside, _path in inline))
                    if child.module is not None:
                        # A test can include a library source again with #[path]. Bind it without parsing it twice.
                        parent.children.setdefault(name, child.module)
                        child.module.is_shared = True
                        continue
                    mod = Module(crate, (*parent.path, name), child.path, parent, cfg=(*parent.cfg, *cfgs),
                                 macro_use=macro_use, gates=cfgs)
                    if name in parent.children:
                        parent.doubles.setdefault(name, []).append(mod)
                    else:
                        parent.children[name] = mod
                    child.module = mod
                    child.mod_rs = path_attr is not None or child.path.endswith("/mod.rs")
                    child.is_test = cur.is_test or cfg_test
                    st.modules[child.path] = mod
                    queue.append(child)
        self._place_orphans(st, mount)

    @staticmethod
    def _orphan_crate(st: _RepoState, rf: RustFile, mount: str) -> Crate:
        """Prefer the nearest package's library, falling back to a file-local crate."""
        pkg = max((c for c in st.crates if rf.path.startswith(mount + c.manifest_dir + "/" if c.manifest_dir else mount)),
                  key=lambda c: (len(c.manifest_dir), c.kind == "lib"), default=None)
        return pkg or Crate(_crate_ident(PurePosixPath(rf.rel).parts[0]) if "/" in rf.rel else "crate", "", "lib",
                            rf.path, "")

    def _place_orphans(self, st: _RepoState, mount: str) -> None:
        """Give files outside every module tree a path in the nearest package."""
        for rf in st.files.values():
            if rf.module is not None:
                continue
            rf.orphan = True
            crate = self._orphan_crate(st, rf, mount)
            rel = rf.rel[len(crate.manifest_dir) + 1:] if crate.manifest_dir else rf.rel
            parts = list(PurePosixPath(rel).with_suffix("").parts)
            if parts and parts[0] in ("src", "tests", "examples", "benches"):
                rf.is_test = parts[0] in ("tests", "benches")
                parts = parts[1:]
            if parts and parts[-1] in ("mod", "lib", "main"):
                parts = parts[:-1]
            rf.module = Module(crate, tuple(_crate_ident(p) for p in parts), rf.path)
            rf.mod_rs = rf.path.endswith(("/mod.rs", "/lib.rs", "/main.rs")) or rf.path in ("mod.rs", "lib.rs", "main.rs")
            st.modules[rf.path] = rf.module

    def _mod_decls(self, rf: RustFile, root, source: bytes) -> list[
            tuple[str, str | None, tuple[tuple[str, str | None], ...], bool, tuple[str, ...], bool]]:
        """``mod x;`` declarations of a file: (name, #[path] value, enclosing inline modules with theirs, under
        cfg(test), cfgs, #[macro_use])."""
        out = []

        def scan(container, inline: tuple[tuple[str, str | None], ...], cfg_test: bool, cfgs: tuple[str, ...] = ()) -> None:
            attrs: list[str] = []
            for child in container.named_children:
                if child.type == "attribute_item":
                    attrs.append(text(child, source))
                    continue
                if child.type == "mod_item":
                    name_node = child.child_by_field_name("name")
                    if name_node is not None:
                        name = text(name_node, source)
                        attrs += [f"#[{gate}]" for gate in rf.gates_at(child.start_byte)]
                        test = cfg_test or any(re.search(r"cfg\s*\(\s*test\s*\)", a) for a in attrs)
                        path_attr = next((m.group(1) for a in attrs
                                          if (m := re.search(r'#\[\s*path\s*=\s*"([^"]+)"', a))), None)
                        gates = (*cfgs, *_gates(a[2:-1].strip() for a in attrs))
                        body = child.child_by_field_name("body")
                        if body is None:
                            out.append((name, path_attr, inline, test, gates,
                                        _any(_MACRO_USE.match, _macro_attrs(a[2:-1].strip() for a in attrs))))
                        else:
                            scan(body, (*inline, (name, path_attr)), test, gates)
                if child.type not in ("line_comment", "block_comment"):
                    attrs = []

        scan(root, (), False)
        return out

    def _collect_fn_macros(self, st: _RepoState, texts: _Texts) -> None:
        """``macro_rules!`` whose rule expands to ``fn $x`` with ``$x:ident`` as one comma-separated argument."""
        defs = []
        for path, rf in st.files.items():
            if rf.module is None or not st.heads[path].rules:
                continue
            root, src = texts.of(path)
            stack = [root]
            while stack:
                n = stack.pop()
                if n.type == "macro_definition":
                    defs.append((n, src, rf.module.crate.root))
                    continue
                if n.type in ("source_file", "declaration_list", "mod_item"):
                    stack.extend(n.named_children)
        generators: set[str] = set()
        for _round in range(4):  # a macro that forwards to a generator generates too
            found_any = False
            for n, src, _crate_root in defs:
                name_node = n.child_by_field_name("name")
                if name_node is None or text(name_node, src) in generators:
                    continue
                if _fn_template(n, src, frozenset(generators)) is not None:
                    generators.add(text(name_node, src))
                    found_any = True
            if not found_any:
                break
        for n, src, crate_root in defs:
            name_node = n.child_by_field_name("name")
            found = _fn_template(n, src, frozenset(generators)) if name_node is not None else None
            if found is not None:
                st.fn_macros.setdefault(text(name_node, src), []).append((crate_root, *found))

    def _child_file(self, st: _RepoState, cur: RustFile, name: str, path_attr: str | None,
                    inline: tuple[tuple[str, str | None], ...]) -> RustFile | None:
        """The file of ``mod name;`` (Rust Reference, the path attribute). An inline module around it is a folder: the one
        its own #[path] names, else one of its name, in the folder of a file that is no mod.rs."""
        base = PurePosixPath(cur.path).parent
        own = "" if cur.mod_rs else PurePosixPath(cur.path).stem
        for inside, folder in inline:
            base = base / folder if folder is not None else base / own / inside
            own = ""
        if path_attr is not None:
            cands = [str(base / path_attr)]
        else:
            cands = [str(base / own / f"{name}.rs"), str(base / own / name / "mod.rs")]
        for c in cands:
            c = _normpath(c)
            if c in st.files:
                return st.files[c]
        return None

    def _inline_module(self, module: Module, inline: tuple[str, ...]) -> Module:
        for name in inline:
            nxt = next((declared for declared in module.named(name) if declared.inline), None)
            if nxt is None:
                nxt = Module(module.crate, (*module.path, name), module.file, module, inline=True)
                if name in module.children:  # a file of that name under another `cfg`
                    module.doubles.setdefault(name, []).append(nxt)
                else:
                    module.children[name] = nxt
            module = nxt
        return module

    # definitions ------------------------------------------------------------------------------------------------
    def _emit_file(self, into: Declared, rf: RustFile, fnode: Node, root, source: bytes) -> None:
        assert rf.module is not None  # _place_files assigns even orphans a module
        emitter = _Emitter(self, into, into, into.st, rf, fnode, source)
        if rf.path == rf.module.crate.root:
            rf.module.crate.std_prelude = not any(
                re.fullmatch(r"#!\[\s*no_implicit_prelude\s*\]", text(c, source))
                for c in root.named_children if c.type == "inner_attribute_item")
        emitter.file_cfg = list(_gates(text(c, source)[3:-1].strip() for c in root.named_children if c.type == "inner_attribute_item"))
        rf.module.gates = (*rf.module.gates, *emitter.file_cfg)
        emitter.items(root, rf.module, prefix="", parent_id=fnode.id, is_test=rf.is_test)

    def _link_impls(self, graph, st: _RepoState) -> None:
        """Resolve each impl's self type and trait by path; DEFINES from the type when the workspace defines it, else
        from the file. Records each type's associated items and implemented traits (method lookup in L3)."""
        res = Resolver(st)
        st.resolver = res
        by_crate: dict[str, dict[str, list[Item]]] = defaultdict(lambda: defaultdict(list))
        for item in st.items.values():
            if item.kind in ("struct", "union", "enum", "trait", "alias"):
                by_crate[item.module.crate.root][item.name].append(item)
        for item in st.items.values():  # trait members belong to their trait
            if item.kind in ("method", "assoc_const") and item.owner_item is not None:
                item.owner_item.members[item.name].append(item)
        cache: dict[tuple, list[Item]] = {}

        guessed: set[tuple[int, int]] = set()

        def type_items(block: _Block, path, name: str) -> list[Item]:
            """The type an impl is for, and what else it is under another `cfg` that the impl is built with."""
            module = block.module
            key = (id(module), block.gates, block.is_test, path, name)
            if key not in cache:
                res.ask_for(*block.asker)
                targets = res.every(module, path) if path else []
                found = [t[1] for t in targets if t[0] == "item" and t[1].kind in _TYPE_KINDS]
                # unresolved (no path, or a name the resolver cannot see): a same-name type of the crate. A path that
                # resolves outside the workspace (`impl Ext for io::Error`) must not fall back to the crate's own
                # `Error`: those methods belong to the external type (st.ext_impls)
                if not found and not any(t[0] == "external" for t in targets):
                    cands = by_crate[module.crate.root].get(name, [])
                    same = [c for c in cands if c.module is module]
                    found = same[:1] or (cands if len(cands) == 1 and cands[0].module.within is None else [])  # none of a function
                    guessed.update((id(module), id(item)) for item in found if item.module is not module)
                cache[key] = found
            return cache[key]

        # `impl Seek { .. }` stands in the crate that has Seek (Rust Reference, inherent implementations). Where no source and no `use` shows
        # one by that name, a macro writes it beside the impl: `seek!(pub enum Seek { .. })`.
        hidden: dict[tuple[int, str], Item] = {}
        for _method_id, block, self_type, self_path, trait_path in st.impl_links:
            name = self_type.split("<", 1)[0].rsplit(".", 1)[-1]
            if trait_path is None and self_path == (name,) and not type_items(block, self_path, name) and not res.every(block.module, (name,)):
                hidden.setdefault((id(block.module), name), Item(name, "struct", "", block.module))
        if hidden:
            for item in hidden.values():
                item.module.items[item.name].append(item)
            cache.clear()
            res = st.resolver = Resolver(st)

        for method_id, block, self_type, self_path, _trait_path in st.impl_links:
            name = self_type.split("<", 1)[0].rsplit(".", 1)[-1]
            owners = type_items(block, self_path, name)
            item = st.items.get(method_id)
            node = graph.get_node(method_id)
            parent = (owners[0].node_id if owners else "") or f"{node.file_path}:{node.file_path.rsplit('/', 1)[-1]}:File"
            graph.add_edge(Edge(source_id=parent, target_id=method_id, type=EdgeType.DEFINES))
            if owners and item is not None:
                item.owner_item, item.other_owners = owners[0], owners[1:]
                item.owner_by_name = (id(block.module), id(owners[0])) in guessed
                for owner in owners:
                    owner.members[item.name].append(item)
            if item is not None and not any(owner.node_id for owner in owners) and item.kind in ("method", "assoc_const") and name not in item.generics and re.match(r"\w+$", name):
                st.ext_impls[name][item.name].append(item)  # a workspace trait on a std type, or a type that no source shows
                item.ext_key = name
        for block, self_path, self_name, trait_path, name, target in st.assoc_links:
            for owner in type_items(block, self_path, self_name.split("<", 1)[0].rsplit(".", 1)[-1]):
                if said_twice((owner.assoc.setdefault(name, (block.module, target)), (block.module, target))):
                    owner.either.add(name)  # under another `cfg`, or by another trait
                # Rust Reference, await expressions. Future has a blanket IntoFuture impl with the same Output.
                if name == "Output" and trait_path:
                    res.ask_for(*block.asker)
                    trait = res.resolve(block.module, trait_path, ns="type")
                    if trait and trait[0] == "external":
                        path = trait[1]
                        if path[0] in ("std", "core") and path[1:] in (("future", "Future"), ("future", "IntoFuture")):
                            owner.await_output = block.module, target
        for block, self_path, self_name, target in st.derefs:
            for owner in type_items(block, self_path, self_name):
                if owner.deref is None:
                    owner.deref = (block.module, target)
                elif said_twice((owner.deref, (block.module, target))):
                    owner.either.add("*")
        for block, self_path, trait_path, borrowed in st.impls:
            res.ask_for(*block.asker)
            t = res.resolve(block.module, trait_path) if trait_path else None
            if t is None or t[0] != "item" or t[1].kind != "trait":
                continue
            owners = type_items(block, self_path, self_path[-1]) if self_path else []
            if not owners:
                t[1].for_outside = True
            for owner in owners:
                if t[1] not in owner.traits:
                    owner.traits.append(t[1])
                owner.trait_impls.setdefault(id(t[1]), set()).add(borrowed)
        self._heritage(graph, st, res, type_items)
        res.ask_for(None, "", ())

    def _heritage(self, graph, st: _RepoState, res: Resolver, type_items) -> None:
        """IMPLEMENTS from a type to each workspace trait it implements and from each impl method to the trait's
        declaration of it; EXTENDS from a trait to its workspace supertraits.

        A call through a generic or `dyn` receiver resolves to the trait's declaration (L3, as rust-analyzer does), so
        without these edges nothing links `Sink::matched` to the impls a signature change breaks, and an impl method
        looks uncalled. Impls of std or dependency traits (`Display`, `From`) have no declaration node: no edge.

        The declaration is marked: a call to it may run each impl (code_intel/dispatch.py). None is sure, a single one neither: a
        macro, an impl for a type parameter or another crate can add one, and the declaration's own body can run."""
        seen: set[tuple[str, str, EdgeType]] = set()

        def add(src: str | None, dst: str | None, etype: EdgeType, nth: int = 0) -> None:
            if src and dst and src != dst and (src, dst, etype) not in seen:
                seen.add((src, dst, etype))
                graph.add_edge(Edge(source_id=src, target_id=dst, type=etype, confidence=1.0,
                                    metadata={"language": "rust", "is_direct": True} | nth_base(nth)))

        traits: dict[tuple, Item | None] = {}

        def trait_of(block: _Block, path) -> Item | None:
            key = (id(block.module), block.gates, block.is_test, tuple(path or ()))
            if key not in traits:
                res.ask_for(*block.asker)
                t = res.resolve(block.module, tuple(path), ns="type") if path else None
                traits[key] = t[1] if t is not None and t[0] == "item" and t[1].kind == "trait" else None
            return traits[key]

        for block, self_path, trait_path, _borrowed in st.impls:
            tr = trait_of(block, trait_path)
            for owner in type_items(block, self_path, self_path[-1]) if self_path and tr is not None else ():
                add(owner.node_id, tr.node_id, EdgeType.IMPLEMENTS)
        for method_id, block, _self_type, _self_path, trait_path in st.impl_links:
            tr = trait_of(block, trait_path) if trait_path else None
            item = st.items.get(method_id)
            if item is not None and trait_path:
                item.trait_path = tuple(trait_path)
            if tr is None or item is None or item.kind not in ("method", "assoc_const"):
                continue
            item.impl_trait = tr
            decl = next((m for m in tr.members.get(item.name, ()) if m.kind == item.kind and m.owner_item is tr), None)
            if decl is not None:
                add(method_id, decl.node_id, EdgeType.IMPLEMENTS)
            if decl is not None and item.kind == "method":
                node = graph.get_node(decl.node_id)
                node.metadata = {**(node.metadata or {}), DISPATCHES: node.id, OTHERS_FIT: True}
        for item in st.items.values():
            if item.kind != "trait" or not item.supertraits:
                continue
            for nth, bound in enumerate(item.supertraits):
                path = re.sub(r"<.*", "", bound).strip().lstrip("?")
                if not re.fullmatch(r"(?:\w+::)*\w+", path) or path in ("Sized", "Send", "Sync", "Copy", "Clone"):
                    continue
                sup = trait_of(_Block(item.module), tuple(path.split("::")))
                if sup is not None:
                    add(item.node_id, sup.node_id, EdgeType.EXTENDS, nth)


def _normpath(p: str) -> str:
    parts: list[str] = []
    for part in p.split("/"):
        if part == "..":
            if parts:
                parts.pop()
        elif part not in (".", ""):
            parts.append(part)
    return "/".join(parts)


_LITERAL = re.compile(r'b?r(#*)"(?:.|\n)*?"\1|b?"(?:\\.|[^"\\])*"|b?\'(?:\\.|[^\\\'])\'')


def _split_top(s: str) -> list[tuple[int, str]]:
    """Split on top-level commas, skipping string and char literals: [(offset, part)]."""
    out, depth, start, i = [], 0, 0, 0
    while i < len(s):
        ch = s[i]
        if ch in "\"'rb":
            m = _LITERAL.match(s, i)
            if m and ((ch != "r" and ch != "b") or i == 0 or not (s[i - 1].isalnum() or s[i - 1] == "_")):
                i = m.end()
                continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append((start, s[start:i]))
            start = i + 1
        i += 1
    out.append((start, s[start:]))
    return out


def _args(s: str) -> list[str]:
    parts = [p.strip() for _off, p in _split_top(s)]
    while parts and not parts[-1]:  # trailing comma
        parts.pop()
    return parts


def _macros_named(attributes) -> Iterator[tuple[str, int, int]]:
    """The path of each macro that `#[path(..)]` or `#[derive(path, ..)]` names, `cfg_attr` or not, with its line and its first byte."""
    for attribute in attributes:
        path = next((child for child in attribute.named_children if not child.is_extra), None)
        if path is None:
            continue
        given = attribute.child_by_field_name("arguments")
        yield from _macros_in([*_leaves(path), *([given] if given is not None else [])])


def _macros_in(tokens: list) -> Iterator[tuple[str, int, int]]:
    """The same of the tokens of one attribute."""
    given = tokens[-1] if tokens and tokens[-1].type == "token_tree" else None
    names = tokens[:-1] if given is not None else tokens
    path = "".join((token.text or b"").decode("utf-8", "replace") for token in names)
    if path not in ("derive", "cfg_attr") or given is None:
        if names and re.fullmatch(r"[\w:]+", path):
            yield path, names[-1].start_point[0] + 1, names[0].start_byte
        return
    parts: list[list] = [[]]
    for token in given.children[1:-1]:
        if token.type == ",":
            parts.append([])
        elif not token.is_extra:
            parts[-1].append(token)
    for part in parts if path == "derive" else parts[1:]:
        yield from _macros_in(part)


def _leaves(node) -> list:
    if node.is_extra:
        return []
    return [leaf for child in node.children for leaf in _leaves(child)] if node.children else [node]


def _macro_attrs(attrs: Iterable[str]) -> Iterable[str]:
    """Keep macro bindings under every build condition, including nested cfg_attr lists."""
    pending = list(attrs)
    pending.reverse()
    while pending:
        attr = pending.pop()
        condition = re.fullmatch(r"cfg_attr\s*\((.*)\)", attr, re.S)
        if condition:
            pending.extend(reversed(_args(condition[1])[1:]))
        else:
            yield attr


def _signature_tokens(definition, args: list[str], *, attributes: bool = False) -> bytes | None:
    """Rust Reference, macros by example. Match positional fragments in rule order and substitute
    the captured tokens into a single function signature. A self-call may add outer attributes."""
    for rule in definition.named_children:
        if rule.type != "macro_rule":
            continue
        left, right = rule.child_by_field_name("left"), rule.child_by_field_name("right")
        if left is None or right is None:
            return None
        pattern = left.text[1:-1].decode().strip()
        attrs = re.match(r"\$\(\s*#\s*\[\s*\$\w+\s*:\s*meta\s*\]\s*\)\+", pattern)
        if bool(attrs) != attributes:
            continue
        parts = _args(pattern[attrs.end():] if attrs else pattern)
        if len(parts) != len(args):
            continue
        bindings = {}
        for part, arg in zip(parts, args):
            var = re.fullmatch(r"(\$\w+)\s*:\s*(ident|ty)", part)
            if not var:
                if "$" in part:
                    return None
                if part != arg:
                    break
            elif var[2] == "ident" and not re.fullmatch(r"(?:r#)?[A-Za-z_]\w*", arg):
                break
            else:
                bindings[var[1]] = arg
        else:
            return _transcribe_signature(definition, right, bindings, attributes)
    return None


def _transcribe_signature(definition, right, bindings: dict[str, str], attributes: bool) -> bytes | None:
    tokens = right.children[1:-1]
    if not tokens:
        return None
    if (not attributes and len(tokens) in (3, 4) and tokens[0].text == definition.child_by_field_name("name").text
            and tokens[1].type == "!" and tokens[2].type == "token_tree"):
        forwarded = tokens[2].children[1:-1]
        idx = 0
        while idx < len(forwarded):
            if forwarded[idx].type in ("line_comment", "block_comment") and forwarded[idx].text.startswith((b"///", b"/**")):
                idx += 1
            elif forwarded[idx].type == "#" and idx + 1 < len(forwarded) and forwarded[idx + 1].text.startswith(b"["):
                idx += 2
            else:
                break
        if idx and idx < len(forwarded):
            args = _args(" ".join(t.text.decode() for t in forwarded[idx:]))
            return _signature_tokens(definition, [bindings.get(a, a) for a in args], attributes=True)
        return None
    if attributes and tokens[0].type == "token_repetition":
        tokens = tokens[1:]
    if not tokens or tokens[-1].type != "token_tree" or not tokens[-1].text.startswith(b"{"):
        return None
    if not any(t.type == "fn" and tokens[i + 1].type == "metavariable" for i, t in enumerate(tokens[:-1])):
        return None
    # Keep the body opaque. Only substitute metavariable tokens, never text inside strings or comments.
    start = tokens[0].start_byte
    src = right.text[start - right.start_byte:tokens[-1].start_byte - right.start_byte]
    stack = tokens[:-1]
    while stack:
        t = stack.pop()
        if t.type == "metavariable":
            value = bindings.get(t.text.decode())
            if value is None:
                return None
            src = src[:t.start_byte - start] + value.encode() + src[t.end_byte - start:]
        else:
            stack.extend(t.named_children)
    return src + b"{}"


_FunctionRule = tuple[list[str], list[tuple[int, str | int | None]]]


def _template_functions(right, parts: list[str]) -> list[tuple[int, str | int | None]]:
    """Each directly written function name and its visibility: a literal, a `vis` argument, or unknown."""
    arguments = {found[1]: (index, found[2]) for index, part in enumerate(parts)
                 if (found := re.fullmatch(r"(\$\w+)\s*:\s*(\w+)", part)) is not None}
    tokens = [token for token in right.children[1:-1] if not token.is_extra]
    functions = []
    for index, token in enumerate(tokens[:-1]):
        name = arguments.get(tokens[index + 1].text.decode()) if token.type == "fn" else None
        if name is not None and name[1] == "ident":
            functions.append((name[0], _template_visibility(tokens, index, arguments)))
    return functions


def _template_visibility(tokens: list, index: int, arguments: dict[str, tuple[int, str]]) -> str | int | None:
    """Read the part before `fn`, through attributes and modifiers, up to the preceding item or statement."""
    end = index
    unknown = False
    while index:
        index -= 1
        token = tokens[index]
        kind, words = token.type, token.text
        if kind == "pub":
            next_token = tokens[index + 1] if index + 1 < end else None
            restriction = next_token.text.decode() if next_token is not None and next_token.type == "token_tree" and next_token.text.startswith(b"(") else ""
            return "pub" + restriction
        if kind == "metavariable":
            argument = arguments.get(words.decode())
            if argument is not None and argument[1] == "vis":
                return argument[0]
            if argument is not None and argument[1] == "block":
                break
            unknown = True
        elif kind == "token_repetition":
            unknown = unknown or re.match(rb"\$\(\s*#\s*\[", words) is None
        elif words not in (b"async", b"const", b"unsafe", b"extern", b"#") and kind != "string_literal":
            if kind != "token_tree" or not words.startswith((b"[", b"(")):
                break
    return None if unknown else ""


def _fn_template(mdef, source: bytes, generators: frozenset[str] = frozenset()
                 ) -> tuple[list[_FunctionRule], bool, str | None] | None:
    """For a macro that expands to ``fn $x``: its rules, whether it generates a #[test], and a table separator.

    A rule that forwards to another rule of the same macro (``(not, $name:ident, ..) => { m!($name, .., false) }``)
    names the function by its first ident argument too. A table rule ``($($name:ident: $v:expr,)*) => { $( fn
    $name() {..} )* }`` makes one function per row: fd 10.2 writes 105 of its 452 definitions that way."""
    rules: list[_FunctionRule] = []
    generates, test, table = False, False, None
    for rule in mdef.named_children:
        if rule.type != "macro_rule":
            continue
        left, right = rule.child_by_field_name("left"), rule.child_by_field_name("right")
        if left is None or right is None:
            continue
        rt = text(right, source)
        forwards = any(m.group(1) in generators for m in re.finditer(r"\b(\w+)\s*!", rt))
        if re.search(r"\bfn\s+\$\w+", rt) or forwards:
            generates = True
            test = test or bool(re.search(r"#\s*\[\s*(?:[\w:]+::)?test\b", rt)) or forwards
        parts = _args(text(left, source)[1:-1])
        rep = re.match(r"\$\(\s*\$(\w+)\s*:\s*ident\b\s*([^\s$\w]+)", parts[0]) if len(parts) == 1 else None
        if rep and re.search(r"\$\((?:.|\n)*\bfn\s+\$" + rep.group(1) + r"\b", rt):
            table = rep.group(2)
        idx = next((i for i, part in enumerate(parts) if re.match(r"\$\w+\s*:\s*ident\b", part)), None)
        if idx is None and forwards and parts and re.match(r"\$\(", parts[0]):  # `($($tt:tt)*) => { m!(x, $($tt)*) }`
            idx = 0
        direct = _template_functions(right, parts)
        rules.append((parts, direct or ([(idx, None)] if idx is not None else [])))
    return (rules, test, table) if generates else None


def _table_names(body: str, sep: str) -> list[tuple[str, int]]:
    """Row names of a table macro call: an identifier followed by ``sep`` at the top level of the call (nested
    brackets and string literals blanked first, so ``Foo { a: 1 }`` inside a row is not a row)."""
    flat = _LITERAL.sub(lambda m: " " * len(m.group(0)), body)
    out, depth = [], 0
    chars = list(flat)
    for i, ch in enumerate(flat):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth > 0:
            chars[i] = " "
    flat = "".join(chars)
    tail = r"(?!:)" if sep == ":" else ""
    for m in re.finditer(r"(?:^|[,;\s])([A-Za-z_]\w*)\s*" + re.escape(sep) + tail, flat):
        out.append((m.group(1), m.start(1)))
    return out


def _pick_rule(rules: list[_FunctionRule], args: list[str]) -> list[tuple[int, str | int | None]]:
    """Keep the first function names, with the visibility every plausible rule gives those names."""
    def literal_ok(parts: list[str]) -> bool:
        return all("$" in part or re.sub(r"\s+", "", part) == re.sub(r"\s+", "", arg) for part, arg in zip(parts, args))

    exact = [names for parts, names in rules if len(parts) == len(args) and literal_ok(parts)]
    trailing = [names for parts, names in rules
                if parts and "$" in parts[-1] and len(args) > len(parts) and literal_ok(parts)]
    plausible = [*exact, *trailing]
    first = next((names for names in plausible if names), [])
    return [(index, vis if all((index, vis) in names for names in plausible) else None) for index, vis in first]


_TYPE_KINDS = frozenset({"struct", "union", "enum", "trait", "alias"})
_EXTERN_PRELUDE = frozenset({"std", "core", "alloc", "proc_macro", "test"})
_PATH_NODES = frozenset({"identifier", "type_identifier", "crate", "self", "super", "metavariable"})


def _segs(node, src: bytes) -> tuple[str, ...]:
    """Segments of a path node (scoped identifiers, type paths); a leading ``::`` gives a first segment ""."""
    if node is None:
        return ()
    t = node.type
    if t in ("scoped_identifier", "scoped_type_identifier"):
        path, name = node.child_by_field_name("path"), node.child_by_field_name("name")
        head = _segs(path, src) if path is not None else ("",)
        return head + ((text(name, src),) if name is not None else ())
    if t == "generic_type":
        return _segs(node.child_by_field_name("type"), src)
    if t in _PATH_NODES:
        return (text(node, src),)
    return (text(node, src),)


def _flatten_use(node, src: bytes, prefix: tuple[str, ...]) -> list[tuple[str, tuple[str, ...], bool]]:
    """(local name, path, glob) for every leaf of a use tree."""
    t = node.type
    if t in ("line_comment", "block_comment"):
        return []
    if t == "use_as_clause":
        path = prefix + _segs(node.child_by_field_name("path"), src)
        if path and path[-1] == "self":
            path = path[:-1]
        alias = node.child_by_field_name("alias")
        return [(text(alias, src), path, False)] if alias is not None and path else []
    if t == "use_wildcard":
        inner = next(iter(node.named_children), None)
        return [("*", prefix + (_segs(inner, src) if inner is not None else ()), True)]
    if t == "scoped_use_list":
        p, lst = node.child_by_field_name("path"), node.child_by_field_name("list")
        base = prefix + (_segs(p, src) if p is not None else ())
        return [x for c in (lst.named_children if lst is not None else []) for x in _flatten_use(c, src, base)]
    if t == "use_list":
        return [x for c in node.named_children for x in _flatten_use(c, src, prefix)]
    segs = prefix + _segs(node, src)
    if segs and segs[-1] == "self":  # `{self}` imports the module itself
        segs = segs[:-1]
    return [(segs[-1], segs, False)] if segs and segs[-1] else []


# Each step asks what a module binds, as seen from the module that wrote the path.
_Lookup = tuple[Module, str, Module, str, str]
_Gated = TypeVar("_Gated", Item, Use)
_T = TypeVar("_T")
_Steps = Generator[_Lookup, tuple | None, tuple | None]
_Name = tuple[int, str]  # a name of one module, or of one block of `use`s in a function
_Answer = tuple[tuple | None, dict[_Name, set[int]]]  # what a lookup gave, and the names with several meanings that it met


_Asker = tuple[str | None, tuple]  # the crate whose test asks, and the package and the `cfg`s of the code that does


class _Mount(NamedTuple):
    original: Module
    parent: Module
    name: str
    outer: _Mount | None = None

    def holds(self, module: Module) -> bool:
        current: Module | None = module.real
        while current is not None and current is not self.original:
            current = current.parent
        return current is not None

    @property
    def crate(self) -> Crate:
        return self.parent.crate if self.outer is None else self.outer.crate

    def path_of(self, module: Module) -> tuple[str, ...]:
        parent_path = self.parent.path if self.outer is None else self.outer.path_of(self.parent)
        return (*parent_path, self.name, *module.path[len(self.original.path):])

    def under(self, outer: _Mount) -> _Mount:
        """Interpret this binding inside an already mounted containing file, including nested re-exports."""
        if self.outer is not None:
            return self._replace(outer=self.outer.under(outer))
        return self._replace(outer=outer) if outer.holds(self.parent) else self


def _scope_from(module_path: tuple[str, ...], restriction: tuple[str, ...]) -> tuple[str, ...]:
    """Resolve a written visibility restriction in the module where the declaration stands."""
    for segment in restriction:
        if segment == "crate":
            module_path = ()
        elif segment == "super":
            module_path = module_path[:-1]
        elif segment != "self":
            module_path = (*module_path, segment)
    return module_path


def _same(one: tuple, other: tuple) -> bool:
    return one[0] == other[0] and (one[1] == other[1] if one[0] == "external" else one[1] is other[1]) and one[2:] == other[2:]


def _gates_of(target: tuple) -> tuple[str, ...]:
    return target[1].gates if target[0] != "external" else ()


def _maybe_glob(target: tuple, by: Item | Module | Use) -> bool:
    """A generated target of a glob whose visibility is not established by its declaration."""
    return isinstance(by, Use) and by.glob and target[0] == "item" and target[1].maybe_pub and target[1].scope is not None


def _glob_gates(target: tuple, by: Item | Module | Use) -> frozenset[str]:
    home = _home(target)
    return frozenset((*by.gates, *_gates_of(target), *(home.cfg if home is not None else ()), *(home.gates if home is not None else ())))


def _prefer_visible_globs(found: list[tuple[tuple, Item | Module | Use]]) -> list[tuple[tuple, Item | Module | Use]]:
    """A certain, different glob target in the same build displaces an uncertain one."""
    certain: dict[frozenset[str], list[tuple]] = defaultdict(list)
    for target, by in found:
        if isinstance(by, Use) and by.glob and not _maybe_glob(target, by):
            known = certain[_glob_gates(target, by)]
            if not known or (len(known) == 1 and not _same(known[0], target)):
                known.append(target)
    if not certain:
        return found
    always = certain.get(frozenset(), [])
    selected = []
    for target, by in found:
        if _maybe_glob(target, by):
            together = certain.get(_glob_gates(target, by), [])
            if any(not _same(other, target) for other in (*always, *together)):
                continue
        selected.append((target, by))
    return selected


def _around_both(asker: Module, module: Module) -> Module:
    """Who asks behind a glob of ``module``. A glob brings in what can be seen from where it stands, and its asker has to see it, too (Rust
    Reference, use declarations): what both see is what the nearest module around both sees. In another crate that is what is public."""
    around = asker.real
    if around.crate is module.crate:
        while around.parent is not None and around.path != module.path[: len(around.path)]:
            around = around.parent
    return around


def _shared_home(module: Module | None) -> Module | None:
    """The nearest enclosing module declared by several `mod` lines, such as `tests/common/mod.rs`."""
    while module is not None and not module.is_shared:
        module = module.parent
    return module


def _in_a_shared_file(module: Module | None) -> bool:
    return _shared_home(module) is not None


def _written_visibility(value: str) -> tuple[str, ...] | None:
    """The scope tokens of known visibility text transcribed from a macro rule."""
    if value.strip() == "pub":
        return None
    if found := re.fullmatch(r"\s*pub\s*\(\s*(?:in\s+)?([\w\s:]+)\s*\)\s*", value):
        return tuple(segment.strip() for segment in found[1].split("::"))
    return ()


def _home(found: tuple) -> Module | None:
    return found[1].module if found[0] == "item" else found[1].parent if found[0] == "module" else None


class _UsesOf(NamedTuple):
    named: dict[str, list[Use]]
    globs: list[Use]


@dataclass(slots=True)
class _Globs:
    """The globs of a module, and for a name those whose module or enum has it (`Resolver._look_behind`)."""

    uses: list[Use]
    in_vain: int = 0  # how many were asked for a name that they do not give
    look_at: int = 0  # so many it takes before what is behind them is read
    of_name: dict[str, list[int]] | None = None  # places in ``uses``, once that was read
    always: list[int] = field(default_factory=list)  # those of which it cannot be said: what they lead to hangs on a `cfg`, or is not known

    def to_ask(self, name: str) -> list[Use]:
        return self.uses if self.of_name is None else [self.uses[at] for at in sorted({*self.of_name.get(name, ()), *self.always})]


class Resolver:
    """Rust path resolution over the workspace's module tree.

    Targets: ("module", Module) | ("item", Item) | ("variant", enum Item, name) | ("external", segments). A path
    starts at ``crate``/``$crate``, ``self``, ``super``, a global ``::name``, a name in the module's scope (items,
    child modules, visible ``use`` bindings, glob imports), a dependency of the crate (a
    workspace crate by package name, else external) or std/core/alloc.

    ``#[cfg(unix)] use unix::go;`` beside ``#[cfg(windows)] use windows::go;``: one name for two things, each in builds of its own, since
    rustc takes no two of one name together. An answer is what holds in one build. The names with several meanings that it met are in
    ``met``, and ``with_each_choice`` asks again until each meaning has been taken.
    """

    def __init__(self, st: _RepoState) -> None:
        self.st = st
        self.lib_of_package = {c.package: c for c in st.crates if c.kind == "lib"}
        self.root_of = {c.root: st.modules[c.root] for c in st.crates if c.root in st.modules}
        self.stats: dict[str, int] = defaultdict(int)
        self.choice: dict[_Name, int] = {}  # which meaning a name has now; the first where it is not here
        self.met: dict[_Name, set[int]] = {}  # the names with several meanings that were met -> the further ones
        self.asked_by: _Asker = (None, ())  # whose question it is: what cannot stand in one build with it is no answer
        self.features = {c.package: c.features for c in st.crates}
        self._together: dict[tuple, bool] = {}
        self._uses: dict[int, _UsesOf] = {}
        self._globs: dict[tuple[int, _Asker | None], _Globs] = {}
        self._is_looking = False  # `_look_behind` asks
        self.cfgs = 0  # goes up with each answer that has a `cfg` on the way to it
        self._behind_a_cfg: set[tuple] = set()  # the questions with such an answer
        self.reads = st.reads
        self._read_for: dict[object, set[Entry]] = {}  # the path of a type in a module, or the id of a `use` -> the names that were asked for it
        self._modules: dict[int, str] = {}  # a module -> the first part of its entries
        self._always: dict[tuple, tuple | None] = {}  # the answers that met no name with several meanings
        self._of_asker: dict[_Asker, dict[tuple, _Answer]] = defaultdict(dict)  # the others, with no choice made
        self._answers = self._of_asker[self.asked_by]
        self.only_built = False  # see `in_one_build`
        self._in_any: dict[tuple, tuple | None] = {}  # meanwhile: `_always` of what is asked as ever
        self._in_build: dict[_Asker, tuple[dict, dict]] = defaultdict(lambda: ({}, {}))  # the answers to what is asked so

    @contextmanager
    def in_one_build(self) -> Iterator[None]:
        """What is asked meanwhile takes a declaration, a `use` or a module on the way only if some build has it together with the code that asks.
        Else such a one is taken where there is no other: a wrong guess at a build is better than no link. Code that no build has asks as always."""
        asker = self.asked_by[1]
        if not asker or not asker[1] or not self.fits(asker, asker):
            yield
            return
        outside = self._always, self._answers
        self._in_any = self._always
        self._always, answers = self._in_build[self.asked_by]
        self._answers, self.only_built = {} if self.choice else answers, True
        try:
            yield
        finally:
            (self._always, self._answers), self._in_any, self.only_built = outside, {}, False

    @contextmanager
    def aside(self) -> Iterator[None]:
        """What is asked meanwhile is asked by nobody and with no choice made, so that its answer can be kept for whoever asks; and it leaves no name in
        ``met``: what is asked beside it is not asked again for it."""
        outside = self.asked_by, self.choice, self.met, self._answers, self._always, self._in_any, self.only_built
        self._always, self._in_any, self.only_built = self._in_any if self.only_built else self._always, {}, False
        self.asked_by, self.choice, self.met = (None, ()), {}, {}
        self._answers = self._of_asker[self.asked_by]
        try:
            yield
        finally:
            self.asked_by, self.choice, self.met, self._answers, self._always, self._in_any, self.only_built = outside

    def _built(self, declared: list[_Gated], crate: Crate) -> list[_Gated]:
        """Those that count now (`in_one_build`)."""
        return [by for by in declared if self._counts(by, crate)] if self.only_built else declared

    def _counts(self, by: Item | Use, crate: Crate) -> bool:
        return not self.only_built or self.fits(self.asked_by[1], (crate.package, by.gates))

    def one_of(self, declared: tuple[Item, ...]) -> Item:
        """Of the items of one name in one block of a function, each under a `cfg` of its own, the one that is taken now."""
        if len(declared) == 1:
            return declared[0]
        return self._choose((id(declared[0]), declared[0].name), declared[0].module.crate, [(("item", item), item) for item in declared])[1]

    def ask_for(self, tests_of: Crate | None, package: str, gates: tuple[str, ...]) -> None:
        """What is asked from here on is asked by code under these `cfg`s, and by a test of the crate ``tests_of``."""
        self.asked_by = tests_of.root if tests_of is not None else None, (package, gates)
        self._answers = {} if self.choice else self._of_asker[self.asked_by]

    def targets_of(self, use: Use) -> list[tuple]:
        """What a `use` leads to, whoever asks."""
        if use.targets is None:
            with self.aside(), self.reads.apart() as read:
                use.targets = self.every(use.module, use.path)
            self._read_for[id(use)] = read
        self.reads.now |= self._read_for[id(use)]
        return use.targets

    def stands_on(self, use: Use) -> set[Entry]:
        """The entries that say where a `use` leads."""
        self.targets_of(use)
        return self._read_for[id(use)]

    def every(self, module: Module, segs: tuple[str, ...]) -> list[tuple]:
        """What a path is, under each `cfg`."""
        found: list[tuple] = []

        def ask() -> None:
            target = self.resolve(module, segs)
            if target is not None and not any(_same(target, other) for other in found):
                found.append(target)

        self.with_each_choice(ask)
        return found

    def with_each_choice(self, ask: Callable[[], None]) -> None:
        outer, self.met = self.met, {}
        ask()
        self.with_other_choices(self.met, ask)
        self.met = outer

    def with_other_choices(self, met: dict[_Name, set[int]], ask: Callable[[], None]) -> None:
        """Ask again what has been asked and has met these names, once for each further meaning of each, with the choices that led to it."""
        asked: set[tuple[_Name, int]] = set()
        todo: list[tuple[dict[_Name, int], dict[_Name, set[int]]]] = [({}, met)]
        while todo:
            made, met = todo.pop()
            for name, meaning in [(name, meaning) for name, meanings in met.items() for meaning in meanings]:
                if (name, meaning) not in asked:
                    asked.add((name, meaning))
                    self.choice, self._answers, self.met = {**made, name: meaning}, {}, {}
                    ask()
                    todo.append((self.choice, self.met))
        self.choice, self._answers = {}, self._of_asker[self.asked_by]

    def recall(self, key: tuple) -> _Answer | None:
        """An answer that was given before and still holds."""
        if key in self._always:
            return self._always[key], {}
        if key in self._in_any:
            answer = self._in_any[key]  # what no build has this one has not, and whether it has a module declared here is asked in there (`_in_module`)
            if answer is None or (answer[0] == "module" and (id(answer[1].parent), answer[1].path[-1:]) == (key[0], key[1:2])):
                return answer, {}
        known = self._answers.get(key)
        if known is not None:
            self._meet(known[1])
        return known

    def _keep(self, key: tuple, answer: tuple | None) -> None:
        if self.met:
            self._answers[key] = answer, {name: set(further) for name, further in self.met.items()}
        else:
            self._always[key] = answer

    def kept(
        self, answers: Answers[tuple, tuple[_T, dict[_Name, set[int]]]], key: tuple, ask: Callable[[], _T], note_choices: Callable[[], None],
    ) -> _T:
        """Reuse an answer under the same choices, replaying both its reads and the alternatives it encountered."""
        if self.choice:
            key = *key, frozenset(self.choice.items())  # one declaration can be what two names mean

        def work() -> tuple[_T, dict[_Name, set[int]]]:
            outer, self.met = self.met, {}
            try:
                answer = ask()
                if any(self.met.values()):
                    note_choices()
                return answer, self.met
            finally:
                self.met = outer

        answer, met = answers.of(key, work)
        self._meet(met)
        return answer

    def _meet(self, names: dict[_Name, set[int]]) -> None:
        for name, meanings in names.items():
            self.met.setdefault(name, set()).update(meanings)

    def type_path(self, module: Module, segs: tuple[str, ...]) -> tuple | None:
        """What a path in the place of a type resolves to, kept."""
        key = (id(module), segs)
        known = self.recall(key)
        if known is None:
            outer, self.met = self.met, {}
            with self.reads.apart() as read:
                answer = self.resolve(module, segs, ns="type")
            self._read_for[key] = self._read_for.get(key, set()) | read
            self.reads.now |= read
            self._keep(key, answer)
            found_on_the_way, self.met = self.met, outer
            self._meet(found_on_the_way)
            return answer
        self.reads.now |= self._read_for[key]
        return known[0]

    def owner_of(self, item: Item) -> Item | None:
        """The type or trait that a member belongs to, under the choices made."""
        if not item.other_owners:
            return item.owner_item
        owners = [item.owner_item, *item.other_owners]
        return self._choose((id(item), "Self"), item.module.crate, [(("item", owner), owner) for owner in owners if owner is not None])[1]

    def _choose(self, name: _Name, crate: Crate, found: list[tuple[tuple, Item | Module | Use]]) -> tuple:
        """Of what a name is by several declarations, the one that is taken now. What cannot stand in one build with the code that asks is left
        out, and what stands under `cfg(test)` is what the tests of its crate get, and nobody else."""
        tests_of, asker = self.asked_by
        held = [each for each in found if self.fits(asker, (crate.package, each[1].gates))] or found
        held = [each for each in held if _any(_CFG_TEST.fullmatch, each[1].gates) == (tests_of == crate.root)] or held
        first = held[0][0]
        self.met.setdefault(name, set()).update(id(by) for target, by in held if target[0] != "external" and not _same(target, first))
        chosen = self.choice.get(name)
        return next((target for target, by in held if id(by) == chosen), first)

    def fits(self, one: tuple, other: Gates) -> bool:
        """Whether some build has the code that asks and the other."""
        if not one or (one, other) not in self._together:
            self._together[one, other] = not one or can_hold_together(one, other, self.features)
        return self._together[one, other]

    def crate_root(self, module: Module) -> Module:
        module = module.real
        while module.parent is not None:
            module = module.parent.real
        return module

    def extern(self, module: Module, name: str):
        pkg = module.crate.deps.get(name)
        if pkg is not None:
            lib = self.lib_of_package.get(pkg)
            if lib is not None and lib.root in self.root_of:
                return ("module", self.root_of[lib.root])
            return ("external", (name,))
        if name in _EXTERN_PRELUDE:
            return ("external", (name,))
        return None

    def _run(self, path: _Steps) -> tuple | None:
        """Visit each binding once per lookup, even when glob imports form diamonds or cycles.

        As in import_resolver._module_binding, an open question has no answer yet. A nested miss
        may only mean its route back through an open module was cut. Keep only completed path
        segments across lookups, including misses. The module tables live for this build.
        """
        outer, self.met = self.met, {}
        visited: dict[tuple, tuple | None] = {}
        stack: list[tuple[tuple | None, _Steps, int]] = [(None, path, self.cfgs)]
        answer = None
        # who asks notes the names of the path; what a `use` makes of a name in its module is no question of who asks (`rust_update.Kept._along_uses`)
        reads, around = self.reads, self.reads.now
        while stack:
            key, steps, cfgs = stack[-1]
            try:
                module, name, requester, macro, ns = steps.send(answer)
            except StopIteration as done:
                answer = done.value
                stack.pop()
                if len(stack) == 1:
                    reads.now = around
                if answer is None:
                    self.cfgs = cfgs
                elif key is not None and (self.cfgs != cfgs or _gates_of(answer)):
                    self.cfgs = cfgs + 1
                    self._behind_a_cfg.add(key)
                if key is not None:
                    if len(stack) == 1:
                        self._keep(key, answer)
                        visited.clear()
                    else:
                        visited[key] = answer
                continue
            key = (id(module), name, id(requester), macro, ns)
            if len(stack) == 1:
                if id(module) not in self._modules:
                    self._modules[id(module)] = of_a_module(module.real)
                around.add((self._modules[id(module)], name))
            known = self.recall(key)
            if known is not None:
                answer = known[0]
            elif key in visited:
                answer = visited[key]
            else:
                visited[key] = answer = None
                stack.append((key, self._in_module(module, name, requester, macro=macro, ns=ns), self.cfgs))
                if len(stack) == 2:
                    reads.now = set()
                continue
            self.cfgs += key in self._behind_a_cfg
        reads.now = around
        found_on_the_way, self.met = self.met, outer
        self._meet(found_on_the_way)
        return answer

    def resolve(self, module: Module, segs: tuple[str, ...], *, macro: str = "", ns: str = "any"):
        return self._run(self._path(module, segs, macro=macro, ns=ns))

    def _path(self, module: Module, segs: tuple[str, ...], *, macro: str = "", ns: str = "any", glob: bool = False) -> _Steps:
        """Resolve a path. ``ns`` is the namespace of the last segment: "type", "value" or "any" (a ``use``); every
        earlier segment names a module or a type (``search::run()`` is the module ``search``, not ``fn search``). ``macro``: "!" for the name
        of a `name!(..)`, "#" for that of an attribute or a derive, which are two namespaces of their own (Rust Reference, namespaces)."""
        if not segs:
            return None
        first, rest = segs[0], segs[1:]
        if first == "":
            if not rest:
                return None
            cur, rest = self.extern(module, rest[0]) or ("external", (rest[0],)), rest[1:]
        elif first in ("crate", "$crate"):
            cur = ("module", self.crate_root(module))
        elif first == "self":
            cur = ("module", module.real)
        elif first == "super":
            cur = ("module", module.parent or module.real)
        else:
            cur = (yield module, first, module, macro if not rest else "", ns if not rest else "type") or self.extern(module, first)
        for i, seg in enumerate(rest):
            if cur is None:
                return None
            if seg == "super" and cur[0] == "module":
                _, current, *mounts = cur
                assert isinstance(current, Module)
                mount = mounts[0] if mounts else None
                if glob and mount is not None and current is mount.original:
                    cur = ("module", mount.parent, mount.outer) if mount.outer is not None else ("module", mount.parent)
                else:
                    cur = ("module", current.parent or current, *mounts)
                continue
            if seg == "self":
                continue
            last = i == len(rest) - 1
            cur = yield from self._member(cur, seg, module, macro=macro if last else "", ns=ns if last else "type")
        return cur[:2] if cur is not None and cur[0] == "module" and not glob else cur

    def member(self, target, seg: str, requester: Module, *, macro: str = "", ns: str = "any"):
        return self._run(self._member(target, seg, requester, macro=macro, ns=ns))

    def _member(self, target, seg: str, requester: Module, *, macro: str, ns: str) -> _Steps:
        kind = target[0]
        if kind == "module":
            found = yield target[1], seg, requester, macro, ns
            if len(target) > 2 and found is not None and found[0] == "module":
                if len(found) > 2:
                    return (*found[:2], found[2].under(target[2]))
                if len(found) == 2 and target[2].holds(found[1]):
                    return (*found, target[2])
            return found
        if kind == "external":
            return ("external", (*target[1], seg))
        if kind == "item":
            it = target[1]
            if it.kind in _TYPE_KINDS:
                found = it.members.get(seg)
                if found:  # the type's own, before a trait's (Rust Reference, paths)
                    return ("item", next((member for member in found if member.trait is None), found[0]))
                for tr in it.traits:  # a trait's default method reached through the type
                    found = tr.members.get(seg)
                    if found:
                        return ("item", found[0])
                if it.kind == "enum":
                    return ("variant", it, seg)
        return None

    def in_module(self, module: Module, name: str, *, macro: str = "", ns: str = "any"):
        return self.member(("module", module), name, module, macro=macro, ns=ns)

    @staticmethod
    def _pick(items: list[Item], ns: str) -> Item | None:
        if ns == "type":
            return next((i for i in items if i.kind in _TYPE_KINDS), None)
        if ns == "value":  # functions, consts and statics first; a struct name can be its constructor
            return next((i for i in items if i.kind not in _TYPE_KINDS), None) or (items[0] if items else None)
        return items[0] if items else None

    def _in_module(self, module: Module, name: str, requester: Module, *, macro: str, ns: str) -> _Steps:
        if module.within is not None:
            own = self._pick(self._built(module.own.get(name) or [], module.crate), ns) if not macro else None
            inside = ("item", own) if own is not None else (yield from self._by_uses(module.own_uses, (name,), requester, macro=macro, ns=ns))
            return inside if inside is not None else (yield module.within, name, requester, macro, ns)
        found: list[tuple[tuple, Item | Module | Use]] = []
        if self.only_built and not self.fits(self.asked_by[1], (module.crate.package, (*module.cfg, *module.gates))):
            return None
        pick = next(iter(module.items.get(name + macro) or ()), None) if macro else self._pick(self._built(module.items.get(name) or [], module.crate), ns)
        brought_in = self._uses_of(module)
        uses = [use for use in brought_in.named.get(name, ()) if self._counts(use, module.crate) and use.visible_from(requester)]
        if pick is not None:
            found.append((("item", pick), pick))
            if pick.kind in ("const", "static"):  # `static LOG: File` beside `static LOG: Pipe`, each under a `cfg`
                found += [(("item", item), item) for item in module.items[name] if item is not pick and item.kind in ("const", "static") and item.gates]
            elif pick.kind in _TYPE_KINDS and pick.gates:
                # `type Job = ..;` or `use other::Job;` beside `struct Job`, each under a `cfg`, are other types. Structs alone are twins: one stands for all
                types = [item for item in self._built(module.items[name], module.crate) if item is not pick and item.kind in _TYPE_KINDS and item.gates]
                if uses or any(item.kind == "alias" for item in (pick, *types)):
                    found += [(("item", item), item) for item in types]
        if not macro and ns != "value":
            for child in module.named(name):
                binding: tuple = ("module", child)
                if child.is_shared and (child.parent is not module or child.path[-1:] != (name,)):
                    binding = (*binding, _Mount(child, module, name))
                found.append((binding, child))
        several = len(found) + len(uses) > 1 and any(by.gates for by in (*(by for _target, by in found), *uses))
        for use in uses:
            if found and not several:
                break
            t = yield from self._path(use.module, use.path, macro=macro, ns=ns, glob=True)
            if t is not None:
                found.append((t, use))
        if not found and not macro and ns == "any":
            items = module.items.get(name + "!") or module.items.get(name + "#")  # `use crate::some_macro;`
            if items:
                return ("item", items[0])
        globs = self._globs_of(module)
        asked = (use for use in globs.to_ask(name) if self._counts(use, module.crate) and use.visible_from(requester))
        for use in self._globs_beside(found, asked, module.crate):
            before = len(found)
            t = yield from self._path(use.module, use.path, ns="type", glob=True)
            if t is not None and t[0] == "module":
                around = requester if _in_a_shared_file(module) else _around_both(requester, module)
                member = yield t[1], name, around, macro, ns
                if member is not None and self._glob_may_see(t, member, name, around):
                    found.append((member, use))
            elif t is not None and t[0] == "item" and t[1].kind == "enum" and ns != "type" and name in t[1].variants:
                found.append((("variant", t[1], name), use))
            globs.in_vain += len(found) == before
        if globs.of_name is None and globs.in_vain > globs.look_at and not self._is_looking:
            self._look_behind(module, globs)
        return self._of_globs((id(module), name), module.crate, found)

    def _uses_of(self, module: Module) -> _UsesOf:
        """The `use`s of a module, sorted once: it is asked for each name of each path that leads through it."""
        if id(module) not in self._uses:
            uses = self._uses[id(module)] = _UsesOf(defaultdict(list), [])
            for use in module.uses:
                (uses.globs if use.glob else uses.named[use.name]).append(use)
        return self._uses[id(module)]

    def _globs_of(self, module: Module) -> _Globs:
        key = id(module), self.asked_by if self.only_built else None
        if key not in self._globs:
            self._globs[key] = _Globs(self._uses_of(module).globs)
        return self._globs[key]

    def _look_behind(self, module: Module, globs: _Globs) -> None:
        """Read which names the globs of a module can give, those behind further globs too, so that a name asks no others.

        A module of N globs and N files that each name something from another one took N steps a name. To read it all at once can cost more than it
        saves: a thousand files that bring in one prelude would each keep its names. So no more is read than was asked in vain, and where that is
        not enough, it is tried again after twice as many. It is asked apart from the question that is open, which has no answer yet: for that one
        `mod shapes` beside a crate `shapes` would be the crate. What this module cannot see is not asked behind them (`_around_both`)."""
        met, cfgs, left, is_shared = self.met, self.cfgs, globs.in_vain, _in_a_shared_file(module)
        of_name: dict[str, list[int]] = defaultdict(list)
        always: list[int] = []
        self.met, self._is_looking = {}, True
        try:
            for at, glob in enumerate(globs.uses):
                todo, seen = [glob], set[int]()
                while todo:
                    use, before = todo.pop(), self.cfgs
                    target = self.resolve(use.module, use.path, ns="type")
                    if target is None or self.cfgs != before:
                        always.append(at)
                        break
                    names: set[str] = set()
                    if target[0] == "module" and id(target[1]) not in seen:
                        seen.add(id(target[1]))
                        brought_in = self._uses_of(target[1])
                        names = {name.rstrip("!#") for name in target[1].items} | target[1].children.keys() | brought_in.named.keys()
                        todo += [further for further in brought_in.globs if is_shared or further.visible_from(module)]
                    elif target[0] == "item" and target[1].kind == "enum":
                        names = {*target[1].variants}
                    left -= 1 + len(names)
                    if left < 0:
                        globs.look_at = 2 * globs.in_vain
                        return
                    for name in names:
                        if at not in of_name[name][-1:]:
                            of_name[name].append(at)
        finally:
            self.met, self.cfgs, self._is_looking = met, cfgs, False
        globs.of_name, globs.always = dict(of_name), always

    def _globs_beside(self, found: list[tuple[tuple, Item | Module | Use]], globs: Iterable[Use], crate: Crate) -> Iterator[Use]:
        """The globs that may bring a name in beside its declarations: a declaration wins over a glob (Rust Reference, glob imports), but
        not in a build that has the glob alone. The caller adds to ``found`` what a glob gives before it takes the next one. What no `cfg`
        stands on, all the way to it, is there in every build, and a further glob gives the same or rustc refuses the name: none is asked
        after it, a module can have hundreds."""
        declared = [by.gates for _target, by in found]
        if not all(declared):
            return
        for use in globs:
            if not any(self.fits((crate.package, gates), (crate.package, use.gates)) for gates in declared):
                before, cfgs = len(found), self.cfgs
                yield use
                if (len(found) > before and self.cfgs == cfgs and not use.gates
                        and not _gates_of(found[-1][0]) and not _maybe_glob(*found[-1])):
                    return

    def _of_globs(self, name: _Name, crate: Crate, found: list[tuple[tuple, Item | Module | Use]]) -> tuple | None:
        """What a name's declarations and the globs that bring it in say it is. Two that hold together give the same thing, or rustc refuses the
        name."""
        if len(found) > 1 and any(_maybe_glob(*entry) for entry in found):
            found = _prefer_visible_globs(found)
        if any(by.gates for _target, by in found):
            self.cfgs += 1
            if len(found) > 1:
                return self._choose(name, crate, found)
        return found[0][0] if found else None

    def by_uses(self, uses: list[Use], segs: tuple[str, ...], requester: Module, ns: str, macro: str = "") -> tuple | None:
        return self._run(self._by_uses(uses, segs, requester, macro=macro, ns=ns))

    def _by_uses(self, uses: list[Use], segs: tuple[str, ...], requester: Module, *, macro: str, ns: str) -> _Steps:
        """What the `use`s of one block in a function say of a path: the ones that name its first segment, then the globs.
        A glob brings in only names visible to ``requester``. What a glob of another crate brings in is not known."""
        uses = self._built(uses, requester.crate)
        name = (id(uses[0]), segs[0]) if uses else (0, "")
        named = [use for use in uses if not use.glob and use.name == segs[0]]
        several = len(named) > 1 and any(use.gates for use in named)
        every: list[tuple[tuple, Item | Module | Use]] = []
        for use in named:
            found = yield from self._path(use.module, (*use.path, *segs[1:]), macro=macro, ns=ns, glob=True)
            if found is not None:
                every.append((found, use))
                if not several:
                    break
        for use in self._globs_beside(every, (use for use in uses if use.glob), requester.crate):
            within = yield from self._path(use.module, use.path, ns="type", glob=True)
            if within is None or within[0] == "external":
                continue
            if within[0] == "item":
                if within[1].kind == "enum" and ns != "type" and len(segs) == 1 and segs[0] in within[1].variants:
                    every.append((("variant", within[1], segs[0]), use))
                continue
            found = yield within[1], segs[0], requester, macro, ns if len(segs) == 1 else "type"
            if found is not None and not self._glob_may_see(within, found, segs[0], requester):
                continue
            for i, segment in enumerate(segs[1:], 2):
                found = (yield from self._member(found, segment, requester, macro=macro, ns=ns if i == len(segs) else "type")) if found is not None else None
            if found is not None:
                every.append((found, use))
        return self._of_globs(name, requester.crate, every)

    @staticmethod
    def _sees(item: Item, requester: Module, mount: _Mount | None) -> bool:
        """Whether an item can be seen from a module. A `macro_rules!` has no `pub`: where a path to it holds, its `use` says. Of several of one
        name, each under a `cfg`, one stands for all: a build has the one that can be seen."""
        twins = [one for one in item.module.items.get(item.name, ()) if one.gates] if item.gates else [item]
        return any(
            one.scope is None or one.maybe_pub or one.kind == "macro"
            or Resolver._in_glob_scope(one.module, one.scope, one.scope_path, requester, mount)
            for one in (item, *twins)
        )

    def _glob_may_see(self, target: tuple, found: tuple, name: str, requester: Module) -> bool:
        within = target[1]
        mount = target[2] if len(target) > 2 else None
        if found[0] == "item":
            return self._sees(found[1], requester, mount)
        if found[0] == "module" and any(child is found[1] for child in within.named(name)):
            return name in within.public_children or self._in_glob_scope(
                within, within.child_scopes.get(name, ()), within.child_scope_paths.get(name, ()), requester, mount,
            )
        return True

    @staticmethod
    def _in_glob_scope(module: Module, scope: tuple[str, ...], written: tuple[str, ...], requester: Module, mount: _Mount | None) -> bool:
        """Check privacy at the selected placement of a shared module, using the original crate when no other binding was traversed."""
        if mount is not None and mount.holds(module):
            bound = _scope_from(mount.path_of(module), written)
            return requester.crate is mount.crate and requester.path[:len(bound)] == bound
        if module.lets_see(scope, requester):
            return True
        shared = _shared_home(module)
        return shared is not None and requester.crate is not module.crate and scope[:len(shared.path)] != shared.path

    def target_file(self, target) -> str | None:
        if target is None or target[0] == "external":
            return None
        if target[0] == "module":
            return target[1].file
        item = target[1]
        return item.node_id.rsplit(":", 2)[0] if item.node_id else item.module.file


class _Emitter:
    """Walk one file's items, emit nodes and DEFINES edges, register items in their modules."""

    def __init__(self, plugin: RustPlugin, graph, symtab, st: _RepoState, rf: RustFile, fnode: Node, source: bytes):
        self.p, self.graph, self.symtab, self.st, self.rf, self.fnode, self.src = plugin, graph, symtab, st, rf, fnode, source
        self.ids = DefinitionIds(rf.path)
        self.macro_rules: dict[tuple[int, str], object] = {}
        self.file_cfg: list[str] = []

    # helpers
    def t(self, node) -> str:
        return text(node, self.src)

    def _leading(self, node) -> tuple[list[str], str | None]:
        """Attributes and outer doc comment directly before an item."""
        attrs: list[str] = []
        docs: list[str] = []
        sib = node.prev_named_sibling
        while sib is not None and sib.type in ("attribute_item", "line_comment", "block_comment"):
            if sib.type == "attribute_item":
                attrs.append(self.t(sib)[2:-1].strip())
            else:
                doc = sib.child_by_field_name("doc")
                outer = sib.child_by_field_name("outer")
                if doc is None or outer is None:  # a plain comment between attributes / docs and the item
                    sib = sib.prev_named_sibling
                    continue
                docs.append(self.t(doc).strip() if sib.type == "line_comment" else self.t(doc).strip(" *\n"))
            sib = sib.prev_named_sibling
        attrs.reverse()
        docs.reverse()
        return [*attrs, *(gate for gate in self.rf.gates_at(node.start_byte) if gate not in attrs)], ("\n".join(docs) or None)

    def _around(self, decl) -> list[tuple[str, list[str]]]:
        """(kind, attributes) of the items around an item, innermost first."""
        out = []
        n = decl.parent
        while n is not None:
            if n.type in _ITEM_TYPES or n.type in ("macro_invocation", "expression_statement"):
                out.append((n.type, self._leading(n)[0]))
            n = n.parent
        return out

    def _cfgs(self, attrs: list[str], around: list[tuple[str, list[str]]]) -> list[str]:
        """cfg(...) gates on the item, the items around it, the file (``#![cfg]``) and the ``mod`` declarations."""
        assert self.rf.module is not None
        written = (*attrs, *(a for _kind, outer in around for a in outer))
        gates = (*self.rf.module.cfg, *self.file_cfg, *_gates(written))
        return list(dict.fromkeys(gates))

    def _q(self, module: Module, prefix: str, tail: str) -> str:
        """Qualified name: the module's path (inline modules included), then in-file nesting that is not a module."""
        lead = "".join(f"{seg}." for seg in module.path[len(self.rf.module.path):])
        rest = prefix.removeprefix(lead)
        return f"{module.qual}::{rest.replace('.', '::')}{tail}"

    def _vis(self, node) -> str:
        v = next((c for c in node.named_children if c.type == "visibility_modifier"), None)
        return self.t(v) if v is not None else ""

    def _module(self, decl, module: Module, name: str, prefix: str, parent_id: str, is_test: bool) -> None:
        """Emit an inline module or use an existing file binding. Only this declaration grants visibility."""
        body = decl.child_by_field_name("body")
        if body is not None:
            attrs, _doc = self._leading(decl)
            inner = self.p._inline_module(module, (name,))
            inner.gates = inner.gates or _gates(attrs)
            inner.macro_use = inner.macro_use or _any(_MACRO_USE.match, _macro_attrs(attrs))
            test = is_test or _any(_CFG_TEST.search, attrs)
            self.items(body, inner, prefix=f"{prefix}{name}.", parent_id=parent_id, is_test=test)
        if name in module.children and self._vis(decl) == "pub":
            module.public_children.add(name)
        elif (written := self._written_scope(decl)) is not None:
            module.child_scopes[name] = _scope_from(module.path, written)
            module.child_scope_paths[name] = written

    def _add(self, *, kind: NodeKind, symbol: str, name: str, qual: str, decl, parent_id: str, is_test: bool,
             meta: dict, item: Item | None, params: str | None = None, is_async: bool | None = None) -> Node:
        node_id, qual = self.ids.add(symbol, kind, qual)
        if item is not None:
            written = self._written_scope(decl)
            item.scope = _scope_from(item.module.path, written) if written is not None else None
            item.scope_path = written or ()
            item.maybe_pub = "macro_generated" in meta or self.rf.macro_at(decl.start_byte) is not None
        attrs, doc = self._leading(decl)
        if item is not None:
            item.gates = _gates(attrs)
        around = self._around(decl)
        cfgs = self._cfgs(attrs, around)
        # `#[test]`, or `#[cfg(test)]` on the item itself (as on a module or an impl): test code, in the test build only
        test = is_test or _any(_TEST_ATTRS.match, attrs) or _any(_CFG_TEST.fullmatch, cfgs)
        if cfgs:
            meta = {**meta, "cfg": cfgs}
        if (macro := self.rf.macro_at(decl.start_byte)) is not None:
            meta = {**meta, "in_macro_call": macro}
        anc = decl.parent
        while anc is not None and anc.type not in ("function_item", "source_file"):
            anc = anc.parent
        if anc is not None and anc.type == "function_item":  # declared in a function body: local to it
            meta = {**meta, "local": True}
        module = item.module.real if item is not None else self.rf.module
        assert module is not None
        node = Node(id=node_id, name=name, kind=kind, file_path=self.rf.path,
                    start_line=decl.start_point[0] + 1, end_line=decl.end_point[0] + 1, docstring=doc,
                    qualified_name=qual, decorators=attrs or None, parameters=params, is_async=is_async,
                    is_test=test, source=self.t(decl)[:_SOURCE_CAP],
                    metadata={"language": "rust", "visibility": self._vis(decl), "exported": self._vis(decl) == "pub",
                              "crate": module.crate.name, "module": module.qual,
                              # a program, a test or an example can have the name of the library beside it
                              **({"root": module.crate.root} if module.crate.kind != "lib" else {}),
                              # Rust roots (trait impls called through the trait or by std, `main`, the pub API of
                              # a lib, #[no_mangle]) are not modelled yet: without them dead code calls 1449 of
                              # ripgrep's 3555 fns dead. Dead code skips these symbols (docs/decisions/0012).
                              "dead_code_roots": False, **meta})
        if self.rf.orphan:
            node.metadata["orphan"] = True
        self.graph.add_node(node)
        if parent_id:
            self.graph.add_edge(Edge(source_id=parent_id, target_id=node_id, type=EdgeType.DEFINES))
        self.symtab.add(node)
        if self.rf.module is not None:
            self._macro_attributes(decl, node_id, item.module if item is not None else self.rf.module)
        if item is not None:
            item.node_id = node_id
            item.around = tuple((k, tuple(outer)) for k, outer in around if k == "mod_item" or (outer and k == "impl_item"))
            self.st.items[node_id] = item
        return node

    def _macro_attributes(self, decl, on: str | tuple[str, ...], module: Module) -> None:
        """Keep the names of the macros that the attributes in front of an item call. Which are none, `#[inline]`, the lookup says."""
        before = decl.prev_named_sibling
        while before is not None and before.type in ("attribute_item", "line_comment", "block_comment"):
            if before.type == "attribute_item":
                attributes = (child for child in before.named_children if child.type == "attribute")
                self.st.macro_attributes[self.rf.path] += [MacroAttribute(on, module, *named) for named in _macros_named(attributes)]
            before = before.prev_named_sibling

    def _fn_flags(self, decl) -> tuple[bool, dict]:
        mods = next((c for c in decl.children if c.type == "function_modifiers"), None)
        words = set(self.t(mods).split()) if mods is not None else set()
        meta = {k: True for k in ("unsafe", "const", "extern") if k in words}
        return "async" in words, meta

    def _gives_a_new_one(self, decl, names: set[str]) -> bool:
        """Whether a function gives one of *names* by value, alone or in what owns it (``Option<Self>``, ``(Self, Error)``). Of another
        holder (``Arc<Self>``, ``MutexGuard<Self>``) its type does not say whether what it holds was there before, so it is none."""
        ret = decl.child_by_field_name("return_type")
        todo = [ret] if ret is not None else []
        while todo:
            node = todo.pop()
            of = node.child_by_field_name("type") if node.type == "generic_type" else node
            if of is not None and of.type == "type_identifier" and self.t(of) in names:
                return True
            if node.type == "tuple_type":
                todo += node.named_children
            elif node.type == "array_type":
                todo += node.children_by_field_name("element")
            elif node.type == "generic_type" and of is not None and self.t(of).rsplit("::", 1)[-1] in _OWNS:
                todo += getattr(node.child_by_field_name("type_arguments"), "named_children", [])
        return False

    def _params(self, decl) -> str | None:
        p = decl.child_by_field_name("parameters")
        return self.t(p) if p is not None else None

    # walk
    def items(self, container, module: Module, *, prefix: str, parent_id: str, is_test: bool) -> None:
        for child in container.named_children:
            self.item(child, module, prefix=prefix, parent_id=parent_id, is_test=is_test)
        for call in self.rf.in_calls:  # its items stand in the open now, and the call still uses the macro; an inner module has said so before
            if container.parent is None or container.start_byte <= call.at < container.end_byte:  # a file's tree begins at its first word
                self.st.item_macros.setdefault((self.rf.path, call.at), (self.fnode.id, module, is_test))

    def item(self, child, module: Module, *, prefix: str, parent_id: str, is_test: bool, in_fn: bool = False) -> None:
        t = child.type
        name_node = child.child_by_field_name("name")
        if t == "function_item" and name_node is not None:
            name = self.t(name_node)
            is_async, meta = self._fn_flags(child)
            qual = self._q(module, prefix, f"{name}")
            node = self._add(kind=NodeKind.FUNCTION, symbol=f"{prefix}{name}", name=name, qual=qual, decl=child,
                             parent_id=parent_id, is_test=is_test, meta=meta, params=self._params(child),
                             is_async=is_async, item=Item(name, "fn", "", module))
            self._signature(child, self.st.items[node.id], {})
            self._body(node.id, child)
            if in_fn:
                self._declare(parent_id, self.st.items[node.id], child)
                module.own[name].append(self.st.items[node.id])
            if not prefix or not in_fn:
                module.items[name].append(self.st.items[node.id])
            for attribute in _macro_attrs(node.decorators or []):
                if made := _PROC_MACRO.match(attribute):  # it IS the macro, by the name that the attribute gives it
                    item, macro = self.st.items[node.id], made[2] or name
                    item.is_macro = True
                    module.items[macro + ("#" if made[1] or made[2] else "!")].append(item)
                    if not (made[1] or made[2]):
                        module.crate.macro_exports[macro] = item
            self._nested(child, module, f"{prefix}{name}.", node.id, node.is_test)
        elif t in _TYPE_ITEMS and name_node is not None:
            kind, ikind = _TYPE_ITEMS[t]
            name = self.t(name_node)
            qual = self._q(module, prefix, f"{name}")
            item = Item(name, ikind, "", module)
            node = self._add(kind=kind, symbol=f"{prefix}{name}", name=name, qual=qual, decl=child, parent_id=parent_id,
                             is_test=is_test, meta={}, item=item)
            self._type_info(child, item)
            if not in_fn and t != "trait_item":  # what it names outside of a body: `struct Buf { all: [u8; LEN] }`
                self._body(node.id, child)
            if not in_fn:
                module.items[name].append(item)
            else:
                self._declare(parent_id, item, child)
                module.own[name].append(item)
            if t == "trait_item":
                body = child.child_by_field_name("body")
                if body is not None:
                    self._members(body, _Block(module), prefix=prefix, owner=name, trait=None, parent_id=node.id,
                                  is_test=node.is_test, trait_body=True, generics=item.generics)
        elif t in ("const_item", "static_item") and name_node is not None:
            name = self.t(name_node)
            qual = self._q(module, prefix, f"{name}")
            item = Item(name, "const" if t == "const_item" else "static", "", module)
            node = self._add(kind=NodeKind.CONSTANT, symbol=f"{prefix}{name}", name=name, qual=qual, decl=child,
                             parent_id=parent_id, is_test=is_test, meta={"static": True} if t == "static_item" else {},
                             item=item)
            ty = child.child_by_field_name("type")
            item.ret = self.t(ty) if ty is not None else None
            if child.child_by_field_name("value") is not None and not in_fn:
                self._body(node.id, child)
            if in_fn:
                self._uses_in(child, module, parent_id)
            if not in_fn:
                module.items[name].append(item)
            elif name != "_":
                self._declare(parent_id, item, child)
        elif t == "macro_definition" and name_node is not None:
            name = self.t(name_node)
            if not in_fn:
                self.macro_rules[id(module.real), name] = child
            qual = self._q(module, prefix, f"{name}!")
            item = Item(name, "macro", "", module)
            node = self._add(kind=NodeKind.FUNCTION, symbol=f"{prefix}{name}!", name=name, qual=qual, decl=child,
                             parent_id=parent_id, is_test=is_test, meta={"macro": True}, item=item)
            self.st.macro_defs.append((node.id, child.start_byte))
            if "Deref" in (written := self.t(child)):
                self.st.in_item_macros.update(re.findall(r"\w+", written))
            if in_fn:
                self._declare(parent_id, item, child)
                item.behind = child.end_byte
            else:
                module.items[name + "!"].append(item)
            if _any(_MACRO_EXPORT.match, _macro_attrs(node.decorators or [])):  # lives at the crate root
                module.crate.macro_exports[name] = item
                root = module
                while root.parent is not None:
                    root = root.parent
                if in_fn or root is not module:
                    root.items[name + "!"].append(item)
        elif t == "mod_item" and name_node is not None and not in_fn:
            self._module(child, module, self.t(name_node), prefix, parent_id, is_test)
        elif t == "impl_item":
            body = child.child_by_field_name("body")
            ty = child.child_by_field_name("type")
            if body is None or ty is None:
                return
            self_type = self._type_name(ty)
            trait_node = child.child_by_field_name("trait")
            trait = _norm(self.t(trait_node)) if trait_node is not None else None
            paths = (self._type_path(ty), self._type_path(trait_node) if trait_node is not None else None)
            generics, attrs = self._generics(child), self._leading(child)[0]
            # `#[cfg(test)] impl X { .. }`: its members are test code, compiled only in the test build
            is_test = is_test or _any(_CFG_TEST.search, attrs)
            block = _Block(module, tuple(self._cfgs(attrs, self._around(child))), is_test, self.t(ty), generics)
            self.st.impls.append((block, *paths, borrows(self.t(ty))))
            self._macro_attributes(child, paths[0] or (), module)
            before = len(self.st.impl_links)
            self._members(body, block, prefix=prefix, owner=self_type, trait=trait, parent_id=None, is_test=is_test,
                          trait_body=False, paths=paths, generics=generics, self_text=self.t(ty))
            if paths[1] and (parameter := _ONE_BORROW.sub("", self.t(ty)).strip()) in generics:
                made = [self.st.items[link[0]] for link in self.st.impl_links[before:] if link[1] is block]
                self.st.blankets.append(ForAParameter(module, paths[1], generics[parameter], {m.name: m for m in made if m.kind == "method"}))
            if trait is not None and re.search(r"(?:^|\.)Deref$", trait):
                target = next((m for m in body.named_children if m.type == "type_item"
                               and m.child_by_field_name("name") is not None
                               and self.t(m.child_by_field_name("name")) == "Target"), None)
                if target is not None and target.child_by_field_name("type") is not None:
                    self.st.derefs.append((block, paths[0], self_type, self.t(target.child_by_field_name("type"))))
        elif t in ("use_declaration", "extern_crate_declaration"):
            for use in self._uses(child, module):
                self.st.uses.append(use)
                if in_fn:
                    use.block = child.parent.start_byte, child.parent.end_byte
                    self.st.fn_uses[parent_id].append(use)
                    module.own_uses.append(use)
                else:
                    module.uses.append(use)
        elif not in_fn and (inv := self._item_macro(child, module, is_test)) is not None:
            self._macro_fn(child, inv, module, prefix=prefix, parent_id=parent_id, is_test=is_test)
        elif t == "foreign_mod_item":
            body = child.child_by_field_name("body")
            if body is None:
                return
            abi = next((self.t(c) for c in child.named_children if c.type == "extern_modifier"), "").removeprefix("extern").strip(' "')
            block = (abi, tuple(self.t(c.child_by_field_name("name")) for c in body.named_children if c.type == "associated_type"))
            for sig in body.named_children:
                nn = sig.child_by_field_name("name")
                if sig.type == "function_signature_item" and nn is not None:
                    name = self.t(nn)
                    item = Item(name, "fn", "", module, block=block)
                    node = self._add(kind=NodeKind.FUNCTION, symbol=f"{prefix}{name}", name=name,
                              qual=self._q(module, prefix, f"{name}"), decl=sig, parent_id=parent_id,
                              is_test=is_test, meta={"extern": True, "foreign": True}, params=self._params(sig),
                              item=item)
                    module.items[name].append(item)
                    self._body(node.id, sig)
                elif sig.type == "static_item" and nn is not None:
                    name = self.t(nn)
                    item = Item(name, "static", "", module)
                    node = self._add(kind=NodeKind.CONSTANT, symbol=f"{prefix}{name}", name=name,
                              qual=self._q(module, prefix, f"{name}"), decl=sig, parent_id=parent_id,
                              is_test=is_test, meta={"extern": True, "static": True}, item=item)
                    module.items[name].append(item)
                    self._body(node.id, sig)

    def _item_macro(self, decl, module: Module, is_test: bool):
        """Remember the expansion scope even when the invocation generates no known body."""
        inv = decl.named_children[0] if decl.type == "expression_statement" and decl.named_child_count == 1 else decl
        if inv.type != "macro_invocation":
            return None
        test = is_test or _any(_CFG_TEST.fullmatch, self._cfgs(self._leading(decl)[0], self._around(decl)))
        self.st.item_macros[self.rf.path, inv.start_byte] = (self.fnode.id, module, test)
        self.st.in_item_macros.update(re.findall(r"\w+", self.t(inv)))
        return inv

    def _generated_signature(self, inv, module: Module | None):
        """Only expand a definition already in textual scope in this file."""
        mac = inv.child_by_field_name("macro")
        tt = next((c for c in inv.named_children if c.type == "token_tree"), None)
        if mac is None or tt is None:
            return None
        name = self.t(mac)
        while module is not None:
            definition = self.macro_rules.get((id(module.real), name))
            if definition is not None:
                break
            module = module.parent
        else:
            return None
        src = _signature_tokens(definition, _args(self.t(tt)[1:-1]))
        if not src:
            return None
        root = self.p._grammar.parse(src).root_node
        functions = [n for n in root.named_children if n.type == "function_item"]
        if root.has_error or len(functions) != 1 or any(
            n.type not in ("function_item", "attribute_item", "line_comment", "block_comment") for n in root.named_children
        ):
            return None
        reader = _Emitter(self.p, self.graph, self.symtab, self.st, self.rf, self.fnode, src)
        return reader, functions[0], name

    def _macro_fn(self, decl, inv, module: Module, *, prefix: str, parent_id: str, is_test: bool) -> None:
        """An item-position call of a crate macro that expands to ``fn <arg>`` (test generators): a Function."""
        mac = inv.child_by_field_name("macro")
        tt = next((c for c in inv.named_children if c.type == "token_tree"), None)
        if mac is None or tt is None:
            return
        mname = self.t(mac).rsplit("::", 1)[-1]
        generated = self._generated_signature(inv, module)
        params, is_async, flags = None, None, {}
        if generated:
            reader, signature, mname = generated
            name = reader.t(signature.child_by_field_name("name"))
            is_async, flags = reader._fn_flags(signature)
            params = reader._params(signature)
            names = [(name, reader._vis(signature))]
            test = _any(_TEST_ATTRS.match, reader._leading(signature)[0])
        else:
            templates = self.st.fn_macros.get(mname) or []
            same = [t for t in templates if t[0] == module.crate.root]
            pick = same[0] if same else (templates[0] if len(templates) == 1 else None)
            if pick is None:
                return
            _root, rules, test, table = pick
            args = _args(self.t(tt)[1:-1])
            picked = _pick_rule(rules, args)
            if not picked:
                if table is not None:
                    self._table_fns(decl, tt, table, module, mname, prefix=prefix, parent_id=parent_id, is_test=is_test or test)
                return
            names = [(args[index], args[vis] if isinstance(vis, int) else vis) for index, vis in picked]
        for index, (name, visibility) in enumerate(names):
            if not re.fullmatch(r"[A-Za-z_]\w*", name):
                continue
            meta = {**flags, "macro_generated": mname}
            if visibility is not None:
                meta.update(visibility=visibility, exported=visibility == "pub")
            item = Item(name, "fn", "", module)
            node = self._add(kind=NodeKind.FUNCTION, symbol=f"{prefix}{name}", name=name,
                             qual=self._q(module, prefix, f"{name}"), decl=decl, parent_id=parent_id,
                             is_test=is_test or test, meta=meta, item=item, params=params, is_async=is_async)
            if generated:
                reader._signature(signature, item, {})
            if visibility is not None:
                scope = reader._written_scope(signature) if generated else _written_visibility(visibility)
                item.scope = _scope_from(module.path, scope) if scope is not None else None
                item.scope_path, item.maybe_pub = scope or (), False
            module.items[name].append(item)
            if index == 0:
                self._body(node.id, inv)

    def _table_fns(self, decl, tt, sep: str, module: Module, mname: str, *, prefix: str, parent_id: str,
                   is_test: bool) -> None:
        body = self.t(tt)[1:-1]
        rows = _table_names(body, sep)
        base = tt.start_byte + 1
        for i, (name, off) in enumerate(rows):
            end = rows[i + 1][1] if i + 1 < len(rows) else len(body)
            start_b = base + len(body[:off].encode())
            end_b = base + len(body[:end].encode())
            item = Item(name, "fn", "", module)
            node = self._add(kind=NodeKind.FUNCTION, symbol=f"{prefix}{name}", name=name,
                             qual=self._q(module, prefix, f"{name}"), decl=decl, parent_id=parent_id,
                             is_test=is_test, meta={"macro_generated": mname}, item=item)
            row = self.src[start_b:end_b].decode("utf-8", "replace").rstrip().rstrip(",;").rstrip()
            node.start_line = self.src.count(b"\n", 0, start_b) + 1
            node.end_line = node.start_line + row.count("\n")
            node.source = row[:_SOURCE_CAP]
            module.items[name].append(item)
            if i == 0:  # rust-analyzer attributes the invocation (and calls in its rows) to the first generated fn
                self._body(node.id, decl if decl.type == "macro_invocation" else tt.parent)

    def _inside(self, decl, words: re.Pattern[bytes], kinds: Container[str]) -> Iterator[Any]:
        """The nodes of these kinds in a declaration, whatever holds them, the outermost first and in the order of the text. ``words``: what each of
        them has; a part without one is not looked into. What stands in a macro's words is read with the macros."""
        begins = [word.start() for word in words.finditer(self.src, decl.start_byte, decl.end_byte)]
        stack = list(reversed(decl.named_children)) if begins else []
        while stack:
            node = stack.pop()
            at = bisect_left(begins, node.start_byte)
            if at == len(begins) or begins[at] >= node.end_byte or node.type == "macro_invocation":
                continue
            if node.type in kinds:
                yield node
            else:
                stack.extend(reversed(node.named_children))

    def _uses_in(self, decl, module: Module, user: str) -> None:
        """The `use`s in the blocks of what is no function, `LazyLock::new(|| { use conf::LEN; .. })`, `[u8; { use conf::LEN; LEN }]`, each in force
        in its block. ``user``: the declaration, or the function that has it."""
        for node in self._inside(decl, _USE, ("use_declaration",)):
            for use in self._uses(node, module):
                use.block = node.parent.start_byte, node.parent.end_byte
                self.st.uses.append(use)
                self.st.fn_uses[user].append(use)

    def _nested(self, fn_decl, module: Module, prefix: str, parent_id: str, is_test: bool) -> None:
        """Items declared inside a function (nested fns, local impls, structs, `use`s), in whatever holds the block: `spawn(|| { use a::go; .. })`."""
        if fn_decl.child_by_field_name("body") is None:
            return
        items = list(self._inside(fn_decl, _ITEM_WORD, _ITEM_TYPES))
        blocks: dict[tuple[int, int], Module] = {}
        around: list[tuple[int, Module]] = [(fn_decl.end_byte, module)]  # where each block that holds this place ends, the innermost last
        for start, end in sorted({(item.parent.start_byte, item.parent.end_byte) for item in items}, key=lambda block: (block[0], -block[1])):
            while around[-1][0] <= start:
                around.pop()
            blocks[start, end] = around[-1][1].inside_block()
            around.append((end, blocks[start, end]))
        for item in items:
            inside = blocks[item.parent.start_byte, item.parent.end_byte]
            self.item(item, inside, prefix=prefix, parent_id=parent_id, is_test=is_test, in_fn=True)

    def _declare(self, function: str, item: Item, decl) -> None:
        """An item of a function has its name in the block that it stands in (Rust Reference, item scopes)."""
        item.holds = decl.parent.start_byte, decl.parent.end_byte
        self.st.fn_items[function].append(item)

    def _type_name(self, ty) -> str:
        """Display name of an impl's self type: the last path segment for paths (generics dropped), text otherwise."""
        while ty is not None and ty.type in ("reference_type", "pointer_type"):
            ty = ty.child_by_field_name("type")
        if ty is None:
            return "?"
        if ty.type == "generic_type":
            ty = ty.child_by_field_name("type") or ty
        if ty.type == "scoped_type_identifier":
            nm = ty.child_by_field_name("name")
            return self.t(nm) if nm is not None else _norm(self.t(ty))
        if ty.type == "type_identifier":
            return self.t(ty)
        return _norm(self.t(ty))

    def _uses(self, decl, module: Module) -> list[Use]:
        line = decl.start_point[0] + 1
        if decl.type == "extern_crate_declaration":  # extern crate foo [as bar];
            name = decl.child_by_field_name("name")
            alias = decl.child_by_field_name("alias")
            if name is None or self.t(name) == "self":
                return []
            for attr in _macro_attrs(self._leading(decl)[0]):
                match = re.fullmatch(r"macro_use(?:\s*\((.*?)\))?", attr, re.S)
                if match:
                    names = match[1]
                    selected = None if names is None else {s.strip() for s in names.split(",") if s.strip()}
                    module.crate.macro_imports.append((self.t(name), selected))
            bindings = [(self.t(alias or name), ("", self.t(name)), False)]
        else:
            arg = decl.child_by_field_name("argument")
            if arg is None:
                return []
            bindings = _flatten_use(arg, self.src, ())
        scope, gates = self._scope(decl, module), _gates(self._leading(decl)[0])
        return [Use(n, p, g, module, self.rf.path, line, public=scope is None, scope=scope, gates=gates) for n, p, g in bindings]

    def _scope(self, decl, module: Module) -> tuple[str, ...] | None:
        """The module that sees a declaration of ``module``, with all below it; None for `pub`."""
        written = self._written_scope(decl)
        return _scope_from(module.path, written) if written is not None else None

    def _written_scope(self, decl) -> tuple[str, ...] | None:
        """The written path of a visibility restriction, empty for private and None for `pub`."""
        visibility = next((c for c in decl.named_children if c.type == "visibility_modifier"), None)
        if visibility is None:
            return ()
        if self.t(visibility) == "pub":
            return None
        # Rust Reference vis.scoped: the restriction names the module itself or an ancestor.
        path = next((c for c in visibility.named_children if not c.is_extra), None)
        return _segs(path, self.src)

    def _type_path(self, ty) -> tuple[str, ...] | None:
        """Path segments of a (self or trait) type: ``&mut foo::Bar<T>`` -> (foo, Bar); None for non-path types."""
        while ty is not None and ty.type in ("reference_type", "pointer_type"):
            ty = ty.child_by_field_name("type")
        if ty is not None and ty.type == "generic_type":
            ty = ty.child_by_field_name("type")
        if ty is None or ty.type not in ("type_identifier", "scoped_type_identifier"):
            return None
        return _segs(ty, self.src)

    def _generics(self, decl, slots: list[str | None] | None = None) -> dict[str, list[str]]:
        """Type parameters with their bounds, from ``<T: A + B>`` and ``where T: C``, and const parameters, which have none."""
        out: dict[str, list[str]] = {}
        tps = decl.child_by_field_name("type_parameters")
        for tp in (tps.named_children if tps is not None else []):
            if tp.type in ("type_parameter", "constrained_type_parameter", "optional_type_parameter", "const_parameter"):
                name = tp.child_by_field_name("name") or tp.child_by_field_name("left")
                if name is None:
                    continue
                if slots is not None:
                    slots.append(None if tp.type == "const_parameter" else self.t(name))
                bounds = tp.child_by_field_name("bounds")
                out[self.t(name)] = [self.t(b) for b in bounds.named_children] if bounds is not None else []
        where = next((c for c in decl.named_children if c.type == "where_clause"), None)
        for pred in (where.named_children if where is not None else []):
            left, bounds = pred.child_by_field_name("left"), pred.child_by_field_name("bounds")
            if left is not None and bounds is not None and left.type == "type_identifier":
                out.setdefault(self.t(left), []).extend(self.t(b) for b in bounds.named_children)
        return out

    def _signature(self, decl, item: Item, outer: dict[str, list[str]]) -> None:
        ret = decl.child_by_field_name("return_type")
        item.ret = self.t(ret) if ret is not None else None
        slots: list[str | None] = []
        item.generics = {**outer, **self._generics(decl, slots)}
        item.call_slots = tuple(slots)
        params = decl.child_by_field_name("parameters")
        for prm in (params.named_children if params is not None else []):
            if prm.type == "self_parameter":
                item.receiver = borrows(self.t(prm))
            elif prm.type == "parameter" and (name := prm.child_by_field_name("pattern")) is not None and self.t(name) in ("self", "mut self"):
                written = self.t(prm.child_by_field_name("type"))  # `self: &Self`; what a `self: Pin<&mut Self>` is called on is another type
                item.receiver = borrows(written) if re.fullmatch(r"[&\s]*(?:'\w+\s+)?(?:mut\s+)?Self", written) else None
            if prm.type == "parameter":
                pat, ty = prm.child_by_field_name("pattern"), prm.child_by_field_name("type")
                name = self.t(pat).removeprefix("mut ").strip() if pat is not None else None
                item.params.append((name if name and re.fullmatch(r"\w+", name) else None,
                                    self.t(ty) if ty is not None else None))

    def _body(self, node_id: str, decl) -> None:
        self.st.bodies[self.rf.path].append((node_id, decl.start_byte, decl.end_byte))
        if decl.type != "function_item" and (item := self.st.items.get(node_id)) is not None:  # `_nested` reads those of a function
            self._uses_in(decl, item.module, node_id)

    def _fields(self, body, item: Item, fields: dict[str, str], inside: str = "") -> None:
        """The fields in a struct's, a union's or a variant's body: their types for the call tracer, and a node for each.
        A field names its type in ``owner`` and is no member of it (constants.py, ASIDE_KINDS)."""
        owner = self.graph.get_node(item.node_id)
        if body is None or owner is None:
            return
        for fd in body.named_children:
            name, ty = fd.child_by_field_name("name"), fd.child_by_field_name("type")
            if body.type == "ordered_field_declaration_list" and fd.type not in ("visibility_modifier", "attribute_item", "line_comment",
                                                                                 "block_comment"):
                key, ty = str(len(fields)), fd
            elif fd.type == "field_declaration" and name is not None and ty is not None:
                key = self.t(name)
            else:
                continue
            if fields.get(key, self.t(ty)) != self.t(ty):
                item.either.add(inside + key)
            fields[key] = self.t(ty)
            if not inside:
                item.part_gates.setdefault(key, []).append(_gates(self._leading(fd)[0]))
            node_id = field_id(item.node_id, inside + key)
            if self.graph.get_node(node_id) is None:  # another build's twin of the field keeps the first one's place
                self.graph.add_node(Node(
                    node_id, key, NodeKind.FIELD, self.rf.path, fd.start_point[0] + 1, fd.end_point[0] + 1, is_test=owner.is_test,
                    qualified_name=f"{owner.qualified_name}.{inside}{key}", source=one_line(self.t(fd)),
                    metadata={"owner": item.node_id, "type": fields[key], "language": "rust"}))

    def _type_info(self, decl, item: Item) -> None:
        item.generics = self._generics(decl)
        body = decl.child_by_field_name("body")
        parts = body.named_children if body is not None and decl.type != "trait_item" else []
        inside = [part for variant in parts if variant.type == "enum_variant" for fields in variant.named_children for part in fields.named_children]
        item.inner_attributes = [(self.t(a)[2:-1].strip(), a.start_point[0] + 1) for a in (*parts, *inside) if a.type == "attribute_item"]
        if decl.type in ("struct_item", "union_item"):
            self._fields(body, item, item.fields)
        elif decl.type == "enum_item" and body is not None:
            for var in body.named_children:
                name = var.child_by_field_name("name")
                if var.type == "enum_variant" and name is not None:
                    key = self.t(name)
                    item.part_gates.setdefault(key, []).append(_gates(self._leading(var)[0]))
                    self._fields(var.child_by_field_name("body"), item, item.variants.setdefault(key, {}), f"{key}.")
        elif decl.type == "trait_item":
            bounds = decl.child_by_field_name("bounds")
            item.supertraits = [self.t(b) for b in bounds.named_children] if bounds is not None else []
        elif decl.type == "type_item":
            ty = decl.child_by_field_name("type")
            item.alias_of = self.t(ty) if ty is not None else None

    def _members(self, body, block: _Block, *, prefix: str, owner: str, trait: str | None, parent_id: str | None,
                 is_test: bool, trait_body: bool, paths: tuple = (None, None),
                 generics: dict[str, list[str]] | None = None, self_text: str | None = None) -> None:
        module = block.module
        if trait_body:
            sym_owner, qual_owner = f"{prefix}{owner}", self._q(module, prefix, f"{owner}")
        elif trait is not None:
            sym_owner = f"{prefix}<{owner} as {trait}>"
            qual_owner = self._q(module, prefix, f"<{owner} as {trait.replace('.', '::')}>")
        else:
            sym_owner, qual_owner = f"{prefix}{owner}", self._q(module, prefix, f"{owner}")
        blanket = {} if trait and generics and self_text in generics else None
        for m in body.named_children:
            reader, signature, generated = self, m, None
            nn = m.child_by_field_name("name")
            if nn is None:
                inv = self._item_macro(m, module, is_test)
                found = self._generated_signature(inv, module) if inv is not None else None
                if not found:
                    continue
                reader, signature, generated = found
                nn = signature.child_by_field_name("name")
            name = reader.t(nn)
            if signature.type in ("function_item", "function_signature_item"):
                is_async, meta = reader._fn_flags(signature)
                params = reader._params(signature)
                if generated:
                    vis = reader._vis(signature)
                    meta.update(macro_generated=generated, visibility=vis, exported=vis == "pub")
                meta.update({"owner": owner})
                if trait_body:
                    meta.update({"trait_method": True, "has_body": signature.type == "function_item"})
                elif trait is not None:
                    meta["trait"] = trait
                has_self = params is not None and re.match(r"\(\s*(?:&\s*(?:'\w+\s+)?)?(?:mut\s+)?self\b", params)
                meta["associated"] = not has_self
                if not has_self and reader._gives_a_new_one(signature, {"Self", owner}):
                    meta[MAKES_SELF] = True
                item = Item(name, "method", "", module, owner=owner,
                            trait=(trait.split("<", 1)[0].rsplit(".", 1)[-1] if trait else None))
                node = self._add(kind=NodeKind.METHOD, symbol=f"{sym_owner}.{name}", name=name,
                                 qual=f"{qual_owner}::{name}", decl=m, parent_id=parent_id or "", is_test=is_test,
                                 meta=meta, params=params, is_async=is_async, item=item)
                if parent_id is None:
                    self.st.impl_links.append((node.id, block, owner, *paths))
                else:  # a trait's own member
                    item.owner_item = self.st.items.get(parent_id)
                reader._signature(signature, item, generics or {})
                item.self_text = self_text
                if blanket is not None:
                    item.blanket_members = blanket
                    blanket.setdefault(name, item)
                if generated:
                    self._body(node.id, inv)
                elif m.type == "function_signature_item":
                    self._body(node.id, m)
                elif m.type == "function_item":
                    self._body(node.id, m)
                    self._nested(m, module, f"{sym_owner}.{name}.", node.id, node.is_test)
            elif m.type == "associated_type" and trait_body and parent_id in self.st.items:
                bounds = m.child_by_field_name("bounds")
                self.st.items[parent_id].assoc_bounds[name] = (
                    [self.t(b) for b in bounds.named_children] if bounds is not None else [])
            elif m.type == "type_item" and not trait_body and trait is not None:
                ty = m.child_by_field_name("type")
                if ty is not None:
                    self.st.assoc_links.append((block, paths[0], owner, paths[1], name, self.t(ty)))
            elif m.type == "const_item":
                item = Item(name, "assoc_const", "", module, owner=owner, trait=(trait.split("<", 1)[0].rsplit(".", 1)[-1] if trait else None))
                node = self._add(kind=NodeKind.CONSTANT, symbol=f"{sym_owner}.{name}", name=name,
                                 qual=f"{qual_owner}::{name}", decl=m, parent_id=parent_id or "", is_test=is_test,
                                 meta={"owner": owner}, item=item)
                ty = m.child_by_field_name("type")
                item.ret = self.t(ty) if ty is not None else None
                item.generics, item.self_text = generics or {}, self_text
                self._body(node.id, m)
                if parent_id is None:
                    self.st.impl_links.append((node.id, block, owner, *paths))
                else:  # a trait's own
                    item.owner_item = self.st.items.get(parent_id)
