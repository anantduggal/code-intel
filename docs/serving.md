# Serving the graph

## Stdio, for one agent

```bash
code-intel setup
```

An MCP client starts this server itself; `setup` tells Claude Code, Codex and Cursor how (see the [Quickstart](quickstart.md)). It writes
the full path of the Python that code-intel is installed in, because a plain `python` is often another one, or none:

```json
"command": "/home/you/.local/share/uv/tools/code-intel/bin/python",
"args": ["-P", "-m", "code_intel.mcp.server", "--db", ".code-intel/graph.db"]
```

The server's instructions say which tool answers what, and that this holds over the text that an earlier version wrote into the project. So
these rules need no second `setup` after an upgrade, and the server writes nothing into your files. When you run `code-intel build` or
`code-intel setup` yourself, what an earlier version wrote is brought to today's form, and the output names each file; a build in CI leaves
them alone. An agent that gets no instructions of a server, as a subagent of Claude Code, reads the same from `code-intel rules`.
The agent runs `code-intel` by its name, so it has to be on the path. Who still has an older code-intel does not have this command: upgrade
together where the rules are in git.

Any other client takes the same `command` and `args`, with the full path of the graph, and the same name, `codeintel`: the review's
agents look for the tools under it. The graph is opened read-only.

The process that the client starts keeps the connection, and the server runs behind it, as its child (macOS and Linux). So an upgrade of
code-intel reaches a window that is open: before a question is handed on, the installed program is compared with the one that the server was
started with (`RECORD` and `direct_url.json` of the package, 0.2 ms). If it is another one, a new server is started beside the old one and gets
the same handshake; once it has answered, it gets the questions. The old one ends when the new one has answered a call of a tool and it has none
left itself. If the new one does not start within 20 seconds, or ends before it has answered a call, the old one goes on until something else is
installed. A server that dies leaves its questions to the program that is installed by then, if that is another one. A client is told when the list of tools is another one; Codex does not listen to that, and sees a new tool at its next start.
The server's instructions come with the first handshake only: a window that is open keeps the old ones until `/mcp` or a new window.
`code-intel serve` is not renewed: start it again after an upgrade.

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
- The `sql` tool can only read the graph: SQLite itself refuses every other action. A question
  runs in a process of its own, which ends after 10 seconds, or when SQLite needs more than 256 MB of memory in it, or a file
  of more than 1 GB for sorting. The server answers others meanwhile.
- With `--host` or `--allowed-host` others ask, too. If you hide a change of a file from git (`git update-index --skip-worktree` or
  `--assume-unchanged`), they are answered from git's version of it, on a second graph that follows your code. A change that you hide while
  the server runs ends its answers until you start it again. In a sparse checkout git takes `--skip-worktree` off a file that lies on the
  disk, so the change is not hidden: use `--assume-unchanged` there. One way is still open: beside a language whose update takes long (Rust, for
  example), what a hidden change of `pyproject.toml` says of scripts can reach them.

Restart the server after a full `code-intel build` to pick up the new graph.

The HTTP server also serves the [graph explorer](explorer.md) at `/explorer/`. `code-intel explore` opens it
on localhost in one step.
