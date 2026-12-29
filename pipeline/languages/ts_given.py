"""Paths of the project that TypeScript and JavaScript code gives to a package: ``new Umzug({ migrations: { glob: "migrations/*.ts" } })``,
``new Worker(name, path.join(__dirname, "send.js"))``. And what a file exports that no other one imports, as a tool's settings do:
``export default { migrations: { directory: "./migrations" } }``.

No package is known here by its name: every text that leads to something in the project is noted on the File node (``GIVEN``), with the
keys that it stands under. A path that comes in through a parameter, ``function migrator(dir) { return new Umzug(…) }``, is noted with a
hole, and each call of the function with what it puts there. Dead code joins the two and asks which files are meant
(:mod:`pipeline.handed_over`), in each build and update.
"""

from __future__ import annotations

import posixpath
import re
import weakref
from collections import defaultdict
from collections.abc import Iterator, Mapping, Set
from functools import partial
from typing import TYPE_CHECKING, TypedDict

from code_intel.constants import GIVEN, EdgeType, NodeKind
from pipeline.frameworks.route_match import ANY
from pipeline.handed_over import Handed
from pipeline.languages.ts_loads import HERE, PATHS, SCHEME
from pipeline.test_paths import is_test_path
from pipeline.ts_modules import is_node_module
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_scopes import FUNCTIONS, Extent, extent, node_at, parameters

if TYPE_CHECKING:
    from tree_sitter import Node as SyntaxNode

    from code_intel.graph import KnowledgeGraph
    from pipeline.languages.ts_calls import Module, TsCallTracer, _Walker

_HOLE = "\2"  # around the number of a parameter
_HOLES = re.compile(f"{_HOLE}(\\d+){_HOLE}")
_NON_PATH_SIGNS = re.compile(r"[\x03-\x1f\x7f<>|;\"'\ud800-\udfff]")
_MAX_PATH_CHARS = 300
_MAX_PATH_BYTES = 1024 - 255  # Reserve one filename within macOS's 1,024-byte path limit.
_MAX_NAME_BYTES = 255
_MAX_DEPTH = 6  # objects in objects, and functions that give a path on to the next one
#: The last names of functions that make a path. Whether it is one of these functions is asked later.
_MAKES_A_PATH = frozenset({"join", "resolve", "dirname", "fileURLToPath", "pathToFileURL", "URL", "toString"})
_NAMES = ("identifier", "shorthand_property_identifier")
_NAMES_ONLY = frozenset({"identifier", "arrow_function", "function_expression", "number", "true", "false", "null"})
_WRAPPERS = ("as_expression", "satisfies_expression", "parenthesized_expression", "non_null_expression")
_MADE = ("string", "template_string", "binary_expression", "call_expression", "new_expression", "object", "array", "spread_element")
#: The arguments that may be a path or hold one.
_HOLD_PATHS = frozenset({*_MADE, *_WRAPPERS, *_NAMES, "member_expression", "ternary_expression"})
_SYMBOLS = (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.HOOK, NodeKind.COMPONENT)
_CALLS, _KINDS = frozenset({EdgeType.CALLS, EdgeType.USES_HOOK}), frozenset({"call", "possible"})


class _Text(TypedDict):
    text: str
    line: int
    names: list[str]  # the key that it stands under, and the texts beside it
    to: str  # the package; "" for what a file exports
    of: str  # the function whose parameters are the holes, as ``name:Kind``; "" where there are none
    exported: bool  # stands in what the file exports: ``export default defineConfig({ … })``


class _Call(TypedDict):
    file: str
    function: str  # name:Kind
    texts: dict[str, list[str]]  # parameter -> the text, and the function whose parameters are its holes


class _Notes(TypedDict):
    file: str  # its path without the folder that a mount puts before it
    texts: list[_Text]  # what it gives to packages
    calls: list[_Call]  # what it gives to functions of the project that give it on
    settings: list[_Text]  # what it exports


