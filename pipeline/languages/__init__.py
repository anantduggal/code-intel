"""Language plug-in registry: the built-in plug-ins plus any registered under the ``code_intel.languages`` entry point.

An out-of-tree plug-in package declares, in its ``pyproject.toml``::

    [project.entry-points."code_intel.languages"]
    mylang = "mylang_plugin:MyLangPlugin"

The target is a plug-in object or a class taking no arguments. It must provide the ``LanguagePlugin`` members
(``pipeline/languages/base.py``); ``BaseLanguagePlugin`` supplies no-op defaults. A plug-in that fails to load is
skipped with a warning and listed by ``code-intel languages``; it never breaks a build of other languages.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from importlib import metadata
from pathlib import PurePosixPath
from typing import cast

from pipeline.languages.base import PHASES, UPDATED_BY_FILE, BaseLanguagePlugin, LanguagePlugin, RepoCtx

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "code_intel.languages"

__all__ = [
    "ENTRY_POINT_GROUP",
    "PHASES",
    "UPDATED_BY_FILE",
    "BaseLanguagePlugin",
    "LanguagePlugin",
    "PluginInfo",
    "RepoCtx",
    "all_extensions",
    "code_that_can_use",
    "get_plugin",
    "load_plugins",
    "runs_through_its_class",
]


@dataclass(frozen=True)
class PluginInfo:
    plugin: LanguagePlugin | None
    id: str
    source: str  # "builtin" or "entry point <name> (<dist>)"
    error: str | None = None


def _builtins() -> list[LanguagePlugin]:
    from pipeline.languages.cfamily import CPlugin, CppPlugin
    from pipeline.languages.go import GoPlugin
    from pipeline.languages.java import JavaPlugin
    from pipeline.languages.kotlin import KotlinPlugin
    from pipeline.languages.python import PythonPlugin
    from pipeline.languages.rust import RustPlugin
    from pipeline.languages.typescript import TypeScriptPlugin

    # each plug-in sets `maturity` as a plain class attribute (a str to the checker, a Maturity by convention)
    return cast(
        "list[LanguagePlugin]",
        [PythonPlugin(), TypeScriptPlugin(), GoPlugin(), JavaPlugin(), KotlinPlugin(), RustPlugin(), CPlugin(), CppPlugin()],
    )


def _validate(obj: object) -> LanguagePlugin:
    plugin = obj() if isinstance(obj, type) else obj
    missing = [m for m in ("id", "extensions", "available", "owns", "walk", *PHASES) if not hasattr(plugin, m)]
    if missing:
        raise TypeError(f"not a language plug-in (missing {', '.join(missing)})")
    if not isinstance(plugin.id, str) or not plugin.id:
        raise TypeError("plug-in id must be a non-empty string")
    return plugin  # type: ignore[return-value]


def discover() -> list[PluginInfo]:
    """Every plug-in: built-ins first, then entry points in name order. A later duplicate id is rejected."""
    infos = [PluginInfo(p, p.id, "builtin") for p in _builtins()]
    seen = {i.id for i in infos}
    try:
        eps = sorted(metadata.entry_points(group=ENTRY_POINT_GROUP), key=lambda e: e.name)
    except Exception as exc:  # pragma: no cover - broken environment metadata
        logger.warning("Could not list %s entry points: %s", ENTRY_POINT_GROUP, exc)
        eps = []
    for ep in eps:
        dist = getattr(getattr(ep, "dist", None), "name", None) or "?"
        source = f"entry point {ep.name} ({dist})"
        try:
            plugin = _validate(ep.load())
        except Exception as exc:
            logger.warning("Language plug-in %s failed to load: %s", ep.name, exc)
            infos.append(PluginInfo(None, ep.name, source, f"{type(exc).__name__}: {exc}"))
            continue
        if plugin.id in seen:
            infos.append(PluginInfo(None, plugin.id, source, f"duplicate id {plugin.id!r} (already registered)"))
            continue
        seen.add(plugin.id)
        infos.append(PluginInfo(plugin, plugin.id, source))
    return infos


def load_plugins() -> list[LanguagePlugin]:
    """The plug-ins that loaded, in registry order."""
    return [i.plugin for i in discover() if i.plugin is not None]


def get_plugin(plugin_id: str) -> LanguagePlugin | None:
    return next((p for p in load_plugins() if p.id == plugin_id), None)


def code_that_can_use(path: str) -> frozenset[str]:
    """The endings of the files whose code can use a definition of the file *path*: its own, and those of the languages that share code
    with its own."""
    suffix = PurePosixPath(path).suffix
    plugins = load_plugins()
    ids = {i for p in plugins if suffix in p.extensions for i in (p.id, *p.shares_code_with)}
    return frozenset({suffix}.union(*(p.extensions for p in plugins if p.id in ids)))


def runs_through_its_class(path: str, method: str) -> bool:
    """Whether the language of the file *path* itself calls a *method* of this name (a constructor): code names the class then."""
    plugin = next((p for p in load_plugins() if PurePosixPath(path).suffix in p.extensions), None)
    return isinstance(plugin, BaseLanguagePlugin) and plugin.runs_through_its_class(method)


def all_extensions(plugins: list[LanguagePlugin] | None = None) -> frozenset[str]:
    """Extensions any plug-in indexes (the files whose changes can change the graph)."""
    return frozenset(ext for p in (plugins if plugins is not None else load_plugins()) for ext in p.extensions)
