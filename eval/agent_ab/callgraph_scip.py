"""Rust, Python, Java and TypeScript call graphs for impact tasks: a SCIP index -> normalized call-graph JSON.

The oracle is the indexer's own name resolution (rust-analyzer ``scip``; scip-python, i.e. pyright; scip-java, i.e.
javac; scip-typescript, i.e. the TypeScript checker), never code-intel. Decoding and call extraction are
``eval/scip_oracle.py`` (``load_index``, ``build_truth``): a call is a reference to a function/method symbol in call
position (``f(``, ``x.f(``, ``f::<T>(``; Java ``new Box<>(``; TypeScript ``f<T>(``, ``f?.(``, a tagged template
``` f`..` ```), attributed to the innermost enclosing definition by the indexer's ``enclosing_range`` (for Python, the span of
the def/class statement read with ``ast``, decorators excluded, with three scip-python quirks corrected: see
prepare_python). This module keeps the function/method part of that and names it:

  defs    every Definition occurrence of a global method-class symbol (``…().``): free functions, inherent and trait
          impl methods, trait method declarations (default or required), extern fns; Python functions and methods;
          Java methods and declared constructors (overloads are separate defs, flagged ``dup``); TypeScript
          functions, methods, interface method signatures, accessors, declared constructors and function-valued
          variables (``const f = () => ..``). ``qual`` comes from the descriptors:
          ``…/impl#[Searcher]search_path().`` -> ``Searcher.search_path``, ``…/impl#[Std][Sink]matched().`` ->
          ``Std.matched`` (the self type), ``…/Sink#matched().`` -> ``Sink.matched``, ``…/foo().`` -> ``foo``;
          Python ``…/Context#invoke().`` (after a backticked module descriptor such as click.core) ->
          ``Context.invoke`` (nested classes ``Outer.Inner.m``); Java ``…/Gson#`<init>`(+1).`` -> ``Gson.Gson``;
          TypeScript ``…/Parser#`<constructor>`().`` -> ``Parser.constructor``. A function nested in another
          function's body is not a def: it folds into the outermost enclosing function (so do methods of a class
          defined inside a function, of a Java anonymous class, and TypeScript closures: those are local symbols).
  calls   one row per call site whose callee is such a def; the caller is folded to the outermost enclosing function.
          Sites in a const/static/variable/field initialiser, a class body or initializer block, or outside any
          definition are dropped with the reason. A construction is a call of a constructor only where the index
          resolves it to one: scip-java names the ``<init>`` that ``new Foo(..)``, ``super(..)`` or ``this(..)``
          calls (an implicit default constructor is declared nowhere: no def, its sites dropped); scip-typescript
          names a declared ``constructor`` at ``new Foo(..)``, but the class when Foo declares none; scip-python
          names the class at ``Foo(..)``, never ``__init__``. Those class-named sites are counted in the notes
          (``class_construction_not_a_call``), not rows.
  test    Rust: files under a ``tests``/``benches``/``examples`` directory, files starting ``#![cfg(test)]``, items
          under a ``#[cfg(test)]`` module (inline or ``mod x;``), and fns carrying ``#[test]``/``#[cfg(test)]``
          (``#[tokio::test]`` too). Python: files under ``tests``/``test``, ``test_*.py``, ``*_test.py``, ``conftest.py``.
          Java: files under a ``test`` directory (``src/test/java``). TypeScript: ``test``/``tests``/``spec``/
          ``__test*__``/``__mocks__``/``examples`` directories, ``*.test.ts``, ``*.spec.ts``, ``*-test.ts`` and type
          declaration files (``*.d.ts``), which the question's scope leaves out too.

    python -m eval.agent_ab.callgraph_scip --index X.scip --repo CHECKOUT --fixture ripgrep \\
        --repo-url https://github.com/BurntSushi/ripgrep --sha <40 hex> --made-by '...' --out ripgrep.json
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import re
from collections import Counter
from collections.abc import Iterator, Set
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from eval.agent_ab.callgraph_format import (
    Call,
    Def,
    DefDraft,
    Graph,
    SourceFiles,
    name_defs,
    provenance_parser,
    run_cli,
)
from eval.scip_oracle import (
    _CALL_AFTER,
    DEFINITION,
    Document,
    LanguageProfile,
    Occurrence,
    ScipIndex,
    Truth,
    _line_starts,
    build_truth,
    descriptor_class,
    is_local,
    load_index,
    register_profile,
)

# -- symbol grammar -----------------------------------------------------------------------------------------------


class Descriptor(NamedTuple):
    """One descriptor of a SCIP symbol (the parts after scheme, manager, package and version)."""

    name: str
    kind: str  # namespace, type, term, meta, macro, method, type_parameter, parameter
    end: int  # offset just past it in the symbol's descriptor string


_NAME = r"(?:`(?:[^`]|``)*`|[\w+\-$]*)"  # plain, or backtick-escaped with `` for a backtick
_DESCRIPTOR = re.compile(
    rf"\[(?P<type_parameter>{_NAME})\]|\((?P<parameter>{_NAME})\)"
    rf"|(?P<name>{_NAME})(?:(?P<method>\([^)]*\)\.)|(?P<suffix>[/#.:!]))"
)
_SUFFIX_KIND = {"/": "namespace", "#": "type", ".": "term", ":": "meta", "!": "macro"}


def _unescape(name: str) -> str:
    return name[1:-1].replace("``", "`") if name.startswith("`") else name


def split_symbol(symbol: str) -> tuple[str, str]:
    """``scheme manager package version descriptors`` -> (the first four, space-terminated; the descriptors)."""
    parts = symbol.split(" ", 4)
    if len(parts) < 5:
        raise ValueError(f"not a global SCIP symbol: {symbol!r}")
    return " ".join(parts[:4]) + " ", parts[4]


def descriptors(symbol: str) -> list[Descriptor]:
    """``rust-analyzer cargo pkg 1.0 m/impl#[`Foo<T>`][Tr]bar().`` -> m (namespace), impl (type), Foo<T> and Tr
    (type_parameter), bar (method)."""
    text, i, out = split_symbol(symbol)[1], 0, []
    while i < len(text):
        m = _DESCRIPTOR.match(text, i)
        if m is None or m.end() == i:
            raise ValueError(f"bad SCIP descriptor at {text[i:]!r} in {symbol!r}")
        out.append(Descriptor(*_name_and_kind(m), m.end()))
        i = m.end()
    return out


def _name_and_kind(m: re.Match[str]) -> tuple[str, str]:
    for kind in ("type_parameter", "parameter"):
        if m[kind] is not None:
            return _unescape(m[kind]), kind
    return _unescape(m["name"]), "method" if m["method"] else _SUFFIX_KIND[m["suffix"]]


def prefix_symbol(symbol: str, end: int) -> str:
    """The symbol of an enclosing descriptor: ``symbol`` cut ``end`` characters into its descriptors."""
    head, text = split_symbol(symbol)
    return head + text[:end]


def bare_type(name: str) -> str:
    """Self type as written in an impl symbol -> its bare name: ``&'a mut Foo<T>`` -> Foo, ``grep::Sink`` -> Sink,
    ``Box<dyn Fn()>`` -> Box, ``[u8]`` -> [u8]."""
    name = re.sub(r"^(?:&(?:'\w+\s+)?(?:mut\s+)?|\*(?:const|mut)\s+)+", "", name.strip())
    name = re.sub(r"^dyn\s+", "", name)
    return re.sub(r"<.*", "", name).rsplit("::", 1)[-1].strip()


def qual_of(symbol: str) -> tuple[str, str | None]:
    """(qual, owner) for a function symbol. ``owner`` is the outermost function it is nested in (None for an item at
    module, impl, trait or class level): a nested function folds into its owner."""
    descs = descriptors(symbol)
    if not descs or descs[-1].kind != "method":
        raise ValueError(f"not a function symbol: {symbol!r}")
    outer = next((d for d in descs[:-1] if d.kind == "method"), None)
    if outer is not None:
        owner = prefix_symbol(symbol, outer.end)
        return qual_of(owner)[0], owner
    return _member_qual(descs[:-1], descs[-1].name), None


def _member_qual(owners: list[Descriptor], name: str) -> str:
    """rust-analyzer's impl block ``impl#[SelfType][Trait]name().`` -> SelfType.name; a trait item ``Sink#matched().``
    or a Python method ``Outer#Inner#m().`` -> the types joined; a free function -> its name."""
    rest, tparams = _trailing(owners, "type_parameter")
    if tparams and rest and rest[-1][:2] == ("impl", "type"):
        return f"{bare_type(tparams[0])}.{name}"
    types = _trailing(rest, "type")[1]
    return ".".join([*types, _source_name(name, types)])


