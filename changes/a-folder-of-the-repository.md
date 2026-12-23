Changed

- **Every command works in any folder of a repository, on the graph of the repository it is about.** Typed below the top, `code-intel build`
  said that this is no git repository, and every question found no graph. Now the repository is the nearest `.code-intel.toml` that lists
  some, else git's, and a file that is typed is the one that lies there: `dead routes.py`, `impact ../cart.py`. And `--repo OTHER` without
  `--db` means OTHER's own graph, wherever you stand: `build --repo OTHER` wrote it into the folder it was typed in, over the graph of
  another repository, which then answered with OTHER's code. A graph that was built that way has to be built once more; the commands and the
  MCP server no longer answer from it, they name both repositories and say what to type. The servers and `explore`, which read
  `CODE_INTEL_REPO`, take that repository's graph for it. `--db` is taken as it is typed.
