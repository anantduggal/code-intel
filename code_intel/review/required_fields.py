"""Required fields of data models (rule ``required-field``): a change gives a class an ``__init__`` parameter that
callers must pass, and the constructions it leaves without it.

A field added with no default, or a field whose default is taken away, breaks every call that builds the class without
it: a TypeError at run time, usually in a file the diff never touches. The graph links such a call to the class, not to
the field, so neither the diff nor the class's callers show the break. This check reads the class's ``__init__``
parameters on both sides, in the order dataclasses and attrs use (base model fields first), and reports each call of
the class or of a subclass that passes all of them before the change and not after. Comparing the two sides keeps
what the check cannot read out of its findings: a call it misjudges, it misjudges on both sides. A call with ``*args``
or ``**kwargs`` cannot be told and is left out, and so is a class that writes its own ``__init__``.

A Django model field is a table column instead, and constructing a Django model without it does not fail. A new NOT
NULL column with no default needs a value for every row the table already has: that is reported as a migration risk,
when the app keeps migrations and the change adds none that names the field.
"""

from __future__ import annotations

import ast
import posixpath
from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial

from code_intel.constants import EdgeType, NodeKind
from code_intel.review.checks import Context, is_test_path, qual_of
from code_intel.review.fields import (
    _CLASS_VAR,
    _DECORATORS,
    _MAX_BASE_DEPTH,
    Model,
    _class_names,
    _ClassDef,
    _dotted,
    _last,
    _reader_files,
    _renamed_to,
    _Same,
    _same_type,
    _Side,
    _type_of,
)
from code_intel.review.model import IN_A_REPORT, Evidence, Finding

# The kinds whose constructor takes the fields as parameters, and whether only by keyword. A TypedDict is a dict at
# run time, so a missing key fails no call; an Enum is not constructed with its members.
_KEYWORD_ONLY = {"dataclass": False, "attrs": False, "NamedTuple": False, "pydantic model": True}
# A call that declares a field (dataclasses, attrs, pydantic); a default comes as one of these keywords, or as the
# call's first positional argument (attrs and pydantic), where ``...`` means none.
_FIELD_CALLS = frozenset({"field", "dataclasses.field", "attr.ib", "attr.attrib", "attrib", "attrs.field", "Field", "pydantic.Field"})
_DEFAULT_KEYWORDS = frozenset({"default", "default_factory", "factory"})
# attrs' classic decorator collects only ``attr.ib()`` assignments, unless ``auto_attribs=True``
_ATTRS_CLASSIC = frozenset({"attr.s", "attr.attrs"})
_MAX_SUBCLASS_DEPTH = 4


@dataclass(frozen=True)
class Param:
    """One ``__init__`` parameter that a data model's field makes."""

    names: tuple[str, ...]  # the parameter's name, then an alias a call may pass instead
    path: str
    line: int
    required: bool
    keyword_only: bool

    @property
    def name(self) -> str:
        return self.names[0]


@dataclass(frozen=True)
class RequiredChange:
    """A data model whose ``__init__`` requires parameters it did not require before."""

    model: Model  # the head side
    before: list[Param]
    after: list[Param]
    new: tuple[Param, ...]  # required now, not before: added without a default, or a default taken away
    renamed: frozenset[str]  # fields renamed by the change: `field-contract` reports their uses


@dataclass(frozen=True)
class Site:
    """A call that builds the class (or a subclass) without a parameter it now requires."""

    path: str
    line: int
    cls: str
    missing: tuple[str, ...]
    positional: bool  # the call passes arguments by position, so the parameter order was counted


def init_params(side: _Side, model: Model, depth: int = 0) -> list[Param] | None:
    """The class's ``__init__`` parameters in order, base model fields first (a field a subclass declares again
    keeps its place). None when they cannot be read: the class writes its own ``__init__``, turns the generated one
    off, or is no kind whose fields are parameters."""
    found = _generated_init(side, model, depth)
    if found is None:
        return None
    c, deco = found
    params: dict[str, Param] = {}
    for parent in reversed(list(side.parents(c))):
        params.update((p.name, p) for p in init_params(side, parent, depth + 1) or [])
    params.update((p.name, p) for p in _own_params(c, model.kind, deco))
    return list(params.values())


def _generated_init(side: _Side, model: Model, depth: int) -> tuple[_ClassDef, ast.expr | None] | None:
    """The class and the decorator that made it a data model, when its ``__init__`` is the one its kind generates."""
    c = side.classes(model.path).get(model.qual)
    if model.kind not in _KEYWORD_ONLY or c is None or depth > _MAX_BASE_DEPTH or _writes_init(c.node):
        return None
    deco = next((d for d in c.node.decorator_list if _dotted(d) in _DECORATORS), None)
    return None if _keyword(deco, "init") is False else (c, deco)