# member names an indexer spells differently from the source -> how the source declares them
_SPECIAL_NAMES = {"<constructor>": "constructor"}  # scip-typescript
_ACCESSOR = re.compile(r"^<(?:get|set)>(?=.)")  # scip-typescript accessors: `<get>size` is declared `get size()`


def _source_name(name: str, types: list[str]) -> str:
    """The name a member is declared and asked about by: scip-java's constructor ``Foo#`<init>`().`` is ``Foo``'s
    own name (Java names a constructor after its class, so the def reads ``Foo.Foo``), scip-typescript's
    ``<constructor>`` is ``constructor`` and its ``<get>size`` is ``size``. Other names are already the source's."""
    if name == "<init>" and types:
        return types[-1]
    return _SPECIAL_NAMES.get(name) or _ACCESSOR.sub("", name)


def _trailing(descs: list[Descriptor], kind: str) -> tuple[list[Descriptor], list[str]]:
    """(the descriptors before the trailing run of ``kind``, the names in that run)."""
    i = len(descs)
    while i and descs[i - 1].kind == kind:
        i -= 1
    return descs[:i], [d.name for d in descs[i:]]


# -- per-language rules (data, not branches) -----------------------------------------------------------------------


@dataclass(frozen=True)
class LanguageRules:
    """What differs between languages, as data: test locations, why non-function callers have no rows, and quirks."""

    indexer: str
    test_dirs: frozenset[str]
    test_file_globs: tuple[str, ...]
    # descriptor class of a caller that is no function -> why its call sites have no row
    caller_drops: dict[str, str]
    # the keyword on a hand-written definition's line; without it the function came from a macro expansion. None:
    # the language has no such keyword (Java), or no macros (TypeScript), so every definition is hand-written
    def_keyword: str | None
    # Rust: #[cfg(test)] modules and items and #[test] fns are test code
    cfg_test_attributes: bool = False
    # Python: def/class spans and scip-python's scoping quirks are read from `ast` (see prepare_python)
    enclosing_from_ast: bool = False
    # the scip_oracle profile build_truth reads call syntax from (what may follow a callee's name before its `(`)
    truth_profile: str = ""
    call_after: re.Pattern[str] = _CALL_AFTER
    # Java: a method definition without enclosing_range is the implicit default constructor, defined at the class
    # name and declared nowhere in the source: no def, and its call sites (`new Foo()`) have no row
    implicit_without_span: bool = False
    # TypeScript: scip-typescript's quirks, read off its FileIndexer (0.4.0, unchanged in 0.6.2); see
    # promote_function_values and merge_overload_spans
    function_valued_terms: bool = False
    overloads_share_a_symbol: bool = False
    # count call-position references to classes (`Foo(...)`, `new Foo(...)` where the index names the class): they
    # construct an object but are no call rows, because the index resolves them to no function
    count_class_calls: bool = False


