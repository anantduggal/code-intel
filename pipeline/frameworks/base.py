"""The framework plug-in contract.

A framework plug-in knows what one framework calls on a codebase's behalf. It answers two questions over the
graph the language plug-ins built:

``endpoints``  which routes the code serves (HTTP method + path + handler), one ``EndpointHit`` each. The
               entry-point stage turns them into Endpoint nodes and ROUTES_TO edges, which seed processes,
               impact and the FE→BE API matching.
``alive``      which symbols the framework itself calls (handlers, hooks, lifecycle methods, commands,
               fixtures, models' magic methods). Dead-code detection treats them as roots.

Most rules are data (``alive_decorators``, ``alive_bases``, ``alive_functions``, ``alive_files``) that
``BaseFrameworkPlugin`` applies; a plug-in overrides ``endpoints`` / ``alive`` for anything procedural.

Out-of-tree plug-ins register an object (or a zero-argument class) under the ``code_intel.frameworks``
entry-point group; see ``pipeline/frameworks/__init__.py``.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Generic, Protocol, TypeVar, runtime_checkable

if TYPE_CHECKING:
    from pipeline.frameworks.context import FrameworkCtx

_Place = TypeVar("_Place")


class Ways(Generic[_Place]):
    """Where something is served, each place with the files that serve it there and that tests alone load, "" for the application."""

    def __init__(self) -> None:
        self._at: dict[_Place, dict[str, None]] = {}

    def add(self, place: _Place, test: str, most: int | None = None) -> bool:
        """Whether that is new, and there are not *most* places already."""
        served = self._at.get(place, {})
        if test in served or "" in served or (not served and most is not None and len(self._at) >= most):
            return False
        self._at.setdefault(place, served)[test] = None
        return True

    def places(self) -> dict[_Place, tuple[str, ...]]:
        """In the order in which they came; without a file where the application serves it, too."""
        return {place: () if "" in tests else tuple(sorted(tests)) for place, tests in self._at.items()}


@dataclass(frozen=True)
class EndpointHit:
    """One route a framework serves."""

    method: str  # upper-case HTTP verb; "ANY" when the route takes every method; "WS" for a websocket
    path: str  # the route as declared, prefixes applied ("/orders/{order_id}", "/orders/<int:pk>/")
    handler_id: str | None  # graph id of the handler symbol, None when it could not be resolved
    file_path: str  # graph path of the file that declares the route
    line: int  # 1-based line of the declaration
    framework: str  # plug-in id
    metadata: Mapping[str, object] = field(default_factory=dict)
    sure: bool = True  # False: ``handler_id`` may be a function of something else
    tests: tuple[str, ...] = ()  # the files that serve it, where tests alone load them: ``app.use("/", users)`` in users.test.ts


@dataclass(frozen=True)
class AliveBase:
    """Classes deriving (transitively, by simple base name) from a framework base and what of them is alive.

    ``methods`` names the methods the framework calls; ``"*"`` means every public method. ``prefixes`` keeps
    methods alive by name prefix (``clean_`` on a Django form). ``nested`` keeps inner classes (``Meta``).
    """

    reason: str
    methods: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()
    keep_class: bool = True
    nested: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AliveFunctions:
    """Module-level functions (and methods, with ``methods=True``) alive by name, optionally only in some files."""

    reason: str
    names: frozenset[str] = frozenset()
    patterns: tuple[str, ...] = ()  # fnmatch on the bare name
    files: tuple[str, ...] = ()  # fnmatch on the graph path; empty = every file of the plug-in's languages
    methods: bool = False


@runtime_checkable
class FrameworkPlugin(Protocol):
    id: str
    display_name: str
    languages: frozenset[str]  # language plug-in ids ("python", "typescript", "go", "java", "rust", ...)
    # Optional ``route_languages``: those of them in whose files ``endpoints`` looks, where it is not all. An edit in another
    # language leaves the routes as they are.

    def applies(self, ctx: FrameworkCtx) -> bool:
        """Cheap gate: does the build use this framework at all? (base classes and alive rules run only if so)"""

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        """Routes declared in ``ctx.files(...)``."""

    def path_texts(self, ctx: FrameworkCtx) -> Mapping[str, Iterable[tuple[int, str]]]:
        """File -> the paths of routes and the prefixes of mounts that it writes, each with its line and as it stands there."""
        ...

    def alive(self, ctx: FrameworkCtx) -> Mapping[str, str]:
        """Symbol id -> reason for every symbol the framework calls."""

    def decorator_rules(self) -> list[tuple[str, re.Pattern[str]]]:
        """(reason prefix, pattern) pairs matched against a symbol's decorator / annotation text."""


