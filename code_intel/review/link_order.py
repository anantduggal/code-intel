"""The order of the symbols and links in the graph of a review. A review shows the first users of many, so a graph that is built whole,
one that is updated from another commit and one that a build stored have to hold the same in the same order: each goes through
:func:`in_order`, which asks only what a symbol or link says itself, never where it stood before.

The table follows the passes of a build: each goes from file to file, and what it adds stands behind what the one before added. What one
pass finds in one file stands in the order of its text. A link of a kind that the table does not know stands behind the others, by its file
and its kind."""

from __future__ import annotations

from collections import defaultdict
from enum import IntEnum
from types import MappingProxyType

from code_intel.constants import ASIDE_EDGES, CONSTRUCTOR_INIT, USED_ON_VALUE, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.models import Edge, Node
from pipeline.languages import UPDATED_BY_FILE, LanguagePlugin, cgo, load_plugins
from pipeline.ts_file_walker import is_ts


class _Part(IntEnum):
    """A repository's TypeScript is built alone and joined to the rest, and only then come the passes over both."""

    REST = 0
    TYPESCRIPT = 1
    BOTH = 2
    UNKNOWN = 3


class _Pass(IntEnum):
    CONTAINS = 0
    DEFINES = 1
    IMPORTS = 2
    DEFERRED_IMPORTS = 3
    FIELDS_ABOVE = 4  # a field of a subclass sets the one of the class above
    CALLS = 5  # and what else the body of a file says: who hands a function on, who reads a field; TypeScript's bases, too
    CONSTANTS = 6  # who sets one, in Python
    VARIABLES = 7
    LOADS = 8  # a Python file that is loaded by its path, and the calls into it
    USED_VALUES = 9
    MADE_WITH = 10  # TypeScript: what a constant is made with, then who names a function, then who reads a constant
    NAMED = 11
    READ = 12
    OVERRIDES = 13
    OPEN_CALLS = 14  # what a ``self.x()`` that resolves to nothing may run
    CONSTRUCTORS = 15
    REPLACED_METHODS = 16
    ROUTES = 17
    TEST_CLIENTS = 18
    UNWRAPPED = 19
    BACKGROUND = 20  # what runs there, after the routes of the frameworks and the tests that ask for them
    ENDPOINTS = 21
    REQUESTS = 22
    BASES = 23
    TYPES = 24
    UNKNOWN = 25


#: The CALLS links that have a pass of their own, by their ``resolution_tier``.
_CALLS = MappingProxyType(
    {
        USED_ON_VALUE: _Pass.USED_VALUES,
        CONSTRUCTOR_INIT: _Pass.CONSTRUCTORS,
        "test_client": _Pass.TEST_CLIENTS,
        "unwrap": _Pass.UNWRAPPED,
        "request": _Pass.REQUESTS,
    }
)
_OF_BOTH = frozenset({_Pass.ROUTES, _Pass.TEST_CLIENTS, _Pass.UNWRAPPED, _Pass.BACKGROUND, _Pass.ENDPOINTS, _Pass.REQUESTS, _Pass.BASES})
_SET_LATER = MappingProxyType({NodeKind.CONSTANT: _Pass.CONSTANTS, NodeKind.VARIABLE: _Pass.VARIABLES})
#: Of a file's own pass: the calls, by how each was resolved, empty where no way is noted.
_WAYS = frozenset({"", "same_file", "import_resolved", "receiver_method", "global_fuzzy", "fixture", "checker"})
_Place = tuple[int, int, int, str, str]