# Java: `new Box<>(1)`, `new Box<Item>(x)` put type arguments between a constructor's name and its `(`
_JAVA_CALL_AFTER = re.compile(r"\s*(?:<[^;{}()]*>\s*)?\(")
# TypeScript: the same, plus `f?.(x)` and a tagged template `` f`..` ``, which the checker resolves as a call of f
_TS_CALL_AFTER = re.compile(r"\s*(?:<[^;{}()]*>\s*)?(?:\?\.\s*)?[(`]")

RULES = {
    "rust": LanguageRules(
        indexer="rust-analyzer scip",
        test_dirs=frozenset({"tests", "benches", "examples"}),
        test_file_globs=(),
        caller_drops={
            "term": "const_or_static_initializer",
            "type": "inside_type_definition",
        },
        def_keyword="fn",
        cfg_test_attributes=True,
        truth_profile="rust",
    ),
    "python": LanguageRules(
        indexer="scip-python",
        test_dirs=frozenset({"tests", "test"}),
        test_file_globs=("test_*.py", "*_test.py", "conftest.py"),
        caller_drops={"term": "variable_initializer", "type": "class_body"},
        def_keyword="def",
        enclosing_from_ast=True,
        truth_profile="python",
        count_class_calls=True,
    ),
    "typescript": LanguageRules(
        indexer="scip-typescript",
        # what the question's scope leaves out: tests (`__tests__`, helper dirs such as graphql-js's
        # `__testUtils__`), examples and type declaration files
        test_dirs=frozenset({"test", "tests", "spec", "__test*__", "__mocks__", "examples"}),
        test_file_globs=("*.test.ts", "*.spec.ts", "*-test.ts", "*.test.tsx", "*.spec.tsx", "*.test-d.ts", "*.d.ts"),
        # scip-typescript gives a class property, an accessor (get/set), a static block or a non-function variable no
        # enclosing_range: their call sites fall to the class ("class_body") or to no definition at all
        # ("outside_any_definition")
        caller_drops={"term": "variable_initializer", "type": "class_body"},
        def_keyword=None,
        truth_profile="agent-ab/typescript",
        call_after=_TS_CALL_AFTER,
        function_valued_terms=True,
        overloads_share_a_symbol=True,
        count_class_calls=True,
    ),
    "java": LanguageRules(
        indexer="scip-java",
        test_dirs=frozenset({"test"}),  # Maven/Gradle src/test/java
        test_file_globs=(),
        # a field's initializer (enum constants included); a static or instance initializer block
        caller_drops={"term": "field_initializer", "type": "initializer_block"},
        def_keyword=None,
        truth_profile="agent-ab/java",
        call_after=_JAVA_CALL_AFTER,
        implicit_without_span=True,
    ),
}
_TOOL_LANGUAGE = {
    "rust-analyzer": "rust",
    "scip-python": "python",
    "scip-java": "java",
    "scip-typescript": "typescript",
}
# build_truth reads a language's call syntax from scip_oracle's profiles; these keys are this module's own, so the
# shared "java" profile (scored by eval/oracle/java_scip.py) is left as it is
for _rules in RULES.values():
    if _rules.truth_profile.startswith("agent-ab/"):
        register_profile(_rules.truth_profile, LanguageProfile(extensions=(), call_after=_rules.call_after))


