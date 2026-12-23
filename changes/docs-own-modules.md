Changed

- The docs start the stdio server with `python -P -m code_intel.mcp.server`, as `code-intel setup` does: with `-P` Python
  does not look for modules in the current folder first. If you registered the server by hand, add `-P` there too.
