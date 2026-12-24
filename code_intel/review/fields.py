"""Field contracts of data models: a field a change removes, renames or retypes, and the code in other files that
still reads it (rule ``field-contract``).

A field of a dataclass, a pydantic model, an attrs class, a TypedDict, a NamedTuple or an Enum is not a graph node.
The graph links a reader to the class (it imports it, calls it, annotates with it) and never to the field. So the
checks that follow references cannot see ``order.total`` once ``total`` is renamed, and a reviewer reading the diff
sees the class change but not the files that still use the old field. This check reads the class on both sides of
the change, compares its fields, and scans the files that reference the class at the head for the four ways code
uses a field: ``Model(f=...)``, ``Model.F``, ``obj.f`` and ``obj["f"]``.

The first two name the class, so they are certain. The last two could be another object's attribute. They are kept
only when the name is distinctive in the repository (the rule :func:`code_intel.review.checks._text_references`
uses for text matches), and alone they make a warning, not an error.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import chain

from code_intel.constants import BUILTIN_BLOCKLIST, EdgeType, NodeKind
from code_intel.review.checks import _COMMON_NAMES, Context, Index, is_test_path, qual_of
from code_intel.review.model import Evidence, Finding
from code_intel.review.snapshot import Snapshot

# How a class becomes a data model, by kind. Decorators match as written (dotted); bases by their last name, so
# ``pydantic.BaseModel`` and ``BaseModel`` are one. A subclass of a data model in the repository is one of its kind.
_DECORATORS = {
    "dataclass": "dataclass",
    "dataclasses.dataclass": "dataclass",
    "pydantic.dataclasses.dataclass": "dataclass",
    "attr.s": "attrs",
    "attr.attrs": "attrs",
    "attrs.define": "attrs",
    "attr.define": "attrs",
    "define": "attrs",
    "attrs.frozen": "attrs",
    "attr.frozen": "attrs",
    "frozen": "attrs",
    "attrs.mutable": "attrs",
    "mutable": "attrs",
}
_BASES = {
    "BaseModel": "pydantic model",
    "BaseSettings": "pydantic model",
    "TypedDict": "TypedDict",
    "NamedTuple": "NamedTuple",
    "Enum": "Enum",
    "IntEnum": "Enum",
    "StrEnum": "Enum",
    "Flag": "Enum",
    "IntFlag": "Enum",
}
# A subclass inherits a kind its base got from a library base class (a pydantic model's subclass is a model); a
# decorator's kind is not inherited (an undecorated subclass of a dataclass declares no fields).
_INHERITED = frozenset(_BASES.values())
# attrs' old style declares a field by assignment: ``x = attr.ib()``.
_ATTRS_FIELD_CALLS = frozenset({"attr.ib", "attr.attrib", "attrib", "attrs.field"})
_MAX_SITES = 20
# Bases followed from a class to the one that makes it a data model; deeper chains are not followed.
_MAX_BASE_DEPTH = 8


@dataclass(frozen=True)
class Field:
    name: str
    annotation: str  # as written; an Enum member's value
    line: int


@dataclass
class Model:
    """A data-model class on one side of the change."""

    kind: str
    path: str
    qual: str
    line: int
    end: int
    bases: list[str]
    fields: dict[str, Field] = field(default_factory=dict)
    names: set[str] = field(default_factory=set)  # every name the class body binds: fields, methods, properties

    @property
    def id(self) -> str:
        return f"{self.path}:{self.qual}:{NodeKind.CLASS}"


@dataclass(frozen=True)
class FieldChange:
    model: Model  # the head side
    base_path: str
    before: Field
    after: Field | None  # None: removed; another name: renamed; the same name: retyped

    @property
    def what(self) -> str:
        if self.after is None:
            return "removed"
        return "retyped" if self.after.name == self.before.name else "renamed"


@dataclass(frozen=True)
class Read:
    path: str
    line: int
    form: str  # Model(f=…), Model.f, x.f (x typed as the model), .f or ["f"]
    certain: bool  # the use names the class, or a variable the file types as the class


@dataclass(frozen=True)
class _ClassDef:
    """A class as its file defines it, before anything about its bases is resolved."""

    path: str
    qual: str
    node: ast.ClassDef
    bases: tuple[str, ...]
    own_kind: str | None  # from a decorator or a library base class


class _Side:
    """The data models of one side. Each file is parsed once; whether a class is a data model is decided one class at
    a time, through its own bases only, and kept. Deciding it for every class of each base's file, file inside file,
    recursed past Python's limit on a large repository whose classes share a base name."""

    def __init__(self, snap: Snapshot, ix: Index):
        self.snap, self.ix = snap, ix
        self.trees: dict[str, ast.Module | None] = {}
        self._classes: dict[str, dict[str, _ClassDef]] = {}
        self._models: dict[tuple[str, str], Model | None] = {}

    def tree(self, path: str) -> ast.Module | None:
        if path not in self.trees:
            try:
                self.trees[path] = ast.parse("\n".join(self.snap.lines(path)))
            except (SyntaxError, ValueError):
                self.trees[path] = None
        return self.trees[path]

    def classes(self, path: str) -> dict[str, _ClassDef]:
        if path not in self._classes:
            tree = self.tree(path)
            self._classes[path] = {c.qual: c for c in _class_defs(tree.body, path)} if tree else {}
        return self._classes[path]

    def models(self, path: str) -> dict[str, Model]:
        return {qual: m for qual in self.classes(path) if (m := self.model(path, qual)) is not None}

    def model(self, path: str, qual: str, depth: int = 0) -> Model | None:
        """The class as a data model, or None. A chain of bases deeper than _MAX_BASE_DEPTH is not followed."""
        key = (path, qual)
        if key in self._models:
            return self._models[key]
        c = self.classes(path).get(qual)
        if c is None or depth > _MAX_BASE_DEPTH:
            return None
        self._models[key] = None  # a cycle of bases (by name) ends here
        kind = c.own_kind or self._inherited_kind(c, depth)
        self._models[key] = _model(c, kind) if kind else None
        return self._models[key]

    def bases_of(self, c: _ClassDef) -> Iterator[tuple[str, str]]:
        """(path, qual) of each class of this repository that one of *c*'s bases may name: in its own file first,
        then the classes of that name elsewhere."""
        for base in c.bases:
            last = base.rsplit(".", 1)[-1]
            here = [(c.path, last)] if last != c.qual and last in self.classes(c.path) else []
            elsewhere = (
                (n.file_path, qual_of(n.id)) for n in self.ix.by_name.get(last, []) if n.kind == NodeKind.CLASS and n.file_path != c.path
            )
            yield from chain(here, elsewhere)

    def parents(self, c: _ClassDef, depth: int = 0) -> Iterator[Model]:
        """The data models of this repository that *c*'s bases name: in its own file first, then elsewhere."""
        for path, qual in self.bases_of(c):
            m = self.model(path, qual, depth + 1)
            if m is not None:
                yield m

    def _inherited_kind(self, c: _ClassDef, depth: int) -> str | None:
        return next((m.kind for m in self.parents(c, depth) if m.kind in _INHERITED), None)

    def provides(self, model: Model, name: str, depth: int = 0) -> bool:
        """The class still binds *name*, itself or through a base data model of the repository."""
        if name in model.names:
            return True
        c = self.classes(model.path).get(model.qual)
        if c is None or depth >= _MAX_BASE_DEPTH:
            return False
        return any(self.provides(m, name, depth + 1) for m in self.parents(c))