def detect_language(index: ScipIndex) -> str:
    """The rules to read an index with: by the indexer's name, else by its documents' language."""
    if index.tool in _TOOL_LANGUAGE:
        return _TOOL_LANGUAGE[index.tool]
    langs = Counter(d.language.lower() for d in index.documents if d.language.lower() in RULES)
    if not langs:
        raise ValueError(f"no rules for indexer {index.tool!r}; pass --language")
    return langs.most_common(1)[0][0]


def is_test_location(path: str, rules: LanguageRules) -> bool:
    """Test code by where the file is: a test directory anywhere on its path (a name or a glob), or a test file
    name."""
    *dirs, base = path.split("/")
    in_test_dir = any(fnmatch.fnmatchcase(d, g) for d in dirs for g in rules.test_dirs)
    return in_test_dir or any(fnmatch.fnmatchcase(base, g) for g in rules.test_file_globs)


# -- Rust test attributes -------------------------------------------------------------------------------------------

_CFG_TEST = re.compile(r"\bcfg\s*\(\s*(?:all\s*\(\s*)?test\b")
_TEST_ATTR = re.compile(r"#\[\s*(?:[\w:]+::)?test\s*[\](]|#\[\s*bench\s*\]")


def attributes_before(lines: list[str], line: int, col: int = 0) -> str:
    """The item's own attribute/doc-comment block: the contiguous lines right above 0-based ``line`` that are
    attributes (multi-line ones included), comments or doc comments, plus the line's text before ``col`` (for
    ``#[cfg(test)] mod tests {`` on one line). Stops at a blank line or anything that ends the previous item."""
    out = [lines[line][:col]] if line < len(lines) else []
    i = line - 1
    while i >= 0 and line - i <= 40:
        t = lines[i].strip()
        if not t or (t.endswith(("{", "}", ";")) and not t.startswith(("#", "//", "/*", "*"))):
            break
        out.append(t)
        i -= 1
    return "\n".join(reversed(out))


def starts_with_cfg_test(lines: list[str]) -> bool:
    """``#![cfg(test)]`` among the file's leading inner attributes: the whole module is test code."""
    for t in (ln.strip() for ln in lines):
        if t.startswith("#!["):
            if _CFG_TEST.search(t):
                return True
        elif t and not t.startswith(("//", "/*", "*")):
            return False
    return False


@dataclass
class CfgTestCode:
    """Rust items that are test code by attribute: under a ``#[cfg(test)]`` module (inline or ``mod x;``, found at
    the module's definition occurrence), in a file opening with ``#![cfg(test)]``, or carrying ``#[cfg(test)]`` or a
    ``#[test]``-like attribute themselves."""

    modules: set[str]
    files: set[str]
    source: SourceFiles

    @classmethod
    def of(cls, places: dict[str, list[tuple[str, Occurrence]]], source: SourceFiles) -> CfgTestCode:
        """The cfg(test) modules and files of an index's definitions."""
        modules = {
            sym
            for sym, ps in places.items()
            if descriptor_class(sym) == "namespace"
            and any(_CFG_TEST.search(attributes_before(source.lines(p), o.line, o.col)) for p, o in ps)
        }
        paths = {p for ps in places.values() for p, _o in ps}
        return cls(modules, {p for p in paths if starts_with_cfg_test(source.lines(p))}, source)

    def holds(self, symbol: str, path: str, occ: Occurrence) -> bool:
        """Whether the item defined at ``occ`` is test code by attribute."""
        in_module = any(prefix_symbol(symbol, d.end) in self.modules for d in descriptors(symbol) if d.kind == "namespace")
        attrs = attributes_before(self.source.lines(path), occ.line, occ.col)
        return in_module or path in self.files or bool(_CFG_TEST.search(attrs) or _TEST_ATTR.search(attrs))


# -- Python enclosing ranges ------------------------------------------------------------------------------------------


Span = tuple[int, int, int, int]  # 0-based start line, col, end line, col
_PY_DEF_NAME = re.compile(r"(?:async\s+)?(?:def|class)\s+")


class PyDef(NamedTuple):
    """A def or class statement as ``ast`` reads it: where its name is (0-based line, col), its span (decorators
    excluded: they run in the enclosing scope, so a call in a decorator is not the function's), and where the name of
    the function it is nested in is, if it is."""

    at: tuple[int, int]
    name: str
    span: Span
    in_function: tuple[int, int] | None
    is_function: bool


