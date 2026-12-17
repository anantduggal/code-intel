"""Score a graph's C and C++ symbols against a scip-clang index (the C/C++ oracle).

scip-clang indexes the translation units a compile database names, as the compiler sees them: one configuration,
macros expanded, every `#include` resolved. The shared SCIP reader and scorer (``eval/scip_oracle.py``) do the work;
this adapter says how scip-clang's symbols line up with the graph's:
  names     a macro's symbol is its location (`` `src/a.h:12:9`! ``): it is named by the identifier written there
  names     a template's arguments are not part of its name (`NoDestructor<T>` is `NoDestructor`)
  symbols   functions, methods, types and macros. A term counts when it is a variable: at file or namespace scope,
            or a `static` member of a class. Fields, enum constants, include guards, unnamed types and their members,
            and anything declared inside a function body are not graph symbols, and are not counted. Nor are
            `using a::B;` declarations (they import a name; the graph's imports are another edge), or definitions a
            macro makes: a name not written where it is defined (`TEST(Suite, Name)` defines `Suite_Name_Test`).
  scope     only the documents the index covers count (a file the build does not compile has no truth either way),
            and each language is scored on its own files: a C header in a C++ repository is C. Definitions in a
            file with an extension no C/C++ plug-in reads (a generated `.def` table included by a `.c` file) are
            counted apart, as are those in a file the repository does not hold (a header its build generates).
scip-clang records no symbol kinds and no enclosing ranges, so terms are told apart by where they sit: the innermost
`{` around a definition, found by a lexical scan of the file that skips comments, strings and preprocessor lines.
A symbol may have several definitions (`typedef struct X X;` in one header, `struct X {..}` in another are both
definitions of `X#`). The shared reader keeps the first; a graph node on any other one is reported as such, and the
active precision counts it as correct. That precision also leaves out the nodes the index has no opinion on: those in
`#if` branches the build did not take, and those whose name the index never mentions on their lines (scip-clang
records nothing for the definitions inside a C++ file's `extern "C" {` block). scip-clang also gives one entity two
symbols at times (a destructor indexed from two translation units, with two hashes): the second is not counted.

    python -m eval.oracle.cfamily_scip --index index.scip --repo ROOT --graph OUT_DIR --language c|cpp [--detail f]
"""

from __future__ import annotations

import argparse
import bisect
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.graph_diff import load_graph
from eval import scip_oracle as so
from pipeline.languages.cfamily import C_SOURCES, CPP_HEADERS, CPP_SOURCES

READ_EXTENSIONS = (*C_SOURCES, *CPP_SOURCES, *CPP_HEADERS, ".h")
SYMBOL_KINDS = frozenset(
    {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.ENUM, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS, NodeKind.CONSTANT}
)

_COUNTED_CLASSES = frozenset({"method", "type", "macro", "term"})
_LAST_DESCRIPTOR = re.compile(r"(?:`(?:[^`]|``)*`|[^/#.()\[\]`\s]+)(?:\([^)]*\)\.|\.|#|/|!)$")
_MACRO_LOCATION = re.compile(r":(\d+):(\d+)$")
_IDENT = re.compile(r"[A-Za-z_]\w*")
_TEMPLATE_NAME = re.compile(r"(~?[A-Za-z_]\w*)<.*>")
_CONVERSION_OPERATOR = re.compile(r"operator\s+[A-Za-z_]")
# comments, string and character literals, preprocessor lines (with continuations), braces
_TOKENS = re.compile(
    r"//[^\n]*|/\*.*?\*/|R\"([^(\s]{0,16})\(.*?\)\1\"|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'"
    r"|^[ \t]*#(?:\\\n|[^\n])*|[{}]",
    re.DOTALL | re.MULTILINE,
)
_COMMENTS = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_MACRO_CALL = re.compile(r"\s*\(")  # a function-like macro is invoked as `M(..)`: a call, as `m!(..)` is in Rust
_HEAD_STOP = re.compile(r"[;{}]")
_HEAD_REACH = 400  # how far before a `{` its head is read
_ATTRIBUTES = re.compile(r"__attribute__\s*\(\((?:[^()]|\([^()]*\))*\)\)|__declspec\s*\([^()]*\)|alignas\s*\([^()]*\)|\[\[.*?\]\]")
_EXTERN_C_HEAD = re.compile(r'\bextern\s*"C"\s*$')
_ENUM_HEAD = re.compile(r"\benum\b[^;{}()]*$")
_RECORD_HEAD = re.compile(r"\b(?:struct|union|class)\b[^;{}()]*$")
_DIRECTIVE = re.compile(r"(?m)^[ \t]*#[ \t]*(\w+)[ \t]*(.*)$")
_NOT_DEFINED = re.compile(r"!\s*defined\s*\(?\s*(\w+)\s*\)?")


