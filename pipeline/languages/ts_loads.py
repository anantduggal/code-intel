"""Which files TypeScript and JavaScript code loads by a path that is not written out: ``import(`./plugins/${name}.ts`)``,
``require(path.join(__dirname, name))``, ``import.meta.glob("./plugins/*.ts")``, ``require.context("./plugins")``. And which files an
import may mean that leads to none, as through an alias that only the bundler knows.

What is found stays on the File node as globs (``LOADS``) and not as links: a file that is added later may be meant, too. Dead code asks
which files are (:func:`loaded_exports`), in each build and update.
"""

from __future__ import annotations

import posixpath
import re
import weakref
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import partial
from itertools import takewhile
from typing import TYPE_CHECKING, NotRequired, TypedDict

from code_intel.constants import LOADS, EdgeType, NodeKind
from pipeline.frameworks.route_match import ANY
from pipeline.globs import Glob, fixed_start, literal
from pipeline.languages.ts_builtins import ARRAY_CALLBACKS
from pipeline.ts_parser import loads_a_whole, taken_from, unwrap_expression
from pipeline.ts_scopes import FUNCTIONS, names_bound_by, parameters

if TYPE_CHECKING:
    from tree_sitter import Node as SyntaxNode

    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Node
    from pipeline.languages.ts_calls import Module, TsCallTracer, _Walker
    from pipeline.languages.ts_requests import Beyond

_GLOBS = frozenset({"glob", "globEager", "context", "webpackContext"})
HERE = "\1"  # before a path that begins at the root of the repository
PATHS = frozenset({"path", "node:path", "path/posix", "node:path/posix"})
_URLS = frozenset({"url", "node:url"})
SCHEME = re.compile(r"[a-zA-Z][\w+.-]*:")  # ``virtual:pwa``, ``npm:koa``, ``https://``: no alias of a folder
_ENDINGS = ("ts", "tsx", "js", "jsx", "mts", "cts", "mjs", "cjs")
#: The compiled name may be written for the source: ``import("./one.js")`` loads one.ts.
_WRITTEN = {"js": ("js", "ts", "tsx", "jsx"), "jsx": ("jsx", "tsx"), "mjs": ("mjs", "mts", "ts", "js"), "cjs": ("cjs", "cts", "ts", "js")}


class Load(TypedDict):
    globs: list[str]  # the files that are meant, from the root of the repository
    without: NotRequired[list[str]]
    test: NotRequired[tuple[str, str]]  # a regular expression over ``./`` and the path below the folder, and that folder
    sure: bool  # else they may be meant
    takes: str  # WHOLE, DEFAULT or the name of the one export
    line: NotRequired[int]
    specifier: NotRequired[str]


WHOLE, DEFAULT = "*", "default"


