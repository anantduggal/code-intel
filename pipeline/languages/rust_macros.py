"""What an attribute macro does with a Rust function, for dead code: hand it out of the crate, leave it to the crate, or not known.

An attribute macro gets the item and puts other code in its place (Rust Reference, "Procedural macros"). ``#[pyfunction] fn total`` is
called from Python, and no Rust code says so. What a macro does is code of its crate, so it is not read from the project: `_HANDS_OUT`
and `_LEAVES` say it for the macros named there, each from its own source, with the version that was read. Every other macro is not known,
and a function that nothing uses is then only suspected, with the macro as the reason.

A macro is known by the package that it comes from, never by its name alone: through the ``use`` lines, a glob import, ``#[macro_use]
extern crate``, and the name that Cargo.toml gives the package. An attribute may stand on the function, on its ``impl``, or on a ``mod``
around it, and inside ``cfg_attr``. Two crates name the functions elsewhere: cxx in ``extern "Rust"`` of its bridge, and UniFFI in a
``.udl`` file that the build script names.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from pipeline import repo_files
from pipeline.languages.rust import _macro_attrs
from pipeline.source import read_source_text

if TYPE_CHECKING:
    from pipeline.languages.rust import Item, Module, _RepoState

# The attributes of the language: Rust Reference, "Built-in attributes index", and its tools, "Tool attributes" (Rust 1.100).
BUILT_IN = frozenset(
    """
    allow automatically_derived cfg cfg_attr cold collapse_debuginfo crate_name crate_type debugger_visualizer deny deprecated derive
    doc expect export_name feature forbid global_allocator ignore inline instruction_set link link_name link_ordinal link_section
    macro_export macro_use must_use naked no_builtins no_implicit_prelude no_link no_main no_mangle no_std non_exhaustive optimize
    panic_handler path proc_macro proc_macro_attribute proc_macro_derive recursion_limit repr should_panic target_feature test
    track_caller type_length_limit used warn windows_subsystem
    """.split()
)
TOOLS = frozenset({"clippy", "diagnostic", "miri", "rust_analyzer", "rustfmt"})
_PATH = re.compile(r"(?:unsafe\s*\(\s*)?((?:::\s*)?\w+(?:\s*::\s*\w+)*)\s*(?:\((.*)\)|=.*)?", re.DOTALL)
_PROC_MACRO = re.compile(r"proc_macro_attribute\b")
_SELF_TYPE = re.compile(r"\(\s*(?:mut\s+)?self\s*:\s*([^,)]+)")
_NAME = re.compile(r"\w+")
# UniFFI's interface files (https://mozilla.github.io/uniffi-rs/latest/udl/): what the build script names, and what is in one
_UDL_FILE = re.compile(r'"([^"\n]+\.udl)"')
_UDL_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_UDL_BLOCK = re.compile(r"(callback\s+)?\b(namespace|interface)\s+(\w+)[^{};]*\{([^{}]*)\}")
_UDL_MEMBER = re.compile(r"(\w+)\s*\(")
_UDL_NAME = re.compile(r"\bName\s*=\s*(\w+)")


@dataclass(frozen=True)
class _Gives:
    """What a macro hands out, and to whom: the function that it stands on, and of an ``impl`` or a ``mod`` the functions directly
    in it: "all", "pub", ``#[x]`` for those that carry the attribute x, ``!x(y)`` for all but those with ``#[x(y)]``, "" for none."""

    to: str
    members: str = ""


