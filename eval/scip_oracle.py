"""SCIP index -> expected definitions, call edges and import edges: a ground-truth oracle that is not code-intel.

Any SCIP indexer works (rust-analyzer ``scip``, scip-clang, scip-java, scip-dotnet, scip-ruby, scip-python ...). The
index is read with a small built-in protobuf decoder (no dependency). What the oracle derives:

  definitions  every Definition occurrence of a global (non-``local``) symbol, with its descriptor class
               (``method`` ``type`` ``term`` ``macro`` ``namespace`` ...), SCIP kind and display name
  calls        every reference to a method-class symbol that sits in call position in the source text (the token after
               the name is ``(``, a turbofish ``::<..>(`` or, for a macro symbol, ``!``), attributed to the innermost
               enclosing definition. A function passed by value (``map(Foo::new)``) is a reference, not a call.
  imports      every reference inside an import statement (``use`` in Rust, ``#include`` / ``import`` elsewhere) whose
               name is a leaf of the import tree, as (importing file, file that defines the symbol)

Scoring code-intel against it (``python -m eval.scip_oracle --index X.scip --graph DIR --repo ROOT``):

  definitions  a graph symbol matches a SCIP definition when the file is the same, the name is the same and the
               SCIP definition line lies in the node's span
  calls        a CALLS edge (caller node, callee node) matches an expected (caller symbol, callee symbol) pair through
               that mapping; recall over expected pairs between matched symbols, precision over the graph's edges
               between matched symbols (edges touching a symbol the oracle has no definition for are reported apart)
  imports      (file, file) pairs, first-party only

Only first-party symbols count: those with a definition occurrence in a document of the index.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

# -- protobuf wire format ------------------------------------------------------------------------------------------


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if b < 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes):
    """Yield (field number, wire type, value) for one message; value is int (varint) or bytes (length-delimited)."""
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        num, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(buf, i)
            yield num, wt, v
        elif wt == 2:
            ln, i = _varint(buf, i)
            yield num, wt, buf[i : i + ln]
            i += ln
        elif wt == 1:
            yield num, wt, buf[i : i + 8]
            i += 8
        elif wt == 5:
            yield num, wt, buf[i : i + 4]
            i += 4
        else:  # groups are not used by SCIP
            raise ValueError(f"unsupported wire type {wt}")


def _ints(wt: int, v) -> list[int]:
    if wt == 0:
        return [_signed32(v)]
    out, i = [], 0
    while i < len(v):
        x, i = _varint(v, i)
        out.append(_signed32(x))
    return out


def _signed32(x: int) -> int:
    x &= 0xFFFFFFFFFFFFFFFF
    return x - (1 << 64) if x >= 1 << 63 else x


# -- SCIP model ----------------------------------------------------------------------------------------------------

DEFINITION, IMPORT = 0x1, 0x2


@dataclass
class Occurrence:
    line: int  # 0-based
    col: int
    end_line: int
    end_col: int
    symbol: str
    roles: int
    enclosing: tuple[int, int, int, int] | None = None  # enclosing_range, when the indexer emits it

    @property
    def is_definition(self) -> bool:
        return bool(self.roles & DEFINITION)


@dataclass
class SymbolInfo:
    symbol: str
    kind: int = 0
    display_name: str = ""
    enclosing_symbol: str = ""
    relationships: list[tuple[str, int]] = field(default_factory=list)  # (symbol, flags bit0 ref, 1 impl, 2 typedef, 3 def)


@dataclass
class Document:
    path: str
    language: str = ""
    occurrences: list[Occurrence] = field(default_factory=list)
    symbols: list[SymbolInfo] = field(default_factory=list)


@dataclass
class ScipIndex:
    tool: str = ""
    version: str = ""
    project_root: str = ""
    documents: list[Document] = field(default_factory=list)
    external_symbols: list[SymbolInfo] = field(default_factory=list)


def _range(vals: list[int]) -> tuple[int, int, int, int]:
    if len(vals) == 3:
        return vals[0], vals[1], vals[0], vals[2]
    if len(vals) == 4:
        return vals[0], vals[1], vals[2], vals[3]
    raise ValueError(f"bad SCIP range {vals}")


def _typed_range(buf: bytes, multi_line: bool) -> list[int]:
    """A typed range submessage (newer indexers, e.g. scip-java 0.14): single-line {1 line, 2 start col, 3 end col},
    multi-line {1 start line, 2 start col, 3 end line, 4 end col}; proto3 omits zero subfields."""
    vals = [0, 0, 0, 0] if multi_line else [0, 0, 0]
    for num, wt, v in _fields(buf):
        if wt == 0 and 1 <= num <= len(vals):
            vals[num - 1] = v
    return vals


def _occurrence(buf: bytes) -> Occurrence:
    rng: list[int] = []
    enc: list[int] = []
    typed_rng: list[int] = []
    typed_enc: list[int] = []
    symbol, roles = "", 0
    for num, wt, v in _fields(buf):
        if num == 1:
            rng.extend(_ints(wt, v))
        elif num == 2:
            symbol = v.decode("utf-8", "replace")
        elif num == 3:
            roles = v
        elif num == 7:
            enc.extend(_ints(wt, v))
        elif num in (8, 9) and wt == 2:
            typed_rng = _typed_range(v, num == 9)
        elif num in (10, 11) and wt == 2:
            typed_enc = _typed_range(v, num == 11)
    sl, sc, el, ec = _range(rng or typed_rng)
    enc = enc or typed_enc
    return Occurrence(sl, sc, el, ec, symbol, roles, _range(enc) if enc else None)


def _symbol_info(buf: bytes) -> SymbolInfo:
    info = SymbolInfo("")
    for num, _wt, v in _fields(buf):
        if num == 1:
            info.symbol = v.decode("utf-8", "replace")
        elif num == 5:
            info.kind = v
        elif num == 6:
            info.display_name = v.decode("utf-8", "replace")
        elif num == 8:
            info.enclosing_symbol = v.decode("utf-8", "replace")
        elif num == 4:
            sym, flags = "", 0
            for rn, _rwt, rv in _fields(v):
                if rn == 1:
                    sym = rv.decode("utf-8", "replace")
                elif 2 <= rn <= 5 and rv:
                    flags |= 1 << (rn - 2)
            info.relationships.append((sym, flags))
    return info


def _document(buf: bytes) -> Document:
    doc = Document("")
    for num, _wt, v in _fields(buf):
        if num == 1:
            doc.path = v.decode("utf-8", "replace")
        elif num == 4:
            doc.language = v.decode("utf-8", "replace")
        elif num == 2:
            doc.occurrences.append(_occurrence(v))
        elif num == 3:
            doc.symbols.append(_symbol_info(v))
    return doc


def load_index(path: str | Path) -> ScipIndex:
    data = Path(path).read_bytes()
    index = ScipIndex()
    for num, _wt, v in _fields(data):
        if num == 1:
            for mn, _mwt, mv in _fields(v):
                if mn == 2:
                    for tn, _twt, tv in _fields(mv):
                        if tn == 1:
                            index.tool = tv.decode()
                        elif tn == 2:
                            index.version = tv.decode()
                elif mn == 3:
                    index.project_root = mv.decode()
        elif num == 2:
            index.documents.append(_document(v))
        elif num == 3:
            index.external_symbols.append(_symbol_info(v))
    return index


# -- symbol grammar ------------------------------------------------------------------------------------------------


def is_local(symbol: str) -> bool:
    return symbol.startswith("local ")


def descriptor_class(symbol: str) -> str:
    """The SCIP descriptor suffix class of a global symbol's last descriptor.

    ``().`` method · ``#`` type · ``.`` term · ``!`` macro · ``/`` namespace · ``[..]`` type-parameter ·
    ``(..)`` parameter · ``:`` meta. Backtick-escaped names are handled.
    """
    s = re.sub(r"`(?:[^`]|``)*`", "x", symbol)
    if s.endswith(")."):
        return "method"
    if s.endswith("#"):
        return "type"
    if s.endswith("!"):
        return "macro"
    if s.endswith("/"):
        return "namespace"
    if s.endswith("]"):
        return "type_parameter"
    if s.endswith(")"):
        return "parameter"
    if s.endswith(":"):
        return "meta"
    if s.endswith("."):
        return "term"
    return "unknown"


def descriptor_name(symbol: str) -> str:
    """The bare name of a global symbol's last descriptor (``Foo#bar().`` -> ``bar``)."""
    s = symbol.rstrip("./#!:")
    if s.endswith(")"):  # method disambiguator "(+1)" or a parameter "(x)"
        depth, i = 0, len(s) - 1
        while i >= 0:
            depth += {")": 1, "(": -1}.get(s[i], 0)
            if depth == 0:
                break
            i -= 1
        s = s[:i]
    s = s.rstrip("./#!:")
    m = re.search(r"`((?:[^`]|``)*)`$", s)
    if m:
        return m.group(1).replace("``", "`")
    m = re.search(r"([A-Za-z0-9_$+\-]+)$", s)
    return m.group(1) if m else s


