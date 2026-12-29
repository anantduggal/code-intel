"""Go: definitions by a tree-sitter query, imports by go.mod module path, calls with local type inference.

Graph model (same id shapes as Python):
  Function  ``{path}:{name}:Function``          qualified ``{import_path}:{name}``
  Method    ``{path}:{Type}.{name}:Method``     qualified ``{import_path}:{Type}.{name}``, DEFINES from its type;
                                                an interface's methods too
  Type      ``{path}:{Type}:Class|Interface|TypeAlias``
  IMPORTS   file -> every non-test file of an imported package of the module; file -> ExternalModule otherwise
  CALLS     same package (tier same_file; metadata scope file|package), imported package (import_resolved),
            method on a receiver of known type (receiver_method, 0.8). A call through an interface links to the
            interface's method, whose metadata ``dispatches`` names the method that those it may run IMPLEMENT.
            Function-value calls are not resolved; builtins and type conversions are not calls.
  USES_TYPE a function, method, type or file (package variables) -> each type of the module it names; metadata context
            param, return, body or type. A receiver is no use of its type.
  IMPLEMENTS a type and its method -> the interface and its method (0.5: Go declares no such intent, and a changed
            interface breaks the code that turns the type into it, not the type)

Go build rules apply (``go help packages``): a package in a directory named ``testdata`` or starting with ``_`` or ``.`` is
left out of ``./...``, so it is read only when a package that is read imports it; ``vendor/`` holds other modules and is
skipped; ``_test.go`` files are kept (is_test), an external test package ``foo_test`` gets the import path ``<pkg>_test``.
A file marked "Code generated ... DO NOT EDIT" above its package clause is read like any other; it and what it declares
carry ``metadata["generated"]`` and get no dead-code verdict.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Container, Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from functools import cache, partial, reduce
from itertools import count
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, ClassVar

from code_intel.constants import BUILT, EMBEDDED, GO_POSITIONAL_LITERALS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, in_order
from code_intel.models import Edge, Node
from pipeline import repo_files
from pipeline.languages import cgo
from pipeline.languages.base import BaseLanguagePlugin
from pipeline.languages.engine import Grammar, LanguageSpec, text
from pipeline.languages.go_build import (
    Candidate,
    Needed,
    Way,
    build_condition,
    build_rank,
    compiled_beside,
    compiled_with,
    head_of,
    imported_paths,
    in_one_build,
    meant,
    nearest,
    possible,
    programs,
    together,
)
from pipeline.languages.go_fields import MEMBER_TIER, Members, Uses, fields_of, value_of
from pipeline.languages.go_handover import FactoryValue, Handover
from pipeline.languages.go_kept import Item, as_text, digest_of, key_of, of_text
from pipeline.languages.go_modules import OtherModules, is_unlisted, module_path, oldest_go
from pipeline.languages.go_of_a_library import NOTES, Notes, OfALibrary, can_hold_a_function, with_what_can_run
from pipeline.languages.go_outside import Outline, Outside
from pipeline.languages.go_parse import (
    Asking,
    Texts,
    declarations,
    instantiated,
    own_type_parameters,
    parse_go,
    part,
    settled,
    type_param_nodes,
)
from pipeline.languages.go_roots import mark_roots
from pipeline.languages.go_std import std_declarations, std_name
from pipeline.languages.go_std_cache import StandardLibrary
from pipeline.languages.go_tables import VERSION, Ask, Compared, Tables, compared, has_a_word_of, spelled, to_follow
from pipeline.languages.go_types import (
    ERROR,
    ERROR_METHODS,
    GO_BASIC_TYPES,
    TYPE_PARAMETER,
    UNKNOWN,
    EitherOf,
    FuncOf,
    GoType,
    InterfaceOf,
    ListOf,
    ParamOf,
    Signature,
    StructOf,
    TypeRef,
    agreed,
    declares_plain,
    filled,
    in_place_id,
    instances,
    names_around,
    numbered_params,
    read_type,
    repeated,
    signature,
    substitute,
    type_arguments,
    type_bounds,
    type_key,
)
from pipeline.source import Places, read_source, written_at

if TYPE_CHECKING:
    from tree_sitter import Node as SyntaxNode
    from tree_sitter import Tree

logger = logging.getLogger(__name__)

GO_BUILTINS = frozenset(
    "append cap clear close complex copy delete imag len make max min new panic print println real recover".split()
)
SPEC = LanguageSpec(
    id="go",
    extensions=frozenset({".go"}),
    grammar_module="tree_sitter_go",
    queries=("go.scm",),
    builtins=GO_BUILTINS,
    default_excludes=("vendor/",),
)
_BUILTIN_TYPE = re.compile(  # what may be the declaration of a type with a builtin one's name; no file begins with one
    rb"[\n;][ \t]*(?:type[ \t]+)?(?:" + b"|".join(sorted(name.encode() for name in GO_BASIC_TYPES)) + rb")[ \t]+[\w=*\[(]")
_MAIN = re.compile(rb"^func[ \t]+main[ \t]*\(", re.M)
_EVERY_BUILD = 2  # see build_rank
_LONGEST = 1 << 16  # characters of a type without its aliases; of a longer one is not known what it is, so it may fit
_WORD = re.compile(r"(\.\.\.)?([^\s(),*\[\]]+)")  # a name in a signature, after the dots of a variadic parameter
_GENERATED = re.compile(r"^// Code generated .* DO NOT EDIT\.$", re.M)


@dataclass
class Local:
    """What a name means in a block: a variable of a type, None when it could not be read, or a type."""

    type: GoType | None = None
    is_type: bool = False
    type_id: str | None = None  # the node of a type declared in a function
    given: tuple[GoType, ...] = ()  # to a variable whose type is not known: the types of the values assigned so far
    factory_value: FactoryValue | None = None
    factory_fields: dict[str, tuple[int, ...]] | None = None
    changed: bool = False
    factory_frame: int | None = None

    def give(self, t: GoType | None) -> None:
        """A value is assigned. It is of the variable's type or fits its interface (Go spec, "Assignability"), so where the
        type is not known the variable may hold one of this type."""
        if t is not None and self.type is None and not self.is_type and t not in self.given:
            self.given = (*self.given, t)


@dataclass
class TypeInfo:
    node_id: str
    kind: NodeKind
    methods: dict[str, str] = field(default_factory=dict)  # name -> node id
    underlying: GoType | None = None  # what the type is declared as; None for an interface
    embedded: tuple[GoType, ...] = ()
    bounds: tuple[GoType | None, ...] = ()  # of a generic type: what each type parameter must satisfy
    plain: bool = False  # `type Level int`, by each declaration of it


@dataclass
class Given:
    """What one declaration of a function, a method or a package variable gives its type: the value of a variable, or the
    type that is written."""

    file: GoFile
    source: bytes = b""
    start: tuple[int, int] = (0, 0)
    result: int = 0  # which of the results, when it is a call that gives several
    written: GoType | None = None
    at: int = 0  # the byte where the value starts


@dataclass(frozen=True)
class Twins:
    """The declarations of one name in files of different builds."""

    nodes: tuple[str, ...]  # "" for a variable, which has none
    conditions: tuple[str, ...]  # build_condition of each


@dataclass(frozen=True)
class Selected:
    """What `x.name` is in some of the builds of a file."""

    of: GoType | None  # the type of x there
    node: str | None = None  # of a method
    type: GoType | None = None
    is_field: bool = False
    key: Signature | None = None  # of a method
    likely: bool = True  # whether the plain build is one of them, or the machine decides
    plain: bool = False  # a field of a type of Go itself (`int`), which ``type`` does not say

    @property
    def found(self) -> bool:
        return self.is_field or self.node is not None or self.type is not None


@dataclass(frozen=True)
class _At:
    """A type whose methods and fields a value has, on the way down to what a selector means."""

    type: GoType | None
    of: GoType | None  # the type of the value, as far as the way says which
    place: int = 0  # see Candidate
    way: Way = ()
    twice: bool = False
    made_from: bool = False  # by `type T this`: it has the methods of an interface only


@dataclass
class GoPackage:
    import_path: str
    name: str
    files: list[str] = field(default_factory=list)  # graph paths
    funcs: dict[str, str] = field(default_factory=dict)  # name -> node id
    tagged_funcs: dict[str, str] = field(default_factory=dict)  # the same where the name counts as a variable or a type
    func_types: dict[str, GoType | None] = field(default_factory=dict)  # `name` or `Type.method` -> its type
    types: dict[str, TypeInfo] = field(default_factory=dict)
    # alias -> build_rank, build_condition and what it stands for, of each declaration
    aliased: dict[str, list[tuple[int, str, GoType | None]]] = field(default_factory=dict)
    var_types: dict[str, GoType | None] = field(default_factory=dict)  # package variables whose type is known
    # package variable -> the package and name it is set from, and the build_condition of the file that sets it
    held: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    # what the others have their type from, a declaration each, see var_type
    var_values: dict[str, list[Given]] = field(default_factory=dict)
    given: dict[str, list[Given]] = field(default_factory=dict)  # `name` or `Type.method` -> what each declaration gives it
    # type -> what each declaration makes it: the file, the type, and whether it is an alias
    shapes: dict[str, list[tuple[GoFile, GoType | None, bool]]] = field(default_factory=dict)
    ranks: dict[str, int] = field(default_factory=dict)  # declared name -> build_rank of the file that declares it
    hides: frozenset[str] = frozenset()  # the builtin types that the package declares anew
    declared: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # name -> node and build_condition of each declaration

    def takes(self, name: str, rank: int, node_id: str = "", condition: str = "") -> bool:
        """Whether a declaration of ``name`` (``Type.method`` for a method) is the one the package means: the first,
        or one that a default build compiles more surely than the one known."""
        if node_id:
            self.declared.setdefault(name, []).append((node_id, condition))
        if name in self.ranks and self.ranks[name] >= rank:
            return False
        self.ranks[name] = rank
        return True

    def node_of(self, name: str) -> str:
        """The node that ``name``, or ``Type.method``, links to."""
        type_name, _dot, method = name.rpartition(".")
        if type_name:
            return self.types[type_name].methods.get(method, "") if type_name in self.types else ""
        return self.funcs.get(name) or (self.types[name].node_id if name in self.types else "")

    def function(self, name: str) -> str | None:
        """The function that ``name`` is in some build; what it is in the build of a file, `_builds` works out."""
        return self.funcs.get(name) or self.tagged_funcs.get(name)

    def ties(self, name: str, rank: int) -> bool:
        """Whether a declaration not taken is as sure as the one that is: the machine or the toolchain decides."""
        return self.ranks[name] == rank


# What `new(x)` allocates is a value or a type, and the grammar reads each name there as a type.
_NAMES = ("identifier", "type_identifier", "package_identifier")
_SELECTED = {"selector_expression": ("operand", "field"), "qualified_type": ("package", "name")}


_TRUTH = frozenset({"==", "!=", "<", "<=", ">", ">=", "&&", "||"})  # what the others give has the type of the operands


#: The tables of a GoPackage that go by name.
_BY_NAME = ("funcs", "tagged_funcs", "func_types", "types", "aliased", "var_types", "held", "var_values", "given", "shapes", "ranks", "declared")


def _local_key(name: str, node_id: str) -> str:
    """The name in GoPackage.types of a type that a function declares: several functions, and the package, may each have
    a type of that name."""
    return f"{name}#{node_id}"


@dataclass
class GoFile:
    path: str  # graph path
    abs_path: Path
    package: GoPackage
    imports: dict[str, str] = field(default_factory=dict)  # alias -> import path
    either: dict[str, list[str]] = field(default_factory=dict)  # a name that one of several imports may have -> their paths
    dot_imports: list[str] = field(default_factory=list)
    imports_at: dict[tuple[str, str], list[list[int]]] = field(default_factory=dict)  # (key in imports or ".", path) -> each place of the path
    dots: dict[str, str] = field(default_factory=dict)  # name that one of them brings -> its import path
    unlisted: str = ""  # those whose names are not all known
    declares: Set[str] = frozenset()  # the names of its own package; read only beside a dot import
    is_test: bool = False
    rank: int = 2  # build_rank
    generated: bool = False
    condition: str = ""  # build_condition
    release: int = 0  # the N of the oldest Go 1.N that its module allows
    func_types: dict[str, GoType | None] = field(default_factory=dict)  # of the functions declared in this file
    own: dict[str, tuple[GoType | None]] = field(default_factory=dict)  # as seen in a function: its types so far
    own_keys: dict[str, str] = field(default_factory=dict)  # their type_key
    in_place: dict[tuple[int, int], str] = field(default_factory=dict)  # where an interface without a name begins -> see in_place_id

    def home(self, name: str) -> str:
        """The import path of the package that a bare name belongs to, see _add_dot_import."""
        if name in self.dots:
            return self.dots[name]
        unknown = self.unlisted and name[:1].isupper() and name not in self.declares
        return self.unlisted if unknown else self.package.import_path

    def inside(self, names: Iterable[str]) -> GoFile:
        """The file as seen where these names are declared in a block or as type parameters."""
        if not self.dot_imports or not names:
            return self
        return replace(self, dots={n: p for n, p in self.dots.items() if n not in names}, declares={*self.declares, *names})

    def mark(self, node: Node) -> None:
        """Say that a node comes from a generated file: nobody edits it, so no dead-code verdict either."""
        if self.generated:
            node.metadata = {**(node.metadata or {}), "generated": True, "dead_code_roots": False}


@dataclass
class FileRead:
    """What reading a file gives, beside the tables of its package."""

    file: GoFile
    nodes: list[tuple[Node, str]] = field(default_factory=list)  # each with the node that declares it, "" for a method, see _link_methods
    sigs: dict[str, tuple[str, str]] = field(default_factory=dict)  # method node id -> signature
    in_place: list[str] = field(default_factory=list)  # the methods of interfaces written in place
    written_in_place: list[InterfaceOf] = field(default_factory=list)
    of_interfaces: list[str] = field(default_factory=list)  # the methods of interfaces with a name
    alias_keys: list[tuple[str, str]] = field(default_factory=list)  # alias -> the text of what it is declared as
    # types declared in functions: byte of the name -> node id, and what the name means; the same as the text in a signature
    local_types: dict[int, tuple[str, GoType | None]] = field(default_factory=dict)
    local_keys: dict[int, str] = field(default_factory=dict)
    members: list[tuple[str, str, str]] = field(default_factory=list)  # the type or "", the name and the node of each, see go_fields.py
    ids: Counter[str] = field(default_factory=Counter)  # how often each was met while reading

    def add(self, node: Node, parent_id: str) -> str:
        self.ids[node.id] += 1
        if (turn := self.ids[node.id]) > 1:  # several init() in one file, or a type of that name in each of two functions
            node = replace(node, id=f"{node.id[: -len(node.kind) - 1]}#{turn}:{node.kind}")
        self.file.mark(node)
        self.nodes.append((node, parent_id))
        return node.id

    def add_blank(self, node: Node, at: int) -> None:
        """The compiler checks the declaration but it introduces no binding."""
        node.metadata = {**(node.metadata or {}), "dead_code_roots": False, "blank_declaration_at": at}
        self.add(node, self.file.path)

    def add_member(self, node: Node, parent_id: str, type_name: str = "") -> None:
        self.file.mark(node)
        self.nodes.append((node, parent_id))
        self.members.append((type_name, node.name, node.id))


@dataclass
class FolderRead:
    """What reading the files of one import path gives: its package, and the one of its external tests (`package x_test`)."""

    packages: dict[str, GoPackage] = field(default_factory=dict)
    files: list[FileRead] = field(default_factory=list)
    names: dict[str, tuple[str | None, list[str]]] = field(default_factory=dict)  # imported path -> its name here, or what it may be
    dots: dict[tuple[str, str], str] = field(default_factory=dict)  # package, path -> a digest of what `import . "path"` brings there


class Modules(dict[str, str]):
    """Repository-relative directory -> module path, for every go.mod under a root (nearest wins)."""

    def __init__(self) -> None:
        super().__init__()
        self.releases: dict[str, int] = {}  # directory -> N of the `go 1.N` line: the oldest Go that may build it
        self.written: dict[str, str] = {}  # directory -> the text of its go.mod, or of the go.work there
        self.apart: set[str] = set()  # directories of modules that ``./...`` leaves out: no import path leads there

    def is_apart(self, rel_dir: str) -> bool:
        return any(rel_dir == d or rel_dir.startswith(f"{d}/") for d in self.apart)

    def release(self, rel_dir: str) -> int:
        """The oldest Go 1.N allowed to build a directory's files; 0 when no go.mod says."""
        while rel_dir not in self and rel_dir:
            parent = str(PurePosixPath(rel_dir).parent)
            rel_dir = "" if parent == "." else parent
        return self.releases.get(rel_dir, 0)


def _module_paths(root: Path) -> Modules:
    mods = Modules()
    gomods = list(root.rglob("go.mod"))
    repo_files.look_for_listed(root, "go.mod")
    for gomod in gomods:
        rel = gomod.parent.relative_to(root).as_posix()
        if "vendor" in PurePosixPath(rel).parts:
            continue
        if is_unlisted(rel):
            if gomod.is_file():  # a folder of that name makes no module (`modload`, `!info.IsDir()`)
                mods.apart.add(rel)
            continue
        if not repo_files.is_file(root, gomod):
            continue
        written = repo_files.read_text(root, gomod, errors="replace")
        if path := module_path(written):
            where = "" if rel == "." else rel
            mods[where] = path
            mods.written[where] = written
            if release := oldest_go(written):
                mods.releases[where] = release
    if repo_files.is_file(root, root / "go.work"):
        mods.written["go.work"] = repo_files.read_text(root, root / "go.work", errors="replace")
    return mods


#: What reading a file writes into the metadata of a node.
_READ = frozenset({"language", "exported", "receiver", "generated", "dead_code_roots", "blank_declaration_at", "owner", EMBEDDED, "type", "default"})
_TRACED = frozenset({EdgeType.CALLS, EdgeType.REFERENCES, EdgeType.USES_TYPE, EdgeType.READS, EdgeType.WRITES})
_TIERS = frozenset({"same_file", "import_resolved", "receiver_method", MEMBER_TIER})


def _outside_id(interface: str, method: str) -> str:
    return f"<external>:{interface}.{method}:{NodeKind.EXTERNAL_MODULE}"


def _links_by_file(before: KnowledgeGraph, files: Container[str]) -> dict[str, list[Edge]]:
    """The links that following the calls of each file gave, in their order."""
    links: dict[str, list[Edge]] = defaultdict(list)
    for edge in before.iter_edges():
        if edge.type in _TRACED and edge.metadata.get("language") == "go" and (path := edge.source_id.split(":", 1)[0]) in files:
            if edge.type == EdgeType.USES_TYPE or edge.metadata.get("resolution_tier") in _TIERS:
                links[path].append(edge)
    return links


def _names_in(graph: KnowledgeGraph, files: Container[str] | None) -> frozenset[str]:
    """The names of all symbols in Go files (None: in any, which end in `.go`)."""
    kinds = (NodeKind.FILE, NodeKind.FOLDER, NodeKind.EXTERNAL_MODULE)
    return frozenset(
        node.name for node in graph.iter_nodes()
        if node.kind not in kinds and (node.file_path in files if files is not None else node.file_path.endswith(".go"))
    )


def _file_id(path: str) -> str:
    return f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}"


