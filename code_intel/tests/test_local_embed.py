"""Local embeddings: what gets embedded, the content-addressed cache, and the semantic path at query time.

A fake model stands in for fastembed: it hashes words into a small vector, so texts that share words are close,
and it counts every text it is asked to embed.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path

import numpy as np
import pytest

from code_intel.tests.shop_fixture import build_shop_repo
from search import local_embed
from search.build import write_search_indexes
from search.engine import load_search_engine
from search.local_embed import (
    CACHE_FILE,
    MANIFEST_FILE,
    LocalEmbedder,
    ModelSpec,
    embeddable_ids,
    load_local_embedder,
    load_local_semantic,
)
from search.text_repr import generate_text_representations

DIM = 64


class FakeModel:
    def __init__(self) -> None:
        self.embedded: list[str] = []

    def embed(self, texts, batch_size: int = 32):
        for text in texts:
            self.embedded.append(text)
            v = np.zeros(DIM, dtype=np.float32)
            for word in text.lower().replace("_", " ").split():
                v[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIM] += 1.0
            yield v


def _embedder(name: str = "fake/model", dim: int = DIM) -> LocalEmbedder:
    return LocalEmbedder(ModelSpec(name, dim, max_chars=800, semantic_weight=2.0), FakeModel())


def _index(root: Path, graph, index_dir: Path, embedder: LocalEmbedder) -> None:
    write_search_indexes(graph, index_dir, generate_text_representations(graph), source_roots={"": root},
                         embedder=embedder)


@pytest.fixture()
def shop(tmp_path):
    return build_shop_repo(tmp_path)


def test_body_records_of_non_test_symbols_are_embedded(shop):
    root, index_dir, graph = shop
    embedder = _embedder()
    _index(root, graph, index_dir, embedder)
    manifest = json.loads((index_dir / MANIFEST_FILE).read_text())
    ids = json.loads((index_dir / f"{local_embed.INDEX_NAME}_doc_ids.json").read_text())
    assert manifest["provider"] == "local" and manifest["model"] == "fake/model" and manifest["records"] == len(ids)
    assert ids == embeddable_ids(graph)
    assert "shop/cart.py:apply_discount:Function" in ids
    assert not any("test_checkout" in i for i in ids)  # tests are not embedded
    assert all(t.startswith("file ") for t in embedder._model.embedded)  # contextual records: header first
    assert all(len(t) <= 800 for t in embedder._model.embedded)


def test_an_unchanged_rebuild_embeds_nothing(shop):
    root, index_dir, graph = shop
    _index(root, graph, index_dir, _embedder())
    again = _embedder()
    _index(root, graph, index_dir, again)
    assert again._model.embedded == []


def test_a_one_function_edit_re_embeds_only_what_changed(tmp_path):
    root, index_dir, graph = build_shop_repo(tmp_path)
    first = _embedder()
    _index(root, graph, index_dir, first)
    total = len(first._model.embedded)
    edited = (root / "shop" / "cart.py").read_text().replace("return total * 0.9", "return round(total * 0.9, 2)")
    root, index_dir, graph = build_shop_repo(tmp_path, extra_files={"shop/cart.py": edited})
    second = _embedder()
    _index(root, graph, index_dir, second)
    assert total > 1 and len(second._model.embedded) == 1  # only apply_discount's record changed
    assert "round(total" in second._model.embedded[0]


def test_another_model_or_dimension_embeds_everything_again(shop):
    root, index_dir, graph = shop
    _index(root, graph, index_dir, _embedder())
    other = _embedder(name="fake/other")
    _index(root, graph, index_dir, other)
    assert len(other._model.embedded) == len(embeddable_ids(graph))
    with np.load(index_dir / CACHE_FILE) as data:
        assert str(data["key"]) == other.key


def _zipped(**arrays: object) -> bytes:
    file = io.BytesIO()
    np.savez(file, **{name: np.array(array) for name, array in arrays.items()})
    return file.getvalue()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"PK\x03\x04 and no more",
        b"vectors",
        _zipped(key=_embedder().key),
        _zipped(key=_embedder().key, ids=["a", "b"], hashes=["1"], vectors=np.zeros((1, DIM), np.float32)),
        _zipped(key=_embedder().key, ids=["a"], hashes=["1"], vectors=np.zeros((1, 3), np.float32)),
    ],
    ids=["empty", "a broken zip", "no zip", "a part is missing", "rows are missing", "another width"],
)
def test_a_damaged_cache_is_none(shop, content: bytes) -> None:
    """It only saves work: the build goes on, and leaves a good one."""
    root, index_dir, graph = shop
    first, again, last = _embedder(), _embedder(), _embedder()
    _index(root, graph, index_dir, first)
    (index_dir / CACHE_FILE).write_bytes(content)
    _index(root, graph, index_dir, again)
    assert again._model.embedded == first._model.embedded != []
    _index(root, graph, index_dir, last)
    assert last._model.embedded == []


@pytest.mark.parametrize(
    "spoiled",
    [lambda v: np.full(v.shape, "no number"), lambda v: np.full_like(v, np.nan), lambda v: v[:, :3], lambda v: v[:1], lambda v: v[0]],
    ids=["words", "no numbers", "another width", "rows are missing", "one row of numbers"],
)
def test_a_cache_of_the_same_symbols_that_holds_something_else_is_none(shop, spoiled) -> None:
    root, index_dir, graph = shop
    first, again, last = _embedder(), _embedder(), _embedder()
    _index(root, graph, index_dir, first)
    with np.load(index_dir / CACHE_FILE) as data:
        good = {name: data[name] for name in data.files}
    (index_dir / CACHE_FILE).write_bytes(_zipped(**{**good, "vectors": spoiled(good["vectors"])}))
    _index(root, graph, index_dir, again)
    assert again._model.embedded == first._model.embedded != []
    _index(root, graph, index_dir, last)
    assert last._model.embedded == []
    with np.load(index_dir / CACHE_FILE) as data:
        assert np.array_equal(data["vectors"], good["vectors"])


def test_semantic_search_uses_the_index_model_only(shop):
    root, index_dir, graph = shop
    embedder = _embedder()
    _index(root, graph, index_dir, embedder)
    found = load_local_semantic(index_dir, embedder=embedder)
    assert found is not None
    semantic, spec = found
    assert spec.semantic_weight == 2.0
    assert semantic("apply discount code to the total", 3)[0][0] == "shop/cart.py:apply_discount:Function"
    assert load_local_semantic(index_dir, embedder=_embedder(name="fake/other")) is None  # other model's vectors


@pytest.mark.parametrize("off", ["off", "OFF", "none", ""])
def test_off_is_off_for_a_graph_that_was_built_with_the_model(shop, monkeypatch, off):
    """The graph names the model that a question has to be embedded with; it does not turn the model on again."""
    root, index_dir, graph = shop
    embedder = _embedder()
    _index(root, graph, index_dir, embedder)
    monkeypatch.setattr(local_embed, "load_local_embedder", lambda env: embedder)
    monkeypatch.delenv(local_embed.MODEL_ENV, raising=False)
    assert load_local_semantic(index_dir) is not None
    assert load_local_semantic(index_dir, env={"CODE_INTEL_EMBED_MODEL": "potion"}) is not None  # another model: the graph's own is used
    assert load_local_semantic(index_dir, env={"CODE_INTEL_EMBED_MODEL": off}) is None
    monkeypatch.setenv(local_embed.MODEL_ENV, off)
    assert load_local_semantic(index_dir) is None


def test_hybrid_engine_with_local_semantic(shop):
    root, index_dir, graph = shop
    embedder = _embedder()
    _index(root, graph, index_dir, embedder)
    semantic, spec = load_local_semantic(index_dir, embedder=embedder)
    engine = load_search_engine(index_dir, root, semantic=semantic)
    engine.semantic_weight = spec.semantic_weight
    top = [r.node_id for r in engine.search("apply a discount code", top_k=5, mode="hybrid")]
    assert "shop/cart.py:apply_discount:Function" in top


def test_server_prefers_the_local_index(shop, monkeypatch):
    from code_intel.db import GraphStore
    from code_intel.explorer.app import create_mcp_server

    root, index_dir, graph = shop
    embedder = _embedder()
    _index(root, graph, index_dir, embedder)
    with GraphStore(index_dir / "graph.db") as w:
        w.init_db()
        w.bulk_load(graph)
    monkeypatch.setattr(local_embed, "load_local_embedder", lambda env=None: embedder)
    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    import asyncio

    out = asyncio.run(create_mcp_server(index_dir / "graph.db").call_tool("search", {"query": "apply a discount code"}))
    content = out[0] if isinstance(out, tuple) else out
    assert "apply_discount" in "".join(getattr(c, "text", "") for c in content)


@pytest.mark.parametrize("setting", [None, "off"])
def test_a_question_goes_to_gemini_only_where_the_local_model_is_off(shop, monkeypatch, setting):
    """A graph with both indexes, and Gemini's key set: the local model answers and nothing leaves the machine; ``off``
    leaves the search to the Gemini index, as in a graph that was built with ``off``."""
    import asyncio

    from code_intel.db import GraphStore
    from code_intel.explorer import app
    from search.embeddings import EmbeddingIndex

    root, index_dir, graph = shop
    embedder = _embedder()
    _index(root, graph, index_dir, embedder)
    ids = embeddable_ids(graph)
    EmbeddingIndex(doc_ids=ids, matrix=np.eye(len(ids), DIM, dtype=np.float32)).save(index_dir / "embedding_index")
    with GraphStore(index_dir / "graph.db") as w:
        w.init_db()
        w.bulk_load(graph)
    asked: list[str] = []
    monkeypatch.setattr(app, "_init_genai_client", object)
    monkeypatch.setattr(app, "make_cached_embed_query", lambda client: lambda q: asked.append(q) or np.eye(1, DIM, dtype=np.float32)[0])
    monkeypatch.setattr(local_embed, "load_local_embedder", lambda env=None: embedder)
    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    if setting is None:
        monkeypatch.delenv(local_embed.MODEL_ENV, raising=False)
    else:
        monkeypatch.setenv(local_embed.MODEL_ENV, setting)
    asyncio.run(app.create_mcp_server(index_dir / "graph.db").call_tool("search", {"query": "apply a discount code"}))
    assert asked == ([] if setting is None else ["apply a discount code"])


def test_no_fastembed_or_off_means_no_embedder(monkeypatch):
    assert load_local_embedder({"CODE_INTEL_EMBED_MODEL": "off"}) is None
    assert load_local_embedder({"CODE_INTEL_EMBED_MODEL": "no/such-model"}) is None
    monkeypatch.setitem(sys.modules, "fastembed", None)
    assert load_local_embedder({}) is None


def test_auto_without_a_model_builds_lexical_only(shop, monkeypatch):
    root, index_dir, graph = shop
    monkeypatch.setitem(sys.modules, "fastembed", None)
    write_search_indexes(graph, index_dir, generate_text_representations(graph), source_roots={"": root},
                         embedder="auto")
    assert not (index_dir / MANIFEST_FILE).exists()


def test_text_found_verbatim_skips_the_semantic_list(shop):
    """A pasted error message is answered by the literal list; semantic neighbours would only outvote it."""
    root, index_dir, graph = shop
    embedder = _embedder()
    _index(root, graph, index_dir, embedder)
    semantic, _ = load_local_semantic(index_dir, embedder=embedder)
    asked: list[str] = []

    def counting(query, k):
        asked.append(query)
        return semantic(query, k)

    engine = load_search_engine(index_dir, root, semantic=counting)
    top = engine.search("quantity must be a positive number of units", top_k=5, mode="hybrid")
    assert top[0].node_id == "shop/cart.py:Cart.add_item:Method" and asked == []
    engine.search("apply a discount code", top_k=5, mode="hybrid")
    assert asked == ["apply a discount code"]


def test_onnxruntime_telemetry_is_off_unless_the_user_set_it(monkeypatch):
    from search.local_embed import quiet_onnxruntime

    monkeypatch.delenv("ORT_DISABLE_TELEMETRY", raising=False)
    quiet_onnxruntime()
    import os

    assert os.environ["ORT_DISABLE_TELEMETRY"] == "1"
    monkeypatch.setenv("ORT_DISABLE_TELEMETRY", "0")
    quiet_onnxruntime()
    assert os.environ["ORT_DISABLE_TELEMETRY"] == "0"


@pytest.fixture
def granite_on_disk(tmp_path, monkeypatch) -> Path:
    """A model dir that holds only granite's weights, the default model configured, and a fastembed that lists granite
    but fails if asked to load a model."""

    class FakeTextEmbedding:
        @staticmethod
        def list_supported_models():
            return [{"model": "ibm-granite/granite-embedding-small-english-r2",
                     "sources": {"hf": "onnx-community/granite-embedding-small-english-r2-ONNX"},
                     "model_file": "onnx/model.onnx"}]

        def __init__(self, *a, **k):
            raise AssertionError("models list must not load a model")

    monkeypatch.setitem(sys.modules, "fastembed", type(sys)("fastembed"))
    sys.modules["fastembed"].TextEmbedding = FakeTextEmbedding
    weights = tmp_path / "models--onnx-community--granite-embedding-small-english-r2-ONNX" / "snapshots" / "abc" / "onnx"
    weights.mkdir(parents=True)
    (weights / "model.onnx").write_bytes(b"")
    monkeypatch.setenv("CODE_INTEL_MODEL_DIR", str(tmp_path))
    monkeypatch.delenv(local_embed.MODEL_ENV, raising=False)
    return tmp_path


def _models_list(*args: str) -> str:
    from click.testing import CliRunner

    from code_intel import cli_embed

    return CliRunner().invoke(cli_embed.models, ["list", *args]).output


def test_models_list_checks_files_without_loading(granite_on_disk):
    out = _models_list()
    assert "* ibm-granite/granite-embedding-small-english-r2" in out and "[on disk]" in out
    assert "potion-retrieval-32M  dim 512, 2000 chars/record  [not downloaded]" in out


def test_models_list_json_carries_the_same_facts(granite_on_disk):
    data = json.loads(_models_list("--json"))
    assert data["model_dir"] == str(granite_on_disk) and data["configured"] == local_embed.DEFAULT_MODEL
    models = {m["name"]: m for m in data["models"]}
    assert list(models) == list(local_embed.MODELS)
    assert models["ibm-granite/granite-embedding-small-english-r2"] == {
        "name": "ibm-granite/granite-embedding-small-english-r2", "dim": 384, "max_chars": 800, "configured": True,
        "on_disk": True}
    assert models["minishlab/potion-retrieval-32M"] == {
        "name": "minishlab/potion-retrieval-32M", "dim": 512, "max_chars": 2000, "configured": False, "on_disk": False}


def test_a_name_no_lexical_list_matches_gets_no_semantic_guesses(shop):
    root, index_dir, graph = shop
    embedder = _embedder()
    _index(root, graph, index_dir, embedder)
    semantic, _ = load_local_semantic(index_dir, embedder=embedder)
    engine = load_search_engine(index_dir, root, semantic=semantic)
    # WELCOME10 occurs only inside a function, so no class matches it by name or text
    assert engine.search("WELCOME10", top_k=5, mode="bm25", kinds=["Class"]) == []
    assert engine.search("WELCOME10", top_k=5, mode="hybrid", kinds=["Class"]) == []
    assert engine.search("a discount code", top_k=5, mode="hybrid", kinds=["Class"])  # prose still gets neighbours


def test_an_incremental_build_renders_and_embeds_only_the_dirty_records(tmp_path):
    root, index_dir, graph = build_shop_repo(tmp_path)
    _index(root, graph, index_dir, _embedder())
    first = json.loads((index_dir / MANIFEST_FILE).read_text())
    edited = (root / "shop" / "cart.py").read_text().replace("return total * 0.9", "return round(total * 0.9, 2)")
    root, index_dir, graph = build_shop_repo(tmp_path, extra_files={"shop/cart.py": edited})
    second = _embedder()
    write_search_indexes(graph, index_dir, generate_text_representations(graph), source_roots={"": root},
                         stale=frozenset({"shop/cart.py:apply_discount:Function"}), embedder=second)
    manifest = json.loads((index_dir / MANIFEST_FILE).read_text())
    assert manifest["records"] == first["records"] and manifest["rendered"] == 1 and manifest["embedded"] == 1
    assert "round(total" in second._model.embedded[0]
    found, _ = load_local_semantic(index_dir, embedder=second)
    assert found("apply discount code to the total", 3)[0][0] == "shop/cart.py:apply_discount:Function"
