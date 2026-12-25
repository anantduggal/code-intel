"""C and C++: definitions from tree-sitter-c and tree-sitter-cpp (L1), read from each file as written (decision 0061).

Which grammar reads a file. ``.c`` is C; ``.cc .cpp .cxx .c++`` and ``.hh .hpp .hxx .h++ .ipp .tpp .inl`` are C++. A
``.h`` belongs to C in a repository with no C++ source file, to C++ in one with no C source file, and otherwise to C++
only when its text has C++-only syntax (a namespace or class body, a template, an access label) outside its
``#ifdef __cplusplus`` branches: redis 7.2 has one C++ file (in vendored jemalloc) next to 300+ C headers, so an "any
C++ file" rule would read its C headers as C++.

A file is read in three steps, one module each: the repository's macros that break declarations are rewritten in
place (`cfamily_macros`), the grammar parses the result, and the emitter walks the tree (`cfamily_emit`), with lexical
scans where the tree is wrong (`cfamily_text`).
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Callable
from pathlib import PurePosixPath

from code_intel.constants import NodeKind
from pipeline import repo_files
from pipeline.languages import cgo
from pipeline.languages.base import BaseLanguagePlugin
from pipeline.languages.cfamily_emit import ClassIndex, Emitter, ParsedFile, Scope, collect_classes
from pipeline.languages.cfamily_includes import add_include_edges, include_macros
from pipeline.languages.cfamily_macros import macro_rewriter
from pipeline.languages.cfamily_text import outside_cplusplus, text_guard
from pipeline.languages.engine import Grammar, LanguageSpec
from pipeline.scan import read_file

C_SOURCES = frozenset({".c"})
CPP_SOURCES = frozenset({".cc", ".cpp", ".cxx", ".c++"})
CPP_HEADERS = frozenset({".hh", ".hpp", ".hxx", ".h++", ".ipp", ".tpp", ".inl"})
_ALL_SUFFIXES = C_SOURCES | CPP_SOURCES | CPP_HEADERS | {".h"}

SPEC_C = LanguageSpec(id="c", extensions=C_SOURCES | {".h"}, grammar_module="tree_sitter_c", queries=())
SPEC_CPP = LanguageSpec(id="cpp", extensions=CPP_SOURCES | CPP_HEADERS | {".h"}, grammar_module="tree_sitter_cpp", queries=())

# syntax a C compiler rejects, at the start of a line: what makes a `.h` of a mixed repository C++
_CPP_ONLY = re.compile(
    rb"(?m)^[ \t]*(?:template[ \t]*<|namespace(?:[ \t]+[\w:]+)?[ \t]*\{|class[ \t]+\w+[^;(]*\{"
    rb"|(?:public|private|protected)[ \t]*:|using[ \t]+namespace\b"
    rb"|#[ \t]*include[ \t]*<(?:string|vector|memory|map|unordered_map|iostream|cstdint|cstddef|cstdio|cstring"
    rb"|utility|algorithm|functional|type_traits|atomic|mutex|thread)>)"
)

_TEST_DIRS = frozenset({"test", "tests", "testing", "unittest", "unittests"})
_TEST_FILE = re.compile(r"(?:^test_.*|.*_(?:unit)?tests?)\.(?:c|cc|cpp|cxx|c\+\+)$")


def source_language(rel: str, has_c: bool, has_cpp: bool, read: Callable[[], bytes]) -> str | None:
    """ "c", "cpp" or None for one repository-relative path (see the module docstring for headers)."""
    suffix = PurePosixPath(rel).suffix
    if suffix in C_SOURCES:
        return "c"
    if suffix in CPP_SOURCES or suffix in CPP_HEADERS:
        return "cpp"
    if suffix != ".h":
        return None
    if not has_cpp:
        return "c"
    if not has_c:
        return "cpp"
    return "cpp" if _CPP_ONLY.search(outside_cplusplus(read())) else "c"


def is_test_path(rel: str) -> bool:
    """A file under a test directory, or named as a test (`test_x.c`, `x_test.cc`, `x_unittest.cpp`)."""
    p = PurePosixPath(rel)
    return any(part.lower() in _TEST_DIRS for part in p.parts[:-1]) or bool(_TEST_FILE.match(p.name.lower()))


def _vendored_in(path: str) -> str:
    """The outermost folder ``vendor`` around a file, "" where there is none."""
    before, found, _after = f"/{path}".partition("/vendor/")
    return f"{before}/vendor".lstrip("/") if found else ""


class _Sources:
    """The C and C++ files of one mount, each read once, and which of the two languages the repository has."""

    def __init__(self, graph, ctx) -> None:
        self.mount, self.root = ctx.mount, ctx.root
        self.file_ids = {n.file_path: n.id for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.startswith(self.mount)}
        paths = [p for p in self.file_ids if PurePosixPath(p).suffix in _ALL_SUFFIXES]
        of_go = {folder for folder in {_vendored_in(self.rel(p)) for p in paths} - {""} if self._is_of_go(folder)}
        self.paths = [p for p in paths if _vendored_in(self.rel(p)) not in of_go]
        files = (n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path in self.file_ids)
        self.importing_c = sorted(n.file_path for n in files if (n.metadata or {}).get("imports_c"))  # Go files, see cgo.py
        suffixes = {PurePosixPath(p).suffix for p in self.paths}
        self.has_c, self.has_cpp = bool(suffixes & C_SOURCES), bool(suffixes & CPP_SOURCES)
        self._cache: dict[str, bytes] = {}
        files = ctx.walk_kwargs().get("files")
        self._held = None if files is None else frozenset(files)  # None: the build has no list of what git holds

    def _is_of_go(self, vendor: str) -> bool:
        """Whether Go keeps other modules in this folder, which are no code of the project, whatever they are written in: it lists them there
        (https://go.dev/ref/mod#vendoring)."""
        return repo_files.is_file(self.root, self.root / vendor / "modules.txt")

    def give(self, texts: dict[str, bytes]) -> None:
        """Read these files as these texts from now on: a Go file as the C code in it (cgo.py)."""
        self._cache |= texts

    def rel(self, path: str) -> str:
        """A graph path relative to the repository root."""
        return path[len(self.mount) :]

    def read(self, path: str) -> bytes:
        """The file's bytes; empty when it cannot be read."""
        if path not in self._cache:
            # Build instructions share this cache with the files sent to the C and C++ parsers.
            source = PurePosixPath(path).suffix in _ALL_SUFFIXES
            self._cache[path] = read_file(self.root, self.rel(path), source=source) or b""
        return self._cache[path]

    def read_rel(self, rel: str) -> bytes:
        """A file by its path from the repository root, read or not by a plug-in (`commands.def`); empty if none or
        outside the repository."""
        if rel.startswith(("../", "/")) or rel == "..":
            return b""
        repo_files.is_file(self.root, self.root / rel)  # noted, also when it is missing
        return self.read(self.mount + rel)

    def read_source(self, rel: str) -> bytes:
        """As :meth:`read_rel`, for source text: empty too for a file that git does not hold."""
        if self._held is None or rel in self._held:
            return self.read_rel(rel)
        repo_files.look_for_held(self.root / rel, there=False)  # an update sees it join git
        return b""

    def names_in(self, rel_dir: str) -> list[str]:
        """The names in a directory of the repository, as the disk spells them; none if it cannot be listed."""
        if rel_dir.startswith(("../", "/")) or rel_dir == "..":
            return []
        try:
            return sorted(p.name for p in (self.root / rel_dir).iterdir())
        except OSError:
            return []

    def of_language(self, language: str) -> list[str]:
        """The graph paths of the files ``language`` reads, sorted."""
        return sorted(p for p in self.paths if source_language(self.rel(p), self.has_c, self.has_cpp, lambda p=p: self.read(p)) == language)


class _CFamilyPlugin(BaseLanguagePlugin):
    maturity = "L2"
    spec: LanguageSpec
    calls_module: str  # the module whose trace_calls(graph, files, language) adds the CALLS edges
    heritage_module: str | None = None  # the module whose add_heritage(graph, files) adds EXTENDS and IMPLEMENTS
    heritage_phase = "trace_calls"
    roots_module: str | None = None  # the module whose add_roots(graph, files, language, repo) readies dead code

    def __init__(self) -> None:
        self._grammar = Grammar(self.spec)
        self._files: dict[str, list[ParsedFile]] = {}  # per repository: the parsed files, from `parse` to `trace_calls`
        self._go_sides: dict[str, dict[str, cgo.GoSide]] = {}  # per repository: the Go files that import C (C alone reads them)

    def owns(self, rel_path: str) -> bool:
        """Whether a path has one of this language's extensions (a `.h` is decided per file in `parse`)."""
        return PurePosixPath(rel_path).suffix in self.extensions

    def parse(self, graph, symtab, ctx):
        """Add the definitions of every file this language reads to the graph and the symbol table."""
        sources = _Sources(graph, ctx)
        paths = sources.of_language(self.id)
        if self.id == "c" and (sides := {path: cgo.read(sources.read(path)) for path in sources.importing_c}):
            self._go_sides[f"{ctx.name}\0{ctx.root}"] = sides
            sources.give({path: side.c_text for path, side in sides.items()})
            paths += sides
        if not paths:
            return graph
        ctx.log(f"Parsing {len(paths)} {self.display_name} files...")
        files = self._parsed(sources, paths)
        classes = ClassIndex()
        if self.id == "cpp":
            for f in files:
                collect_classes(f, classes)
        count = 0
        for f in files:
            emitter = Emitter(graph, symtab, f, classes, self._grammar.parse)
            emitter.walk(f.tree.root_node, Scope())
            count += len(emitter.ids)
        classes.link_pending(graph)
        ctx.log(f"Parsed {len(files)} {self.display_name} files: {count} definitions")
        self._files[f"{ctx.name}\0{ctx.root}"] = files
        return graph

    def trace_calls(self, graph, symtab, ctx):
        """Heritage first, where the language has it (``heritage_module``), then CALLS from every function body, by
        the language's tracer (``calls_module``), then dead code's roots (``roots_module``); the parsed files are
        released after."""
        files = self._files.pop(f"{ctx.name}\0{ctx.root}", None)
        sides = self._go_sides.pop(f"{ctx.name}\0{ctx.root}", {})
        if files and self.heritage_module:
            stats = importlib.import_module(self.heritage_module).add_heritage(graph, files)
            ctx.log(f"{self.display_name} heritage: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
        if files:
            stats = importlib.import_module(self.calls_module).trace_calls(graph, [f for f in files if f.path not in sides], self.id)
            ctx.log(f"{self.display_name} calls: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
        if files and sides:
            stats = cgo.link(graph, sides, files)
            ctx.log("Go and C: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
        if files and self.roots_module:
            stats = importlib.import_module(self.roots_module).add_roots(graph, files, self.id, _Sources(graph, ctx))
            ctx.log(f"{self.display_name} dead-code roots: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
        return graph

    def resolve_imports(self, graph, symtab, ctx):
        """IMPORTS: each file this language reads -> the repository file each `#include` lands on, or one
        ExternalModule per header from outside the repository (cfamily_includes.py)."""
        sources = _Sources(graph, ctx)
        paths = sources.of_language(self.id)
        if sides := self._go_sides.get(f"{ctx.name}\0{ctx.root}"):
            sources.give({path: side.c_text for path, side in sides.items()})
            paths += sides
        if paths:
            # `#include RAX_MALLOC_INCLUDE` lands where the macro's default path does
            named = include_macros(n for n in graph.iter_nodes() if (n.metadata or {}).get("macro"))
            stats = add_include_edges(graph, sources.file_ids, sources.read, paths, self.id, named.get)
            ctx.log(f"{self.display_name} includes: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
        return graph

    def _parsed(self, sources: _Sources, paths: list[str]) -> list[ParsedFile]:
        # the macros' definitions may sit in headers read as the other language (leveldb's export.h defines
        # LEVELDB_EXPORT), so the rewrite learns from every C and C++ file
        rewrite = macro_rewriter(sources.read(p) for p in sources.paths)
        files = []
        for p in paths:
            src = rewrite(sources.read(p))
            guard_name, guard_line = text_guard(src)
            tree = self._grammar.parse(src)
            files.append(
                ParsedFile(
                    p,
                    sources.rel(p),
                    self.id,
                    src,
                    tree,
                    sources.file_ids[p],
                    is_test_path(sources.rel(p)),
                    original=sources.read(p),
                    guard_name=guard_name,
                    guard_line=guard_line,
                    prefix=f"{cgo.IMPORTED}." if p.endswith(".go") else "",
                )
            )
        return files


class CPlugin(_CFamilyPlugin):
    """C: `.c` files, and the headers of a repository read as C."""

    id = "c"
    display_name = "C"
    maturity = "L3"
    calls_module = "pipeline.languages.cfamily_calls"
    roots_module = "pipeline.languages.cfamily_roots"
    spec = SPEC_C
    extensions = SPEC_C.extensions
    shares_code_with = frozenset({"cpp"})
    grammar_module = SPEC_C.grammar_module


class CppPlugin(_CFamilyPlugin):
    """C++: its source and header extensions, and the `.h` headers of a repository read as C++."""

    id = "cpp"
    display_name = "C++"
    maturity = "L3"
    calls_module = "pipeline.languages.cfamily_cpp_calls"
    heritage_module = "pipeline.languages.cfamily_heritage"
    roots_module = "pipeline.languages.cfamily_cpp_roots"
    spec = SPEC_CPP
    extensions = SPEC_CPP.extensions
    shares_code_with = frozenset({"c"})
    grammar_module = SPEC_CPP.grammar_module
    import_statements = frozenset({"using_declaration"})