# -- expected edges ------------------------------------------------------------------------------------------------

_CALL_AFTER = re.compile(r"\s*(?:::\s*<[^;{}()]*>\s*)?\(")
_MACRO_AFTER = re.compile(r"\s*!")


@dataclass
class Definition:
    symbol: str
    path: str
    line: int  # 0-based
    cls: str
    kind: int
    name: str
    enclosing: tuple[int, int, int, int] | None


@dataclass
class Truth:
    definitions: dict[str, Definition]
    calls: set[tuple[str, str]]
    call_sites: list[tuple[str, int, str, str]]  # (path, line, caller symbol, callee symbol)
    imports: set[tuple[str, str]]
    notes: Counter
    # (implementor, trait-side symbol): a type to its trait, an impl method to the trait's declaration of it
    implementations: set[tuple[str, str]] = field(default_factory=set)


_SCIP_TRAIT = 53  # SymbolInformation.Kind.Trait (a struct is 49)
_IMPL = re.compile(r"impl#\[(?P<self>`[^`]*`|[^\]]*)\]\[(?P<trait>`[^`]*`|[^\]]*)\](?P<rest>.*)$")


def _bare(name: str) -> str:
    """`From<std::io::Error>` -> From; `&'a mut P` -> P; `grep::Sink` -> Sink."""
    name = re.sub(r"^&(?:'\w+\s+)?(?:mut\s+)?", "", name.strip("`").strip())
    return re.sub(r"<.*", "", name).rsplit("::", 1)[-1].strip()


