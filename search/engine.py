"""One retrieval path for the ``query`` tool, the HTTP bridge and the augmentation hook.

``SearchEngine.search`` does, in order:

1. **Exact-name pinning.** If the query is a symbol's name (or ``Class.method`` / its id), those definitions come
   first.  Without this, a symbol competes with every caller that mentions it, and loses more often the bigger the
   repo is.
2. **Retrieval.** Each available retriever returns a ranked list ``FUSION_DEPTH`` deep: BM25 over the metadata
   records (name, path, signature, docstring), BM25 over the body records (graph header + metadata + source) and,
   when an embedding provider is configured, semantic search.  When the query reads as text from the code (several
   words, punctuation), the literal retriever adds the symbols whose source contains it verbatim, at weight 2:
   it is a short, precise list, and an exact phrase match is stronger evidence than shared words.
3. **Fusion.** Standard weighted reciprocal rank fusion (``search.hybrid.rrf_fuse``).
Filters (``include_tests``, ``kinds``, ``scope``) are applied *before* ranking: every retriever only sees allowed
documents, so a filter never cuts the list short while other matches exist (filtering after the top-k cut left 18-27
of 30 scoped queries with fewer than 10 results).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

from code_intel.graph import KnowledgeGraph
from search.bm25 import BM25Index, build_bm25_index
from search.build import BODY_INDEX_FILE, load_source_roots
from search.entities import EntityLinker, is_natural_language
from search.hybrid import FUSION_DEPTH, SearchResult, rrf_fuse
from search.literal import LiteralIndex, looks_like_literal
from search.symbols import SymbolIndex, load_symbol_index, normalize_name_query
from search.text_repr import generate_text_representations
from search.tokenizer import tokenize

logger = logging.getLogger(__name__)

SemanticSearch = Callable[[str, int], list[tuple[str, float]]]

_SNIPPET_CHARS = 200

#: RRF weight of the literal list (measured: unweighted, the long BM25 lists still outvote an exact phrase match).
LITERAL_WEIGHT = 2.0
#: RRF weight of the semantic list (tuned on the concept sets with the default local embedder).
SEMANTIC_WEIGHT = 1.0
#: Issue-length queries rank on the body records first. Measured on SWE-bench Lite
#: Django localization (LocAgent Acc@k, n=20, tests excluded): the body list alone reaches file@5 0.75 and func@10 0.45, while the metadata list
#: alone gets 0.50 / 0.20. Metadata records are short, so BM25 length normalisation favours any short record that
#: shares a few of a long query's hundreds of words; fused at weight 1 it pulled the ranking down to 0.55 / 0.30.
LONG_QUERY_WORDS = 20
LONG_META_WEIGHT = 0.0
#: Names a multi-word query mentions are linked to their definitions and fused as one more list, at the weight of
#: every other list (search.entities). Hard pins above the ranking were tried and scored lower at func@10.
ENTITY_MODE = "rrf"
ENTITY_WEIGHT = 1.0
#: Issue-length queries list test code after the code under test, instead of leaving it out: SWE-bench gold never
#: lies in tests, and with tests ranked as usual, test methods filled the top (default search on the harness:
#: file@5 0.70, func@10 0.40; with tests last, 0.75 / 0.50).
LONG_TEST_PENALTY = 0.0
#: Members of a linked class or file are fused as one more list, in body-list order (func@10 0.50 -> 0.60).
EXPAND_MEMBERS = True
#: A pasted traceback's frames are linked exactly (the function of that name in the frame's file), innermost first.
#: Linked by name alone, the outer frames filled the 10 links before the one that failed, and a frame's ``handle``
#: linked a namesake elsewhere or nothing. SWE-bench Lite Django, n=102: func@10 55 -> 58 (3 tasks won, none lost),
#: file@5 74 -> 75.
LINK_TRACEBACK = True
KEY_TERMS = 0
KEY_TERMS_WEIGHT = 1.0

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_COMPOUND = re.compile(r"[_.0-9]|[a-z][A-Z]")
_WORDS = re.compile(r"\W+")
#: Shortest identifier the zero-result rule applies to (short names are too often a fragment of something real).
_MIN_UNKNOWN_IDENTIFIER = 6


def looks_like_identifier(query: str) -> bool:
    """One compound identifier -- snake_case, camelCase, dotted or with digits -- of at least 6 characters."""
    q = normalize_name_query(query)
    return len(q) >= _MIN_UNKNOWN_IDENTIFIER and bool(_IDENTIFIER.match(q)) and bool(_COMPOUND.search(q))


@dataclass
class SearchEngine:
    meta: BM25Index
    text_reprs: dict[str, str] = field(default_factory=dict)
    symbols: SymbolIndex | None = None
    semantic: SemanticSearch | None = None
    #: RRF weight of the semantic list; the embedding model's own (search.local_embed.MODELS) when it has one
    semantic_weight: float = SEMANTIC_WEIGHT
    body: BM25Index | None = None
    literal: LiteralIndex | None = None
    #: A query of at least this many words is issue-length: pasted issues, tracebacks, long questions.
    long_query_words: int = LONG_QUERY_WORDS
    #: RRF weight of the metadata list for issue-length queries (1.0 for shorter ones).
    long_meta_weight: float = LONG_META_WEIGHT
    #: Link the names a multi-word query mentions to their definitions (search.entities): "off", "pin" or "rrf".
    entity_mode: str = ENTITY_MODE
    entity_weight: float = ENTITY_WEIGHT
    #: For issue-length queries that include tests, a test symbol's fused score is multiplied by this.
    long_test_penalty: float = LONG_TEST_PENALTY
    #: Also fuse the members of linked classes and files (in body-list order): the issue names the class, and the
    #: fix is in one of its methods.
    expand_members: bool = EXPAND_MEMBERS
    #: Optional graph hook: id -> ids one CALLS / EXTENDS / IMPLEMENTS hop away. When set, neighbours of linked
    #: definitions are fused as one more list, in body-list order.
    neighbours: Callable[[str], Iterable[str]] | None = None
    link_traceback: bool = LINK_TRACEBACK
    #: Issue-length queries: the body index ranked on only the query's ``key_terms`` rarest terms (those in the fewest
    #: documents), as one more list. In a long issue an error code or a rare identifier is one term among hundreds.
    key_terms: int = KEY_TERMS
    key_terms_weight: float = KEY_TERMS_WEIGHT
    _filters: dict[tuple, tuple[set[str], np.ndarray | None, np.ndarray | None]] = field(default_factory=dict, repr=False)
    _linker: EntityLinker | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        # Explaining a compound name used to allocate a full map per index
        # on the first search. Build one at load and release duplicate IDs.
        self.meta.prepare_lookup(self.body)

    @property
    def notice(self) -> str:
        """A one-line note for search output when the index should be rebuilt; empty otherwise."""
        if self.meta.needs_rebuild or (self.body is not None and self.body.needs_rebuild):
            return "> Note: the search index was built by an older version. Run `code-intel build` for better matches.\n\n"
        return ""

    @property
    def can_filter(self) -> bool:
        """True when filters are applied before ranking (needs the symbol index)."""
        return self.symbols is not None

    def _allowed(
        self, include_tests: bool, kinds: Iterable[str] | None, scope: str | None
    ) -> tuple[set[str], np.ndarray | None, np.ndarray | None] | None:
        kind_set = {k.lower() for k in kinds} if kinds else set()
        if include_tests and not kind_set and scope is None:
            return None
        if self.symbols is None:
            raise ValueError("filters need the symbol index (symbols.json): rebuild the index")
        key = (include_tests, tuple(sorted(kind_set)), scope)
        if key not in self._filters:
            allowed = {
                e.id
                for e in self.symbols.entries.values()
                if (include_tests or not e.is_test) and (not kind_set or e.kind.lower() in kind_set) and (scope is None or e.repo == scope)
            }
            if len(self._filters) >= 16:
                self._filters.pop(next(iter(self._filters)))
            self._filters[key] = (
                allowed,
                self.meta.mask(allowed),
                self.body.mask(allowed) if self.body is not None else None,
            )
        return self._filters[key]

    def search(
        self,
        query: str,
        top_k: int = 10,
        mode: str = "bm25",
        include_tests: bool = True,
        kinds: Iterable[str] | None = None,
        scope: str | None = None,
    ) -> list[SearchResult]:
        """Search with ``mode`` = ``"bm25"`` (lexical), ``"hybrid"`` (lexical + semantic) or ``"semantic"``.

        ``include_tests=False`` drops test code, ``kinds`` keeps only those node kinds (e.g. ``["Class"]``), and
        ``scope`` keeps only nodes whose repo is ``scope`` -- all before ranking.
        """
        self._check_mode(mode)
        if mode != "semantic" and self.is_unknown_identifier(query):
            return []
        depth = max(top_k, FUSION_DEPTH)
        flt = self._allowed(include_tests, kinds, scope)
        allowed, meta_mask, body_mask = flt if flt is not None else (None, None, None)
        long_query = len(query.split()) >= self.long_query_words
        lists = _RankedLists()
        literal_hits: list[str] = []
        if mode in ("bm25", "hybrid"):
            literal_hits = self._lexical_lists(query, depth, long_query, allowed, meta_mask, body_mask, lists)
        # When the semantic list is left out of hybrid:
        # - Text that occurs verbatim in the code (a pasted error message or log line) is answered by the literal
        #   list; semantic neighbours only outvote it. Measured on click with granite: fusing them anyway took literal
        #   hit@1 from 1.00 to 0.725.
        # - A name that no lexical list matches gets no semantic guesses. Nearest neighbours always exist, so they
        #   would undo the "no results" answer for an unknown name (code-intel nonsense set: zero results 4/20 -> 0/20
        #   with them, 4/20 kept without).
        name_unmatched = looks_like_identifier(query) and not any(lists.lists)
        if mode == "semantic" or (mode == "hybrid" and not literal_hits and not name_unmatched):
            lists.add("semantic", self._semantic_list(query, depth, allowed), self.semantic_weight)

        pinned = self.symbols.exact(query) if (self.symbols is not None and mode != "semantic") else []
        if allowed is not None:
            pinned = [d for d in pinned if d in allowed]
        linked: list[str] = []
        # Verbatim code is answered by the literal list, as for the semantic list: linking the names in a pasted line
        # and expanding them took one rich literal query off hit@1 (0.988 -> 0.975).
        if (
            self.entity_mode != "off"
            and self.symbols is not None
            and mode != "semantic"
            and is_natural_language(query)
            and not literal_hits
        ):
            linked, pinned = self._entity_lists(query, allowed, pinned, lists)
        fused = lists.fuse()
        if long_query and include_tests and self.long_test_penalty != 1.0 and self.symbols is not None:
            fused = self._demote_tests(fused, self.long_test_penalty)
        results = self._results(fused, lists.names, pinned, linked, top_k)
        if mode != "semantic":
            results = self._with_matched_terms(query, results)
        return results

    def _check_mode(self, mode: str) -> None:
        if mode not in ("bm25", "hybrid", "semantic"):
            raise ValueError(f"Unknown search mode: {mode!r}. Must be 'hybrid', 'bm25', or 'semantic'.")
        if mode in ("hybrid", "semantic") and self.semantic is None:
            raise ValueError(f"mode={mode!r} needs an embedding provider")

    def _semantic_list(self, query: str, depth: int, allowed: set[str] | None) -> list[str]:
        """The embedding index's nearest ``depth`` allowed ids. It has no mask, so it over-fetches, then filters."""
        assert self.semantic is not None
        hits = [d for d, _ in self.semantic(query, depth if allowed is None else depth * 5)]
        return [d for d in hits if allowed is None or d in allowed][:depth]

    def _results(
        self,
        fused: list[tuple[str, float, list[int | None]]],
        names: list[str],
        pinned: list[str],
        linked: list[str],
        top_k: int,
    ) -> list[SearchResult]:
        """The first ``top_k`` results: pinned ids first, then the fused order, each with the lists that found it."""
        by_id = {doc_id: (score, ranks) for doc_id, score, ranks in fused}
        pinned_set = set(pinned)
        ordered: list[str] = list(dict.fromkeys(pinned)) + [d for d, _, _ in fused if d not in pinned_set]
        results: list[SearchResult] = []
        for doc_id in ordered[:top_k]:
            score, ranks = by_id.get(doc_id, (0.0, [None] * len(names)))
            pin = ("entity" if doc_id in linked else "exact",) if doc_id in pinned_set else ()
            results.append(self._result(doc_id, score, dict(zip(names, ranks)), pin))
        return results

    def _result(self, doc_id: str, score: float, rank_of: dict[str, int | None], pin: tuple[str, ...]) -> SearchResult:
        """One result: ``pin`` ("exact" / "entity") then the names of the lists that ranked it, as its sources."""
        entry = self.symbols.get(doc_id) if self.symbols is not None else None
        return SearchResult(
            node_id=doc_id,
            score=score,
            bm25_rank=rank_of.get("meta"),
            semantic_rank=rank_of.get("semantic"),
            text_snippet=self.text_reprs.get(doc_id, "")[:_SNIPPET_CHARS],
            sources=(*pin, *(n for n, r in rank_of.items() if r is not None)),
            start_line=entry.start_line if entry is not None else None,
            name=entry.name if entry is not None else None,
            kind=entry.kind if entry is not None else None,
        )

    def _lexical_lists(
        self,
        query: str,
        depth: int,
        long_query: bool,
        allowed: set[str] | None,
        meta_mask: np.ndarray | None,
        body_mask: np.ndarray | None,
        lists: _RankedLists,
    ) -> list[str]:
        """Add the BM25 lists (metadata, bodies) and the literal list to ``lists``; return the literal hits."""
        meta_weight = self.long_meta_weight if long_query and self.body is not None else 1.0
        if meta_weight > 0:
            lists.add("meta", [d for d, _ in self.meta.search(query, top_k=depth, allow=meta_mask)], meta_weight)
        if self.body is not None:
            self._body_lists(query, depth, long_query, body_mask, lists)
        if self.literal is None or not looks_like_literal(query):
            return []
        literal_hits = self.literal.search(query, top_k=depth, allow=allowed)
        lists.add("literal", literal_hits, LITERAL_WEIGHT)
        return literal_hits

    def _body_lists(self, query: str, depth: int, long_query: bool, body_mask: np.ndarray | None, lists: _RankedLists) -> None:
        """Add the body index's ranking of the query and, for an issue-length query, of its key terms."""
        assert self.body is not None
        lists.add("body", [d for d, _ in self.body.search(query, top_k=depth, allow=body_mask)])
        if long_query and self.key_terms:
            lists.add("key_terms", self._key_term_list(query, depth, body_mask), self.key_terms_weight)

    def _key_term_list(self, query: str, depth: int, body_mask: np.ndarray | None) -> list[str]:
        """The body index ranked on the query's ``key_terms`` rarest indexed terms (ties: first mention)."""
        assert self.body is not None
        frequency = {t: self.body.document_frequency(t) for t in dict.fromkeys(tokenize(query))}
        rare = sorted((t for t, n in frequency.items() if n > 0), key=lambda t: frequency[t])[: self.key_terms]
        return [d for d, _ in self.body.search_tokens(rare, top_k=depth, allow=body_mask)]

    def _entity_lists(self, query: str, allowed: set[str] | None, pinned: list[str], lists: _RankedLists) -> tuple[list[str], list[str]]:
        """Link the names an issue-like query mentions and add the lists they lead to; return (linked, pinned)."""
        linker = self._entity_linker()
        linked = [d for d in linker.link(query, allowed, traceback=self.link_traceback) if d not in pinned]
        if self.entity_mode == "rrf" and linked:
            lists.add("entity", linked, self.entity_weight)
        elif self.entity_mode == "pin":
            pinned = pinned + linked
        body = lists.get("body")
        if not linked or body is None:
            return linked, pinned
        for name, ids in (("members", self._member_list(linked, body)), ("neighbours", self._near(linked, body))):
            if ids:
                lists.add(name, ids)
        return linked, pinned

    def _member_list(self, linked: list[str], body: list[str]) -> list[str]:
        """The methods of linked classes and the definitions of linked files, as the body list ranks them."""
        return self._members_in(linked, body) if self.expand_members else []

    def _near(self, linked: list[str], body: list[str]) -> list[str]:
        """The callers and callees of the linked definitions, as the body list ranks them."""
        if self.neighbours is None:
            return []
        near = {n for i in linked for n in self.neighbours(i)} - set(linked)
        return [d for d in body if d in near]

    def _members_in(self, linked: list[str], ranked: list[str]) -> list[str]:
        """The ids of ``ranked`` that belong to a linked class (its methods) or a linked file, in ``ranked`` order."""
        assert self.symbols is not None
        files: set[str] = set()
        classes: set[str] = set()
        for i in linked:
            e = self.symbols.get(i)
            if e is None:
                continue
            if e.kind == "File":
                files.add(e.file_path)
            elif e.kind == "Class":
                classes.add(f"{e.file_path}:{e.key}.")
        out = []
        for d in ranked:
            e = self.symbols.get(d)
            if e is None or d in linked:
                continue
            if e.file_path in files or any(d.startswith(c) for c in classes):
                out.append(d)
        return out

    def _demote_tests(self, fused: list, factor: float) -> list:
        symbols = self.symbols
        assert symbols is not None

        def adjusted(item):
            e = symbols.get(item[0])
            return item[1] * factor if e is not None and e.is_test else item[1]

        return sorted(fused, key=lambda item: -adjusted(item))

    def _entity_linker(self) -> EntityLinker:
        if self._linker is None:
            assert self.symbols is not None
            self._linker = EntityLinker(self.symbols)
        return self._linker

    def is_unknown_identifier(self, query: str) -> bool:
        """True for a compound identifier that nothing in the index or the source contains.

        Such a query (a misremembered or invented name) used to come back with ten confident results that merely
        share a word with it.  Checked: an exact-name pin, every word of it as a whole token in the metadata or
        body index, and (when available) a verbatim occurrence in the source.
        """
        if not looks_like_identifier(query):
            return False
        q = normalize_name_query(query)
        if self.symbols is not None and self.symbols.exact(q):
            return False
        words = [w.lower() for w in _WORDS.split(q) if w]
        indexes = [i for i in (self.meta, self.body) if i is not None]
        if all(any(i.has_term(w) for i in indexes) for w in words):
            return False
        return not (self.literal is not None and self.literal.search(q, top_k=1))

    def _with_matched_terms(self, query: str, results: list[SearchResult]) -> list[SearchResult]:
        terms = list(dict.fromkeys(tokenize(query)))
        if len(terms) < 2 or not results:
            return results
        ids = [r.node_id for r in results]
        found = self.meta.terms_in(ids, terms)
        if self.body is not None:
            for doc_id, hit in self.body.terms_in(ids, terms).items():
                found[doc_id] |= hit
        return [replace(r, matched_terms=tuple(t for t in terms if t in found[r.node_id])) for r in results]


