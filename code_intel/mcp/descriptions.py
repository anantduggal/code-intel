"""Descriptions of the core MCP tools.

The model reads these on every request, so they are short. Each opens with the question an agent is asking
("who calls X", "what breaks if I change X", "where is X defined"), because that is what it matches when it picks
a tool. Details an agent needs only after picking a tool go in the tool's output, not here.
"""

from __future__ import annotations

SEARCH_DESCRIPTION = 'Where is X defined or handled? Find code by name, error text or description. kinds e.g. ["Class"].'

CALLERS_DESCRIPTION = "Who calls X? Direct callers with file:line. X: a name (Cart.add_item) or an id."

#: The default surface has room for the ``direction`` argument (callers, callees or both) but not for prose about it;
#: the argument and its default ("callers") name it, and the reply says which way it walked.
IMPACT_DESCRIPTION = "What breaks if I change X? Dependents, then tests."

CONTEXT_DESCRIPTION = "Tell me about X: signature, docstring, callers, callees. include: heritage, types, processes, skills, all."

#: What a model needs to write most queries. The full schema (every kind and edge type) is in the reply to a query
#: that fails, and in repo://schema.
CYPHER_DESCRIPTION = (
    "Any other question about the code graph, as read-only Cypher over CodeNode(id, name, kind, file_path, "
    "start_line) and CodeRelation(type: CALLS, IMPORTS, DEFINES, EXTENDS). E.g. MATCH (a:CodeNode)-[:CodeRelation "
    "{type:'CALLS'}]->(b:CodeNode {name:'f'}) RETURN a.name, a.file_path"
)