_JS, _PYTHON, _GRAPHQL = "JavaScript", "Python", "GraphQL"
_HANDS_OUT: dict[str, dict[str, _Gives]] = {
    # pyo3-macros-backend 0.30.1, pyimpl.rs `impl_methods`: a definition for every fn; module.rs `pymodule_module_impl`: in a
    # `mod`, the function marked `#[pymodule_init]` runs, the others are handed out by their own `#[pyfunction]`
    "pyo3": {"pyfunction": _Gives(_PYTHON), "pymodule": _Gives(_PYTHON, "#[pymodule_init]"), "pymethods": _Gives(_PYTHON, "all")},
    # napi-derive 3.9.0, parser/mod.rs: "it'd better only care methods decorated with `#[napi]` attribute"; lib.rs: `module_init`
    # and `module_exports` run as the module is loaded
    "napi-derive": {"napi": _Gives(_JS, "#[napi]"), "module_init": _Gives(_JS), "module_exports": _Gives(_JS)},
    # napi-derive-ohos 1.2.0, parser/mod.rs: the same
    "napi-derive-ohos": {"napi": _Gives(_JS, "#[napi]"), "module_init": _Gives(_JS), "module_exports": _Gives(_JS)},
    # wasm-bindgen-macro-support 0.2.130, parser.rs, `MacroParse for &mut syn::ImplItemFn`: a method that is not `pub` is left out
    "wasm-bindgen": {"wasm_bindgen": _Gives(_JS, "pub")},
    # wasm-bindgen-test-macro 0.3.80, lib.rs: the test runner calls them
    "wasm-bindgen-test": {"wasm_bindgen_test": _Gives("the test runner"), "wasm_bindgen_bench": _Gives("the test runner")},
    # tauri-macros 2.8.1, lib.rs: "Mark a function as a command handler", which the web view calls
    "tauri": {"command": _Gives("the web view"), "mobile_entry_point": _Gives("the mobile app")},
    # uniffi_macros 0.33.0, export/item.rs, `from_impl`: every fn becomes a constructor or a method
    "uniffi": {"export": _Gives("the foreign bindings", "all")},
    # anchor-syn 0.30.3, parser/program/instructions.rs: every fn of the module is an instruction or the fallback
    "anchor-lang": {"program": _Gives("the Solana runtime", "all")},
    # async-graphql-derive 7.2.1, object.rs: every fn is a field but those with `#[graphql(skip)]`; the other two alike
    "async-graphql": {
        "Object": _Gives(_GRAPHQL, "!graphql(skip)"),
        "ComplexObject": _Gives(_GRAPHQL, "!graphql(skip)"),
        "Subscription": _Gives(_GRAPHQL, "!graphql(skip)"),
    },
    # zbus_macros 6.8.0, iface.rs: every fn is a method, a property, a signal, or saves and resumes the state
    "zbus": {"interface": _Gives("D-Bus", "all")},
    # poem-openapi-derive 5.1.16, api.rs: the functions with `#[oai(..)]` are operations
    "poem-openapi": {"OpenApi": _Gives("HTTP", "#[oai]")},
    # rocket_codegen 0.5.4, attribute/entry/launch.rs: "generates a `main` function that calls the attributed function"
    "rocket": {"launch": _Gives("the program's start")},
    # ctor 1.0.15, README: "Module initialization functions before main", and "Module shutdown functions" of its sister dtor
    "ctor": {"ctor": _Gives("the start of the program")},
    "dtor": {"dtor": _Gives("the end of the program")},
    # linkme-impl 0.3.40, element.rs: the function becomes an element of a slice that the linker puts together
    "linkme": {"distributed_slice": _Gives("a slice that the linker fills")},
}
# The package that a project names for macros of another one.
_SAME = {
    "pyo3-macros": "pyo3", "tauri-macros": "tauri", "uniffi_macros": "uniffi", "wasm-bindgen-macro": "wasm-bindgen",
    "wasm-bindgen-test-macro": "wasm-bindgen-test", "anchor-attribute-program": "anchor-lang", "async-graphql-derive": "async-graphql",
    "zbus_macros": "zbus", "poem-openapi-derive": "poem-openapi", "rocket_codegen": "rocket", "linkme-impl": "linkme",
    "tracing-attributes": "tracing", "tokio-macros": "tokio", "actix-web-codegen": "actix-web", "actix-macros": "actix-rt",
    "axum-macros": "axum", "rstest_macros": "rstest",
}  # fmt: skip
_ROUTES = "route get post put delete head options patch"
# Macros that put the function, or one that is called by its name, back into the crate and tell nobody of it: without a use in the crate it
# is as unused as before.
_LEAVES: dict[str, frozenset[str]] = {
    package: frozenset(names.split())
    for package, names in {
        "tracing": "instrument",  # tracing-attributes 0.1.32, expand.rs: the same function with a span in its body
        "async-recursion": "async_recursion",  # 1.2.0, expand.rs: the same function with a boxed body
        "async-trait": "async_trait",  # 0.1.92, expand.rs: the same methods with a boxed result
        "tokio": "main test",  # tokio-macros 2.7.2, entry.rs: the same function with a runtime around its body
        "actix-web": f"{_ROUTES} routes scope connect query trace main test",  # 4.7.0, route.rs: a type, for `App::service(name)`
        "rocket": f"{_ROUTES} catch main async_test",  # rocket_codegen 0.5.4, attribute/route: for `routes![name]`
        "axum": "debug_handler debug_middleware",  # axum-macros 0.5.1: checks beside the same function
        "napi-derive": "js_function contextless_function",  # 3.9.0, lib.rs: a callback, for `create_function(name)`
        "rstest": "rstest fixture",  # rstest_macros 0.29.1: tests, and functions that they call
        "test-case": "test_case",  # 3.4.1: tests
    }.items()
}


