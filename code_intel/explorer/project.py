"""The graph of one project as the explorer's page needs it: every definition and link, read once for each build, the lines of its
files, and what the search box finds.

What the page asks the database stands here and nowhere else: the queries of :class:`Project`.
"""

from __future__ import annotations

import functools
import json
import re
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from code_intel.cli_graph.queries import dead_data
from code_intel.constants import ASIDE_EDGES, ASIDE_KINDS, CONSTRUCTOR_INIT, DEFINITION_KINDS, RUNS, SCOPE_KINDS, EdgeType, NodeKind
from code_intel.db import LINKS, GraphStore, among, by_place
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import CONFIDENT, Place, joined_places, places_at
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import _CUMULATIVE_USES_IT_THRESHOLD, _is_test_path, places_between, values_set
from search.build import load_source_roots
from search.engine import SearchEngine
from search.text_repr import resolve_source_paths

#: One thing hangs on another: a line of the drawing. Imports lead from file to file.
USES = (
    EdgeType.CALLS,
    EdgeType.RENDERS,
    EdgeType.USES_HOOK,
    EdgeType.REFERENCES,
    EdgeType.USES_TYPE,
    EdgeType.EXTENDS,
    EdgeType.IMPLEMENTS,
    EdgeType.ROUTES_TO,
    EdgeType.CALLS_ENDPOINT,
    EdgeType.IMPORTS,
)
#: What leads to a definition and is none: a route of a web framework, a workflow, an activity, a deployment.
ENTRIES = frozenset({NodeKind.ENDPOINT, NodeKind.WORKFLOW, NodeKind.ACTIVITY, NodeKind.RAYSERVE_DEPLOYMENT})
#: A link, or a way of several, with less confidence only may be: an override, one of the routes that a request can reach. It is the
#: line that the ``impact`` tool draws.
SURE = _CUMULATIVE_USES_IT_THRESHOLD
#: A community of fewer members is no group.
GROUPS_OF = 3
NO_GROUP = "none"


@dataclass(frozen=True, slots=True)
class Symbol:
    id: str
    name: str
    kind: str
    file: str
    line: int
    end: int
    test: bool

    @property
    def short(self) -> str:
        """Its last name: a method without its class, a file without its folders."""
        return self.name.rpartition("/" if self.kind == NodeKind.FILE else "." if self.kind in DEFINITION_KINDS | ASIDE_KINDS else "\0")[2]


class Touch(NamedTuple):
    """That somebody reads a value or sets it (``ASIDE_EDGES``): where, each place as sure as it is, and what is written there."""

    kind: str
    sure: float
    places: list[Place]
    values: list[tuple[int, str]]


@dataclass
class Mark:
    """What a question marks: per definition a rank (0 first) and why, the same for what is only perhaps so, and the definitions that
    the red lines lead to."""

    kind: str
    hits: dict[str, tuple[int, str]] = field(default_factory=dict)
    perhaps: dict[str, tuple[int, str]] = field(default_factory=dict)
    ends: set[str] = field(default_factory=set)
    said: dict[str, Any] = field(default_factory=dict)