def _rust_implementations(defs: dict[str, Definition], notes: Counter) -> set[tuple[str, str]]:
    """Implementation pairs read from rust-analyzer's impl symbols, which name both sides:
    ``…/impl#[StandardSink][Sink]matched().`` is ``<StandardSink as Sink>::matched``. rust-analyzer's SCIP carries no
    ``relationships``, so the trait's declaration is the one workspace definition ``…/Sink#matched().`` (the type,
    ``…/StandardSink#``). A name with several workspace definitions is ambiguous and left out; std and dependency
    traits have no definition, so they expect no edge."""
    by_tail: dict[str, list[str]] = defaultdict(list)
    for sym in defs:
        if "impl#" in sym:
            continue
        tail = sym.rsplit("/", 1)[-1].rsplit(" ", 1)[-1]
        by_tail[tail].append(sym)

    def is_trait(sym: str) -> bool:
        return defs[sym].kind == _SCIP_TRAIT

    def one(tail: str, module: str, pkg: str, keep=None) -> str | None:
        """The definition ending in ``tail``: in the impl's own module first, then its package, then anywhere."""
        cands = [c for c in by_tail.get(tail, []) if keep is None or keep(c)]
        for pick in ([c for c in cands if c.startswith(module)], [c for c in cands if c.startswith(pkg)], cands):
            if len(pick) == 1:
                return pick[0]
            if len(pick) > 1:
                notes["implementation_target_ambiguous"] += 1
                return None
        return None

    def trait_method(sym: str) -> bool:  # `…/Sink#matched().` whose owner `…/Sink#` is a trait, not a struct
        owner = sym[: sym.rindex("#") + 1]
        return owner in defs and is_trait(owner)

    out: set[tuple[str, str]] = set()
    seen_types: set[tuple[str, str, str]] = set()
    for sym in defs:
        m = _IMPL.search(sym)
        if m is None:
            continue
        module = sym[: sym.find(m.group(0))]
        pkg = module.rsplit(" ", 1)[0]
        trait, rest = _bare(m.group("trait")), m.group("rest")
        if not trait:
            continue
        method = re.fullmatch(r"(\w+)\(\)\.", rest)
        if method:
            decl = one(f"{trait}#{method.group(1)}().", module, pkg, trait_method)
            if decl is not None:
                out.add((sym, decl))
        key = (module, _bare(m.group("self")), trait)
        if key not in seen_types:  # once per impl block, whatever it contains (methods, types, nothing)
            seen_types.add(key)
            ty, tr = one(f"{key[1]}#", module, pkg, lambda c: not is_trait(c)), one(f"{trait}#", module, pkg, is_trait)
            if ty is not None and tr is not None:
                out.add((ty, tr))
    return out


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for m in re.finditer("\n", text):
        starts.append(m.end())
    return starts