def _writes_init(node: ast.ClassDef) -> bool:
    return any(isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == "__init__" for s in node.body)


def _keyword(call: ast.expr | None, name: str) -> object:
    """The constant a call passes as keyword *name*, or None."""
    if isinstance(call, ast.Call):
        for k in call.keywords:
            if k.arg == name and isinstance(k.value, ast.Constant):
                return k.value.value
    return None


def _own_params(c: _ClassDef, kind: str, deco: ast.expr | None) -> Iterator[Param]:
    keyword_only = _KEYWORD_ONLY[kind] or _keyword(deco, "kw_only") is True
    classic = deco is not None and _dotted(deco) in _ATTRS_CLASSIC and _keyword(deco, "auto_attribs") is not True
    for stmt in c.node.body:
        if isinstance(stmt, ast.AnnAssign) and _dotted(stmt.annotation).rsplit(".", 1)[-1] == "KW_ONLY":
            keyword_only = True  # dataclasses: every field after `_: KW_ONLY` is keyword-only
        elif (p := _param(stmt, c, kind, keyword_only=keyword_only, classic=classic)) is not None:
            yield p


def _param(stmt: ast.stmt, c: _ClassDef, kind: str, *, keyword_only: bool, classic: bool) -> Param | None:
    target, type_, value = _declared(stmt, kind, c.names)
    if target is None or (classic and not _is_field_call(value)) or (kind == "pydantic model" and target.startswith("_")):
        return None  # not a field; a pydantic attribute with a leading underscore is private, not a field
    name = target.lstrip("_") if kind == "attrs" else target  # attrs drops a leading underscore from the parameter
    if isinstance(value, ast.Call) and _is_field_call(value):
        return _from_field_call(value, name, c.path, stmt.lineno, keyword_only=keyword_only)
    return Param((name,), c.path, stmt.lineno, value is None and not _may_default_to_none(kind, type_), keyword_only)


def _may_default_to_none(kind: str, type_: str) -> bool:
    """pydantic 1 gives an Optional field a None default, pydantic 2 does not: such a field is not counted as
    required (a missed break is cheaper than a false one)."""
    return kind == "pydantic model" and "None" in type_.split("|")


def _declared(stmt: ast.stmt, kind: str, names: dict[str, str]) -> tuple[str | None, str, ast.expr | None]:
    """(name, type, value) of a field declaration: ``x: T [= v]``, or attrs' ``x = attr.ib(…)``."""
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        type_ = _type_of(stmt.annotation, names)
        return (None, "", None) if _CLASS_VAR in type_ else (stmt.target.id, type_, stmt.value)
    if kind == "attrs" and isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        return (stmt.targets[0].id, "", stmt.value) if _is_field_call(stmt.value) else (None, "", None)
    return None, "", None


def _is_field_call(value: ast.expr | None) -> bool:
    return isinstance(value, ast.Call) and _dotted(value.func) in _FIELD_CALLS


def _from_field_call(call: ast.Call, name: str, path: str, line: int, *, keyword_only: bool) -> Param | None:
    if _keyword(call, "init") is False:
        return None  # not a parameter at all
    alias = _keyword(call, "alias")
    positional_default = bool(call.args) and not (isinstance(call.args[0], ast.Constant) and call.args[0].value is Ellipsis)
    has_default = positional_default or any(k.arg in _DEFAULT_KEYWORDS for k in call.keywords)
    names = (name, alias) if isinstance(alias, str) else (name,)
    return Param(names, path, line, not has_default, keyword_only or _keyword(call, "kw_only") is True)


def missing(call: ast.Call, params: list[Param]) -> tuple[str, ...] | None:
    """The required parameters *call* does not pass, by keyword or by position; None when that cannot be told
    (``*args`` or ``**kwargs``)."""
    if _spreads(call):
        return None
    by_position = [p.name for p in params if not p.keyword_only][: len(call.args)]
    passed = {k.arg for k in call.keywords} | set(by_position)
    return tuple(p.name for p in params if p.required and passed.isdisjoint(p.names))


def _spreads(call: ast.Call) -> bool:
    """``*args`` or ``**kwargs``: what the call passes cannot be told."""
    return any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords)


