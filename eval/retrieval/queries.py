"""Deterministic query sets for the retrieval eval.

Every set is generated from a built index (``.code-intel/graph.pickle``) plus the repo's source files, with a fixed
seed, so no labelling is needed and any public repo can be evaluated:

- ``exact``    -- 100 names of non-test functions/methods/classes; gold = every symbol with that name.
- ``literal``  -- 80 single-line string constants (>= 20 chars, >= 3 words, not docstrings or f-strings) that occur
                  exactly once in the repo; gold = the innermost symbol containing it ("I pasted an error message").
- ``nonsense`` -- 20 fixed identifier-like strings that occur nowhere; gold = no results.
- ``scoped``   -- the first 30 exact-name queries with tests excluded; gold = the non-test matches.
- ``concept``  -- optional hand-written JSON (``[{"q": ..., "gold": [ids]}]``), e.g. ``concept_self.json``.
"""

from __future__ import annotations

import ast
import json
import random
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.graph import KnowledgeGraph
from code_intel.models import Node

SYMBOL_KINDS = frozenset({"Function", "Method", "Class"})

NONSENSE = [
    "zzqx_marker_no_such_string",
    "qqvv_unlikely_identifier",
    "frobnicate_the_wibble_flux",
    "XyzzyPlughHandlerFactory",
    "glorp_snark_9000",
    "never_defined_anywhere_xq",
    "BlarghValidatorMixinZq",
    "quuxify_all_the_zorbs",
    "mxyzptlk_dispatch_table",
    "wobble_cache_invalidator_zz",
    "ZzTopRenderPipelineQ",
    "plonk_nibble_resolver",
    "snorkel_vector_qz_merge",
    "flibbertigibbet_loader",
    "kwyjibo_session_reaper",
    "QwertyAsdfZxcvBuilder",
    "transmogrify_bleep_bloop",
    "hoozit_whatsit_registry_q",
    "grault_garply_waldo_fred",
    "vorpal_snicker_snack_zz",
]


@dataclass
class QuerySet:
    name: str
    queries: list[str] = field(default_factory=list)
    gold: list[set[str]] = field(default_factory=list)
    include_tests: bool = True


def load_graph(index_dir: Path) -> KnowledgeGraph:
    from code_intel.graph_diff import load_graph as load_pickle

    return load_pickle(index_dir)  # a state directory reads its published revision


def is_test_node(node: Node) -> bool:
    if node.is_test:
        return True
    fp = node.file_path
    name = Path(fp).name
    return fp.startswith(("tests/", "test/")) or "/tests/" in fp or "/test/" in fp or name.startswith("test_")


def _symbol_key(node: Node) -> str:
    """``Class.method`` for methods, the bare name otherwise (the middle part of the composite id)."""
    parts = node.id.rsplit(":", 2)
    return parts[1] if len(parts) == 3 else node.name


class _Corpus:
    def __init__(self, repo_root: Path, nodes: list[Node]):
        self.repo_root = repo_root
        self.symbols_by_file: dict[str, list[Node]] = defaultdict(list)
        for n in nodes:
            if n.kind.value in SYMBOL_KINDS and n.start_line is not None and n.end_line is not None:
                self.symbols_by_file[n.file_path].append(n)
        self.py_files = sorted({n.file_path for n in nodes if n.kind.value == "File" and n.file_path.endswith(".py")})
        self._text: dict[str, str] = {}

    def text(self, fp: str) -> str:
        if fp not in self._text:
            try:
                self._text[fp] = (self.repo_root / fp).read_text(errors="replace")
            except OSError:
                self._text[fp] = ""
        return self._text[fp]

    def innermost(self, fp: str, line: int) -> str | None:
        best: Node | None = None
        for n in self.symbols_by_file.get(fp, ()):
            assert n.start_line is not None and n.end_line is not None
            if n.start_line <= line <= n.end_line:
                if best is None or (n.end_line - n.start_line) < (best.end_line - best.start_line):  # type: ignore[operator]
                    best = n
        return best.id if best else None


def build_query_sets(index_dir: Path, repo_root: Path, concept_path: Path | None = None, seed: int = 0) -> dict[str, QuerySet]:
    graph = load_graph(index_dir)
    nodes = list(graph.iter_nodes())
    rng = random.Random(seed)
    sets: dict[str, QuerySet] = {}

    # -- exact-name --
    by_name: dict[str, set[str]] = defaultdict(set)
    test_ids: set[str] = set()
    for n in nodes:
        if n.kind.value not in SYMBOL_KINDS:
            continue
        key = _symbol_key(n)
        by_name[key.lower()].add(n.id)
        if "." in key:
            by_name[key.rsplit(".", 1)[-1].lower()].add(n.id)
        if is_test_node(n):
            test_ids.add(n.id)
    names = sorted({n.name for n in nodes if n.kind.value in SYMBOL_KINDS and not is_test_node(n) and len(n.name) >= 4})
    exact = QuerySet("exact")
    for q in rng.sample(names, min(100, len(names))):
        exact.queries.append(q)
        exact.gold.append(set(by_name[q.lower()]))
    sets["exact"] = exact

    # -- scoped (tests excluded) --
    scoped = QuerySet("scoped", include_tests=False)
    for q, g in zip(exact.queries[:30], exact.gold[:30]):
        scoped.queries.append(q)
        scoped.gold.append(g - test_ids)
    sets["scoped"] = scoped

    # -- literal --
    corpus = _Corpus(repo_root, nodes)
    candidates: list[tuple[str, str]] = []
    for fp in corpus.py_files:
        try:
            tree = ast.parse(corpus.text(fp))
        except (SyntaxError, ValueError):
            continue
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            first = fn.body[0] if fn.body else None
            docstring = first.value if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) else None
            in_fstring = {id(c) for j in ast.walk(fn) if isinstance(j, ast.JoinedStr) for c in ast.walk(j)}
            for c in ast.walk(fn):
                if c is docstring or id(c) in in_fstring:
                    continue
                if isinstance(c, ast.Constant) and isinstance(c.value, str):
                    s = c.value.strip()
                    if 20 <= len(s) <= 100 and "\n" not in s and len(s.split()) >= 3:
                        gid = corpus.innermost(fp, c.lineno)
                        if gid:
                            candidates.append((s, gid))
    rng.shuffle(candidates)
    literal = QuerySet("literal")
    seen_gold: set[str] = set()
    all_text = [corpus.text(fp) for fp in corpus.py_files]
    for s, gid in candidates:
        if gid in seen_gold or sum(t.count(s) for t in all_text) != 1:
            continue
        seen_gold.add(gid)
        literal.queries.append(s)
        literal.gold.append({gid})
        if len(literal.queries) >= 80:
            break
    sets["literal"] = literal

    # -- nonsense --
    sets["nonsense"] = QuerySet("nonsense", list(NONSENSE), [set() for _ in NONSENSE])

    # -- concept (optional) --
    if concept_path is not None:
        node_ids = graph.node_ids()
        concept = QuerySet("concept")
        for item in json.loads(Path(concept_path).read_text()):
            gold = {g for g in item["gold"] if g in node_ids}
            missing = set(item["gold"]) - gold
            if missing:
                print(f"WARN concept gold ids missing from this index (skipped): {sorted(missing)}")
            if gold:
                concept.queries.append(item["q"])
                concept.gold.append(gold)
        sets["concept"] = concept

    return sets