class Project:
    """Every definition and link of the graph of *repo*, read once for each build. *state_dir* is the graph's own folder, *graph* what the
    agents' tools read: the ``impact`` answer comes from there."""

    def __init__(self, store: GraphStore, repo: Path, state_dir: Path, graph: ServingGraph | GraphStore | None = None) -> None:
        self.store, self.repo, self.state_dir, self.graph = store, repo, state_dir, graph or store
        # A constant and a route are no rows, but they can be found and opened; so can a field and a package or a name from outside the project.
        kinds = [*sorted(SCOPE_KINDS), *sorted(ENTRIES), *sorted(ASIDE_KINDS), NodeKind.CONSTANT, NodeKind.FILE, NodeKind.EXTERNAL_MODULE]
        self.symbols: dict[str, Symbol] = {}
        self.files: dict[str, Symbol] = {}  # as what its code outside of functions is
        self.outside: dict[str, Symbol] = {}
        self.fields: dict[str, Symbol] = {}  # what a drawing has nothing of
        for i, own, kind, path, start, end, test in store.query(
            f"SELECT id, name, kind, file_path, start_line, end_line, is_test FROM CodeNode WHERE kind {among('kinds')} ORDER BY {by_place()}",
            {"kinds": kinds},
        ):
            if kind == NodeKind.FILE:
                self.files[i] = Symbol(i, path, kind, path, 1, 10**6, bool(test) or _is_test_path(path))
                continue
            if kind == NodeKind.EXTERNAL_MODULE:
                self.outside[i] = Symbol(i, own, kind, "", 0, 0, False)
                continue
            name = own if kind in ENTRIES else i.removeprefix(f"{path}:").removesuffix(f":{kind}")
            where = self.fields if kind in ASIDE_KINDS else self.symbols
            where[i] = Symbol(i, name, kind, path, start or 0, end or start or 0, bool(test))
        self.sent: dict[str, tuple[str, int]] = {}  # per request who sends it, and in which line
        for i, path, line, metadata in store.query(
            "SELECT id, file_path, start_line, metadata FROM CodeNode WHERE kind = :kind", {"kind": NodeKind.API_CALL}
        ):
            sender = f"{path}:{json.loads(metadata or '{}').get('caller', '')}"
            if sender in self.symbols or sender in self.files:
                self.sent[i] = (sender, line or 0)
        found = store.query(f"SELECT a.id, b.id, r.type, r.confidence FROM {LINKS} WHERE r.type {among('types')}", {"types": list(USES)})
        self.request_line = {(self.sent[a][0], b): self.sent[a][1] for a, b, _, _ in found if a in self.sent}
        #: Who uses, what is used, how, and how sure that is. A request is the one that sends it.
        links = [(self.sent[a][0] if a in self.sent else a, b, kind, 1.0 if sure is None else sure) for a, b, kind, sure in found]
        links = [link for link in links if link[0] in self.symbols or link[0] in self.files]
        self.links = [link for link in links if link[1] in self.symbols or link[1] in self.files]
        self.links_out = [link for link in links if link[1] in self.outside]
        #: What a drawing is made of: functions, classes and types, and of a file that has none and yet holds something the file itself.
        self.rows = [s for s in self.symbols.values() if s.kind in SCOPE_KINDS]
        full, busy = {s.file for s in self.rows}, {s.file for s in self.symbols.values()}
        busy |= {self.files[i].file for a, b, _, _ in [*self.links, *self.links_out] for i in (a, b) if i in self.files}
        self.rows += [s for s in self.files.values() if s.file in busy - full]
        self.group_of: dict[str, str] = {}
        self.groups: dict[str, dict[str, Any]] = {}
        for member, group, name, metadata in store.query(
            f"SELECT a.id, b.id, b.name, b.metadata FROM {LINKS} WHERE r.type = :type", {"type": EdgeType.MEMBER_OF}
        ):
            self.group_of[member] = group
            self.groups.setdefault(group, {"name": name, "metadata": metadata, "size": 0})["size"] += 1
        self.callers: dict[str, set[str]] = defaultdict(set)
        self.may_call: dict[str, set[str]] = defaultdict(set)
        #: What the code of a file that stands outside of functions uses, and how.
        self.runs: dict[str, dict[str, str]] = defaultdict(dict)
        #: What was read for the last diff that was asked about, and what it marks.
        self.diff: tuple[str, Mark] | None = None
        for a, b, kind, sure in self.links:
            if kind in RUNS and b in self.symbols and a != b:
                (self.callers if sure >= SURE else self.may_call)[b].add(a)
            if a in self.files and kind != EdgeType.IMPORTS:
                self.runs[a].setdefault(b, kind)

    @functools.cached_property
    def dead(self) -> Mark:
        """What nothing uses: the answer of ``code-intel dead``, in its three grades. Only the first two are certain."""
        said, mark = dead_data(self.store), Mark("dead")
        for rank, grade in enumerate(("confirmed", "unreachable", "possibly")):
            for d in said[grade]:
                i, line = d["id"], d["start_line"] or 0
                # An import that nothing uses is a line of a file and no definition.
                self.symbols.setdefault(i, Symbol(i, d["name"], d["kind"], d["file_path"], line, line, False))
                (mark.perhaps if grade == "possibly" else mark.hits)[i] = (rank, d["dead_evidence"] or d["dead_reason"])
        return mark

    @functools.cached_property
    def extends(self) -> frozenset[tuple[str, str]]:
        """Each class with one that it is made from."""
        return frozenset((a, b) for a, b, kind, _ in self.links if kind == EdgeType.EXTENDS)

    @functools.cached_property
    def builds(self) -> dict[str, set[str]]:
        """Per class the constructors that making one of it runs, its own or those that it inherits."""
        found = (
            self.graph.constructs
            if isinstance(self.graph, ServingGraph)
            else self.store.query(
                f"SELECT a.id, b.id FROM {LINKS} WHERE a.kind = :kind AND r.type = :type AND instr(r.metadata, :tier) > 0",
                {"kind": NodeKind.CLASS, "type": EdgeType.CALLS, "tier": CONSTRUCTOR_INIT},
            )
        )
        run: dict[str, set[str]] = defaultdict(set)
        for made, constructor in found:
            run[made].add(constructor)
        return dict(run)

    def said_of(self, symbol: str) -> tuple[str, str]:
        """Its docstring, and what the build noted of it."""
        [(doc, metadata)] = self.store.query("SELECT docstring, metadata FROM CodeNode WHERE id = :id", {"id": symbol})
        return doc or "", metadata or ""

    def places(self, own: Collection[str]) -> dict[tuple[str, str], list[Place]]:
        """Where in *own* each link from it stands, as far as the build wrote it down: the calls before mere mentions."""
        found: dict[tuple[str, str], list[Place]] = {}
        for a, b, kind, sure, metadata in self.store.query(
            f"SELECT a.id, b.id, r.type, r.confidence, r.metadata FROM {LINKS} WHERE a.id {among('ids')} AND r.type {among('types')}",
            {"ids": sorted(own), "types": [kind for kind in USES if kind != EdgeType.IMPORTS]},
        ):
            if (places := places_at(sure, metadata)) and ((a, b) not in found or kind in RUNS):
                found[a, b] = places
        return found

    def touched(self, symbol: str) -> dict[str, list[Touch]]:
        """Who sets a field or a constant, and to what, and who reads it; of one that does both the setting first."""
        if self.thing(symbol).kind not in (*ASIDE_KINDS, NodeKind.CONSTANT):
            return {}
        found: dict[str, list[Touch]] = defaultdict(list)
        values = values_set(self.graph, symbol)
        for (user, _, kind), places in sorted(places_between(self.graph, [symbol]).items(), reverse=True):
            if kind in ASIDE_EDGES and self.knows(user):
                sure = max((confidence for *_, confidence in places), default=1.0)
                set_to = values.get(user, []) if kind == EdgeType.WRITES else []
                # one line is named once, as sure as its surest place; where all of it is only possible, that is said of the whole
                lines = joined_places(
                    ((line, None, confidence) for line, _, confidence in places), below=CONFIDENT if sure >= CONFIDENT else 0
                )
                found[user].append(Touch(kind, sure, lines, set_to))
        return found

    def beside(self, thing: Symbol) -> dict[str, list[str]]:
        """The files that often change in one commit with its own, and the processes that it is a step of."""
        ids = {thing.id, *(i for i, file in self.files.items() if file.file == thing.file)}
        found = [
            row
            for near, far in ("ab", "ba")
            for row in self.store.query(
                f"SELECT {far}.kind, {far}.file_path, {far}.name FROM {LINKS} WHERE {near}.id {among('ids')} AND r.type {among('types')}",
                {"ids": sorted(ids), "types": [EdgeType.COUPLED_WITH, EdgeType.STEP_IN_PROCESS]},
            )
        ]
        return {
            "together": sorted({path for kind, path, _ in found if kind == NodeKind.FILE}),
            "steps": sorted({name for kind, _, name in found if kind == NodeKind.PROCESS}),
        }

    def knows(self, node_id: str) -> bool:
        return any(node_id in known for known in (self.symbols, self.files, self.fields, self.outside))

    def thing(self, node_id: str) -> Symbol:
        """A definition, a route, a field, a file for its code outside of functions, or something from outside the project."""
        return self.symbols.get(node_id) or self.files.get(node_id) or self.fields.get(node_id) or self.outside[node_id]

    def path_or_id(self, node_id: str) -> str:
        """The path of a file's node, any other id as it is."""
        return self.files[node_id].file if node_id in self.files else node_id

    def group(self, symbol: str) -> str:
        """The community of a definition, or NO_GROUP where it has none of GROUPS_OF members."""
        group = self.group_of.get(symbol, "")
        return group if group and self.groups[group]["size"] >= GROUPS_OF else NO_GROUP

    def most_used(self, ids: Iterable[str]) -> str | None:
        """The definition of *ids* with the most callers in other files that are no tests, else with any caller, else with one that may be."""

        def score(i: str) -> tuple[int, int, int, int, str]:
            callers = [self.thing(c) for c in self.callers.get(i, ())]
            code = [c for c in callers if not c.test]
            return sum(c.file != self.thing(i).file for c in code), len(code), len(callers), len(self.may_call.get(i, ())), i

        best = max(ids, key=score, default=None)
        return best if best and (self.callers.get(best) or self.may_call.get(best)) else None