class Given:
    """What the walk over the files finds."""

    def __init__(self, tracer: TsCallTracer) -> None:
        self.tr: TsCallTracer = weakref.proxy(tracer)  # its owner, see Requests
        self.found: dict[str, _Notes] = {}  # file -> what GIVEN says of it
        self.walked: set[str] = set()  # the files of which that is known; the tracer walks others too, for the value of a name
        self._calls: dict[str, list[tuple[_Walker, Extent]]] = defaultdict(list)  # function of the project -> its calls
        self._known: dict[str, set[str]] = {}  # file -> its names that hold something from a package
        self._tests: dict[str, bool] = {}

    # -- what the walk meets -------------------------------------------------------------------------------------------

    def outside(self, walker: _Walker, call: SyntaxNode, arguments: list[SyntaxNode]) -> None:
        """A call of a function that the project does not have."""
        kinds = {a.type for a in arguments}
        if kinds.isdisjoint(_HOLD_PATHS) or self._is_test(walker):
            return  # functions, numbers, tags
        # What a name holds takes long to find out, and is asked only where a package is in sight.
        known, function = self._from_packages(walker.m), call.child_by_field_name("constructor") or call.child_by_field_name("function")
        names = bool(known) and (_first_name(function) in known or any(a.type == "identifier" and _text(a) in known for a in arguments))
        if (not names and kinds <= _NAMES_ONLY) or not any(self._may_hold_one(walker, walker.m, a, 0, names) for a in arguments):
            return  # nearly every other call
        if package := self._package(walker, call, arguments):
            for argument in arguments:
                self._notes(walker)["texts"] += self._texts(walker, argument, call, package)

    def inside(self, walker: _Walker, call: SyntaxNode, target: str) -> None:
        """A call of one of the project's functions. Which of them give a parameter on is known at the end (:meth:`finish`)."""
        if not self._is_test(walker):
            self._calls[target].append((walker, extent(call)))

    def exported(self, walker: _Walker) -> None:
        """What a file exports as its default, or as ``module.exports``: a tool's settings, where no other file imports it."""
        if self._is_test(walker):
            return
        for child in walker.m.tree.root_node.named_children:
            value = _exported_value(child)
            if value is not None and self._may_hold_one(walker, walker.m, value, 0):
                self._notes(walker)["settings"] += [one for one in self._texts(walker, value, child, "") if not one["of"]]

    def finish(self) -> list[str]:
        """Notes the calls of each function that gives a parameter on to a package, itself or through another one.

        An update walks through the changed files and those that can see the change: of the others the notes are in the graph. Whether a
        function gives a parameter on is seen by nobody but here, so who calls one that begins to, or no longer does, is walked again now.
        Returns those files."""
        files = {n.file_path: n for n in self.tr.graph.iter_nodes() if n.kind == NodeKind.FILE}
        held: dict[str, _Notes] = {}
        for path, node in files.items():
            if path not in self.walked and (notes := (node.metadata or {}).get(GIVEN)):
                held[path] = notes
        asked, again = set[str](), list[str]()
        self._follow(held, asked)
        while more := self._callers_without_a_note(files.keys(), held, asked) or _with_a_note_too_many(held, asked):
            for path in more:
                held.pop(path, None)
                self.tr.walk_again(path)
            again += more
            self._follow(held, asked)
        self._calls.clear()
        for notes in self.found.values():  # an update walks fewer files than a build, so it comes to them in another order
            notes["calls"].sort(key=lambda each: (each["file"], each["function"], sorted(each["texts"].items())))
        return again

    def _follow(self, held: Mapping[str, _Notes], asked: set[str]) -> None:
        """Adds to *asked* each function that gives a parameter on, and notes those of its calls that were walked."""
        said = {**held, **self.found}
        todo = [f"{path}:{one['of']}" for path, notes in said.items() for one in notes["texts"] if one["of"]]
        todo += [function for function in self._calls if function in asked]  # of the files that were walked since
        between: dict[str, list[str]] = defaultdict(list)  # function -> those that call it with a parameter of their own, by the graph
        for path, notes in held.items():
            for call in notes["calls"]:
                between[_function_of(path, notes, call)] += [f"{path}:{of}" for _, of in call["texts"].values() if of]
        while todo:
            function = todo.pop()
            if function not in asked:
                todo += between.get(function, ())
            asked.add(function)
            for walker, place in self._calls.pop(function, ()):
                todo += self._note_call(walker, node_at(walker.m.tree.root_node, place), function)

    def _callers_without_a_note(self, files: Set[str], held: Mapping[str, _Notes], asked: Set[str]) -> list[str]:
        """The files that this update left as they are with a call of one of these functions and no note of it."""
        if not asked or len(self.walked) >= len(files):
            return []
        noted = {(path, _function_of(path, notes, call)) for path, notes in held.items() for call in notes["calls"]}
        found: set[str] = set()
        for edge in self.tr.graph.iter_edges():
            if edge.target_id in asked and edge.type in _CALLS and (edge.metadata or {}).get("call_kind") in _KINDS:
                path = edge.source_id.partition(":")[0]
                if path in files and path not in self.walked and (path, edge.target_id) not in noted and not self._in_a_test(path):
                    found.add(path)
        return sorted(found)

    def _note_call(self, walker: _Walker, call: SyntaxNode, function: str) -> list[str]:
        """Notes what a call gives to a function, also if that is nothing, and says which functions' own parameters that are."""
        given = call.child_by_field_name("arguments")
        texts: dict[str, list[str]] = {}
        for i, argument in enumerate(a for a in (given.named_children if given is not None else ()) if a.type != "comment"):
            for text, _, of in self._leaves(walker, walker.m, argument, (), 0):
                texts[str(i)] = [text, of]
        path, _, symbol = function.partition(":")
        self._notes(walker)["calls"].append(_Call(file=self.tr.relative(path), function=symbol, texts=texts))
        return [f"{walker.m.path}:{of}" for _, of in texts.values() if of]

    def _notes(self, walker: _Walker) -> _Notes:
        path = walker.m.path
        return self.found.setdefault(path, _Notes(file=self.tr.relative(path), texts=[], calls=[], settings=[]))

    def _texts(self, walker: _Walker, value: SyntaxNode, at: SyntaxNode, to: str) -> list[_Text]:
        line = at.start_point[0] + 1
        return [
            _Text(text=text, line=line, names=list(names), to=to, of=of, exported=not to or _is_exported(at))
            for text, names, of in self._leaves(walker, walker.m, value, (), 0)
        ]

    # -- which calls ---------------------------------------------------------------------------------------------------

    def _is_test(self, walker: _Walker) -> bool:
        return self._in_a_test(walker.m.path)

    def _in_a_test(self, path: str) -> bool:
        """A test gives paths away to look at a file or to replace it: ``vi.mock("../cart")``."""
        if path not in self._tests:
            self._tests[path] = is_test_path(path) or any(n.is_test for n in self.tr.nodes_by_file.get(path, ()) if n.kind == NodeKind.FILE)
        return self._tests[path]

    def _package(self, walker: _Walker, call: SyntaxNode, arguments: list[SyntaxNode]) -> str:
        """The package that a call reaches: its function comes from there, or is given something from there with the path, as in
        ``fastify.register(autoLoad, { dir })``. "" for any other: nothing says that ``paths.push("./x.js")`` leaves the project. Nor do the
        functions count that Node or the platform have: none of them uses what a file exports."""
        function = call.child_by_field_name("function")
        if function is not None and function.type == "import":
            return ""  # a load of the language: ts_loads.py
        origin = walker.origin(call)
        if origin is not None:
            return "" if is_node_module(origin[0]) or origin[0] in PATHS else origin[0]
        names = [a for a in map(unwrap_expression, arguments) if a.type == "identifier" and self.tr.scope_of(walker.m, a) is None]
        bound = (self.tr.bind_module_name(walker.m, _text(name)) for name in names)
        return next((b[1] for b in bound if b is not None and b[0] == "package" and not is_node_module(b[1])), "")

    def _from_packages(self, m: Module) -> set[str]:
        """The names of a file that hold something from a package: what it imports, and what the file makes with that."""
        if m.path not in self._known:
            file = self.tr.relative(m.path)
            outside = {spec: not is_node_module(spec) and self.tr.resolver.is_package(spec, file) for spec, _ in m.imports.values()}
            known = {name for name, (spec, _) in m.imports.items() if outside[spec]}
            for name, (_, value) in m.variables.items():
                if known and value is not None and _first_name(unwrap_expression(value)) in known:
                    known.add(name)
            self._known[m.path] = known
        return self._known[m.path]

    def _may_hold_one(self, walker: _Walker, m: Module, value: SyntaxNode | None, depth: int, names: bool = True) -> bool:
        """Whether an argument can hold a path, by a look at its shape; *names*: also at what its names hold."""
        node = unwrap_expression(value)
        if node is None or depth > _MAX_DEPTH:
            return False
        again = partial(self._may_hold_one, walker, depth=depth + 1, names=names)
        if node.type in ("string", "template_string", "binary_expression"):
            text = node.text or b""
            return b"/" in text or b"dirname" in text or (node.type == "string" and _written(node) in self._folders_near(walker, m))
        if node.type in ("call_expression", "new_expression"):
            function = node.child_by_field_name("constructor") or node.child_by_field_name("function")
            return function is not None and _text(function).rpartition(".")[2] in _MAKES_A_PATH
        if node.type in ("object", "array"):
            return any(again(m, part.child_by_field_name("value") if part.type == "pair" else part) for part in node.named_children)
        if node.type == "spread_element":
            return bool(node.named_children) and again(m, node.named_children[0])
        if node.type == "ternary_expression":
            return any(again(m, node.child_by_field_name(side)) for side in ("consequence", "alternative"))
        if node.type == "member_expression" and (of := node.child_by_field_name("object")) is not None:
            if of.type == "meta_property":
                return True
            if of.type in ("new_expression", "call_expression"):  # ``new URL("./x.js", import.meta.url).href``
                return again(m, of)
        if node.type in _NAMES and _text(node) in ("__dirname", "__filename"):
            return True
        if not names or node.type not in (*_NAMES, "member_expression"):
            return False
        if node.type in _NAMES and (scope := self.tr.scope_of(m, node)) is not None and (parameter := _parameter(scope, node)) is not None:
            return _may_be_a_text(parameter[1].child_by_field_name("type"))
        held = self.tr.requests.declared(m, node)
        return held is not None and again(*held)

    def _folders_near(self, walker: _Walker, m: Module) -> frozenset[str]:
        """The names of the folders that a word in a file may mean, noted as asked by the file that is walked: a folder that comes later
        is nothing that anybody imports. The word may stand in another file, ``export const DIR = "migrations"``."""
        file = self.tr.relative(m.path)
        self.tr.of_settings(walker.m.path, "folders", "" if m.path == walker.m.path else file)
        return self.tr.resolver.folders_near(file)

    # -- the paths in an expression --------------------------------------------------------------------------------------

    def _leaves(
        self, walker: _Walker, m: Module, value: SyntaxNode | None, names: tuple[str, ...], depth: int
    ) -> Iterator[tuple[str, tuple[str, ...], str]]:
        """(text, names, function of its holes) of each path in an expression: in objects and lists, through constants."""
        node = unwrap_expression(value)
        if node is None or depth > _MAX_DEPTH or node.type in FUNCTIONS:
            return
        again = partial(self._leaves, walker, depth=depth + 1)
        if node.type == "array":
            for part in node.named_children:
                yield from again(m, part, names)
        elif node.type == "spread_element":
            yield from again(m, node.named_children[0] if node.named_children else None, names)
        elif node.type == "object":
            pairs = [
                (_text(part.child_by_field_name("key")).strip("\"'`"), part.child_by_field_name("value"))
                for part in node.named_children
                if part.type == "pair"
            ]
            beside = [text for _, held in pairs if held is not None and (text := _written(held))]
            for key, held in pairs:
                yield from again(m, held, (key, *beside))
            for part in node.named_children:
                if part.type in ("spread_element", "shorthand_property_identifier"):
                    yield from again(m, part, (_text(part), *beside) if part.type != "spread_element" else names)
        elif node.type == "ternary_expression":
            for side in ("consequence", "alternative"):
                yield from again(m, node.child_by_field_name(side), names)
        else:
            held = self.tr.requests.declared(m, node) if node.type in (*_NAMES, "member_expression") else None
            if held is not None and unwrap_expression(held[1]).type in ("object", "array"):
                yield from again(*held, names)
                return
            of: set[str] = set()
            # ``path.resolve("src/jobs")`` and ``${process.cwd()}/src/jobs``: from where the program is started
            text = self.tr.requests.text(m, node, beyond=partial(self._beyond, walker, of)).removeprefix(f"{ANY}/")
            if len(of) >= 2 or not _path_shaped(text):
                return
            for one in (text, *self._sources_of(walker, m, text)):
                if self._may_be_a_path(walker, m, one):
                    yield one, names, next(iter(of), "")

    def _beyond(self, walker: _Walker, of: set[str], m: Module, node: SyntaxNode, steps: int) -> str:
        """What the reader of texts cannot read: a path that a function makes, as for a load, and a parameter."""
        if node.type in _NAMES and (scope := self.tr.scope_of(m, node)) is not None:
            parameter = _parameter(scope, node)
            function = self._symbol_of(m, scope) if parameter is not None else None
            if parameter is None or function is None:
                return ANY
            of.add(function)
            return f"{_HOLE}{parameter[0]}{_HOLE}"
        return self.tr.loads.path(walker, m, node, steps, beyond=partial(self._beyond, walker, of))

    def _symbol_of(self, m: Module, function: SyntaxNode) -> str | None:
        """``name:Kind`` of the symbol that a function is."""
        line = function.start_point[0] + 1
        nodes = (n for n in self.tr.nodes_by_file.get(m.path, ()) if n.start_line == line and n.kind in _SYMBOLS)
        return next((n.id.partition(":")[2] for n in nodes), None)

    def _sources_of(self, walker: _Walker, m: Module, text: str) -> list[str]:
        """A package runs the build: ``entities: ["dist/**/*.entity.js"]`` are the files of ``src``."""
        file = self.tr.relative(m.path)
        if text.startswith(HERE):
            paths = {text[1:].lstrip("/")}
        elif "/" in text and not text.startswith((ANY, "/", _HOLE)) and not SCHEME.match(text):
            paths = {
                posixpath.normpath(posixpath.join(base, text)) for base in (self.tr.resolver.package_around(file), posixpath.dirname(file))
            }
        else:
            return []
        inside = sorted(path for path in paths if not path.startswith("..") and ANY not in path and _path_shaped(path))
        return sorted({f"{HERE}{source}" for path in inside for source in self.tr.of_settings(walker.m.path, "sources", path)})

    def _may_be_a_path(self, walker: _Walker, m: Module, text: str) -> bool:
        """Whether it leads somewhere in the project, or says that it is a path. Where it leads, the first folder is known already."""
        if not _path_shaped(text):
            return False
        if text.startswith((HERE, "./", "../", _HOLE)):
            return True
        if text.startswith((ANY, "/", "#", "@")) or SCHEME.match(text):
            return False
        return text.partition("/")[0] in self._folders_near(walker, m)


