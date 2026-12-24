"""The MCP tool surface: six core tools by default, short trigger-phrase descriptions, names accepted for symbols."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp.types import CallToolResult

from code_intel.advanced import ADVANCED_TOOLS
from code_intel.db import SYMBOL_COLUMNS
from code_intel.mcp.surface import CORE_TOOLS, LONG_ANSWERS, OPTIONAL_TOOLS, compact_schema, enabled_tools
from code_intel.mcp.tools.context import CODE_ALONE
from code_intel.tests.mcp_fixture import build_mcp_db

#: Bytes of tools/list + instructions the default surface may use: about 425 tokens at the ~4.7 bytes/token
#: measured by eval/agent_ab (the 12-tool base surface was 16.8 KB, 3,581 tokens).
SURFACE_BUDGET_BYTES = 2000



def _content(out):
    """Content blocks of a call_tool reply: a CallToolResult (errors), or (content, structured) / content."""
    if isinstance(out, CallToolResult):
        return out.content
    return out[0] if isinstance(out, tuple) else out


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return build_mcp_db(tmp_path)


def _server(db: Path, monkeypatch, tools: str | None = None):
    from code_intel.explorer.app import create_mcp_server

    if tools is None:
        monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    else:
        monkeypatch.setenv("CODE_INTEL_TOOLS", tools)
    return create_mcp_server(db)


def _call(mcp, name: str, **args) -> str:
    out = asyncio.run(mcp.call_tool(name, args))
    return "".join(getattr(c, "text", "") for c in _content(out))


def _surface_bytes(mcp) -> int:
    tools = asyncio.run(mcp.list_tools())
    listing = json.dumps({"tools": [t.model_dump(by_alias=True, exclude_none=True, exclude={"meta"}) for t in tools]})  # as a model reads them
    return len(listing.encode()) + len((mcp.instructions or "").encode())


# -- which tools are served ------------------------------------------------------------------------------------

def test_default_surface_is_the_six_core_tools(db, monkeypatch):
    mcp = _server(db, monkeypatch)
    assert {t.name for t in asyncio.run(mcp.list_tools())} == set(CORE_TOOLS)
    # the instructions say when to reach for the tools; the descriptions say what each one does
    assert mcp.instructions and "grep" in mcp.instructions and len(mcp.instructions) < 120


def test_an_agent_sees_what_the_tools_are_for_before_it_searches_for_them(db, monkeypatch):
    """Claude Code shows of a tool without this mark no more than its name, and begins with grep."""
    told = {t.name: (t.meta or {}).get("anthropic/alwaysLoad") for t in asyncio.run(_server(db, monkeypatch, "core,dead_code").list_tools())}
    assert told == {**dict.fromkeys(CORE_TOOLS, True), "sql": None, "dead_code": None}


def test_a_tool_with_long_answers_says_so(db, monkeypatch):
    """Else Claude Code puts an answer over 50,000 characters into a file, and the agent has to open that."""
    told = {t.name: (t.meta or {}).get("anthropic/maxResultSizeChars") for t in asyncio.run(_server(db, monkeypatch).list_tools())}
    assert told["explain"] == LONG_ANSWERS["explain"] and (told["context"] or 0) > CODE_ALONE and told["callers"] is None


def test_extras_are_opt_in(db, monkeypatch):
    names = {t.name for t in asyncio.run(_server(db, monkeypatch, "core,dead_code").list_tools())}
    assert names == set(CORE_TOOLS) | {"dead_code"}
    names = {t.name for t in asyncio.run(_server(db, monkeypatch, "all").list_tools())}
    assert {"query", "detect_changes", "diff_impact", "dead_code", "coupling", "api_surface"} <= names


@pytest.mark.parametrize("setting", ["core,feature_flag", "feature_flag,search,explain,callers,impact,context,cypher"])
def test_a_setting_that_still_names_the_removed_flag_tool_does_no_harm(db, monkeypatch, setting):
    mcp = _server(db, monkeypatch, setting)
    assert {t.name for t in asyncio.run(mcp.list_tools())} == set(CORE_TOOLS)
    assert _call(mcp, "search", query="cart")


def test_unknown_tool_names_are_ignored():
    assert enabled_tools({"CODE_INTEL_TOOLS": "search,no_such_tool"}) == {"search"}
    assert enabled_tools({}) == set(CORE_TOOLS)


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ("core", set(CORE_TOOLS)),
        ("all", set(CORE_TOOLS + OPTIONAL_TOOLS)),
        ("advanced", set(ADVANCED_TOOLS)),
        ("advanced,search", set(ADVANCED_TOOLS) | {"search"}),
        (" core , dead_code ,, coupling ", set(CORE_TOOLS) | {"dead_code", "coupling"}),
        ("dead_code", {"dead_code"}),  # named tools alone: core is not added
    ],
)
def test_groups_and_names_add_up(setting, expected):
    assert enabled_tools({"CODE_INTEL_TOOLS": setting}) == expected


@pytest.mark.parametrize("setting", ["", "  ", " , ,, "])
def test_an_empty_setting_means_core(setting):
    assert enabled_tools({"CODE_INTEL_TOOLS": setting}) == set(CORE_TOOLS)


def test_an_unknown_name_is_logged_with_the_names_known(caplog):
    with caplog.at_level("WARNING", logger="code_intel.mcp.surface"):
        assert enabled_tools({"CODE_INTEL_TOOLS": "Core,nope"}) == frozenset()  # names are case-sensitive
    messages = sorted(r.getMessage() for r in caplog.records)
    assert len(messages) == 2
    assert all(", ".join(CORE_TOOLS + OPTIONAL_TOOLS) in m for m in messages)
    assert "unknown tool 'Core' ignored" in messages[0] and "unknown tool 'nope' ignored" in messages[1]


def test_no_mapping_reads_the_process_environment(monkeypatch):
    monkeypatch.setenv("CODE_INTEL_TOOLS", "dead_code")
    assert enabled_tools() == {"dead_code"}
    assert enabled_tools({}) == set(CORE_TOOLS)  # an empty mapping is a mapping: the process environment is not read
    monkeypatch.delenv("CODE_INTEL_TOOLS")
    assert enabled_tools() == set(CORE_TOOLS)


def test_the_tools_are_a_frozenset_and_two_groups_add_up():
    both = enabled_tools({"CODE_INTEL_TOOLS": "core,advanced"})  # neither group holds the other: none may replace one
    assert type(both) is frozenset and both == set(CORE_TOOLS) | set(ADVANCED_TOOLS)


def test_tool_names_are_case_sensitive_and_an_unknown_one_warns_once(caplog):
    with caplog.at_level("DEBUG"):
        assert enabled_tools({"CODE_INTEL_TOOLS": "Search,nope, nope"}) == frozenset()
    assert sorted((r.name, r.levelname, r.getMessage().split(" ignored")[0]) for r in caplog.records) == [
        ("code_intel.mcp.surface", "WARNING", "CODE_INTEL_TOOLS: unknown tool 'Search'"),
        ("code_intel.mcp.surface", "WARNING", "CODE_INTEL_TOOLS: unknown tool 'nope'"),
    ]


def test_default_surface_fits_its_budget(db, monkeypatch):
    small = _surface_bytes(_server(db, monkeypatch))
    full = _surface_bytes(_server(db, monkeypatch, "all"))
    assert small <= SURFACE_BUDGET_BYTES
    assert small * 2 < full


# -- descriptions ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("tool", "opening"),
    [
        ("search", "Where is X defined or handled?"),
        ("callers", "Who calls X?"),
        ("impact", "What breaks if I change X?"),
        ("context", "Tell me about X"),
        ("sql", "Any other question about the code graph"),
    ],
)
def test_descriptions_open_with_the_question_they_answer(db, monkeypatch, tool, opening):
    tools = {t.name: t for t in asyncio.run(_server(db, monkeypatch).list_tools())}
    desc = tools[tool].description or ""
    assert desc.startswith(opening)
    assert len(desc) <= (1200 if tool == "sql" else 450)  # sql carries the schema


# -- names resolve -------------------------------------------------------------------------------------------

def test_callers_by_name_lists_direct_callers_with_lines(db, monkeypatch):
    out = _call(_server(db, monkeypatch), "callers", symbol="checkout")
    assert "Callers of checkout [shop/checkout.py:3]: 2" in out
    assert "quick_checkout [shop/checkout.py:20]" in out
    assert "test_checkout [tests/test_checkout.py:5]" in out


def test_callers_accepts_full_ids_and_backticked_calls(db, monkeypatch):
    mcp = _server(db, monkeypatch)
    by_id = _call(mcp, "callers", symbol="shop/cart.py:apply_discount:Function")
    assert "checkout [shop/checkout.py:3]" in by_id
    assert _call(mcp, "callers", symbol="`apply_discount()`") == by_id


def test_an_ambiguous_name_lists_its_candidates(db, monkeypatch):
    out = _call(_server(db, monkeypatch), "context", symbol="save")
    assert "names 2 symbols" in out
    assert "shop/cart.py:Cart.save:Method" in out and "shop/orders.py:Order.save:Method" in out
    assert "**Kind:**" not in out


def test_an_unknown_name_points_to_search(db, monkeypatch):
    assert "No symbol named `no_such_fn`" in _call(_server(db, monkeypatch), "callers", symbol="no_such_fn")


def test_context_and_impact_take_names_and_answer_first(db, monkeypatch):
    mcp = _server(db, monkeypatch)
    ctx = _call(mcp, "context", symbol="checkout")
    assert "quick_checkout" in ctx and "apply_discount" in ctx  # callers and callees listed, not just counted
    imp = _call(mcp, "impact", symbol="apply_discount")
    assert "checkout" in imp and "quick_checkout" in imp


def test_search_rows_carry_file_and_line(db, monkeypatch):
    out = _call(_server(db, monkeypatch), "search", query="apply_discount")
    assert "apply_discount [shop/cart.py:10]" in out
    assert "Hybrid unavailable" not in out


def test_compact_schema_keeps_meaning():
    schema = {
        "title": "searchArguments", "type": "object", "required": ["query"],
        "properties": {
            "query": {"title": "Query", "type": "string"},
            "title": {"title": "Title", "type": "string"},  # a parameter named "title" stays
            "kinds": {"anyOf": [{"items": {"type": "string"}, "type": "array"}, {"type": "null"}], "default": None,
                      "title": "Kinds"},
            "top_k": {"default": 10, "title": "Top K", "type": "integer"},
        },
    }
    assert compact_schema(schema) == {
        "type": "object", "required": ["query"],
        "properties": {
            "query": {"type": "string"}, "title": {"type": "string"},
            "kinds": {"items": {"type": "string"}, "type": "array"}, "top_k": {"default": 10, "type": "integer"},
        },
    }


def test_compact_schema_keeps_key_order():
    """The listing is sent as JSON, so the order of keys is part of what clients see."""
    schema = {
        "description": "d",
        "title": "T",
        "anyOf": [{"type": "null"}, {"title": "I", "type": "integer"}],
        "default": None,
        "examples": [1],
    }
    assert json.dumps(compact_schema(schema)) == '{"description": "d", "examples": [1], "type": "integer"}'


@pytest.mark.parametrize("default", [3, 0, False, ""])
def test_compact_schema_drops_only_a_null_default(default):
    optional = {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": default}
    assert list(compact_schema(optional).items()) == [("default", default), ("type", "integer")]


def test_compact_schema_lets_the_optionals_own_keys_win_and_drops_its_null_default():
    schema = {"description": "outer", "anyOf": [{"description": "inner", "type": "string"}, {"type": "null"}]}
    assert list(compact_schema(schema).items()) == [("description", "inner"), ("type", "string")]
    assert compact_schema({"anyOf": [{"type": "integer", "default": None}, {"type": "null"}]}) == {"type": "integer"}


@pytest.mark.parametrize("name", ["properties", "$defs", "definitions"])
def test_compact_schema_reads_a_parameter_named_like_a_name_map_as_a_schema(name):
    schema = {"properties": {name: {"title": "P", "anyOf": [{"type": "object"}, {"type": "null"}], "default": None}}}
    assert compact_schema(schema) == {"properties": {name: {"type": "object"}}}


@pytest.mark.parametrize("any_of", ["ab", {"type": "null", "x": 1}, None])
def test_compact_schema_keeps_an_any_of_that_is_not_a_list(any_of):
    assert compact_schema({"anyOf": any_of}) == {"anyOf": any_of}


def test_compact_schema_takes_a_schema_nested_600_deep():
    """One stack frame per level: 600 levels stay well inside Python's default limit of 1,000."""
    schema: object = {"type": "string"}
    for _ in range(600):
        schema = {"title": "t", "items": schema}
    out = compact_schema(schema)
    for _ in range(600):
        out = out["items"]
    assert out == {"type": "string"}


