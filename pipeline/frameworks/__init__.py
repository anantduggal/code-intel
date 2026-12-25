"""Framework plug-in registry: the built-ins plus any registered under the ``code_intel.frameworks`` entry point.

A framework plug-in (``pipeline/frameworks/base.py``) declares what a framework calls on the code's behalf:
routes (Endpoint nodes + ROUTES_TO edges) and alive roots for dead-code detection. An out-of-tree package
declares, in its ``pyproject.toml``::

    [project.entry-points."code_intel.frameworks"]
    myframework = "my_package:MyFrameworkPlugin"

``.code-intel.toml`` picks plug-ins and adds a team's own conventions (``config_plugin.py``)::

    [frameworks]
    enabled = ["django", "celery"]   # default: every plug-in
    disabled = ["flask"]

A plug-in that fails to load is skipped with a warning; it never breaks a build.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pipeline.frameworks.base import AliveBase, AliveFunctions, BaseFrameworkPlugin, EndpointHit, FrameworkPlugin
from pipeline.plug_ins import declared

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "code_intel.frameworks"

__all__ = [
    "ENTRY_POINT_GROUP",
    "AliveBase",
    "AliveFunctions",
    "BaseFrameworkPlugin",
    "EndpointHit",
    "FrameworkInfo",
    "FrameworkPlugin",
    "discover",
    "load_frameworks",
]


@dataclass(frozen=True)
class FrameworkInfo:
    plugin: FrameworkPlugin | None
    id: str
    source: str  # "builtin" or "entry point <name> (<dist>)"
    error: str | None = None


def _builtins() -> list[FrameworkPlugin]:
    from pipeline.frameworks.python_django import DjangoPlugin
    from pipeline.frameworks.python_mkdocs import MkDocsPlugin
    from pipeline.frameworks.python_more import (
        CliPlugin,
        MigrationsPlugin,
        ModelLibrariesPlugin,
        PythonCorePlugin,
        RayPlugin,
        TaskQueuePlugin,
        TemporalPlugin,
        TestRunnerPlugin,
    )
    from pipeline.frameworks.python_starlette import StarlettePlugin
    from pipeline.frameworks.python_web import FastAPIPlugin, FlaskPlugin
    from pipeline.frameworks.settings_paths import SettingsPathsPlugin
    from pipeline.frameworks.ts_express import ExpressPlugin
    from pipeline.frameworks.ts_mdx import MdxPlugin
    from pipeline.frameworks.ts_nest import NestPlugin
    from pipeline.frameworks.ts_next import NextPlugin
    from pipeline.frameworks.ts_storybook import StorybookPlugin

    return [
        FastAPIPlugin(),
        FlaskPlugin(),
        StarlettePlugin(),
        DjangoPlugin(),
        TemporalPlugin(),
        CliPlugin(),
        RayPlugin(),
        TestRunnerPlugin(),
        PythonCorePlugin(),
        TaskQueuePlugin(),
        MigrationsPlugin(),
        ModelLibrariesPlugin(),
        MkDocsPlugin(),
        ExpressPlugin(),
        NestPlugin(),
        NextPlugin(),
        StorybookPlugin(),
        MdxPlugin(),
        SettingsPathsPlugin(),
    ]


def _validate(obj: object) -> FrameworkPlugin:
    plugin = obj() if isinstance(obj, type) else obj
    missing = [m for m in ("id", "languages", "endpoints", "alive", "decorator_rules", "applies") if not hasattr(plugin, m)]
    if missing:
        raise TypeError(f"not a framework plug-in (missing {', '.join(missing)})")
    if not isinstance(plugin.id, str) or not plugin.id:
        raise TypeError("plug-in id must be a non-empty string")
    return plugin  # type: ignore[return-value]


_DISCOVERED: list[FrameworkInfo] | None = None


def discover(refresh: bool = False) -> list[FrameworkInfo]:
    """Every plug-in: built-ins first, then entry points in name order. A later duplicate id is rejected."""
    global _DISCOVERED
    if _DISCOVERED is not None and not refresh:
        return _DISCOVERED
    infos = [FrameworkInfo(p, p.id, "builtin") for p in _builtins()]
    seen = {i.id for i in infos} | {"config"}
    try:
        eps = declared(ENTRY_POINT_GROUP)
    except Exception as exc:  # pragma: no cover - broken environment metadata
        logger.warning("Could not list %s entry points: %s", ENTRY_POINT_GROUP, exc)
        eps = []
    for ep in eps:
        dist = getattr(getattr(ep, "dist", None), "name", None) or "?"
        source = f"entry point {ep.name} ({dist})"
        try:
            plugin = _validate(ep.load())
        except Exception as exc:
            logger.warning("Framework plug-in %s failed to load: %s", ep.name, exc)
            infos.append(FrameworkInfo(None, ep.name, source, f"{type(exc).__name__}: {exc}"))
            continue
        if plugin.id in seen:
            infos.append(FrameworkInfo(None, plugin.id, source, f"duplicate id {plugin.id!r} (already registered)"))
            continue
        seen.add(plugin.id)
        infos.append(FrameworkInfo(plugin, plugin.id, source))
    _DISCOVERED = infos
    return infos


def load_frameworks(sections: Mapping[str, Mapping[str, Any]] | None = None) -> list[FrameworkPlugin]:
    """The plug-ins a build uses, in registry order, after ``[frameworks] enabled/disabled``; the config plug-in last."""
    from pipeline.frameworks.config_plugin import ConfigPlugin

    sections = sections or {}
    fw = sections.get("frameworks", {}) or {}
    enabled = set(fw.get("enabled") or ())
    disabled = set(fw.get("disabled") or ())
    out = [
        i.plugin for i in discover()
        if i.plugin is not None and (not enabled or i.id in enabled) and i.id not in disabled
    ]
    out.append(ConfigPlugin(sections))
    return out