def _path_shaped(text: str) -> bool:
    """Check text before it can ask the filesystem or leave a saved question."""
    path = text.removeprefix(HERE)
    if len(path) > _MAX_PATH_CHARS or not path.strip(f"{ANY}./ ") or _NON_PATH_SIGNS.search(path):
        return False
    encoded = path.encode("utf-8")
    return len(encoded) <= _MAX_PATH_BYTES and all(len(part) <= _MAX_NAME_BYTES for part in encoded.split(b"/"))


def _with_a_note_too_many(held: Mapping[str, _Notes], asked: Set[str]) -> list[str]:
    """The files with a note of a call of a function that gives nothing on any more."""
    return sorted(path for path, notes in held.items() if any(_function_of(path, notes, call) not in asked for call in notes["calls"]))


def _function_of(path: str, notes: _Notes, call: _Call) -> str:
    """The function that a call in the notes of a file means, by its id: the notes leave out the folder that a mount puts before a path."""
    return f"{path.removesuffix(notes['file'])}{call['file']}:{call['function']}"


def _parameter(function: SyntaxNode, name: SyntaxNode) -> tuple[int, SyntaxNode] | None:
    """The parameter of a function that a name means, with its number."""
    text = _text(name)
    those = enumerate(parameters(function) if function.type in FUNCTIONS else ())
    return next(((i, p) for i, p in those if _text(p.child_by_field_name("pattern") or p) == text), None)