def _keep_alive(graph, files: Container[str]) -> None:
    """Dead code: what a symbol keeps alive while it is alive itself (`dead_code_refs`): each type it names, each function it hands on, and
    those of its calls that are certain in one build only. A certain call is a use by itself, and a field, a constant or a variable
    has no verdict."""
    kept: dict[str, set[str]] = defaultdict(set)
    calls: dict[tuple[str, str], Edge] = {}
    for edge in graph.iter_edges():
        user, target = edge.source_id, edge.target_id
        if edge.type not in _TRACED or user == target or edge.metadata.get("language") != "go" or user.split(":", 1)[0] not in files:
            continue
        if edge.metadata.get("resolution_tier") == MEMBER_TIER:
            continue
        if edge.type != EdgeType.CALLS:
            kept[user].add(target)
        elif (known := calls.get((user, target))) is None or edge.confidence > known.confidence:  # the one that is stored
            calls[user, target] = edge
    for (user, target), edge in calls.items():
        if edge.metadata.get("build_twin"):
            kept[user].add(target)
    for user, targets in kept.items():
        if (node := graph.get_node(user)) is not None:
            node.metadata = node.metadata or {}
            node.metadata["dead_code_refs"] = sorted(targets)


def last_name(n):
    """The name that `x.y.f` or `pkg.T` ends in; a plain name is it itself."""
    while n.type == "generic_type":
        n = part(n, "type")
    return part(n, _SELECTED[n.type][1]) if n.type in _SELECTED else n


def _on_receiver(method: GoType | None, count: int, on: TypeRef) -> GoType | None:
    """The type of a method on a value of a generic type with ``count`` type parameters. Its own, which are counted after those of
    the receiver, are counted from the first then, as a function's are."""
    own = len(method.type_params) if isinstance(method, FuncOf) else 0
    args, keys = (*on.args, *(None,) * (count - len(on.args))), (*on.keys, *("",) * (count - len(on.keys)))
    return substitute(method, (*args, *map(ParamOf, range(own))), (*keys, *(f"${i}" for i in range(own))) if own else on.keys)


def _with_tests(ipath: str) -> str:
    """The name under which all is read together that can be of one package: the external tests of `cart` have the import path
    `cart_test`, which a folder beside it can have as well."""
    while ipath.endswith("_test"):
        ipath = ipath.removesuffix("_test")
    return ipath


def _import_path(rel_dir: str, mods: dict[str, str]) -> str | None:
    d = rel_dir
    while True:
        if d in mods:
            sub = rel_dir[len(d) :].lstrip("/") if d else rel_dir
            return mods[d] + ("/" + sub if sub else "")
        if not d:
            return None
        d = str(PurePosixPath(d).parent)
        d = "" if d == "." else d