def python_defs(text: str) -> list[PyDef]:
    """Every def/class statement of a module, each before the ones nested in it; none if it does not parse."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    lines, out = [ln.rstrip("\r") for ln in text.split("\n")], []

    def visit(node: ast.AST, owner: tuple[int, int] | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.append(_py_def(child, lines, owner))
                visit(child, out[-1].at if out[-1].is_function else owner)
            else:
                visit(child, owner)

    visit(tree, None)
    return out


def _py_def(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, lines: list[str], owner) -> PyDef:
    m = _PY_DEF_NAME.match(lines[node.lineno - 1], node.col_offset)
    span = (node.lineno - 1, node.col_offset, (node.end_lineno or node.lineno) - 1, node.end_col_offset or 0)
    return PyDef((node.lineno - 1, m.end() if m else node.col_offset), node.name, span, owner, not isinstance(node, ast.ClassDef))


def prepare_python(index: ScipIndex, source: SourceFiles) -> tuple[Counter, dict[str, str]]:
    """scip-python's quirks, corrected with each module's ``ast`` before build_truth reads the index
    (_redefinitions first, so a function nested in a redefinition finds its owner; then _rescope_nested and
    _statement_spans); their counts, as notes, and the aliases _alias_redefinitions gave. Documents missing from the
    checkout are left to build_truth, which counts them."""
    notes: Counter = Counter()
    for doc in index.documents:
        pydefs = python_defs(source.text(doc.path)) if source.has(doc.path) else []
        if pydefs:
            notes["python_redefinitions_made_definitions"] += _redefinitions(doc, pydefs)
            notes["python_nested_functions_rescoped"] += _rescope_nested(doc, pydefs, source.lines(doc.path))
            notes += _statement_spans(doc, pydefs)
    return notes, _alias_redefinitions(index)


def _global_definitions(doc: Document) -> dict[tuple[int, int], Occurrence]:
    """A document's definitions of global symbols, by where their name is."""
    return {(o.line, o.col): o for o in doc.occurrences if o.is_definition and not is_local(o.symbol)}


def _rescope_nested(doc: Document, pydefs: list[PyDef], lines: list[str]) -> int:
    """scip-python scopes a function nested in a method as a method of the class (``…/CliRunner#visible_input().`` for
    a def inside ``CliRunner.isolation``), unlike one nested in a module-level function (``…/command().decorator().``).
    Give it the nested symbol ``<enclosing function's symbol><name>().``, so it folds into that function as nested
    functions do: its definition, and the bare-name references in the enclosing function's body (``self.name(`` is the
    class's method). Outer functions go first, so a function nested two deep gets its renamed owner. Returns how many."""
    at = _global_definitions(doc)
    spans = {d.at: d.span for d in pydefs}
    renamed = 0
    for d in pydefs:
        occ, owner = _misscoped(d, at), d.in_function
        if occ is not None and owner is not None:  # _misscoped finds none without an owner
            _rename_in_body(doc, occ, f"{at[owner].symbol}{d.name}().", spans[owner], lines)
            renamed += 1
    return renamed


def _misscoped(d: PyDef, at: dict[tuple[int, int], Occurrence]) -> Occurrence | None:
    """The definition of a function nested in a function whose symbol nests it in no function (scip-python's
    ``Class#name().`` for a def in a method), or None."""
    occ, owner = at.get(d.at), at.get(d.in_function) if d.in_function else None
    if d.is_function and occ and owner and descriptor_class(occ.symbol) == "method" and qual_of(occ.symbol)[1] is None:
        return occ
    return None


def _rename_in_body(doc: Document, occ: Occurrence, new: str, span: Span, lines: list[str]) -> None:
    """Rename a definition, and the bare-name references to it in ``span`` (``self.name(`` is the class's method)."""
    old, (sl, sc, el, ec) = occ.symbol, span
    for o in doc.occurrences:
        bare = (sl, sc) <= (o.line, o.col) <= (el, ec) and not lines[o.line][: o.col].rstrip().endswith(".")
        if o.symbol == old and (o is occ or (bare and not o.is_definition)):
            o.symbol = new


def _statement_spans(doc: Document, pydefs: list[PyDef]) -> Counter:
    """Every function and class definition gets its statement's span: where scip-python gave none
    (``python_enclosing_ranges_from_ast``), and where its span starts above the def line, at the decorators
    (``python_decorators_cut_from_spans``)."""
    at = _global_definitions(doc)
    counts: Counter = Counter()
    for d in pydefs:
        occ = at.get(d.at)
        if occ is None or descriptor_class(occ.symbol) not in ("method", "type"):
            continue
        counts["python_enclosing_ranges_from_ast"] += occ.enclosing is None
        counts["python_decorators_cut_from_spans"] += occ.enclosing is not None and occ.enclosing[0] < d.span[0]
        occ.enclosing = d.span
    return counts


