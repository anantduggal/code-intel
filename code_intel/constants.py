"""Node kinds, edge types, and framework patterns for the knowledge graph.

This module defines the vocabulary of the graph schema:
  - ``NodeKind``: all possible node types (File, Function, Class, Endpoint, etc.)
  - ``EdgeType``: all possible edge types (CALLS, IMPORTS, EXTENDS, etc.)
  - ``BUILTIN_BLOCKLIST``: names excluded from tier-4 global fuzzy call resolution
  - ``FRAMEWORK_ALIVE_PATTERNS``: decorator regexes that mark functions as "alive"
    for dead code detection (extend this list to support your own framework decorators)
"""

import re
import sys

if sys.version_info >= (3, 11):
    from enum import StrEnum
else:
    from enum import Enum

    class StrEnum(str, Enum):
        pass


class NodeKind(StrEnum):
    FILE = "File"
    FOLDER = "Folder"
    FUNCTION = "Function"
    CLASS = "Class"
    METHOD = "Method"
    CONSTANT = "Constant"
    EXTERNAL_MODULE = "ExternalModule"
    ENDPOINT = "Endpoint"
    WORKFLOW = "Workflow"
    ACTIVITY = "Activity"
    COMMUNITY = "Community"
    PROCESS = "Process"
    RAYSERVE_DEPLOYMENT = "RayServeDeployment"


class EdgeType(StrEnum):
    CONTAINS = "CONTAINS"
    DEFINES = "DEFINES"
    IMPORTS = "IMPORTS"
    CALLS = "CALLS"
    EXTENDS = "EXTENDS"
    IMPLEMENTS = "IMPLEMENTS"
    USES_TYPE = "USES_TYPE"
    MEMBER_OF = "MEMBER_OF"
    STEP_IN_PROCESS = "STEP_IN_PROCESS"
    COUPLED_WITH = "COUPLED_WITH"
    ROUTES_TO = "ROUTES_TO"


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

# Decorator patterns that mark functions/classes as "alive" for dead code detection.
# Each entry is a (reason_tag, regex) tuple. The regex is matched against the node's
# decorator strings. To add support for your own framework, append entries here or
# pass custom classifiers to ``detect_dead_code()`` in pipeline/dead_code.py.
FRAMEWORK_ALIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # FastAPI route decorators
    ("alive_framework", re.compile(r"@router\.(get|post|put|delete|patch)")),
    ("alive_framework", re.compile(r"@app\.(get|post|put|delete|patch)")),
    # Flask blueprint route decorators
    ("alive_framework", re.compile(r"@\w+\.route\s*\(")),
    # Temporal workflow/activity decorators
    ("alive_framework", re.compile(r"@workflow\.defn")),
    ("alive_framework", re.compile(r"@activity\.defn")),
    # CLI entry points
    ("alive_framework", re.compile(r"@click\.(command|group)")),
    # Ray Serve deployment decorators
    ("alive_framework", re.compile(r"@serve\.(deployment|ingress)")),
    # Test infrastructure
    ("alive_test", re.compile(r"@pytest\.fixture")),
    ("alive_property", re.compile(r"@property")),
    ("alive_celery", re.compile(r"@(app\.task|shared_task|celery_app\.task)")),
    ("alive_signal", re.compile(r"@(receiver|connect|signal_handler|on_event)")),
]