def _dotted(node: ast.expr) -> str:
    while isinstance(node, (ast.Call, ast.Subscript)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return ast.unparse(node) if isinstance(node, (ast.Name, ast.Attribute)) else ""


def _class_defs(body: list[ast.stmt], path: str, prefix: str = "") -> Iterator[_ClassDef]:
    """The classes a module (or a class body) defines, outer before inner, in source order."""
    for node in body:
        if isinstance(node, ast.ClassDef):
            bases = tuple(d for d in map(_dotted, node.bases) if d)
            yield _ClassDef(path, prefix + node.name, node, bases, _own_kind(node, bases))
            yield from _class_defs(node.body, path, prefix + node.name + ".")


def _own_kind(node: ast.ClassDef, bases: tuple[str, ...]) -> str | None:
    by_decorator = (_DECORATORS.get(d) for d in map(_dotted, node.decorator_list))
    by_base = (_BASES.get(b.rsplit(".", 1)[-1]) for b in bases)
    return next((k for k in chain(by_decorator, by_base) if k), None)


def _model(c: _ClassDef, kind: str) -> Model:
    model = Model(kind, c.path, c.qual, c.node.lineno, c.node.end_lineno or c.node.lineno, list(c.bases))
    _read_body(model, c.node)
    return model


def _read_body(model: Model, cls: ast.ClassDef) -> None:
    enum = model.kind == "Enum"
    for stmt in cls.body:
        for name in _bound_names(stmt):
            model.names.add(name)
        found = _enum_member(stmt) if enum else _field(stmt)
        if found is not None:
            model.fields[found.name] = found


def _bound_names(stmt: ast.stmt) -> list[str]:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [stmt.name]
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [getattr(stmt, "target", None)]
    return [t.id for t in targets if isinstance(t, ast.Name)]


def _field(stmt: ast.stmt) -> Field | None:
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        annotation = ast.unparse(stmt.annotation)
        if "ClassVar" in annotation:
            return None
        return Field(stmt.target.id, annotation, stmt.lineno)
    if (
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and isinstance(stmt.value, ast.Call)
        and _dotted(stmt.value.func) in _ATTRS_FIELD_CALLS
    ):
        return Field(stmt.targets[0].id, "", stmt.lineno)
    return None


def _enum_member(stmt: ast.stmt) -> Field | None:
    if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)):
        return None
    name = stmt.targets[0].id
    return None if name.startswith("_") else Field(name, ast.unparse(stmt.value), stmt.lineno)


