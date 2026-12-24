"""The config-defined plug-in: a team's own conventions, from ``.code-intel.toml``.

    [dead_code]
    alive_decorators = ["@pipeline_step", "@jobs.*"]   # fnmatch on the decorator name (no arguments)
    alive_patterns = ["handle_*", "on_*_event"]          # fnmatch on a function / method / class name

    [[entry_points.decorators]]                          # a homegrown route decorator
    decorator = "@api_endpoint"                          # fnmatch on the decorator name
    method = "POST"                                      # fixed method, or method_arg / method_kw below
    method_kw = "method"
    path_arg = 0                                         # positional index of the path (default 0)
    path_kw = "path"                                     # or a keyword

Nothing here is on by default; with no config the plug-in adds nothing.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Mapping
from typing import Any

from pipeline.frameworks import pyast, routes
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import py_index


def _strs(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(v for v in value if isinstance(v, str))
    return ()


class ConfigPlugin(BaseFrameworkPlugin):
    id = "config"
    display_name = "Conventions from .code-intel.toml"
    languages = frozenset({"python", "typescript", "go", "java", "kotlin", "rust"})
    route_languages = frozenset({"python"})

    def __init__(self, sections: Mapping[str, Mapping[str, Any]] | None = None) -> None:
        sections = sections or {}
        dead = sections.get("dead_code", {}) or {}
        self.decorator_globs = _strs(dead.get("alive_decorators"))
        self.name_globs = _strs(dead.get("alive_patterns"))
        eps = sections.get("entry_points", {}) or {}
        raw = eps.get("decorators") or []
        self.route_decorators = [r for r in raw if isinstance(r, Mapping) and isinstance(r.get("decorator"), str)]

    def decorator_rules(self) -> list[tuple[str, re.Pattern[str]]]:
        out = []
        for glob in self.decorator_globs:
            body = "".join(r"[\w.]*" if ch == "*" else r"[\w.]" if ch == "?" else re.escape(ch) for ch in glob.lstrip("@"))
            # the decorator's dotted name, then "(" or the end of the text
            out.append(("alive_framework", re.compile(r"^@" + body + r"\s*(\(|$)")))
        return out

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots: dict[str, str] = {}
        if not self.name_globs:
            return roots
        rx = re.compile("|".join(fnmatch.translate(g) for g in self.name_globs))
        for node in ctx.symbols():
            if rx.match(node.name.rsplit(".", 1)[-1]):
                roots.setdefault(node.id, "alive_framework: config: [dead_code] alive_patterns")
        return roots

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        if not self.route_decorators:
            return
        idx = py_index(ctx)
        for fp in ctx.files("python"):
            root = idx.tree(fp)
            if root is None:
                continue
            for d in pyast.iter_definitions(root):
                if d.kind != "function":
                    continue
                for dec in d.decorators:
                    name, call = pyast.decorator_call(dec)
                    if name is None:
                        continue
                    for rule in self.route_decorators:
                        if not fnmatch.fnmatchcase("@" + name, "@" + str(rule["decorator"]).lstrip("@")):
                            continue
                        path = None
                        if call is not None:
                            path = pyast.string_value(call.arg(int(rule.get("path_arg", 0)), rule.get("path_kw")))
                        if path is None:
                            continue
                        method = str(rule.get("method", "ANY"))
                        if call is not None and rule.get("method_kw") in call.kwargs:
                            method = pyast.string_value(call.kwargs[rule["method_kw"]]) or method
                        handler = ctx.symbol(fp, d.local)
                        yield EndpointHit(method.upper(), routes.canonical(path), handler.id if handler else None,
                                          fp, dec.start_point[0] + 1, self.id, {"raw_path": path, "decorator": name})
