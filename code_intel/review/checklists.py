"""Per-class review checklists: find which kinds of risky change a diff makes, and give the reviewer only those checks.

A prompt that lists every kind of bug spends the model's attention on kinds the change cannot have: a diff that
touches no ``await`` cannot leave a coroutine un-awaited, and one that touches no query cannot add an N+1. So the
review first reads the diff's own lines, at both sides, and names the classes of change it makes (no model call).
Then it adds one short checklist per class after the core instructions. A class the diff does not show adds nothing,
and a diff that shows none leaves the prompt as it was.

The classes are async code, data-model fields, configuration, database access, exception handling and public API
contracts. Each is recognised by Python syntax, call shapes and file kinds, never by a repository's own names. Each
checklist names the evidence to check (callers, readers, other definitions) rather than a style rule. The method is
a failure-mode-first skill's (capture the context, name the failure modes, load only their references), applied to
review.
"""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath

MAX_SIGNALS = 3  # changed lines quoted per class, so the model sees why the checklist is there

_CONFIG_FILES = re.compile(r"(^|/)(\.env[\w.-]*|[\w-]*settings[\w.-]*\.py|[\w-]*config[\w.-]*\.py|conf\.py)$")
_CONFIG_SUFFIXES = frozenset({".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env"})
# Build, CI and tool settings: config-shaped files that are not the running code's configuration.
_TOOLING = re.compile(
    r"(^|/)\.(github|gitlab|circleci|devcontainer)/|(^|/)(\.pre-commit-config\.ya?ml|pyproject\.toml|setup\.cfg|tox\.ini"
    r"|mypy\.ini|\.?ruff\.toml|\.?codecov\.ya?ml|\.readthedocs\.ya?ml|mkdocs\.ya?ml|renovate\.json|\.gitlab-ci\.ya?ml)$"
)
_DB_PATH = re.compile(r"(^|/)(migrations|alembic|versions)/|\.sql$")
_PUBLIC_DEF = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z]\w*)\s*\(")
# Bases and decorators that make a class's body a list of fields other code reads by name.
_MODEL_BASES = frozenset(
    {
        "BaseModel",
        "BaseSettings",
        "SQLModel",
        "TypedDict",
        "NamedTuple",
        "Enum",
        "IntEnum",
        "StrEnum",
        "Flag",
        "IntFlag",
        "Struct",
        "Schema",
    }
)
MODEL_DECORATORS = frozenset({"dataclass", "define", "frozen", "mutable", "attrs", "s", "dataclass_json"})


@dataclass(frozen=True)
class Kind:
    """One class of change: how a changed line shows it, and what to check when it does."""

    name: str
    title: str
    line: re.Pattern[str] | None  # a changed line's text shows the class
    path: Callable[[str], bool] = lambda _p: False  # any changed line of such a file shows it
    checks: tuple[str, ...] = ()


KINDS: tuple[Kind, ...] = (
    Kind(
        "async",
        "Async code",
        re.compile(r"\basync\s+(?:def|with|for)\b|\bawait\b|\basyncio\.|\bcreate_task\s*\(|\bgather\s*\("),
        checks=(
            "A function that became `async`: every caller must await or schedule it; a sync caller gets a coroutine "
            "object and the work never runs. Check each caller.",
            "A function that stopped being `async`: a caller that still awaits it fails at runtime.",
            "Blocking work inside `async def` (a sync HTTP or DB client, `time.sleep`, file or subprocess I/O) stalls "
            "every other task on the loop.",
            "A task created and neither awaited nor kept: its errors vanish and it can be collected mid-run.",
            "State read before an `await` and written after it: another task can change it in between.",
            "A new await on network I/O with no timeout can hang; a bare or `BaseException` handler around an await swallows cancellation.",
        ),
    ),
    Kind(
        "data-model",
        "Data-model fields",
        None,
        checks=(
            'A field removed, renamed or retyped: every reader elsewhere (`.field`, `["field"]`, `field=` when '
            "constructing, serialised names) must change with it. Check the files that import the class.",
            "A new field without a default: every place that constructs the class must now pass it.",
            "A changed default, or a field that became optional: code that relied on the old value or on a value always being there.",
            "Names, aliases and enum values that are stored or sent to other services are a contract: renaming one "
            "breaks stored data and the services that read it.",
        ),
    ),
    Kind(
        "config",
        "Configuration",
        re.compile(
            r"\bos\.environ\b|\bgetenv\s*\(|\bsettings\.[A-Za-z_]|\b(?:config|conf|cfg|env)\s*(?:\[|\.get\s*\()"
            r"|\bBaseSettings\b"
        ),
        path=lambda p: not _TOOLING.search(p) and (PurePosixPath(p).suffix in _CONFIG_SUFFIXES or bool(_CONFIG_FILES.search(p))),
        checks=(
            "A key read under a new name, or a new key with no default: every environment that runs this code must "
            "now set it. Check where the key is defined: settings classes, config files, env examples, docs.",
            "A changed default changes behaviour in every environment that does not set the key.",
            'Values from the environment are strings: `"false"` is truthy, and numbers must be parsed.',
            "The same key spelled differently where it is read and where it is set.",
            "A secret read from a new place, logged, or given a default in code.",
        ),
    ),
    Kind(
        "database",
        "Database access",
        re.compile(
            r"\b(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\b.*\b(?:FROM|SET|WHERE|VALUES)\b"
            r"|\.objects\.|\bsession\.(?:query|execute|add|delete|commit|scalars?|get)\b|\.execute(?:many)?\s*\("
            r"|\b(?:Column|ForeignKey|relationship|mapped_column)\s*\(|\.(?:filter_by|select_related|"
            r"prefetch_related)\s*\(|\bop\.(?:add|drop|alter|create)_\w+\s*\("
        ),
        path=lambda p: bool(_DB_PATH.search(p)),
        checks=(
            "A query inside a loop over rows (N+1): one query per item.",
            "A new filter, join or ordering column with no index behind it on a large table.",
            "A migration that locks or rewrites a large table, adds a NOT NULL column without a default, or drops or "
            "renames a column the code still reads. Old and new code both run against the new schema during a deploy.",
            "An UPDATE or DELETE whose WHERE can be empty or missing.",
            "SQL built by string formatting from inputs: injection. Use parameters.",
            "Work that must be atomic split across commits, or a commit inside a loop.",
        ),
    ),
    Kind(
        "exceptions",
        "Exception handling",
        re.compile(r"^\s*(?:raise\b|except\b|try\s*:|finally\s*:)"),
        checks=(
            "A broad `except` (`Exception`, bare) around new calls: what does it now swallow that used to propagate? "
            "Check what the callees raise.",
            "A function that now raises a new type: its callers' `except` clauses may not catch it.",
            "A handler that logs and continues: is the state after it valid, and does the caller now see success?",
            "Cleanup in `finally` or `except` that can raise and hide the original error; resources released on every path.",
            "A retry that repeats work which is not idempotent.",
        ),
    ),
    Kind(
        "api",
        "Public API contract",
        re.compile(r"^\s*@\w[\w.]*\.(?:get|post|put|patch|delete|route|api_route|websocket)\s*\(|^\s*__all__\b"),
        checks=(
            "A public function's parameters changed (removed, renamed, reordered, a default dropped): check every "
            "caller in other files, and callers outside this repository if it is a library or service API.",
            "A return value that can now be None, lost a key, or changed type: check the callers that use it.",
            "A route, handler or message schema changed: clients outside this repository still send and expect the "
            "old shape. Is it versioned or backward compatible?",
            "Status codes and error bodies that clients depend on.",
        ),
    ),
)


@dataclass
class Found:
    """A class the change shows, with the first changed lines that show it."""

    kind: Kind
    sites: list[str] = field(default_factory=list)  # "path:line", head side; "path:line (removed)" for the base


def detect(report) -> list[Found]:
    """The classes the change shows, in KINDS order: read from its changed lines at both sides."""
    ctx = report.context
    if ctx is None:
        return []
    found = {k.name: Found(k) for k in KINDS}
    sides = ((ctx.head, ctx.hix, ctx.added_by_file, ""), (ctx.base, ctx.bix, ctx.removed_by_file, " (removed)"))
    for snap, ix, by_file, tag in sides:
        models = model_classes(ix)
        for path, lines in sorted(by_file.items()):
            for name, line in _shown(snap, path, sorted(lines), models, removed=bool(tag)):
                if len(found[name].sites) < MAX_SIGNALS:
                    found[name].sites.append(f"{path}:{line}{tag}")
    return [f for f in found.values() if f.sites]


def model_classes(ix) -> frozenset[str]:
    """Names of the snapshot's data-model classes: a known model base, or a base that is one, to a fixpoint. So a
    project's own `class Base(BaseModel)` makes its subclasses in other files data models too."""
    from code_intel.constants import NodeKind
    from code_intel.review.checks import class_bases

    bases = {n.name: {b.rsplit(".", 1)[-1] for b in class_bases(n)} for n in ix.symbols.values() if n.kind == NodeKind.CLASS}
    models, grew = set(_MODEL_BASES), True
    while grew:
        new = {name for name, of in bases.items() if name not in models and of & models}
        models, grew = models | new, bool(new)
    return frozenset(models)


def _shown(snap, path: str, lines: list[int], models: frozenset[str], *, removed: bool) -> Iterator[tuple[str, int]]:
    """(class name, line) for each changed line of *path* and each class it shows."""
    fields = _model_lines(snap, path, models)
    for line in lines:
        text = snap.line(path, line) or ""
        for k in KINDS:
            if (k.line is not None and k.line.search(text)) or k.path(path):
                yield k.name, line
        if line in fields:
            yield "data-model", line
        if removed and _PUBLIC_DEF.match(text):  # a public def line that is gone or rewritten: its contract changed
            yield "api", line


def _model_lines(snap, path: str, models: frozenset[str]) -> set[int]:
    """The lines of *path* that declare fields of a data-model class (its class-level statements, not its methods)."""
    if not path.endswith(".py"):
        return set()
    try:
        with warnings.catch_warnings():  # old escape sequences in the file under review are not our concern
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse("\n".join(snap.lines(path)))
    except (SyntaxError, ValueError):
        return set()
    return {line for c in ast.walk(tree) if isinstance(c, ast.ClassDef) and _is_model(c, models) for line in _field_lines(c)}


def _is_model(c: ast.ClassDef, models: frozenset[str]) -> bool:
    bases = {_last_name(b) for b in c.bases}
    decorators = {_last_name(d.func if isinstance(d, ast.Call) else d) for d in c.decorator_list}
    return bool(bases & models or decorators & MODEL_DECORATORS)


def _field_lines(c: ast.ClassDef) -> Iterator[int]:
    for st in c.body:
        if isinstance(st, ast.AnnAssign | ast.Assign):
            yield from range(st.lineno, (st.end_lineno or st.lineno) + 1)


def _last_name(node: ast.expr) -> str:
    """`pydantic.BaseModel` -> BaseModel, `dataclass` -> dataclass; '' for any other expression."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


# Checks only, never an answer format: the review's instructions say how to answer, and ask these questions in their
# per-function step for the code each block names.
HEADER = (
    "## Checks for the kinds of change in this diff\n"
    "Only the kinds of code this change touches are listed, each with where it applies. Ask these questions of that "
    "code, with the diff and the code graph."
)


def checklist_section(found: list[Found], extra: list[str] | None = None) -> str:
    """The prompt section for *found*: one short checklist per class, each with the lines that show it; '' for none.

    *extra* blocks (review skills, :mod:`code_intel.review.skills`) go first under the same header.
    """
    blocks = [*(extra or []), *(checklist_block(f) for f in found)]
    return "\n\n".join([HEADER, *blocks]) if blocks else ""


def checklist_block(f: Found) -> str:
    return "\n".join([f"### {f.kind.title} (seen at {', '.join(f.sites)})", *(f"- {c}" for c in f.kind.checks)])
