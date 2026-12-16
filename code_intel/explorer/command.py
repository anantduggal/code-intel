"""`code-intel explore`: serve the graph on localhost and open the 3D explorer (/explorer/) in a browser.

Registered on the CLI group by ``register`` (one call at the end of code_intel/cli.py). ``--changes``, ``--dead``
and ``--path`` open the page with that overlay drawn, through the same URL a person can share (see ``overlay_fragment``).
"""

from __future__ import annotations

import errno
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
    """The page's URL fragment for one overlay, as src/lib/hash.ts writes and reads it.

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
@click.option("--db", default=".code-intel/graph.db", show_default=True, help="Path to KuzuDB database")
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
    """Open the 3D graph explorer: serve the graph on localhost and open /explorer/ in a browser."""
    from code_intel.cli import _validate_db
    from code_intel.explorer.app import create_serve_app

    if (changes is not None) + dead + bool(path_ends) > 1:
        raise click.UsageError("Pick one overlay: --changes, --dead or --path.")
    db_path = _validate_db(db)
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


def register(group: click.Group) -> None:
    """Install ``explore`` on the CLI group (cli.py calls this once; the command lives here, next to its page)."""
    group.add_command(explore)
