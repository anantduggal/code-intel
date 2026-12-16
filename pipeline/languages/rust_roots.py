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
- a function an attribute names (`#[arg(value_parser = parse_millis)]`, `#[serde(default = "default_port")]`): the
  derive expands into its call.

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
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind

if TYPE_CHECKING:
    from pipeline.languages.rust import Item, Module, _RepoState

_ENTRY = {"bin": "binary", "example": "example", "build": "build script", "test": "test", "bench": "bench"}
_FOREIGN_ATTR = re.compile(r"(?:unsafe\s*\(\s*)?(no_mangle|export_name)\b")  # attribute text without `#[`
_ATTR_START = re.compile(rb"#!?\s*\[")
_WORD = re.compile(r"[A-Za-z_]\w*")
_TYPE_KINDS = ("struct", "union", "enum", "trait", "alias")
# `name = path`, `name = "path"`: the value of an attribute argument that may name a function
_ATTR_PATH = re.compile(rb'=\s*"?((?:[A-Za-z_]\w*\s*::\s*)*[A-Za-z_]\w*)"?')


def _attribute_names(st: _RepoState) -> dict[str, dict[tuple[str | None, str], str]]:
    """Per crate root: (qualifier or None, name) -> "file:line" of each path an attribute argument names."""
    out: dict[str, dict[tuple[str | None, str], str]] = {}
    for path in sorted(st.files):
        rf = st.files[path]
        if rf.module is None:
            continue
        try:
            src = rf.abs_path.read_bytes()
        except OSError:
            continue
        names = out.setdefault(rf.module.crate.root, {})
        for m in _ATTR_START.finditer(src):
            depth, j = 0, m.end() - 1
            while j < len(src):  # the attribute's own brackets (string contents are not scanned for brackets)
                c = src[j : j + 1]
                if c == b'"':
                    k = src.find(b'"', j + 1)
                    j = k if k > 0 else len(src)
                elif c == b"[":
                    depth += 1
                elif c == b"]":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            body = src[m.end() : j]
            if b"=" not in body:
                continue
            line = src.count(b"\n", 0, m.start()) + 1
            for pm in _ATTR_PATH.finditer(body):
                segs = [x.strip() for x in pm.group(1).decode(errors="replace").split("::")]
                if segs[-1] not in ("true", "false"):
                    names.setdefault((segs[-2] if len(segs) > 1 else None, segs[-1]), f"{rf.rel}:{line}")
    return out


def _modules(st: _RepoState) -> list[Module]:
    """Every module, inline ones included (``st.modules`` holds file modules only)."""
    out, stack, seen = [], [m for m in st.modules.values() if m.parent is None], set()
    while stack:
        m = stack.pop()
        if id(m) not in seen:
            seen.add(id(m))
            out.append(m)
            stack.extend(m.children.values())
    return out


def _public_reach(st: _RepoState, graph) -> set[int]:
    """ids of the items a library crate exposes, as rustc's "reachable" level counts them:
    - nameable from outside: `pub`, in a module reached through `pub mod` from the crate root, or re-exported by a
      `pub use` in such a module (a module, a glob of one, or one item);
    - a `pub` type of the crate named in the signature or fields of an exposed item, or of an exposed type's
      members. mini-redis never re-exports `BlockingSubscriber`, but `BlockingClient::subscribe` returns one, so
      its `pub` methods are public API. Names are matched without paths: a clash only adds roots."""

    def is_pub(item: Item) -> bool:
        node = graph.get_node(item.node_id) if item.node_id else None
        return node is not None and (node.metadata or {}).get("visibility") == "pub"

    modules = _modules(st)
    reach: set[int] = set()
    items: set[int] = set()
    changed = True
    while changed:
        changed = False
        for m in modules:
            if id(m) in reach or m.crate.kind != "lib":
                continue
            if m.parent is None or (m.public and id(m.parent) in reach):
                reach.add(id(m))
                changed = True
        for m in modules:
            if id(m) not in reach:
                continue
            for use in m.uses:
                if not use.public or use.target is None:
                    continue
                if use.target[0] == "module" and id(use.target[1]) not in reach:
                    reach.add(id(use.target[1]))
                    changed = True
                elif use.target[0] == "item" and id(use.target[1]) not in items and is_pub(use.target[1]):
                    items.add(id(use.target[1]))
                    changed = True
    types: dict[str, dict[str, list[Item]]] = defaultdict(lambda: defaultdict(list))
    for item in st.items.values():
        if item.kind in _TYPE_KINDS and item.module.crate.kind == "lib":
            types[item.module.crate.root][item.name].append(item)
    exposed = {
        id(i): i for i in st.items.values() if i.module.crate.kind == "lib" and is_pub(i) and (id(i) in items or id(i.module) in reach)
    }
    work = list(exposed.values())
    while work:
        item = work.pop()
        texts = [
            item.ret,
            item.alias_of,
            *(t for _n, t in item.params),
            *item.fields.values(),
            *(t for fields in item.variants.values() for t in fields.values()),
            *item.supertraits,
        ]
        for group in item.members.values():  # what callers outside see of an exposed type or trait
            for member in group:
                if item.kind == "trait" or member.trait is not None or is_pub(member):
                    texts.extend([member.ret, *(t for _n, t in member.params)])
        for name in {w for t in texts if t for w in _WORD.findall(t)}:
            for found in types[item.module.crate.root].get(name, ()):
                if id(found) not in exposed and is_pub(found):
                    exposed[id(found)] = found
                    work.append(found)
    return set(exposed)