def _import_spans(text: str, language: str) -> list[tuple[int, int]]:
    """Offset spans of import statements, found by text scanning (not by code-intel's parser)."""
    spans = []
    profile = PROFILES.get(language)
    if profile is not None and profile.import_line is not None:
        return [(m.start(), m.end()) for m in profile.import_line.finditer(text)]
    if language in ("rust", ""):
        # the span starts at `use` / `extern crate` (a `pub(crate)` before it is not part of the path)
        for m in re.finditer(r"(?m)^[ \t]*(?:pub(?:\s*\([^)]*\))?\s+)?(use\s|extern\s+crate\s)", text):
            depth, i = 0, m.end()
            while i < len(text):
                ch = text[i]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                elif ch == ";" and depth <= 0:
                    break
                i += 1
            spans.append((m.start(1), i))
    return spans


def build_truth(index: ScipIndex, repo: Path, language: str = "rust") -> Truth:
    notes: Counter = Counter()
    infos: dict[str, SymbolInfo] = {}
    for doc in index.documents:
        for si in doc.symbols:
            infos[si.symbol] = si
    defs: dict[str, Definition] = {}
    for doc in index.documents:
        for occ in doc.occurrences:
            if occ.is_definition and occ.symbol and not is_local(occ.symbol) and occ.symbol not in defs:
                si = infos.get(occ.symbol)
                defs[occ.symbol] = Definition(occ.symbol, doc.path, occ.line, descriptor_class(occ.symbol),
                                              si.kind if si else 0, (si.display_name if si and si.display_name else
                                                                     descriptor_name(occ.symbol)), occ.enclosing)
    profile = PROFILES.get(language)
    sep = profile.path_separator if profile is not None else "::"
    call_after = profile.call_after if profile is not None and profile.call_after is not None else _CALL_AFTER
    if profile is not None and profile.rename is not None:
        for d in defs.values():
            d.name = profile.rename(d, defs)
    callables = {"method", "macro"}
    calls: set[tuple[str, str]] = set()
    sites: list[tuple[str, int, str, str]] = []
    imports: set[tuple[str, str]] = set()
    for doc in index.documents:
        try:
            text = (repo / doc.path).read_text(errors="replace")
        except OSError:
            notes["document_missing"] += 1
            continue
        starts = _line_starts(text)
        spans = _import_spans(text, language)

        def offset(line: int, col: int, starts=starts, text=text) -> int:
            return starts[line] + col if line < len(starts) else len(text)

        # enclosing definitions of this document, innermost first by span size
        encl = [(d.enclosing, d.symbol) for d in defs.values() if d.path == doc.path and d.enclosing is not None
                and d.cls in ("method", "term", "type", "macro")]
        encl.sort(key=lambda e: (e[0][2] - e[0][0], e[0][3] - e[0][1]))

        def enclosing_symbol(line: int, col: int, encl=encl) -> str | None:
            for (sl, sc, el, ec), sym in encl:
                if (sl, sc) <= (line, col) <= (el, ec) and defs[sym].cls == "method":
                    return sym
            for (sl, sc, el, ec), sym in encl:
                if (sl, sc) <= (line, col) <= (el, ec):
                    return sym
            return None

        for occ in doc.occurrences:
            if occ.is_definition or not occ.symbol or is_local(occ.symbol) or occ.symbol not in defs:
                continue
            start, end = offset(occ.line, occ.col), offset(occ.end_line, occ.end_col)
            if any(a <= start < b for a, b in spans):
                tail = text[end : end + 3].lstrip()
                if not tail.startswith(sep):
                    target = defs[occ.symbol].path
                    if target != doc.path:
                        imports.add((doc.path, target))
                continue
            target_def = defs[occ.symbol]
            if target_def.cls not in callables:
                continue
            after = text[end : end + 200]
            in_call = bool(_MACRO_AFTER.match(after)) if target_def.cls == "macro" else bool(call_after.match(after))
            if not in_call:
                notes["fn_reference_not_call"] += 1
                continue
            caller = enclosing_symbol(occ.line, occ.col)
            if caller is None:
                notes["call_without_enclosing_definition"] += 1
                continue
            calls.add((caller, occ.symbol))
            sites.append((doc.path, occ.line, caller, occ.symbol))
    if not any(d.enclosing for d in defs.values()):
        notes["indexer_emits_no_enclosing_range"] += 1
    return Truth(defs, calls, sites, imports, notes, _rust_implementations(defs, notes))