def field_changes(ctx: Context, base: _Side, head: _Side) -> list[FieldChange]:
    """Each field of a data model on both sides that the change removes, renames or retypes."""
    out: list[FieldChange] = []
    for path in sorted(p for p in ctx.removed_by_file if ctx.base.is_python(p)):
        fd = ctx.diff.by_old().get(path)
        new_path = (fd.new_path if fd else path) or ""
        for qual, before in base.models(path).items():
            after = head.models(new_path).get(qual) if new_path else None
            if after is not None and after.kind == before.kind:
                out += _compare(before, after, head)
    return out


def _compare(before: Model, after: Model, head: _Side) -> list[FieldChange]:
    return _retyped(before, after) + _gone(before, after, head)


def _retyped(before: Model, after: Model) -> list[FieldChange]:
    if after.kind == "Enum":
        return []  # an Enum member's "annotation" is its value: a new value leaves every `Model.MEMBER` use working
    pairs = ((b, after.fields.get(name)) for name, b in before.fields.items())
    return [
        FieldChange(after, before.path, b, a) for b, a in pairs if a is not None and _canonical(a.annotation) != _canonical(b.annotation)
    ]


def _gone(before: Model, after: Model, head: _Side) -> list[FieldChange]:
    """Fields the head no longer binds, each paired with the field it was renamed to when that is clear: a rename
    keeps the type, so one field gone and one added with the same annotation pair up. Two gone of one type cannot be
    paired with any certainty, so they stay removals."""
    gone = [f for name, f in before.fields.items() if name not in after.fields and not head.provides(after, name)]
    new = [f for name, f in after.fields.items() if name not in before.fields]
    return [FieldChange(after, before.path, f, _renamed_to(f, gone, new)) for f in gone]


def _renamed_to(f: Field, gone: list[Field], new: list[Field]) -> Field | None:
    same = [n for n in new if _canonical(n.annotation) == _canonical(f.annotation)]
    twins = [g for g in gone if _canonical(g.annotation) == _canonical(f.annotation)]
    return same[0] if len(same) == len(twins) == 1 else None


# typing's aliases of builtin generics, and the module prefixes a typing name is written with
_TYPING_ALIASES = {"List": "list", "Dict": "dict", "Set": "set", "FrozenSet": "frozenset", "Tuple": "tuple", "Type": "type"}
_TYPING_MODULES = ("typing.", "typing_extensions.", "t.", "te.")
# the parameters that say no more than the bare generic: `list[Any]` is `list`, `tuple[Any, ...]` is `tuple`
# (but `tuple[Any]` is a 1-tuple), `Callable[..., Any]` is `Callable`
_ANY_PARAMS = {
    "list": "Any",
    "set": "Any",
    "frozenset": "Any",
    "type": "Any",
    "dict": "Any,Any",
    "tuple": "Any,Ellipsis",
    "Callable": "Ellipsis,Any",
}


