from enum import StrEnum


class _Stored(StrEnum):
    """Stored by class and value. Python 3.11 had stored a call of ``getattr`` at first, which no stored graph may ask for
    (:class:`code_intel.graph.GraphReader`)."""

    def __reduce_ex__(self, _protocol: object) -> tuple[type, tuple[str]]:
        return self.__class__, (self.value,)

    def __setstate__(self, _state: object) -> None:  # each value is there once in the process: what changed it would stay
        raise TypeError("a stored graph may not change what a kind or a type is")


class NodeKind(_Stored):
    """The kind of a graph node, as stored in its ``kind`` field."""

    FILE = "File"
    FOLDER = "Folder"
    FUNCTION = "Function"
    CLASS = "Class"
    METHOD = "Method"
    CONSTANT = "Constant"
    FIELD = "Field"  # of a class, a struct, an interface; `ASIDE_KINDS`
    VARIABLE = "Variable"  # of a Python module, its name not in capitals; `ASIDE_KINDS`
    INTERFACE = "Interface"
    TYPE_ALIAS = "TypeAlias"
    ENUM = "Enum"
    COMPONENT = "Component"
    HOOK = "Hook"
    EXTERNAL_MODULE = "ExternalModule"
    ENDPOINT = "Endpoint"
    WORKFLOW = "Workflow"
    ACTIVITY = "Activity"
    COMMUNITY = "Community"
    PROCESS = "Process"
    RAYSERVE_DEPLOYMENT = "RayServeDeployment"
    API_CALL = "APICall"


#: What source code defines and a person asks for by name. Every other kind is a file, a folder, made by an analysis, or one of
#: `ASIDE_KINDS`.
DEFINITION_KINDS = frozenset(
    {
        NodeKind.FUNCTION,
        NodeKind.METHOD,
        NodeKind.CLASS,
        NodeKind.CONSTANT,
        NodeKind.INTERFACE,
        NodeKind.ENUM,
        NodeKind.TYPE_ALIAS,
        NodeKind.COMPONENT,
        NodeKind.HOOK,
    }
)
#: Definitions that hold code or members, so that a line can lie in one.
SCOPE_KINDS = DEFINITION_KINDS - {NodeKind.CONSTANT}


#: The confidence of a link that only may be: an override, one of several imports or definitions of a name.
MAY_RUN = 0.6

# A reference from code that installs this function body in a binding.
INSTALLED_FUNCTION_BODY = "installed_function_body"

#: The places where JavaScript gives a function to an object member.
MEMBER_INSTALLATIONS = "member_installations"

#: A dependency at a use inside an installed member, for the definition that encloses it.
MEMBER_DEPENDENCY = "through_installed_member"

#: ``resolution_tier`` of the CALLS edge to a method of each class that has everything the code uses on a value without a type.
USED_ON_VALUE = "used_on_value"

#: In the metadata of a Python method that each of its definitions keeps for type checkers alone (``if TYPE_CHECKING:``).
TYPING_ONLY = "typing_only"

#: ``resolution_tier`` of the CALLS edge from a class to each method that building it runs.
CONSTRUCTOR_INIT = "constructor_init"

#: A class declaration invoking the nearest base class hook.
SUBCLASS_HOOK = "subclass_hook"

#: In a File node's metadata, package -> calls: packages the file gives an address that are not known as HTTP clients
UNLISTED_CLIENTS = "unlisted_clients"
#: The clients whose base address the file sets after they were made. A client is a package (``axios``) or what the package
#: makes (``axios()``).
SET_BASES = "set_bases"
#: Its path inside the package it belongs to, for a TypeScript file of a package that is not the root's.
INSIDE = "inside"
#: What a TypeScript file asked of the project's settings besides where its imports lead, with each answer: ``[question, text, answer]``.
ASKED_OF_SETTINGS = "asked_of_settings"
#: What the file loads by a path that is not written out, or imports without that it leads to a file (pipeline/languages/ts_loads.py).
LOADS = "loads"
#: The paths of the project that the file gives to packages (pipeline/languages/ts_given.py).
GIVEN = "given"
#: Where the file writes the path of a route, or a prefix that it mounts routes under: the line, and the text as it stands there.
PATH_TEXTS = "path_texts"
#: The lines on which a TypeScript file sends a request of whose address nothing could be read: ``fetch(url)``.
UNREAD_REQUESTS = "unread_requests"
#: File node: the constant objects that the addresses of its requests are read from, and the files that write into each.
OBJECTS_READ = "objects_read"
#: On an Endpoint, and on its link to a handler: the files that serve it, where tests alone load them. A test itself, or a server that only
#: tests are seen to load (pipeline/of_tests.py).
LOADED_BY_TESTS = "loaded_by_tests"
#: The classes that the file gives to functions which extend them, ``[function, which argument, class]``, and on a class that extends a parameter:
#: ``[function, which parameter]``. An update joins the two (pipeline/languages/ts_dispatch.py).
BASES_GIVEN = "bases_given"
BASE_ASKED = "base_asked"
#: The requests that the file sends with a parameter in them, and its calls of functions that do (pipeline/languages/ts_sends.py).
SENDS = "sends"