# -- language profiles --------------------------------------------------------------------------------------------


@dataclass
class LanguageProfile:
    """How one language's SCIP index is read and scored. Adapters (``eval/oracle/<lang>_scip.py``) register their own
    with :func:`register_profile` and then call :func:`main`."""

    extensions: tuple[str, ...]
    def_filter: Callable[[Definition], bool] | None = None  # which SCIP definitions count as symbols
    rename: Callable[[Definition, dict[str, Definition]], str] | None = None  # name a graph node carries (`<init>`)
    import_line: re.Pattern | None = None  # one match per import statement; None: the built-in Rust `use` scanner
    path_separator: str = "::"  # a name followed by this inside an import is a path segment, not a leaf
    # what follows a function reference in call position; None: Rust's `f(`, `f::<T>(`. Java needs `new Foo<>(..)`.
    call_after: re.Pattern | None = None


PROFILES: dict[str, LanguageProfile] = {}


def register_profile(language: str, profile: LanguageProfile) -> None:
    PROFILES[language] = profile


# -- scoring against a code-intel graph ----------------------------------------------------------------------------

SCORED_DEFINITION_CLASSES = frozenset({"method", "type", "macro"})


@dataclass
class Score:
    hits: int
    expected: int
    produced: int

    @property
    def recall(self) -> float:
        return self.hits / self.expected if self.expected else 1.0

    @property
    def precision(self) -> float:
        return self.hits / self.produced if self.produced else 1.0

    def as_dict(self) -> dict:
        return {"recall": round(self.recall, 4), "precision": round(self.precision, 4), "hits": self.hits,
                "expected": self.expected, "produced": self.produced}