def _redefinitions(doc: Document, pydefs: list[PyDef]) -> int:
    """scip-python defines a function at its first ``def`` only: a later ``def`` of the name in the same scope (the
    implementation after ``@overload`` stubs, the other branch of ``if WIN: def getchar ... else: def getchar ...``) is
    a reference to it, so the calls in its body would belong to no definition. Make each such ``def`` another
    definition of the symbol, with its statement's span. Returns how many."""
    defined = {o.symbol for o in _global_definitions(doc).values() if descriptor_class(o.symbol) == "method"}
    spans = {d.at: d.span for d in pydefs if d.is_function}
    made = 0
    for o in doc.occurrences:
        if not o.is_definition and o.symbol in defined and (o.line, o.col) in spans:
            o.roles |= DEFINITION
            o.enclosing = spans[o.line, o.col]
            made += 1
    return made


def _alias_redefinitions(index: ScipIndex) -> dict[str, str]:
    """build_truth keeps one definition per symbol, and the innermost by span size is the caller: neither works for a
    function defined twice in a file, nor would one joined span (``if WIN: def raw_terminal ... def getchar ...`` holds
    the Windows getchar, and the joined raw_terminal, the smaller span, would take its calls). So each later
    definition gets an alias symbol, ``…/getchar(redefinition2).``, for build_truth alone (scip-python writes no method
    disambiguators): the calls in its body are the alias's. Returns alias -> symbol; unalias_redefinitions undoes it."""
    aliases: dict[str, str] = {}
    for doc in index.documents:
        for sym, occs in _function_definitions(doc).items():
            for n, o in enumerate(sorted(occs, key=lambda o: (o.line, o.col))[1:], start=2):
                o.symbol = f"{sym[:-3]}(redefinition{n})."
                aliases[o.symbol] = sym
    return aliases


def unalias_redefinitions(index: ScipIndex, sites: list[tuple[str, int, str, str]], aliases: dict[str, str]) -> list:
    """build_truth's call sites with each alias caller named as its function again, after the definitions get their
    symbol back. The function's def then spans from its first definition to the end of its last, as an overloaded
    TypeScript function's does (merge_overload_spans): its calls lie in its def."""
    if not aliases:
        return sites
    for doc in index.documents:
        for o in doc.occurrences:
            o.symbol = aliases.get(o.symbol, o.symbol)
    merge_overload_spans(index)
    return [(path, line, aliases.get(caller, caller), callee) for path, line, caller, callee in sites]


# -- TypeScript (scip-typescript) -------------------------------------------------------------------------------------


def promote_function_values(index: ScipIndex) -> int:
    """``const parse = (s: string) => ...`` (or ``= function ...``) is a function, but scip-typescript names it a
    term, ``…/parse.``, so build_truth would see neither calls of it nor a caller for the calls in its body. It gives a
    variable an enclosing_range only when the initializer is function-like (FileIndexer.visitSymbolOccurrence: the
    initializer's span in 0.4.0, the whole statement's from 0.5), which is how such a term is told apart from a plain
    value or a class property: rename it to the method symbol ``…/parse().`` everywhere. Returns how many."""
    promoted = {
        o.symbol
        for doc in index.documents
        for o in doc.occurrences
        if o.is_definition and o.enclosing is not None and not is_local(o.symbol) and descriptor_class(o.symbol) == "term"
    }
    for doc in index.documents:
        for o in doc.occurrences:
            if o.symbol in promoted:
                o.symbol = f"{o.symbol[:-1]}()."
    return len(promoted)


def merge_overload_spans(index: ScipIndex) -> int:
    """Every signature of an overloaded TypeScript function or method defines one shared symbol, and build_truth
    attributes calls by the first definition's span: a signature without a body. Give each definition of such a
    symbol the span from its first signature to the end of its implementation. Returns how many symbols."""
    merged = 0
    for doc in index.documents:
        for occs in _function_definitions(doc).values():
            if len(occs) > 1:
                spans = [o.enclosing for o in occs if o.enclosing is not None]  # all: _function_definitions keeps those
                (l0, c0), (l1, c1) = min(e[:2] for e in spans), max(e[2:] for e in spans)
                span = (l0, c0, l1, c1)
                for o in occs:
                    o.enclosing = span
                merged += 1
    return merged


def _function_definitions(doc: Document) -> dict[str, list[Occurrence]]:
    """A document's definitions of functions that carry an enclosing_range, by symbol."""
    by_symbol: dict[str, list[Occurrence]] = {}
    for o in doc.occurrences:
        if o.is_definition and o.enclosing is not None and descriptor_class(o.symbol) == "method":
            by_symbol.setdefault(o.symbol, []).append(o)
    return by_symbol