def required_changes(ctx: Context, base: _Side, head: _Side) -> Iterator[RequiredChange]:
    """Each data model, in a file the change edits, whose ``__init__`` requires a parameter it did not before."""
    for path in sorted(p for p in ctx.added_by_file if ctx.head.is_python(p)):
        old = _base_path(ctx, path)
        for qual, after in head.models(path).items():
            before = base.model(old, qual) if old else None
            change = _required_change(ctx, base, head, before, after)
            if change is not None:
                yield change


def _base_path(ctx: Context, path: str) -> str | None:
    """The file's path at the base: its old path when the change renamed it, None when the change added it."""
    fd = next((f for f in ctx.diff.files if f.new_path == path), None)
    return fd.old_path if fd else path


def _required_change(ctx: Context, base: _Side, head: _Side, before: Model | None, after: Model) -> RequiredChange | None:
    if before is None or before.kind != after.kind:
        return None
    was, now = init_params(base, before), init_params(head, after)
    if was is None or now is None:
        return None
    renamed = _renamed(before, after, partial(_same_type, ctx, (base, before), (head, after)))
    new = tuple(p for p in _newly_required(was, now, renamed) if _declares(after, p))
    return RequiredChange(after, was, now, new, renamed) if new else None


def _newly_required(was: list[Param], now: list[Param], renamed: frozenset[str]) -> Iterator[Param]:
    required_before = {p.name for p in was if p.required}
    return (p for p in now if p.required and p.name not in required_before and p.name not in renamed)


def _declares(model: Model, p: Param) -> bool:
    """The model's own body declares the parameter. One it inherits is reported once, on the class that declares it,
    whose finding lists the calls of its subclasses too."""
    return p.path == model.path and model.line <= p.line <= model.end


def _renamed(before: Model, after: Model, same: _Same) -> frozenset[str]:
    """The new names of fields the change renamed (one gone and one added with the same type), as `field-contract`
    pairs them."""
    gone = [f for name, f in before.fields.items() if name not in after.fields]
    new = [f for name, f in after.fields.items() if name not in before.fields]
    return frozenset(t.name for g in gone if (t := _renamed_to(g, gone, new, same)) is not None)


def construction_sites(ctx: Context, base: _Side, head: _Side, change: RequiredChange) -> list[Site]:
    """The calls, in any file, that build the model or one of its subclasses with every parameter the base required,
    and without one the head requires. Tests last."""
    sites: dict[tuple[str, int], Site] = {}
    for built, before, after in _built(ctx, base, head, change):
        for path in [built.path, *_reader_files(ctx, built)]:
            for site in _sites_in(head, path, built, before, after, change.renamed):
                sites.setdefault((site.path, site.line), site)
    return sorted(sites.values(), key=lambda s: (is_test_path(s.path), s.path, s.line))


def _built(ctx: Context, base: _Side, head: _Side, change: RequiredChange) -> Iterator[tuple[Model, list[Param], list[Param]]]:
    """The model, then each subclass in the repository whose parameters both sides can read."""
    yield change.model, change.before, change.after
    for sub in _subclasses(ctx, head, change.model, set()):
        old = _base_path(ctx, sub.path)
        sub_before = base.model(old, sub.qual) if old else None
        was, now = (init_params(base, sub_before) if sub_before else None), init_params(head, sub)
        if was is not None and now is not None:
            yield sub, was, now


def _subclasses(ctx: Context, head: _Side, model: Model, seen: set[str], depth: int = 0) -> Iterator[Model]:
    if depth >= _MAX_SUBCLASS_DEPTH:
        return
    for e in ctx.hix.incoming.get(model.id, []):
        sub = head.model(ctx.hix.file_of(e.source_id), qual_of(e.source_id)) if e.type == EdgeType.EXTENDS else None
        if sub is not None and sub.id not in seen:
            seen.add(sub.id)
            yield sub
            yield from _subclasses(ctx, head, sub, seen, depth + 1)


def _sites_in(head: _Side, path: str, built: Model, before: list[Param], after: list[Param], renamed: frozenset[str]) -> Iterator[Site]:
    tree = head.tree(path)
    if tree is None:
        return
    cls = built.qual.rsplit(".", 1)[-1]
    names = _class_names(tree, cls)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _builds(node, names, path, built):
            now = missing(node, after)
            lost = tuple(n for n in now or () if n not in renamed)
            if missing(node, before) == () and lost:
                yield Site(path, node.lineno, cls, lost, bool(node.args))


def _builds(call: ast.Call, names: set[str], path: str, built: Model) -> bool:
    """A call of the class by a name the file uses for it, or ``cls(…)`` in the class's own body (a factory)."""
    if _last(call.func) in names:
        return True
    own = path == built.path and built.line <= call.lineno <= built.end
    return own and isinstance(call.func, ast.Name) and call.func.id == "cls"