@pytest.mark.parametrize(
    "any_of",
    [
        [{"type": "integer"}, {"type": "string"}],  # no null branch
        [{"type": "integer"}, {"type": "string"}, {"type": "null"}],  # more than one other branch
        [{"type": "null"}],  # a null branch alone
    ],
)
def test_compact_schema_keeps_any_other_any_of(any_of):
    assert compact_schema({"anyOf": any_of, "default": None}) == {"anyOf": any_of, "default": None}


def test_compact_schema_keeps_names_in_name_maps_and_compacts_everywhere_else():
    schema = {
        "$defs": {"title": {"title": "X", "type": "string"}},
        "definitions": {"title": {"title": "Item", "type": "object"}},
        "items": [{"title": "t", "type": "string"}, "plain"],
        "properties": [{"title": "not a name map"}],  # a list is not a map of names
        "x": {"title": {"title": "nested"}},  # outside a name map, a "title" key goes
    }
    assert compact_schema(schema) == {
        "$defs": {"title": {"type": "string"}},
        "definitions": {"title": {"type": "object"}},
        "items": [{"type": "string"}, "plain"],
        "properties": [{}],
        "x": {},
    }


@pytest.mark.parametrize("value", [None, 0, 3, "", "title", False, True, []])
def test_compact_schema_returns_what_is_not_a_schema_as_is(value):
    assert compact_schema(value) == value and type(compact_schema(value)) is type(value)


def test_compact_schema_leaves_its_input_alone():
    schema = {"title": "A", "properties": {"q": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}}}
    before = json.dumps(schema)
    compact_schema(schema)
    assert json.dumps(schema) == before


def test_compacted_tools_still_take_null_and_omitted_optionals(db, monkeypatch):
    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    mcp = _server(db, monkeypatch)
    for args in ({"query": "checkout", "kinds": None}, {"query": "checkout"}, {"query": "checkout", "kinds": ["Function"]}):
        assert "checkout" in _call(mcp, "search", **args)


def test_a_failed_query_gets_the_full_schema(db, monkeypatch):
    monkeypatch.delenv("CODE_INTEL_TOOLS", raising=False)
    out = asyncio.run(_server(db, monkeypatch).call_tool("sql", {"query": "SELECT 1 FROM Nope"}))
    text = "".join(c.text for c in out.content)
    assert out.isError and "kind: " in text and "type: " in text and "USES_TYPE" in text
    assert f"CodeNode({SYMBOL_COLUMNS})" in text
