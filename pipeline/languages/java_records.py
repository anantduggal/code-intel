"""Java syntax before project-wide name resolution. Only primitive fields go into file records."""

from __future__ import annotations

import io
import pickle
import zlib
from dataclasses import dataclass

from code_intel.graph import GraphReader
from pipeline.languages.java_calls import CallSite, FileScope, MethodInfo, TypeInfo


def _method(m: MethodInfo) -> tuple:
    return (m.node_id, m.name, m.arity, m.varargs, m.params, m.returns, m.static, sorted(m.own_tparams), m.bounds)


def _type(t: TypeInfo) -> tuple:
    return (
        t.key,
        t.node_id,
        t.flavour,
        t.superclass,
        t.interfaces,
        t.bounds,
        t.fields,
        t.params,
        [_method(m) for group in t.methods.values() for m in group],
        [_method(m) for m in t.ctors],
    )


def _restore_type(path: str, row: tuple) -> TypeInfo:
    key, nid, flavour, superclass, interfaces, bounds, fields, params, methods, ctors = row
    t = TypeInfo(key, nid, path, flavour, superclass, interfaces, frozenset(bounds), bounds, fields, params=params)

    def method(data: tuple) -> MethodInfo:
        mid, name, arity, varargs, types, returns, static, own, limits = data
        return MethodInfo(mid, name, arity, varargs, types, returns, static, frozenset(limits), key, path, frozenset(own), limits)

    for data in methods:
        m = method(data)
        t.methods[m.name].append(m)
    t.ctors.extend(map(method, ctors))
    return t


@dataclass
class Syntax:
    count: int
    imports: list[tuple[str, bool, bool, int]]
    names: list[str]
    scope: FileScope
    types: list[TypeInfo]
    sites: list[CallSite]

    def encode(self) -> bytes:
        sites = [(s.caller, s.line, s.kind, s.name, s.arity, s.hints, s.recv, s.scope, s.anon, s.bounds, s.at) for s in self.sites]
        row = (self.count, self.imports, self.names, vars(self.scope), [_type(t) for t in self.types], sites)
        return zlib.compress(pickle.dumps(row, 5), 1)

    @classmethod
    def decode(cls, path: str, data: bytes) -> Syntax | None:
        try:
            count, imports, names, scope, types, sites = GraphReader(io.BytesIO(zlib.decompress(data))).load()
            calls = [
                CallSite(caller, path, line, kind, name, arity, hints, recv, owner, anon, frozenset(dict(bounds)), bounds, at)
                for caller, line, kind, name, arity, hints, recv, owner, anon, bounds, at in sites
            ]
            return cls(count, imports, names, FileScope(**scope), [_restore_type(path, t) for t in types], calls)
        except (pickle.UnpicklingError, EOFError, ArithmeticError, AttributeError, LookupError, TypeError, ValueError, zlib.error):
            return None