class _Macro(NamedTuple):
    package: str | None  # None: not known
    name: str


class HandedOut(NamedTuple):
    """Why a function is in use, or why nobody can say."""

    root: str | None = None
    unsure: str | None = None


class AttributeMacros:
    """The attribute macros of a repository, and what they do with its functions."""

    def __init__(self, st: _RepoState, graph, root: Path) -> None:
        self.st, self.graph = st, graph
        self._known: dict[tuple[int, str], tuple[_Macro, ...]] = {}
        self._globs: dict[int, tuple[str, ...]] = {}
        self._elsewhere = {**self._in_interface_files(root), **self._bridged()}

    def of(self, node_id: str, item: Item, decorators: Iterable[str]) -> HandedOut:
        if node_id in self._elsewhere:
            return HandedOut(root=self._elsewhere[node_id])
        own = list(decorators)
        module, unsure = item.module, None
        outer_macro = False
        node = self.graph.get_node(node_id)
        direct = not (node.metadata or {}).get("local")  # whether it stands directly in the impl or mod that is looked at
        for kind, attrs in item.around:
            if kind == "mod_item":
                module = module.parent or module
            for macro in self._macros(module, attrs):
                outer_macro = True
                gives = _gives(macro)
                if gives is not None and gives.members:
                    if direct and self._is_member(gives.members, node_id, own):
                        return HandedOut(root=_root(macro, gives))
                elif gives is None and not _leaves(macro):
                    unsure = unsure or _unsure(macro)
            direct = False
        for macro in self._macros(item.module, own):
            gives = _gives(macro)
            if gives is not None:
                return HandedOut(root=_root(macro, gives))
            if not _leaves(macro) and not (outer_macro and macro.package is None):  # else a mark for the macro around it
                unsure = unsure or _unsure(macro)
        return HandedOut(unsure=unsure)

    def _is_member(self, members: str, node_id: str, own: list[str]) -> bool:
        if members == "pub":
            return (self.graph.get_node(node_id).metadata or {}).get("visibility") == "pub"
        marks = [(path[-1], args) for path, args in _paths(own)]
        if members.startswith("!"):
            name, _, arg = members[1:-1].partition("(")
            return not any(mark == name and re.search(rf"\b{arg}\b(?!\s*=\s*false)", args) for mark, args in marks)
        return members == "all" or any(mark == members.strip("#[]") for mark, _ in marks)

    def _macros(self, module: Module, attrs: Iterable[str]) -> Iterator[_Macro]:
        for path, _args in _paths(attrs):
            if (len(path) == 1 and path[0] in BUILT_IN) or (len(path) > 1 and path[0] in TOOLS):
                continue
            key = (id(module), "::".join(path))
            if key not in self._known:
                self._known[key] = (self._resolve(module, path),)
            yield from self._known[key]

    def _resolve(self, module: Module, path: tuple[str, ...]) -> _Macro:
        """The package that a macro comes from. Not known: a name that no import gives, and that no known package in reach has."""
        res = self.st.resolver
        assert res is not None
        for found in (res.resolve(module, path, macro=True), res.resolve(module, path, ns="value")):
            if found is None:
                continue
            named: list[str] = [part for part in found[1] if part] if found[0] == "external" else []
            if len(named) > 1:  # one part alone is a crate, and `#[napi]` may stand beside a crate `napi`
                return _Macro(_package(module.crate.deps.get(named[0], named[0])), named[-1])
            node = self.graph.get_node(found[1].node_id) if found[0] == "item" and found[1].node_id else None
            if node is not None and any(_PROC_MACRO.match(a) for a in node.decorators or ()):  # a function of a crate of the workspace
                return _Macro(_package(found[1].module.crate.package), found[1].name)
        if len(path) == 1:
            for package in self._in_reach(module):
                if path[0] in _HANDS_OUT.get(package, {}) or path[0] in _LEAVES.get(package, ()):
                    return _Macro(package, path[0])
        return _Macro(None, "::".join(path))

    def _in_reach(self, module: Module) -> tuple[str, ...]:
        """The packages whose names a glob import or ``#[macro_use] extern crate`` brings into a module."""
        if id(module) not in self._globs:
            res = self.st.resolver
            assert res is not None
            idents = [name for name, _macros in module.crate.macro_imports]
            seen, todo = {id(module)}, [module]
            while todo:
                for use in todo.pop().uses:
                    if not use.glob or not use.visible_from(module):
                        continue
                    found = res.resolve(use.module, use.path, ns="type")
                    if found is not None and found[0] == "external":
                        idents.extend(part for part in found[1][:2] if part)
                    elif found is not None and found[0] == "module" and id(found[1]) not in seen:
                        seen.add(id(found[1]))
                        todo.append(found[1])
            deps = module.crate.deps
            self._globs[id(module)] = tuple(dict.fromkeys(_package(deps.get(i, i)) for i in idents))
        return self._globs[id(module)]

    def _bridged(self) -> dict[str, str]:
        """The functions that a ``#[cxx::bridge]`` module declares in ``extern "Rust"``: C++ calls the function of that name beside the
        bridge, or the method of the type that ``self`` has (cxxbridge-macro 1.0.206, expand.rs, `super::#invoke`)."""
        out: dict[str, str] = {}
        res = self.st.resolver
        for node_id, item in self.st.items.items():
            if item.block is None or item.block[0] != "Rust" or res is None:
                continue
            home = item.module.parent
            attrs = next((attrs for kind, attrs in item.around if kind == "mod_item"), ())
            if home is None or _Macro("cxx", "bridge") not in self._macros(home, attrs):
                continue
            node = self.graph.get_node(node_id)
            marks = {path[-1]: args for path, args in _paths(node.decorators or ())}
            name = marks.get("rust_name", "").strip(' "=') or item.name
            owner = marks.get("Self", "").strip(' "=') or _self_type(node.parameters or "", item.block[1])
            found = res.resolve(home, (owner,), ns="type") if owner else res.resolve(home, (name,), ns="value")
            if owner and found is not None and found[0] == "item":
                found = next((("item", member) for member in found[1].members.get(name, ())), None)
            if found is not None and found[0] == "item":
                out[found[1].node_id] = "alive_exported: called from C++ through `#[cxx::bridge]`"
        return out

    def _in_interface_files(self, root: Path) -> dict[str, str]:
        """The functions and methods that UniFFI's interface files define "externally from your Rust code"; ``constructor()`` calls
        ``new()``, or what ``[Name=..]`` says (https://mozilla.github.io/uniffi-rs/latest/udl/interfaces.html)."""
        out: dict[str, str] = {}
        res = self.st.resolver
        assert res is not None
        for crate in self.st.crates:
            script = self.st.files.get(crate.root) if crate.kind == "build" else None
            lib = next((c for c in self.st.crates if c.kind == "lib" and c.manifest_dir == crate.manifest_dir), None)
            home = self.st.modules.get(lib.root) if lib is not None else None
            if script is None or home is None or "uniffi" not in map(_package, crate.deps.values()):
                continue
            for name in _UDL_FILE.findall(read_source_text(script.abs_path, encoding="utf-8", errors="replace")):
                # a build script runs in the folder of its package (Cargo Book, "Build Scripts", "Life Cycle of a Build Script")
                path = script.abs_path.parents[crate.root.removeprefix(f"{crate.manifest_dir}/").count("/")] / name
                if not repo_files.is_file(root, path):
                    continue
                for owner, member in _udl_names(repo_files.read_text(root, path, errors="replace")):
                    found = res.resolve(home, (owner,), ns="type") if owner else res.resolve(home, (member,), ns="value")
                    if owner and found is not None and found[0] == "item":
                        found = next((("item", m) for m in found[1].members.get(member, ())), None)
                    if found is not None and found[0] == "item":
                        out[found[1].node_id] = f"alive_exported: handed to the foreign bindings by {name}"
        return out


