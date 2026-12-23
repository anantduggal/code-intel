# Serving the graph

## Stdio, for one agent

```bash
python -P -m code_intel.mcp.server --db .code-intel/graph.db
```

This is what an MCP client starts itself (see the [Quickstart](quickstart.md)). The graph is opened read-only.
How either server finds its graph and the repository it was built from (`--db`, `CODE_INTEL_DB`, `--repo`,
`CODE_INTEL_REPO`, the build manifest): [Pointing the server at a graph](serve-config.md).

## HTTP, for a team

```bash
export CODE_INTEL_TOKEN=$(openssl rand -hex 24)
code-intel serve --db .code-intel/graph.db --port 8765
```

Clients connect to `http://localhost:8765/mcp` with the header `Authorization: Bearer $CODE_INTEL_TOKEN`;
`/health` answers without the MCP handshake.

To share it through a tunnel (ngrok or similar), name the public hostname so its `Host` header is accepted:

```bash
code-intel serve --db .code-intel/graph.db --port 8765 --allowed-host <your-subdomain>.ngrok-free.app
```

**Defaults of `serve`:**
- It binds `127.0.0.1`. Pass `--host` to widen it; it warns when you do.
- It accepts only loopback `Host` headers plus `--host` / `--allowed-host`, which blocks DNS rebinding.
- CORS is off unless you pass `--cors-origin`.
- `--token` (or `CODE_INTEL_TOKEN`) requires a bearer token on every request.
- The graph is opened read-only.
- The `cypher` tool accepts only reading clauses: no `LOAD FROM`, `COPY`, `CALL`, writes or extensions.

Restart the server after a full `code-intel build` to pick up the new graph.

The HTTP server also serves the 3D [graph explorer](explorer.md) at `/explorer/`. `code-intel explore` opens it
on localhost in one step.