@dataclass
class _RankedLists:
    """The ranked id lists one query fuses, each with its name (a result's ``sources``) and its RRF weight."""

    names: list[str] = field(default_factory=list)
    lists: list[list[str]] = field(default_factory=list)
    weights: list[float] = field(default_factory=list)

    def add(self, name: str, ids: list[str], weight: float = 1.0) -> None:
        self.names.append(name)
        self.lists.append(ids)
        self.weights.append(weight)

    def get(self, name: str) -> list[str] | None:
        return self.lists[self.names.index(name)] if name in self.names else None

    def fuse(self) -> list[tuple[str, float, list[int | None]]]:
        return rrf_fuse(self.lists, weights=self.weights)


def load_search_engine(index_dir: str | Path, repo_root: str | Path | None = None, semantic: SemanticSearch | None = None) -> SearchEngine:
    """Load every search artifact in ``index_dir`` (a ``.code-intel`` directory) into one engine.

    ``bm25_index.json`` is required.  The symbol index, body index and text representations are optional: an index
    built by an older version still searches, just without the parts it lacks.
    """
    index_dir = Path(index_dir)
    meta = BM25Index.load(index_dir / "bm25_index.json")
    body_path = index_dir / BODY_INDEX_FILE
    body = BM25Index.load(body_path) if body_path.exists() else None
    symbols = load_symbol_index(index_dir)
    roots = load_source_roots(index_dir, repo_root)
    literal = LiteralIndex(symbols, roots) if symbols is not None and roots else None
    text_reprs: dict[str, str] = {}
    repr_path = index_dir / "text_representations.json"
    if repr_path.exists():
        text_reprs = json.loads(repr_path.read_text())
    return SearchEngine(
        meta=meta,
        text_reprs=text_reprs,
        symbols=symbols,
        semantic=semantic,
        body=body,
        literal=literal,
        neighbours=load_engine_neighbours(index_dir, symbols),
    )


def search_of(graph: KnowledgeGraph) -> SearchEngine:
    """A search made in memory from the nodes of a graph beside which no index of its own lies: names and what is said of
    each symbol, without the text of its body."""
    texts = generate_text_representations(graph)
    return SearchEngine(meta=build_bm25_index(texts), text_reprs=texts, symbols=SymbolIndex.from_graph(graph))


def load_engine_neighbours(index_dir: str | Path, symbols: SymbolIndex | None) -> Callable[[str], list[str]] | None:
    """The call-neighbour hook for an index, or None (older index, or no symbol index)."""
    from search.neighbours import NEIGHBOURS_FILE, load_neighbours

    if symbols is None:
        return None
    return load_neighbours(Path(index_dir) / NEIGHBOURS_FILE, list(symbols.entries))