def _named(names: dict[tuple[str | None, str], str], item: Item) -> str | None:
    """Where an attribute of the crate names this function: `Type::name` for a method, a bare `name` for either."""
    owner = item.owner_item.name if item.owner_item is not None else None
    return names.get((owner, item.name)) if owner is not None and (owner, item.name) in names else names.get((None, item.name))


def mark_roots(graph, st: _RepoState) -> Counter:
    """Write ``dead_code_root`` on the Rust functions and methods that are roots, and let functions and methods into
    dead code. Returns counts by reason category."""
    exposed = _public_reach(st, graph)
    attr_names = _attribute_names(st)
    implemented = {e.target_id for e in graph.get_edges(edge_type=EdgeType.IMPLEMENTS)}
    trait_impl = {method_id: "::".join(trait_path) for method_id, _m, _s, _p, trait_path in st.impl_links if trait_path}
    stats: Counter = Counter()
    for node_id, item in st.items.items():
        node = graph.get_node(node_id)
        if node is None or node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or item.kind == "macro":
            continue
        meta = node.metadata
        if meta.get("orphan"):  # outside every module tree: `include!`d or a build-script path may compile it
            stats["orphan_skipped"] += 1
            continue
        meta.pop("dead_code_roots", None)
        crate = item.module.crate
        reason = None
        if node_id in trait_impl:
            reason = f"alive_protocol: implements `{trait_impl[node_id]}`"
        elif item.kind == "fn" and item.name == "main" and item.module.parent is None and crate.kind in _ENTRY:
            reason = f"alive_entry: `main` of the {_ENTRY[crate.kind]} `{crate.name}`"
        elif (where := _named(attr_names.get(crate.root, {}), item)) is not None:
            reason = f"alive_reference: named in an attribute at {where}"
        elif meta.get("foreign") or any(_FOREIGN_ATTR.match(a) for a in node.decorators or ()):
            reason = "alive_exported: called from foreign code" + (" (`extern` block)" if meta.get("foreign") else "")
        elif item.kind == "method" and item.owner_item is not None and item.owner_item.kind == "trait":
            trait = item.owner_item
            if id(trait) in exposed:
                reason = f"alive_public_api: member of the public trait `{trait.name}` of crate `{crate.name}`"
            elif node_id in implemented:
                reason = f"alive_protocol: declared by `{trait.name}`, implemented by an impl"
        elif item.kind == "method":
            owner = item.owner_item
            if owner is not None and meta.get("visibility") == "pub" and id(owner) in exposed:
                reason = f"alive_public_api: public API of crate `{crate.name}`"
        elif id(item) in exposed:
            reason = f"alive_public_api: public API of crate `{crate.name}`"
        if reason is not None:
            meta["dead_code_root"] = reason
            stats[reason.split(":", 1)[0]] += 1
        else:
            stats["graded"] += 1
    return stats