def prepare_typescript(index: ScipIndex, rules: LanguageRules) -> Counter:
    """The TypeScript pre-passes the rules ask for, before build_truth reads the index; their counts, as notes."""
    return Counter(
        {
            "typescript_function_valued_variables_promoted": promote_function_values(index) if rules.function_valued_terms else 0,
            "typescript_overloaded_symbols_merged": merge_overload_spans(index) if rules.overloads_share_a_symbol else 0,
        }
    )


# -- conversion -----------------------------------------------------------------------------------------------------


def definition_places(index: ScipIndex) -> dict[str, list[tuple[str, Occurrence]]]:
    """Every definition occurrence of every global symbol, in index order (a symbol can be defined twice)."""
    places: dict[str, list[tuple[str, Occurrence]]] = {}
    for doc in index.documents:
        for occ in doc.occurrences:
            if occ.is_definition and occ.symbol and not is_local(occ.symbol):
                places.setdefault(occ.symbol, []).append((doc.path, occ))
    return places


@dataclass
class Functions:
    """First-party functions by symbol; a nested function maps to the outermost function it folds into."""

    defs: list[Def]
    by_symbol: dict[str, Def]
    nested: dict[str, str]
    defined_twice: int  # symbols with more than one definition: the first counts, as in build_truth
    implicit: frozenset[str] = frozenset()  # Java's implicit default constructors: no def, declared in no source

    def outermost(self, symbol: str) -> Def | None:
        """The def a function's call sites belong to: itself, or the function it is nested in."""
        return self.by_symbol.get(self.nested.get(symbol, symbol))


def implicit_functions(places: dict[str, list[tuple[str, Occurrence]]], rules: LanguageRules) -> frozenset[str]:
    """Functions the index defines but no source declares: with ``implicit_without_span`` (scip-java), a method
    definition that has no enclosing_range. In scip-java those are exactly the implicit default constructors, each
    defined at its class's name."""
    if not rules.implicit_without_span:
        return frozenset()
    return frozenset(s for s, ps in places.items() if descriptor_class(s) == "method" and ps[0][1].enclosing is None)


def functions(
    places: dict[str, list[tuple[str, Occurrence]]],
    rules: LanguageRules,
    source: SourceFiles,
) -> Functions:
    """The first-party functions of an index, named and test-flagged by the language's rules."""
    is_test_item = CfgTestCode.of(places, source).holds if rules.cfg_test_attributes else (lambda *_: False)
    implicit = implicit_functions(places, rules)
    tops, nested = _split_nested({s: ps for s, ps in places.items() if s not in implicit})
    defs = name_defs(
        DefDraft(
            path,
            qual,
            occ.line + 1,
            (occ.enclosing[2] if occ.enclosing else occ.line) + 1,
            is_test_location(path, rules) or is_test_item(sym, path, occ),
            sym,
            generated=not _written_at(source.lines(path)[occ.line], qual, rules),
        )
        for sym, qual, path, occ in tops
    )
    twice = sum(1 for sym, *_ in tops if len(places[sym]) > 1)
    by_symbol = {sym: d for (sym, *_), d in zip(tops, defs, strict=True)}
    return Functions(defs, by_symbol, nested, twice, implicit)


def _written_at(line: str, qual: str, rules: LanguageRules) -> bool:
    """Whether the definition's line declares it (``fn name`` / ``def name``). A function a macro generates is defined
    at the macro call's token instead (fd's table-driven tests: ``kilo_plus: ("+1k", ...)``)."""
    if rules.def_keyword is None:
        return True
    name = re.escape(qual.rsplit(".", 1)[-1])
    return re.search(rf"\b{rules.def_keyword}\s+(?:r#)?{name}\b", line) is not None


def _split_nested(
    places: dict[str, list[tuple[str, Occurrence]]],
) -> tuple[list[tuple], dict[str, str]]:
    """(top-level functions as (symbol, qual, path, first definition) in file order, nested function -> owner)."""
    tops, nested = [], {}
    for sym, ps in places.items():
        if descriptor_class(sym) != "method":
            continue
        qual, owner = qual_of(sym)
        if owner is None:
            tops.append((sym, qual, *ps[0]))
        else:
            nested[sym] = owner
    return sorted(tops, key=lambda r: (r[2], r[3].line, r[3].col)), nested


def call_row(
    site: tuple[str, int, str, str],
    funcs: Functions,
    rules: LanguageRules,
    source: SourceFiles,
) -> Call | str:
    """The row for one call site of build_truth, or why it has none."""
    path, line, caller, callee = site
    if callee in funcs.nested:
        return "nested_fn_callee"  # only its owner can call it, and the owner is where it folds
    if callee in funcs.implicit:
        return "implicit_constructor_callee"  # `new Foo()` of a class that declares no constructor
    caller_class = descriptor_class(caller)
    if caller_class != "method":
        return rules.caller_drops.get(caller_class, f"caller_{caller_class}")
    src = funcs.outermost(caller)
    if src is None:
        return "caller_not_a_def"  # a nested function whose owner, cut from its symbol, is not defined
    return source.call(src, funcs.by_symbol[callee], path, line + 1)