class Loads:
    """What the walk over the files finds."""

    def __init__(self, tracer: TsCallTracer) -> None:
        self.tr: TsCallTracer = weakref.proxy(tracer)  # its owner, see Requests
        self.found: dict[str, dict[str, object]] = {}  # file -> what LOADS says of it

    def _add(self, path: str, load: Load) -> None:
        # without the folder that the TypeScript stages put before a path: a graph that is joined to another moves the paths
        held = self.found.setdefault(path, {"file": _inside(path), "loads": []})["loads"]
        assert isinstance(held, list)
        held.append(load)

    # -- imports that lead to no file ----------------------------------------------------------------------------------

    def file(self, path: str, imports: Iterable[Mapping[str, object]]) -> None:
        """The imports of a file that the walk begins with. Only a file whose path ends like the import can be meant."""
        file = _inside(path)
        for item in imports:
            source = str(item["source"])
            if source.startswith(".") or item.get("type_only") or SCHEME.match(source):
                continue
            if (
                self.tr.resolver.is_dependency(source, file)
                or self.tr.resolver.resolve(source, file, _text_of(item.get("loaded_by"))) is not None
            ):
                continue
            named = item.get("specifiers")
            specifiers = named if isinstance(named, list) else []
            takes = WHOLE if item.get("whole") else DEFAULT if any(s.get("default") or s["name"] == "default" for s in specifiers) else None
            if takes is None and "loaded_by" in item:
                takes = DEFAULT  # ``import("~/x")`` and ``require("~/x")``: what is done with it is not said
            if takes is not None:
                self._add(path, {"globs": [], "sure": False, "takes": takes, "specifier": source})

    # -- calls ---------------------------------------------------------------------------------------------------------

    def call(self, walker: _Walker, call: SyntaxNode, arguments: list[SyntaxNode]) -> None:
        fn = call.child_by_field_name("function") if arguments else None
        kind = fn.type if fn is not None else ""
        if fn is None or kind not in ("import", "identifier", "member_expression"):
            return
        if kind != "member_expression":
            if kind == "import" or self._is_require(walker, fn):
                self._computed(walker, call, arguments[0], kind != "import")
            return
        way = _text(fn.child_by_field_name("property"))
        owner = unwrap_expression(fn.child_by_field_name("object")) if way in _GLOBS else None  # nearly every call ends here
        if owner is None:
            return
        if owner.type == "meta_property" and way != "context":
            (self._context if way == "webpackContext" else self._glob)(walker, call, arguments)
        elif way == "context" and self._is_require(walker, owner):
            self._context(walker, call, arguments)

    def _is_require(self, walker: _Walker, name: SyntaxNode) -> bool:
        return _text(name) == "require" and not walker.m.own_require and walker.lookup("require") is None

    def _computed(self, walker: _Walker, call: SyntaxNode, path: SyntaxNode, is_require: bool) -> None:
        """``import(`./plugins/${name}.ts`)``. A path that is written out is an import as any other, ts_import_resolver.py follows it."""
        path = unwrap_expression(path)
        if path.type in ("string", "template_string") and not any(c.type == "template_substitution" for c in path.named_children):
            return
        root = walker.m.tree.root_node
        takes = WHOLE if loads_a_whole(call, is_require, root, root.text or b"") else DEFAULT
        named = [] if is_require else [taken["name"] for taken in taken_from(call, is_require)]
        if takes == DEFAULT and named and DEFAULT not in named:
            return  # ``const { setup } = await import(path)``: the names that a file reads speak for these
        texts = {self._read(walker, one, m).removeprefix("file://") for m, one in self._ways(walker.m, path)}
        for place, sure in (found for text in sorted(texts) for found in self._places(walker.m.path, text)):
            # Of a file that only may be meant, no more than its default: the names that a file reads speak for the other exports, and
            # one ``require(path)`` would else put a whole project in doubt.
            of_it = takes if sure else DEFAULT
            self._add(walker.m.path, {"globs": with_endings(place), "sure": sure, "takes": of_it, "line": call.start_point[0] + 1})

    def _ways(self, m: Module, path: SyntaxNode) -> list[tuple[Module, SyntaxNode]]:
        """(module, expression) for each value that a path may have: ``dev ? "./a.js" : "./b.js"``, and ``for (const path of paths)`` or
        ``paths.map((path) => import(path))`` over a list that is written out. One that code may change holds more than is written."""
        if path.type == "ternary_expression":
            sides = [path.child_by_field_name("consequence"), path.child_by_field_name("alternative")]
            return [way for side in sides if side is not None for way in self._ways(m, side)]
        gone_through = _gone_through(path) if path.type == "identifier" else None
        if gone_through is None:
            return [(m, path)]
        home, array = (m, gone_through) if gone_through.type == "array" else self.tr.requests.declared(m, gone_through) or (m, path)
        if array.type != "array":
            return [(m, path)]
        written = [(home, one) for one in array.named_children if one.type != "comment"]
        return [*written, (m, path)] if gone_through is not array and self._may_grow(m, home, array) else written

    def _may_grow(self, m: Module, home: Module, array: SyntaxNode) -> bool:
        """Whether some code may add to a list that has a name: in its file, or in another one that can reach it."""
        holder = array.parent
        while holder is not None and holder.type != "variable_declarator":
            holder = holder.parent
        name = _text(holder.child_by_field_name("name")) if holder is not None else ""
        is_exported = any(export[:2] == ("local", name) for export in home.exports.values())
        return home is not m or is_exported or self.tr.requests.changes.may_grow(home, array)

    def _glob(self, walker: _Walker, call: SyntaxNode, arguments: list[SyntaxNode]) -> None:
        """``import.meta.glob(["./plugins/*.ts", "!**/x.ts"], { import: "default" })`` (https://vite.dev/guide/features#glob-import)."""
        requests = self.tr.requests
        listed = arguments[0].named_children if arguments[0].type == "array" else [arguments[0]]
        texts = [self._read(walker, part) for part in listed if part.type != "comment"]
        options = arguments[1] if len(arguments) > 1 else None
        if any(requests.option(walker.m, options, name) is not None for name in ("as", "query")):
            return  # the text of the files or their addresses; none of them runs
        wanted = requests.option(walker.m, options, "import")
        takes = requests.text(walker.m, wanted) if wanted is not None else WHOLE
        app, places, without = self.tr.resolver.app_of(_inside(walker.m.path)), [], []
        for text in texts:
            pattern = text.removeprefix("!")
            if pattern.startswith("/"):  # from the root of the project
                pattern = f"{HERE}{posixpath.join(app, pattern.lstrip('/'))}"
            elif pattern.startswith("**"):
                pattern = f"{HERE}{posixpath.join(posixpath.dirname(_inside(walker.m.path)), pattern)}"
            found = self._places(walker.m.path, pattern, is_glob=True)
            if text.startswith("!"):
                without += [place for place, _ in found]
            else:
                places += found
        for sure in (True, False):
            if globs := [place for place, known in places if known == sure]:
                load: Load = {"globs": globs, "sure": sure, "takes": WHOLE if ANY in takes else takes, "line": call.start_point[0] + 1}
                self._add(walker.m.path, {**load, "without": without} if without else load)

    def _context(self, walker: _Walker, call: SyntaxNode, arguments: list[SyntaxNode]) -> None:
        """``require.context("./plugins", true, /\\\\.ts$/)`` (https://webpack.js.org/guides/dependency-management/#requirecontext)."""
        requests, m = self.tr.requests, walker.m
        if len(arguments) > 1 and arguments[1].type == "object":  # import.meta.webpackContext
            deep, test = (requests.option(m, arguments[1], name) for name in ("recursive", "regExp"))
        else:
            deep, test = (*arguments[1:3], None, None)[:2]
        for place, sure in self._places(m.path, self._read(walker, arguments[0]).rstrip("/")):
            folder = place.rstrip("/")
            below = "*" if deep is not None and deep.type == "false" else "**"
            load: Load = {
                "globs": [f"{folder}/{below}" if folder else below],
                "sure": sure,
                "takes": WHOLE,
                "line": call.start_point[0] + 1,
            }
            if test is not None and test.type == "regex" and (pattern := _as_python(test)) is not None:
                load["test"] = (pattern, fixed_start(folder))
            self._add(m.path, load)

    # -- paths ---------------------------------------------------------------------------------------------------------

    def _places(self, path: str, text: str, is_glob: bool = False) -> list[tuple[str, bool]]:
        """The globs that a path means, from the root of the repository, each with whether it says which files are meant. What stands before
        the first computed part has to say it: a start that the file itself has, too, as in ``./${name}`` beside it, says nothing."""
        file = _inside(path)
        write = str if is_glob else literal
        if text.startswith(HERE):
            whole = [text[1:]]
        elif text in (".", "..") or text.startswith(("./", "../")):
            whole = [posixpath.join(posixpath.dirname(file), text)]
        elif text.startswith((ANY, "/")):
            return [(_glob_of(text if text.startswith(ANY) else f"{ANY}{text}", write), False)]
        elif SCHEME.match(text) or self.tr.resolver.is_dependency(text, file):
            return []
        elif not (whole := self.tr.resolver.places(text, file)):
            rest = text.partition("/")[2]  # what an alias stands for is not known; behind it the path is the file's
            return [(_glob_of(f"{ANY}/{rest}", write), False)] if rest.strip(f"{ANY}/") else []
        out = []
        for place in map(posixpath.normpath, whole):
            if not place.startswith(".."):
                start = place.partition(ANY)[0]
                out.append((_glob_of("" if place == "." else place, write), is_glob or ANY not in place or not file.startswith(start)))
        return out

    def _read(self, walker: _Walker, node: SyntaxNode, m: Module | None = None) -> str:
        return self.tr.requests.text(m or walker.m, node, beyond=partial(self.path, walker))

    def path(self, walker: _Walker, m: Module, node: SyntaxNode, steps: int, beyond: Beyond | None = None) -> str:
        """The path that an expression gives: ``path.join(__dirname, "plugins", name)``, ``new URL("./x.ts", import.meta.url).href``."""
        read = partial(self.tr.requests.text, m, steps=steps + 1, beyond=beyond or partial(self.path, walker))
        file = _inside(m.path)
        if node.type == "identifier" and self.tr.is_builtin(m, node):
            return {"__dirname": f"{HERE}{posixpath.dirname(file)}", "__filename": f"{HERE}{file}"}.get(_text(node), ANY)
        if node.type == "member_expression":
            of, name = node.child_by_field_name("object"), _text(node.child_by_field_name("property"))
            if of is not None and of.type == "meta_property":
                return {"dirname": f"{HERE}{posixpath.dirname(file)}", "filename": f"{HERE}{file}", "url": f"{HERE}{file}"}.get(name, ANY)
            return read(of) if name in ("href", "pathname") else ANY
        if node.type not in ("call_expression", "new_expression"):
            return ANY
        given = node.child_by_field_name("arguments")
        arguments = [a for a in given.named_children if a.type != "comment"] if given is not None else []
        here = walker if walker.m is m else type(walker)(self.tr, m)
        fn = node.child_by_field_name("function")
        of = fn.child_by_field_name("object") if fn is not None and fn.type == "member_expression" else None
        last = _text(fn).rpartition(".")[2]
        if last == "resolve" and of is not None and arguments and (of.type == "meta_property" or self._is_require(here, of)):
            text = read(arguments[0])  # ``require.resolve("./x")``, ``import.meta.resolve("./x")``: the file that a load would take
            return _joined([f"{HERE}{posixpath.dirname(file)}", text]) if text.startswith(".") else ANY
        origin = here.origin(node)
        package, way = origin if origin is not None else ("", "")
        name = way.rpartition(".")[2]
        if node.type == "new_expression":
            if (package, way) != ("", "URL") or not arguments:
                return ANY
            text, base = read(arguments[0]), read(arguments[1]) if len(arguments) > 1 else ""
            return _joined([HERE + posixpath.dirname(base[1:]), text]) if base.startswith(HERE) and text.startswith((".", ANY)) else text
        if package in _URLS and name in ("pathToFileURL", "fileURLToPath") and arguments:
            return read(arguments[0])
        if package in PATHS and name == "dirname" and arguments:
            inner = read(arguments[0])
            return f"{HERE}{posixpath.dirname(inner[1:].rstrip('/'))}" if inner.startswith(HERE) and ANY not in inner else ANY
        if package in PATHS and name in ("join", "resolve"):
            text = _joined([read(a) for a in arguments])
            return text if name == "join" or text.startswith((HERE, ANY)) else f"{ANY}/{text}"  # from where the program is started
        return read(of) if of is not None and last == "toString" else ANY


