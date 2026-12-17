"""Design drift with embedding neighbours (``code_intel.review.neighbours``): siblings found because their code reads like
the changed function's, when they share no base class, decorator, callee or name.

A fake embedder (a hashed bag of identifiers) stands in for the local model, so the specs need neither fastembed nor
model files. Three file writers in three modules share a practice (they catch ``OSError`` and log it); thirty
unrelated functions are the rest of the repository, against which the writers stand out.
"""

from __future__ import annotations

import hashlib
import re

import numpy as np
import pytest

from code_intel.review import neighbours
from code_intel.review.engine import review

PYPROJECT = '[project]\nname = "store"\nversion = "0.1"\n'
DIM = 128


class BagEmbedder:
    """Identifiers hashed into DIM buckets, unit length: texts that share identifiers are close."""

    def document_text(self, record: str) -> str:
        return record

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        m = np.zeros((len(texts), DIM), dtype=np.float32)
        for row, text in enumerate(texts):
            for tok in re.findall(r"[a-z_]+", text.lower()):
                m[row, int(hashlib.sha1(tok.encode()).hexdigest(), 16) % DIM] += 1.0
        return m / (np.linalg.norm(m, axis=1, keepdims=True) + 1e-12)


WRITER = """import logging

log = logging.getLogger(__name__)


def {name}({items}, {dest}):
    try:
        with open({dest}, "w") as fh:
            for item in {items}:
                fh.write(str(item) + "\\n")
    except OSError:
        log.error("could not write %s", {dest})
        raise
"""
UNRELATED = "def {name}(a{i}, b{i}):\n    total{i} = a{i} * {i} + b{i}\n    return round(total{i} / ({i} + 1), {i} % 3)\n"


@pytest.fixture(autouse=True)
def fake_model():
    neighbours.use_embedder(BagEmbedder())
    yield
    neighbours.use_embedder(None)


@pytest.fixture
def store(git_repo):
    repo = git_repo("store")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("store/__init__.py", "")
    for mod, name, items, dest in (
        ("csv_out", "export_csv", "rows", "path"),
        ("report", "write_report", "lines", "target"),
        ("ledger", "save_ledger", "entries", "filename"),
    ):
        repo.write(f"store/{mod}.py", WRITER.format(name=name, items=items, dest=dest))
    repo.write("store/maths.py", "\n\n".join(UNRELATED.format(name=f"f{i}", i=i) for i in range(30)))
    repo.commit("store")
    return repo


def _drift(repo):
    return [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "design-drift"]


def test_a_drift_found_only_through_embedding_neighbours_is_noted(store):
    store.write(
        "store/archive.py",
        "def dump_archive(records, dest):\n    with open(dest, 'w') as fh:\n"
        "        for item in records:\n            fh.write(str(item) + '\\n')\n",
    )
    store.commit("archive")
    [f] = _drift(store)
    assert f.symbol.endswith("dump_archive:Function")
    assert [x["practice"] for x in f.facts["practices"]] == ["catch:OSError", "log:error"]
    assert len(f.evidence) == 4 and all("embedding cosine" in e.fact for e in f.evidence)
    assert {e.path for e in f.evidence} <= {"store/csv_out.py", "store/report.py", "store/ledger.py"}


def test_without_a_model_the_same_change_has_no_siblings(store):
    neighbours.use_embedder(None)
    store.write(
        "store/archive.py",
        "def dump_archive(records, dest):\n    with open(dest, 'w') as fh:\n"
        "        for item in records:\n            fh.write(str(item) + '\\n')\n",
    )
    store.commit("archive")
    assert _drift(store) == []  # structurally the writers are strangers: no base, decorator, callee or name in common


def test_neighbours_that_share_no_practice_stay_silent(git_repo):
    repo = git_repo("store2")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("store/__init__.py", "")
    bodies = {
        "a": "    with open(dest, 'w') as fh:\n        fh.write(str(rows))\n",
        "b": "    try:\n        open(dest, 'w').write(str(rows))\n    except ValueError:\n        pass\n",
        "c": "    fh = open(dest, 'w')\n    fh.write(str(rows))\n    fh.close()\n",
    }
    for k, body in bodies.items():
        repo.write(f"store/w{k}.py", f"def write_{k}(rows, dest):\n{body}")
    repo.write("store/maths.py", "\n\n".join(UNRELATED.format(name=f"f{i}", i=i) for i in range(30)))
    repo.commit("store")
    repo.write("store/wd.py", "def write_d(rows, dest):\n    open(dest, 'w').write(str(rows))\n")
    repo.commit("another writer")
    assert _drift(repo) == []  # three ways of writing, none shared by two thirds: no practice to depart from


def test_too_few_candidates_give_no_neighbours(git_repo):
    repo = git_repo("tiny")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("tiny/__init__.py", "")
    repo.write("tiny/a.py", WRITER.format(name="export_csv", items="rows", dest="path"))
    repo.write("tiny/b.py", WRITER.format(name="write_report", items="lines", dest="target"))
    repo.commit("tiny")
    repo.write("tiny/c.py", "def dump_archive(records, dest):\n    return open(dest, 'w').write(str(records))\n")
    repo.commit("archive")
    assert _drift(repo) == []  # fewer than MIN_CANDIDATES functions: no stable bar, so no neighbours


def test_each_text_is_embedded_once():
    calls = []

    class Counting(BagEmbedder):
        def embed_documents(self, texts: list[str]) -> np.ndarray:
            calls.append(len(texts))
            return super().embed_documents(texts)

    model = Counting()
    neighbours.use_embedder(model)
    neighbours.vectors(model, ["a b", "c d", "a b"])
    neighbours.vectors(model, ["a b", "e f"])
    assert calls == [2, 1]


SEARCH = (
    "async def {name}({q}):\n    for colour in palette_names:\n        fuzzy_score = len(colour) - len({q})\n"
    "        if fuzzy_score > 0:\n            yield fuzzy_score, colour\n"
)


def test_async_is_the_callers_choice_so_embedding_neighbours_do_not_vote_on_it(git_repo):
    repo = git_repo("palette")
    repo.write("pyproject.toml", PYPROJECT)
    repo.write("palette/__init__.py", "")
    for mod, name, q in (("colours", "find_colours", "text"), ("fonts", "lookup_fonts", "term"), ("icons", "browse_icons", "word")):
        repo.write(f"palette/{mod}.py", SEARCH.format(name=name, q=q))
    repo.write("palette/maths.py", "\n\n".join(UNRELATED.format(name=f"f{i}", i=i) for i in range(30)))
    repo.commit("palette")
    sync = SEARCH.format(name="rank_sizes", q="needle").replace("async def", "def", 1)
    repo.write("palette/sizes.py", sync)
    repo.commit("sizes")
    assert _drift(repo) == []  # three async searches read alike, but nothing says one caller awaits all four