def _canonical(annotation: str) -> str:
    """One spelling per type, so that a new spelling is no retype: ``Optional[X]``, ``Union[X, None]`` and
    ``X | None`` are one; so are ``List[str]`` and ``list[str]``, ``list`` and ``list[Any]``, and a quoted
    annotation and the same unquoted. Typing modernisations rewrite annotations this way without changing a type.
    An annotation that does not parse compares as written, less its spaces."""
    try:
        return _canon(ast.parse(annotation.strip(), mode="eval").body)
    except SyntaxError:
        return "".join(annotation.split())


def _canon(node: ast.expr) -> str:
    if isinstance(node, ast.Constant):
        return _canonical(node.value) if isinstance(node.value, str) else repr(node.value)
    members = _union_members(node)
    if members is not None:
        return "|".join(sorted({_canon(m) for m in members}))
    if isinstance(node, ast.Subscript):
        origin, params = _canon(node.value), ",".join(_canon(a) for a in _args(node))
        return origin if _ANY_PARAMS.get(origin) == params else f"{origin}[{params}]"
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = ast.unparse(node)
        for prefix in _TYPING_MODULES:
            name = name.removeprefix(prefix)
        return _TYPING_ALIASES.get(name, name)
    return ast.unparse(node)


def _args(node: ast.Subscript) -> list[ast.expr]:
    return list(node.slice.elts) if isinstance(node.slice, ast.Tuple) else [node.slice]


def _union_members(node: ast.expr) -> list[ast.expr] | None:
    """The members of a union however it is written, or None when *node* is no union."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return [*(_union_members(node.left) or [node.left]), *(_union_members(node.right) or [node.right])]
    if isinstance(node, ast.Subscript) and _canon(node.value) in ("Optional", "Union"):
        return [*_args(node), ast.Constant(None)] if _canon(node.value) == "Optional" else _args(node)
    return None


def _reader_files(ctx: Context, model: Model) -> list[str]:
    """Files other than the model's own that reference the class (import, call, annotate, subclass) or its
    module, at the head. Tests last."""
    module = f"{model.path}:{model.path.rsplit('/', 1)[-1]}:{NodeKind.FILE}"
    edges = [*ctx.hix.incoming.get(model.id, []), *ctx.hix.incoming.get(module, [])]
    files = {
        ctx.hix.file_of(e.source_id) for e in edges if e.type in (EdgeType.IMPORTS, EdgeType.CALLS, EdgeType.USES_TYPE, EdgeType.EXTENDS)
    }
    files.discard(model.path)
    return sorted((f for f in files if ctx.head.is_python(f)), key=lambda f: (is_test_path(f), f))


def _class_names(tree: ast.Module, cls: str) -> set[str]:
    """The names a file uses for the class: its own name and any ``import … as`` alias of it."""
    names = {cls}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names |= {a.asname for a in node.names if a.name == cls and a.asname}
    return names


def _names_class(ann: ast.expr | None, cls_names: set[str]) -> bool:
    """An annotation that is the class: ``Order``, ``"Order"``, ``Optional[Order]`` or ``Order | None``."""
    if isinstance(ann, ast.Constant):
        return ann.value in cls_names
    if isinstance(ann, ast.Subscript) and _last(ann.value) == "Optional":
        return _names_class(ann.slice, cls_names)
    if isinstance(ann, ast.BinOp):
        return _names_class(ann.left, cls_names) or _names_class(ann.right, cls_names)
    return ann is not None and _last(ann) in cls_names


def _typed_names(tree: ast.Module, cls_names: set[str]) -> set[str]:
    """The variables a file types as the class: an annotated parameter or variable, or one assigned a construction
    (``o = Order(…)``). File-wide, not per scope: one name typed two ways in two functions is rare."""
    return {name for node in ast.walk(tree) for name in _typed_by(node, cls_names)}


def _typed_by(node: ast.AST, cls_names: set[str]) -> list[str]:
    if isinstance(node, ast.arg):
        return _if_class(node.annotation, cls_names, [node.arg])
    if isinstance(node, ast.AnnAssign):
        return _if_class(node.annotation, cls_names, [node.target.id] if isinstance(node.target, ast.Name) else [])
    if isinstance(node, ast.Assign) and _constructs(node.value, cls_names):
        return [t.id for t in node.targets if isinstance(t, ast.Name)]
    return []


def _if_class(annotation: ast.expr | None, cls_names: set[str], names: list[str]) -> list[str]:
    return names if _names_class(annotation, cls_names) else []


def _constructs(value: ast.expr, cls_names: set[str]) -> bool:
    return isinstance(value, ast.Call) and _last(value.func) in cls_names


def _last(node: ast.expr) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _const(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _use(node: ast.AST, name: str) -> tuple[ast.expr, str, int] | None:
    """(the expression a use of field *name* is on, how the use reads, its line), or None when *node* is no use:
    ``X(f=…)``, ``x.f`` or ``x["f"]``. The line is the keyword's, for a construction spread over lines."""
    if isinstance(node, ast.Call):
        kw = next((k for k in node.keywords if k.arg == name), None)
        return (node.func, f"({name}=…)", kw.lineno) if kw else None
    if isinstance(node, ast.Attribute):
        return (node.value, f".{name}", node.lineno) if node.attr == name else None
    if isinstance(node, ast.Subscript):
        return (node.value, f'["{name}"]', node.lineno) if _const(node.slice) == name else None
    return None