def _text(node: SyntaxNode | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


def _text_of(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _inside(path: str) -> str:
    return path.removeprefix("frontend/")


def _joined(parts: list[str]) -> str:
    text = "/".join([parts[0], *(part.lstrip("/") for part in parts[1:])]) if parts else ANY
    if f"{ANY}/.." in text:
        return ANY
    mark, rest = (HERE, text[1:].lstrip("/")) if text.startswith(HERE) else ("", text)  # a file at the root has no folder
    keep = "./" if not mark and rest.startswith("./") else ""
    end = "/" if rest.endswith("/") else ""  # an address is resolved against the folder before its last slash
    return f"{mark}{keep}{posixpath.normpath(rest).rstrip('/')}{end}"


def _gone_through(name: SyntaxNode) -> SyntaxNode | None:
    """The list of which a name is each element in turn: that of the ``for (... of list)`` or ``list.map((name) => ...)`` that binds it."""
    text, around = _text(name), name.parent
    while around is not None and text not in names_bound_by(around):
        around = around.parent
    if around is None:
        return None
    if around.type == "for_in_statement":
        plain = _text(around.child_by_field_name("left")) == text and _text(around.child_by_field_name("operator")) == "of"
        return unwrap_expression(around.child_by_field_name("right")) if plain else None
    given = around.parent
    call = given.parent if given is not None and given.type == "arguments" and given.named_children[0] == around else None
    of = call.child_by_field_name("function") if call is not None and around.type in FUNCTIONS else None
    first = next(iter(parameters(around)), None) if of is not None and of.type == "member_expression" else None
    if of is None or first is None or _text(first.child_by_field_name("pattern") or first) != text:
        return None
    return unwrap_expression(of.child_by_field_name("object")) if _text(of.child_by_field_name("property")) in ARRAY_CALLBACKS else None


def _glob_of(path: str, write: Callable[[str], str]) -> str:
    """The glob of a path with computed parts. Such a part may hold folders, too."""
    return "**".join(map(write, path.split(ANY)))


def with_endings(glob: str) -> list[str]:
    """The globs of the source files that a path to load means, which may leave its ending out or name the compiled file."""
    start, _, ending = glob.rpartition(".")
    if glob.endswith("**"):
        return [glob]
    if ending in _ENDINGS:
        return [f"{start}.{written}" for written in _WRITTEN.get(ending, (ending,))]
    endings = ",".join(_ENDINGS)
    return [f"{glob.rstrip('/')}.{{{endings}}}", f"{glob.rstrip('/')}/index.{{{endings}}}"]


def _as_python(regex: SyntaxNode) -> str | None:
    """A regular expression of JavaScript as Python writes it; None where Python cannot read it."""
    pattern = _text(regex.child_by_field_name("pattern"))
    flags = "(?i)" if "i" in _text(regex.child_by_field_name("flags")) else ""
    try:
        return re.compile(
            flags + pattern.replace("(?<", "(?P<").replace("(?P<=", "(?<=").replace("(?P<!", "(?<!").replace("\\/", "/")
        ).pattern
    except re.error:
        return None


# -- what dead code asks -----------------------------------------------------------------------------------------------


@dataclass
class _Exports:
    default: set[str] = field(default_factory=set)
    every: set[str] = field(default_factory=set)
    passed_on: set[str] = field(default_factory=set)  # files


def loaded_exports(graph: KnowledgeGraph) -> tuple[dict[str, set[str]], dict[str, str]]:
    """(id of a File -> the exports that it loads by a path which is not written out, export -> why it may be loaded)."""
    files = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and (n.metadata or {}).get(LOADS)]
    if not files:
        return {}, {}
    exports = _exports(graph)
    named = _by_name(exports)
    used: dict[str, set[str]] = defaultdict(set)
    perhaps: dict[str, str] = {}
    for loader in files:
        said = (loader.metadata or {})[LOADS]
        mount = loader.file_path.removesuffix(said["file"])
        for load in said["loads"]:
            meant = _ending_like(load["specifier"], named) if "specifier" in load else _matching(load, mount, exports)
            taken = {i for file in meant for i in _taken(load["takes"], file, exports)}
            if load["sure"]:
                used[loader.id] |= taken
            for symbol in taken if not load["sure"] else ():
                perhaps.setdefault(symbol, _reason(load, loader))
    return used, perhaps


def _exports(graph: KnowledgeGraph) -> dict[str, _Exports]:
    exports: dict[str, _Exports] = defaultdict(_Exports)
    for node in graph.iter_nodes():
        marks = node.metadata or {}
        if (
            node.kind == NodeKind.METHOD or not marks.get("exported") or "default_export" not in marks
        ):  # a method has the marks of its class
            continue
        exports[node.file_path].every.add(node.id)
        if marks["default_export"]:
            exports[node.file_path].default.add(node.id)
    for edge in graph.get_edges(EdgeType.IMPORTS):
        if (
            edge.metadata.get("reexport")
            and (source := graph.get_node(edge.source_id)) is not None
            and (target := graph.get_node(edge.target_id))
        ):
            exports[source.file_path].passed_on.add(target.file_path)
    return dict(exports)


def _by_name(files: Iterable[str]) -> dict[str, list[tuple[str, list[str]]]]:
    """The last name of an import that leads to a file -> the file and the parts of that import: ``card`` for plugins/card.ts and
    plugins/card/index.ts."""
    named: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    for file in files:
        parts = file.rpartition(".")[0].split("/")
        for way in [parts, parts[:-1]] if parts[-1] == "index" and len(parts) > 1 else [parts]:
            named[way[-1]].append((file, way))
    return named


def _ending_like(specifier: str, named: Mapping[str, list[tuple[str, list[str]]]]) -> set[str]:
    """The files whose path ends most like an import that leads to none: ``~/plugins/one`` is a file plugins/one.ts, else one.ts."""
    parts = [part for part in specifier.split("/") if part]
    parts = parts[1:] or parts  # the first one stands for a folder
    stem, _, ending = parts[-1].rpartition(".") if parts else ("", "", "")
    parts[-1:] = [stem] if ending in _ENDINGS else parts[-1:]
    alike = (
        [
            (len(list(takewhile(lambda pair: pair[0] == pair[1], zip(reversed(parts), reversed(way), strict=False)))), file)
            for file, way in named.get(parts[-1], ())
        ]
        if parts
        else []
    )
    return {file for size, file in alike if size == max(alike)[0]}


def _matching(load: Load, mount: str, files: Iterable[str]) -> Iterator[str]:
    inside = [file[len(mount) :] for file in files if file.startswith(mount)]
    without = [Glob(glob) for glob in load.get("without", ())]
    test, folder = load.get("test", ("", ""))
    for glob, start in ((Glob(glob), fixed_start(glob)) for glob in load["globs"]):
        for file in inside:
            if not file.startswith(start) or not glob.matches(file) or any(out.matches(file) for out in without):
                continue
            if not test or re.search(test, f"./{file[len(folder) :].lstrip('/')}"):
                yield mount + file


def _taken(takes: str, file: str, exports: Mapping[str, _Exports]) -> set[str]:
    """What a load of a file uses: all that it exports, with what it passes on; its default; or one name."""
    if takes == DEFAULT:
        return exports[file].default
    reached, todo = {file}, [file]
    while todo:
        held = exports.get(todo.pop())
        more = held.passed_on - reached if held is not None else set()
        reached |= more
        todo += more
    every = set().union(*(exports[path].every for path in reached if path in exports))
    return every if takes == WHOLE else {symbol for symbol in every if symbol.split(":")[1] == takes}


def _reason(load: Load, loader: Node) -> str:
    if "specifier" in load:
        return f'may be what {loader.file_path} imports as "{load["specifier"]}", which leads to no file'
    return f"may be loaded in {loader.file_path}:{load.get('line')}, by a path that is computed"