def _pass_of(edge: Edge, source: Node | None, typescript: bool) -> _Pass:
    said = edge.metadata or {}
    way = str(said.get("resolution_tier", ""))
    match edge.type:
        case EdgeType.CONTAINS:
            return _Pass.CONTAINS
        case EdgeType.DEFINES:
            return _Pass.DEFINES
        case EdgeType.IMPORTS if said.get("import_style") == "path":
            return _Pass.LOADS
        case EdgeType.IMPORTS:
            return _Pass.DEFERRED_IMPORTS if said.get("deferred") and not typescript else _Pass.IMPORTS
        case EdgeType.ROUTES_TO:
            return _Pass.ROUTES if "framework" in said else _Pass.BACKGROUND
        case EdgeType.CALLS_ENDPOINT:
            return _Pass.ENDPOINTS
        case EdgeType.CALLS if "wrapper" in said:  # ``memo(Row)``: the parser adds it with the component
            return _Pass.DEFINES
        case EdgeType.CALLS if "loaded_by_path" in said:
            return _Pass.LOADS
        case EdgeType.CALLS | EdgeType.REFERENCES if way == "override_dispatch":
            return _Pass.OVERRIDES if "dispatch_of" in said else _Pass.OPEN_CALLS
        case EdgeType.CALLS:
            return _CALLS.get(way, _Pass.CALLS if way in _WAYS else _Pass.UNKNOWN)
        case EdgeType.READS | EdgeType.WRITES if not typescript:
            if source is not None and source.kind == NodeKind.FIELD:
                return _Pass.FIELDS_ABOVE
            return _SET_LATER.get(NodeKind(edge.target_id.rpartition(":")[2]), _Pass.CALLS)
        case EdgeType.EXTENDS | EdgeType.IMPLEMENTS if not typescript:
            return _Pass.BASES
        case EdgeType.IMPLEMENTS if not said.get("is_direct"):
            return _Pass.REPLACED_METHODS
        case EdgeType.USES_TYPE:
            return _Pass.IMPORTS if typescript and "import_style" in said else _Pass.TYPES
        case EdgeType.REFERENCES if typescript and "asked_for" not in said:
            constant = edge.target_id.endswith(f":{NodeKind.CONSTANT}")
            if source is not None and source.kind == NodeKind.CONSTANT and (constant or "built_by" in said):
                return _Pass.MADE_WITH
            return _Pass.READ if constant or "built_by" in said else _Pass.NAMED
        case EdgeType.REFERENCES | EdgeType.READS | EdgeType.WRITES | EdgeType.EXTENDS | EdgeType.IMPLEMENTS:
            return _Pass.CALLS
        case EdgeType.RENDERS | EdgeType.USES_HOOK:  # of a component
            return _Pass.CALLS
        case _:
            return _Pass.UNKNOWN


def _place(edge: Edge, source: Node | None) -> _Place:
    """Of a link from Python or TypeScript, or one that a pass over all languages adds."""
    path = source.file_path if source is not None else ""
    typescript = source is not None and is_ts(source)
    turn = _pass_of(edge, source, typescript)
    if turn == _Pass.UNKNOWN:
        return _Part.UNKNOWN, turn, 0, path, f"{edge.type} {(edge.metadata or {}).get('resolution_tier', '')}"
    if turn == _Pass.ROUTES:
        return _Part.BOTH, turn, 0, "", ""  # found in all files at once: they are in their order
    if turn == _Pass.TYPES:  # the files themselves go before what is in them
        return _Part.BOTH, turn, source is None or source.kind != NodeKind.FILE, path, ""
    second = turn == _Pass.OVERRIDES and edge.type == EdgeType.REFERENCES  # those of who hands a method on go behind those of all calls
    part = _Part.BOTH if turn in _OF_BOTH else _Part.TYPESCRIPT if typescript else _Part.REST
    return part, turn, second, path, ""


def languages_done_whole() -> list[LanguagePlugin]:
    """The languages that an update does whole, in the order in which each phase of a build runs them."""
    return [plugin for plugin in load_plugins() if plugin.id not in UPDATED_BY_FILE]