class Source:
    """The lines of the project's files as they are on disk, each file read once."""

    def __init__(self, project: Project, files: Iterable[str]) -> None:
        self._project = project
        self._paths = resolve_source_paths(sorted(set(files)), load_source_roots(graph_dir(project.store.path), project.repo))
        self._lines: dict[str, list[str]] = {}

    def lines(self, file: str, first: int, last: int) -> list[str]:
        if file not in self._lines:
            try:
                self._lines[file] = self._paths[file].read_text(encoding="utf-8", errors="replace").splitlines()
            except (KeyError, OSError):
                self._lines[file] = []
        return self._lines[file][max(0, first - 1) : last]

    def where(self, user: Symbol, used: Symbol, kind: str) -> tuple[int, str]:
        """The first line of *user* that names *used*, or its own first line. Of a file it is a line outside of its functions, and not the
        import that names it first, if *kind* is no import."""
        word = re.compile(rf"(?<!\w){re.escape(used.name.rpartition('.')[2])}(?!\w)")
        found = [(n, line.strip()) for n, line in enumerate(self.lines(user.file, user.line, user.end), user.line) if word.search(line)]
        if user.kind != NodeKind.FILE:
            found = [at for at in found if at[0] > user.line or user.line == user.end]
        elif kind != EdgeType.IMPORTS:
            inside = [(s.line, s.end) for s in self._project.rows if s.file == user.file]
            found = [at for at in found if not any(first <= at[0] <= last for first, last in inside)]
            found = (found[1:] or found) if used.file != user.file else found
        return found[0] if found else (user.line, "".join(self.lines(user.file, user.line, user.line)).strip())