def _udl_names(text: str) -> Iterator[tuple[str | None, str]]:
    """(interface or None, function) of everything that Rust implements in a UniFFI interface file."""
    for callback, kind, name, body in _UDL_BLOCK.findall(_UDL_COMMENT.sub(" ", text)):
        if callback:  # the other language implements it
            continue
        for part in body.split(";"):
            member = _UDL_MEMBER.search(re.sub(r"\[[^\]]*\]", " ", part))
            if member is not None:
                renamed = _UDL_NAME.search(part)
                called = (renamed[1] if renamed else "new") if member[1] == "constructor" else member[1]
                yield (name if kind == "interface" else None), called


def _gives(macro: _Macro) -> _Gives | None:
    return _HANDS_OUT.get(macro.package or "", {}).get(macro.name)


def _leaves(macro: _Macro) -> bool:
    return macro.name in _LEAVES.get(macro.package or "", ())


def _root(macro: _Macro, gives: _Gives) -> str:
    return f"alive_exported: handed to {gives.to} by `#[{macro.name}]` of `{macro.package}`"


def _unsure(macro: _Macro) -> str:
    whose = f" of `{macro.package}`" if macro.package else ""
    return f"the macro `#[{macro.name}]`{whose} gets this function, and may hand it out of the crate"


def _package(name: str) -> str:
    """One name for the packages that share their macros; a crate's name in code has "_" where its package may have "-"."""
    for known in (name, name.replace("_", "-")):
        if known in _SAME or known in _HANDS_OUT or known in _LEAVES:
            return _SAME.get(known, known)
    return name


def _self_type(parameters: str, declared: tuple[str, ...]) -> str | None:
    """The type of a bridged method: the one that ``self`` is written with, else the only one that its block declares."""
    written = _SELF_TYPE.match(parameters)
    if written is not None:
        return next((w for w in reversed(_NAME.findall(re.sub(r"'\w+", "", written[1]))) if w != "mut"), None)
    has_self = re.match(r"\(\s*&?\s*(?:'\w+\s+)?(?:mut\s+)?self\b", parameters)
    return declared[0] if has_self and len(declared) == 1 else None


def _paths(attrs: Iterable[str]) -> Iterator[tuple[tuple[str, ...], str]]:
    """(path, what stands behind it) of each attribute, those in ``cfg_attr`` too."""
    for attr in _macro_attrs(attrs):
        found = _PATH.match(attr.strip())
        if found is not None:
            yield tuple(part.strip() for part in found[1].split("::")), found[2] or attr.partition("=")[2]
