"""What the review checks know about libraries: data only, one entry per library, each from its public docs.

This is library knowledge (what a call into it does, which of its names need a context), not knowledge of any
repository under review. It lives here alone so the guard on the review's text can tell the two apart,
and a message names a library only by filling the entry's import name into a template at run time, for code that
imports it. An entry is a consumer's view: :func:`active` leaves out a library when the repository under review is
that library itself.

Python-language facts that belong to no library (a transaction method's name, the deprecation warning categories)
are the module constants at the end.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Library:
    """Facts one page of a library's documentation states, by the library's top-level import name (a library may
    have several entries, one per page)."""

    name: str  # the top-level import name
    source: str  # the public documentation the facts come from
    effects: Mapping[str, str] = field(default_factory=dict)  # a documented function's path under the module -> effect
    context_names: frozenset[str] = frozenset()  # names that only work inside a context
    context: str = ""  # that context
    blocking: frozenset[str] = frozenset()  # exact operations under the module, including any constructor step


_HTTP_METHODS = frozenset({"request", "get", "post", "put", "delete", "patch", "head", "options"})
IMPLICIT_CALLS = {"open": "builtins.open"}


# Each entry names the functions its documentation describes as having the effect: never a whole module, since a
# module also holds classes, exceptions and helpers that do nothing outside the process (a session object, a timeout,
# `which`).
LIBRARIES: tuple[Library, ...] = (
    Library("builtins", "https://docs.python.org/3/library/functions.html#open", blocking=frozenset({"open"})),
    Library("io", "https://docs.python.org/3/library/io.html#io.open", blocking=frozenset({"open"})),
    Library("time", "https://docs.python.org/3/library/time.html#time.sleep", blocking=frozenset({"sleep"})),
    Library(
        "pathlib",
        "https://docs.python.org/3/library/pathlib.html#pathlib.Path.read_text",
        blocking=frozenset({"Path().read_text", "Path().read_bytes", "Path().write_text", "Path().write_bytes"}),
    ),
    Library(
        "requests",
        "https://requests.readthedocs.io/en/latest/api/",
        dict.fromkeys(("request", "head", "get", "post", "put", "patch", "delete"), "calls the network"),
        blocking=_HTTP_METHODS,
    ),
    Library(
        "httpx",
        "https://www.python-httpx.org/api/",
        dict.fromkeys(("request", "get", "options", "head", "post", "put", "patch", "delete", "stream"), "calls the network"),
        blocking=_HTTP_METHODS,
    ),
    Library(
        "urllib",
        "https://docs.python.org/3/library/urllib.request.html",
        {"request.urlopen": "calls the network"},
        blocking=frozenset({"request.urlopen", "request.urlretrieve"}),
    ),
    Library(
        "subprocess",
        "https://docs.python.org/3/library/subprocess.html",
        dict.fromkeys(("run", "call", "check_call", "check_output", "getoutput", "getstatusoutput", "Popen"), "runs a process"),
        blocking=frozenset({"run", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}),
    ),
    Library(
        "os",
        "https://docs.python.org/3/library/os.html#files-and-directories",
        dict.fromkeys(("remove", "unlink", "rename", "replace", "makedirs", "rmdir"), "changes the filesystem"),
    ),
    Library("os", "https://docs.python.org/3/library/os.html#os.system", blocking=frozenset({"system"})),
    Library(
        "shutil",
        "https://docs.python.org/3/library/shutil.html",
        dict.fromkeys(
            (
                "copyfile",
                "copymode",
                "copystat",
                "copy",
                "copy2",
                "copytree",
                "rmtree",
                "move",
                "chown",
                "make_archive",
                "unpack_archive",
            ),
            "changes the filesystem",
        ),
    ),
    Library("sys", "https://docs.python.org/3/library/sys.html#sys.exit", {"exit": "exits the process"}),
    Library(
        "flask",
        "https://flask.palletsprojects.com/en/stable/appcontext/",
        context_names=frozenset({"current_app", "g"}),
        context="an app context",
    ),
    Library(
        "flask",
        "https://flask.palletsprojects.com/en/stable/reqcontext/",
        context_names=frozenset({"request", "session"}),
        context="a request context",
    ),
)


def active(own_packages: Iterable[str], libraries: Iterable[Library] = LIBRARIES) -> tuple[Library, ...]:
    """The entries that apply to a repository whose own top-level packages are *own_packages*: a library reviewing
    itself is not a consumer of it."""
    own = set(own_packages)
    return tuple(lib for lib in libraries if lib.name not in own)


def own_names(paths: Iterable[str]) -> set[str]:
    """The top-level import names a repository's own Python files provide, which :func:`active` leaves out: a root
    ``mod.py`` or ``pkg/__init__.py``, and each package or module directly under a ``src`` folder at any depth
    (``src/pkg/``, a monorepo's ``packages/x/src/pkg/``), with or without an ``__init__.py``."""
    out = set()
    for path in paths:
        if not path.endswith(".py"):
            continue
        _, src, rel = ("/" + path).rpartition("/src/")
        if src:
            out.add(rel.partition("/")[0].removesuffix(".py"))
        elif "/" not in path:
            out.add(path.removesuffix(".py"))
        elif path.endswith("/__init__.py") and path.count("/") == 1:
            out.add(path.partition("/")[0])
    return out


def effect(libraries: Iterable[Library], resolved: str) -> str:
    """What a call does, from its fully resolved dotted name (``requests.get``, ``os.remove``); "" if no entry says."""
    head, _, rest = resolved.partition(".")
    for lib in libraries:
        if lib.name != head:
            continue
        for path, what in lib.effects.items():
            if rest == path or rest.startswith(path + "."):
                return what
    return ""


def context_of(libraries: Iterable[Library], resolved: str) -> tuple[Library, str] | None:
    """(library, name) when a resolved dotted name is one of a library's context-bound names."""
    head, _, rest = resolved.partition(".")
    for lib in libraries:
        name = next((part for part in rest.split(".") if part in lib.context_names), "") if lib.name == head else ""
        if name:
            return lib, name
    return None


# -- Python-language facts, no library ------------------------------------------------------------------------------

# a method of that name with no argument, on an object such as a session or a connection
TRANSACTION_METHODS: Mapping[str, str] = {
    "commit": "commits a transaction",
    "rollback": "rolls back a transaction",
    "flush": "flushes a session",
}
DEPRECATION_WARNINGS: frozenset[str] = frozenset({"DeprecationWarning", "PendingDeprecationWarning", "FutureWarning"})


# -- framework rule packs: each a framework's own documented rule, checked by code_intel/review/rulepacks.py ------


@dataclass(frozen=True)
class RulePack:
    """One documented rule of a framework, on only when the repository imports ``library`` and is not it.

    ``key`` names the check that applies it. ``names`` maps a fully resolved dotted name the rule is about to what
    the docs say to use instead ("" when there is nothing to swap in); ``marker`` is the name that puts code under
    the rule (a decorator, a scope); ``methods`` are method names the rule is about.
    """

    key: str
    library: str
    source: str
    names: Mapping[str, str] = field(default_factory=dict)
    marker: str = ""
    methods: frozenset[str] = frozenset()


RULE_PACKS: tuple[RulePack, ...] = (
    RulePack(
        "workflow-determinism",
        "temporalio",
        "https://docs.temporal.io/develop/python/core-application#workflow-logic-requirements",
        names={
            "datetime.datetime.now": "workflow.now()",
            "datetime.datetime.utcnow": "workflow.now()",
            "datetime.datetime.today": "workflow.now()",
            "datetime.date.today": "workflow.now()",
            "time.time": "workflow.now()",
            "time.time_ns": "workflow.now()",
            "time.monotonic": "workflow.now()",
            "time.sleep": "asyncio.sleep() (a durable timer)",
            "random.": "workflow.random()",
            "uuid.uuid1": "workflow.uuid4()",
            "uuid.uuid4": "workflow.uuid4()",
            "os.urandom": "workflow.random()",
            "secrets.": "workflow.random()",
        },
        marker="temporalio.workflow.defn",
    ),
    RulePack(
        "lifespan-events",
        "fastapi",
        "https://fastapi.tiangolo.com/advanced/events/",
        names={"on_event": "the lifespan parameter of the app"},
        methods=frozenset({"on_event"}),
    ),
    RulePack(
        "yield-dependency-cleanup",
        "fastapi",
        "https://fastapi.tiangolo.com/tutorial/dependencies/dependencies-with-yield/",
        marker="fastapi.Depends",
    ),
    RulePack(
        "enqueue-in-transaction",
        "celery",
        "https://docs.celeryq.dev/en/stable/userguide/tasks.html#database-transactions",
        marker="django.db.transaction.atomic",
        methods=frozenset({"delay", "apply_async"}),
    ),
    RulePack(
        "enqueue-in-transaction",
        "rq",
        "https://python-rq.org/docs/#enqueueing-jobs",
        marker="django.db.transaction.atomic",
        methods=frozenset({"enqueue", "enqueue_call", "enqueue_at", "enqueue_in"}),
    ),
    RulePack(
        "pydantic-major",
        "pydantic",
        "https://docs.pydantic.dev/latest/migration/",
        names={
            "pydantic.validator": "field_validator",
            "pydantic.root_validator": "model_validator",
            "pydantic.field_validator": "",
            "pydantic.model_validator": "",
            "pydantic.ConfigDict": "",
            "pydantic.computed_field": "",
        },
    ),
    RulePack(
        "session-scope",
        "sqlalchemy",
        "https://docs.sqlalchemy.org/en/20/orm/session_basics.html#opening-and-closing-a-session",
        names={"sqlalchemy.orm.Session": ""},
        marker="sqlalchemy.orm.sessionmaker",
        methods=frozenset({"close"}),
    ),
)