def reads(tree: ast.Module, cls_names: set[str], name: str, *, loose: bool) -> Iterator[tuple[int, str, bool]]:
    """(line, form, certain) for each use of field *name* in a module. A use on the class, or on a variable the file
    types as the class, is certain; *loose* also takes ``obj.f`` and ``obj["f"]`` on other objects (never a
    construction: that names the class or is not this field's)."""
    typed = _typed_names(tree, cls_names)
    for node in ast.walk(tree):
        found = _use(node, name)
        if found is None:
            continue
        on, form, line = found
        if _last(on) in cls_names or (isinstance(on, ast.Name) and on.id in typed):
            yield line, _last(on) + form, True
        elif loose and not isinstance(node, ast.Call):
            yield line, form, False


def _distinctive(ctx: Context, model: Model, name: str) -> bool:
    """A name whose bare ``.name`` points at this field and nothing else the repository defines: no symbol of that
    name, and no other class that binds it (``self.name = …``, or a ``name: …`` field)."""
    if len(name) < 4 or name in _COMMON_NAMES or name in BUILTIN_BLOCKLIST or ctx.hix.by_name.get(name):
        return False
    binds = re.compile(rf"\bself\.{re.escape(name)}\s*(?::[^=\n]*)?=(?!=)|^ {{4}}{re.escape(name)}\s*:", re.MULTILINE)
    return not any(
        _binds_outside(ctx.head.lines(path), binds, model if path == model.path else None)
        for path in ctx.head.files
        if ctx.head.is_python(path)
    )


def _binds_outside(lines: list[str], binds: re.Pattern[str], model: Model | None) -> bool:
    """*binds* matches a line of the file outside *model*'s own class body."""
    text = "\n".join(lines)
    for m in binds.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        if model is None or not model.line <= line <= model.end:
            return True
    return False


def readers(ctx: Context, head: _Side, change: FieldChange) -> list[Read]:
    """The uses of the old field in other files at the head. A retyped field's uses on lines the change rewrote
    were updated with it, so only the untouched ones count."""
    model, name = change.model, change.before.name
    cls = model.qual.rsplit(".", 1)[-1]
    loose = model.kind != "Enum" and _distinctive(ctx, model, name)  # an Enum's members are read only through it
    out: list[Read] = []
    for path in _reader_files(ctx, model):
        tree = head.tree(path)
        if tree is None:
            continue
        seen: set[int] = set()
        found = reads(tree, _class_names(tree, cls), name, loose=loose)
        # in line order, and one use per line: the one that names the class when there are two
        for line, form, certain in sorted(found, key=lambda r: (r[0], not r[2])):
            if line in seen or (change.what == "retyped" and ctx.in_diff(path, line)):
                continue
            seen.add(line)
            out.append(Read(path, line, form, certain))
    return out


def _what(change: FieldChange) -> str:
    after = change.after
    if after is None:
        return "removed"
    if change.what == "renamed":
        return f"renamed to `{after.name}`"
    return f"retyped `{change.before.annotation}` → `{after.annotation}`"


def _title(changes: list[tuple[FieldChange, list[Read]]]) -> str:
    model = changes[0][0].model
    sites = [r for _, found in changes for r in found]
    files = len({r.path for r in sites})
    where = ", ".join(f"{r.path}:{r.line}" for r in sites[:3]) + (", …" if len(sites) > 3 else "")
    if len(changes) == 1:
        change = changes[0][0]
        verb = "still read it as before" if change.what == "retyped" else f"still use `{change.before.name}`"
        return f"{model.kind} field `{model.qual}.{change.before.name}` {_what(change)}; {len(sites)} use(s) in {files} other file(s) {verb}: {where}"
    what = ", ".join(f"`{c.before.name}` {_what(c)}" for c, _ in changes[:4]) + (", …" if len(changes) > 4 else "")
    return f"{model.kind} `{model.qual}`: {len(changes)} fields changed ({what}); {len(sites)} use(s) in {files} other file(s) still expect them: {where}"