class EdgeType(_Stored):
    """The type of a graph edge, as stored in its ``type`` field."""

    CONTAINS = "CONTAINS"
    DEFINES = "DEFINES"
    IMPORTS = "IMPORTS"
    CALLS = "CALLS"
    REFERENCES = "REFERENCES"  # a function used as a value, not called there; a constant read; what built a value
    EXTENDS = "EXTENDS"
    IMPLEMENTS = "IMPLEMENTS"
    USES_TYPE = "USES_TYPE"
    MEMBER_OF = "MEMBER_OF"
    STEP_IN_PROCESS = "STEP_IN_PROCESS"
    COUPLED_WITH = "COUPLED_WITH"
    ROUTES_TO = "ROUTES_TO"
    RENDERS = "RENDERS"
    USES_HOOK = "USES_HOOK"
    CALLS_ENDPOINT = "CALLS_ENDPOINT"
    READS = "READS"  # takes the value of a field, or of a variable of a Python module
    WRITES = "WRITES"  # sets a field, a constant or a variable of a module


#: What is in the graph for one question only: these symbols, and the edges that lead to them. No search, no list of members, no
#: callers, no group and no dead code meets them. So such a symbol has no other edge: a field has no DEFINES edge from its class
#: (its metadata ``owner`` names it). A further kind goes in here with its edges, and nowhere else.
ASIDE_KINDS = frozenset({NodeKind.FIELD, NodeKind.VARIABLE})
#: What can be run from where it was handed to; a type is only named there, and a constant is a value like any other.
CAN_BE_RUN = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.COMPONENT, NodeKind.HOOK})
ASIDE_EDGES = (EdgeType.READS, EdgeType.WRITES)

#: On a file of Rust: what its modules give out. In it, by module: the names for everybody, those for its own crate alone, and what the
#: crate calls another one that ``Cargo.toml`` renames. On an enum: the names of its variants (``pipeline/languages/rust_given_out.py``).
GIVES_OUT, VARIANTS = "gives_out", "variants"
TO_ALL, IN_CRATE, OTHER_CRATES = "to_all", "in_crate", "other_crates"

#: The edges whose source runs its target: a call, a component it renders, a hook it uses. What has any other edge only refers
#: to the target (passes it on, extends it, imports it).
RUNS = (EdgeType.CALLS, EdgeType.RENDERS, EdgeType.USES_HOOK)

#: On a USES_TYPE link: the line of each place where a value of the type is built (Go's ``Leaf{..}`` and ``new(Leaf)``, Rust's
#: ``Twig { .. }`` and ``Kind::Leaf(1)``), of all that name it.
#: On a class: those of its own fields (TypeScript's ``static readonly ZERO = new Vec(0)``).
BUILT = "built"
#: On a USES_TYPE link: exact line and character column of each resolved struct literal, followed in Rust by fields absent in its builds.
STRUCT_LITERALS = "struct_literals"
#: On a USES_TYPE link: Go positional struct literal positions and the field count of the resolved struct.
GO_POSITIONAL_LITERALS = "go_positional_literals"
#: On a USES_TYPE link: Rust match positions, a whole-arm catch-all, whether it is in the enum's crate, and variants absent in its builds.
ENUM_MATCHES = "enum_matches"
#: On a field of Go: it is a struct or an interface that its struct embeds, ``Cart`` alone, and no field ``Cart Cart`` (Go spec, "Struct types").
EMBEDDED = "embedded"
#: On a function of a Rust type: it takes no ``self`` and returns one, which is what Rust has for a constructor (Rust API
#: Guidelines, C-CTOR).
MAKES_SELF = "makes_self"


# A bare Python call binds only to a definition in one of these files: call tracing's global fuzzy tier looks the
# name up among every language's definitions (a full build's Go, a refresh's TypeScript too).
PYTHON_EXTENSIONS: tuple[str, ...] = (".py", ".pyi")

# ---------------------------------------------------------------------------
# Builtin blocklist — applied ONLY during tier 4 (global fuzzy) call resolution
# to prevent false-positive CALLS edges from common names.
# ---------------------------------------------------------------------------

