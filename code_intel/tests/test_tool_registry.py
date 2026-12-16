"""The tools a server registers, the surface lists and the docs agree, with and without optional vendors."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from code_intel.advanced import ADVANCED_TOOLS
from code_intel.mcp.surface import CORE_TOOLS, OPTIONAL_TOOLS
from code_intel.tests.mcp_fixture import build_mcp_db, release_databases  # noqa: F401

README = Path(__file__).resolve().parents[2] / "README.md"
#: Registered only with the 'intent' extra and PINECONE_API_KEY.
VENDOR_TOOLS = {"query_intent", "link_doc", "query_feature"}

pytestmark = pytest.mark.usefixtures("release_databases")


def _registered(db: Path) -> set[str]:
    from code_intel.explorer.app import create_mcp_server

    return {t.name for t in asyncio.run(create_mcp_server(db).list_tools())}


def test_core_and_optional_do_not_overlap():
    assert not set(CORE_TOOLS) & set(OPTIONAL_TOOLS)


def test_all_without_vendors_registers_every_tool_but_the_vendor_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_TOOLS", "all")
    monkeypatch.delenv("PINECONE_API_KEY", raising=False)
    assert VENDOR_TOOLS <= set(OPTIONAL_TOOLS)
    assert _registered(build_mcp_db(tmp_path)) == (set(CORE_TOOLS) | set(OPTIONAL_TOOLS)) - VENDOR_TOOLS


def test_default_registers_exactly_core(tmp_path, monkeypatch):
    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    assert _registered(build_mcp_db(tmp_path)) == set(CORE_TOOLS)


def test_vendor_tools_register_when_their_vendor_is_there(tmp_path, monkeypatch):
    import code_intel.explorer.app as app
    import code_intel.synthesis.store as feature_store

    intent_store = pytest.importorskip("code_intel.intent.store")

    class _Store:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setenv("CODE_INTEL_TOOLS", "all")
    monkeypatch.setattr(app, "_intent_tools_status", lambda: (True, ""))
    monkeypatch.setattr(intent_store, "IntentStore", _Store)
    monkeypatch.setattr(feature_store, "FeatureStore", _Store)
    assert _registered(build_mcp_db(tmp_path)) == set(CORE_TOOLS) | set(OPTIONAL_TOOLS)


def test_readme_documents_every_tool_and_no_others():
    # The advanced tools (trace, span, ...) each have their own page, docs/<tool>.md, and the README may list them
    # too. Only the docs lane edits the README, so a new advanced tool must not need a README change to pass.
    text = README.read_text()
    section = text[text.index("## MCP server"):]
    section = section[: section.index("\n## ", 4)]
    listed = set(re.findall(r"^\| `([a-z_]+)` \|", section, flags=re.MULTILINE))
    assert set(CORE_TOOLS) | (set(OPTIONAL_TOOLS) - set(ADVANCED_TOOLS)) <= listed <= set(CORE_TOOLS) | set(OPTIONAL_TOOLS)


def test_every_advanced_tool_has_a_docs_page():
    docs = README.parent / "docs"
    missing = [name for name in ADVANCED_TOOLS if not (docs / f"{name.replace('_', '-')}.md").is_file()]
    assert not missing, f"advanced tools without a docs/<tool>.md page: {missing}"