def _first_name(node: SyntaxNode | None) -> str:
    """``yargs`` of ``yargs(argv).commandDir``, ``Umzug`` of ``new Umzug({ … })``."""
    while node is not None and node.type in ("member_expression", "call_expression", "new_expression", "await_expression"):
        inner = node.child_by_field_name("object") or node.child_by_field_name("function") or node.child_by_field_name("constructor")
        node = inner or (node.named_children[0] if node.type == "await_expression" and node.named_children else None)
    return _text(node) if node is not None and node.type == "identifier" else ""


def _exported_value(statement: SyntaxNode) -> SyntaxNode | None:
    """What a statement of a module exports as its default, or as ``module.exports``."""
    if statement.type == "export_statement":
        return statement.child_by_field_name("value")
    inner = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
    if inner is not None and inner.type == "assignment_expression" and _text(inner.child_by_field_name("left")) == "module.exports":
        return inner.child_by_field_name("right")
    return None


def _is_exported(node: SyntaxNode) -> bool:
    """Whether an expression stands in what its module exports, also through a name: ``const config = defineConfig({ … })``."""
    name, up = "", node.parent
    while up is not None and up.parent is not None and up.parent.parent is not None:
        if up.type == "variable_declarator":
            name = _text(up.child_by_field_name("name"))
        node, up = up, up.parent
    if up is None or up.parent is None:
        return False
    if (value := _exported_value(up)) is not None:
        return value.start_byte <= node.start_byte and node.end_byte <= value.end_byte
    given = (unwrap_expression(_exported_value(statement)) for statement in up.parent.named_children) if name else ()
    return any(value is not None and value.type == "identifier" and _text(value) == name for value in given)


