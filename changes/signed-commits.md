Fixed

- `code-intel review` of a range of commits stopped with exit 2 when the commits are signed and git is set to show it
  (`log.showSignature`): git prints the check of the signature into what code-intel reads. Every git that a command or
  the MCP server starts now runs with that setting off; your own setting stays as it is.
