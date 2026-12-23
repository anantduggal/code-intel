import builtins
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from code_intel.constants import NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from search.bm25 import BM25Index, build_bm25_index
from search.build import write_search_indexes
from search.text_repr import generate_body_representations, generate_text_representations


def test_body_only_delta_uses_live_idf_and_untouched_sources(tmp_path, monkeypatch):
    graph = KnowledgeGraph()
    for name in ("cart", "other"):
        graph.add_node(Node(name, name, NodeKind.FUNCTION, name + ".py", start_line=1, end_line=1))
        (tmp_path / (name + ".py")).write_text("discount = cart")
    roots = {"": tmp_path}
    meta = generate_text_representations(graph)
    write_search_indexes(graph, tmp_path, meta, source_roots=roots)
    (tmp_path / "cart.py").write_text("basket = cart + cart + cart")
    full = build_bm25_index(generate_body_representations(graph, roots))
    opened = []

    def track(file, *args, **kwargs):
        if str(file).endswith(".py"):
            opened.append(Path(file).name)
        return real(file, *args, **kwargs)

    real = open
    for module in (builtins, io):  # what is opened, by whatever helper; pathlib uses io's
        monkeypatch.setattr(module, "open", track)
    delta: Any = SimpleNamespace(full=False, search_dirty=frozenset({"cart"}))
    write_search_indexes(graph, tmp_path, meta, source_roots=roots, delta=delta)
    assert opened == ["cart.py"]
    patched = BM25Index.load(tmp_path / "bm25_body.json")
    for query in ("discount", "cart", "basket"):
        assert patched.search(query) == full.search(query)


def test_a_full_write_over_an_older_database_is_that_of_a_new_file(tmp_path):
    """Kuzu keeps what it dropped in the file. A full build that starts with a copy of the last graph leaves none of it."""
    big, small = KnowledgeGraph(), KnowledgeGraph()
    for graph, count in ((big, 3000), (small, 10)):
        for i in range(count):
            graph.add_node(Node(f"{i}", f"name{i}", NodeKind.FUNCTION, "a.py", docstring=f"{i} " * 40))
    for name, earlier in (("filled_again.db", big), ("new.db", None)):
        with KuzuAdapter(tmp_path / name) as db:
            db.init_db()
            if earlier is not None:
                db.bulk_load(earlier)
        with KuzuAdapter(tmp_path / name) as db:
            db.init_db()
            db.drop_and_recreate()
            db.bulk_load(small)
            assert {row[0] for row in db.query("MATCH (n:CodeNode) RETURN n.id")} == small.node_ids()
    assert (tmp_path / "filled_again.db").stat().st_size == (tmp_path / "new.db").stat().st_size
