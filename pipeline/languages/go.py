"""Go: definitions from the vendored tags query, imports by go.mod module path, calls with local type inference.

Graph model (same id shapes as Python):
  Function  ``{path}:{name}:Function``          qualified ``{import_path}:{name}``
  Method    ``{path}:{Type}.{name}:Method``     qualified ``{import_path}:{Type}.{name}``, DEFINES from its type
  Type      ``{path}:{Type}:Class|Interface|TypeAlias``
  IMPORTS   file -> every non-test file of an imported package of the module; file -> ExternalModule otherwise
  CALLS     same package (tier same_file; metadata scope file|package), imported package (import_resolved),
            method on a receiver of known type (receiver_method, 0.8), and calls through an interface to the
            module types that embed or implement it (receiver_method, 0.5, metadata dispatch=interface).
            Function-value calls are not resolved; builtins and type conversions are not calls.

Go build rules apply: directories named ``testdata`` or starting with ``_`` or ``.`` hold no packages; ``vendor/``,
``*.pb.go`` and files marked "Code generated ... DO NOT EDIT" are skipped; ``_test.go`` files are kept (is_test),
an external test package ``foo_test`` gets the import path ``<pkg>_test``.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline import repo_files
from pipeline.languages.base import BaseLanguagePlugin
from pipeline.languages.engine import Grammar, LanguageSpec, text
from pipeline.source import read_source

logger = logging.getLogger(__name__)

GO_BUILTINS = frozenset(
    "append cap clear close complex copy delete imag len make max min new panic print println real recover".split()
)
GO_BASIC_TYPES = frozenset(
    "bool byte complex64 complex128 error float32 float64 int int8 int16 int32 int64 rune string uint uint8 "
    "uint16 uint32 uint64 uintptr any comparable".split()
)
SPEC = LanguageSpec(
    id="go",
    extensions=frozenset({".go"}),
    grammar_module="tree_sitter_go",
    queries=("go-tags.scm", "go.scm"),
    builtins=GO_BUILTINS,
    default_excludes=("vendor/", "*.pb.go", "testdata/"),
)
_GENERATED = re.compile(r"^// Code generated .* DO NOT EDIT\.$", re.M)


@dataclass(frozen=True)
class TypeRef:
    pkg: str  # import path
    name: str


@dataclass
class TypeInfo:
    node_id: str
    kind: NodeKind
    fields: dict[str, TypeRef] = field(default_factory=dict)
    embedded: list[TypeRef] = field(default_factory=list)
    methods: dict[str, str] = field(default_factory=dict)  # name -> node id
    field_elems: dict[str, TypeRef] = field(default_factory=dict)  # slice/array/map field -> element type


@dataclass
class GoPackage:
    import_path: str
    name: str
    files: list[str] = field(default_factory=list)  # graph paths
    funcs: dict[str, str] = field(default_factory=dict)  # name -> node id
    results: dict[str, TypeRef] = field(default_factory=dict)  # func name -> first result type
    method_results: dict[tuple[str, str], TypeRef] = field(default_factory=dict)
    types: dict[str, TypeInfo] = field(default_factory=dict)


@dataclass
class GoFile:
    path: str  # graph path
    abs_path: Path
    package: GoPackage
    imports: dict[str, str] = field(default_factory=dict)  # alias -> import path
    dot_imports: list[str] = field(default_factory=list)
    is_test: bool = False


def _module_paths(root: Path) -> dict[str, str]:
    """Repository-relative directory -> module path, for every go.mod under root (nearest wins)."""
    mods: dict[str, str] = {}
    gomods = list(root.rglob("go.mod"))
    repo_files.look_for_listed(root, "go.mod")
    for gomod in gomods:
        rel = gomod.parent.relative_to(root).as_posix()
        if any(part in ("vendor", "testdata") or part.startswith((".", "_")) for part in PurePosixPath(rel).parts):
            continue
        if not repo_files.is_file(root, gomod):
            continue
        m = re.search(r"^module\s+(\S+)", repo_files.read_text(root, gomod, errors="replace"), re.M)
        if m:
            mods["" if rel == "." else rel] = m.group(1).strip('"')
    return mods


def _import_path(rel_dir: str, mods: dict[str, str]) -> str | None:
    d = rel_dir
    while True:
        if d in mods:
            sub = rel_dir[len(d) :].lstrip("/") if d else rel_dir
            return mods[d] + ("/" + sub if sub else "")
        if not d:
            return None
        d = str(PurePosixPath(d).parent)
        d = "" if d == "." else d


def default_alias(path: str) -> str:
    """Package name a plain import binds (gopkg.in/yaml.v3 -> yaml, example.com/api/v2 -> api)."""
    parts = path.split("/")
    last = parts[-1]
    if re.fullmatch(r"v\d+", last) and len(parts) > 1:
        last = parts[-2]
    last = re.sub(r"\.v\d+$", "", last)
    return last.replace("-", "_").removeprefix("go_")


class GoPlugin(BaseLanguagePlugin):
    id = "go"
    display_name = "Go"
    extensions = SPEC.extensions
    maturity = "L3"
    grammar_module = SPEC.grammar_module

    dispatch = "wrappers"  # interface calls: "wrappers" (see dispatch_targets) or "off"

    def __init__(self) -> None:
        self._grammar = Grammar(SPEC)
        self._sigs: dict[str, tuple] = {}  # method node id (or "iface:<pkg>.<T>.<m>") -> signature
        self._files: dict[str, GoFile] = {}
        self._packages: dict[str, GoPackage] = {}
        self._dispatch_by_name: dict[str, list[tuple[TypeRef, str]]] = defaultdict(list)

    # -- ownership ---------------------------------------------------------------------------------------------
    def owns(self, rel_path: str) -> bool:
        p = PurePosixPath(rel_path)
        if p.suffix != ".go" or rel_path.endswith(".pb.go"):
            return False
        return not any(part in ("vendor", "testdata") or part.startswith((".", "_")) for part in p.parts[:-1])

    # -- parse ---------------------------------------------------------------------------------------------------
    def parse(self, graph, symtab, ctx):
        mods = _module_paths(ctx.root)
        mount = ctx.mount
        files = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.startswith(mount)
                 and self.owns(n.file_path[len(mount):])]
        ctx.log(f"Parsing {len(files)} Go files...")
        parsed = 0
        for fnode in sorted(files, key=lambda n: n.file_path):
            rel = fnode.file_path[len(mount):]
            abs_path = ctx.root / rel
            try:
                source = read_source(abs_path)
            except OSError:
                continue
            head = source[:2048].decode("utf-8", errors="replace")
            if _GENERATED.search(head):
                continue
            rel_dir = str(PurePosixPath(rel).parent)
            ipath = _import_path("" if rel_dir == "." else rel_dir, mods)
            if ipath is None:
                ipath = "./" + ("" if rel_dir == "." else rel_dir)
            self._parse_file(graph, symtab, fnode, abs_path, source, ipath)
            parsed += 1
        self._link_methods(graph)
        ctx.log(f"Parsed {parsed} Go files, {len(self._packages)} packages")
        return graph

    def _parse_file(self, graph, symtab, fnode: Node, abs_path: Path, source: bytes, ipath: str) -> None:
        tree = self._grammar.parse(source)
        root = tree.root_node
        path = fnode.file_path
        is_test = path.endswith("_test.go")
        pkg_name = ""
        for child in root.children:
            if child.type == "package_clause":
                ident = next((c for c in child.children if c.type == "package_identifier"), None)
                pkg_name = text(ident, source) if ident else ""
        if is_test and pkg_name.endswith("_test"):
            ipath = ipath + "_test"
        pkg = self._packages.setdefault(ipath, GoPackage(ipath, pkg_name))
        pkg.files.append(path)
        gf = GoFile(path=path, abs_path=abs_path, package=pkg, is_test=is_test)
        self._files[path] = gf
        seen_ids: set[str] = set()

        def add(node: Node, parent_id: str) -> None:
            if node.id in seen_ids:  # e.g. several init() in one file
                node = dataclasses.replace(node, id=f"{node.id[: -len(node.kind) - 1]}#{node.start_line}:{node.kind}")
            seen_ids.add(node.id)
            graph.add_node(node)
            graph.add_edge(Edge(source_id=parent_id, target_id=node.id, type=EdgeType.DEFINES))
            symtab.add(node)

        for _pattern, caps in self._grammar.matches(root):
            if "import" in caps:
                self._add_import(gf, caps, source)
            elif "definition.function" in caps:
                decl, name = caps["definition.function"][0], text(caps["name"][0], source)
                node = Node(id=f"{path}:{name}:{NodeKind.FUNCTION}", name=name, kind=NodeKind.FUNCTION, file_path=path,
                            start_line=decl.start_point[0] + 1, end_line=decl.end_point[0] + 1,
                            qualified_name=f"{ipath}:{name}", parameters=self._params_text(decl, source),
                            is_test=is_test, source=text(decl, source)[:4000],
                            metadata={"language": "go", "exported": name[:1].isupper()})
                add(node, fnode.id)
                if name not in pkg.funcs:
                    pkg.funcs[name] = node.id
                res = self._result_type(decl, source, gf)
                if res:
                    pkg.results[name] = res
            elif "definition.type" in caps:
                spec, name = caps["definition.type"][0], text(caps["name"][0], source)
                tnode = spec.child_by_field_name("type")
                kind = NodeKind.INTERFACE if tnode is not None and tnode.type == "interface_type" else NodeKind.CLASS
                node = Node(id=f"{path}:{name}:{kind}", name=name, kind=kind, file_path=path,
                            start_line=spec.start_point[0] + 1, end_line=spec.end_point[0] + 1,
                            qualified_name=f"{ipath}:{name}", is_test=is_test, source=text(spec, source)[:4000],
                            metadata={"language": "go", "exported": name[:1].isupper()})
                add(node, fnode.id)
                info = pkg.types.setdefault(name, TypeInfo(node.id, kind))
                info.node_id, info.kind = node.id, kind
                if tnode is not None and tnode.type == "struct_type":
                    self._struct_fields(tnode, source, gf, info)
                elif tnode is not None and tnode.type == "interface_type":
                    names = []
                    for m in tnode.named_children:
                        if m.type == "method_elem" and m.child_by_field_name("name") is not None:
                            mname = text(m.child_by_field_name("name"), source)
                            names.append(mname)
                            self._sigs[f"iface:{ipath}.{name}.{mname}"] = self.signature(m, source)
                    if names:
                        info.fields["__methods__"] = TypeRef("", ",".join(sorted(names)))
            elif "definition.alias" in caps:
                spec, name = caps["definition.alias"][0], text(caps["name"][0], source)
                node = Node(id=f"{path}:{name}:{NodeKind.TYPE_ALIAS}", name=name, kind=NodeKind.TYPE_ALIAS,
                            file_path=path, start_line=spec.start_point[0] + 1, end_line=spec.end_point[0] + 1,
                            qualified_name=f"{ipath}:{name}", is_test=is_test, metadata={"language": "go"})
                add(node, fnode.id)
        # methods after types of this file are known; their DEFINES parent is set in _link_methods
        for child in root.children:
            if child.type == "method_declaration":
                self._add_method(graph, symtab, child, source, gf, seen_ids)

    def _add_import(self, gf: GoFile, caps, source: bytes) -> None:
        path = text(caps["import.path"][0], source).strip('"`')
        alias_nodes = caps.get("import.alias")
        alias = text(alias_nodes[0], source) if alias_nodes else None
        if alias == "_":
            gf.imports.setdefault(f"_:{path}", path)
        elif alias == ".":
            gf.dot_imports.append(path)
        else:
            gf.imports[alias or default_alias(path)] = path

    @staticmethod
    def signature(decl, source: bytes) -> tuple:
        """(parameter types, result types) as source text, names dropped: enough to tell `Save(o *Order) error`
        from `Save(n int)`."""
        def types(node) -> tuple[str, ...]:
            if node is None:
                return ()
            if node.type != "parameter_list":
                return (text(node, source),)
            out = []
            for pd in node.named_children:
                if pd.type in ("parameter_declaration", "variadic_parameter_declaration"):
                    tn = pd.child_by_field_name("type")
                    t = ("..." if pd.type == "variadic_parameter_declaration" else "") + (text(tn, source) if tn is not None else "")
                    out.extend([t] * max(1, len(pd.children_by_field_name("name"))))
            return tuple(out)

        return types(decl.child_by_field_name("parameters")), types(decl.child_by_field_name("result"))

    def _params_text(self, decl, source: bytes) -> str | None:
        p = decl.child_by_field_name("parameters")
        return text(p, source) if p is not None else None

    # -- types -------------------------------------------------------------------------------------------------
    def _type_ref(self, tnode, source: bytes, gf: GoFile) -> TypeRef | None:
        """The named type a type expression denotes (pointers and generic arguments stripped)."""
        while tnode is not None and tnode.type in ("pointer_type", "parenthesized_type"):
            tnode = next((c for c in tnode.named_children), None)
        if tnode is None:
            return None
        if tnode.type == "generic_type":
            tnode = tnode.child_by_field_name("type")
            if tnode is None:
                return None
        if tnode.type == "type_identifier":
            name = text(tnode, source)
            return None if name in GO_BASIC_TYPES else TypeRef(gf.package.import_path, name)
        if tnode.type == "qualified_type":
            pkg = tnode.child_by_field_name("package")
            name = tnode.child_by_field_name("name")
            if pkg is None or name is None:
                return None
            ipath = gf.imports.get(text(pkg, source))
            return TypeRef(ipath, text(name, source)) if ipath else None
        return None

    def elem_type(self, tnode, source: bytes, gf: GoFile) -> TypeRef | None:
        """Element type of a slice, array or map type expression ([]T, [N]*T, map[K]T)."""
        if tnode is None:
            return None
        if tnode.type in ("slice_type", "array_type"):
            return self._type_ref(tnode.child_by_field_name("element"), source, gf)
        if tnode.type == "map_type":
            return self._type_ref(tnode.child_by_field_name("value"), source, gf)
        return None

    def _result_type(self, decl, source: bytes, gf: GoFile) -> TypeRef | None:
        res = decl.child_by_field_name("result")
        if res is None:
            return None
        if res.type == "parameter_list":
            first = next((c for c in res.named_children if c.type == "parameter_declaration"), None)
            return self._type_ref(first.child_by_field_name("type"), source, gf) if first is not None else None
        return self._type_ref(res, source, gf)

    def _struct_fields(self, struct, source: bytes, gf: GoFile, info: TypeInfo) -> None:
        body = next((c for c in struct.named_children if c.type == "field_declaration_list"), None)
        if body is None:
            return
        for fd in body.named_children:
            if fd.type != "field_declaration":
                continue
            names = list(fd.children_by_field_name("name"))
            tnode = fd.child_by_field_name("type")
            elem = self.elem_type(tnode, source, gf)
            if elem is not None:
                for n in names:
                    info.field_elems[text(n, source)] = elem
            ref = self._type_ref(tnode, source, gf)
            if ref is None:
                continue
            if names:
                for n in names:
                    info.fields[text(n, source)] = ref
            else:
                info.embedded.append(ref)
                info.fields.setdefault(ref.name, ref)

    def _add_method(self, graph, symtab, decl, source: bytes, gf: GoFile, seen_ids: set[str]) -> None:
        recv = decl.child_by_field_name("receiver")
        name_node = decl.child_by_field_name("name")
        if recv is None or name_node is None:
            return
        pd = next((c for c in recv.named_children if c.type == "parameter_declaration"), None)
        ref = self._type_ref(pd.child_by_field_name("type"), source, gf) if pd is not None else None
        if ref is None:
            return
        name = text(name_node, source)
        path, pkg = gf.path, gf.package
        node_id = f"{path}:{ref.name}.{name}:{NodeKind.METHOD}"
        if node_id in seen_ids:
            return
        seen_ids.add(node_id)
        node = Node(id=node_id, name=name, kind=NodeKind.METHOD, file_path=path,
                    start_line=decl.start_point[0] + 1, end_line=decl.end_point[0] + 1,
                    qualified_name=f"{pkg.import_path}:{ref.name}.{name}", parameters=self._params_text(decl, source),
                    is_test=gf.is_test, source=text(decl, source)[:4000],
                    metadata={"language": "go", "exported": name[:1].isupper(), "receiver": ref.name})
        graph.add_node(node)
        symtab.add(node)
        self._sigs[node_id] = self.signature(decl, source)
        info = pkg.types.setdefault(ref.name, TypeInfo("", NodeKind.CLASS))
        info.methods.setdefault(name, node_id)
        res = self._result_type(decl, source, gf)
        if res:
            pkg.method_results[(ref.name, name)] = res

    def _link_methods(self, graph) -> None:
        # Forward declarations and methods can live in different files. Index the final bindings in
        # package/type order here so dispatch preserves the order of edges from a full scan.
        self._dispatch_by_name.clear()
        for pkg in self._packages.values():
            for type_name, info in pkg.types.items():
                concrete = info.kind != NodeKind.INTERFACE and not pkg.import_path.endswith("_test")
                receiver = TypeRef(pkg.import_path, type_name)
                for name, method in info.methods.items():
                    path = method.split(":", 1)[0]
                    parent = info.node_id
                    if not parent:
                        file_path = graph.get_node(method).file_path
                        parent = f"{file_path}:{file_path.rsplit('/', 1)[-1]}:File"
                    graph.add_edge(Edge(source_id=parent, target_id=method, type=EdgeType.DEFINES))
                    if concrete and not path.endswith("_test.go"):
                        self._dispatch_by_name[name].append((receiver, method))

    # -- imports -----------------------------------------------------------------------------------------------
    def resolve_imports(self, graph, symtab, ctx):
        externals: set[str] = set()
        count = 0
        for gf in self._files.values():
            fid = f"{gf.path}:{gf.path.rsplit('/', 1)[-1]}:File"
            for alias, ipath in sorted(gf.imports.items()) + [(".", p) for p in gf.dot_imports]:
                target = self._packages.get(ipath)
                meta = {"import_path": ipath, "alias": alias.split(":", 1)[0], "language": "go"}
                if target is not None:
                    for tf in target.files:
                        if not tf.endswith("_test.go"):
                            graph.add_edge(Edge(source_id=fid, target_id=f"{tf}:{tf.rsplit('/', 1)[-1]}:File",
                                                type=EdgeType.IMPORTS, metadata=dict(meta)))
                            count += 1
                else:
                    ext_id = f"<external>:{ipath}:ExternalModule"
                    if ipath not in externals:
                        externals.add(ipath)
                        graph.add_node(Node(id=ext_id, name=ipath, kind=NodeKind.EXTERNAL_MODULE, file_path="<external>",
                                            metadata={"language": "go"}))
                    graph.add_edge(Edge(source_id=fid, target_id=ext_id, type=EdgeType.IMPORTS, metadata=meta))
                    count += 1
        ctx.log(f"Go imports: {count} edges, {len(externals)} external packages")
        return graph

    # -- calls -------------------------------------------------------------------------------------------------
    def trace_calls(self, graph, symtab, ctx):
        stats: dict[str, int] = defaultdict(int)
        for gf in self._files.values():
            try:
                source = read_source(gf.abs_path)
            except OSError:
                continue
            tree = self._grammar.parse(source)
            _CallWalker(self, gf, source, graph, stats).run(tree.root_node)
        ctx.log("Go calls: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
        return graph

    # lookups used by the walker
    def method_of(self, ref: TypeRef, name: str, depth: int = 0) -> str | None:
        pkg = self._packages.get(ref.pkg)
        info = pkg.types.get(ref.name) if pkg else None
        if info is None or depth > 3:
            return None
        if name in info.methods:
            return info.methods[name]
        for emb in info.embedded:  # promoted methods
            found = self.method_of(emb, name, depth + 1)
            if found:
                return found
        return None

    def field_of(self, ref: TypeRef, name: str, depth: int = 0) -> TypeRef | None:
        pkg = self._packages.get(ref.pkg)
        info = pkg.types.get(ref.name) if pkg else None
        if info is None or depth > 3:
            return None
        if name in info.fields:
            return info.fields[name]
        for emb in info.embedded:
            found = self.field_of(emb, name, depth + 1)
            if found:
                return found
        return None

    def field_elem_of(self, ref: TypeRef, name: str, depth: int = 0) -> TypeRef | None:
        pkg = self._packages.get(ref.pkg)
        info = pkg.types.get(ref.name) if pkg else None
        if info is None or depth > 3:
            return None
        if name in info.field_elems:
            return info.field_elems[name]
        for emb in info.embedded:
            found = self.field_elem_of(emb, name, depth + 1)
            if found:
                return found
        return None

    def dispatch_targets(self, recv: TypeRef, name: str) -> list[str]:
        """Module methods a call through an interface-typed receiver can reach.

        Only types that provably implement the interface are linked: module types that embed it (the wrapper
        pattern, also for interfaces from other modules such as an HTTP response writer) and, for a module
        interface, module types declaring all of its methods. Plain name matching over every type with the
        method doubles recall on some repositories but costs a third of precision, so it is not done.
        """
        if self.dispatch == "off":
            return []
        return [
            method
            for receiver, method in self._dispatch_by_name.get(name, ())
            if self._embeds(receiver, recv) or self._implements(receiver, recv)
        ]

    def _embeds(self, ref: TypeRef, target: TypeRef, depth: int = 0) -> bool:
        pkg = self._packages.get(ref.pkg)
        info = pkg.types.get(ref.name) if pkg else None
        if info is None or depth > 4:
            return False
        return any(e == target or self._embeds(e, target, depth + 1) for e in info.embedded)

    def _implements(self, ref: TypeRef, iface: TypeRef) -> bool:
        ipkg = self._packages.get(iface.pkg)
        iinfo = ipkg.types.get(iface.name) if ipkg else None
        if iinfo is None or iinfo.kind != NodeKind.INTERFACE or not iinfo.fields.get("__methods__"):
            return False
        for m in iinfo.fields["__methods__"].name.split(","):
            mid = self.method_of(ref, m)
            if mid is None or self._sigs.get(mid) != self._sigs.get(f"iface:{iface.pkg}.{iface.name}.{m}"):
                return False
        return True

    def is_interface(self, ref: TypeRef) -> bool:
        pkg = self._packages.get(ref.pkg)
        info = pkg.types.get(ref.name) if pkg else None
        return bool(info and info.kind == NodeKind.INTERFACE)


class _CallWalker:
    """Walk one file: track the enclosing definition and a flow-insensitive local type environment."""

    def __init__(self, plugin: GoPlugin, gf: GoFile, source: bytes, graph, stats) -> None:
        self.p, self.gf, self.src, self.graph, self.stats = plugin, gf, source, graph, stats
        self.pkg = gf.package
        self.file_id = f"{gf.path}:{gf.path.rsplit('/', 1)[-1]}:File"

    def run(self, root) -> None:
        for child in root.children:
            if child.type == "function_declaration":
                name = text(child.child_by_field_name("name"), self.src)
                caller = self.pkg.funcs.get(name)
                caller = caller if caller and caller.startswith(self.gf.path + ":") else f"{self.gf.path}:{name}:Function"
                if name == "init" or self.graph.get_node(caller) is None:
                    caller = self._node_at(child) or caller
                self._walk_def(child, caller, {})
            elif child.type == "method_declaration":
                recv = child.child_by_field_name("receiver")
                pd = next((c for c in recv.named_children if c.type == "parameter_declaration"), None) if recv else None
                ref = self.p._type_ref(pd.child_by_field_name("type"), self.src, self.gf) if pd is not None else None
                name = text(child.child_by_field_name("name"), self.src)
                if ref is None:
                    continue
                env: dict[str, TypeRef] = {}
                rname = pd.child_by_field_name("name")
                if rname is not None:
                    env[text(rname, self.src)] = ref
                self._walk_def(child, f"{self.gf.path}:{ref.name}.{name}:{NodeKind.METHOD}", env)
            elif child.type in ("var_declaration", "const_declaration"):
                self._walk(child, self.file_id, {}, set())

    def _node_at(self, decl) -> str | None:
        line = decl.start_point[0] + 1
        for n in self.graph.iter_nodes():
            if n.file_path == self.gf.path and n.start_line == line and n.kind == NodeKind.FUNCTION:
                return n.id
        return None

    def _walk_def(self, decl, caller: str, env: dict[str, TypeRef]) -> None:
        locals_: set[str] = set(env)
        self._bind_params(decl.child_by_field_name("parameters"), env, locals_)
        result = decl.child_by_field_name("result")
        if result is not None and result.type == "parameter_list":  # named results are locals
            self._bind_params(result, env, locals_)
        body = decl.child_by_field_name("body")
        if body is not None:
            self._walk(body, caller, env, locals_)

    def _bind_params(self, params, env, locals_) -> None:
        if params is None:
            return
        for pd in params.named_children:
            if pd.type not in ("parameter_declaration", "variadic_parameter_declaration"):
                continue
            tnode = pd.child_by_field_name("type")
            ref = self.p._type_ref(tnode, self.src, self.gf)
            elem = self._elem_ref(tnode)
            if pd.type == "variadic_parameter_declaration":
                ref, elem = None, ref
            for n in pd.children_by_field_name("name"):
                name = text(n, self.src)
                locals_.add(name)
                if ref is not None:
                    env[name] = ref
                if elem is not None:
                    env["[]" + name] = elem

    def _elem_ref(self, tnode) -> TypeRef | None:
        return self.p.elem_type(tnode, self.src, self.gf)

    def _walk(self, node, caller: str, env, locals_) -> None:
        stack = [node]
        while stack:
            n = stack.pop()
            t = n.type
            if t == "short_var_declaration":
                self._bind_short(n, env, locals_)
            elif t == "var_spec":
                self._bind_var(n, env, locals_)
            elif t == "func_literal":
                # a closure: its own scope (its parameters may shadow outer names), calls still count for caller
                inner_env, inner_locals = dict(env), set(locals_)
                self._bind_params(n.child_by_field_name("parameters"), inner_env, inner_locals)
                body = n.child_by_field_name("body")
                if body is not None:
                    self._walk(body, caller, inner_env, inner_locals)
                continue
            elif t in ("range_clause",):
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                idents = [c for c in left.named_children if c.type == "identifier"] if left is not None else []
                for c in idents:
                    locals_.add(text(c, self.src))
                elem = self._elem_of(right, env, locals_) if right is not None else None
                if elem is not None and len(idents) == 2:
                    env[text(idents[1], self.src)] = elem
            elif t == "call_expression":
                self._call(n, caller, env, locals_)
            stack.extend(reversed(n.children))

    def _bind_short(self, n, env, locals_) -> None:
        left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
        if left is None:
            return
        names = [text(c, self.src) for c in left.named_children if c.type == "identifier"]
        rights = list(right.named_children) if right is not None else []
        locals_.update(names)
        if len(rights) == len(names):
            pairs = zip(names, rights)
        elif len(rights) == 1 and names:
            pairs = [(names[0], rights[0])]
        else:
            pairs = []
        for name, expr in pairs:
            ref = self._infer(expr, env, locals_)
            if ref is not None and name != "_":
                env[name] = ref

    def _bind_var(self, n, env, locals_) -> None:
        names = [text(c, self.src) for c in n.children_by_field_name("name")]
        locals_.update(names)
        tnode = n.child_by_field_name("type")
        ref = self.p._type_ref(tnode, self.src, self.gf) if tnode is not None else None
        elem = self._elem_ref(tnode)
        if elem is not None:
            for name in names:
                env["[]" + name] = elem
        if ref is None:
            value = n.child_by_field_name("value")
            if value is not None and value.named_children:
                ref = self._infer(value.named_children[0], env, locals_)
        if ref is not None:
            for name in names:
                env[name] = ref

    def _infer(self, expr, env, locals_) -> TypeRef | None:
        t = expr.type
        if t == "composite_literal":
            return self.p._type_ref(expr.child_by_field_name("type"), self.src, self.gf)
        if t == "unary_expression":
            operand = expr.child_by_field_name("operand")
            return self._infer(operand, env, locals_) if operand is not None else None
        if t == "identifier":
            return env.get(text(expr, self.src))
        if t == "call_expression":
            fn = expr.child_by_field_name("function")
            if fn is None:
                return None
            if fn.type == "identifier":
                name = text(fn, self.src)
                if name == "new":
                    args = expr.child_by_field_name("arguments")
                    first = args.named_children[0] if args is not None and args.named_children else None
                    return self.p._type_ref(first, self.src, self.gf) if first is not None else None
                if name not in locals_:
                    return self.pkg.results.get(name)
            if fn.type == "selector_expression":
                operand, fld = fn.child_by_field_name("operand"), fn.child_by_field_name("field")
                if operand is not None and fld is not None:
                    if operand.type == "identifier" and text(operand, self.src) not in locals_:
                        ipath = self.gf.imports.get(text(operand, self.src))
                        target = self.p._packages.get(ipath) if ipath else None
                        if target is not None:
                            return target.results.get(text(fld, self.src))
                    recv = self._infer(operand, env, locals_)
                    if recv is not None:
                        pkg = self.p._packages.get(recv.pkg)
                        if pkg is not None:
                            return pkg.method_results.get((recv.name, text(fld, self.src)))
            return None
        if t == "selector_expression":
            operand, fld = expr.child_by_field_name("operand"), expr.child_by_field_name("field")
            if operand is None or fld is None:
                return None
            base = self._infer(operand, env, locals_)
            return self.p.field_of(base, text(fld, self.src)) if base is not None else None
        if t == "parenthesized_expression" and expr.named_children:
            return self._infer(expr.named_children[0], env, locals_)
        if t == "index_expression":
            operand = expr.child_by_field_name("operand")
            return self._elem_of(operand, env, locals_) if operand is not None else None
        if t == "type_assertion_expression":
            return self.p._type_ref(expr.child_by_field_name("type"), self.src, self.gf)
        return None

    def _elem_of(self, expr, env, locals_=frozenset()) -> TypeRef | None:
        """Element type of a slice/array/map-valued expression: a local, or a struct field of such a type."""
        if expr.type == "identifier":
            return env.get("[]" + text(expr, self.src))
        if expr.type == "selector_expression":
            operand, fld = expr.child_by_field_name("operand"), expr.child_by_field_name("field")
            if operand is not None and fld is not None:
                base = self._infer(operand, env, locals_)
                if base is not None:
                    return self.p.field_elem_of(base, text(fld, self.src))
        return None

    def _call(self, n, caller: str, env, locals_) -> None:
        fn = n.child_by_field_name("function")
        while fn is not None and fn.type in ("parenthesized_expression", "index_expression", "generic_type"):
            fn = fn.child_by_field_name("operand") or fn.child_by_field_name("type") or (fn.named_children[0] if fn.named_children else None)
        if fn is None:
            return
        line = n.start_point[0] + 1
        if fn.type == "identifier":
            name = text(fn, self.src)
            if name in locals_ or name in GO_BUILTINS or name in GO_BASIC_TYPES:
                self.stats["skipped"] += 1
                return
            target = self.pkg.funcs.get(name)
            if target is not None:
                scope = "file" if target.startswith(self.gf.path + ":") else "package"
                return self._edge(caller, target, "same_file", 1.0, line, scope=scope)
            for ipath in self.gf.dot_imports:
                pkg = self.p._packages.get(ipath)
                if pkg is not None and name in pkg.funcs:
                    return self._edge(caller, pkg.funcs[name], "import_resolved", 1.0, line)
            self.stats["unresolved"] += 1
            return
        if fn.type == "selector_expression":
            operand, fld = fn.child_by_field_name("operand"), fn.child_by_field_name("field")
            if operand is None or fld is None:
                return
            name = text(fld, self.src)
            if operand.type == "identifier" and text(operand, self.src) not in locals_ and text(operand, self.src) not in env:
                ipath = self.gf.imports.get(text(operand, self.src))
                if ipath is not None:
                    pkg = self.p._packages.get(ipath)
                    if pkg is None:
                        self.stats["external"] += 1
                        return
                    if name in pkg.funcs:
                        return self._edge(caller, pkg.funcs[name], "import_resolved", 1.0, line)
                    self.stats["unresolved"] += 1
                    return
            recv = self._infer(operand, env, locals_)
            if recv is None:
                self.stats["unresolved"] += 1
                return
            target = None if self.p.is_interface(recv) else self.p.method_of(recv, name)
            if target is not None:
                return self._edge(caller, target, "receiver_method", 0.8, line)
            dispatch = self.p.dispatch_targets(recv, name)
            for d in dispatch:
                self._edge(caller, d, "receiver_method", 0.5, line, dispatch="interface", via=f"{recv.pkg}.{recv.name}")
            if not dispatch:
                self.stats["interface" if self.p.is_interface(recv) else "unresolved"] += 1
            return
        self.stats["unresolved"] += 1

    def _edge(self, caller: str, target: str, tier: str, conf: float, line: int, **extra) -> None:
        self.stats[tier] += 1
        self.graph.add_edge(Edge(source_id=caller, target_id=target, type=EdgeType.CALLS, confidence=conf,
                                 metadata={"resolution_tier": tier, "call_line": line, "source_line": line,
                                           "language": "go", **extra}))
