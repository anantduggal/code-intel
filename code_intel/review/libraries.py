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
    """One library, by its top-level import name."""

    name: str  # the top-level import name
    source: str  # the public documentation the facts come from
    effects: Mapping[str, str] = field(default_factory=dict)  # attribute path under the module ("" = any) -> effect
    context_names: frozenset[str] = frozenset()  # names that only work inside a context
    context: str = ""  # that context
    blocking: frozenset[str] = frozenset()  # exact operations under the module, including any constructor step


_HTTP_METHODS = frozenset({"request", "get", "post", "put", "delete", "patch", "head", "options"})
IMPLICIT_CALLS = {"open": "builtins.open"}

LIBRARIES: tuple[Library, ...] = (
    Library("builtins", "https://docs.python.org/3/library/functions.html#open", blocking=frozenset({"open"})),
    Library("io", "https://docs.python.org/3/library/io.html#io.open", blocking=frozenset({"open"})),
    Library("time", "https://docs.python.org/3/library/time.html#time.sleep", blocking=frozenset({"sleep"})),
    Library(
        "pathlib",
        "https://docs.python.org/3/library/pathlib.html#pathlib.Path.read_text",
        blocking=frozenset({"Path().read_text", "Path().read_bytes", "Path().write_text", "Path().write_bytes"}),
    ),
    Library("requests", "https://requests.readthedocs.io/en/latest/api/", {"": "calls the network"}, blocking=_HTTP_METHODS),
    Library("httpx", "https://www.python-httpx.org/api/", {"": "calls the network"}, blocking=_HTTP_METHODS),
    Library(
        "urllib",
        "https://docs.python.org/3/library/urllib.request.html",
        {"request.urlopen": "calls the network"},
        blocking=frozenset({"request.urlopen", "request.urlretrieve"}),
    ),
    Library(
        "subprocess",
        "https://docs.python.org/3/library/subprocess.html",
        {"": "runs a process"},
        blocking=frozenset({"run", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}),
    ),
    Library(
        "os",
        "https://docs.python.org/3/library/os.html",
        dict.fromkeys(("remove", "unlink", "rename", "replace", "makedirs", "rmdir"), "changes the filesystem"),
        blocking=frozenset({"system"}),
    ),
    Library("shutil", "https://docs.python.org/3/library/shutil.html", {"": "changes the filesystem"}),
    Library("sys", "https://docs.python.org/3/library/sys.html#sys.exit", {"exit": "exits the process"}),
    Library(
        "flask",
        "https://flask.palletsprojects.com/en/stable/appcontext/",
        context_names=frozenset({"request", "current_app", "g", "session"}),
        context="an app or request context",
    ),
    Library(
        "quart",
        "https://quart.palletsprojects.com/en/latest/reference/api.html",
        context_names=frozenset({"request", "current_app", "g", "session", "websocket"}),
        context="an app or request context",
    ),
)


def active(own_packages: Iterable[str], libraries: Iterable[Library] = LIBRARIES) -> tuple[Library, ...]:
    """The entries that apply to a repository whose own top-level packages are *own_packages*: a library reviewing
    itself is not a consumer of it."""
    own = set(own_packages)
    return tuple(lib for lib in libraries if lib.name not in own)


def effect(libraries: Iterable[Library], resolved: str) -> str:
    """What a call does, from its fully resolved dotted name (``requests.get``, ``os.remove``); "" if no entry says."""
    head, _, rest = resolved.partition(".")
    for lib in libraries:
        if lib.name != head:
            continue
        for path, what in lib.effects.items():
            if path == "" or rest == path or rest.startswith(path + "."):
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
