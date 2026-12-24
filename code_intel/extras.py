"""Optional extras: lazy imports for vendor integrations.

The core install (build, serve, the structural MCP tools and BM25 search) needs no vendor SDK.
Vendor-backed features import their SDK through :func:`require`, which raises a
:class:`MissingExtraError` that names the extra to install.

Extras (see ``[project.optional-dependencies]`` in ``pyproject.toml``):

- ``embeddings``: semantic search with Gemini embeddings (``google-genai``)
- ``synthesis``: feature-doc synthesis with Claude (``anthropic``)
- ``intent``: intent and feature vector store (``pinecone``) plus document enrichment (``notion-client``)
- ``all``: every extra above

Search on this machine is a package of its own, :data:`LOCAL_SEARCH`. :func:`how_to_add` gives the command for either.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qsl

REPOSITORY = "git+https://github.com/anantduggal/code-intel"
LOCAL_SEARCH = "fastembed>=0.10,<0.11"

EXTRA_MODULES: dict[str, tuple[str, ...]] = {
    "embeddings": ("google.genai",),
    "synthesis": ("anthropic",),
    "intent": ("pinecone", "notion_client"),
}
EXTRA_PACKAGES: dict[str, tuple[str, ...]] = {  # as pyproject.toml has them
    "embeddings": ("google-genai>=1.0",),
    "synthesis": ("anthropic>=0.40",),
    "intent": ("pinecone>=5.0", "notion-client>=2.0"),
}


def how_to_add(*packages: str) -> str:
    """The command that adds *packages* to the environment that code-intel runs in. The user's ``pip`` may belong to another.

    code-intel is installed from its repository, not by its bare name. Nor does the command hand pip the repository, which
    would replace the user's checkout or version with the newest one.
    """
    receipt = Path(sys.prefix) / "uv-receipt.toml"
    if receipt.is_file():  # made by `uv tool install`
        return _uv_tool_again(tomllib.loads(receipt.read_text(encoding="utf-8"))["tool"], packages)
    python = f'"{sys.executable}"' if " " in sys.executable else sys.executable
    install = f"{python} -m pip install" if has_module("pip") else f"uv pip install --python {python}"
    return " ".join([install, *(f'"{p}"' for p in packages)])


def _uv_tool_again(tool: dict[str, Any], packages: tuple[str, ...]) -> str:
    """The installation that uv's receipt describes, with *packages* added. uv drops what the new command does not name, so
    where the receipt has more than we can repeat (an index, constraints), the user's own command is asked for. So it is
    where an address can hold a password: uv keeps it as it was typed, and this text goes to logs and to a model."""
    added = [f'--with "{p}"' for p in packages]
    if tool.keys() - {"requirements", "python", "entrypoints"} or any(
        r.keys() - _SOURCES or "@" in r.get("git", "") for r in tool["requirements"]
    ):
        return f"repeat the `uv tool install` command of this installation, with --force and {' '.join(added)} added"
    own, kept = "", []
    for r in tool["requirements"]:
        if r["name"] == "code-intel":
            here = r if r.keys() & {"git", "path", "directory", "editable"} else {**r, "git": REPOSITORY.removeprefix("git+")}
            own = f'-e "{_typed(r)}"' if "editable" in r else f'"{_typed(here)}"'
        else:
            kept.append(f'--with-editable "{_typed(r)}"' if "editable" in r else f'--with "{_typed(r)}"')
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    return " ".join(["uv tool install --force --python", python, *dict.fromkeys([*kept, *added]), own])


_SOURCES = {"name", "extras", "marker", "specifier", "git", "path", "directory", "editable"}  # no "url": a signed one is a password


def _typed(requirement: dict[str, Any]) -> str:
    """One requirement of the receipt as a command line has it: ``{name = "x", git = "https://y?rev=v1"}`` is ``x @ git+https://y@v1``,
    and an editable one is its folder."""
    extras = f"[{','.join(requirement['extras'])}]" if requirement.get("extras") else ""
    marker = f" ; {requirement['marker']}" if requirement.get("marker") else ""
    if "editable" in requirement:
        return f"{requirement['editable']}{extras}{marker}"
    where = requirement.get("specifier", "")
    if git := requirement.get("git"):
        url, _, query = git.partition("#")[0].partition("?")
        asked = dict(parse_qsl(query))
        ref = asked.get("rev") or asked.get("tag") or asked.get("branch")
        where = f" @ git+{url}" + (f"@{ref}" if ref else "") + (f"#subdirectory={asked['subdirectory']}" if "subdirectory" in asked else "")
    elif local := requirement.get("directory") or requirement.get("path"):
        where = f" @ {Path(local).as_uri()}"
    return f"{requirement['name']}{extras}{where}{marker}"


class MissingExtraError(ImportError):
    """Raised when a feature needs an optional extra that is not installed."""

    def __init__(self, extra: str, module: str) -> None:
        self.extra = extra
        self.module = module
        super().__init__(f"this feature needs the optional '{extra}' extra: {how_to_add(*EXTRA_PACKAGES[extra])}")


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
