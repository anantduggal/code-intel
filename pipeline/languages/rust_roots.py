"""Dead-code roots for Rust: the functions that are alive although no traced call reaches them.

Dead code (pipeline/dead_code.py) calls a symbol dead when nothing alive calls it, starting from roots. Without
Rust roots it called 1449 of ripgrep's 3555 functions dead, while rustc's own `dead_code` lint, forced on with
`--force-warn dead_code`, finds none dead there once tests count as callers (decision 0060). What keeps a Rust
function alive without a call by name is the language, and rustc seeds its own reachability from the same places:
- `fn main` at the root of a binary, example, build script, or harness-less test or bench;
- every item of an `impl Trait for Type` block. Std, operators, derives and generic code call them through the trait
  (`fmt` for `{}`, `drop`, `from` for `?`, `next` for `for`), never by name;
- a trait's declaration of a method that an impl implements. A call on a concrete type resolves to the impl, so the
  declaration has no caller of its own;
- the public API of a library crate: a `pub` item reachable from the crate root through `pub mod` and `pub use`,
  or a `pub` member of a type or trait reachable that way. Code outside the workspace may call it;
- `#[no_mangle]` and `#[export_name]` functions, and declarations in `extern` blocks: foreign code is on the other
  side;
- a function that an attribute macro hands out of the crate (`#[pyfunction]`, `#[tauri::command]`): rust_macros.py. Where nobody can
  say what a macro does with it, `metadata["dead_code_unsure"]` holds why, and dead code calls it suspected at most;
- a function an attribute names (`#[arg(value_parser = parse_millis)]`, `#[serde(default = "default_port")]`): the
  derive expands into its call;
- the functions of the module that `#[serde(with = "module")]` names: rust_serde.py.

A function that stands in a macro call, `quickcheck! { fn prop() { .. } }`, is suspected at most as well: rust_unfold.py.

Uses that are not calls but have a user, such as a function passed as a value or a call in a `macro_rules!` body, are
not roots: L3 records them on the user (`dead_code_refs`), so a dead user does not keep them alive.

Each root is a reason on the node, `metadata["dead_code_root"]`, written in dead code's own categories
(`alive_entry`, `alive_protocol`, `alive_public_api`, `alive_exported`). Dead code reads it for any language.
The `dead_code_roots: False` flag (decision 0012) is removed from functions and methods only. Types, constants and
macros stay out of dead code: a struct literal, a const read and a macro use are not CALLS edges.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind
from pipeline.languages.base import uses_are_resolved
from pipeline.languages.rust import Module
from pipeline.languages.rust_macros import AttributeMacros
from pipeline.languages.rust_serde import SerdeCalls, serde_calls
from pipeline.source import read_source

if TYPE_CHECKING:
    from code_intel.models import Node
    from pipeline.languages.rust import Item, _RepoState

_ENTRY = {"bin": "binary", "example": "example", "build": "build script", "test": "test", "bench": "bench"}
_FOREIGN_ATTR = re.compile(r"(?:unsafe\s*\(\s*)?(no_mangle|export_name)\b")  # attribute text without `#[`
_ATTR_START = re.compile(rb"#!?\s*\[")
_WORD = re.compile(r"[A-Za-z_]\w*")
_TYPE_PATH = re.compile(r"(?:[A-Za-z_]\w*\s*::\s*)*[A-Za-z_]\w*")
_TYPE_KINDS = ("struct", "union", "enum", "trait", "alias")
# `name = path`, `name = "path"`: the value of an attribute argument that may name a function
_ATTR_PATH = re.compile(rb'=\s*"?(' + _TYPE_PATH.pattern.encode() + rb')"?')


def _attribute_names(st: _RepoState) -> dict[str, dict[tuple[str | None, str], str]]:
    """Per crate root: (qualifier or None, name) -> "file:line" of each path an attribute argument names."""
    out: dict[str, dict[tuple[str | None, str], str]] = {}
    for path in sorted(st.files):
        rf = st.files[path]
        src = _read(rf.abs_path) if rf.module is not None else None
        if rf.module is None or src is None:
            continue
        names = out.setdefault(rf.module.crate.root, {})
        for key, line in _named_paths(src):
            names.setdefault(key, f"{rf.rel}:{line}")
    return out


def _read(path: Path) -> bytes | None:
    try:
        return read_source(path)
    except OSError:
        return None


def _named_paths(src: bytes):
    """((qualifier or None, name), line) for each `name = path` / `name = "path"` argument of each attribute."""
    for m in _ATTR_START.finditer(src):
        body = src[m.end() : _attribute_end(src, m.end() - 1)]
        if b"=" not in body:
            continue
        line = src.count(b"\n", 0, m.start()) + 1
        for pm in _ATTR_PATH.finditer(body):
            segs = [x.strip() for x in pm.group(1).decode(errors="replace").split("::")]
            if segs[-1] not in ("true", "false"):
                yield (segs[-2] if len(segs) > 1 else None, segs[-1]), line


def _attribute_end(src: bytes, open_bracket: int) -> int:
    """The offset of the `]` that closes the attribute's `[` (string contents are not scanned for brackets)."""
    depth, j = 0, open_bracket
    while j < len(src):
        c = src[j : j + 1]
        if c == b'"':
            k = src.find(b'"', j + 1)
            j = k if k > 0 else len(src)
        else:
            depth += {b"[": 1, b"]": -1}.get(c, 0)
            if depth == 0 and c == b"]":
                return j
        j += 1
    return j


