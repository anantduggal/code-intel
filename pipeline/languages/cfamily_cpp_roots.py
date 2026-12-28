"""Dead-code roots for C++ (decision 0060): C's (cfamily_roots.py), and what C++ calls without writing a name.

Judged: the functions and methods a default build compiles. Not judged, because the language calls them where no name
is written, or instantiates them where they are used, which the graph does not model:
- constructors, destructors, operators and conversion operators (`T x;`, the end of a scope, `a + b`,
  `std::make_unique<T>(..)`);
- templates and the members of class templates;
- test cases a macro defines (`TEST(Suite, Name)`): a test runner calls them.

The roots, beyond C's (`main` and the other entries, constructor attributes, export macros, installed headers, shared
objects, names at file scope):
- a virtual method: its class's vtable holds it, and the vtable is kept with any constructor. An override also
  implements its base's method (IMPLEMENTS), which dead code keeps alive by itself;
- a library's API: a public or protected method of a class written with an export macro (`class LEVELDB_EXPORT DB`)
  or defined in a public header, and a function a public header declares. A public header is one a build installs,
  or one under an `include/` folder outside its `internal`, `detail` and `impl` folders (leveldb's include/leveldb/,
  fmt's include/fmt/).

Uses are by name. A C++ receiver's type is often unknown here (`auto`, a smart pointer, a template's argument), so
which method a call reaches cannot always be told. Any name a body writes, an identifier or a member's name
(`x->Flush()`, `&DBImpl::BGWork`), keeps every function and method of that name. That costs recall where names repeat
(`Get`, `size`), never precision.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from pathlib import PurePosixPath

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.languages.cfamily_builds import Builds, Repo
from pipeline.languages.cfamily_calls import _HEADER_SUFFIXES, _LITERALS, Functions, _is_macro
from pipeline.languages.cfamily_cpp_calls import _MEMBER_ITEMS, Members, _qual, _record_at
from pipeline.languages.cfamily_emit import ParsedFile
from pipeline.languages.cfamily_roots import _C_NAMES, Collector, _arguments, _Declarations, _macro_uses, builds_of, needs_arguments, write

# a name; a member's name after `.` or `->`; and a type's name, since a declaration may read a use as a type:
# `std::thread t(PosixEnv::BackgroundThreadEntryPoint, this);` parses as a function `t` taking that type
_NAMES = _C_NAMES | {"field_identifier"}
_INNER_DIRS = frozenset({"internal", "detail", "details", "impl", "private"})
_CLASS_HEAD = re.compile(rb"\b(?:class|struct)\s+((?:[A-Z_][A-Z0-9_]*\s+)+)([A-Za-z_]\w*)\s*(?:final\s*)?[:{]")
_NAMED = re.compile(r"\b([A-Za-z_]\w*)\s*\(")  # a name a header declares or calls
_DEPTH = 8


def _implicit(n: Node) -> bool:
    """A constructor, destructor, operator or conversion operator: called where no name is written."""
    parts = _qual(n).split("::")
    return n.name.startswith(("~", "operator")) or (len(parts) > 1 and parts[-1] == parts[-2])


def _judged(n: Node, functions: Functions) -> bool:
    meta = n.metadata or {}
    if n.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or meta.get("language") != "cpp" or not n.name:
        return False
    if meta.get("macro") or meta.get("macro_made") or meta.get("template") or _implicit(n):
        return False
    return functions._holds(n, n.file_path) is True


def _callables(graph) -> dict[str, list[str]]:
    """The C++ functions and methods, by name."""
    out: dict[str, list[str]] = defaultdict(list)
    for n in graph.iter_nodes():
        meta = n.metadata or {}
        if n.name and n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and meta.get("language") == "cpp" and not meta.get("macro"):
            out[n.name].append(n.id)
    return out


class _NameUses:
    """Every C++ function and method a name may stand for, by name; a macro stands for the names its body writes."""

    def __init__(self, graph, functions: Functions) -> None:
        self.by_name = _callables(graph)
        self.macros = {name: [n for n in nodes if _is_macro(n)] for name, nodes in functions.by_name.items()}
        self.macros = {name: nodes for name, nodes in self.macros.items() if nodes}
        self.pasting = needs_arguments(n for nodes in self.macros.values() for n in nodes)
        self.known_bytes = frozenset(name.encode() for name in (*self.by_name, *self.macros))
        self._memo: dict[tuple[str, tuple[str, ...]], frozenset[str]] = {}

    def at(self, f: ParsedFile, ident, parent=None) -> Iterable[str]:
        name = f.source[ident.start_byte : ident.end_byte].decode("utf-8", "replace")
        return self._of(name, _arguments(f, ident, parent) if name in self.pasting else (), 0)

    def of(self, name: str, path: str) -> Iterable[str]:
        return self._of(name, (), 0)

    def _of(self, name: str, args: tuple[str, ...], depth: int) -> frozenset[str]:
        key = (name, args)
        if key not in self._memo:
            self._memo[key] = frozenset()  # a macro that names itself again adds nothing more
            inner = [u for m in self.macros.get(name, ()) for u in _macro_uses(m, args)] if depth < _DEPTH else []
            self._memo[key] = frozenset(self.by_name.get(name, ())).union(*(self._of(w, given, depth + 1) for w, given in inner))
        return self._memo[key]


class _CppRoots:
    """Why a C++ function or method is a root: C's reasons, a virtual method, or a library's API."""

    def __init__(self, files: list[ParsedFile], members: Members, declarations: _Declarations, builds: Builds, repo: Repo, graph) -> None:
        self.members, self.declarations, self.builds = members, declarations, builds
        self.rel = {f.path: f.rel for f in files}
        self.exported = self._exported_classes(files)
        self.public_names = self._public_names(graph, files, repo)

    def _public_names(self, graph, files: list[ParsedFile], repo: Repo) -> dict[str, str]:
        """Name -> the public header that writes it, read as text whatever language reads the header: a C++ library's
        C API sits in a C header (leveldb's include/leveldb/c.h declares `leveldb_open`, which db/c.cc defines)."""
        out: dict[str, str] = {}
        for rel in _header_files(graph, files):
            if self._public(rel):
                for name in _NAMED.findall(_LITERALS.sub(" ", repo.read_rel(rel).decode("utf-8", "replace"))):
                    out.setdefault(name, rel)
        return out

    def _exported_classes(self, files: list[ParsedFile]) -> dict[str, str]:
        """Class name -> the export macro its head is written with (`class LEVELDB_EXPORT DB : ..`)."""
        out: dict[str, str] = {}
        for f in files:
            for m in _CLASS_HEAD.finditer(f.original):
                macros = [w for w in m.group(1).split() if self.declarations.linkage.kind(w) == "api"]
                if macros:
                    out.setdefault(m.group(2).decode(), macros[0].decode())
        return out

    def root(self, n: Node) -> str | None:
        reason = self.declarations.root(n)
        if reason is not None or (n.metadata or {}).get("static"):
            return reason
        if n.kind == NodeKind.METHOD:
            return self._method(n)
        header = self.public_names.get(n.name)
        return f"alive_public_api: named in {header}, a public header" if header is not None else None

    def _method(self, n: Node) -> str | None:
        cls = _qual(n).rsplit("::", 1)[0]
        if n.name in self.members.layout(cls).virtuals:
            return f"alive_protocol: virtual in {cls}, held by its vtable"
        access = (n.metadata or {}).get("access") or self._access(cls, n.name)
        node = self.members.classes.get(cls)
        if access == "private" or node is None:
            return None
        if cls.rsplit("::", 1)[-1] in self.exported:
            return f"alive_public_api: a {access} method of {cls}, exported with {self.exported[cls.rsplit('::', 1)[-1]]}"
        rel = self.rel.get(node.file_path, node.file_path)
        return f"alive_public_api: a {access} method of {cls}, defined in {rel}, a public header" if self._public(rel) else None

    def _access(self, cls: str, name: str) -> str:
        """An out-of-line method's access, from its class body: the label above its declaration, else the class's
        default (`class`: private, `struct`: public). Public when the body cannot be read."""
        node = self.members.classes.get(cls)
        f = self.members.files.get(node.file_path) if node is not None else None
        record = _record_at(f, (node.start_line or 1) - 1) if f is not None and node is not None else None
        if f is None or record is None or record.child_by_field_name("body") is None:
            return "public"
        return _label_above(f, record, name)

    def _public(self, header: str) -> bool:
        """Installed by a build, or under an `include/` folder and outside its inner folders."""
        parts = PurePosixPath(header).parts[:-1]
        if "include" in parts and not _INNER_DIRS.intersection(parts[parts.index("include") :]):
            return True
        return self.builds.installer(header) is not None


def _header_files(graph, files: list[ParsedFile]) -> list[str]:
    """Every header of the repository the graph has a file for, by its path from the root."""
    mount = next((f.path[: -len(f.rel)] for f in files if f.rel and f.path.endswith(f.rel)), "")
    paths = (n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.startswith(mount))
    return sorted(p[len(mount) :] for p in paths if PurePosixPath(p).suffix in _HEADER_SUFFIXES)


def _label_above(f: ParsedFile, record, name: str) -> str:
    """The access label in force where a class body declares ``name(``; public if it declares none."""
    access = "private" if record.type == "class_specifier" else "public"
    declares = re.compile(rf"(?<![\w~]){re.escape(name)}\s*\(".encode())
    for c in record.child_by_field_name("body").named_children:
        text = f.source[c.start_byte : c.end_byte]
        if c.type == "access_specifier":
            access = text.decode().strip()
        elif c.type in _MEMBER_ITEMS and declares.search(text):
            return access
    return "public"


def add_roots(graph, files: list[ParsedFile], language: str, repo: Repo) -> dict[str, int]:
    """Write ``dead_code_root`` on the C++ functions and methods that are roots and ``dead_code_refs`` on every user,
    and let them into dead code; returns counts by kind."""
    functions = Functions(graph, files, language)
    members = Members(graph, files)
    builds = builds_of(files, repo)
    roots = _CppRoots(files, members, _Declarations(files, builds, functions), builds, repo, graph)
    by_start = {key: n.id for key, n in members.by_start.items()}
    collector = Collector(by_start, _NameUses(graph, functions), repo.read_source, _NAMES)
    for f in files:
        collector.file(f)
    return write(graph, collector, lambda n: _judged(n, functions), roots.root)
