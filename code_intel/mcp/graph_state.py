"""Hot reload: a long-running server follows the published graph revision.

``code-intel build`` publishes each graph as a new revision and points ``<state>/CURRENT`` at it
(:mod:`code_intel.freshness.revisions`). A server built on :class:`GraphFollower` checks CURRENT
on every request, with one ``stat`` call, and when it has moved loads the new revision: it opens
the database read-only, loads the search indexes and registers the tools against them. Then it
swaps the loaded state in as one reference. Requests already running keep the state they
started with, and the old revision is closed when the last of them drops it. If the new
revision cannot be loaded, the server keeps serving the old one and does not retry that
revision.

A watcher thread (:meth:`GraphFollower.watch`) runs the same check every 50 ms, so a new revision
is loaded as soon as it is published, not by the first request after it: that request finds it
loaded. A request that arrives while the load runs waits for it, as before, so an agent that
builds and then asks still gets the new revision's answer.

A server opened on a legacy layout (no CURRENT) serves it as before, and moves to the first
revision a build publishes.
"""

from __future__ import annotations

import logging
import os
import threading
import weakref
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from code_intel.db import KuzuAdapter
from code_intel.freshness.revisions import CURRENT_FILE, RevisionStore, resolve_graph, state_of

logger = logging.getLogger(__name__)


@dataclass
class GraphState:
    """One loaded revision: its database, read-only adapter and the tools bound to them."""

    db_path: Path
    rev: str | None
    adapter: KuzuAdapter
    mcp: FastMCP
    _extras: dict[str, Any] = field(default_factory=dict)

    def cached(self, key: str, make: Callable[[], Any]) -> Any:
        """Build a per-revision value once (e.g. the REST bridge's search engine)."""
        if key not in self._extras:
            self._extras[key] = make()
        return self._extras[key]


class GraphFollower:
    """Load ``db`` (a state directory's graph path) and reload it whenever CURRENT moves."""

    def __init__(self, db: str | Path, load: Callable[[Path, str | None], GraphState]) -> None:
        self.db = Path(db)
        self._store = RevisionStore(state_of(self.db))
        self._current_file = self._store.state_dir / CURRENT_FILE
        self._load = load
        self._lock = threading.Lock()
        self._key: tuple[int, int, int] | None = None
        self._state: GraphState | None = None
        self.reloads = 0

    def _current_key(self) -> tuple[int, int, int] | None:
        try:
            st = os.stat(self._current_file)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_ino, st.st_size)

    def get(self) -> GraphState:
        """The state for the current revision, reloading first if CURRENT moved."""
        key = self._current_key()
        state = self._state
        if state is not None and key == self._key:
            return state
        with self._lock:
            if self._state is not None and key == self._key:
                return self._state
            current = self._store.current()
            path = resolve_graph(self.db)
            try:
                new = self._load(path, current.rev if current else None)
            except Exception:
                if self._state is None:
                    raise
                logger.warning("Could not load graph revision %s; still serving %s", path, self._state.rev, exc_info=True)
                self._key = key  # don't retry this revision on every request
                return self._state
            if self._state is not None:
                self.reloads += 1
                logger.info("Graph revision %s -> %s", self._state.rev, new.rev)
            self._state, self._key = new, key
            return new

    def watch(self, interval: float = 0.05) -> threading.Event:
        """Check CURRENT every ``interval`` seconds on a daemon thread and load a new revision as soon as it appears.

        Returns the event that stops the watcher. The thread holds the follower weakly and ends when the follower
        is collected. If it ever stops on an unexpected error, requests still reload on their own, as without it.
        """
        stop = threading.Event()
        ref = weakref.ref(self)

        def run() -> None:
            while not stop.wait(interval):
                follower = ref()
                if follower is None:
                    return
                follower.get()
                del follower  # hold the follower only while checking

        threading.Thread(target=run, name=f"graph-watch {self.db}", daemon=True).start()
        return stop


class FollowingFastMCP(FastMCP):
    """A FastMCP server whose tools, resources and prompts come from the follower's current state."""

    def __init__(self, follower: GraphFollower, **settings: Any) -> None:
        super().__init__(**settings)
        self.graph_follower = follower

    async def list_tools(self) -> list[Any]:
        return await self.graph_follower.get().mcp.list_tools()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Sequence[Any] | dict[str, Any]:
        return await self.graph_follower.get().mcp.call_tool(name, arguments)

    async def list_resources(self) -> list[Any]:
        return await self.graph_follower.get().mcp.list_resources()

    async def list_resource_templates(self) -> list[Any]:
        return await self.graph_follower.get().mcp.list_resource_templates()

    async def read_resource(self, uri: Any) -> Iterable[Any]:
        return await self.graph_follower.get().mcp.read_resource(uri)

    async def list_prompts(self) -> list[Any]:
        return await self.graph_follower.get().mcp.list_prompts()

    async def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        return await self.graph_follower.get().mcp.get_prompt(name, arguments)
