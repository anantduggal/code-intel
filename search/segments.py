"""Immutable BM25 postings. Only new or changed documents are tokenized.

Store raw counts, not precomputed scores. Even a single insertion changes the
average length and IDF for untouched documents. Compute both using live rows
at query time. Each revision owns its manifest and can reuse its parent's files.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import uuid
from array import array
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import numpy as np

from search.tokenizer import TOKENIZER_VERSION, tokenize

# Increment when tokenizer semantics change. Earlier indexes remain readable.
FORMAT = "bm25-counts-v1"
_MAX_SEGMENTS = 16


def _write_part(folder: Path, documents: list[str]) -> tuple[str, list[int]]:
    """Store a compact, term-major array of (local document, frequency) pairs."""
    name = uuid.uuid4().hex
    vocab: dict[str, int] = {}
    lengths = []
    columns = array("I")
    pairs = array("I")
    for row, text in enumerate(documents):
        counts = Counter(tokenize(text))
        lengths.append(counts.total())
        for term, count in counts.items():
            columns.append(vocab.setdefault(term, len(vocab)))
            pairs.append(row)
            pairs.append(count)
    cols = np.asarray(columns)
    offsets = np.bincount(cols, minlength=len(vocab)).cumsum()
    ordered = np.asarray(pairs).reshape(-1, 2)[cols.argsort(kind="stable")]
    np.save(folder / (name + ".npy"), ordered)
    (folder / (name + ".json")).write_text(json.dumps([vocab, offsets.tolist()]))
    return name, lengths


def write_segments(
    path: Path, documents: dict[str, str], *, incremental: bool,
    dirty: frozenset[str] | None = None,
    render: Callable[[set[str]], dict[str, str]] | None = None,
) -> int:
    """Return the number of documents actually indexed. Compact a long chain."""
    folder = path.with_suffix(".parts")
    folder.mkdir(exist_ok=True)
    try:
        old = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        old = {}
    parts, previous = [], {}
    if (incremental and old.get("format") == FORMAT and old.get("tokenizer") == TOKENIZER_VERSION
            and len(old["parts"]) < _MAX_SEGMENTS):
        parts = list(old["parts"])
        if all((folder / f"{name}.{ext}").is_file() for name, _ in parts for ext in ("json", "npy")):
            previous = dict(zip(old["doc_ids"], old["rows"], strict=True))
        else:
            parts = []

    # Preserve the fresh build's order for masks and tie breaking. Missing rows
    # are always regenerated, including during migration and compaction.
    required = set(documents) if dirty is None else (documents.keys() - previous.keys()) | (dirty & documents.keys())
    rendered = render(required) if render and required else documents
    rows, changed = [], []
    for doc_id in documents:
        row = previous.get(doc_id)
        if row is not None and doc_id not in required:
            rows.append(row)
            continue
        text = rendered[doc_id]
        fingerprint = hashlib.sha256(text.encode()).hexdigest()
        if row is None or row[0] != fingerprint:
            row = [fingerprint, len(parts), len(changed)]
            changed.append(text)
        rows.append(row)
    if changed:
        name, lengths = _write_part(folder, changed)
        for row in rows:
            if row[1] == len(parts):
                row.append(lengths[row[2]])
        parts.append([name, len(changed)])
    header = {"format": FORMAT, "tokenizer": TOKENIZER_VERSION, "parts": parts, "doc_ids": list(documents), "rows": rows}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(header, separators=(",", ":")))
    os.replace(tmp, path)
    # Only the staging directory is writable. A published revision has its own files.
    live = {name for name, _ in parts}
    obsolete = {name for name, _ in old.get("parts", [])} - live
    for name in obsolete:
        if uuid.UUID(name).hex == name:
            for suffix in (".npy", ".json"):
                (folder / (name + suffix)).unlink(missing_ok=True)
    return len(changed)


class Postings:
    def __init__(self, path: Path, header: dict):
        folder = path.with_suffix(".parts")
        self.parts = []
        for name, count in header["parts"]:
            if uuid.UUID(name).hex != name:
                raise ValueError("Invalid segment name")
            vocab, ends = json.loads((folder / (name + ".json")).read_text())
            data = np.load(folder / (name + ".npy"), mmap_mode="r")
            self.parts.append((vocab, [0, *ends], data, np.full(count, -1, dtype=np.int32)))
        self.lengths = np.empty(len(header["doc_ids"]), dtype=np.int64)
        for current, (_, part, local, length) in enumerate(header["rows"]):
            self.parts[part][3][local] = current
            self.lengths[current] = length
        self.average = self.lengths.mean() if len(self.lengths) else 0

    def live(self, term: str):
        """Read only current rows, including when checking term presence."""
        for vocab, offsets, data, mapping in self.parts:
            i = vocab.get(term)
            if i is None:
                continue
            pairs = data[offsets[i]:offsets[i + 1]]
            ids = mapping[pairs[:, 0]]
            keep = ids >= 0
            if keep.any():
                yield ids[keep], pairs[keep, 1]

    def scores(self, tokens: list[str], k1: float, b: float) -> np.ndarray:
        n = len(self.lengths)
        scores = np.zeros(n, dtype=np.float32)
        for term in tokens:
            hits = list(self.live(term))
            df = sum(len(ids) for ids, _ in hits)
            if not df:
                continue
            idf = np.float32(math.log(1 + (n - df + 0.5) / (df + 0.5)))
            for ids, tf in hits:
                tf = tf.astype(np.float32)
                norm = k1 * (1 - b + b * self.lengths[ids] / self.average)
                scores[ids] += (idf * ((tf * (k1 + 1)) / (tf + norm))).astype(np.float32)
        return scores