class GoPlugin(BaseLanguagePlugin):
    id = "go"
    display_name = "Go"
    extensions = SPEC.extensions
    maturity = "L3"
    grammar_module = SPEC.grammar_module
    quick_update = True
    import_statements = frozenset({"import_declaration"})
    asks_settings_again = True  # see go_kept.py and `Tables.others`

    heritage_phase = "trace_calls"  # which types fit an interface from outside is known when the calls have been followed
    dispatch = "wrappers"  # interface calls: "wrappers" (see dispatch_targets) or "off"

    def __init__(self) -> None:
        self._grammar = Grammar(SPEC)
        self._texts = Texts(self._grammar)
        self._before: KnowledgeGraph | None = None  # of the last build, if this is an update of it
        self._as_text_before: Mapping[str, Sequence[str]] = {}  # `_with_tests` -> the key and the text of what it kept, see go_kept.py
        self._as_text: dict[str, tuple[str, str]] = {}  # the same of this build
        self._read_twice: set[str] = set()  # names of `_with_tests` that no single text holds
        self._outside_before: Mapping[str, Sequence[str]] = {}  # the same for the packages of other modules
        self.type_params: dict[str, TypeInfo] = {}  # of the declaration being walked, see _bind_type_params
        self._sigs: dict[str, tuple[str, str]] = {}  # method node id -> signature
        self._meant: dict[str, str | None] = {}  # `pkg.Alias` -> the type it stands for, as in a signature
        self._spelt: dict[str, str] = {}  # part of a signature -> the same without aliases
        self._settled: dict[str, list[list]] = defaultdict(list)  # import path -> what aliases have changed in its tables after it was read
        self._files: dict[str, GoFile] = {}
        self._blank_declarations: dict[tuple[str, int], str] = {}
        self.in_place: set[str] = set()  # the methods of interfaces written in place
        self._written_in_place: list[InterfaceOf] = []
        self._of_interfaces: set[str] = set()  # the methods of interfaces with a name
        self._alias_keys: dict[str, set[str]] = defaultdict(set)  # alias -> the text of what each declaration says it is
        self.members = Members()  # of a project's own packages, see `parse`
        self._tables: Compared | None = None  # as parse leaves them
        self._asks: dict[str, dict[Ask, None]] = defaultdict(dict)  # path -> what its calls asked, see outside_method
        self._brought: dict[Ask, list[str]] = {}  # the methods of the module that may run for one of these
        self._outside: dict[str, list[str]] = {}  # the same by the node of the method, for what was asked
        self._always: set[str] = set()  # see Tables.always
        self.own_names: frozenset[str] = frozenset()  # of the symbols of the project
        self.followed: list[str] = []  # the files whose calls were followed, not taken over from the last build
        # types declared in functions: (path, byte of the name) -> node id, and what the name means
        self.local_types: dict[tuple[str, int], tuple[str, GoType | None]] = {}
        self._packages: dict[str, GoPackage] = {}
        self._others: OtherModules | None = None  # the modules that go.mod names
        self._standard: StandardLibrary | None = None
        self._unread: dict[str, Outside] = {}  # packages of other modules, see go_outside.py
        self._read_from: GoPlugin | None = None  # what was read of these, as if they were of a module
        self._asked: set[str] = set()  # by that one: the packages looked for
        self._names_outside: dict[str, str | None] = {}  # see _name_outside
        self._on_disk: dict[str, str] = {}  # see _found
        self._hidden: dict[str, frozenset[str]] = {}  # import path -> GoPackage.hides
        self._sources: dict[str, list[tuple[bytes, int, bool, str]]] = defaultdict(list)  # import path -> its files, while read: build_rank, whether tests, build_condition
        self._declares: dict[tuple[str, bool], dict[str, int]] = {}  # see _names_of
        self._as_used: dict[str, str] = {}  # import path -> name, see _learn_names
        self._may_be: dict[str, list[str]] = {}  # the names of one that has no certain one
        self._names: dict[str, str] = {}  # import path -> name in the package clause, for the module's packages
        self.twins: dict[str, Twins] = {}  # node of a function or a type -> it and the other declarations of its name
        self._declared_twice: list[tuple[str, ...]] = []  # the nodes of each such name, and of each such method
        self._dispatch_by_name: dict[str, list[tuple[TypeRef, str]]] = defaultdict(list)
        self._selected: dict[tuple[str, str, str, str | None, int, str], tuple[Selected, ...]] = {}  # see select
        self._made_of: dict[tuple[str, str, str | None, int], GoType | None] = {}  # see underlying
        self._from_outside: dict[str, GoPackage | None] = {}  # see package
        self._declared: dict[str, list[tuple[TypeRef, str]]] = {}  # the same, test files included
        self._called: dict[str, list[str]] = {}  # name -> the methods of the project with it, those of interfaces and of tests included
        self._said_outside: dict[str, bool] = {}  # see is_of_a_library

    # -- ownership ---------------------------------------------------------------------------------------------
    def owns(self, rel_path: str) -> bool:
        p = PurePosixPath(rel_path)
        if p.suffix != ".go":
            return False
        return "vendor" not in p.parts[:-1] and not p.name.startswith((".", "_"))

    # -- parse ---------------------------------------------------------------------------------------------------
    def parse(self, graph, symtab, ctx):
        mods = _module_paths(ctx.root)
        self._standard = StandardLibrary(ctx)
        self._others = OtherModules(ctx.root, mods.written)
        self._from_outside.clear()
        if (said := self._said_before(ctx)) is not None:
            self._before = ctx.before
            self._texts.go_by(said["texts"])
            self._as_text_before, self._outside_before = said["packages"], said["outside"]
        mount = ctx.mount
        files = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.startswith(mount)
                 and self.owns(n.file_path[len(mount):])]
        ctx.log(f"Parsing {len(files)} Go files...")
        nodes: dict[str, Node] = {}  # of the files, by path
        read: list[tuple[Item, str]] = []  # with the name in the package clause
        surest: dict[str, int] = {}  # import path -> build_rank of the file its name is taken from
        for fnode in sorted(files, key=lambda n: n.file_path):
            rel = fnode.file_path[len(mount):]
            abs_path = ctx.root / rel
            try:
                source = read_source(abs_path)
            except OSError:
                continue
            head, package, cgo = head_of(source.decode("utf-8", errors="replace"))
            rel_dir = rel.rpartition("/")[0]
            if mods.is_apart(rel_dir):
                continue
            ipath = _import_path(rel_dir, mods) or f"./{rel_dir}"
            condition = build_condition(rel, head, cgo)
            if cgo:  # the C plug-in reads the C code in it (cgo.py)
                fnode.metadata = {**(fnode.metadata or {}), "imports_c": True}
            rank = build_rank(condition, mods.release(rel_dir))
            if package and not rel.endswith("_test.go") and rank > surest.get(ipath, -1):
                self._names[ipath], surest[ipath] = package, rank
            if _BUILTIN_TYPE.search(source):
                self._hidden[ipath] = self._hidden.get(ipath, frozenset()) | (self._top_level(source, types_only=True) & GO_BASIC_TYPES)
            nodes[fnode.file_path] = fnode
            read.append((Item(fnode.file_path, abs_path, source, ipath, rank, _GENERATED.search(head) is not None, condition,
                              mods.release(rel_dir)), package))
        waiting: dict[str, list[Item]] = defaultdict(list)  # import path -> its files, until something imports it
        listed: list[Item] = []
        beside: set[str] = set()  # the files of `package x_test`: a package of its own
        for item, package in read:
            named = self._names.get(item.ipath) or package
            if package.removesuffix("_test") != named.removesuffix("_test"):  # a script beside the package: `go run gen.go`; nothing can import it
                item = replace(item, ipath=f"{item.ipath} ({package})")
            unlisted = is_unlisted(item.path[len(mount):].rpartition("/")[0])
            (waiting[item.ipath] if unlisted else listed).append(item)
            if package.endswith("_test") and item.path.endswith("_test.go"):
                beside.add(item.path)
        self._tell_programs_apart(listed)
        for item in (*listed, *(item for items in waiting.values() for item in items)):
            self._sources[f"{item.ipath}_test" if item.path in beside else item.ipath].append(
                (item.source, item.rank, item.path.endswith("_test.go"), item.condition))
        self._learn_names()
        while listed:
            imported: dict[str, None] = {}
            folders: dict[str, list[Item]] = defaultdict(list)
            for item in listed:
                folders[_with_tests(item.ipath)].append(item)
            of_path = {part.file.path: part for name, items in folders.items() for part in self._read_folders(name, items).files}
            for item in listed:  # in the order of the files, whichever folder is read first
                part = of_path[item.path]
                part.file.mark(nodes[item.path])
                self._put_into(graph, symtab, part, nodes[item.path].id)
                self._take_in(part)
                imported.update(dict.fromkeys((*part.file.imports.values(), *part.file.dot_imports)))
            listed = [item for path in imported for item in waiting.pop(path, ())]  # nothing can import a program
        self._sources.clear()
        self._declares.clear()
        self._link_methods(graph)
        keys = {path: self._key_of_tables(path) for path in self._packages}
        self._tables = compared(self, keys, said["entries"] if said is not None else {}, said["compared"] if said is not None else {})
        ctx.log(f"Parsed {len(self._files)} Go files, {len(self._packages)} packages")
        return graph

    def _tell_programs_apart(self, items: list[Item]) -> None:
        """Give each file its build_condition in a package that has a program beside its own, see `programs`."""
        mains: dict[str, int] = defaultdict(int)
        for item in items:
            if _MAIN.search(item.source) is not None:
                mains[item.ipath] += 1 if item.rank else 2
        folders: dict[str, list[int]] = defaultdict(list)
        for i, item in enumerate(items):
            if mains[item.ipath] > 1:
                folders[item.ipath].append(i)
        for found in folders.values():
            told = programs([(items[i].condition, items[i].rank, self._top_level(items[i].source) - {"init", "_"}) for i in found])
            for i, condition in zip(found, told, strict=True):
                items[i] = replace(items[i], condition=condition)

    def _names_of(self, ipath: str, *, tests: bool) -> dict[str, int]:
        """The names a package of the module declares, with or without its internal tests, before its files are read:
        each with the build_rank of the surest file."""
        if (ipath, tests) not in self._declares:
            names = self._declares[ipath, tests] = {}
            for source, rank, is_test, _condition in self._sources.get(ipath, ()):
                for name in self._top_level(source) if tests or not is_test else ():
                    names[name] = max(rank, names.get(name, 0))
        return self._declares[ipath, tests]

    def _top_level(self, source: bytes, *, types_only: bool = False) -> frozenset[str]:
        """The names a file declares at package level."""
        return self._texts.names(source)[types_only]

    def _read_folders(self, name: str, items: list[Item]) -> FolderRead:
        """What the files say that can be of one package, see `_with_tests`: as the last build kept it, or read."""
        paths = dict.fromkeys(path for item in items for path in (item.ipath, f"{item.ipath}_test"))
        if name in self._as_text or name in self._read_twice:  # some were read before, as others import them: one text cannot hold both
            self._read_twice.add(name)
            self._as_text.pop(name, None)
            return self._parsed(items, {path: self._packages[path] for path in paths if path in self._packages})
        key = key_of(items, {path: self._hidden.get(path, ()) for each in paths for path in (each, each.removesuffix("_test"))})
        return self._taken_over(name, key, items) or self._keep_read(name, key, self._parsed(items))

    def _taken_over(self, ipath: str, key: str, items: list[Item]) -> FolderRead | None:
        was, said = self._as_text_before.get(ipath, ("", ""))
        read = of_text(said, {item.path: item for item in items}, self._same_answers, self._node_before) if was == key else None
        if read is not None:
            self._as_text[ipath] = key, said
        return read

    def _keep_read(self, ipath: str, key: str, read: FolderRead) -> FolderRead:
        self._as_text[ipath] = key, as_text(read)
        return read

    def _parsed(self, items: Iterable[Item], there: dict[str, GoPackage] | None = None) -> FolderRead:
        read = FolderRead(there or {})
        for item in items:
            self._parse_file(read, item)
        return read

    def _same_answers(self, names: Mapping[str, tuple[str | None, list[str]]], dots: Mapping[tuple[str, str], str]) -> bool:
        return all(self._named_here(path) == said for path, said in names.items()) and all(
            digest_of(*self._dot_import(own, path)) == said for (own, path), said in dots.items()
        )

    def _node_before(self, node_id: str) -> Node | None:
        """A node as reading its file gives it: what later stages have written into it goes."""
        node = self._before.get_node(node_id) if self._before is not None else None
        if node is None:
            return None
        return replace(node, metadata={key: said for key, said in (node.metadata or {}).items() if key in _READ})

    def _put_into(self, graph, symtab, part: FileRead, file_id: str) -> None:
        for node, parent_id in part.nodes:
            graph.add_node(node)
            if (at := (node.metadata or {}).get("blank_declaration_at")) is not None:
                self._blank_declarations[node.file_path, at] = node.id
            if parent_id and node.kind != NodeKind.FIELD:  # `owner` says it: fields are no members to those who walk these links
                source_id = file_id if parent_id == part.file.path else parent_id
                graph.add_edge(Edge(source_id=source_id, target_id=node.id, type=EdgeType.DEFINES))
            if node.kind not in (NodeKind.FIELD, NodeKind.CONSTANT) and node.name != "_":
                symtab.add(node)

    def _take_in(self, part: FileRead) -> None:
        """Put what was read of a file into the tables of all files."""
        path = part.file.path
        self._files[path] = part.file
        self._packages.setdefault(part.file.package.import_path, part.file.package)
        self._sigs |= part.sigs
        self.in_place.update(part.in_place)
        self._written_in_place += part.written_in_place
        self._of_interfaces.update(part.of_interfaces)
        for alias, said in part.alias_keys:
            self._alias_keys[alias].add(said)
        self.local_types |= {(path, at): meant for at, meant in part.local_types.items()}
        for type_name, name, node_id in part.members:
            self.members.declared[part.file.package.import_path, type_name, name].append((node_id, part.file.condition))

    def _dot_import(self, own: str, path: str) -> tuple[dict[str, int], dict[str, int], bool]:
        """What the names of ``import . "path"`` in a file of the package ``own`` depend on: the names of both packages, each with the
        build_rank of its surest file, and whether all those of ``path`` are known."""
        ranks = self._names_of(own, tests=True)
        if path in self._sources:
            return ranks, self._names_of(path, tests=own == f"{path}_test"), True
        known = self._outside_package(path)
        reader = self._read_from
        if known is not None and reader is not None and path in reader._unread:
            outline = reader._outline(path)
            if outline.sure:
                return ranks, dict.fromkeys(outline.groups, 2), False
            reader._read_name(path, "")
        names = {*known.types, *known.func_types, *known.var_types, *known.var_values} if known is not None else set()
        return ranks, dict.fromkeys(names, 2), False

    def _add_dot_import(self, read: FolderRead, gf: GoFile, path: str, source: bytes) -> None:
        """Learn what the names of ``import . "path"`` mean in a file. Where its package declares one of them as well, the
        two are of different builds, as one file cannot see both (Go spec, "Import declarations"): the file has its own,
        else the one that a build compiles more surely. Where that does not tell them apart the name means nothing."""
        gf.dot_imports.append(path)
        own = gf.package.import_path
        ranks, brought, all_known = self._dot_import(own, path)
        read.dots[own, path] = digest_of(ranks, brought, all_known)
        gf.declares = ranks.keys()
        if not all_known:
            gf.unlisted = "|".join(sorted({*filter(None, gf.unlisted.split("|")), path}))
        here = self._top_level(source)
        for name, rank in brought.items():
            if name[:1].isupper() and name not in here and rank >= ranks.get(name, -1):
                gf.dots[name] = path if rank > ranks.get(name, -1) else ""

    def _parse_file(self, read: FolderRead, item: Item, tree: Tree | None = None) -> None:
        """Read a file into the tables of its package. Whatever this comes to depend on has to stand in `Item` or `key_of`, or in
        FolderRead as a question with its answer: go_kept.py says why."""
        path, source, ipath, rank = item.path, item.source, item.ipath, item.rank
        root = (tree or declarations(self._grammar, source, own=item.own)).root_node
        is_test = path.endswith("_test.go")
        pkg_name = ""
        for child in root.children:
            if child.type == "package_clause":
                ident = next((c for c in child.children if c.type == "package_identifier"), None)
                pkg_name = text(ident, source) if ident else ""
        if is_test and pkg_name.endswith("_test"):
            ipath = ipath + "_test"
        pkg = read.packages.setdefault(ipath, GoPackage(ipath, pkg_name))
        pkg.hides = self._hidden.get(ipath.removesuffix("_test"), frozenset())
        pkg.files.append(path)
        gf = GoFile(path=path, abs_path=item.abs_path, package=pkg, is_test=is_test, rank=rank, generated=item.generated,
                    condition=item.condition, release=item.release)
        part = FileRead(gf)
        read.files.append(part)
        add = part.add
        places = Places(source)
        for _pattern, caps in self._grammar.matches(root):
            if "import" in caps:
                self._add_import(read, gf, caps, source, places)
            elif "definition.function" in caps:
                decl, name = caps["definition.function"][0], text(caps["name"][0], source)
                node = Node(id=f"{path}:{name}:{NodeKind.FUNCTION}", name=name, kind=NodeKind.FUNCTION, file_path=path,
                            start_line=decl.start_point[0] + 1, end_line=decl.end_point[0] + 1,
                            qualified_name=f"{ipath}:{name}", parameters=self._params_text(decl, source),
                            is_test=is_test, source=text(decl, source)[:4000],
                            metadata={"language": "go", "exported": name[:1].isupper()})
                if name == "_":
                    part.add_blank(node, decl.start_byte)
                    continue
                node_id = add(node, path)
                made = read_type(decl, source, gf)
                if pkg.takes(name, rank, node_id if name != "init" else "", gf.condition):
                    pkg.funcs[name] = node.id
                    pkg.func_types[name] = made
                elif not pkg.ties(name, rank):
                    pkg.tagged_funcs.setdefault(name, node.id)
                else:
                    pkg.funcs.setdefault(name, node.id)  # the other may be a variable
                    pkg.func_types[name] = agreed(pkg.func_types[name], made) if name in pkg.func_types else made
                gf.func_types[name] = made
                pkg.given.setdefault(name, []).append(Given(gf, written=made))
            elif "interface.method" in caps:
                method = caps["interface.method"][0]
                if method.parent.parent.type != "type_spec":  # the methods of an interface with a name come with it
                    self._add_in_place(method, source, part)
                    if method.prev_named_sibling is None or method.prev_named_sibling.type != "method_elem":
                        written = read_type(method.parent, source, self._seen_from(part, method.parent, source, True))
                        if isinstance(written, InterfaceOf):
                            part.written_in_place.append(written)
            elif "definition.type" in caps:
                spec, name = caps["definition.type"][0], text(caps["name"][0], source)
                tnode = spec.child_by_field_name("type")
                kind = NodeKind.INTERFACE if tnode is not None and tnode.type == "interface_type" else NodeKind.CLASS
                node = Node(id=f"{path}:{name}:{kind}", name=name, kind=kind, file_path=path,
                            start_line=spec.start_point[0] + 1, end_line=spec.end_point[0] + 1,
                            qualified_name=f"{ipath}:{name}", is_test=is_test, source=text(spec, source)[:4000],
                            metadata={"language": "go", "exported": name[:1].isupper()})
                if name == "_":
                    part.add_blank(node, spec.start_byte)
                    continue
                node_id = add(node, path)
                in_function = spec.parent is not None and spec.parent.parent is not None and spec.parent.parent.type != "source_file"
                if in_function:
                    part.local_types[caps["name"][0].start_byte] = node_id, TypeRef(ipath, _local_key(name, node_id))
                    part.local_keys[caps["name"][0].start_byte] = f"{ipath}.{_local_key(name, node_id)}"
                if item.own:
                    for field in fields_of(spec, source, gf, node_id):
                        part.add_member(field, node_id, _local_key(name, node_id) if in_function else name)
                seen_from = self._seen_from(part, spec, source, in_function)
                members = self._interface_methods(spec, source, seen_from, name) if kind == NodeKind.INTERFACE else []
                method_ids = [add(method, node_id) for method, _type, _key in members]
                part.of_interfaces += method_ids
                part.sigs.update(zip(method_ids, (key for _method, _type, key in members), strict=True))
                for (method, method_type, _key), method_id in zip(members if not in_function else [], method_ids, strict=False):
                    pkg.declared.setdefault(f"{name}.{method.name}", []).append((method_id, gf.condition))
                    pkg.given.setdefault(f"{name}.{method.name}", []).append(Given(gf, written=method_type))
                old, shape, plain = pkg.types.get(name), read_type(spec, source, seen_from), declares_plain(spec, source, seen_from)
                if not in_function:
                    pkg.shapes.setdefault(name, []).append((gf, shape, False))
                if in_function:
                    name, old = _local_key(name, node_id), None
                elif not pkg.takes(name, rank, node_id, gf.condition) and old is not None and old.node_id:
                    old.plain &= plain
                    tied = old if pkg.ties(name, rank) else None
                    if tied is None or tied.kind != NodeKind.TYPE_ALIAS:
                        if tied is not None and kind != NodeKind.INTERFACE:
                            tied.underlying = agreed(tied.underlying, shape)
                            tied.embedded = tied.underlying.embedded if isinstance(tied.underlying, StructOf) else ()
                        continue
                    # beside an alias of the same name in another build, the type is the one whose members are known
                methods = old.methods if old is not None and old.kind != NodeKind.INTERFACE else {}  # declared before the type
                info = pkg.types[name] = TypeInfo(node_id, kind, methods=methods, bounds=type_bounds(spec, source, seen_from))
                info.plain = plain and (old is None or not old.node_id or old.plain)
                if tnode is not None and tnode.type == "interface_type":
                    for (method, method_type, _key), method_id in zip(members, method_ids, strict=True):
                        info.methods[method.name] = method_id
                        pkg.func_types[f"{name}.{method.name}"] = method_type
                    info.embedded = self._embedded_interfaces(spec, source, seen_from)
                else:
                    info.underlying = shape
                    info.embedded = info.underlying.embedded if isinstance(info.underlying, StructOf) else ()
            elif "definition.alias" in caps:
                spec, name = caps["definition.alias"][0], text(caps["name"][0], source)
                node = Node(id=f"{path}:{name}:{NodeKind.TYPE_ALIAS}", name=name, kind=NodeKind.TYPE_ALIAS,
                            file_path=path, start_line=spec.start_point[0] + 1, end_line=spec.end_point[0] + 1,
                            qualified_name=f"{ipath}:{name}", is_test=is_test, metadata={"language": "go"})
                if name == "_":
                    part.add_blank(node, spec.start_byte)
                    continue
                node_id = add(node, path)
                in_function = spec.parent is not None and spec.parent.parent is not None and spec.parent.parent.type != "source_file"
                seen_from = self._seen_from(part, spec, source, in_function)
                if item.own and not in_function:
                    for field in fields_of(spec, source, gf, node_id):
                        part.add_member(field, node_id, name)
                old, stands_for, plain = pkg.types.get(name), read_type(spec, source, seen_from), declares_plain(spec, source, seen_from)
                if in_function:
                    part.local_types[caps["name"][0].start_byte] = node_id, stands_for
                    part.local_keys[caps["name"][0].start_byte] = type_key(
                        spec.child_by_field_name("type"), source, seen_from, numbered_params(spec, source)
                    )
                    continue
                pkg.aliased.setdefault(name, []).append((rank, gf.condition, stands_for))
                pkg.shapes.setdefault(name, []).append((gf, stands_for, True))
                if tnode := spec.child_by_field_name("type"):
                    of = {text(name, source): f"${i}" for i, (name, _constraint) in enumerate(type_param_nodes(spec, source))}
                    part.alias_keys.append((f"{ipath}.{name}", type_key(tnode, source, seen_from, of)))
                if pkg.takes(name, rank, node_id, gf.condition) or old is None or not old.node_id:  # or only beside a function
                    methods = old.methods if old is not None and (not old.node_id or old.kind == NodeKind.TYPE_ALIAS) else {}
                    plain = plain and (old is None or not old.node_id or old.plain)
                    pkg.types[name] = TypeInfo(node_id, NodeKind.TYPE_ALIAS, underlying=stands_for, methods=methods,
                                               bounds=type_bounds(spec, source, seen_from), plain=plain)
                else:
                    old.plain &= plain
                    if pkg.ties(name, rank) and old.kind == NodeKind.TYPE_ALIAS:
                        old.underlying = agreed(old.underlying, stands_for)
        # methods after types of this file are known; their DEFINES parent is set in _link_methods
        for child in root.children:
            if child.type == "method_declaration":
                self._add_method(child, source, part)
            elif child.type in ("var_declaration", "const_declaration"):
                self._add_vars(child, source, part, own=item.own)

    def _add_import(self, read: FolderRead, gf: GoFile, caps, source: bytes, places: Places) -> None:
        path = text(caps["import.path"][0], source).strip('"`')
        alias_nodes = caps.get("import.alias")
        alias = text(alias_nodes[0], source) if alias_nodes else None
        name, possible = alias, []
        if alias is None:
            name, possible = read.names[path] = self._named_here(path)
        key = f"_:{path}" if alias == "_" else name or f":{path}"
        gf.imports_at.setdefault((key, path), []).append(places.of(caps["import.path"][0]))
        if alias == "_":
            gf.imports.setdefault(key, path)
        elif alias == ".":
            self._add_dot_import(read, gf, path, source)
        else:
            gf.imports[key] = path
            for may_be in possible:
                gf.either.setdefault(may_be, []).append(path)
                gf.imports[may_be] = "|".join(sorted(gf.either[may_be]))

    def _named_here(self, path: str) -> tuple[str | None, list[str]]:
        """The name under which a file has a package that it imports without giving it one, or else those that it may be."""
        name = self._name_of(path)
        return name, self._may_be.get(path, []) if name is None else []

    def _name_of(self, path: str) -> str | None:
        """The name of a package: in its clause, or as its users say it where its source is not on this machine."""
        return self._names.get(path) or std_name(path) or self._name_outside(path) or self._as_used.get(path)

    def _learn_names(self) -> None:
        """How packages are called whose source is not on this machine, from the files that use them. A file has to use what
        it imports (Go spec, "Import declarations"), so each name stands before a dot where no block declares it. As many
        such names as such packages, with nothing else to explain them, are all of them; else each of these may be one. Fewer
        names than packages: the file does not compile and says nothing."""
        may_be: dict[str, set[str]] = {}
        together: list[set[str]] = []
        for files in self._sources.values():  # a package each
            declaring: dict[str, list[str]] | None = None  # name -> the build_condition of each file that declares it
            for source, _rank, _is_test, condition in files:
                if all(path == "C" or self._name_of(path) for path in imported_paths(source.decode("utf-8", errors="replace"))):
                    continue
                imported, free = self._texts.uses(source)
                imports = {path: name or ("C" if path == "C" else self._name_of(path)) for name, path in imported}
                unknown = {path for path, name in imports.items() if name is None}
                if not unknown:
                    continue
                if declaring is None:
                    declaring = defaultdict(list)
                    for each, _rank, _is_test, where in files:
                        for name in self._top_level(each):
                            declaring[name].append(where)
                names = set(free - set(imports.values()))
                explained = {name for name in names if name in GO_BASIC_TYPES or ("." in imports.values() and name[:1].isupper())}
                for name in names & declaring.keys():  # no import has the name of something that is compiled with it
                    if (compiled := compiled_beside(condition, tuple(declaring[name]))) is not False:
                        (names.discard if compiled else explained.add)(name)
                if len(names - explained) == len(unknown):
                    names -= explained
                if len(names) < len(unknown):
                    continue
                for path in unknown:
                    may_be[path] = may_be.get(path, names) & names
                together.append(unknown)
        while True:  # in one file no two have the same name
            left = {
                path: names - set().union(*(may_be[other] for unknown in together if path in unknown for other in unknown - {path} if len(may_be[other]) == 1))
                for path, names in may_be.items()
            }
            if left == may_be:
                break
            may_be = left
        self._as_used = {path: next(iter(names)) for path, names in may_be.items() if len(names) == 1}
        self._may_be = {path: sorted(names) for path, names in may_be.items() if len(names) > 1}

    def _params_text(self, decl, source: bytes) -> str | None:
        p = decl.child_by_field_name("parameters")
        return text(p, source) if p is not None else None

    # -- types -------------------------------------------------------------------------------------------------
    def _type_ref(self, tnode, source: bytes, gf: GoFile) -> TypeRef | None:
        """The named type a type expression denotes, if it denotes one."""
        found = read_type(tnode, source, gf)
        return found if isinstance(found, TypeRef) else None

    def _seen_from(self, part: FileRead, spec, source: bytes, in_function: bool) -> GoFile:
        """The file as a type declaration sees it: with the types that its function has declared so far."""
        gf = part.file
        if not in_function and not gf.dot_imports:
            return gf
        around = names_around(spec, source)
        own = {n: (part.local_types.get(at.start_byte, ("", None))[1],) for n, at in around.items()} if in_function else {}
        keys = {n: part.local_keys[at.start_byte] for n, at in around.items() if at.start_byte in part.local_keys} if in_function else {}
        return replace(gf.inside(around), own=own, own_keys=keys)

    def _interface_methods(self, spec, source: bytes, gf: GoFile, name: str) -> list[tuple[Node, GoType | None, tuple[str, str]]]:
        """The methods an interface declares itself, each with its type and its signature."""
        out = []
        for m in spec.child_by_field_name("type").named_children:
            if m.type != "method_elem":
                continue
            method = text(m.child_by_field_name("name"), source)
            node = Node(id=f"{gf.path}:{name}.{method}:{NodeKind.METHOD}", name=method, kind=NodeKind.METHOD, file_path=gf.path,
                        start_line=m.start_point[0] + 1, end_line=m.end_point[0] + 1,
                        qualified_name=f"{gf.package.import_path}:{name}.{method}", parameters=self._params_text(m, source),
                        is_test=gf.is_test, source=text(m, source)[:4000],
                        metadata={"language": "go", "exported": method[:1].isupper(), "receiver": name,
                                  "dead_code_roots": False})  # a declaration has no body to be dead
            out.append((node, read_type(m, source, gf, within=spec), signature(m, source, gf)))
        return out

    def _add_in_place(self, method, source: bytes, part: FileRead) -> None:
        """A method of an interface written in place (`x.(interface{ Close() error })`)."""
        gf, name = part.file, text(method.child_by_field_name("name"), source)
        part.in_place.append(part.add(
            Node(id=in_place_id(gf, method, source), name=name, kind=NodeKind.METHOD, file_path=gf.path,
                 start_line=method.start_point[0] + 1, end_line=method.end_point[0] + 1,
                 qualified_name=f"{gf.package.import_path}:interface.{name}", parameters=self._params_text(method, source),
                 is_test=gf.is_test, source=text(method, source)[:4000],
                 metadata={"language": "go", "exported": name[:1].isupper(), "receiver": "interface",
                           "dead_code_roots": False}), gf.path))

    def _embedded_interfaces(self, spec, source: bytes, gf: GoFile) -> tuple[GoType, ...]:
        """The interfaces an interface embeds, or the type parameter it is a pointer to (`interface { *E; Inv() }`); a
        union of types (`~int | ~string`) embeds none."""
        elems = [m for m in spec.child_by_field_name("type").named_children if m.type == "type_elem"]
        found = (read_type(e, source, gf, within=spec) for e in elems)
        return tuple(t for t in found if isinstance(t, (TypeRef, ParamOf, InterfaceOf)))

    def _add_method(self, decl, source: bytes, part: FileRead) -> None:
        gf = part.file
        recv = decl.child_by_field_name("receiver")
        name_node = decl.child_by_field_name("name")
        if recv is None or name_node is None:
            return
        pd = next((c for c in recv.named_children if c.type == "parameter_declaration"), None)
        ref = self._type_ref(pd.child_by_field_name("type"), source, gf) if pd is not None else None
        if ref is None:
            return
        name = text(name_node, source)
        path, pkg = gf.path, gf.package
        node_id = f"{path}:{ref.name}.{name}:{NodeKind.METHOD}"
        if name != "_" and part.ids[node_id]:
            return
        node = Node(id=node_id, name=name, kind=NodeKind.METHOD, file_path=path,
                    start_line=decl.start_point[0] + 1, end_line=decl.end_point[0] + 1,
                    qualified_name=f"{pkg.import_path}:{ref.name}.{name}", parameters=self._params_text(decl, source),
                    is_test=gf.is_test, source=text(decl, source)[:4000],
                    metadata={"language": "go", "exported": name[:1].isupper(), "receiver": ref.name})
        if name == "_":
            part.add_blank(node, decl.start_byte)
            return
        part.add(node, "")
        part.sigs[node_id] = signature(decl, source, gf)
        info = pkg.types.setdefault(ref.name, TypeInfo("", NodeKind.CLASS))
        key, made = f"{ref.name}.{name}", read_type(decl, source, gf)
        pkg.given.setdefault(key, []).append(Given(gf, written=made))
        if pkg.takes(key, gf.rank, node_id, gf.condition):
            info.methods[name] = node_id
            pkg.func_types[key] = made
        elif pkg.ties(key, gf.rank):
            pkg.func_types[key] = agreed(pkg.func_types.get(key), made)

    def _add_vars(self, decl, source: bytes, part: FileRead, *, own: bool) -> None:
        """The package variables of one ``var``, or constants of one ``const``: their written type, or the value to read it from later."""
        gf, pkg = part.file, part.file.package
        for group in decl.named_children:
            for spec in group.named_children if group.type == "var_spec_list" else [group]:
                if spec.type not in ("var_spec", "const_spec"):
                    continue
                names = [text(c, source) for c in spec.children_by_field_name("name")]
                given = repeated(spec) if spec.type == "const_spec" else spec
                tnode, values = given.child_by_field_name("type"), given.child_by_field_name("value")
                exprs = values.named_children if values is not None else []
                for i, name in enumerate(names):
                    if name == "_":  # binds nothing
                        continue
                    if tnode is not None or not exprs:
                        given_by = Given(gf, written=read_type(tnode, source, gf))
                    else:
                        expr, result = (exprs[i], 0) if len(exprs) == len(names) else (exprs[0], i)
                        given_by = Given(gf, source[expr.start_byte : expr.end_byte], expr.start_point, result, at=expr.start_byte)
                    pkg.given.setdefault(name, []).append(given_by)
                    if own:
                        value = (exprs[i] if i < len(exprs) else exprs[0]) if exprs else None
                        part.add_member(value_of(name, spec, source, gf, value), gf.path)
                    taken = pkg.takes(name, gf.rank)
                    pkg.declared.setdefault(name, []).append(("", gf.condition))
                    if not taken and not pkg.ties(name, gf.rank):
                        continue
                    if taken:
                        if name in pkg.funcs:
                            pkg.tagged_funcs[name] = pkg.funcs[name]
                        for known in (pkg.var_values, pkg.held, pkg.funcs, pkg.func_types):
                            known.pop(name, None)
                    pkg.var_values.setdefault(name, []).append(given_by)
                    if not taken:
                        pkg.held.pop(name, None)
                    elif tnode is None and exprs:
                        expr = exprs[i] if len(exprs) == len(names) else exprs[0]
                        while expr.type in ("parenthesized_expression", "index_expression", "type_instantiation_expression"):  # `(f)`, `f[int]`
                            expr = expr.named_children[0]
                        if expr.type in ("identifier", "selector_expression", "type_identifier", "qualified_type"):
                            alias, _dot, held = text(expr, source).rpartition(".")
                            pkg.held[name] = gf.imports.get(alias, "") if alias else gf.home(held), held, gf.condition

    def _link_methods(self, graph) -> None:
        # Forward declarations and methods can live in different files. Index the final bindings in
        # package/type order here so dispatch preserves the order of edges from a full scan.
        self._dispatch_by_name.clear()
        self._called.clear()
        self._unalias_signatures()
        self._unalias_receivers()
        self._selected.clear()  # from here on the types of the packages stay as they are
        self._made_of.clear()
        self._link_twins(graph)
        declared: dict[str, list[tuple[TypeRef, str]]] = defaultdict(list)  # as _dispatch_by_name, test files included
        for pkg in self._packages.values():
            for type_name, info in pkg.types.items():
                if info.kind == NodeKind.INTERFACE:
                    continue
                concrete = not pkg.import_path.endswith("_test")
                receiver = TypeRef(pkg.import_path, type_name)
                for name, method in info.methods.items():
                    path = method.split(":", 1)[0]
                    graph.add_edge(Edge(source_id=self._owner(pkg, type_name, method), target_id=method, type=EdgeType.DEFINES))
                    if info.node_id:
                        declared[name].append((receiver, method))
                    if concrete and not path.endswith("_test.go"):
                        self._dispatch_by_name[name].append((receiver, method))
        embedders = self._embedders()
        for methods in (declared, self._dispatch_by_name):
            for name, found in methods.items():
                found += [
                    (outer, method) for receiver, method in found for outer, tests in embedders.get(receiver, ())
                    if (methods is declared or not tests) and method in self.methods(outer, name)
                ]
        self._declared = declared

    def _embedders(self) -> dict[TypeRef, list[tuple[TypeRef, bool]]]:
        """For each type, those that embed it, at any depth, and whether they are of a test file: they have its methods."""
        out: dict[TypeRef, list[tuple[TypeRef, bool]]] = defaultdict(list)
        for pkg in self._packages.values():
            for type_name, info in pkg.types.items():
                if info.kind == NodeKind.INTERFACE or not info.node_id:
                    continue
                outer, in_tests = TypeRef(pkg.import_path, type_name), info.node_id.split(":", 1)[0].endswith("_test.go")
                for embedded in self._embedded_in(outer):
                    out[embedded].append((outer, in_tests))
        return out

    def _link_twins(self, graph) -> None:
        """Pair the declarations a name has in files of different builds (`open_unix.go`, `open_windows.go`)."""
        self.twins.clear()
        self._declared_twice.clear()
        for pkg in self._packages.values():
            for name, found in pkg.declared.items():
                type_name = name.rpartition(".")[0]
                if len(found) > 1:
                    nodes, conditions = zip(*found, strict=True)
                    self._declared_twice.append(tuple(filter(None, nodes)))
                    if not type_name:
                        self.twins.update(dict.fromkeys(filter(None, nodes), Twins(nodes, conditions)))
                meant_id = pkg.node_of(name)
                for node_id, _condition in found if type_name in pkg.types and (len(found) > 1 or len(pkg.declared.get(type_name, ())) > 1) else ():
                    if node_id != meant_id and node_id not in self._of_interfaces:
                        graph.add_edge(Edge(source_id=self._owner(pkg, type_name, node_id), target_id=node_id, type=EdgeType.DEFINES))

    def _owner(self, pkg: GoPackage, type_name: str, method: str) -> str:
        """The node that declares a method: the declaration of its type in the same file, else the one that counts."""
        path = method.split(":", 1)[0]
        beside = [node for node, _condition in pkg.declared.get(type_name, ()) if node.startswith(f"{path}:")]
        return beside[0] if beside else pkg.types[type_name].node_id or f"{path}:{path.rsplit('/', 1)[-1]}:File"

    def _unalias_signatures(self) -> None:
        """Rewrite each alias in a signature as the type it stands for, so that both spellings compare equal."""
        self._meant.clear()
        self._spelt.clear()
        # a name that one of several unknown dot imports brings (`a|b.Thing`): the one that has it, where another file tells
        words = {word for key in self._sigs.values() for part in key for word in (m[2] for m in _WORD.finditer(part))}
        for word in words:
            paths, _dot, name = word.rpartition(".")
            having = [known for path in paths.split("|") if (known := f"{path}.{name}") in words] if "|" in paths else []
            if len(having) == 1:
                self._meant[word] = having[0]
        self._settled.clear()
        for node_id, key in self._sigs.items():
            self._sigs[node_id] = without = self._unalias(key)
            if without != key:
                self._settled[self._files[node_id.split(":", 1)[0]].package.import_path].append([node_id, *without])

    def _key_of_tables(self, path: str) -> str:
        """Of all that the tables of a package come from: what was read of it, and what aliases, which may be declared elsewhere, have
        made of that since. "" where some of its files were read after others."""
        kept = self._as_text.get(_with_tests(path))
        return digest_of(*kept, self._settled.get(path, [])) if kept is not None else ""

    def _unalias_receivers(self) -> None:
        """Give each method declared on an alias (`type A = T`, `func (A) M()`) to the type it stands for. Where that
        differs between builds, each of the types has it, and so has the name."""
        for pkg in self._packages.values():
            for alias, found in pkg.aliased.items():
                info = pkg.types.get(alias)
                if info is None:  # a function or a variable in the build that counts
                    continue
                only_alias = all(is_alias for _gf, _shape, is_alias in pkg.shapes[alias])  # beside a function in another build
                counts = max(rank for rank, _condition, _stands_for in found) if only_alias else pkg.ranks[alias]
                targets: dict[GoType, list[str]] = {}  # with the build_condition of each declaration that says so
                for rank, condition, stands_for in found:
                    if rank == counts and (t := self.unaliased(stands_for)) is not None:
                        targets.setdefault(t, []).append(condition)
                self._settled[pkg.import_path].append([alias, [[spelled(t), conditions] for t, conditions in targets.items()]])
                given_away = info.kind == NodeKind.TYPE_ALIAS and bool(targets)  # the name itself declares none
                every = tuple(condition for _node, condition in pkg.declared.get(alias, ()))
                for t, conditions in targets.items():
                    owner = pkg.types.get(t.name) if isinstance(t, TypeRef) and t.pkg == pkg.import_path else None
                    if not isinstance(t, TypeRef) or owner is None or owner is info:
                        given_away = False
                        continue
                    for name in (name for name, method in info.methods.items() if method not in self._of_interfaces):
                        was, key = f"{alias}.{name}", f"{t.name}.{name}"
                        both = zip(pkg.declared[was], pkg.given[was], strict=True)
                        # not those of another build, where the name is a type of its own
                        mine = [(method, given) for method, given in both if any(together(method[1], c, every) for c in conditions)]
                        if mine and pkg.takes(key, pkg.ranks[was]):
                            owner.methods[name], pkg.func_types[key] = mine[0][0][0], mine[0][1].written
                        for method, given in mine:
                            pkg.declared.setdefault(key, []).append(method)
                            pkg.given.setdefault(key, []).append(given)
                if given_away:
                    for name in info.methods:
                        del pkg.declared[f"{alias}.{name}"]
                    if len(targets) == 1:
                        info.methods = {}

    def _unalias(self, key: Signature) -> Signature:
        return self._spelled(key[0]), self._spelled(key[1])

    def _spelled(self, said: str) -> str:
        """The text of a type with each alias in it as the type it stands for."""
        if said not in self._spelt:
            out, at = [], 0
            while (m := _WORD.search(said, at)) is not None:
                means = self._stands_for(m[2])
                out += said[at : m.start(2)], m[2] if means is None else means
                at = m.end()
                if means is not None and said.startswith(" [ ", at):
                    args, at = type_arguments(said, at + 3)
                    out[-1] = filled(means, [self._spelled(arg) for arg in args])
            spelt = "".join((*out, said[at:]))
            self._spelt[said] = spelt if len(spelt) <= _LONGEST else UNKNOWN
        return self._spelt[said]

    def _stands_for(self, word: str) -> str | None:
        """What an alias of the module or of the standard library is declared as; not known where that depends on the
        build."""
        if word not in self._meant:
            self._meant[word] = None  # an alias of itself does not compile, but may be on disk
            path, _dot, name = word.rpartition(".")
            pkg = self.package(path, name) if path and word[0] != "=" else None  # "=": a name that is none of a type, see `signature`
            if pkg is not None:
                said = self._reader(path)._alias_keys.get(word, ())
                found = {self._spelled(each) for each in said}
                if found:
                    alone = len(found) == 1 and all(alias for _gf, _shape, alias in pkg.shapes.get(name, ()))
                    self._meant[word] = found.pop() if alone else UNKNOWN
        return self._meant[word]

    def _link_implementers(self, graph, declared: dict[str, list[tuple[TypeRef, str]]]) -> None:
        """IMPLEMENTS from each type that has all of a module interface's methods, and from its own method to the
        interface's."""
        for pkg in self._packages.values():
            for name in pkg.types:
                for iface, node_id, methods, there in self._interfaces(TypeRef(pkg.import_path, name)):
                    for declaration in methods.values():
                        self._dispatches(graph, [declaration], declaration)
                    for ref in dict.fromkeys(ref for method in self.method_set(iface) for ref, _node in declared.get(method, ())):
                        having = self._implementing(ref, iface, there)
                        if having is None:
                            continue
                        self._link_implements(graph, self._packages[ref.pkg].types[ref.name].node_id, node_id)
                        for method in methods:
                            for each in having.get(method, ()):
                                self._link_implements(graph, each, methods[method])

    def _interfaces(self, t: TypeRef) -> Iterable[tuple[TypeRef | InterfaceOf, str, dict[str, str], Way]]:
        """A type of the module as an interface, if it is one, in each file that declares it: its node, that of each method,
        but for those of an interface without a name inside it, and the builds that have it."""
        info, shapes = self._packages[t.pkg].types[t.name], self._shapes(t)
        if len(shapes) < 2:
            if info.kind == NodeKind.INTERFACE:
                yield t, info.node_id, info.methods, self._there(t)
            return
        for i, (gf, shape, alias) in enumerate(shapes):
            if isinstance(shape, InterfaceOf) and not alias:
                at = f"{gf.path}:{t.name}"
                own = (m[0] for m, node_id in zip(shape.methods, shape.node_ids, strict=True) if node_id not in self.in_place)
                yield shape, f"{at}:{NodeKind.INTERFACE}", {name: f"{at}.{name}:{NodeKind.METHOD}" for name in own}, self._there(t, i)

    def _link_implements(self, graph, source: str, target: str) -> None:
        graph.add_edge(Edge(source_id=source, target_id=target, type=EdgeType.IMPLEMENTS, confidence=0.5,
                            metadata={"language": "go", "by_shape": True}))

    def _dispatches(self, graph, methods: Iterable[str], fitting: str) -> None:
        """Mark methods of interfaces: a call to one may run each method with IMPLEMENTS to ``fitting``, which is one of
        them and has a link from the others."""
        for method in methods:
            graph.get_node(method).metadata["dispatches"] = fitting
            if method != fitting:
                self._link_implements(graph, method, fitting)

    # -- imports -----------------------------------------------------------------------------------------------
    def resolve_imports(self, graph, symtab, ctx):
        cgo.mark_exports(graph, ((gf.path, gf.abs_path) for gf in self._files.values()))
        externals: set[str] = set()
        count = 0
        for gf in self._files.values():
            fid = f"{gf.path}:{gf.path.rsplit('/', 1)[-1]}:File"
            for alias, ipath in sorted(gf.imports.items()) + [(".", p) for p in gf.dot_imports]:
                if alias in gf.either:  # the link stands under the path alone
                    continue
                target = self._packages.get(ipath)
                meta = {"import_path": ipath, "alias": alias.split(":", 1)[0], "language": "go", **written_at(gf.imports_at[alias, ipath])}
                if target is not None:
                    for tf in target.files:
                        if not tf.endswith("_test.go"):
                            graph.add_edge(Edge(source_id=fid, target_id=f"{tf}:{tf.rsplit('/', 1)[-1]}:File",
                                                type=EdgeType.IMPORTS, metadata=dict(meta)))
                            count += 1
                else:
                    ext_id = f"<external>:{ipath}:ExternalModule"
                    if ipath not in externals:
                        externals.add(ipath)
                        graph.add_node(Node(id=ext_id, name=ipath, kind=NodeKind.EXTERNAL_MODULE, file_path="<external>"))
                    graph.add_edge(Edge(source_id=fid, target_id=ext_id, type=EdgeType.IMPORTS, metadata=meta))
                    count += 1
        ctx.log(f"Go imports: {count} edges, {len(externals)} external packages")
        return graph

    # -- calls -------------------------------------------------------------------------------------------------
    def trace_calls(self, graph, symtab, ctx):
        """Follow the calls of each file; in an update only of those that go_tables.py names, and take over the links of the others."""
        self._link_implementers(graph, self._declared)
        stats: dict[str, int] = defaultdict(int)
        kept = self._kept(ctx)
        follow = self._to_follow(ctx, kept) if kept is not None else self._files.keys()
        links = _links_by_file(ctx.before, self._files) if kept is not None else {}
        self.own_names, noted = _names_in(graph, self._files), dict[str, Notes]()  # by file
        if kept is not None and (turned := self.own_names ^ _names_in(ctx.before, None)):
            follow |= {path for path, gf in self._files.items() if path not in follow and has_a_word_of(read_source(gf.abs_path), turned)}
        for path, gf in self._files.items():
            if kept is not None and path not in follow:
                for link in links.get(path, ()):
                    graph.add_edge(Edge(link.source_id, link.target_id, link.type, link.confidence, dict(link.metadata)))
                self._asks[path] = dict.fromkeys(kept.asks.get(path, ()))
                before = ctx.before.get_node(_file_id(path))
                noted[path] = ((before.metadata or {}) if before is not None else {}).get(NOTES, {})
                continue
            try:
                source = read_source(gf.abs_path)
            except OSError:
                continue
            self.followed.append(path)
            tree = parse_go(self._grammar, source)
            walker = _CallWalker(self, gf, source, graph, stats)
            walker.run(tree.root_node)
            noted[path] = walker.of_a_library.notes()
        for path, notes in zip(noted, with_what_can_run(noted.values(), self.may_run, partial(self._that_can_be_one, graph)), strict=True):
            if notes and (node := graph.get_node(_file_id(path))) is not None:
                node.metadata = {**(node.metadata or {}), NOTES: notes}
        _keep_alive(graph, self._files)
        self._link_outside(graph)
        self._link_in_place(graph)
        mark_roots(graph, self._files.values(), self._packages, self._declared_twice)
        self._keep(graph, ctx, kept)
        if kept is not None:
            ctx.log(f"Go calls: {len(self.followed)} of {len(self._files)} files followed, the links of the others taken over")
        ctx.log("Go calls: " + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
        return graph

    def _said_before(self, ctx) -> dict | None:
        """The data that the last build kept, if this is an update of it."""
        said = ctx.before.kept.get(self.id) if ctx.before is not None and ctx.changed is not None and not ctx.mount else None
        return said if said is not None and said["version"] == VERSION else None

    def _kept(self, ctx) -> Tables | None:
        """The tables of the last build, if this is an update that can go by them."""
        said = self._said_before(ctx)
        return Tables.of_data(said) if said is not None else None

    def _moved_outside(self, kept: Tables) -> set[str]:
        """The packages of other modules that are not what they were, and those that import one, through however many steps."""
        moved = todo = {path for path, was in kept.others.items() if self._found(path) != was}
        texts = {path: self._others.text(path) for path in kept.others} if moved and self._others is not None else {}
        while todo:
            named = [f'"{path}"'.encode() for path in todo]
            todo = {path for path, text_of in texts.items() if path not in moved and any(name in text_of for name in named)}
            moved = moved | todo
        return moved

    def _to_follow(self, ctx, kept: Tables) -> set[str]:
        def source(gf: GoFile) -> str:
            return read_source(gf.abs_path).decode("utf-8", errors="replace")

        assert self._tables is not None
        changed = (*ctx.changed.added, *ctx.changed.modified, *ctx.changed.removed)
        return to_follow(self._tables, kept, changed, self._moved_outside(kept), self._files, source, lambda ask: bool(self._brought_by(ask)))

    def _keep(self, graph, ctx, kept: Tables | None) -> None:
        """For the next update, as plain data."""
        if self._tables is None or ctx.mount:
            return
        tables = self._tables.tables
        tables.asks = {path: tuple(asks) for path, asks in self._asks.items() if asks}
        tables.brought = frozenset(ask for asks in tables.asks.values() for ask in asks if self._brought_by(ask))
        tables.always = frozenset(self._always)
        # what this project asked of other modules, and what these asked of others in their turn, by the name of the package alone, too
        read_from = {*self._read_from._asked, *self._read_from._names_outside} if self._read_from is not None else ()
        said = self._said_outside.keys() - self._packages.keys() - std_declarations().keys()
        asked = {*self._names_outside, *read_from, *said, *(kept.others if kept is not None else ())}
        tables.others = {path: self._found(path) for path in sorted(asked)}
        read = {path: unread.as_data() for path, unread in self._read_from._unread.items()} if self._read_from is not None else {}
        packages, outside, compared = (
            {path: list(kept) for path, kept in some.items()} for some in (self._as_text, {**self._outside_before, **read}, self._tables.told)
        )
        graph.kept[self.id] = {**tables.as_data(), "texts": self._texts.as_data(), "packages": packages, "outside": outside, "compared": compared}

    def _found(self, package: str) -> str:
        """What there is on this machine of a package of another module, as a digest, and whether a go.mod says that it is of one."""
        if package not in self._on_disk:
            found = hashlib.blake2b(str(self._others is not None and self._others.names(package)).encode(), digest_size=8)
            for part in self._others.said_of(package) if self._others is not None else ():
                found.update(part)
            self._on_disk[package] = found.hexdigest()
        return self._on_disk[package]

    # lookups used by the walker
    def var_type(self, ipath: str, name: str) -> GoType | None:
        """The type of a package variable, read from its value on first use, when the whole module is known."""
        pkg = self.package(ipath, name)
        if pkg is None:
            return None
        if name in pkg.var_values:
            found = pkg.var_values.pop(name)  # first: a variable set from itself, through others, has no type
            pkg.var_types[name] = reduce(agreed, map(self._value_type, found))
        return pkg.var_types.get(name)

    def _value_type(self, value: Given) -> GoType | None:
        if not value.source:
            return value.written
        text_of, value.source = value.source, b""  # read once; first, as a variable set from itself, through others, has no type
        line, column = value.start
        source = b"package p;var _ =" + b"\n" * line + b" " * column + text_of  # where it stands in the file
        spec = parse_go(self._grammar, source).root_node.named_children[1].named_children[0]
        expr = next(c for c in spec.named_children if c.type == "expression_list").named_children[0]
        types = _CallWalker(self, value.file, source, None, {}).infer_all(expr)
        value.written = types[value.result] if value.result < len(types) else None
        return value.written

    def type_given(self, pkg: GoPackage, name: str, seen_from: GoFile) -> tuple[GoType | None] | None:
        """The type that a name which several files declare has in the builds with a file; None for any other name."""
        given = pkg.given.get(name, ())
        if len(given) < 2:
            return None
        found = compiled_with(seen_from.condition, tuple(g.file.condition for g in given), seen_from.release)
        return (reduce(agreed, (self._value_type(given[i]) for i in found)),)

    def held(self, ipath: str, name: str) -> str | None:
        """The function that gives a package variable its type: `var sleep = pause`."""
        seen: set[tuple[str, str]] = set()  # a variable set from itself does not compile, but may be on disk
        while (ipath, name) not in seen and (pkg := self._packages.get(ipath)) is not None and name in pkg.held:
            seen.add((ipath, name))
            ipath, name, _condition = pkg.held[name]
            if (held_in := self._packages.get(ipath)) is not None and name in held_in.funcs:
                return held_in.funcs[name]
        return None

    def package(self, ipath: str, name: str = "") -> GoPackage | None:
        """A package of the module, or what is known of one from outside: the standard library's, or another module's. Of another
        module's the tables have only the names that were asked for: ``name`` is one the caller looks up."""
        found = self._packages.get(ipath)
        if found is None:
            if ipath not in self._from_outside:
                self._from_outside[ipath] = self._outside_package(ipath)
            found = self._from_outside[ipath]
            reader = self._read_from
            if name and reader is not None and (unread := reader._unread.get(ipath)) is not None and name not in unread.ready:
                reader._read_name(ipath, name)
        return found

    def _outside_package(self, ipath: str) -> GoPackage | None:
        return _std_package(ipath, self._standard) or self._other_package(ipath)

    def _reader(self, ipath: str) -> GoPlugin:
        """The one that read the package: for the module, for the standard library or for the other modules."""
        if ipath in self._packages or self._read_from is None or ipath not in self._read_from._packages:
            return self if ipath in self._packages else _std()
        return self._read_from

    def _other_package(self, ipath: str) -> GoPackage | None:
        """A package of a module that go.mod names, read on the first question about it."""
        if self._others is None:
            return None
        if self._read_from is None:
            self._read_from = GoPlugin()
            self._read_from._standard = self._standard
            self._read_from._others, self._read_from._read_from = self._others, self._read_from
            self._read_from._as_text_before = self._outside_before
        reader = self._read_from
        if ipath not in reader._asked:
            reader._asked.add(ipath)
            reader._read_package(ipath, self._others.files(ipath))
        return reader._packages.get(ipath)

    def _read_package(self, ipath: str, paths: list[Path]) -> None:
        """Read a package from outside: nothing of it enters the graph of the build."""
        found: list[tuple[Item, str]] = []
        for path in paths:
            source = path.read_bytes()
            head, package, cgo = head_of(source.decode("utf-8", errors="replace"))
            condition = build_condition(path.name, head, cgo)
            if rank := build_rank(condition):  # not what only `-tags` compiles, such as a script
                found.append((Item(f"{ipath}/{path.name}", path, source, ipath, rank, condition=condition, own=False), package))
        name = max(found, key=lambda each: each[0].rank)[1] if found else ""
        items = [item for item, package in found if package == name]
        if items:
            key = key_of(items, {})  # which builtin types they hide, they say themselves
            self._unread[ipath] = Outside(items, key, self._as_text_before.get(ipath, ()))
            self._packages[ipath] = GoPackage(ipath, name, files=[item.path for item in items])

    def _outline(self, ipath: str) -> Outline:
        unread = self._unread[ipath]
        if unread.outline is None:
            unread.outline = Outline(self._grammar, unread.items)
            self._hidden[ipath] = frozenset(unread.outline.types & GO_BASIC_TYPES)
            if not unread.outline.sure:
                declared = (self._top_level(item.source, types_only=True) for item in unread.items if _BUILTIN_TYPE.search(item.source))
                self._hidden[ipath] = frozenset().union(*declared) & GO_BASIC_TYPES
        return unread.outline

    def _read_name(self, ipath: str, name: str) -> None:
        """Read what a package of another module declares under a name, on the first question about it."""
        unread = self._unread[ipath]
        unread.ready.add(name)
        number = unread.numbers.get(name)
        if unread.whole or number == -1:
            return
        if number is not None:
            read = of_text(unread.texts[number], {item.path: item for item in unread.items}, self._same_answers, self._node_before)
            if read is not None:
                unread.ready.update(each for each, n in unread.numbers.items() if n == number)
                return self._join(ipath, read)
        outline = self._outline(ipath)
        if not outline.sure:
            unread.whole = True
            read, names = self._parsed(unread.items), {name}
        elif (group := outline.groups.get(name)) is None:
            unread.numbers[name] = -1
            return
        else:
            read, names = FolderRead(), group.names
            for item, tree in outline.trees(group):
                self._parse_file(read, item, tree)
        for file in read.files:
            file.nodes.clear()
        unread.ready |= names
        unread.take(names, as_text(read, own=False))
        self._join(ipath, read)

    def _join(self, ipath: str, read: FolderRead) -> None:
        """Put what was read of some names into the tables of their package."""
        package = self._packages[ipath]
        for found in read.packages.values():
            package.hides = found.hides
            for table in _BY_NAME:
                getattr(package, table).update(getattr(found, table))
        for found_in in read.files:
            file = found_in.file
            file.package = package
            if (known := self._files.get(file.path)) is not None:  # one table for all that is read of a file
                known.func_types.update(file.func_types)
                file.func_types = known.func_types
            self._take_in(found_in)

    def _name_outside(self, ipath: str) -> str | None:
        """The name in the package clause of a package of another module."""
        if self._others is None or ipath in std_declarations():
            return None
        if ipath not in self._names_outside:
            surest = 0, ""
            for file in self._others.files(ipath):
                head, package, cgo = head_of(file.read_bytes().decode("utf-8", errors="replace"))
                surest = max(surest, (build_rank(build_condition(file.name, head, cgo)), package), key=lambda named: named[0])
                if surest[0] == _EVERY_BUILD:
                    break
            self._names_outside[ipath] = surest[1] or None
        return self._names_outside[ipath]

    def _info(self, ref: GoType | None) -> TypeInfo | None:
        if isinstance(ref, TypeRef) and ref.pkg == TYPE_PARAMETER:
            return self.type_params.get(ref.name)
        pkg = self.package(ref.pkg, ref.name) if isinstance(ref, TypeRef) else None
        return pkg.types.get(ref.name) if pkg is not None and isinstance(ref, TypeRef) else None

    def _declared_as(self, t: TypeRef, info: TypeInfo, seen_from: GoFile | None = None) -> GoType | None:
        shape, pkg = info.underlying, self.package(t.pkg, t.name)
        shapes = pkg.shapes.get(t.name, ()) if pkg is not None and seen_from is not None else ()
        if len(shapes) > 1 and seen_from is not None:
            found = compiled_with(seen_from.condition, tuple(gf.condition for gf, _shape, _alias in shapes), seen_from.release)
            each = [shapes[i][1] for i in found]
            merged = reduce(agreed, each)
            if merged is not None or shape not in each:  # else the one whose members are known, beside an alias of another type
                shape = merged
        return substitute(shape, t.args, t.keys) if info.bounds else shape

    def unaliased(self, t: GoType | None) -> GoType | None:
        """The type an alias stands for."""
        seen: set[TypeRef] = set()  # an alias of itself does not compile, but may be on disk
        while isinstance(t, TypeRef) and t not in seen and (info := self._info(t)) is not None and info.kind == NodeKind.TYPE_ALIAS:
            if info.underlying is None and info.methods:  # another type in each build
                return t
            seen.add(t)
            t = self._declared_as(t, info)
        return t

    def underlying(self, t: GoType | None, seen_from: GoFile | None = None) -> GoType | None:
        """What a type is made of, through the names it is declared as. An interface, or a type of another module, is
        itself. The answer is kept as that of ``select``."""
        if not isinstance(t, TypeRef):
            return t
        if not _is_of_package(t):
            return self._underlying(t, seen_from)
        asked = (t.pkg, t.name, seen_from.condition, seen_from.release) if seen_from is not None else (t.pkg, t.name, None, 0)
        if asked not in self._made_of:
            self._made_of[asked] = self._underlying(t, seen_from)
        return self._made_of[asked]

    def _underlying(self, t: GoType | None, seen_from: GoFile | None, *, through: list[TypeRef] | None = None) -> GoType | None:
        seen: set[TypeRef] = set()  # `type A B; type B A` does not compile, but may be on disk
        while isinstance(t, TypeRef) and t not in seen and (info := self._info(t)) is not None and info.underlying is not None:
            seen.add(t)
            if through is not None:
                through.append(t)
            t = self._declared_as(t, info, seen_from)
        return t

    def select(self, t: GoType | None, name: str, seen_from: GoFile | None = None, *, of_package: str = "") -> tuple[Selected, ...]:
        """What ``x.name`` is on a value of type ``t``, at the shallowest depth as in Go. Where declarations for different
        builds make that differ there are several, for the builds of the file that says it (``seen_from``) or for any.
        ``of_package``: the name is one without export of this package, and one of another package is another name, at whatever depth (Go spec,
        "Uniqueness of identifiers").

        The answer is kept for a type that a package declares. Not for one with type arguments, which two equal TypeRefs may
        have differently, nor for a function's own type or type parameter: the next block or function may have another of
        that name."""
        if isinstance(t, EitherOf):
            return tuple(s for x in t.types for s in self.select(x, name, seen_from, of_package=of_package))
        condition, release = (seen_from.condition, seen_from.release) if seen_from is not None else (None, 0)
        if not isinstance(t, TypeRef) or not _is_of_package(t):
            return self._select(t, name, condition, release, of_package)
        asked = t.pkg, t.name, name, condition, release, of_package
        known = self._selected.get(asked)
        if known is None:
            known = self._selected[asked] = self._select(t, name, condition, release, of_package)
        return known

    def _select(self, t: GoType | None, name: str, condition: str | None, release: int, of_package: str) -> tuple[Selected, ...]:
        """``select`` for the builds of a file with this build_condition, or for any."""
        found, needed = self._candidates(t, name, of_package)
        if len(found) == 1 and not found[0][0].way:
            return (found[0][1],)
        likely, every = nearest(condition, tuple(candidate for candidate, _hit in found), needed, release)
        return tuple(replace(found[i][1], likely=i in likely) for i in every) or (Selected(t),)

    def _candidates(self, t: GoType | None, name: str, of_package: str) -> tuple[list[tuple[Candidate, Selected]], Needed]:
        """What ``x.name`` may be on a value of type ``t`` in one build or another, nearest first, and the types on the way
        to it; a single one without a way where that is the same in every build."""
        found: list[tuple[Candidate, Selected]] = []
        ends: list[tuple[Candidate, Selected]] = []  # a build may have the type without the name
        needed: dict[tuple[Way, tuple[str, ...]], None] = {}
        level, depth, places = [_At(t, t)], 0, count(1)
        passed: dict[tuple[GoType | None, bool], list[set]] = {}  # the ways to each type so far
        while level:
            deeper: list[_At] = []
            for at in level:  # which grows: an interface has the methods of those it embeds as its own
                t_here = self._alias_of_all_builds(at.type)
                info, shapes = self._info(t_here), self._shapes(t_here)
                conditions = tuple(gf.condition for gf, _shape, _alias in shapes)
                if any(conditions):
                    needed[at.way, conditions] = None
                own = "" if of_package and isinstance(t_here, TypeRef) and t_here.pkg != of_package else name  # "": all its names are others
                hits = self._own_methods(at, t_here, info, conditions, own) if own else []
                if all(way for way, _hit in hits):  # else every build has it here
                    versions = self._versions(at, t_here, info, shapes)
                    if depth == 0:
                        ends += ((Candidate(sys.maxsize, 0, way, absent=True), Selected(of)) for _shape, _alias, of, way in versions if way)
                    beside, below = _look(at, versions, own, hits, self.in_place)
                    deeper += (replace(each, place=next(places)) for each in below)
                    level += (each for each in beside if each not in level)
                found += ((Candidate(depth, at.place, way, at.twice), hit) for way, hit in hits)
            if any(not candidate.way for candidate, _hit in found):  # every build has one by now
                break
            for at in level:
                passed.setdefault((at.type, at.made_from), []).append(set(at.way))
            level, depth = self._once_each(deeper, passed), depth + 1
        if not any(candidate.way for candidate, _hit in found or ends):
            alone = found and len({candidate.place for candidate, _hit in found}) == 1 and not found[0][0].twice
            return [(Candidate(0, 0, ()), found[0][1] if alone else Selected(t))], ()  # two at one depth are none (Go spec, "Selectors")
        return found + ends, tuple(needed)

    def _once_each(self, embedded: list[_At], passed: Mapping[tuple[GoType | None, bool], list[set]]) -> list[_At]:
        """The embedded types to look at next: not one that every build has nearer, and marked where several bring the same."""
        out: dict[tuple[GoType | None, Way], _At] = {}
        for at in embedded:
            t = self._alias_of_all_builds(at.type)
            if any(way <= set(at.way) for way in passed.get((t, False), ())) or (len(at.way) > 1 and not possible(at.way)):
                continue
            key = t, at.way
            out[key] = replace(out[key], twice=True) if key in out else replace(at, type=t)
        return list(out.values())

    def _versions(
        self, at: _At, t: GoType | None, info: TypeInfo | None, shapes: list[tuple[GoFile, GoType | None, bool]]
    ) -> list[tuple[GoType | None, bool, GoType | None, Way]]:
        """What a type is declared as, whether by an alias, the type that the value then has, and the way there: more than one
        where files of different builds declare it. An alias of another module keeps its name (`json.Marshaler`)."""
        if not isinstance(t, TypeRef):
            return [(x, True, at.of, at.way) for x in (t.types if isinstance(t, EitherOf) else (t,))]
        if info is None:
            return []
        if len(shapes) < 2:
            embedded = (substitute(e, t.args, t.keys) for e in info.embedded) if info.bounds else info.embedded
            shape = self._declared_as(t, info)
            made_of = InterfaceOf((), tuple(e for e in embedded if e is not None)) if shape is None else shape
            return [(made_of, info.kind == NodeKind.TYPE_ALIAS, at.of, at.way)]
        ways = _ways(at.way, tuple(gf.condition for gf, _shape, _alias in shapes))
        out = []
        for i, way in ways:
            _gf, shape, alias = shapes[i]
            shape = substitute(shape, t.args, t.keys) if info.bounds else shape
            out.append((shape, alias, shape if alias and t.pkg in self._packages else at.of, way))
        return out

    def _alias_of_all_builds(self, t: GoType | None) -> GoType | None:
        """The type a name stands for, as far as it is the same alias in every build."""
        seen: set[TypeRef] = set()
        while (
            isinstance(t, TypeRef) and t not in seen and (info := self._info(t)) is not None and info.kind == NodeKind.TYPE_ALIAS
            and len(self._shapes(t)) < 2
        ):
            seen.add(t)
            t = self._declared_as(t, info)
        return t

    def declared_as(self, t: TypeRef) -> tuple[GoType | None, ...]:
        """What each declaration makes a type with a name, in whatever build; None for what is not known, and for an interface without a
        method. Nothing where each is a type like `int`."""
        info = self._info(t)
        if info is None or t.pkg == TYPE_PARAMETER:
            return (None,)
        shapes = [shape for _gf, shape, _alias in self._shapes(t)] or [info.underlying]
        return () if info.plain else tuple(substitute(shape, t.args, t.keys) if info.bounds else shape for shape in shapes)

    def _shapes(self, t: GoType | None) -> list[tuple[GoFile, GoType | None, bool]]:
        pkg = self.package(t.pkg, t.name) if isinstance(t, TypeRef) else None
        return pkg.shapes.get(t.name, []) if pkg is not None and isinstance(t, TypeRef) else []

    def _own_methods(
        self, at: _At, t: GoType | None, info: TypeInfo | None, conditions: tuple[str, ...], name: str
    ) -> list[tuple[Way, Selected]]:
        """The methods of a name that a type declares, in one build or another. ``conditions``: of its own declarations."""
        if t == ERROR and name in ERROR_METHODS:
            return [(at.way, Selected(at.of, None, FuncOf((None,), plain=True), key=ERROR_METHODS[name]))]
        pkg = self.package(t.pkg, t.name) if isinstance(t, TypeRef) and info is not None else None
        if pkg is None or info is None or not isinstance(t, TypeRef):
            return []
        key = f"{t.name}.{name}"
        declared = pkg.declared.get(key, [])
        if not declared and (name not in info.methods or len(conditions) > 1):  # an alias gives its methods away
            return []
        types = [given.written for given in pkg.given[key]] if declared else [pkg.func_types.get(key)]
        declared = declared or [(info.methods[name], "")]
        module = t.pkg in self._packages
        plugin = self._reader(t.pkg)
        way = (*at.way, (-1, conditions)) if len(conditions) > 1 else at.way
        out = []
        for i, on in _ways(way, tuple(condition for _node, condition in declared)):
            node = declared[i][0]
            if not at.made_from or node in plugin._of_interfaces:
                said = plugin._sigs.get(node)
                key_of = _instance(said, t.keys or None) if said is not None else None
                gives = _on_receiver(types[i], len(info.bounds), t) if info.bounds else types[i]
                out.append((on, Selected(at.of, node if module else None, gives, key=key_of)))
        return out

    def member_type(self, t: GoType | None, name: str, seen_from: GoFile) -> GoType | None:
        """The type of ``x.name`` on a value of type ``t``."""
        found = [s for s in self.select(t, name, seen_from) if s.found]
        return reduce(agreed, (s.type for s in [s for s in found if s.likely] or found)) if found else None

    def methods(self, t: GoType | None, name: str) -> tuple[str, ...]:
        """The methods ``name`` of a type in any build: its own, those an embedded type promotes, or an interface's
        declaration."""
        return tuple(dict.fromkeys(s.node for s in self.select(t, name) if s.node is not None))

    def dispatch_targets(self, recv: GoType | None, name: str) -> list[str]:
        """Module methods a call through an interface-typed receiver can reach.

        Only types that provably implement the interface are linked: module types that embed it (the wrapper
        pattern, also for interfaces from other modules such as an HTTP response writer) and, for a module
        interface, module types that have all of its methods, declared or embedded. Plain name matching over every type with the
        method doubles recall on some repositories but costs a third of precision, so it is not done. A call on an
        ``error`` links to none: any error type of the module would do.
        """
        recv = self.unaliased(recv)
        if self.dispatch == "off" or not isinstance(recv, (TypeRef, InterfaceOf)) or recv == ERROR:
            return []
        out: dict[str, None] = {}
        for receiver in dict.fromkeys(receiver for receiver, _node in self._dispatch_by_name.get(name, ())):
            if recv in self._embedded_in(receiver):
                asks: dict[str, Signature | None] = {name: None, **self.method_set(recv)}  # not known: with any signature
                having = self._in_one_build(receiver, asks, self._there(recv))
            else:
                having = self._implementing(receiver, recv, self._there(recv), name)
            out.update(dict.fromkeys(having.get(name, ()) if having is not None else ()))
        return list(out)

    def may_run(self, interface: TypeRef, name: str) -> list[str]:
        """The methods of the project that a call of a library's interface can run: each with this name whose signature fits. Whether its type
        has the other methods as well does not count, since the value can be a struct that embeds it beside something that has them: one
        written in place, or one that the library makes (`io.NopCloser(mine).Read` is `mine.Read`). Too many to link (see
        ``dispatch_targets``)."""
        if not self._called:
            for node_id in self._sigs:
                self._called.setdefault(node_id.rpartition(":")[0].rpartition(".")[2], []).append(node_id)
        asked = self.method_set(interface).get(name) if not self._differs_by_build(interface) else None
        called = self._called.get(name, ())
        if any(self._hands_on(self._receiver_of(n)) for n in called):
            asked = None  # `type hook func(string)` with this method, or a list of such, can hand the call on to one of any signature
        return [n for n in called if asked is None or self._may_be_one(asked, self._sigs[n])]  # None: any will do

    def _hands_on(self, t: TypeRef) -> bool:
        """Whether a value of the type is a function, or a list or a map of some, that its own method can call without another name. A struct
        has one in a field: that is a name."""
        return not isinstance(self.underlying(t), StructOf) and can_hold_a_function(self, t)

    def _receiver_of(self, method: str) -> TypeRef:
        """The type on which a method of the project is declared, by its node."""
        path, name, _kind = method.split(":")
        return TypeRef(self._files[path].package.import_path, name.rpartition(".")[0])

    def _differs_by_build(self, interface: TypeRef) -> bool:
        """Whether an interface, or one that it embeds, is declared more than once: its methods can have another signature in each build."""
        todo, seen = [interface], set[GoType]()
        while todo:
            t = todo.pop()
            if len(self._shapes(t)) > 1:
                return True
            if t not in seen and (info := self._info(t)) is not None:
                todo += [each for each in (*info.embedded, info.underlying) if isinstance(each, TypeRef)]
            seen.add(t)
        return False

    def _that_can_be_one(self, graph: KnowledgeGraph, names: Collection[str]) -> dict[str, list[str]]:
        """By name, the symbols of the project that a library's value can be or can have in it: a function, a method, a type (a value of it),
        and a field, a constant or a variable that can hold a function itself."""
        out: dict[str, list[str]] = {name: [] for name in names}
        if not out:
            return out
        held = {NodeKind.FIELD, NodeKind.CONSTANT}
        for node in graph.iter_nodes():
            if node.name in out and node.file_path in self._files and node.kind not in held | {NodeKind.FILE, NodeKind.FOLDER}:
                out[node.name].append(node.id)
        errors = any(  # `type failure func() string` with a method `Error`: only then can an `error` be a function
            "Error" in info.methods and can_hold_a_function(self, TypeRef(path, name), errors=False)
            for path, package in self._packages.items() for name, info in package.types.items()
        )
        for (package, of, name), declared in self.members.declared.items():
            if name not in out:
                continue
            types = [(s.type, s.plain) for s in self.select(TypeRef(package, of), name)] if of else [(self.var_type(package, name), False)]
            if any(can_hold_a_function(self, t, plain, errors=errors) for t, plain in types):
                out[name] += [node_id for node_id, _condition in declared]
        return {name: sorted(found) for name, found in out.items()}

    def is_of_a_library(self, package: str) -> bool:
        """Whether an import path is known to lead out of the project: to the standard library, or to a module that a go.mod names. Any other
        that is not found can be the project's own: a folder of a GOPATH without a go.mod, or code that is still to be generated."""
        if package not in self._said_outside:
            named = self._others is not None and self._others.names(package)
            self._said_outside[package] = package not in self._packages and (named or package in std_declarations())
        return self._said_outside[package]

    def _there(self, t: TypeRef | InterfaceOf, which: int = -1) -> Way:
        """The builds that have a type, or that declaration of it; nothing where every build has it, or none can."""
        way = ((which, tuple(gf.condition for gf, _shape, _alias in self._shapes(t))),)
        return way if any(way[0][1]) and possible(way) else ()

    def _link_in_place(self, graph) -> None:
        """IMPLEMENTS from each method that fits to an interface written in place: to the first of the places that ask for
        the same methods, which the others name in ``dispatches``. A link from each call to each type that fits would be
        calls x types."""
        places: dict[tuple, tuple[InterfaceOf, dict[str, None]]] = {}
        for written in self._written_in_place:
            asked = frozenset(self.method_set(written).items())
            for (name, _type, _key), method in zip(written.methods, written.node_ids, strict=True):
                places.setdefault((asked, written.embedded, name), (written, {}))[1][method] = None
        for (_asked, _embedded, name), (interface, methods) in places.items():
            first, *others = methods
            for other in others:
                graph.get_node(other).metadata.setdefault("dead_code_refs", []).append(first)
            self._dispatches(graph, methods, first)
            for fits in self.dispatch_targets(interface, name):
                self._link_implements(graph, fits, first)

    def outside_method(self, recv: GoType | None, name: str, asker: GoFile) -> str | None:
        """The node of a method that an interface has from outside the module (`http.ResponseWriter.Write`), if a type of
        the module has it as well."""
        recv = self.unaliased(recv)
        if isinstance(recv, InterfaceOf):  # it embeds the one that has the method
            self._always.add(asker.path)
            asked = [*(e.written for e in recv.embedded if isinstance(e, TypeRef)), *(f"{m}{a} {b}" for m, (a, b) in self.method_set(recv).items())]
            node_id = _outside_id(f"interface{{ {'; '.join(sorted(asked))} }}", name)
            if node_id not in self._outside:
                self._outside[node_id] = self.dispatch_targets(recv, name)
        elif isinstance(recv, TypeRef):
            if not self.may_be_an_interface(recv):  # a type that embeds the interface has its methods
                embedded = [e for e in self._embedded_in(recv) if self._has_from_outside(e, name)]
                if len(embedded) != 1:
                    return None
                recv = embedded[0]
            self._asks[asker.path][ask := (recv.pkg, recv.name, name)] = None
            node_id = _outside_id(recv.written, name)
            self._outside[node_id] = self._brought_by(ask)
        else:
            return None
        return node_id if self._outside[node_id] else None

    def _brought_by(self, ask: Ask) -> list[str]:
        """The methods of the module that a call of one that an interface has from outside may run, whatever its type arguments."""
        if ask not in self._brought:
            package, interface, method = ask
            self._brought[ask] = self.dispatch_targets(TypeRef(package, interface), method)
        return self._brought[ask]

    def _link_outside(self, graph) -> None:
        """The node of each method from outside that a call has asked for, with IMPLEMENTS from each method that may run."""
        for asks in self._asks.values():
            self._outside.update((_outside_id(TypeRef(ask[0], ask[1]).written, ask[2]), self._brought_by(ask)) for ask in asks)
        for node_id, reached in sorted(self._outside.items()):
            if reached:
                name = node_id.split(":", 1)[1].rpartition(":")[0]
                graph.add_node(Node(id=node_id, name=name, kind=NodeKind.EXTERNAL_MODULE, file_path="<external>",
                                    metadata={"language": "go", "dispatches": node_id}))
                for method in reached:
                    self._link_implements(graph, method, node_id)

    def _has_from_outside(self, t: TypeRef, name: str) -> bool:
        """Whether a type of another module can be an interface with a method of that name. One with a small first letter
        belongs to a package of its own module."""
        if t.pkg in self._packages or not name[:1].isupper() or not self.may_be_an_interface(t):
            return False
        return self._info(t) is None or name in self.method_set(t)

    def may_be_an_interface(self, recv: TypeRef) -> bool:
        """Whether a type can be an interface. Every one of a package that is known is known."""
        return self.is_interface(recv) or (self._info(recv) is None and self.package(recv.pkg) is None)

    def _embedded_in(self, ref: TypeRef | InterfaceOf) -> dict[TypeRef, None]:
        """The types a type embeds in some build, at any depth, nearest first."""
        out: dict[TypeRef, None] = {}
        level = [ref]
        while level:
            embedded = (e for at in level for e in map(self.unaliased, self._embeds(at)) if isinstance(e, TypeRef))
            level = [e for e in dict.fromkeys(embedded) if e not in out and e != ref]
            out.update(dict.fromkeys(level))
        return out

    def _embeds(self, t: TypeRef | InterfaceOf) -> Iterable[GoType | None]:
        """The types that a type embeds in some build, and those it is made from there."""
        info = self._info(t)
        shapes = [(shape, alias) for _gf, shape, alias in self._shapes(t)] if info is not None else []
        if len(shapes) < 2:
            shapes = [(info.underlying, info.kind == NodeKind.TYPE_ALIAS)] if info is not None and info.underlying is not None else []
            yield from info.embedded if info is not None and not shapes else ()
        for shape, alias in [(t, False)] if isinstance(t, InterfaceOf) else shapes:
            if isinstance(shape, (StructOf, InterfaceOf)):
                yield from shape.embedded
            elif isinstance(shape, TypeRef) and (self._is_known(shape) or not (alias or (info and info.methods))):
                yield shape  # one that is not known is an interface only if no method is declared on the type

    def _implementing(
        self, ref: TypeRef, iface: TypeRef | InterfaceOf, there: Way, called: str | None = None
    ) -> dict[str, tuple[str, ...]] | None:
        """The methods with which a type implements a module interface, by name: with some type arguments, those that it has
        in a build where it has every one and that has the interface (``there``); None if there is no such build. What such
        an interface asks for by embedding one that is not known cannot be seen here, but for the name that is ``called``."""
        asks = self.method_set(iface)
        if not asks or (isinstance(iface, TypeRef) and iface.pkg not in self._packages):
            return None
        named: dict[str, Signature | None] = {called: None} if called is not None else {}
        return self._in_one_build(ref, named | asks, (*self._there(ref), *there))

    def _in_one_build(self, ref: TypeRef, asks: Mapping[str, Signature | None], there: Way) -> dict[str, tuple[str, ...]] | None:
        """The methods with these signatures (None: with any) that a type has in a build where it has all of them, and that
        has ``there``. Without a node: what a type of another module may bring, where no build has the name itself."""
        selectors, having, out = [], [], dict.fromkeys(asks, ())
        for name, key in asks.items():
            found, needed = self._candidates(ref, name, "")
            hits = [hit for _candidate, hit in found]
            keys = [self._unalias(hit.key) if hit.key is not None else None for hit in hits]
            if not any(keys) and not any(hit.is_field for hit in hits) and self.may_bring(ref, name):
                continue
            will_do = tuple(has is not None and (key is None or instances([key], [has])) for has in keys)
            if not any(will_do):
                return None
            selectors.append((tuple(candidate for candidate, _hit in found), needed, will_do))
            having.append((name, key, hits, keys))
        chosen = in_one_build(tuple(selectors), there)
        if chosen is None:
            return None
        alone = [(key, has) for (_name, key, _hits, keys), each in zip(having, chosen, strict=True) if key and len(each) == 1 and (has := keys[each[0]])]
        if not instances([key for key, _has in alone], [has for _key, has in alone]):
            return None  # each would do, but not with the same type arguments
        for (name, _key, hits, _keys), each in zip(having, chosen, strict=True):
            nodes = (hits[i].node for i in each)
            out[name] = tuple(dict.fromkeys(node for node in nodes if node is not None and node not in self._of_interfaces))
        return out

    def may_bring(self, t: GoType | None, name: str) -> bool:
        """Whether a type of another module, which is not known, may give a type a method. One with a small first letter
        belongs to a package of its own module."""
        return name[:1].isupper() and isinstance(t, (TypeRef, InterfaceOf)) and any(not self._is_known(e) for e in (t, *self._embedded_in(t)))

    def lacks(self, t: TypeRef, name: str, asked: Signature, seen_from: GoFile, of_package: str) -> bool:
        """Whether a type surely has no method of that name and signature in the builds of a file. Where something that it is made of is not
        declared in what was read, nobody can tell. ``of_package``: see ``select``."""
        found = [s for s in self.select(t, name, seen_from, of_package=of_package) if s.found]
        if not found:
            return all(e == ERROR or self._info(e) is not None for e in (t, *self._embedded_in(t)))
        return all(s.is_field or (s.key is not None and not self._may_be_one(asked, self._unalias(s.key))) for s in found)

    def _may_be_one(self, a: Signature, b: Signature) -> bool:
        """Whether two signatures can be the same. A type that is declared in nothing that was read can be any: it may be an alias, and two
        files may have its package under other paths (``_learn_names``)."""

        def opened(said: str) -> str:
            return _WORD.sub(lambda m: m[0] if self._is_read(m[2]) else f"{m[1] or ''}{UNKNOWN}", said)

        return instances([a], [b]) or instances([(opened(a[0]), opened(a[1]))], [(opened(b[0]), opened(b[1]))])

    def _is_read(self, word: str) -> bool:
        """Whether a word of a signature is one of the language, a name that is none of a type, or a type whose declaration was read."""
        path, _dot, name = word.rpartition(".")
        return not path or word[0] == "=" or self._info(TypeRef(path, name)) is not None

    def _is_known(self, t: TypeRef | InterfaceOf) -> bool:
        """Whether what a type has is known: it is one of a package that is known, or the ``error``."""
        return isinstance(t, InterfaceOf) or self._info(t) is not None or t == ERROR or self.package(t.pkg) is not None

    def method_set(self, iface: TypeRef | InterfaceOf) -> dict[str, Signature]:
        """The methods of an interface, those of the interfaces it embeds included: name -> signature."""
        out: dict[str, Signature] = {}
        for name, said, _package in self._asked_by(iface):
            out.setdefault(name, said)
        return out

    def package_of_hidden(self, iface: TypeRef | InterfaceOf, name: str) -> str:
        """The package that gives an interface a method without export, see ``select``; "" for one with it, and where the interface has no name."""
        return "" if name[:1].isupper() else next((package for each, _said, package in self._asked_by(iface) if each == name), "")

    def _asked_by(self, iface: TypeRef | InterfaceOf) -> Iterator[tuple[str, Signature, str]]:
        """Each method of an interface and of those it embeds: name, signature, and the package that declares it."""
        stack, seen = [self.unaliased(iface)], set()
        while stack:
            at = stack.pop()
            if at in seen:
                continue
            seen.add(at)
            info = self._info(at)
            if isinstance(at, InterfaceOf):
                yield from ((name, self._unalias(key), "") for name, _type, key in at.methods)
                stack += map(self.unaliased, at.embedded)
            elif at == ERROR:
                yield from ((name, said, "") for name, said in ERROR_METHODS.items())
            elif info is not None and info.kind == NodeKind.INTERFACE and isinstance(at, TypeRef):
                sigs = self._reader(at.pkg)._sigs
                args = at.keys if info.bounds and at.keys else None
                yield from ((name, self._unalias(_instance(sigs[node_id], args)), at.pkg) for name, node_id in info.methods.items())
                stack += (self.unaliased(substitute(e, at.args, at.keys) if args else e) for e in info.embedded)
            elif isinstance(declared_as := self.underlying(at), (TypeRef, InterfaceOf)):  # `type closer io.Closer`
                stack.append(declared_as)

    def type_node(self, ipath: str, name: str) -> str | None:
        """The node of a package's type."""
        pkg = self._packages.get(ipath)
        info = pkg.types.get(name) if pkg is not None else None
        return info.node_id or None if info is not None else None

    def is_type(self, ref: TypeRef) -> bool:
        """Whether the name is a known type."""
        return self._info(ref) is not None

    def bounds(self, t: GoType | None) -> tuple[GoType | None, ...]:
        """What the type arguments of a generic type must satisfy."""
        info = self._info(t)
        return info.bounds if info is not None else ()

    def is_interface(self, t: GoType | None) -> bool:
        t = self.underlying(t)
        if not isinstance(t, TypeRef):
            return isinstance(t, InterfaceOf)
        info = self._info(t)
        return info is not None and info.kind == NodeKind.INTERFACE


def _is_of_package(t: TypeRef) -> bool:
    """Whether a type is one that a package declares, without type arguments: it means the same wherever it stands."""
    return not t.args and not t.keys and t.pkg != TYPE_PARAMETER and "#" not in t.name


def _instance(key: Signature, args: Sequence[str] | None) -> Signature:
    """The signature of a method of a generic type for these arguments; None: for any."""
    return filled(key[0], args), filled(key[1], args)


def _look(
    at: _At, versions: list[tuple[GoType | None, bool, GoType | None, Way]], name: str, hits: list[tuple[Way, Selected]], in_place: Set[str]
) -> tuple[list[_At], list[_At]]:
    """The types whose methods a type has as its own, and those it embeds; what it has by the name itself goes to ``hits``."""
    beside, below = [], []
    for shape, alias, of, way in versions:
        if isinstance(shape, StructOf):
            hits += (
                (way, Selected(of, None, fld_type, is_field=True, plain=name in shape.plain)) for fld, fld_type in shape.fields if fld == name
            )
            below += (_At(e, of, 0, way, at.twice) for e in shape.embedded)
        elif isinstance(shape, InterfaceOf):
            for i, (method, method_type, key) in enumerate(shape.methods):
                if method == name:
                    node_id = shape.node_ids[i] if i < len(shape.node_ids) else None
                    hits.append((way, Selected(of, node_id if node_id in in_place else None, method_type, key=key)))
            beside += (_At(e, of, at.place, way, at.twice) for e in shape.embedded)
        elif isinstance(shape, (TypeRef, EitherOf)):
            beside.append(_At(shape, of, at.place, way, at.twice, at.made_from or not alias))
    return beside, below


def _ways(way: Way, conditions: tuple[str, ...]) -> list[tuple[int, Way]]:
    """Each of the declarations of a name, by its build_condition, and the way to it."""
    if conditions == ("",):
        return [(0, way)]
    return [(i, way if (i, conditions) in way else (*way, (i, conditions))) for i in range(len(conditions))]


_STD_LOCK = threading.RLock()


@cache
def _std() -> GoPlugin:
    """The standard library, with the packages that `_std_package` was asked for."""
    return GoPlugin()


def _std_package(path: str, standard: StandardLibrary | None) -> GoPackage | None:
    """What is known of a package of the standard library, read as if it were of a module."""
    declared = std_declarations().get(path)
    if declared is None:
        return None
    # _take_in adds the package on its first file. Other readers need the last file's tables too.
    with _STD_LOCK:
        reader = _std()
        if path in reader._packages:
            return reader._packages[path]
        name = std_name(path)
        items = []
        for i, (condition, source) in enumerate(declared.items()):
            file, whole = f"{path}/{name}{i or ''}.go", f"package {name}\n{source}".encode()
            items.append(Item(file, Path(file), whole, path, build_rank(condition), condition=condition, own=False))
        folder = standard.read(reader, items) if standard is not None else reader._parsed(items)
        for read in folder.files:
            reader._take_in(read)
        return reader._packages[path]


# Nodes that open a block of their own (Go spec, "Blocks"): the names declared inside end with them. A function's body
# shares the block of its parameters, so _walk_def and a func_literal open that one themselves.
_BLOCKS = frozenset({
    "block", "if_statement", "for_statement", "expression_switch_statement", "type_switch_statement", "select_statement",
    "expression_case", "default_case", "communication_case",
})


class _Scopes:
    """The local names of one definition, innermost block last. A name declared with an unknown type still hides the
    outer one."""

    def __init__(self) -> None:
        self._blocks: list[dict[str, Local]] = [{}]
        self.has_factory = False
        self.at = object()  # another one after each change: what was read with the names before may mean something else

    def open(self) -> None:
        self._blocks.append({})
        self.at = object()

    def close(self) -> None:
        self._blocks.pop()
        self.at = object()

    def declare(
        self, name: str, t: GoType | None = None, *, is_type: bool = False, type_id: str | None = None,
        factory_value: FactoryValue | None = None, factory_fields: dict[str, tuple[int, ...]] | None = None,
        factory_frame: int | None = None,
    ) -> None:
        if name != "_":
            if factory_value is not None or factory_fields:
                self.has_factory = True
            self._blocks[-1][name] = Local(
                t, is_type, type_id, factory_value=factory_value, factory_fields=factory_fields, factory_frame=factory_frame,
            )
            self.at = object()

    def in_block(self, name: str) -> Local | None:
        """The name as the innermost block declares it."""
        return self._blocks[-1].get(name)

    def get(self, name: str) -> Local | None:
        """The name as the code at this point sees it; None when it is not a local."""
        for block in reversed(self._blocks):
            if name in block:
                return block[name]
        return None


_Gives = tuple[GoType | None, ...]  # the types of what an expression gives
_Asking = Asking[_Gives]


def _first(given: _Gives) -> GoType | None:
    return given[0] if given else None


class _CallWalker:
    """Walk one file: track the enclosing definition and the types of the local names in each block."""

    def __init__(self, plugin: GoPlugin, gf: GoFile, source: bytes, graph, stats) -> None:
        self.p, self.gf, self.src, self.graph, self.stats = plugin, gf, source, graph, stats
        self.pkg = gf.package
        self.file_id = f"{gf.path}:{gf.path.rsplit('/', 1)[-1]}:File"
        self.scopes = _Scopes()
        self.used: dict[tuple[str, str], tuple[list[Edge], set[tuple[int, int]]]] = {}  # (user, type) -> the links made, and the places
        self.builds: dict[tuple[str, str], set[tuple[int, int]]] = {}  # (user, type) -> the places where it builds a value of the type
        self.positional_literals: dict[tuple[str, str], dict[tuple[int, int], tuple[SyntaxNode, int]]] = {}
        self._known: dict[tuple[int, int], tuple[object, _Gives]] = {}  # place of an expression -> the names as they were, and what it gives
        self._of_package: dict[tuple[int, int], tuple[object, tuple[str, str]]] = {}  # the same for `pkg.Name`, see _qualified
        self.handover, self.uses, self.of_a_library = Handover(self), Uses(self), OfALibrary(self)

    def run(self, root) -> None:
        self.handover.index_factories(root)
        for child in root.children:
            self.scopes = _Scopes()
            if child.type == "function_declaration":
                name = text(child.child_by_field_name("name"), self.src)
                caller = self.pkg.funcs.get(name)
                caller = caller if caller and caller.startswith(self.gf.path + ":") else f"{self.gf.path}:{name}:Function"
                if name == "_":
                    caller = self.p._blank_declarations.get((self.gf.path, child.start_byte), caller)
                elif name == "init" or self.graph.get_node(caller) is None:
                    caller = self._node_at(child) or caller
                self._bind_type_params(child)
                self._walk_def(child, caller)
            elif child.type == "method_declaration":
                recv = child.child_by_field_name("receiver")
                pd = next((c for c in recv.named_children if c.type == "parameter_declaration"), None) if recv else None
                ref = self.p._type_ref(pd.child_by_field_name("type"), self.src, self.gf) if pd is not None else None
                name = text(child.child_by_field_name("name"), self.src)
                if ref is None:
                    continue
                rname = pd.child_by_field_name("name")
                given = self._bind_type_params(child, self.p.bounds(ref))
                receiver = (text(rname, self.src), replace(ref, args=given)) if rname is not None else None
                caller = self.p._blank_declarations.get(
                    (self.gf.path, child.start_byte), f"{self.gf.path}:{ref.name}.{name}:{NodeKind.METHOD}"
                )
                self._walk_def(child, caller, receiver)
            elif child.type in ("var_declaration", "const_declaration"):
                self._walk([child], self.file_id)
            elif child.type == "type_declaration":
                for spec in child.named_children:
                    if spec.type in ("type_spec", "type_alias"):
                        self.scopes = _Scopes()
                        self._walk_type(spec)
        for user, target in sorted(self.positional_literals.keys() - self.used.keys()):
            positions = self.positional_literals[user, target]
            for body, _count in (positions[at] for at in sorted(positions)):
                self._type_edge(user, target, "body", body)
        for key, (links, places) in self.used.items():
            first, *more = in_order(places)
            for link in links:
                link.metadata["call_at"] = first
                if more:
                    link.metadata["places"] = [first, *more]
                if key in self.builds:
                    link.metadata[BUILT] = [line for line, _ in sorted(self.builds[key])]
                if len(links) == 1 and link.confidence == 1.0 and (literals := self.positional_literals.get(key)):
                    link.metadata[GO_POSITIONAL_LITERALS] = [[*at, literals[at][1]] for at in sorted(literals)]
        self.handover.link_factory_calls()
        self.uses.give()

    def _node_at(self, decl) -> str | None:
        line = decl.start_point[0] + 1
        for n in self.graph.iter_nodes():
            if n.file_path == self.gf.path and n.start_line == line and n.kind == NodeKind.FUNCTION:
                return n.id
        return None

    def _walk_type(self, spec, user: str | None = None) -> None:
        """The types a declaration is made of, resolved in its lexical scope."""
        if user is None:
            name = text(spec.child_by_field_name("name"), self.src)
            kinds = (NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS)
            user = self.p._blank_declarations.get((self.gf.path, spec.start_byte)) if name == "_" else next(
                (i for k in kinds if self.graph.get_node(i := f"{self.gf.path}:{name}:{k}") is not None), None
            )
        if user is not None:
            parameters = self.p.type_params
            self.scopes.open()
            try:
                self._bind_type_params(spec)
                self._use_types([spec.child_by_field_name("type_parameters"), spec.child_by_field_name("type")], user, "type")
            finally:
                self.scopes.close()
                self.p.type_params = parameters

    def _bind_type_params(self, decl, bounds: tuple[GoType | None, ...] = ()) -> tuple[TypeRef, ...]:
        """A type parameter is known by its constraint, as an alias is by what it stands for: constraints can name each
        other (`[V Vec[V, E], E any]`). A method's type parameters take the ``bounds`` of its receiver's type."""
        params = [(text(name, self.src), constraint) for name, constraint in type_param_nodes(decl, self.src)]
        params = [(f"_#{i}" if name == "_" else name, constraint) for i, (name, constraint) in enumerate(params)]
        refs = tuple(TypeRef(TYPE_PARAMETER, name) for name, _constraint in params)
        self.p.type_params = {}
        for ref in refs:
            self.scopes.declare(ref.name, ref, is_type=True)
        for i, (name, constraint) in enumerate(params):
            t = self.type_of(constraint) if constraint is not None else substitute(bounds[i], refs) if i < len(bounds) else None
            self.p.type_params[name] = TypeInfo("", NodeKind.TYPE_ALIAS, underlying=t)
        return refs

    def _walk_def(self, decl, caller: str, receiver: tuple[str, TypeRef] | None = None) -> None:
        type_params, result, body = (decl.child_by_field_name(f) for f in ("type_parameters", "result", "body"))
        own = own_type_parameters(decl, self.src) if decl.type == "method_declaration" else [type_params]
        self._use_types([*own, decl.child_by_field_name("parameters")], caller, "param")
        self._use_types([result], caller, "return")
        written = self.type_of(decl)
        self._bind_params(decl)
        if receiver is not None:
            self.scopes.declare(*receiver)
        if body is not None:
            self.handover.enter(written, decl)
            self._walk(body.named_children, caller)
            self.handover.leave()

    def _use_types(self, nodes, user: str, context: str) -> None:
        """USES_TYPE for every type named in type expressions."""
        stack = [n for n in nodes if n is not None]
        while stack:
            n = stack.pop()
            if n.type in ("type_identifier", "qualified_type"):
                self._use_type(n, user, context)
            else:
                self.handover.visit(n, user)
                if n.type == "array_type":  # its length can name a constant
                    self._walk([part(n, "length")], user)
                stack.extend(c for c in n.named_children if n.type != "array_type" or c != n.child_by_field_name("length"))

    def _use_type(self, n, user: str, context: str = "body") -> None:
        """USES_TYPE to the type of the module a name means here, if it means one."""
        self.of_a_library.visit(n)
        if n.type in ("qualified_type", "selector_expression"):
            alias = n.child_by_field_name("package" if n.type == "qualified_type" else "operand")
            name = n.child_by_field_name("name" if n.type == "qualified_type" else "field")
            if alias is None or name is None or alias.type not in ("package_identifier", "identifier") or self.scopes.get(text(alias, self.src)):
                return
            target = self.p.type_node(self.gf.imports.get(text(alias, self.src), ""), text(name, self.src))
        else:
            name = text(n, self.src)
            local = self.scopes.get(name)
            target = local.type_id if local is not None else self.p.type_node(self.gf.home(name), name)
        if target is not None:
            self._type_edge(user, target, context, n)

    def _use_function(self, n, user: str) -> None:
        """REFERENCES to a function or method that is named without being called: it may be called wherever the value
        goes."""
        tier, conf = "import_resolved", 1.0
        ipath, name = self._named(n)
        if ipath:
            target = self.p._packages[ipath].function(name)
        elif n.type in _NAMES or self._qualified(n)[0]:
            return
        else:
            operand, fld = (n.child_by_field_name(f) for f in _SELECTED[n.type])
            made = self.conversion(operand)  # `T.Method`
            recv = made[0] if made is not None else self.infer(operand)
            return self._method_links(user, recv, fld, n, EdgeType.REFERENCES)
        if target is not None:
            self.reference(user, target, "same_file" if ipath == self.pkg.import_path else tier, conf, n)
        if ipath and name not in self.p._packages[ipath].funcs:
            self._use_variable(n, user)

    def _use_variable(self, n, user: str) -> None:
        """REFERENCES to the function a package variable has its type from."""
        ipath, name = self._named(n)
        target = self.p.held(ipath, name)
        if target is not None:
            pkg = self.p._packages[ipath]
            conditions = tuple(condition for _node, condition in pkg.declared[name])
            sure, possible = meant(self.gf.condition, conditions, self.gf.release)
            here = pkg.held[name][2]
            if here in (conditions[i] for i in possible):
                certain = sure is not None and conditions[sure] == here
                self.reference(user, target, "import_resolved", 1.0 if certain else 0.5, n, via_variable=name)

    def _named(self, n) -> tuple[str, str]:
        """The package of the module, and the name, of the function or package variable that `name` or `pkg.name`
        means; no package when it means something else."""
        if n.type in _SELECTED:
            ipath, name = self._qualified(n)
        else:
            name = text(n, self.src)
            ipath = self.gf.home(name) if self.scopes.get(name) is None else ""
        pkg = self.p._packages.get(ipath)
        return ipath if pkg is not None and (pkg.function(name) is not None or name in pkg.held) else "", name

    def reference(self, user: str, target: str, tier: str, conf: float, n, **extra) -> None:
        if target != user:
            self._edge(user, target, tier, conf, n, last_name(n), kind=EdgeType.REFERENCES, **extra)

    def method_reference(self, user: str, method: str, conf: float, n, named=None, *, kind: EdgeType, **extra: str | bool) -> None:
        """To a method as `meant` tells it, which stands at ``named``, if the text says its name."""
        if method != user:
            self._link(user, method, "receiver_method", conf, n, named, kind=kind, **extra)

    def _type_edge(self, user: str, target: str, context: str, n) -> None:
        """One link for a user and a type, which `run` gives every place at the end: types are named so often that a link for each
        one would be work for all that reads the links before they are joined."""
        if target == user:
            return
        line, column = self.place(last_name(n))
        if (user, target) not in self.used:
            links = [
                Edge(source_id=user, target_id=to, type=EdgeType.USES_TYPE, confidence=confidence,
                     metadata={"context": context, "language": "go", "source_line": line, **twin})
                for to, confidence, twin in self._builds(target, 1.0)
            ]
            for link in links:
                self.graph.add_edge(link)
            self.used[user, target] = links, set()
        self.used[user, target][1].add((line, column))

    def built(self, t: GoType | None, n, user: str) -> None:
        """``n`` builds a value of the type ``t``, or a pointer to one."""
        target = self.p.type_node(t.pkg, t.name) if isinstance(t, TypeRef) else None
        if target is not None:
            self.builds.setdefault((user, target), set()).add((n.start_point[0] + 1, n.start_point[1]))

    def positional_struct(self, written: GoType | None, body, user: str) -> None:
        """The declaration that supplies this literal's field order, through aliases and defined types."""
        chain: list[TypeRef] = []
        shape = self.p._underlying(written, self.gf, through=chain)
        if not isinstance(shape, StructOf) or not chain:
            return
        target = None
        for named in chain:
            if (target := self.p.type_node(named.pkg, named.name)) is None:
                return
            choices = self._builds(target, 1.0)
            if len(choices) != 1 or choices[0][1] != 1.0:
                return
        if target is not None and target != user:
            line, column = self.place(body)
            self.positional_literals.setdefault((user, target), {})[line, column] = body, len(shape.fields)

    def _bind_params(self, decl) -> None:
        """Declare the parameters and named results of a function. They begin with its body (Go spec, "Declarations and
        scope"), so in `f(cart *Order, b cart)` the last word is the type."""
        found: list[tuple[str, GoType | None]] = []
        for params in (decl.child_by_field_name("parameters"), decl.child_by_field_name("result")):
            for pd in params.named_children if params is not None and params.type == "parameter_list" else ():
                if pd.type in ("parameter_declaration", "variadic_parameter_declaration"):
                    t = self.type_of(pd.child_by_field_name("type"))
                    t = ListOf(t) if pd.type == "variadic_parameter_declaration" else t
                    found += ((text(n, self.src), t) for n in pd.children_by_field_name("name"))
        for name, t in found:
            self.scopes.declare(name, t)

    def type_of(self, tnode) -> GoType | None:
        """The type a type expression denotes here, where a function's own types hide the package's."""

        def local(name: str) -> tuple[GoType | None] | None:
            found = self.scopes.get(name)
            return (found.type,) if found is not None else None

        return read_type(tnode, self.src, self.gf, local)

    def _walk(self, nodes, caller: str) -> None:
        """Every call under ``nodes``, in source order. The stack holds nodes and steps: a step runs when the walk
        reaches it (a block ends, a name is declared after its value was read) and may add nodes to walk."""
        stack: list[SyntaxNode | Callable[[], list | None]] = list(reversed(nodes))
        while stack:
            item = stack.pop()
            if callable(item):
                more = item()
            else:
                more = self._visit(item, caller) if item.type in self._MEANT else item.named_children
            if more:
                stack.extend(reversed(more))

    def _visit(self, n, caller: str) -> list:
        """What to walk for ``n``: its children, with the steps that open and close its block and declare its names."""
        t = n.type
        self.handover.visit(n, caller)
        self.uses.visit(n, caller)
        if t in ("call_expression", "type_conversion_expression"):
            self._call(n, caller)
            fn = n.child_by_field_name("function")
            rest = [c for c in n.named_children if c != fn]
            while fn is not None and fn.type in ("parenthesized_expression", "index_expression"):  # `(f)(x)`, `f[T](x)`
                self.handover.visit(fn, caller)
                rest = [*fn.named_children[1:], *rest]
                fn = fn.named_children[0]
            if fn is not None and fn.type in ("identifier", "selector_expression"):
                self._use_type(fn, caller)
                self._use_variable(fn, caller)
                self.uses.visit(fn, caller)
                return [*fn.named_children[:1], *rest]
            return [*([fn] if fn is not None else []), *rest]
        elif t in ("type_identifier", "qualified_type"):
            self._use_type(n, caller)
            if n.parent is not None and n.parent.type == "argument_list":
                self._use_function(n, caller)
            return []
        elif t in ("identifier", "selector_expression"):
            if t == "identifier" and (local := self.scopes.get(text(n, self.src))) is not None and local.type_id is None:
                return []  # a variable of the function, or a type parameter
            self._use_type(n, caller)
            self._use_function(n, caller)
        elif t in ("parameter_declaration", "variadic_parameter_declaration"):  # of a function type: its names mean nothing
            return [n.child_by_field_name("type")]
        elif t == "keyed_element":  # `Name: value`: a field's name
            key = n.child_by_field_name("key")
            if key is not None and [c.type for c in key.named_children] == ["identifier"]:
                return [c for c in n.named_children if c != key]
        elif t in ("type_spec", "type_alias"):
            if (blank := self.p._blank_declarations.get((self.gf.path, n.start_byte))) is not None:
                self._walk_type(n, blank)
                return []
            self._local_type(n)
            return [n.child_by_field_name("type")]
        elif t in _BLOCKS:
            self.scopes.open()
            return [*(self._type_switch(n, caller) if t == "type_switch_statement" else n.named_children), self.scopes.close]
        elif t == "func_literal":  # its calls count for the caller
            result = n.child_by_field_name("result")
            self._use_types([n.child_by_field_name("parameters"), result], caller, "body")
            self.handover.enter(self.type_of(n), n)
            self.scopes.open()
            self._bind_params(n)
            body = n.child_by_field_name("body")
            return [*(body.named_children if body is not None else ()), self.handover.leave, self.scopes.close]
        elif t in self._BINDERS:
            declares = t in ("short_var_declaration", "var_spec", "const_spec") or any(c.type == ":=" for c in n.children)
            names = [n.child_by_field_name("left"), *n.children_by_field_name("name")] if declares else []
            return [*(c for c in n.named_children if c not in names), partial(self._BINDERS[t], self, n)]
        return n.named_children

    def _local_type(self, spec) -> None:
        """A type declared in a function; an alias is what it stands for."""
        node, name = spec.child_by_field_name("name"), text(spec.child_by_field_name("name"), self.src)
        type_id, _type = self.p.local_types.get((self.gf.path, node.start_byte), (None, None))
        ref = TypeRef(self.pkg.import_path, _local_key(name, type_id or ""))
        info = self.pkg.types.get(ref.name)
        if info is not None:  # its own name is known inside it: `type node struct{ next *node }`
            self.scopes.declare(name, ref, is_type=True, type_id=type_id)
        t = self.type_of(spec.child_by_field_name("type"))  # read again: only here are the function's other types known
        if info is None:
            self.scopes.declare(name, t, is_type=True, type_id=type_id)
        elif isinstance(t, InterfaceOf):
            info.embedded = t.embedded
            for method, method_type, _signature in t.methods:
                self.pkg.func_types[f"{ref.name}.{method}"] = method_type
        elif info.kind == NodeKind.CLASS:
            info.underlying, info.embedded = t, t.embedded if isinstance(t, StructOf) else ()

    def _type_switch(self, n, caller: str) -> list:
        """The parts of a type switch. Its alias is declared once per case: with the case's type, or with the
        operand's when the case lists several types or is the default."""
        alias = n.child_by_field_name("alias")
        name = text(alias.named_children[0], self.src) if alias is not None and alias.named_children else "_"
        operand: list[GoType | None] = [None]

        def read_operand() -> None:
            operand[0] = self.infer(n.child_by_field_name("value"))

        def case(c) -> list:
            types = [x for x in c.children_by_field_name("type") if x.is_named]
            for x in types:
                self.handover.asserted(self.type_of(x), operand[0], caller, x)
            self.scopes.open()
            self.scopes.declare(name, self.type_of(types[0]) if len(types) == 1 else operand[0])
            return [*c.named_children, self.scopes.close]

        cases = [c for c in n.named_children if c.type in ("type_case", "default_case")]
        return [*(c for c in n.named_children if c not in cases and c != alias), read_operand, *(partial(case, c) for c in cases)]

    def _names(self, left) -> list[str]:
        return [text(c, self.src) for c in left.named_children if c.type == "identifier"] if left is not None else []

    def _value_types(self, names: list[str], values) -> list[GoType | None]:
        """The type of each name's value. One value for several names is a call with several results, or a comma-ok
        form, whose second value has no methods."""
        exprs = values.named_children if values is not None else []
        if len(exprs) == len(names):
            types = [self.infer(expr) for expr in exprs]
        else:
            types = list(self.infer_all(exprs[0])) if len(exprs) == 1 else []
        return (types + [None] * len(names))[: len(names)]

    def _bind_short(self, n) -> None:
        names = self._names(n.child_by_field_name("left"))
        right = n.child_by_field_name("right")
        exprs = right.named_children if right is not None else []
        types = self._value_types(names, right)
        origins = [
            self.handover.freeze_factory_value(expr) if self.p.is_interface(t) else None
            for expr, t in zip(exprs, types, strict=False)
        ]
        for i, (name, t) in enumerate(zip(names, types, strict=False)):
            here = self.scopes.in_block(name)
            if here is None:
                origin = origins[i] if i < len(origins) else None
                self.scopes.declare(name, t, factory_value=origin, factory_frame=self.handover.frame if origin else None)
            else:  # := assigns to a name its own block already declares
                here.changed = True
                here.give(t)

    def _bind_assigned(self, n) -> None:
        """What `x = value` says of a local variable whose type is not known."""
        left = n.child_by_field_name("left")
        if text(n.child_by_field_name("operator"), self.src) != "=" or any(c.type != "identifier" for c in left.named_children):
            return
        names = self._names(left)
        known = [self.scopes.get(name) for name in names]
        if any(local is not None and local.type is None for local in known):
            for local, t in zip(known, self._value_types(names, n.child_by_field_name("right")), strict=False):
                if local is not None:
                    local.give(t)

    def _bind_var(self, n) -> None:
        group = n.parent
        while group is not None and group.type in ("var_spec_list", "var_declaration", "const_declaration"):
            group = group.parent
        if group is not None and group.type == "source_file":
            return  # a name of the package, not of this place
        names = [text(c, self.src) for c in n.children_by_field_name("name")]
        n = repeated(n) if n.type == "const_spec" else n
        tnode = n.child_by_field_name("type")
        if tnode is not None:
            types = [self.type_of(tnode)] * len(names)
        else:
            types = self._value_types(names, n.child_by_field_name("value"))
        for name, t in zip(names, types, strict=False):
            self.scopes.declare(name, t)

    def _bind_range(self, n) -> None:
        if any(c.type == ":=" for c in n.children):
            ranged = self.ranged(n)
            names = self._names(n.child_by_field_name("left"))
            for i, (name, t) in enumerate(zip(names, (*ranged, None, None), strict=False)):
                fields = self.handover.range_factories(n, t) if i == 1 and name != "_" else None
                self.scopes.declare(name, t, factory_fields=fields, factory_frame=self.handover.frame if fields else None)

    def ranged(self, n) -> tuple[GoType | None, ...]:
        """The types of what a range clause gives each time around."""
        over = self.p.underlying(self.infer(n.child_by_field_name("right")))
        if isinstance(over, FuncOf) and over.params and isinstance(over.params[0], FuncOf):  # an iterator: what it yields
            return over.params[0].params
        return (over.key, over.elem) if isinstance(over, ListOf) else ()

    def _bind_received(self, n) -> None:
        if any(c.type == ":=" for c in n.children):
            names = self._names(n.child_by_field_name("left"))
            for name, t in zip(names, (self.infer(n.child_by_field_name("right")), None), strict=False):
                self.scopes.declare(name, t)

    _BINDERS: ClassVar[dict[str, Callable]] = {
        "short_var_declaration": _bind_short, "var_spec": _bind_var, "const_spec": _bind_var, "assignment_statement": _bind_assigned,
        "range_clause": _bind_range, "receive_statement": _bind_received,
    }
    #: The nodes that ``_visit`` does something with; it only walks on through the others.
    _MEANT: ClassVar[Set[str]] = frozenset({
        *Handover.PLACES, *_BLOCKS, *_BINDERS, *_SELECTED, "call_expression", "type_conversion_expression", "type_identifier", "identifier",
        "parameter_declaration", "variadic_parameter_declaration", "keyed_element", "type_spec", "type_alias", "func_literal",
    })

    def conversion(self, fn) -> tuple[GoType | None] | None:
        """The type a call converts to, when what is called names a type: `T(x)`, `(*pkg.T)(x)`."""
        written = None
        while True:
            if fn.type in ("parenthesized_expression", "pointer_type") or (fn.type == "unary_expression" and fn.children[0].type == "*"):
                fn = fn.named_children[0]
            elif fn.type in ("index_expression", "type_instantiation_expression"):  # `Box[T]`, `Pair[K, V]`
                fn, *args = [c for c in fn.named_children if c.type != "comment"]
                written = args if written is None else written
            else:
                break
        if written is not None:
            made = self.conversion(fn)
            args = tuple(self.type_argument(w) for w in written) if made is not None else ()
            return (replace(made[0], args=args),) if made is not None and isinstance(made[0], TypeRef) else None
        if fn.type in _NAMES:
            name = text(fn, self.src)
            local = self.scopes.get(name)
            if local is not None:
                return (local.type,) if local.is_type else None
            ref = TypeRef(self.gf.home(name), name)
        else:
            ref = TypeRef(*self._qualified(fn))
        return (ref,) if self.p.is_type(ref) and self._is_type(ref.pkg, ref.name) is not False else None

    def _is_type(self, ipath: str, name: str) -> bool | None:
        """Whether the name of a package is a type, in the builds that count for this file; None: in one of them, and a
        function or a variable in another."""
        pkg = self.p.package(ipath, name)
        declared = pkg.declared.get(name, ()) if pkg is not None else ()
        types = [bool(node) and not node.endswith(f":{NodeKind.FUNCTION}") for node, _condition in declared]
        if len(set(types)) > 1:
            types = [types[i] for i in compiled_with(self.gf.condition, tuple(c for _node, c in declared), self.gf.release)]
        return None if len(set(types)) > 1 else all(types)

    def type_argument(self, n) -> GoType | None:
        """The type that `T` means in `f[T]`, which the grammar may read as a value."""
        made = self.conversion(n)
        if made is None and n.type == "identifier" and text(n, self.src) == ERROR.name and ERROR.name not in self.pkg.hides:
            return ERROR if self.scopes.get(ERROR.name) is None else None
        return made[0] if made is not None else self.type_of(n)

    def is_builtin(self, fn) -> bool:
        """Whether an identifier that is called means the builtin function of its name."""
        name = text(fn, self.src)
        return name in GO_BUILTINS and name not in self.pkg.funcs and self.scopes.get(name) is None

    def _qualified(self, expr) -> tuple[str, str]:
        """The import path and the name of ``pkg.Name``; empty when the expression is something else. Known as long as no name is
        declared, as in ``_once``."""
        fields = _SELECTED.get(expr.type)
        if fields is None:
            return "", ""
        place = expr.start_byte, expr.end_byte
        at, known = self._of_package.get(place, (None, ("", "")))
        if at is not self.scopes.at:
            operand, fld = expr.child_by_field_name(fields[0]), expr.child_by_field_name(fields[1])
            known = "", ""
            if operand is not None and fld is not None and operand.type in _NAMES:
                alias = text(operand, self.src)
                if alias in self.gf.imports and self.scopes.get(alias) is None:
                    known = self.gf.imports[alias], text(fld, self.src)
            self._of_package[place] = self.scopes.at, known
        return known

    def declared(self, ipath: str, name: str) -> GoType | None:
        """The type of a package's function or variable."""
        pkg = self.p.package(ipath, name)
        if pkg is None:
            return None
        own = self.gf.func_types.get(name) if pkg is self.pkg else None
        given = self.p.type_given(pkg, name, self.gf) if own is None and ipath in self.p._packages else None
        return given[0] if given is not None else own or pkg.func_types.get(name) or self.p.var_type(ipath, name)

    def out_of_a_list(self, call) -> GoType | None:
        """The function that `all[i](x)` or `x.y.all[r.at](x)` calls: the grammar reads the index as a type argument, and the first as a conversion."""
        return self.p.underlying(_first(settled(self._out_of_a_list(call))))

    def _out_of_a_list(self, call) -> _Asking:
        if call.type == "type_conversion_expression":
            written = instantiated(call)
            called = _first((yield self._values(written))) if written is not None and written.type == "generic_type" else None
        else:
            listed = self.p.underlying(_first((yield self._values(call.child_by_field_name("function")))))
            called = listed.elem if isinstance(listed, ListOf) and call.child_by_field_name("type_arguments") is not None else None
        return (called,) if isinstance(self.p.underlying(called), FuncOf) else ()

    def called_as_conversion(self, n) -> SyntaxNode | None:
        """What `f[T](x)` or `x.m[T](y)` calls: the grammar reads one type and one value as a conversion to a generic type,
        which it is only where the name is one of a type."""
        written = instantiated(n)
        base = written.child_by_field_name("type") if written is not None and written.type == "generic_type" else None
        if base is None:
            return None
        if base.type == "qualified_type":
            ipath, called = self._qualified(base)
            if not ipath:
                return base
        else:
            called = text(base, self.src)
            ipath = self.gf.home(called) if self.scopes.get(called) is None else ""
        pkg = self.p.package(ipath, called)
        return base if pkg is not None and pkg.function(called) is not None and self._is_type(ipath, called) is not True else None

    def _unify(self, param: GoType | None, arg: GoType | None, bound: list[GoType | None]) -> None:
        """Learn type arguments from a parameter's type and the type of the value given for it."""
        if param is None or arg is None:
            return
        if isinstance(param, ParamOf):
            if param.index < len(bound) and bound[param.index] is None:
                bound[param.index] = arg
        elif isinstance(param, TypeRef):
            arg = self.p.unaliased(arg)
            if param == arg and isinstance(arg, TypeRef):
                for x, y in zip(param.args, arg.args, strict=False):
                    self._unify(x, y, bound)
            elif param.args and (shape := self.p.underlying(param)) != param:
                self._unify(shape, arg, bound)
        else:
            arg = self.p.underlying(arg)
            if isinstance(param, ListOf) and isinstance(arg, ListOf):
                self._unify(param.elem, arg.elem, bound)
                self._unify(param.key, arg.key, bound)
            elif isinstance(param, FuncOf) and isinstance(arg, FuncOf):
                for x, y in zip((*param.params, *param.results), (*arg.params, *arg.results), strict=False):
                    self._unify(x, y, bound)

    def _results(self, called: GoType | None, args: list, written: list) -> _Asking:
        """What a call gives, its type arguments as written or else read from the arguments."""
        called = self.p.underlying(called)
        if not isinstance(called, FuncOf):
            return ()
        if not called.type_params:
            return called.results
        bound: list[GoType | None] = [self.type_of(w) for w in written][: len(called.type_params)]
        bound += [None] * (len(called.type_params) - len(bound))
        params = list(called.params)
        if len(args) == 1 and len(params) > 1:
            given = yield self._values(args[0])
        else:
            each = []
            for a in args:
                each.append(_first((yield self._values(a))))
            given = tuple(each)
        if called.variadic and params and isinstance(params[-1], ListOf) and not (args and args[-1].type == "variadic_argument"):
            params[-1:] = [params[-1].elem] * max(0, len(given) - len(params) + 1)
        for param, arg in zip(params, given, strict=False):
            self._unify(param, arg, bound)
        for made_of, arg in zip(called.type_params, list(bound), strict=True):
            self._unify(made_of, arg, bound)
        return tuple(substitute(t, bound) for t in called.results)

    def infer_all(self, expr) -> _Gives:
        """The types of all values an expression gives: a call may give several."""
        return settled(self._values(expr))

    def infer(self, expr) -> GoType | None:
        """The type of an expression's first value; None when it could not be read or has no methods."""
        return _first(settled(self._values(expr)))

    def _once(self, expr, read: Callable[..., _Asking]) -> _Asking:
        """What an expression gives is asked again for each that stands behind it, `a.B().c.D()`: known as long as no name is declared."""
        place = expr.start_byte, expr.end_byte
        at, known = self._known.get(place, (None, ()))
        if at is not self.scopes.at:
            at, known = self.scopes.at, (yield read(expr))
            self._known[place] = at, known
        return known

    def _values(self, expr) -> _Asking:
        """The types of what an expression gives: several for a call, else one, None where it could not be read."""
        if expr is None:
            return (None,)
        t = expr.type
        if t == "call_expression":
            return (yield self._once(expr, self._called))
        if t == "type_conversion_expression" and (of_list := (yield self._out_of_a_list(expr))):
            return (yield self._results(_first(of_list), [expr.child_by_field_name("operand")], []))
        if expr.type == "type_conversion_expression" and (called := self.called_as_conversion(expr)) and (written := instantiated(expr)):
            types = part(written, "type_arguments").named_children
            return (yield self._results(_first((yield self._values(called))), [expr.child_by_field_name("operand")], types))
        if t == "variadic_argument":
            return (yield self._values(next(iter(expr.named_children), None)))[:1]
        if t in ("composite_literal", "type_assertion_expression", "type_conversion_expression"):
            return (self.type_of(expr.child_by_field_name("type")),)
        if t == "func_literal":
            return (self.type_of(expr),)
        if t in ("parenthesized_expression", "parenthesized_type", "pointer_type"):
            return (yield self._values(next(iter(expr.named_children), None)))[:1]
        if t == "unary_expression":
            value = _first((yield self._values(expr.child_by_field_name("operand"))))
            carrier = self.p.underlying(value) if expr.children[0].type == "<-" else None
            return (carrier.elem if isinstance(carrier, ListOf) else value,)
        if t == "binary_expression" and expr.child_by_field_name("operator").type not in _TRUTH:
            left = yield self._values(expr.child_by_field_name("left"))
            return left[:1] if _first(left) is not None else (yield self._values(expr.child_by_field_name("right")))[:1]
        if t in _NAMES:
            name = text(expr, self.src)
            local = self.scopes.get(name)
            if local is not None:
                return (local.type if not local.is_type else None,)
            return (self.declared(self.gf.home(name), name),)
        if t in _SELECTED or t == "index_expression":
            return (yield self._once(expr, self._part_of))
        if t == "slice_expression":
            return (yield self._values(expr.child_by_field_name("operand")))[:1]
        # `x.all[i]` where the grammar expects a type, and `x.all[r.at][r.key]`, which it takes for one
        if t == "generic_type" or (t == "type_instantiation_expression" and part(expr, "type").type == "generic_type"):
            of = self.p.underlying(_first((yield self._values(expr.child_by_field_name("type")))))
            return (of.elem if isinstance(of, ListOf) else None,)
        return (None,)

    def _part_of(self, expr) -> _Asking:
        """The type of `x.name` or `x[i]`."""
        if expr.type in _SELECTED:
            ipath, name = self._qualified(expr)
            if ipath:
                return (self.declared(ipath, name),)
            operand, fld = (expr.child_by_field_name(f) for f in _SELECTED[expr.type])
            fld = text(fld, self.src)
            owner = _first((yield self._values(operand)))
            if owner is None and (made := self.conversion(operand)) is not None:  # `T.Method`, which takes the receiver first
                method = self.p.member_type(made[0], fld, self.gf)
                return (replace(method, params=(made[0], *method.params)) if isinstance(method, FuncOf) else None,)
            return (self.p.member_type(owner, fld, self.gf),)
        operand = self.p.underlying(_first((yield self._values(expr.child_by_field_name("operand")))))
        if isinstance(operand, FuncOf) and operand.type_params:  # `f[T]`, a generic function given its first type
            first = self.type_argument(expr.child_by_field_name("index"))
            rest = operand.type_params[1:]
            made = substitute(operand, [first, *(ParamOf(i + 1) for i in range(len(rest)))])
            return (replace(made, type_params=(None, *rest) if rest else ()) if isinstance(made, FuncOf) else None,)
        return (operand.elem if isinstance(operand, ListOf) else None,)

    def _called(self, expr) -> _Asking:
        """What a call gives."""
        fn, args = expr.child_by_field_name("function"), expr.child_by_field_name("arguments")
        if fn is None:
            return ()
        values = [a for a in args.named_children if a.type != "comment"] if args is not None else []
        converted = self.conversion(fn)
        if converted is not None:
            made = converted[0]
            if not isinstance(made, TypeRef) or self._is_type(made.pkg, made.name) is not None:
                return converted
            called = yield self._results(_first((yield self._values(fn))), values, [])  # a function in another build
            return (agreed(made, called[0]) if called else made,)
        name = text(fn, self.src)
        if fn.type == "identifier" and self.is_builtin(fn):
            first = args.named_children[0] if args is not None and args.named_children else None
            if first is None or name not in ("new", "make", "append", "min", "max"):
                return ()
            value = _first((yield self._values(first))) if name != "make" else None
            return (value if value is not None or name not in ("new", "make") else self.type_of(first),)
        if of_list := (yield self._out_of_a_list(expr)):
            return (yield self._results(_first(of_list), values, []))
        written = expr.child_by_field_name("type_arguments")
        return (yield self._results(_first((yield self._values(fn))), values, written.named_children if written is not None else []))

    def _call(self, n, caller: str) -> None:
        fn = self.called_as_conversion(n) if n.type == "type_conversion_expression" else n.child_by_field_name("function")
        while fn is not None and fn.type in ("parenthesized_expression", "index_expression", "generic_type"):
            fn = fn.child_by_field_name("operand") or fn.child_by_field_name("type") or (fn.named_children[0] if fn.named_children else None)
        if fn is None:
            return
        if fn.type in _NAMES:
            name = text(fn, self.src)
            pkg = self.p._packages.get(self.gf.home(name))
            target = pkg.function(name) if pkg is not None else None
            if self.scopes.get(name) is not None or (target is None and (name in GO_BUILTINS or name in GO_BASIC_TYPES)):
                self.stats["skipped"] += 1
                return
            if pkg is not None and target is not None:
                return self._function_edge(caller, pkg, target, n, fn)
            self.stats["unresolved"] += 1
            return
        if fn.type in _SELECTED:
            operand, fld = (fn.child_by_field_name(f) for f in _SELECTED[fn.type])
            if operand is None or fld is None:
                return
            name = text(fld, self.src)
            if operand.type in _NAMES and self.scopes.get(text(operand, self.src)) is None:
                ipath = self.gf.imports.get(text(operand, self.src))
                if ipath is not None:
                    pkg = self.p._packages.get(ipath)
                    if pkg is None:
                        self.stats["external"] += 1
                        return
                    if (target := pkg.function(name)) is not None:
                        return self._edge(caller, target, "import_resolved", 1.0, n, fld)
                    self.stats["unresolved"] += 1
                    return
            recv, through = self.infer(operand), {}
            if recv is None and (made := self.conversion(operand)) is not None:  # `T.Method(x)`, which takes the receiver first
                recv, through = made[0], {"through_type": True}
            local = self.scopes.get(text(operand, self.src)) if operand.type in _NAMES else None
            if recv is None and local is not None and local.given:
                for may_be in local.given:
                    self._method_links(caller, may_be, fld, n, EdgeType.CALLS, possible=True)
                return
            if recv is None:
                self.stats["unresolved"] += 1
                return
            if self.p.is_interface(recv):
                self.handover.factory_call(operand, caller, fld, n)
            return self._method_links(caller, recv, fld, n, EdgeType.CALLS, **through)
        self.stats["unresolved"] += 1

    def _function_edge(self, caller: str, pkg: GoPackage, target: str, n, named) -> None:
        if pkg is self.pkg:
            scope = "file" if target.startswith(self.gf.path + ":") else "package"
            return self._edge(caller, target, "same_file", 1.0, n, named, scope=scope)
        return self._edge(caller, target, "import_resolved", 1.0, n, named)

    def _method_links(self, user: str, recv: GoType | None, named, n, kind: EdgeType, *, possible: bool = False, **extra: bool) -> None:
        """Links to the method whose name stands at ``named`` behind a value of the type ``recv``, one of the module or of an interface from outside: a certain one if
        it is the same in every build that is likely, and possible ones to the others. ``possible``: ``recv`` is only what the
        value may be."""
        for method, certain, twin in self.meant(recv, text(named, self.src), outside=kind == EdgeType.CALLS or self.p.is_interface(recv)):
            conf = 0.8 if certain and not possible else 0.5
            if kind == EdgeType.CALLS:
                self._link(user, method, "receiver_method", conf, n, named, kind=kind, **twin, **extra)
            else:
                self.method_reference(user, method, conf, n, named, kind=kind, **twin)

    def meant(
        self, recv: GoType | None, name: str, *, outside: bool = False, of_package: str = ""
    ) -> list[tuple[str, bool, dict[str, bool]]]:
        """The methods that ``recv.name`` may be in the builds of this file, each with whether it is certain; those of an
        interface from ``outside`` the module only if asked for. ``of_package``: see ``GoPlugin.select``."""
        likely: dict[str, bool] = {}
        missing = False
        for found in self.p.select(recv, name, self.gf, of_package=of_package):
            node = found.node
            if node is None and outside and not found.is_field and (found.found or self.p.may_bring(found.of, name)):
                node = self.p.outside_method(found.of, name, self.gf)
            if node is not None:
                likely[node] = likely.get(node, False) or found.likely
            elif found.likely:
                missing = True
        alone = sum(likely.values()) == 1 and not missing
        twin = {"build_twin": True} if len(likely) > 1 or missing else {}
        return [(node, alone and one, dict(twin)) for node, one in likely.items()]

    def _edge(self, caller: str, target: str, tier: str, conf: float, n, named, *, kind: EdgeType = EdgeType.CALLS,
              **extra: str | bool) -> None:
        for to, confidence, twin in self._builds(target, conf):
            self._link(caller, to, tier, confidence, n, named, kind=kind, **twin, **extra)

    def _link(self, caller: str, target: str, tier: str, conf: float, n, named, *, kind: EdgeType = EdgeType.CALLS,
              **extra: str | bool) -> None:
        """A link for the call or the use ``n``. ``named``: the node of the name that says what is meant; None where none stands there."""
        line, place = n.start_point[0] + 1, {"call_at": self.place(named)} if named is not None else {}
        self.stats[tier if kind == EdgeType.CALLS else "used as a value"] += 1
        self.graph.add_edge(Edge(source_id=caller, target_id=target, type=kind, confidence=conf,
                                 metadata={"resolution_tier": tier, "call_line": line, **place, "source_line": line, "language": "go", **extra}))

    def place(self, named) -> list[int]:
        """The line on which a name begins, from 1, and the characters before it there."""
        row, column = named.start_point
        return [row + 1, len(self.src[named.start_byte - column : named.start_byte].decode("utf-8", errors="replace"))]

    def _builds(self, target: str, conf: float) -> list[tuple[str, float, dict[str, bool]]]:
        """What a name that means ``target`` links to, each with its confidence and metadata: the declaration in this file,
        or every one that a build may have with it."""
        twins = self.p.twins.get(target)
        if twins is None:
            return [(target, conf, {})]
        sure, possible = meant(self.gf.condition, twins.conditions, self.gf.release)
        found = [(twins.nodes[i], i == sure) for i in sorted(possible, key=lambda i: i != sure) if twins.nodes[i]]
        twin = {"build_twin": True} if sure is None or len(possible) > 1 else {}
        return [(node, conf if certain else min(conf, 0.5), dict(twin)) for node, certain in found]