def owner_symbol(symbol: str) -> str:
    """The symbol one descriptor up: ``ns/A#f(h).`` -> ``ns/A#``, ``A#x.`` -> ``A#``."""
    m = _LAST_DESCRIPTOR.search(symbol)
    return symbol[: m.start()] if m else symbol


class _Source:
    """One file's text, its brace intervals (outermost first) and its include guard."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.line_starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]
        self.intervals = sorted(self._braces())
        self.guard = self._guard()

    def _braces(self) -> list[tuple[int, int, str]]:
        """(open, close, head) of every brace pair in code; the head is the text before the `{` back to a `;{}`."""
        intervals: list[tuple[int, int, str]] = []
        stack: list[tuple[int, str]] = []
        for m in _TOKENS.finditer(self.text):
            if m.group(0) == "{":
                before = _COMMENTS.sub(" ", self.text[max(0, m.start() - _HEAD_REACH) : m.start()])
                stack.append((m.start(), _HEAD_STOP.split(before)[-1]))
            elif m.group(0) == "}" and stack:
                start, head = stack.pop()
                intervals.append((start, m.end(), head))
        return intervals

    def offset(self, line: int, col: int) -> int:
        """The offset of a 0-based line and column; the end of the text past its last line."""
        return self.line_starts[line] + col if line < len(self.line_starts) else len(self.text)

    def position(self, offset: int) -> tuple[int, int]:
        """The 0-based line and column of an offset."""
        line = bisect.bisect_right(self.line_starts, offset) - 1
        return line, offset - self.line_starts[line]

    def body_after(self, offset: int) -> tuple[int, int] | None:
        """The `{..}` that follows a function's name at ``offset``, as (open, close) offsets: the next brace pair in
        code, unless a `;` comes first (a declaration has no body)."""
        i = bisect.bisect_left(self.intervals, (offset, -1, ""))
        if i == len(self.intervals):
            return None
        start, end, _head = self.intervals[i]
        return None if ";" in _COMMENTS.sub(" ", self.text[offset:start]) else (start, end)

    def line(self, line: int) -> str:
        """The text of a 0-based line, without its newline; "" past the end."""
        if line >= len(self.line_starts):
            return ""
        end = self.text.find("\n", self.line_starts[line])
        return self.text[self.line_starts[line] : end if end >= 0 else len(self.text)]

    def heads_around(self, offset: int) -> list[str]:
        """The text before each `{` whose block holds ``offset``, outermost first."""
        i = bisect.bisect_right(self.intervals, (offset, len(self.text) + 1, ""))
        return [head for start, end, head in self.intervals[:i] if start < offset < end]

    def head_around(self, offset: int) -> str | None:
        """The text before the innermost `{` whose block holds ``offset``; None at file scope."""
        heads = self.heads_around(offset)
        return heads[-1] if heads else None

    def _guard(self) -> str | None:
        """The macro a header's `#ifndef X` / `#define X` pair guards it with, as the first two directives."""
        directives = [(m.group(1), m.group(2).strip()) for m in islice(_DIRECTIVE.finditer(self.text), 2)]
        if len(directives) < 2 or directives[1][0] != "define":
            return None
        name = _guarded_name(*directives[0])
        return name if name and directives[1][1].split() == [name] else None


def _guarded_name(word: str, cond: str) -> str | None:
    """X for `#ifndef X` or `#if !defined(X)`; "" when such a test names nothing; None for any other directive."""
    if word == "ifndef":
        return cond.split()[0] if cond else ""
    if word == "if":
        m = _NOT_DEFINED.fullmatch(cond)
        return m.group(1) if m else ""
    return None