def _modules(st: _RepoState) -> list[Module]:
    """Every module, inline ones included (``st.modules`` holds file modules only)."""
    out, stack, seen = [], [m for m in st.modules.values() if m.parent is None], set()
    while stack:
        m = stack.pop()
        if id(m) not in seen:
            seen.add(id(m))
            out.append(m)
            stack.extend(child for name in m.children for child in m.named(name))
    return out


class _PublicReach:
    """What a library crate exposes, at rustc's "reachable" level (see `public_reach`)."""

    def __init__(self, st: _RepoState, graph) -> None:
        self.st, self.graph = st, graph
        self.modules = _modules(st)
        self.types = self._lib_types()
        self.reach = {id(m) for m in self.modules if m.crate.kind == "lib" and m.parent is None}
        self.items: set[int] = set()  # items re-exported one by one

    def is_pub(self, item: Item) -> bool:
        """Whether the item's node is declared `pub` (restricted visibilities are not)."""
        node = self.graph.get_node(item.node_id) if item.node_id else None
        return node is not None and (node.metadata or {}).get("visibility") == "pub"

    def nameable(self) -> None:
        """Modules reached through `pub mod` from a crate root, and what their `pub use`s re-export, to a fixed point."""
        while self._reach_modules() | self._reach_uses():
            pass

    def _reach_modules(self) -> bool:
        before = len(self.reach)
        for m in self.modules:
            if id(m) in self.reach:
                self.reach.update(id(child) for name in m.public_children for child in m.named(name))
        return len(self.reach) != before

    def _reach_uses(self) -> bool:
        added = False
        for m in self.modules:
            for use in m.uses if id(m) in self.reach else ():
                for target in use.targets if use.public else ():
                    added |= self._reach_target(target)
        return added

    def _reach_target(self, use_target) -> bool:
        # A variant carries its enum and a third field, the variant name. Its users can call the enum's methods.
        kind, target = use_target[:2]
        if kind == "module" and id(target) not in self.reach:
            self.reach.add(id(target))
            return True
        if kind in ("item", "variant") and id(target) not in self.items and self.is_pub(target):
            self.items.add(id(target))
            return True
        return False

    def exposed(self) -> set[int]:
        """The nameable `pub` items, and every `pub` type named in their signatures, fields and members."""
        exposed = {id(i): i for i in self.st.items.values() if self._nameable(i)}
        work = list(exposed.values())
        while work:
            item = work.pop()
            for declaration in (item, *self._seen_members(item)):
                for found in self._signature_types(declaration):
                    if id(found) not in exposed and self.is_pub(found):
                        exposed[id(found)] = found
                        work.append(found)
        return set(exposed)

    def _lib_types(self) -> dict[str, dict[str, list[Item]]]:
        """Per library crate root: type name -> the types of that name."""
        types: dict[str, dict[str, list[Item]]] = defaultdict(lambda: defaultdict(list))
        for item in self.st.items.values():
            if item.kind in _TYPE_KINDS and item.module.crate.kind == "lib":
                types[item.module.crate.root][item.name].append(item)
        return types

    def _nameable(self, item: Item) -> bool:
        return item.module.crate.kind == "lib" and self.is_pub(item) and (id(item) in self.items or id(item.module.real) in self.reach)

    def _signature_types(self, item: Item) -> Iterator[Item]:
        """Resolve aliases where the signature is written. An impl can import different names from its owner."""
        signature = " ".join(filter(None, _type_texts(item)))
        for name in set(_WORD.findall(signature)):
            yield from self.types[item.module.crate.root].get(name, ())
        for path in set(_TYPE_PATH.findall(signature)).difference(item.generics):
            yield from self._imported_types(item.module, tuple(map(str.strip, path.split("::"))))

    def _imported_types(self, module: Module, path: tuple[str, ...]) -> Iterator[Item]:
        """Look up the binding in the named module, so other::Handle cannot pick up a local Handle."""
        *prefix, name = path
        if prefix:
            resolver = self.st.resolver
            assert resolver is not None
            scope = resolver.resolve(module, tuple(prefix), ns="type")
            owner = scope[1] if scope else None
            if not isinstance(owner, Module):
                return
            module = owner
        # Each cfg branch may bind the same local name to a different type. Keep all resolved imports.
        for use in module.uses:
            for target in use.targets if use.name == name else ():
                if target[0] == "item" and target[1].kind in _TYPE_KINDS:
                    yield target[1]

    def _seen_members(self, item: Item) -> list[Item]:
        """The members callers outside see: all of a trait's, a trait impl's, and `pub` ones."""
        members = (m for group in item.members.values() for m in group)
        return [m for m in members if item.kind == "trait" or m.trait is not None or self.is_pub(m)]