def match_definitions(truth: Truth, nodes, *, kinds: frozenset[str] | None = None,
                      def_filter=None) -> tuple[dict[str, str], dict[str, str], list[Definition], list]:
    """Map SCIP symbol -> graph node id and back. Returns (sym->node, node->sym, unmatched defs, unmatched nodes)."""
    by_file_name: dict[tuple[str, str], list] = defaultdict(list)
    for n in nodes:
        by_file_name[(n.file_path, n.name)].append(n)
    sym2node: dict[str, str] = {}
    node2sym: dict[str, str] = {}
    unmatched = []
    for d in truth.definitions.values():
        if def_filter is not None and not def_filter(d):
            continue
        cands = [n for n in by_file_name.get((d.path, d.name), [])
                 if (n.start_line or 0) <= d.line + 1 <= (n.end_line or n.start_line or 0) and n.id not in node2sym]
        if not cands:
            unmatched.append(d)
            continue
        best = min(cands, key=lambda n: ((n.end_line or 0) - (n.start_line or 0), abs((n.start_line or 0) - d.line - 1)))
        sym2node[d.symbol] = best.id
        node2sym[best.id] = d.symbol
    extra = [n for n in nodes if n.id not in node2sym]
    return sym2node, node2sym, unmatched, extra


def score(truth: Truth, graph, *, symbol_kinds, def_filter, language: str) -> dict:
    from code_intel.constants import EdgeType, NodeKind

    nodes = [n for n in graph.iter_nodes() if n.kind in symbol_kinds and (n.metadata or {}).get("language") == language]
    sym2node, node2sym, missed_defs, extra_nodes = match_definitions(truth, nodes, def_filter=def_filter)
    scored_defs = [d for d in truth.definitions.values() if def_filter is None or def_filter(d)]
    defs = Score(len(sym2node), len(scored_defs), len(nodes))
    # the indexer sees one configuration (host target, default features): items behind other cfg gates are not in it
    gated = [n for n in extra_nodes if any(not re.fullmatch(r"cfg\s*\(\s*test\s*\)", c)
                                           for c in (n.metadata or {}).get("cfg", []))]
    defs_active = Score(len(sym2node), len(scored_defs), len(nodes) - len(gated))

    produced = set()
    unknown_endpoint = 0
    for e in graph.iter_edges():
        if e.type != EdgeType.CALLS or (e.source_id not in {n.id for n in nodes} and e.source_id not in node2sym):
            continue
        s, t = node2sym.get(e.source_id), node2sym.get(e.target_id)
        if s is None or t is None:
            unknown_endpoint += 1
            continue
        produced.add((s, t))
    expected = {(s, t) for s, t in truth.calls if s in sym2node and t in sym2node}
    calls = Score(len(produced & expected), len(expected), len(produced))

    got_impl = set()
    for e in graph.iter_edges():
        if e.type == EdgeType.IMPLEMENTS and e.source_id in node2sym and e.target_id in node2sym:
            got_impl.add((node2sym[e.source_id], node2sym[e.target_id]))
    want_impl = {(s, t) for s, t in truth.implementations if s in sym2node and t in sym2node}
    implements = Score(len(got_impl & want_impl), len(want_impl), len(got_impl))

    files = {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
    got_imports = set()
    for e in graph.iter_edges():
        if e.type == EdgeType.IMPORTS:
            src, dst = graph.get_node(e.source_id), graph.get_node(e.target_id)
            if src is not None and dst is not None and dst.kind == NodeKind.FILE and src.file_path != dst.file_path:
                exts = PROFILES[language].extensions if language in PROFILES else _LANG_EXT.get(language, ("",))
                if src.file_path.endswith(exts):
                    got_imports.add((src.file_path, dst.file_path))
    want_imports = {(a, b) for a, b in truth.imports if a in files and b in files}
    imports = Score(len(got_imports & want_imports), len(want_imports), len(got_imports))
    return {
        "definitions": defs.as_dict(),
        "definitions_excluding_cfg_gated_extras": {**defs_active.as_dict(), "cfg_gated_extras": len(gated)},
        "calls": calls.as_dict(),
        "imports": imports.as_dict(),
        "implements": implements.as_dict(),
        "calls_expected_total": len(truth.calls),
        "calls_expected_between_unmatched_symbols": len(truth.calls) - len(expected),
        "calls_produced_with_unmatched_endpoint": unknown_endpoint,
        "missed_definitions": Counter(d.cls for d in missed_defs),
        "extra_nodes": Counter(n.kind.value for n in extra_nodes),
        "notes": dict(truth.notes),
        "_detail": {
            "missed_definitions": [(d.path, d.line + 1, d.name, d.cls) for d in missed_defs],
            "extra_nodes": [n.id for n in extra_nodes],
            "missed_calls": sorted((sym2node[s], sym2node[t]) for s, t in expected - produced),
            "extra_calls": sorted((sym2node[s], sym2node[t]) for s, t in produced - expected),
            "missed_imports": sorted(want_imports - got_imports),
            "extra_imports": sorted(got_imports - want_imports),
            "missed_implements": sorted((sym2node[s], sym2node[t]) for s, t in want_impl - got_impl),
            "extra_implements": sorted((sym2node[s], sym2node[t]) for s, t in got_impl - want_impl),
        },
    }


_LANG_EXT = {"rust": (".rs",), "c": (".c", ".h"), "cpp": (".cc", ".cpp", ".cxx", ".hpp", ".hh", ".h"),
             "java": (".java",), "kotlin": (".kt",)}


def _rust_def_filter(d: Definition) -> bool:
    # functions, methods, macros and types; trait/impl associated types, fields and variants are not symbols here
    if d.cls not in SCORED_DEFINITION_CLASSES:
        return d.cls == "term" and d.kind in (8, 82, 77)  # SCIP Constant / StaticVariable / StaticDataMember
    return not (d.cls == "type" and d.kind in (3, 12, 58))  # AssociatedType, EnumMember (variants), TypeParameter


register_profile("rust", LanguageProfile(extensions=(".rs",), def_filter=_rust_def_filter))
# import statements are single-line in Java/Kotlin (Kotlin has no semicolons)
register_profile("java", LanguageProfile(extensions=(".java",),
                                         import_line=re.compile(r"(?m)^[ \t]*import\s[^;\n]*;?"), path_separator="."))
register_profile("kotlin", LanguageProfile(extensions=(".kt", ".kts"),
                                           import_line=re.compile(r"(?m)^[ \t]*import\s[^;\n]*;?"), path_separator="."))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--index", required=True, help="SCIP index file")
    ap.add_argument("--repo", required=True, help="repository root the index was built from")
    ap.add_argument("--graph", help="code-intel graph directory (the build's --db parent)")
    ap.add_argument("--language", default="rust")
    ap.add_argument("--detail", help="write missed/extra lists as JSON here")
    ap.add_argument("--summary", action="store_true", help="print index statistics only")
    args = ap.parse_args(argv)
    index = load_index(args.index)
    truth = build_truth(index, Path(args.repo), args.language)
    stats = {
        "tool": f"{index.tool} {index.version}",
        "documents": len(index.documents),
        "definitions": Counter(d.cls for d in truth.definitions.values()),
        "definition_kinds": Counter(d.kind for d in truth.definitions.values()),
        "expected_calls": len(truth.calls),
        "expected_imports": len(truth.imports),
        "notes": dict(truth.notes),
    }
    if args.summary or not args.graph:
        print(json.dumps(stats, indent=1, default=str))
        return 0
    from code_intel.constants import NodeKind
    from code_intel.graph_diff import load_graph

    graph = load_graph(Path(args.graph))
    kinds = {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.ENUM, NodeKind.INTERFACE,
             NodeKind.TYPE_ALIAS, NodeKind.CONSTANT}
    profile = PROFILES.get(args.language)
    result = score(truth, graph, symbol_kinds=kinds, def_filter=profile.def_filter if profile else None,
                   language=args.language)
    detail = result.pop("_detail")
    if args.detail:
        Path(args.detail).write_text(json.dumps(detail, indent=1))
    print(json.dumps({"index": stats["tool"], **result}, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
