"""A long-running server answers for the code as it is, and follows the graph revisions that others publish.

Every request that asks the graph (:meth:`GraphFollower.ask`) first has it brought up to date with the files
(:mod:`code_intel.freshness.ask`), in a process of its own, since the server holds the graph open. The other requests, such as
the list of tools, take the published revision.

``code-intel build`` publishes each graph as a new revision and points ``<state>/CURRENT`` at it
(:mod:`code_intel.freshness.revisions`). The follower checks CURRENT with one ``stat`` call, and when it has moved loads the new
revision: it opens the database read-only, loads the search indexes and registers the tools against them. Then it swaps the
loaded state in as one reference. Requests already running keep the state they started with, and the old revision is closed when
the last of them drops it.

A watcher thread (:meth:`GraphFollower.watch`) runs the same check every 50 ms, so a new revision is loaded as soon as it is
published, not by the first request after it. A request that arrives while the load runs waits for it.

A server opened on a legacy layout (no CURRENT) serves it as before, and moves to the first revision a build publishes.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, ContentBlock, TextContent
from pydantic import ValidationError

from code_intel.db import GraphStore
from code_intel.freshness.ask import can_be_mended, is_read_over, up_to_date
from code_intel.freshness.revisions import CURRENT_FILE, DATABASE, RevisionStore, resolve_graph, state_dir_of, state_of
from code_intel.freshness.seen import Seen
from code_intel.mcp.serving import ServingGraph
from pipeline.file_state import stamp

logger = logging.getLogger(__name__)


@dataclass
class LastLook:
    """What the look at the disk found that was taken for the question which is asked now; :meth:`GraphFollower.ask` puts it here, just
    before the tool runs."""

    seen: Seen | None = None


@dataclass
class GraphState:
    """One loaded revision: its database, read-only adapter and the tools bound to them."""

    db_path: Path
    rev: str | None
    adapter: GraphStore
    mcp: FastMCP
    #: What the tools read: the whole graph in memory, or the store where it cannot be held.
    graph: ServingGraph | GraphStore | None = None
    look: LastLook = field(default_factory=LastLook)
    _extras: dict[str, Any] = field(default_factory=dict)

    def cached(self, key: str, make: Callable[[], Any]) -> Any:
        """Build a per-revision value once (e.g. the REST bridge's search engine)."""
        if key not in self._extras:
            self._extras[key] = make()
        return self._extras[key]


class GraphFollower:
    """Load ``db`` (a state directory's graph path) and reload it whenever CURRENT moves."""

    def __init__(
        self,
        db: str | Path,
        load: Callable[[Path, str | None], GraphState],
        repo: str | Path | None = None,
        now: Callable[..., Path] = up_to_date,
    ) -> None:
        """``repo``: where the user says that the graph's project is. ``now``: what gives the graph of the code as it is."""
        self.db, self._now = Path(db), now
        self._repo = repo
        self._store = RevisionStore(state_of(self.db))
        self._current_file = self._store.state_dir / CURRENT_FILE
        self._load = load
        self._lock = threading.Lock()
        self._read_over: Path | None = None  # what is read in place of a graph at ``db`` that an earlier version wrote
        self._key: tuple[tuple[int, ...] | None, Path | None] | None = None
        self._state: GraphState | None = None
        self._not_loaded: Exception | None = None  # why the revision at ``_key`` is not the one served
        self._comparing = threading.Lock()
        self._compared_from = 0.0  # when the last comparison with the files began
        self.missing: list[str] = []  # what the last comparison says is not in the graph, in words for who asks
        self.reloads = 0

    def ask(self) -> GraphState:
        """The state for a question that comes now: of a graph that is compared with the files, and updated where they differ.
        Questions that wait together share the comparison that begins after they came."""
        came = time.monotonic()
        with self._comparing:
            if self._compared_from < came:
                begin, missing, looks = time.monotonic(), list[str](), list[Seen]()
                self._follow(self._now(self.db, self._repo, apart=True, tell=missing.append, saw=looks.append))
                self._compared_from, self.missing = begin, missing
                self.get().look.seen = looks[-1] if looks else None
        state = self.get()
        if self._not_loaded is not None:
            raise RuntimeError(f"The graph of the code as it is now cannot be loaded: {self._not_loaded}") from self._not_loaded
        return state

    def can_be_mended(self, error: Exception, began: datetime) -> bool:
        """:func:`~code_intel.freshness.ask.can_be_mended` of the graph that a question is answered from."""
        return can_be_mended(error, self.db, self._repo, resolve_graph(self.db), began)

    def start_with(self, state: GraphState) -> None:
        """Serve ``state`` until there is a graph that can be read, also one that was published while ``state`` was made. After a
        :meth:`get` that failed, a question that does not get that graph built again fails with the same reason."""
        self._state = state

    def _follow(self, db: Path) -> None:
        """Follow the state directory in which the graph is kept up to date, which need not be the one of the start. What was read
        from a graph of an earlier version is kept apart, and the place stays the one to follow: the next graph comes there."""
        self._read_over = db if is_read_over(db) else None
        if self._read_over is not None:
            return
        home = state_dir_of(db)
        # a revision that is named by its own path is read as it is, and so is a graph that lies in no state
        if db != self.db.absolute() and home != self._store.state_dir.absolute() and db == resolve_graph(home / DATABASE):
            with self._lock:
                self.db, self._store, self._current_file, self._key = home / DATABASE, RevisionStore(home), home / CURRENT_FILE, None

    def _current_key(self) -> tuple[tuple[int, ...] | None, Path | None]:
        """What tells the graph to read from the one before: CURRENT, or its own file where nothing was published."""
        return stamp(self._current_file) or stamp(self.db), self._read_over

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
            path = key[1] or resolve_graph(self.db)
            served = self._state if self._key is not None and self._not_loaded is None else None
            if current is not None and served is not None and (served.rev, served.db_path) == (current.rev, path):
                self._key = key  # CURRENT has another stamp and names the same revision, which never changes
                return served
            try:
                new = self._load(path, current.rev if current else None)
            except Exception as exc:
                self._key, self._not_loaded = key, exc  # don't retry this revision on every request
                if self._state is None:
                    raise
                logger.warning("Could not load graph revision %s; still serving %s", path, self._state.rev, exc_info=True)
                return self._state
            if self._state is not None:
                self.reloads += 1
                logger.info("Graph revision %s -> %s", self._state.rev, new.rev)
            self._state, self._key, self._not_loaded = new, key, None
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


#: What a tool's call gives: it cannot answer; its text beside the same as data; one of the two alone. The library's own annotation
#: names the last two.
Answer = CallToolResult | tuple[list[ContentBlock], dict[str, object]] | list[ContentBlock] | dict[str, object]


class FollowingFastMCP(FastMCP):
    """A FastMCP server whose tools, resources and prompts come from the follower's current state."""

    def __init__(self, follower: GraphFollower, **settings: Any) -> None:
        super().__init__(**settings)
        self.graph_follower = follower

    async def _asked(self) -> FastMCP:
        """The server of the graph as the code is now. An update takes seconds: other requests go on meanwhile."""
        return (await asyncio.to_thread(self.graph_follower.ask)).mcp

    async def list_tools(self) -> list[Any]:
        return await self.graph_follower.get().mcp.list_tools()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Answer:  # type: ignore[override]
        """What the tool answers, and after it what the graph lacks of the code as it is now."""
        began = datetime.now(UTC)
        try:
            answer = cast("Answer", await (await self._asked()).call_tool(name, arguments))
        except Exception as failed:
            error = failed.__cause__ if isinstance(failed, ToolError) else failed
            if not isinstance(error, Exception) or isinstance(error, ValidationError):  # no such tool, or not its arguments
                raise
            if not await asyncio.to_thread(self.graph_follower.can_be_mended, error, began):
                raise
            answer = cast("Answer", await (await self._asked()).call_tool(name, arguments))
        notes: list[ContentBlock] = [TextContent(type="text", text=text) for text in self.graph_follower.missing]
        if not notes or isinstance(answer, dict):
            return answer
        if isinstance(answer, CallToolResult):  # it cannot answer: no such symbol, or several
            return answer.model_copy(update={"content": [*answer.content, *notes]})
        if isinstance(answer, tuple):  # the text, and the same as data for the clients that read only this
            content, data = answer
            if isinstance(text := data.get("result"), str):
                data = {**data, "result": "\n".join([text, *self.graph_follower.missing])}
            return [*content, *notes], data
        return [*answer, *notes]

    async def list_resources(self) -> list[Any]:
        return await self.graph_follower.get().mcp.list_resources()

    async def list_resource_templates(self) -> list[Any]:
        return await self.graph_follower.get().mcp.list_resource_templates()

    async def read_resource(self, uri: Any) -> Iterable[Any]:
        return await (await self._asked()).read_resource(uri)

    async def list_prompts(self) -> list[Any]:
        return await self.graph_follower.get().mcp.list_prompts()

    async def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        return await self.graph_follower.get().mcp.get_prompt(name, arguments)