def _type_texts(item: Item) -> list[str | None]:
    """The type texts of an item's own signature, alias, fields, variants and supertraits."""
    return [
        item.ret,
        item.alias_of,
        *(t for _n, t in item.params),
        *item.fields.values(),
        *(t for fields in item.variants.values() for t in fields.values()),
        *item.supertraits,
    ]


def _public_reach(st: _RepoState, graph) -> set[int]:
    """ids of the items a library crate exposes, as rustc's "reachable" level counts them:
    - nameable from outside: `pub`, in a module reached through `pub mod` from the crate root, or re-exported by a
      `pub use` in such a module (a module, a glob of one, or one item);
    - a `pub` type of the crate named in the signature or fields of an exposed item, or of an exposed type's
      members. mini-redis never re-exports `BlockingSubscriber`, but `BlockingClient::subscribe` returns one, so
      its `pub` methods are public API. Match type names across the crate and import bindings in the declaring module."""
    reach = _PublicReach(st, graph)
    reach.nameable()
    return reach.exposed()


def _named(names: dict[tuple[str | None, str], str], item: Item) -> str | None:
    """Where an attribute of the crate names this function: `Type::name` for a method, `name` for either, and for a function a path
    through its module (`parse::port`) or from another one (`super::port`, `crate::port`)."""
    if item.owner_item is not None:
        return names.get((item.owner_item.name, item.name)) or names.get((None, item.name))
    module = item.module.path[-1] if item.module.path else item.module.crate.name
    before = (None, module, "self", "super", "crate")
    return next((names[qualifier, item.name] for qualifier in before if (qualifier, item.name) in names), None)


@dataclass
class _Roots:
    """What the root rules need to know about the repository."""

    exposed: set[int]  # ids of the items a library exposes
    attr_names: dict[str, dict[tuple[str | None, str], str]]  # per crate root: paths attributes name
    implemented: set[str]  # node ids of trait methods an impl implements
    trait_impl: dict[str, str]  # node id of an impl method -> the trait it implements
    macros: AttributeMacros
    serde: SerdeCalls

    def reason(self, node_id: str, item: Item, node) -> str | None:
        """The first root rule the function or method matches, as "alive_<category>: why"; None for none."""
        return next((r for rule in _ROOT_RULES if (r := rule(self, node_id, item, node)) is not None), None)


def _implements_trait(roots: _Roots, node_id: str, item: Item, node) -> str | None:
    return f"alive_protocol: implements `{roots.trait_impl[node_id]}`" if node_id in roots.trait_impl else None


def _entry_main(roots: _Roots, node_id: str, item: Item, node) -> str | None:
    crate = item.module.crate
    if item.kind == "fn" and item.name == "main" and item.module.parent is None and crate.kind in _ENTRY:
        return f"alive_entry: `main` of the {_ENTRY[crate.kind]} `{crate.name}`"
    if "panic_handler" in (node.decorators or ()):  # Rust Reference, "The panic_handler attribute"
        return "alive_entry: the panic handler, which the compiler calls"
    return None