class CFamilyProfile:
    """Names and the definition filter for scip-clang symbols; reads each document's text once."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self._sources: dict[str, _Source] = {}
        self.columns: dict[str, int] = {}  # symbol -> column of the definition the shared reader keeps
        self.duplicates: set[str] = set()  # symbols defined at the same place, name and class as an earlier one
        self.all_definitions: dict[str, list[tuple[str, int, int]]] = {}  # symbol -> every (path, line, column)

    def source(self, path: str) -> _Source:
        """A document's text, read once; empty when it cannot be read."""
        src = self._sources.get(path)
        if src is None:
            try:
                text = (self.repo / path).read_text(errors="replace")
            except OSError:
                text = ""
            src = self._sources[path] = _Source(text)
        return src

    def remember_columns(self, index: so.ScipIndex) -> None:
        """The column of each symbol's first definition, in the order the shared reader keeps them, and every one."""
        for doc in index.documents:
            for occ in doc.occurrences:
                if occ.is_definition and occ.symbol and not so.is_local(occ.symbol):
                    self.columns.setdefault(occ.symbol, occ.col)
                    self.all_definitions.setdefault(occ.symbol, []).append((doc.path, occ.line, occ.col))

    def enclose_functions(self, index: so.ScipIndex) -> int:
        """scip-clang gives no definition an enclosing range, and the shared reader names a call's caller by the
        innermost one around it: each function's definition gets the span from its name to its body's `}`. A
        declaration has no body and gets none. Returns how many got one."""
        given = 0
        for doc in index.documents:
            src = self.source(doc.path)
            for occ in doc.occurrences:
                if not occ.is_definition or occ.enclosing is not None or so.descriptor_class(occ.symbol) != "method":
                    continue
                body = src.body_after(src.offset(occ.end_line, occ.end_col))
                if body is not None:
                    occ.enclosing = (occ.line, occ.col, *src.position(body[1]))
                    given += 1
        return given

    def spelled(self, path: str, line: int, col: int, name: str) -> bool:
        """Whether ``name`` is written at that place (whitespace ignored)."""
        return re.sub(r"\s", "", self.source(path).line(line)[col:]).startswith(re.sub(r"\s", "", name))

    def prefer_written(self, truth: so.Truth) -> int:
        """A symbol defined both by a macro's expansion and in writing (`LUAI_DDEC(..x..)` in a header, `x = {..}` in
        a .c file; a template's specialisations made by a macro) is matched where it is written. Returns how many
        moved."""
        moved = 0
        for d in truth.definitions.values():
            written = None if d.cls == "macro" or self.spelled(d.path, d.line, self.columns.get(d.symbol, 0), d.name) else self._written(d)
            if written is not None:
                d.path, d.line, self.columns[d.symbol] = written
                moved += 1
        return moved

    def _written(self, d: so.Definition) -> tuple[str, int, int] | None:
        return next((place for place in self.all_definitions.get(d.symbol, ()) if self.spelled(*place, d.name)), None)

    def remember_duplicates(self, truth: so.Truth) -> None:
        """Symbols that repeat an earlier one's place, name and class: one entity indexed twice."""
        seen: set[tuple[str, int, str, str]] = set()
        for d in truth.definitions.values():
            key = (d.path, d.line, d.name, d.cls)
            if key in seen:
                self.duplicates.add(d.symbol)
            seen.add(key)

    def rename(self, d: so.Definition, defs: dict[str, so.Definition]) -> str:
        """The graph's name for a definition: a macro's identifier at its location, a template without arguments."""
        if d.cls != "macro":
            m = _TEMPLATE_NAME.fullmatch(d.name)
            return m.group(1) if m else d.name
        m = _MACRO_LOCATION.search(d.symbol.rstrip("!").strip("`"))
        ident = _IDENT.match(self.source(d.path).line(int(m.group(1)) - 1)[int(m.group(2)) - 1 :]) if m else None
        return ident.group(0) if ident else d.name

    def def_filter(self, d: so.Definition) -> bool:
        """Whether a definition counts as a graph symbol."""
        return self.exclusion(d) is None

    def exclusion(self, d: so.Definition) -> str | None:
        """Why a definition is not a graph symbol, or None when it is one."""
        if d.cls not in _COUNTED_CLASSES:
            return d.cls
        if not d.path.endswith(READ_EXTENSIONS):
            return "file_not_read"
        if d.cls == "macro":
            return "include_guard" if self.source(d.path).guard == d.name else None
        rules = (
            self._inside_function,
            self._indexed_twice,
            self._unnamed_type,
            self._conversion_operator,
            self._made_by_macro,
            self._using_declaration,
            self._enum_constant_or_field,
        )
        return next((reason for rule in rules if (reason := rule(d)) is not None), None)

    @staticmethod
    def _inside_function(d: so.Definition) -> str | None:
        """Anything declared in a function body, a member of a class declared there included."""
        owner, up = owner_symbol(d.symbol), d.symbol
        while owner != up:
            if so.descriptor_class(owner) == "method":
                return "inside_function"
            owner, up = owner_symbol(owner), owner
        return None

    def _indexed_twice(self, d: so.Definition) -> str | None:
        return "same_definition_twice" if d.symbol in self.duplicates else None

    @staticmethod
    def _unnamed_type(d: so.Definition) -> str | None:
        return "unnamed_type" if d.name.startswith("$") or "$anonymous_type" in owner_symbol(d.symbol) else None

    @staticmethod
    def _conversion_operator(d: so.Definition) -> str | None:
        # named by the indexer's spelling of the type (`operator unsigned int`)
        return "conversion_operator" if _CONVERSION_OPERATOR.match(d.name) else None

    def _made_by_macro(self, d: so.Definition) -> str | None:
        """A name not written where it is defined: a macro's expansion made it there."""
        col = self.columns.get(d.symbol)
        return "made_by_macro" if col is not None and not self.spelled(d.path, d.line, col, d.name) else None

    def _using_declaration(self, d: so.Definition) -> str | None:
        line = self.source(d.path).line(d.line)
        found = re.match(r"\s*using\s+(?!namespace\b)[\w:<>, ]*::\s*" + re.escape(d.name) + r"\s*;", line)
        return "using_declaration" if found else None

    def _enum_constant_or_field(self, d: so.Definition) -> str | None:
        """A term inside an enum's braces, or a non-static one inside a struct's, union's or class's."""
        if d.cls != "term":
            return None
        src = self.source(d.path)
        line = src.line(d.line)
        m = re.search(r"(?<!\w)" + re.escape(d.name) + r"(?!\w)", line)
        head = src.head_around(src.offset(d.line, m.start() if m else 0))
        if head is None:
            return None
        if _ENUM_HEAD.search(head):
            return "enum_constant"
        static = re.search(r"\bstatic\b", line[: m.start()] if m else line)
        return "field" if _RECORD_HEAD.search(_ATTRIBUTES.sub(" ", head)) and not static else None


