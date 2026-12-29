"""Inputs to one local route scan. Resolve symbols, handlers and locations later on the live graph."""

from __future__ import annotations

import hashlib
import json
import weakref
from collections.abc import Mapping

from code_intel.models import Node
from pipeline.frameworks import tsast
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.tsindex import LANG, TsIndex, ts_index

Query = tuple[str, ...]


class _Index(TsIndex):
    def __init__(self, reader: Reader) -> None:
        super().__init__(reader)
        self.reader = reader

    def symbol(self, file_path: str, local: str) -> Node | None:
        # is_unknown asks whether a mount argument names a handler. Only presence affects the scan.
        self.reader.read.add(("symbol", file_path, local))
        return self.reader.outer.symbol(file_path, local)

    def importing(self, path: str) -> list[str]:
        self.reader.read.add(("importers", path))
        return ts_index(self.reader.outer).importing(path)


class Reader(FrameworkCtx):
    """Keep the trees but use a private name index as Nest does. A warm lookup must still register all its reads."""

    def __init__(self, inputs: Inputs, path: str) -> None:
        ctx = inputs.ctx
        self.paths = inputs.paths
        super().__init__(ctx.graph, ctx.roots, ctx.config, ctx.file_cache)
        self.outer = ctx
        self.read: set[Query] = {("source", path)}
        self._ts_index = _Index(weakref.proxy(self))  # the reader owns this index for one file

    def tree(self, graph_path: str, language: str = "python"):
        self.read.add(("source", graph_path))
        tree = self.outer.tree(graph_path, language)
        if tree is not None and language == LANG:
            self.paths[tree.root_node.id] = graph_path
        return tree

    def ts_package_of(self, specifier: str, near: str) -> str | None:
        self.read.add(("package", specifier, near))
        return self.outer.ts_package_of(specifier, near)

    def ts_module_file(self, specifier: str, near: str) -> str | None:
        self.read.add(("module", specifier, near))
        return self.outer.ts_module_file(specifier, near)

    def loaded_by_tests(self, path: str) -> str:
        self.read.add(("test", path))
        return self.outer.loaded_by_tests(path)


class Inputs:
    """Hash each distinct answer once, including missing modules and empty importer lists."""

    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self.answers: dict[Query, bytes] = {}
        self.notes: dict[str, tuple[Mapping[str, str], dict[str, str]]] = {}
        self.paths: dict[int, str] = {}

    def variants(self, path: str) -> tuple[Mapping[str, str], dict[str, str]]:
        if path not in self.notes:
            self.notes[path] = self.ctx.replace_notes(path, __name__)
        return self.notes[path]

    def _answer(self, query: Query) -> bytes:
        ctx = self.ctx
        match query:
            case ("source", path):
                raw = ctx.source(path) if path in ctx._file_set else None
                if raw is None:
                    raise ValueError("unreadable route input")
                return raw
            case ("symbol", path, local):
                return b"1" if ctx.symbol(path, local) is not None else b"0"
            case ("importers", path):
                return json.dumps(ts_index(ctx).importing(path)).encode()
            case ("module", spec, near):
                return json.dumps(ctx.ts_module_file(spec, near)).encode()
            case ("package", spec, near):
                return json.dumps(ctx.ts_package_of(spec, near)).encode()
            case ("test", path):
                return ctx.loaded_by_tests(path).encode()
            case _:
                raise ValueError("unknown route input")

    def stamp(self, path: str, key: str, payload: str, queries: list[Query]) -> str:
        digest = hashlib.sha256(json.dumps([1, path, key, payload]).encode())
        if ("source", path) not in queries:
            raise ValueError("missing route source")
        for q in queries:
            if q not in self.answers:
                self.answers[q] = hashlib.sha256(self._answer(q)).digest()
            digest.update(self.answers[q])
        return digest.hexdigest()

    def location(self, expr: tsast.Node) -> object:
        if isinstance(expr, tuple):
            return [None, *[self.location(part) for part in expr]]
        if expr is None or isinstance(expr, (str, int)):
            return expr
        root = expr
        while root.parent is not None:
            root = root.parent
        return [self.paths[root.id], expr.start_byte, expr.end_byte, expr.type]

    def expression(self, loc: tsast.Node) -> tsast.Node:
        if not isinstance(loc, list):
            return loc
        if loc[0] is None:
            return tuple(self.expression(item) for item in loc[1:])
        path, start, end, kind = loc
        if path not in self.ctx._file_set or not 0 <= start <= end <= len(self.ctx.source(path) or b""):
            raise ValueError("invalid route span")
        root = ts_index(self.ctx).tree(path)
        node = root.descendant_for_byte_range(start, end) if root is not None else None
        while node is not None and node.type != kind:
            node = node.parent
        if node is None or node.start_byte != start or node.end_byte != end:
            raise ValueError("route expression moved")
        return node