def _finding(ctx: Context, change: RequiredChange, sites: list[Site]) -> Finding:
    """One finding per model, anchored on the first parameter it now requires."""
    first = change.new[0]
    return Finding(
        rule="required-field",
        severity="error",
        confidence=0.9 if any(not s.positional for s in sites) else 0.8,
        title=_title(change, sites),
        message="These calls build the class without a parameter it now requires: they raise TypeError at run time.",
        path=first.path,
        line=first.line,
        side="RIGHT",
        symbol=change.model.id,
        evidence=[_evidence(ctx, s) for s in sites[:IN_A_REPORT]],
        more=[_evidence(ctx, s) for s in sites[IN_A_REPORT:]],
        facts=_facts(change, sites),
        suggestion="Pass the new field at each of these calls, or give it a default.",
    )


def _title(change: RequiredChange, sites: list[Site]) -> str:
    m = change.model
    what = ", ".join(f"`{p.name}`" for p in change.new[:4]) + (", …" if len(change.new) > 4 else "")
    files = len({s.path for s in sites})
    where = ", ".join(f"{s.path}:{s.line}" for s in sites[:3]) + (", …" if len(sites) > 3 else "")
    return f"{m.kind} `{m.qual}` now requires {what}; {len(sites)} construction(s) in {files} file(s) do not pass it: {where}"


def _evidence(ctx: Context, s: Site) -> Evidence:
    return Evidence(
        s.path,
        s.line,
        f"builds `{s.cls}` without " + ", ".join(f"`{n}`" for n in s.missing),
        ctx.head.line(s.path, s.line).strip()[:160],
        "RIGHT",
        "a call of the class; keyword and positional arguments counted against its __init__",
        ctx.in_diff(s.path, s.line),
    )


def _facts(change: RequiredChange, sites: list[Site]) -> dict[str, object]:
    had = {p.name for p in change.before}
    return {
        "model": change.model.qual,
        "model_kind": change.model.kind,
        "risk": "construction",
        "fields": [{"field": p.name, "change": "default removed" if p.name in had else "added", "line": p.line} for p in change.new],
        "sites": len(sites),
        "site_files": len({s.path for s in sites}),
        "positional_sites": sum(s.positional for s in sites),
    }


# --- Django models: a NOT NULL column with no default, and no migration for it


_DJANGO_BASES = frozenset({"models.Model", "django.db.models.Model"})
_NO_COLUMN = frozenset({"ManyToManyField", "GeneratedField"})
_NULL_SAFE = ("null", "primary_key", "auto_now", "auto_now_add")  # any of these True: no value needed for old rows
_COLUMN_DEFAULTS = frozenset({"default", "db_default"})


@dataclass(frozen=True)
class Column:
    name: str
    line: int
    not_null: bool  # NOT NULL with no default: every existing row needs a value


class _Django:
    """Which classes of one side are concrete Django models: subclasses of ``models.Model``, directly or through the
    repository's own classes, that are not abstract."""

    def __init__(self, side: _Side):
        self.side = side
        self._memo: dict[tuple[str, str], bool] = {}

    def is_model(self, path: str, qual: str, depth: int = 0) -> bool:
        key = (path, qual)
        if key not in self._memo:
            c = self.side.classes(path).get(qual)
            self._memo[key] = False  # a cycle of bases (by name) ends here
            self._memo[key] = c is not None and depth <= _MAX_BASE_DEPTH and self._derives(c, depth)
        return self._memo[key]

    def _derives(self, c: _ClassDef, depth: int) -> bool:
        return any(b in _DJANGO_BASES for b in c.bases) or any(self.is_model(p, q, depth + 1) for p, q in self.side.bases_of(c))

    def columns(self, path: str, qual: str) -> dict[str, Column] | None:
        """The model's own columns, or None when the class is no concrete Django model."""
        c = self.side.classes(path).get(qual)
        if c is None or not self.is_model(path, qual) or _abstract(c.node):
            return None
        return {col.name: col for stmt in c.node.body if (col := _column(stmt)) is not None}


def _abstract(node: ast.ClassDef) -> bool:
    meta = next((s for s in node.body if isinstance(s, ast.ClassDef) and s.name == "Meta"), None)
    return meta is not None and "abstract = True" in ast.unparse(meta)


def _column(stmt: ast.stmt) -> Column | None:
    found = _field_assignment(stmt)
    if found is None:
        return None
    name, call, field_class = found
    no_column = field_class in _NO_COLUMN or field_class.endswith("AutoField")
    safe = any(k.arg in _COLUMN_DEFAULTS for k in call.keywords) or any(_keyword(call, k) is True for k in _NULL_SAFE)
    return Column(name, stmt.lineno, not (no_column or safe))


