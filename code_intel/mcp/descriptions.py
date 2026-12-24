"""Descriptions of the core MCP tools.

The model reads these on every request, so they are short. Each opens with the question an agent is asking
("who calls X", "what breaks if I change X", "where is X defined"), because that is what it matches when it picks
a tool. Details an agent needs only after picking a tool go in the tool's output, not here.
"""

from __future__ import annotations

SEARCH_DESCRIPTION = 'Where is X defined or handled? Find code by name, error text or description. kinds e.g. ["Class"].'

EXPLAIN_DESCRIPTION = "How does X work? What is X? The way through a topic in the user's words: its functions in order, with their code."

CALLERS_DESCRIPTION = "Who calls X? All users in the graph, with code, and all other lines naming X; no grep needed. X: name or id."

#: The default surface has room for the ``direction`` argument (callers, callees or both) but not for prose about it;
#: the argument and its default ("callers") name it, and the reply says which way it walked.
IMPACT_DESCRIPTION = "What breaks if I change X? Dependents, then tests."

CONTEXT_DESCRIPTION = "Tell me about X, or X, Y, Z: code, callers, callees. include: heritage, types, processes, skills, all."

#: What a model needs to write most queries. The full schema (every kind and edge type) is in the reply to a query
#: that fails, and in repo://schema.
SQL_DESCRIPTION = (
    "Any other question about the code graph: one SELECT (SQLite) over CodeNode(id, name, file_path, start_line, kind: Class, "
    "Function, Method, File) and CodeRelation(source_id, target_id, type: CALLS, IMPORTS, DEFINES, EXTENDS)"
)
