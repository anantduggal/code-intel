"""code_intel.mcp.tools -- MCP tool implementations for the code-intelligence engine.

Each tool module exports a pure formatting function that accepts search/graph
results and returns structured markdown.  The ``register_tools()`` function in
``code_intel.explorer.app`` wires these into FastMCP as thin async decorators.
"""