class _Scoped:
    """The graph seen through one language's files that the index covers: their nodes, and the edges from them."""

    def __init__(self, graph, files: set[str]) -> None:
        self.graph, self.files = graph, files

    def iter_nodes(self):
        """The nodes in the files in scope."""
        return (n for n in self.graph.iter_nodes() if n.file_path in self.files)

    def iter_edges(self, dispatch: bool = False):
        """The edges from a node in the files in scope. The CALLS edges to overrides a virtual call may reach
        (`override_dispatch`) are not what the index records as calls: only with ``dispatch``, and then only they."""
        for e in self.graph.iter_edges():
            src = self.graph.get_node(e.source_id)
            if src is not None and src.file_path in self.files and _dispatched(e) == dispatch:
                yield e

    def get_node(self, node_id):
        """Any node of the graph, in scope or not (an edge's target may be elsewhere)."""
        return self.graph.get_node(node_id)


class FileLanguages:
    """Which language each document is scored in, and which files the repository holds."""

    def __init__(self, graph, language: str, also: dict[str, str] | None = None) -> None:
        """``also``: languages for files with no symbols (the import grader passes what each file's edges say)."""
        self.language = language
        self.read_as = {**(also or {}), **file_languages(graph)}
        self.mine = {p for p, lang in self.read_as.items() if lang == language}
        self.majority = Counter(self.read_as.values()).most_common(1)[0][0] if self.read_as else language
        self.tracked = {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE}

    def of(self, path: str) -> str:
        """The language the graph read a file as; a document with no graph symbols takes its extension's, and a
        header the repository's majority."""
        if path in self.read_as:
            return self.read_as[path]
        if path.endswith(".c"):
            return "c"
        return "cpp" if path.endswith(READ_EXTENSIONS) and not path.endswith(".h") else self.majority

    def scored(self, d: so.Definition) -> bool:
        """Whether a definition is in this language and in a file the repository holds."""
        return self.of(d.path) == self.language and d.path in self.tracked