BUILTIN_BLOCKLIST: frozenset[str] = frozenset(
    {
        # ── Python builtins (~50) ──
        "abs",
        "all",
        "any",
        "bool",
        "breakpoint",
        "bytearray",
        "bytes",
        "callable",
        "classmethod",
        "compile",
        "complex",
        "delattr",
        "dict",
        "dir",
        "divmod",
        "enumerate",
        "eval",
        "exec",
        "exit",
        "filter",
        "float",
        "format",
        "frozenset",
        "getattr",
        "globals",
        "hasattr",
        "hash",
        "id",
        "input",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "locals",
        "map",
        "max",
        "memoryview",
        "min",
        "next",
        "object",
        "open",
        "pow",
        "print",
        "property",
        "quit",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "setattr",
        "sorted",
        "staticmethod",
        "str",
        "sum",
        "super",
        "tuple",
        "type",
        "vars",
        "zip",
        # ── Python stdlib common methods (~30) ──
        "append",
        "clear",
        "close",
        "copy",
        "decode",
        "encode",
        "endswith",
        "extend",
        "find",
        "flush",
        "get",
        "insert",
        "items",
        "join",
        "keys",
        "lower",
        "lstrip",
        "pop",
        "read",
        "remove",
        "replace",
        "reverse",
        "rstrip",
        "seek",
        "sort",
        "split",
        "startswith",
        "strip",
        "update",
        "upper",
        "values",
        "write",
        # ── FastAPI / Starlette (~15) ──
        "BackgroundTasks",
        "Body",
        "Cookie",
        "Depends",
        "File",
        "Form",
        "HTTPException",
        "Header",
        "JSONResponse",
        "Path",
        "Query",
        "Request",
        "Response",
        "UploadFile",
        "status",
        # ── Pydantic (~10) ──
        "ConfigDict",
        "Field",
        "PrivateAttr",
        "computed_field",
        "field_validator",
        "model_dump",
        "model_json_schema",
        "model_validate",
        "model_validator",
        "validator",
        # ── Temporal (~5) ──
        "continue_as_new",
        "execute_activity",
        "heartbeat",
        "start_activity",
        "start_child_workflow",
        # ── Logging (~5) ──
        "debug",
        "error",
        "exception",
        "info",
        "warning",
        # ── Common patterns (~5) ──
        "assert",
        "pass",
        "raise",
        "return",
        "yield",
    }
)


# ---------------------------------------------------------------------------
# Type analysis constants — used by heritage.py and type_analyzer.py
# ---------------------------------------------------------------------------

# Primitive / builtin types to skip for USES_TYPE edges.
# These are pure noise: changing str or int doesn't propagate structurally.
BUILTIN_TYPE_SKIP: frozenset[str] = frozenset(
    {
        "str",
        "int",
        "float",
        "bool",
        "bytes",
        "list",
        "dict",
        "set",
        "tuple",
        "None",
        "Any",
        "type",
    }
)

# Generic type wrappers that should be unwrapped to extract inner types.
# These containers are NOT type dependencies themselves — only their type
# parameters carry structural relationships (e.g., Optional[Foo] → Foo).
TYPE_WRAPPERS: frozenset[str] = frozenset(
    {
        "Optional",
        "Union",
        "Literal",
        "List",
        "Dict",
        "Set",
        "Tuple",
        "FrozenSet",
        "Sequence",
        "Mapping",
        "Iterable",
        "Iterator",
        "Callable",
        "Awaitable",
        "Coroutine",
        "Type",
        "ClassVar",
    }
)


# ---------------------------------------------------------------------------
# Dead code detection constants -- used by pipeline/dead_code.py
# ---------------------------------------------------------------------------

#: The functions of a module that Python itself calls (PEP 562).
MODULE_HOOKS: frozenset[str] = frozenset({"__getattr__", "__dir__"})
PYTHON_PROTOCOL_ENTRY = "Python may invoke "

DUNDER_METHODS: frozenset[str] = frozenset(
    {
        "__init__",
        "__new__",
        "__del__",
        "__str__",
        "__repr__",
        "__eq__",
        "__ne__",
        "__lt__",
        "__le__",
        "__gt__",
        "__ge__",
        "__hash__",
        "__bool__",
        "__len__",
        "__getitem__",
        "__setitem__",
        "__delitem__",
        "__iter__",
        "__next__",
        "__contains__",
        "__enter__",
        "__exit__",
        "__call__",
        "__getattr__",
        "__setattr__",
        "__delattr__",
        "__get__",
        "__set__",
        "__delete__",
        "__init_subclass__",
        "__class_getitem__",
        "__aenter__",
        "__aexit__",
        "__aiter__",
        "__anext__",
        "__await__",
        "__post_init__",
    }
)

# Framework alive rules (decorators, base classes, conventions) live in the framework plug-ins:
# pipeline/frameworks/ (one module per framework; teams add their own in .code-intel.toml [dead_code]).
