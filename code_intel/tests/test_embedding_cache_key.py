"""The embedding cache is reused only for the model and dimension it was built with."""

from __future__ import annotations

import json

import numpy as np
import pytest

pytest.importorskip("google.genai")  # search.embeddings imports the optional SDK at module level

from search import embeddings
from search.embeddings import build_embedding_index, default_cache_key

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


@pytest.mark.parametrize("name", embeddings.CACHE_FILES)
@pytest.mark.parametrize("content", [b"", b"[1, 2", b"3"], ids=["empty", "cut off", "something else"])
def test_a_damaged_cache_is_none(tmp_path, embedded, monkeypatch, name: str, content: bytes) -> None:
    """Else no later build has an index until somebody finds the file."""
    monkeypatch.setattr(embeddings, "_init_genai_client", object)
    build_embedding_index(TEXTS, cache_dir=tmp_path)
    (tmp_path / name).write_bytes(content)
    for _ in range(2):  # the first leaves a good one
        build_embedding_index(TEXTS, cache_dir=tmp_path)
    assert embedded == [len(TEXTS)] * 2


@pytest.mark.parametrize(
    "matrix",
    [
        np.zeros((len(TEXTS), 3), np.float32),
        np.zeros(embeddings.EMBEDDING_DIM, np.float32),
        np.zeros((1, embeddings.EMBEDDING_DIM), np.float32),
        np.full((len(TEXTS), embeddings.EMBEDDING_DIM), "no number"),
        np.full((len(TEXTS), embeddings.EMBEDDING_DIM), np.nan, np.float32),
    ],
    ids=["another width", "one row of numbers", "rows are missing", "words", "no numbers"],
)
def test_a_cache_that_holds_something_else_is_none(tmp_path, embedded, monkeypatch, matrix: np.ndarray) -> None:
    monkeypatch.setattr(embeddings, "_init_genai_client", object)
    build_embedding_index(TEXTS, cache_dir=tmp_path)
    np.save(tmp_path / "embedding_cache_matrix.npy", matrix)
    index = [build_embedding_index(TEXTS, cache_dir=tmp_path) for _ in range(2)][-1]  # the first leaves a good one
    assert embedded == [len(TEXTS)] * 2 and index.matrix.shape == (len(TEXTS), embeddings.EMBEDDING_DIM)


def test_default_key_names_model_and_dimension():
    assert default_cache_key() == f"{embeddings.MODEL}:{embeddings.EMBEDDING_DIM}"