def other_definitions(index: so.ScipIndex, truth: so.Truth, keep) -> dict[tuple[str, str], list[int]]:
    """(path, name) -> 1-based lines of the counted symbols' definitions that the shared reader did not keep."""
    out: dict[tuple[str, str], list[int]] = {}
    for doc in index.documents:
        for occ in doc.occurrences:
            d = truth.definitions.get(occ.symbol) if occ.is_definition else None
            if d is not None and keep(d) and (doc.path, occ.line) != (d.path, d.line):
                out.setdefault((doc.path, d.name), []).append(occ.line + 1)
    return out


def definition_lines(index: so.ScipIndex) -> set[tuple[str, int]]:
    """(path, 1-based line) of every global definition the index records."""
    return {
        (doc.path, occ.line + 1)
        for doc in index.documents
        for occ in doc.occurrences
        if occ.is_definition and occ.symbol and not so.is_local(occ.symbol)
    }


def renamed_lines(truth: so.Truth, profile: CFamilyProfile) -> set[tuple[str, int]]:
    """(path, 1-based line) of the definitions whose names cannot be compared: made by a macro there, or a conversion
    operator the index names by its own spelling of the type."""
    return {(d.path, d.line + 1) for d in truth.definitions.values() if profile.exclusion(d) in ("made_by_macro", "conversion_operator")}


@dataclass
class ExtraJudge:
    """What the index says around a node it has no definition for."""

    others: dict[tuple[str, str], list[int]]  # (path, name) -> lines of definitions the shared reader did not keep
    defined: set[tuple[str, int]]  # (path, line) of every global definition
    made: set[tuple[str, int]]  # (path, line) of definitions named otherwise
    profile: CFamilyProfile

    def cause(self, n) -> str:
        """On another definition of a counted symbol, in an `#if` branch, on the first line of a definition the index
        names otherwise (`TEST(Suite, Name)`, `operator unsigned()`), inside an `extern "C" {` block on lines where
        the index records no definition at all, or none of these (wrong)."""
        first, last = n.start_line or 0, n.end_line or n.start_line or 0
        if any(first <= ln <= last for ln in self.others.get((n.file_path, n.name), ())):
            return "at_another_scip_definition"
        if (n.metadata or {}).get("cfg"):
            return "in_preprocessor_branches"
        if (n.file_path, first) in self.made:
            return "at_a_definition_named_otherwise"
        if self._in_unindexed_extern_c(n.file_path, first, last):
            return "in_extern_c_where_the_index_has_no_definitions"
        return "wrong"

    def _in_unindexed_extern_c(self, path: str, first: int, last: int) -> bool:
        """Inside an `extern "C" {` block, with no index definition on the node's first lines: scip-clang 0.4.3 records
        none in such a block of a C++ file."""
        near = range(first, min(last, first + 3) + 1)
        return not any((path, ln) in self.defined for ln in near) and _in_extern_c(self.profile.source(path), first)


def classify_extras(graph, extra_ids: list[str], judge: ExtraJudge) -> tuple[Counter, list[str]]:
    """The cause of each extra node (see `ExtraJudge.cause`). Returns the counts and the wrong ones."""
    causes = {nid: judge.cause(n) for nid in extra_ids if (n := graph.get_node(nid)) is not None}
    return Counter(causes.values()), [nid for nid, cause in causes.items() if cause == "wrong"]


def _in_extern_c(src: _Source, line: int) -> bool:
    return any(_EXTERN_C_HEAD.search(h) for h in src.heads_around(src.offset(line - 1, 0)))


def file_languages(graph, languages: tuple[str, ...] = ("c", "cpp")) -> dict[str, str]:
    """file path -> the language its symbols were read as (File nodes carry none)."""
    out: dict[str, str] = {}
    for n in graph.iter_nodes():
        lang = (n.metadata or {}).get("language")
        if lang in languages:
            out.setdefault(n.file_path, lang)
    return out


