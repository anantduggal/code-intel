"""The embedding cache is reused only for the model and dimension it was built with."""

from __future__ import annotations

import json

import numpy as np
import pytest

pytest.importorskip("google.genai")  # search.embeddings imports the optional SDK at module level

from search import embeddings  # noqa: E402
from search.embeddings import build_embedding_index, default_cache_key  # noqa: E402

TEXTS = {f"shop/cart.py:fn_{i}:Function": f"fn_{i} shop/cart.py adds item {i} to the cart" for i in range(6)}


@pytest.fixture()
def embedded(monkeypatch):
    calls: list[int] = []

    def fake_embed(client, texts, task_type):
        calls.append(len(texts))
        return np.random.default_rng(len(calls)).random((len(texts), embeddings.EMBEDDING_DIM), dtype=np.float32)

    monkeypatch.setattr(embeddings, "_embed_texts_parallel", fake_embed)
    return calls


def test_an_unchanged_rebuild_embeds_nothing(tmp_path, embedded):
    build_embedding_index(TEXTS, client=object(), cache_dir=tmp_path)
    build_embedding_index(TEXTS, client=object(), cache_dir=tmp_path)
    assert embedded == [len(TEXTS)]


def test_a_model_switch_embeds_everything_again(tmp_path, embedded):
    build_embedding_index(TEXTS, client=object(), cache_dir=tmp_path)
    build_embedding_index(TEXTS, client=object(), cache_dir=tmp_path, cache_key="other-model:768")
    build_embedding_index(TEXTS, client=object(), cache_dir=tmp_path, cache_key="other-model:256")
    assert embedded == [len(TEXTS)] * 3
    assert json.loads((tmp_path / "embedding_cache_manifest.json").read_text())["key"] == "other-model:256"


def test_a_cache_from_before_keys_counts_as_the_old_default(tmp_path, embedded):
    build_embedding_index(TEXTS, client=object(), cache_dir=tmp_path)
    manifest = tmp_path / "embedding_cache_manifest.json"
    manifest.write_text(json.dumps(json.loads(manifest.read_text())["hashes"]))  # the old flat format
    build_embedding_index(TEXTS, client=object(), cache_dir=tmp_path, cache_key="gemini-embedding-001:768")
    assert embedded == [len(TEXTS)]
    build_embedding_index(TEXTS, client=object(), cache_dir=tmp_path, cache_key="local-model:384")
    assert embedded == [len(TEXTS)] * 2


def test_default_key_names_model_and_dimension():
    assert default_cache_key() == f"{embeddings.MODEL}:{embeddings.EMBEDDING_DIM}"