def _named_in_attribute(roots: _Roots, node_id: str, item: Item, node) -> str | None:
    where = _named(roots.attr_names.get(item.module.crate.root, {}), item)
    return f"alive_reference: named in an attribute at {where}" if where is not None else None


def _called_by_serde(roots: _Roots, node_id: str, item: Item, node) -> str | None:
    return roots.serde.roots.get(node_id)


def _foreign(roots: _Roots, node_id: str, item: Item, node) -> str | None:
    if node.metadata.get("foreign"):
        return "alive_exported: called from foreign code (`extern` block)"
    if any(_FOREIGN_ATTR.match(a) for a in node.decorators or ()):
        return "alive_exported: called from foreign code"
    return None


def _trait_member(roots: _Roots, node_id: str, item: Item, node) -> str | None:
    """A trait's declaration of a method: public API of a public trait, or the declaration an impl implements."""
    trait = item.owner_item if item.kind == "method" else None
    if trait is None or trait.kind != "trait":
        return None
    if id(trait) in roots.exposed:
        return f"alive_public_api: member of the public trait `{trait.name}` of crate `{item.module.crate.name}`"
    return f"alive_protocol: declared by `{trait.name}`, implemented by an impl" if node_id in roots.implemented else None


def _public_member(roots: _Roots, node_id: str, item: Item, node) -> str | None:
    """A `pub` method of an exposed type (a trait's methods are `_trait_member`'s)."""
    owner = item.owner_item if item.kind == "method" else None
    if owner is None or owner.kind == "trait" or node.metadata.get("visibility") != "pub" or id(owner) not in roots.exposed:
        return None
    return f"alive_public_api: public API of crate `{item.module.crate.name}`"


def _public_function(roots: _Roots, node_id: str, item: Item, node) -> str | None:
    """An exposed free function (a method is public API only through its type: `_public_member`)."""
    if item.kind == "method" or id(item) not in roots.exposed:
        return None
    return f"alive_public_api: public API of crate `{item.module.crate.name}`"


# in order: the first that matches is the reason
_ROOT_RULES = (
    _implements_trait,
    _entry_main,
    _named_in_attribute,
    _called_by_serde,
    _foreign,
    _trait_member,
    _public_member,
    _public_function,
)


def _given_to_a_macro(node: Node) -> str | None:
    macro = (node.metadata or {}).get("in_macro_call")
    return f"the macro `{macro}!` gets this function, and may make a test of it or hand it out" if macro else None


def mark_roots(graph, st: _RepoState, root: Path) -> Counter:
    """Write ``dead_code_root`` on the Rust functions and methods that are roots, and let functions and methods into
    dead code. Returns counts by reason category."""
    macros = AttributeMacros(st, graph, root)
    roots = _Roots(
        exposed=_public_reach(st, graph),
        attr_names=_attribute_names(st),
        implemented={e.target_id for e in graph.get_edges(edge_type=EdgeType.IMPLEMENTS)},
        trait_impl={method_id: "::".join(trait_path) for method_id, _m, _s, _p, trait_path in st.impl_links if trait_path},
        macros=macros,
        serde=serde_calls(st, graph, macros),
    )
    stats: Counter = Counter()
    judged: set[str] = set()
    for node_id, item in st.items.items():
        node = graph.get_node(node_id)
        if node is None or node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or item.kind == "macro":
            continue
        reason = roots.reason(node_id, item, node) if not node.metadata.get("orphan") else None
        if reason is None and not node.metadata.get("orphan"):
            reason, unsure = roots.macros.of(node_id, item, node.decorators or ())
            unsure = unsure or roots.serde.unsure.get(node_id) or _given_to_a_macro(node)
            if unsure is not None:
                node.metadata["dead_code_unsure"] = unsure
            elif node_id in st.unsure_methods:
                node.metadata["dead_code_unplaced"] = st.unsure_methods[node_id]
        stats[_mark(node, reason)] += 1
        judged.add(node.file_path)
    uses_are_resolved(graph, judged)
    return stats


def _mark(node, reason: str | None) -> str:
    """Write one function's verdict input; returns the category it counts in."""
    meta = node.metadata
    if meta.get("orphan"):  # outside every module tree: `include!`d or a build-script path may compile it
        return "orphan_skipped"
    meta.pop("dead_code_roots", None)
    if reason is None:
        return "graded"
    meta["dead_code_root"] = reason
    return reason.split(":", 1)[0]