def grade(index_path: str, repo: Path, graph_dir: Path, language: str) -> tuple[dict, dict]:
    """The report for one language of one graph against one index, and the missed/extra lists."""
    graph_all = load_graph(graph_dir)
    files = FileLanguages(graph_all, language)
    profile = CFamilyProfile(repo)

    def in_language(d: so.Definition) -> bool:
        """Whether a definition is scored: this language, a file the repository holds, and a graph symbol."""
        return files.scored(d) and profile.def_filter(d)

    extensions = (".c", ".h") if language == "c" else (".cc", ".cpp", ".cxx", ".hpp", ".h")
    so.register_profile(
        language,
        so.LanguageProfile(extensions=extensions, def_filter=in_language, rename=profile.rename, macro_after=_MACRO_CALL),
    )
    index = so.load_index(index_path)
    profile.remember_columns(index)
    bodies = profile.enclose_functions(index)
    truth = so.build_truth(index, repo, language)
    extends, truth.implementations = heritage(index)  # overrides are graded as IMPLEMENTS by the shared scorer
    calls = set(truth.calls)  # before the scorer narrows anything: the dispatch truth composes them with overrides
    moved = profile.prefer_written(truth)
    profile.remember_duplicates(truth)
    documents = {d.path for d in index.documents}
    scoped = _Scoped(graph_all, files.mine & documents)
    result = so.score(truth, scoped, symbol_kinds=SYMBOL_KINDS, def_filter=in_language, language=language)
    detail = result.pop("_detail")
    nodes = [n for n in scoped.iter_nodes() if n.kind in SYMBOL_KINDS and (n.metadata or {}).get("language") == language]
    sym2node, node2sym, _missed, _extra = so.match_definitions(truth, nodes, def_filter=in_language)
    result["extends"], detail["missed_extends"], detail["extra_extends"] = _extends(scoped, extends, sym2node, node2sym)
    result["calls_by_override_dispatch"] = _dispatch(scoped, calls, truth.implementations, sym2node, node2sym)
    judge = ExtraJudge(other_definitions(index, truth, in_language), definition_lines(index), renamed_lines(truth, profile), profile)
    extras, detail["wrong_extra_nodes"] = classify_extras(graph_all, detail["extra_nodes"], judge)
    not_indexed = files.mine - documents
    report = {
        "index": f"{index.tool} {index.version}",
        "documents": len(documents),
        "graph_files_not_indexed": len(not_indexed),
        "nodes_in_files_not_indexed": sum(1 for n in graph_all.iter_nodes() if n.kind in SYMBOL_KINDS and n.file_path in not_indexed),
        "scip_definitions_by_rule": dict(_by_rule(truth, files, profile)),
        **result,
        "extra_nodes_by_cause": dict(extras),
        "definitions_moved_to_where_they_are_written": moved,
        "functions_given_their_body_as_enclosing_range": bodies,
        "definitions_active": _active(result["definitions"], extras),
    }
    return report, detail


_IMPLEMENTATION = 2  # a SCIP relationship's flag: the symbol implements the related one (derives from, overrides it)


def heritage(index: so.ScipIndex) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """The index's inheritance, from the implementation relationships scip-clang records on each symbol: (class, base
    class) pairs, and (method, the method it overrides) pairs."""
    classes: set[tuple[str, str]] = set()
    methods: set[tuple[str, str]] = set()
    for doc in index.documents:
        for info in doc.symbols:
            kind = so.descriptor_class(info.symbol)
            pairs = classes if kind == "type" else methods if kind == "method" else None
            for base, flags in info.relationships:
                if pairs is not None and flags & _IMPLEMENTATION:
                    pairs.add((info.symbol, base))
    return classes, methods


def _dispatched(edge) -> bool:
    return (edge.metadata or {}).get("resolution_tier") == "override_dispatch"