class BaseFrameworkPlugin:
    """Applies the declarative rules; no endpoints."""

    id = ""
    display_name = ""
    languages: frozenset[str] = frozenset({"python"})
    # Packages whose presence (imported from outside, or the repository itself) turns the plug-in on;
    # empty = always on. Decorator rules are not gated: a decorator names its framework already.
    packages: frozenset[str] = frozenset()

    def applies(self, ctx: FrameworkCtx) -> bool:
        return not self.packages or any(ctx.uses_package(p) for p in self.packages)
    # (reason prefix, regex) matched with ``search`` against each decorator text
    alive_decorators: tuple[tuple[str, str], ...] = ()
    alive_bases: Mapping[str, AliveBase] = {}
    alive_functions: tuple[AliveFunctions, ...] = ()
    alive_files: tuple[tuple[str, str], ...] = ()  # (glob on graph path, reason): every symbol in the file

    def decorator_rules(self) -> list[tuple[str, re.Pattern[str]]]:
        cached = self.__dict__.get("_decorator_rules")
        if cached is None:
            cached = [(prefix, re.compile(rx)) for prefix, rx in self.alive_decorators]
            self.__dict__["_decorator_rules"] = cached
        return cached

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        return ()

    def path_texts(self, ctx: FrameworkCtx) -> Mapping[str, Iterable[tuple[int, str]]]:
        return {}

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots: dict[str, str] = {}
        own = ctx.symbols_in(self.languages)
        if self.alive_files:
            for node in own:
                for glob, reason in self.alive_files:
                    if fnmatch.fnmatchcase(node.file_path, glob):
                        roots.setdefault(node.id, f"alive_framework: {self.id}: {reason}")
                        break
        for rule in self.alive_functions:
            for node in own:
                if node.kind.value not in ("Function", "Method") or (node.kind.value == "Method" and not rule.methods):
                    continue
                if rule.files and not any(fnmatch.fnmatchcase(node.file_path, g) for g in rule.files):
                    continue
                bare = node.name.rsplit(".", 1)[-1]
                if bare in rule.names or any(fnmatch.fnmatchcase(bare, p) for p in rule.patterns):
                    roots.setdefault(node.id, f"alive_framework: {self.id}: {rule.reason}")
        if self.alive_bases:
            for cls, base in ctx.classes_deriving(self.alive_bases, languages=self.languages):
                rule = self.alive_bases[base]
                why = f"alive_framework: {self.id}: {rule.reason} ({base} subclass)"
                if rule.keep_class:
                    roots.setdefault(cls.id, why)
                for member in ctx.members(cls):
                    bare = member.name.rsplit(".", 1)[-1]
                    if member.kind.value == "Class":
                        if bare in rule.nested:
                            roots.setdefault(member.id, why)
                            for inner in ctx.members(member):
                                roots.setdefault(inner.id, why)
                        continue
                    public = not bare.startswith("_")
                    if (
                        bare in rule.methods
                        or ("*" in rule.methods and public)
                        or (rule.prefixes and bare.startswith(rule.prefixes))
                    ):
                        roots.setdefault(member.id, why)
        return roots

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.id}>"
