"""Versioned file-local facts. A language owns the payload and rebuilds project bindings."""

from __future__ import annotations

import hashlib
import zlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from code_intel.graph import KnowledgeGraph


class FileRecords:
    """One pass per language. Only hits and newly written paths survive publication."""

    def __init__(self, graph: KnowledgeGraph, before: KnowledgeGraph | None, language: str, version: str) -> None:
        if not language or ":" in language or not version:
            raise ValueError("Expected a language identifier and a record version")
        self.language = language
        self.version = version
        self.graph = graph
        self.previous: dict[str, bytes] = before.kept.get(language, {}).get("syntax", {}) if before else {}
        self.current: dict[str, bytes] = {}
        graph.kept.pop(language, None)

    def key(self, path: str, source: bytes, *inputs: str | int | bytes) -> bytes:
        """Include every additional extraction input in a stable, language-defined order."""
        digest = hashlib.blake2b(digest_size=16)
        for part in (self.language, self.version, path, source, *inputs):
            raw = part if isinstance(part, bytes) else str(part).encode()
            digest.update(type(part).__name__.encode())
            digest.update(len(raw).to_bytes(8, "big"))
            digest.update(raw)
        return digest.digest()

    def _keep(self, path: str, row: bytes) -> None:
        self.current[path] = row
        self.graph.kept[self.language] = {"syntax": self.current}

    def get(self, path: str, key: bytes) -> bytes | None:
        row = self.previous.get(path)
        if row is None or len(row) < 20 or row[:16] != key or zlib.crc32(row[:-4]) != int.from_bytes(row[-4:], "big"):
            return None
        self._keep(path, row)
        return row[16:-4]

    def put(self, path: str, key: bytes, payload: bytes) -> None:
        data = key + payload
        self._keep(path, data + zlib.crc32(data).to_bytes(4, "big"))
