Fixed

- **Claude Code knows from the start what code-intel is for.** It showed the model only the names of our tools until it searched for them, so a
  question about the code began with `grep` and `sed`. `search`, `callers`, `impact` and `context` are there from the start now, with what
  each is for. Nothing has to be set up again. To have them deferred as before, set `"alwaysLoad": false` for the server in
  `.mcp.json` (Claude Code 2.1.287 or later).