def _dispatch(scoped, calls: set[tuple[str, str]], overrides: set[tuple[str, str]], sym2node, node2sym) -> dict:
    """The graph's `override_dispatch` CALLS edges graded against the index's calls composed with its overrides: a
    call of `M` may reach every method that overrides `M`, directly or through another override."""
    reach = _overriders(overrides)
    want = {(c, o) for c, m in calls if c in sym2node for o in reach.get(m, ()) if o in sym2node}
    edges = (e for e in scoped.iter_edges(dispatch=True) if e.source_id in node2sym and e.target_id in node2sym)
    got = {(node2sym[e.source_id], node2sym[e.target_id]) for e in edges}
    return so.Score(len(want & got), len(want), len(got)).as_dict()


def _overriders(overrides: set[tuple[str, str]]) -> dict[str, set[str]]:
    """Each overridden method's overrides, directly or through another override."""
    direct: dict[str, set[str]] = defaultdict(set)
    for override, method in overrides:
        direct[method].add(override)
    reach: dict[str, set[str]] = {}
    for method in direct:
        seen, stack = set(), list(direct[method])
        while stack:
            o = stack.pop()
            if o not in seen:
                seen.add(o)
                stack.extend(direct.get(o, ()))
        reach[method] = seen
    return reach


def _extends(scoped, pairs: set[tuple[str, str]], sym2node, node2sym) -> tuple[dict, list, list]:
    """(class, base class) pairs graded against the graph's EXTENDS edges, and the missed and extra lists."""
    want = {(s, t) for s, t in pairs if s in sym2node and t in sym2node}
    got = _extends_edges(scoped, node2sym)
    score = so.Score(len(want & got), len(want), len(got)).as_dict()
    return score, _named(want - got, sym2node), _named(got - want, sym2node)


def _extends_edges(scoped, node2sym: dict[str, str]) -> set[tuple[str, str]]:
    """What the graph's EXTENDS edges say derives from what, between symbols the index has, as symbol pairs. The
    graph keeps direct bases; the index relates a class to every ancestor, so the edges are closed transitively."""
    from code_intel.constants import EdgeType

    direct: dict[str, set[str]] = defaultdict(set)
    for e in scoped.iter_edges():
        if e.type == EdgeType.EXTENDS:
            direct[e.source_id].add(e.target_id)
    out = set()
    for start in direct:
        seen, stack = set(), list(direct[start])
        while stack:
            base = stack.pop()
            if base not in seen:
                seen.add(base)
                stack.extend(direct.get(base, ()))
        out |= {(node2sym[start], node2sym[b]) for b in seen if start in node2sym and b in node2sym}
    return out


def _named(pairs: set[tuple[str, str]], sym2node: dict[str, str]) -> list[tuple[str, str]]:
    return sorted((sym2node[s], sym2node[t]) for s, t in pairs)


def _by_rule(truth: so.Truth, files: FileLanguages, profile: CFamilyProfile) -> Counter:
    """This language's definitions by the rule that set them apart, or "counted"."""
    return Counter(
        profile.exclusion(d) or ("counted" if d.path in files.tracked else "file_not_in_repository")
        for d in truth.definitions.values()
        if files.of(d.path) == files.language
    )


def _active(definitions: dict, extras: Counter) -> dict:
    """Recall, and precision over the nodes the index has an opinion on."""
    hits, expected = definitions["hits"], definitions["expected"]
    right, wrong = hits + extras["at_another_scip_definition"], extras["wrong"]
    return {
        "recall": round(hits / expected, 4) if expected else 1.0,
        "precision": round(right / (right + wrong), 4) if right + wrong else 1.0,
        "hits": hits,
        "expected": expected,
        "produced_outside_preprocessor_branches": right + wrong,
    }


def main(argv: list[str] | None = None) -> int:
    """Print the report as JSON; with --detail, write the missed and extra lists too."""
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--index", required=True, help="scip-clang index (index.scip)")
    ap.add_argument("--repo", required=True, help="repository root the index was built from")
    ap.add_argument("--graph", required=True, help="code-intel graph directory (holds graph.pickle)")
    ap.add_argument("--language", required=True, choices=("c", "cpp"))
    ap.add_argument("--detail", help="write the missed/extra lists as JSON here")
    args = ap.parse_args(argv)
    report, detail = grade(args.index, Path(args.repo), Path(args.graph), args.language)
    if args.detail:
        Path(args.detail).write_text(json.dumps(detail, indent=1))
    print(json.dumps(report, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