def about(project: Project) -> dict[str, str]:
    """Which project the graph is of, and the commit and the time it was built at."""
    manifest = graph_dir(project.store.path) / "manifest.json"
    record = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    return {
        "project": project.repo.resolve().name,
        "commit": record.get("be_commit_sha") or "",
        "built": record.get("build_timestamp") or "",
    }


def find(project: Project, engine: SearchEngine | None, text: str, most: int = 12) -> list[dict[str, str]]:
    """Definitions, files and folders for the search box: what the ``query`` tool finds, then every name or path that holds *text*. Four
    fields come after them, first those whose own name holds it; one whose whole name was typed stands before all."""
    wanted, symbols = text.strip().lower(), project.symbols
    ids = [hit.node_id for hit in engine.search(text, top_k=most)] if engine else []
    ids += sorted((i for i, s in symbols.items() if wanted in s.name.lower()), key=lambda i: (len(symbols[i].name), i))[:most]
    rows = {s.file for s in project.rows}
    paths = rows | {f.file for f in project.files.values()}
    paths |= {f"{folder}/" for path in rows for folder in map(str, PurePosixPath(path).parents) if folder != "."}
    whole = "/" in wanted  # then it is a part of a path, not of a name
    places = sorted(
        (path for path in paths if wanted in (path if whole else path.rstrip("/").rpartition("/")[2]).lower()),
        key=lambda path: (path not in rows and not path.endswith("/"), len(path), path),
    )[:4]
    found = [{"name": path, "kind": "folder" if path.endswith("/") else "file", "where": "", "in": path} for path in places]
    packages = sorted((s for s in project.outside.values() if wanted in s.name.lower()), key=lambda s: (len(s.name), s.id))[:2]
    found += [{"name": s.name, "kind": "from outside", "where": "", "at": s.id} for s in packages]
    routes = sorted((s for s in symbols.values() if s.kind in ENTRIES and wanted in s.name.lower()), key=lambda s: (len(s.name), s.id))[:4]
    named = [symbols[i] for i in dict.fromkeys(ids) if i in symbols and symbols[i].kind not in (*ENTRIES, "Import")][
        : most - len(found) - len(routes)
    ]
    both = named + routes

    def say(some: Iterable[Symbol]) -> list[dict[str, str]]:
        return [{"name": s.name, "kind": s.kind.lower(), "where": f"{s.file}, line {s.line}", "at": s.id} for s in some]

    if whole:
        return [*found, *say(routes)]
    fields = sorted(
        (s for s in project.fields.values() if wanted in s.name.lower()),
        key=lambda s: (s.name.lower() != wanted, wanted not in s.short.lower(), len(s.name), s.id),
    )[:4]
    # `Till.total` is the field, where a method is called `Till.Total`
    typed = [s for s in fields if s.name.lower() == wanted and not any(n.name == text.strip() != s.name for n in named)]
    return [*say(typed), *say(both), *found, *say(s for s in fields if s not in typed)]
