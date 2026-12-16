"""`code-intel explore`: serve the graph on localhost and open the 3D explorer (/explorer/) in a browser.

Registered on the CLI group by ``register`` (one call at the end of code_intel/cli.py). It replaces the old
static-only placeholder of the same name, which served the frontend without the /api/mcp bridge it needs.
"""

from __future__ import annotations

import errno
import socket
import sys
import threading
import webbrowser
from pathlib import Path

import click
import uvicorn

STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_PORT = 8765
MAX_PORT_ATTEMPTS = 3
BUILD_HINT = "cd code_intel/explorer/frontend && npm ci && npm run build"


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
@click.option("--db", default=".code-intel/graph.db", show_default=True, help="Path to KuzuDB database")
@click.option("--no-browser", is_flag=True, default=False, help="Print the URL without opening a browser")
def explore(port: int, db: str, no_browser: bool) -> None:
    """Open the 3D graph explorer: serve the graph on localhost and open /explorer/ in a browser."""
    from code_intel.cli import _validate_db
    from code_intel.explorer.app import create_serve_app

    db_path = _validate_db(db)
    if not (STATIC_DIR / "index.html").exists():
        click.echo(f"Error: the explorer is not built ({STATIC_DIR} has no index.html). Build it: {BUILD_HINT}", err=True)
        sys.exit(1)
    actual_port = free_port(port)
    if actual_port is None:
        click.echo(f"Error: Could not find an available port after {MAX_PORT_ATTEMPTS} attempts.", err=True)
        sys.exit(1)

    url = f"http://localhost:{actual_port}/explorer/"
    click.echo(f"Graph explorer: {url}\n  DB: {db_path}\nPress Ctrl+C to stop.")
    # The state path, not the resolved revision: the server then follows CURRENT and serves each new build without a
    # restart (a revision path would pin it to the graph it started on).
    app = create_serve_app(Path(db))
    if not no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=actual_port, log_level="warning")


def register(group: click.Group) -> None:
    """Install ``explore`` on the CLI group, replacing the placeholder defined inline in cli.py."""
    group.add_command(explore)