class _Turns:
    """Where a full build adds the links of a language that is done whole: after Python's of the same phase, in the order that
    the language itself gave them, which is not from file to file (Rust: a type's methods, by the file of the ``impl``).
    Languages that share code are done together, so they have one turn."""

    _PASSES = MappingProxyType({"parse": _Pass.DEFINES, "resolve_imports": _Pass.DEFERRED_IMPORTS, "trace_calls": _Pass.CONSTRUCTORS})
    _PHASE_OF = MappingProxyType(
        {
            EdgeType.IMPORTS: "resolve_imports",
            EdgeType.CALLS: "trace_calls",
            EdgeType.REFERENCES: "trace_calls",
            EdgeType.USES_TYPE: "trace_calls",
            **dict.fromkeys(ASIDE_EDGES, "trace_calls"),
        }
    )

    def __init__(self) -> None:
        self._plugins = languages_done_whole()
        self._turn: dict[str, int] = {}  # by file; 0: of no such language

    def of(self, path: str, language: str | None = None) -> int:
        """``language``: of what the link was made for, as the C code in a Go file is read by the C plug-in."""
        if language in ("c", "cpp") and path.endswith(".go"):
            return self.of(f"_.{language}")
        if path not in self._turn:
            first = next((plugin for plugin in self._plugins if plugin.owns(path)), None)
            together = [i for i, p in enumerate(self._plugins, 1) if first is not None and (p is first or first.id in p.shares_code_with)]
            self._turn[path] = min(together, default=0)
        return self._turn[path]

    def place(self, edge: Edge, turn: int) -> _Place:
        heritage = edge.type in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS)
        phase = self._plugins[turn - 1].heritage_phase if heritage else self._PHASE_OF.get(edge.type, "parse")
        return _Part.REST, self._PASSES[phase], turn, "", ""


_LINKED_LATER = frozenset({EdgeType.ROUTES_TO, EdgeType.CALLS_ENDPOINT})  # by the passes over all languages


def _in_text(edge: Edge, source: Node | None, target: Node | None) -> tuple[str, int, int, int, float, str, str, str]:
    """Where a link stands among those of its pass: by the file and the first place that it has there, else by the symbol that has it, or
    that it says is defined. Of several bases of one class the first goes first, of what one place may mean the surest."""
    at = target if edge.type in (EdgeType.CONTAINS, EdgeType.DEFINES) else source
    path, begins = (at.file_path, at.start_line or 0) if at is not None else ("", 0)
    said = edge.metadata or {}
    line, column, *_ = (*next(iter(places_of(said)), (begins,)), 0)
    return path, line or 0, column or 0, said.get("nth_base", 0), -(edge.confidence or 0.0), edge.source_id, edge.target_id, edge.type


def _symbol(node: Node) -> tuple[str, int, int, str]:
    return node.file_path, node.start_line or 0, -(node.end_line or 0), node.id


def in_order(graph: KnowledgeGraph) -> None:
    """Puts the symbols in the order of their files and of the text there, and the links where the table says. One that leads to no symbol
    goes, as from the store: ``memo(Row)`` where no function of the file is called ``memo``."""
    graph._nodes = {node.id: node for node in sorted(graph.iter_nodes(), key=_symbol)}
    groups: dict[_Place, list[Edge]] = defaultdict(list)
    turns = _Turns()
    made: set[tuple[str, str]] = set()
    for edge in graph.iter_edges():
        source, target = graph.get_node(edge.source_id), graph.get_node(edge.target_id)
        if source is None or target is None:
            continue
        language = cgo.language_of(edge, target)
        of_its_own = turns.of(source.file_path, language) if edge.type not in _LINKED_LATER else 0
        place = turns.place(edge, of_its_own) if of_its_own else _place(edge, source)
        if place[1] == _Pass.MADE_WITH:  # a constant is linked to what its value uses, and again as one that reads it
            if (ends := (edge.source_id, edge.target_id)) in made:
                place = (place[0], _Pass.READ, *place[2:])
            made.add(ends)
        groups[place].append(edge)
    get = graph.get_node
    graph._edges = [
        edge for place in sorted(groups) for edge in sorted(groups[place], key=lambda e: _in_text(e, get(e.source_id), get(e.target_id)))
    ]
