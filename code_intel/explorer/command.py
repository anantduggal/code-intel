"""`code-intel explore`: serve the graph on localhost and open the explorer (/explorer/) in a browser. `code-intel serve`: the same
server for agents, the MCP tools over HTTP.

``--changes``, ``--dead`` and ``--path`` open the page with that overlay drawn, through the same URL a person can share
(see ``overlay_fragment``).
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path
from urllib.parse import quote

import click
import uvicorn

STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_PORT = 8765
MAX_PORT_ATTEMPTS = 3
BUILD_HINT = "cd code_intel/explorer/frontend && npm ci && npm run build"


def overlay_fragment(changes: str | None = None, dead: bool = False, path: tuple[str, str] | None = None) -> str:
    """The page's URL fragment for one overlay, as src/lib/place.ts writes and reads it.

    ``#/?changes=<ref>`` (an empty ref: uncommitted work), ``#/?dead``, ``#/?path=<from>&to=<to>``; "" for none.
    A path's ends may be symbol names: the trace tool resolves them. Escaped like the page's ``enc``
    (encodeURIComponent, keeping ``/`` and ``:``), so ``origin/main...HEAD`` stays readable.
    """

    def enc(value: str) -> str:
        return quote(value, safe="/:!*'()")

    if changes is not None:
        return f"#/?changes={enc(changes)}"
    if dead:
        return "#/?dead"
    if path:
        return f"#/?path={enc(path[0])}&to={enc(path[1])}"
    return ""


def free_port(port: int) -> int | None:
    """The first of ``port`` .. ``port + MAX_PORT_ATTEMPTS - 1`` that is free on localhost, or None."""
    for candidate in range(port, port + MAX_PORT_ATTEMPTS):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    return candidate  # cannot probe (e.g. a sandbox): let the server report it
                click.echo(f"Port {candidate} in use, trying {candidate + 1}...")
                continue
        return candidate
    return None


@click.command()
@click.option("--port", default=DEFAULT_PORT, show_default=True, help="Port to listen on (the next ones are tried if busy)")
@click.option("--db", default=".code-intel/graph.db", show_default=True, help="Path to the graph database")
@click.option("--no-browser", is_flag=True, default=False, help="Print the URL without opening a browser")
@click.option(
    "--changes",
    "changes",
    default=None,
    is_flag=False,
    flag_value="",
    metavar="[REF]",
    help="Open with a diff's blast radius drawn: a ref or range (main...HEAD); alone, uncommitted work",
)
@click.option("--dead", is_flag=True, default=False, help="Open with the dead-code overlay drawn")
@click.option(
    "--repo",
    envvar="CODE_INTEL_REPO",
    default=None,
    help="Repository the changes overlay diffs (env CODE_INTEL_REPO; default: recorded at build time)",
)
@click.option(
    "--path",
    "path_ends",
    nargs=2,
    default=None,
    metavar="FROM TO",
    help="Open with the paths from FROM to TO drawn (symbol names or ids, as the trace tool takes them)",
)
def explore(
    port: int, db: str, no_browser: bool, changes: str | None, dead: bool, repo: str | None, path_ends: tuple[str, str] | None
) -> None:
    """Open the graph explorer: serve the graph on localhost and open /explorer/ in a browser."""
    from code_intel.cli import _validate_db
    from code_intel.explorer.app import create_serve_app
    from code_intel.freshness.ask import up_to_date

    if (changes is not None) + dead + bool(path_ends) > 1:
        raise click.UsageError("Pick one overlay: --changes, --dead or --path.")
    db_path = _validate_db(str(up_to_date(db, repo)))
    if not (STATIC_DIR / "index.html").exists():
        click.echo(f"Error: the explorer is not built ({STATIC_DIR} has no index.html). Build it: {BUILD_HINT}", err=True)
        sys.exit(1)
    actual_port = free_port(port)
    if actual_port is None:
        click.echo(f"Error: Could not find an available port after {MAX_PORT_ATTEMPTS} attempts.", err=True)
        sys.exit(1)

    url = f"http://localhost:{actual_port}/explorer/{overlay_fragment(changes, dead, path_ends)}"
    click.echo(f"Graph explorer: {url}\n  DB: {db_path}\nPress Ctrl+C to stop.")
    # The state path, not the resolved revision: the server then follows CURRENT and serves each new build without a
    # restart (a revision path would pin it to the graph it started on).
    app = create_serve_app(Path(db), repo_path=repo)
    if not no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=actual_port, log_level="warning")


_LOOPBACK_BINDS = frozenset({"127.0.0.1", "localhost", "::1"})


@click.command()
@click.option("--port", default=DEFAULT_PORT, show_default=True, help="Port to listen on")
@click.option("--host", default="127.0.0.1", show_default=True, help="Address to bind; widen (e.g. 0.0.0.0) explicitly")
@click.option(
    "--db", envvar="CODE_INTEL_DB", default=".code-intel/graph.db", show_default=True, help="Path to the graph database (env CODE_INTEL_DB)"
)
@click.option(
    "--repo",
    envvar="CODE_INTEL_REPO",
    default=None,
    help="Repository the graph was built from (env CODE_INTEL_REPO; default: recorded at build time)",
)
@click.option("--token", envvar="CODE_INTEL_TOKEN", default=None, help="Require 'Authorization: Bearer <token>' (env CODE_INTEL_TOKEN)")
@click.option("--allowed-host", "allowed_hosts", multiple=True, help="Extra Host header name to accept (repeatable)")
@click.option("--cors-origin", "cors_origins", multiple=True, help="Browser origin allowed by CORS (repeatable; default none)")
@click.option(
    "--review-context",
    envvar="CODE_INTEL_REVIEW_CONTEXT",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="A change's `code-intel review-context --all --format json`: every reply puts the places it flagged first, "
    "and the review_context tool answers from it (env CODE_INTEL_REVIEW_CONTEXT)",
)
@click.option("--verbose", is_flag=True, default=False, help="Show full request/response logging")
def serve(
    port: int,
    host: str,
    db: str,
    repo: str | None,
    token: str | None,
    allowed_hosts: tuple[str, ...],
    cors_origins: tuple[str, ...],
    review_context: str | None,
    verbose: bool,
) -> None:
    """Start the MCP server over HTTP (JSON-RPC transport), on localhost unless --host says otherwise."""
    from code_intel.cli import _validate_db
    from code_intel.explorer.app import create_serve_app  # fastapi and mcp take up to a second
    from code_intel.for_others import for_others
    from code_intel.freshness.ask import up_to_date
    from pipeline.fingerprint import resolve_repo_root

    db_path = _validate_db(str(up_to_date(db, repo)))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING)
    if review_context:  # read by every revision the server loads (code_intel.mcp.flagged)
        os.environ["CODE_INTEL_REVIEW_CONTEXT"] = str(Path(review_context).resolve())

    shown = "localhost" if host in _LOOPBACK_BINDS else host
    click.echo(
        f"Starting code-intel MCP server on {host}:{port}...\n"
        f"  DB:           {db_path}\n"
        f"  MCP endpoint: http://{shown}:{port}/mcp\n"
        f"  Health:       http://{shown}:{port}/health\n"
        "Press Ctrl+C to stop. Graphs published by `code-intel build` are picked up without a restart."
    )
    if host not in _LOOPBACK_BINDS:
        click.echo(
            f"WARNING: listening on {host}, not only this machine."
            + ("" if token else " No --token is set: anyone who can reach this port can read the code graph.")
            + " Clients must send a Host header named by --host or --allowed-host.",
            err=True,
        )

    # a name that is let in beside this machine's own is that of a tunnel: others ask there, though the address is a local one
    outside = host not in _LOOPBACK_BINDS or bool(set(allowed_hosts) - _LOOPBACK_BINDS)
    root = resolve_repo_root(Path(db), repo)
    others = for_others(root, db_path, "other machines are answered", search=True, named=Path(db)) if outside else contextlib.nullcontext()
    with others as handed:
        app = create_serve_app(
            handed.db if handed and handed.hidden else Path(db),
            verbose=verbose,
            host=host,
            allowed_hosts=allowed_hosts,
            cors_origins=cors_origins,
            token=token,
            repo_path=handed.repo if handed and handed.hidden else repo,
            now=handed.now if handed else up_to_date,
        )  # follows the published revision (hot reload)
        uvicorn.run(app, host=host, port=port, log_level="debug" if verbose else "warning")