def count_unattributed(index: ScipIndex, truth: Truth, funcs: Functions, source: SourceFiles, rules: LanguageRules) -> int:
    """Calls build_truth saw in call position but could attribute to no definition (module-level code): function
    references followed by ``(`` beyond its call sites."""
    symbols = funcs.by_symbol.keys() | funcs.nested.keys()
    refs = (key for doc in index.documents for key in _call_position_refs(doc, symbols, source, rules.call_after))
    attributed = Counter((p, ln, callee) for p, ln, _caller, callee in truth.call_sites)
    return sum((Counter(refs) - attributed).values())


def count_class_calls(index: ScipIndex, places: dict, source: SourceFiles, rules: LanguageRules) -> int:
    """Call-position references to first-party classes: Python's ``Foo(...)``, and TypeScript's ``new Foo(...)`` of a
    class that declares no constructor. The index resolves them to the class, no function, so they have no rows: a
    construction counts as a call of ``__init__`` / ``constructor`` only where the index says so (scip-typescript
    names a declared constructor at ``new Foo(``, scip-java the ``<init>`` it calls; scip-python never)."""
    if not rules.count_class_calls:
        return 0
    classes = {s for s in places if descriptor_class(s) == "type"}
    return sum(1 for doc in index.documents for _ in _call_position_refs(doc, classes, source, rules.call_after))


def _call_position_refs(
    doc: Document, symbols: Set[str], source: SourceFiles, call_after: re.Pattern[str]
) -> Iterator[tuple[str, int, str]]:
    """(path, 0-based line, symbol) of each reference to ``symbols`` that is followed by a call's ``(``."""
    refs = [o for o in doc.occurrences if not o.is_definition and o.symbol in symbols]
    if not refs or not source.has(doc.path):  # build_truth counts missing documents
        return
    text = source.text(doc.path)
    starts = _line_starts(text)
    for o in refs:
        end = starts[o.end_line] + o.end_col if o.end_line < len(starts) else len(text)
        if call_after.match(text[end : end + 200]):
            yield doc.path, o.line, o.symbol


def build(index: ScipIndex, repo: Path, language: str) -> Graph:
    """The call graph of a SCIP index over the checkout it was made from."""
    rules, source = RULES[language], SourceFiles(repo)
    py_notes, aliases = prepare_python(index, source) if rules.enclosing_from_ast else (Counter(), {})
    prepared = prepare_typescript(index, rules)
    truth = build_truth(index, repo, rules.truth_profile)
    sites = unalias_redefinitions(index, truth.call_sites, aliases)
    places = definition_places(index)
    funcs = functions(places, rules, source)
    calls, dropped = [], Counter()
    for site in sites:
        if descriptor_class(site[3]) != "method":
            continue  # a macro invocation is no function call
        row = call_row(site, funcs, rules, source)
        if isinstance(row, str):
            dropped[row] += 1
        else:
            calls.append(row)
    dropped["outside_any_definition"] += count_unattributed(index, truth, funcs, source, rules)
    notes = (
        Counter(truth.notes)
        + py_notes
        + prepared
        + Counter(
            {
                "function_symbol_defined_more_than_once": funcs.defined_twice,
                "implicit_constructors_not_defs": len(funcs.implicit),
                "class_construction_not_a_call": count_class_calls(index, places, source, rules),
            }
        )
    )
    return Graph(
        language,
        funcs.defs,
        calls,
        +dropped,
        notes,
        {"nested_fns_folded": len(funcs.nested), "documents": len(index.documents)},
        oracle=f"{rules.indexer} ({index.tool} {index.version}); calls by eval/scip_oracle.build_truth",
    )


def convert(args: argparse.Namespace) -> Graph:
    """The graph for the CLI's ``--index`` and ``--repo``."""
    index = load_index(args.index)
    return build(index, args.repo, args.language or detect_language(index))


def main(argv: list[str] | None = None) -> int:
    """CLI: write the normalized JSON; exit code 2 with one stderr line on failure."""
    ap = provenance_parser(__doc__)
    ap.add_argument(
        "--index",
        required=True,
        type=Path,
        help="SCIP index (rust-analyzer scip, scip-python, scip-java or scip-typescript)",
    )
    ap.add_argument("--repo", required=True, type=Path, help="the checkout the index was made from")
    ap.add_argument("--language", choices=sorted(RULES), help="default: from the index's tool name")
    return run_cli(ap, convert, argv)


if __name__ == "__main__":
    raise SystemExit(main())