def _evidence(ctx: Context, change: FieldChange, s: Read) -> Evidence:
    return Evidence(
        s.path,
        s.line,
        f"uses `{change.before.name}` as {s.form}",
        ctx.head.line(s.path, s.line).strip()[:160],
        "RIGHT",
        "field use on the class or a variable typed as it" if s.certain else "field use by a distinctive name",
        ctx.in_diff(s.path, s.line),
    )


def _finding(ctx: Context, changes: list[tuple[FieldChange, list[Read]]]) -> Finding:
    """One finding per model, since the review keeps one per (rule, symbol) and the symbol is the model: every changed
    field with uses is named in it. An error when a removed or renamed field has a use that names the class, else a
    warning (a retyped field's uses may already handle the new type). Anchored on the first breaking change's line:
    the head's, or the base's when the field is gone."""
    broken = [(c, found) for c, found in changes if c.what != "retyped"]
    first = (broken or changes)[0][0]
    path, line, side = _anchor(first)
    message, suggestion = _ADVICE[bool(broken)]
    sites = [(c, r) for c, found in changes for r in found]
    return Finding(
        rule="field-contract",
        severity=_severity(broken),
        confidence=max(_CONFIDENCE[c.what != "retyped", any(r.certain for r in found)] for c, found in changes),
        title=_title(changes),
        message=message,
        path=path,
        line=line,
        side=side,
        symbol=first.model.id,
        evidence=[_evidence(ctx, c, r) for c, r in sites[:_MAX_SITES]],
        facts=_facts(changes),
        suggestion=suggestion,
    )


def _severity(broken: list[tuple[FieldChange, list[Read]]]) -> str:
    """An error when a removed or renamed field has a use that names the class, else a warning."""
    return "error" if any(r.certain for _, found in broken for r in found) else "warning"


def _anchor(change: FieldChange) -> tuple[str, int, str]:
    """The changed field's line: the head's, or the base's when the field is gone."""
    after = change.after
    return (change.model.path, after.line, "RIGHT") if after else (change.base_path, change.before.line, "LEFT")


# (broken, a use names the class) -> confidence. A retyped field's uses may already handle the new type.
_CONFIDENCE = {(True, True): 0.9, (True, False): 0.6, (False, True): 0.5, (False, False): 0.5}
# broken -> (message, suggestion)
_ADVICE = {
    True: (
        "These uses still expect the old field: they fail at run time (AttributeError, KeyError or TypeError).",
        "Update these uses, or keep the old field readable (a property or an alias) until they move.",
    ),
    False: ("These uses were not changed with the field: check that they handle the new type.", "Check each use against the new type."),
}


def _facts(changes: list[tuple[FieldChange, list[Read]]]) -> dict[str, object]:
    model = changes[0][0].model
    sites = [r for _, found in changes for r in found]
    return {
        "model": model.qual,
        "model_kind": model.kind,
        "fields": [_field_facts(c, found) for c, found in changes],
        "uses": len(sites),
        "use_files": len({r.path for r in sites}),
        "certain_uses": sum(r.certain for r in sites),
    }


def _field_facts(change: FieldChange, sites: list[Read]) -> dict[str, object]:
    after = change.after
    renamed = {"new_name": after.name} if after is not None and change.what == "renamed" else {}
    return {
        "field": change.before.name,
        "change": change.what,
        "before": change.before.annotation,
        "after": after.annotation if after else None,
        **renamed,
        "uses": len(sites),
        "certain_uses": sum(r.certain for r in sites),
    }


def check_field_contracts(ctx: Context) -> list[Finding]:
    base, head = _Side(ctx.base, ctx.bix), _Side(ctx.head, ctx.hix)
    by_model: dict[str, list[tuple[FieldChange, list[Read]]]] = {}
    for change in sorted(field_changes(ctx, base, head), key=lambda c: (c.model.id, c.before.line)):
        found = readers(ctx, head, change)
        if found:
            by_model.setdefault(change.model.id, []).append((change, found))
    return [_finding(ctx, changes) for changes in by_model.values()]
