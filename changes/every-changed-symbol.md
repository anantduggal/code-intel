Fixed
- **`diff-impact` and the pull request report follow every changed symbol.** The MCP tool and the explorer looked for the
  dependents of the 25 most called ones, the report for those of 150, and of the tests to run likewise. What depends on a
  changed symbol is now read once for the whole diff, so all of them are followed. The full answer over MCP names each
  affected symbol once, with counts for each changed one, instead of the same rows again under every change.
