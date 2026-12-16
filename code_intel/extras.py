"""Optional extras: lazy imports for vendor integrations.

The core install (build, serve, the structural MCP tools and BM25 search) needs no vendor SDK.
Vendor-backed features import their SDK through :func:`require`, which raises a
:class:`MissingExtraError` that names the extra to install.

Extras (see ``[project.optional-dependencies]`` in ``pyproject.toml``):

- ``embeddings``: semantic search with Gemini embeddings (``google-genai``)
- ``synthesis``: feature-doc synthesis with Claude (``anthropic``)
- ``intent``: intent and feature vector store (``pinecone``) plus document enrichment (``notion-client``)
- ``all``: every extra above
"""

from __future__ import annotations

import importlib
import importlib.util
from types import ModuleType

EXTRA_MODULES: dict[str, tuple[str, ...]] = {
    "embeddings": ("google.genai",),
    "synthesis": ("anthropic",),
    "intent": ("pinecone", "notion_client"),
}


class MissingExtraError(ImportError):
    """Raised when a feature needs an optional extra that is not installed."""

    def __init__(self, extra: str, module: str) -> None:
        self.extra = extra
        self.module = module
        super().__init__(f"this feature needs the optional '{extra}' extra: pip install 'code-intel[{extra}]'")


def require(extra: str, module: str) -> ModuleType:
    """Import *module* for *extra*, or raise :class:`MissingExtraError`."""
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise MissingExtraError(extra, module) from exc


def has_module(module: str) -> bool:
    """Return True if *module* can be imported, without importing it."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def has_extra(extra: str) -> bool:
    """Return True if *extra* is a known extra and every one of its modules is importable."""
    modules = EXTRA_MODULES.get(extra)
    return bool(modules) and all(has_module(m) for m in modules)