def _may_be_a_text(annotation: SyntaxNode | None) -> bool:
    """Whether the type of a parameter lets it be a path: ``string``, ``string[]``, ``any``, or none is written."""
    return annotation is None or any(name in _text(annotation) for name in ("string", "any", "unknown", "URL"))


def _text(node: SyntaxNode | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


def _written(node: SyntaxNode) -> str:
    """A string, or the pattern of ``find: /^@shop\\//``, as it is written; "" for anything else."""
    return _text(node).strip("\"'`/") if node.type in ("string", "regex") else ""


# -- what dead code asks -----------------------------------------------------------------------------------------------


def given_paths(graph: KnowledgeGraph) -> list[Handed]:
    """The paths that the project's code gives to packages."""
    said = [(n, held) for n in graph.iter_nodes() if n.kind == NodeKind.FILE and (held := (n.metadata or {}).get(GIVEN))]
    if not said:
        return []
    mounts = {node.file_path: node.file_path.removesuffix(held["file"]) for node, held in said}  # the paths in the notes have none
    calls: _Calls = defaultdict(list)
    for node, held in said:
        for call in held["calls"]:
            calls[mounts[node.file_path] + call["file"], call["function"]].append((node.file_path, call["texts"]))
    imported = {e.target_id for e in graph.get_edges(EdgeType.IMPORTS)}
    out: list[Handed] = []
    for node, held in said:
        settings = held["settings"] if node.id not in imported else ()
        for one in (*held["texts"], *settings):
            reason = f"is given to {one['to'] or 'the tool that reads this file'} in {node.file_path}:{one['line']}"
            for text, by in _filled(one["text"], node.file_path, one["of"], calls, 0):
                bases = (mounts[by],) if text.startswith(HERE) else _folders_around(by)
                path = text.removeprefix(HERE).replace(ANY, "**")
                is_setting = one["exported"] and node.id not in imported
                out.append(Handed(path, bases, reason, node.file_path, tuple(one["names"]), one["to"], is_setting))
    return out


_Calls = dict[
    tuple[str, str], list[tuple[str, Mapping[str, list[str]]]]
]  # (file, function) -> (file of the call, parameter -> text, its function)


def _filled(text: str, file: str, of: str, calls: _Calls, depth: int) -> Iterator[tuple[str, str]]:
    """(text, the file from which it is relative) with what the calls of a function put into its holes."""
    holes = _HOLES.findall(text)
    if not holes:
        yield text, file
        return
    for caller, texts in calls.get((file, of), ()) if depth < _MAX_DEPTH else ():
        if all(hole in texts for hole in holes):
            put = _HOLES.sub(lambda found: texts[found[1]][0], text)  # noqa: B023
            if HERE not in put[1:]:  # else a path from the root would stand inside another
                yield from _filled(put, caller, next((texts[hole][1] for hole in holes if texts[hole][1]), ""), calls, depth + 1)


def _folders_around(file: str) -> tuple[str, ...]:
    """The folder of a file and those around it, for a path that is relative to nobody knows what: the file, or where a program is started."""
    parts = posixpath.dirname(file).split("/")
    return tuple("/".join(parts[:i]) for i in range(len(parts), -1, -1))
