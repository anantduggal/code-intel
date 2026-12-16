"""Descriptions of the core MCP tools.

The model reads these on every request, so they are short. Each opens with the question an agent is asking
("who calls X", "what breaks if I change X", "where is X defined"), because that is what it matches when it picks
a tool. Details an agent needs only after picking a tool go in the tool's output, not here.
"""

from __future__ import annotations

SEARCH_DESCRIPTION = (
    "Where is X defined or handled? Find code by symbol name (`OrderService.place`), by a pasted error message or "
    "log line, or by describing it (\"where are discounts applied\"). Returns ranked symbols with file:line; an "
    "exact name ranks first. kinds filters node kinds, e.g. [\"Class\"]."
)

CALLERS_DESCRIPTION = (
    "Who calls X? Lists every direct caller of a function, method or class with file:line. X is a name "
    "(`apply_discount`, `Cart.add_item`) or an id from search. For callers of callers, use impact."
)

IMPACT_DESCRIPTION = (
    "What breaks if I change X? Everything that depends on X, directly or through other code, grouped into will "
    "break / likely affected / may need testing, with file:line. X is a name or an id from search; max_depth "
    "limits the hops."
)

CONTEXT_DESCRIPTION = (
    "Tell me about X: one symbol's signature, docstring, callers, callees, class hierarchy and module. X is a name "
    "or an id from search. include adds sections: processes, community, heritage, types, or all."
)


def cypher_description(schema: str) -> str:
    return (
        "Any other question about the code graph, as a read-only Cypher query (MATCH ... RETURN; no writes, no file "
        "access). Example: MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type = 'CALLS' AND "
        "b.name = 'checkout' RETURN a.name, a.file_path LIMIT 20\n" + schema
    )