def _field_assignment(stmt: ast.stmt) -> tuple[str, ast.Call, str] | None:
    """(name, call, field class) of ``name = models.SomeField(…)`` in a model's body."""
    if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)):
        return None
    if not isinstance(stmt.value, ast.Call):
        return None
    field_class = _last(stmt.value.func)
    is_field = field_class.endswith("Field") or field_class in ("ForeignKey", "OneToOneField")
    return (stmt.targets[0].id, stmt.value, field_class) if is_field else None


def django_findings(ctx: Context, base: _Side, head: _Side) -> list[Finding]:
    """A NOT NULL column with no default that a change adds to an existing model (or a column that stops allowing
    null, or loses its default), in an app that keeps migrations, with no migration in the change naming it."""
    bd, hd = _Django(base), _Django(head)
    paths = sorted(p for p in ctx.added_by_file if ctx.head.is_python(p) and _keeps_migrations(ctx, p))
    return [f for path in paths for f in _django_file(ctx, bd, hd, path)]


def _django_file(ctx: Context, bd: _Django, hd: _Django, path: str) -> Iterator[Finding]:
    old = _base_path(ctx, path)
    for qual in hd.side.classes(path):
        after = hd.columns(path, qual)
        before = bd.columns(old, qual) if old and after is not None else None
        unmigrated = _unmigrated(ctx, path, before, after)
        if unmigrated:
            yield _django_finding(ctx, path, qual, unmigrated)


def _unmigrated(ctx: Context, path: str, before: dict[str, Column] | None, after: dict[str, Column] | None) -> list[Column]:
    """Columns NOT NULL with no default at the head and not before (new, or no longer nullable or defaulted), that no
    migration in the change names. None on either side (a new model, or none at all): nothing."""
    if before is None or after is None:
        return []
    return [c for c in after.values() if c.not_null and not _was_not_null(before, c.name) and not _migrated(ctx, path, c.name)]


def _app_dir(path: str) -> str:
    """The Django app a models file belongs to: its folder, or the folder above a ``models`` package
    (``app/models/order.py`` keeps its migrations in ``app/migrations``)."""
    folder = posixpath.dirname(path)
    return posixpath.dirname(folder) if posixpath.basename(folder) == "models" else folder


def _keeps_migrations(ctx: Context, path: str) -> bool:
    return f"{_app_dir(path)}/migrations/__init__.py" in ctx.head.files


def _was_not_null(before: dict[str, Column], name: str) -> bool:
    col = before.get(name)
    return col is not None and col.not_null


def _migrated(ctx: Context, path: str, name: str) -> bool:
    """A migration of the model's app that the change edits names the field."""
    prefix = f"{_app_dir(path)}/migrations/"
    quoted = (f'"{name}"', f"'{name}'")
    return any(any(q in "\n".join(ctx.head.lines(p)) for q in quoted) for p in ctx.added_by_file if p.startswith(prefix))


def _django_finding(ctx: Context, path: str, qual: str, columns: list[Column]) -> Finding:
    names = ", ".join(f"`{c.name}`" for c in columns)
    return Finding(
        rule="required-field",
        severity="warning",
        confidence=0.6,
        title=f"Django model `{qual}` gains NOT NULL column(s) {names} with no default, and this change adds no migration for them",
        message="Rows the table already has need a value for the new column: the migration fails, or makemigrations asks "
        "for a one-off default. Constructing the model does not fail.",
        path=path,
        line=columns[0].line,
        side="RIGHT",
        symbol=f"{path}:{qual}:{NodeKind.CLASS}",
        evidence=[
            Evidence(
                path,
                c.line,
                f"`{c.name}`: NOT NULL, no default",
                ctx.head.line(path, c.line).strip()[:160],
                "RIGHT",
                "a Django model field with no default, null or auto value",
                ctx.in_diff(path, c.line),
            )
            for c in columns
        ],
        facts={
            "model": qual,
            "model_kind": "Django model",
            "risk": "migration",
            "fields": [{"field": c.name, "line": c.line} for c in columns],
        },
        suggestion="Add the migration, with a default for existing rows, or give the field a default or null=True.",
    )


def check_required_fields(ctx: Context) -> list[Finding]:
    base, head = _Side(ctx.base, ctx.bix), _Side(ctx.head, ctx.hix)
    constructions = [
        _finding(ctx, change, sites)
        for change in required_changes(ctx, base, head)
        if (sites := construction_sites(ctx, base, head, change))
    ]
    return constructions + django_findings(ctx, base, head)
