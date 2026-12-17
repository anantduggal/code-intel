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
from code_intel.review.checks import _COMMON_NAMES, Context, Index, is_test_path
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


class _Side:
    """The data models of one side, parsed once per file, with bases resolved through the repository."""

    def __init__(self, snap: Snapshot, ix: Index):
        self.snap, self.ix = snap, ix
        self._files: dict[str, dict[str, Model]] = {}
        self.trees: dict[str, ast.Module | None] = {}

    def tree(self, path: str) -> ast.Module | None:
        if path not in self.trees:
            try:
                self.trees[path] = ast.parse("\n".join(self.snap.lines(path)))
            except (SyntaxError, ValueError):
                self.trees[path] = None
        return self.trees[path]

    def models(self, path: str) -> dict[str, Model]:
        if path not in self._files:
            self._files[path] = {}  # filled as the file is read: a base earlier in it resolves; a cycle ends here
            tree = self.tree(path)
            if tree is not None:
                _collect(tree.body, path, self, self._files[path])
        return self._files[path]

    def kind_by_base(self, base: str, path: str) -> str | None:
        """The kind a base class gives: a known library base, or a data model of this repository."""
        last = base.rsplit(".", 1)[-1]
        if last in _BASES:
            return _BASES[last]
        here = [self._files.get(path, {}).get(last)]
        elsewhere = (
            self.models(n.file_path).get(last) for n in self.ix.by_name.get(last, []) if n.kind == NodeKind.CLASS and n.file_path != path
        )  # read lazily: the first one decides
        return next((m.kind for m in chain(here, elsewhere) if m is not None and m.kind in _INHERITED), None)

    def provides(self, model: Model, name: str, depth: int = 0) -> bool:
        """The class still binds *name*, itself or through a base data model of the repository."""
        if name in model.names:
            return True
        for base in model.bases if depth < 5 else []:
            last = base.rsplit(".", 1)[-1]
            for n in self.ix.by_name.get(last, []):
                parent = self.models(n.file_path).get(last) if n.kind == NodeKind.CLASS else None
                if parent is not None and self.provides(parent, name, depth + 1):
                    return True
        return False


def _dotted(node: ast.expr) -> str:
    while isinstance(node, (ast.Call, ast.Subscript)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return ast.unparse(node) if isinstance(node, (ast.Name, ast.Attribute)) else ""


def _collect(body: list[ast.stmt], path: str, side: _Side, out: dict[str, Model], prefix: str = "") -> None:
    """Add to *out* the data models a module (or a class body) defines, outer before inner, in source order."""
    for node in body:
        if not isinstance(node, ast.ClassDef):
            continue
        qual = prefix + node.name
        bases = [_dotted(b) for b in node.bases if _dotted(b)]
        kind = _kind(node, bases, path, side)
        if kind:
            out[qual] = Model(kind, path, qual, node.lineno, node.end_lineno or node.lineno, bases)
            _read_body(out[qual], node)
        _collect(node.body, path, side, out, qual + ".")


def _kind(node: ast.ClassDef, bases: list[str], path: str, side: _Side) -> str | None:
    by_decorator = (_DECORATORS.get(d) for d in map(_dotted, node.decorator_list))
    by_base = (side.kind_by_base(b, path) for b in bases)
    return next((k for k in chain(by_decorator, by_base) if k), None)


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
    for path in sorted(p for p in ctx.removed_by_file if p.endswith(".py")):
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
    return [FieldChange(after, before.path, b, a) for b, a in pairs if a is not None and _norm(a.annotation) != _norm(b.annotation)]


def _gone(before: Model, after: Model, head: _Side) -> list[FieldChange]:
    """Fields the head no longer binds, each paired with the field it was renamed to when that is clear: a rename
    keeps the type, so one field gone and one added with the same annotation pair up. Two gone of one type cannot be
    paired with any certainty, so they stay removals."""
    gone = [f for name, f in before.fields.items() if name not in after.fields and not head.provides(after, name)]
    new = [f for name, f in after.fields.items() if name not in before.fields]
    return [FieldChange(after, before.path, f, _renamed_to(f, gone, new)) for f in gone]


def _renamed_to(f: Field, gone: list[Field], new: list[Field]) -> Field | None:
    same = [n for n in new if n.annotation == f.annotation]
    twins = [g for g in gone if g.annotation == f.annotation]
    return same[0] if len(same) == len(twins) == 1 else None


def _norm(annotation: str) -> str:
    return "".join(annotation.split())


def _reader_files(ctx: Context, model: Model) -> list[str]:
    """Files other than the model's own that reference the class (import, call, annotate, subclass) or its
    module, at the head. Tests last."""
    module = f"{model.path}:{model.path.rsplit('/', 1)[-1]}:{NodeKind.FILE}"
    edges = [*ctx.hix.incoming.get(model.id, []), *ctx.hix.incoming.get(module, [])]
    files = {
        ctx.hix.file_of(e.source_id) for e in edges if e.type in (EdgeType.IMPORTS, EdgeType.CALLS, EdgeType.USES_TYPE, EdgeType.EXTENDS)
    }
    files.discard(model.path)
    return sorted((f for f in files if f.endswith(".py")), key=lambda f: (is_test_path(f), f))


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
    typed: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and _names_class(node.annotation, cls_names):
            typed.add(node.arg)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            typed |= {node.target.id} if _names_class(node.annotation, cls_names) else set()
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and _last(node.value.func) in cls_names:
            typed |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    return typed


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
        if path.endswith(".py")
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


def _title(change: FieldChange, sites: list[Read]) -> str:
    model, f = change.model, change.before
    what = f"renamed to `{change.after.name}`" if change.what == "renamed" and change.after else change.what
    if change.what == "retyped" and change.after:
        what = f"retyped `{f.annotation}` → `{change.after.annotation}`"
    files = len({s.path for s in sites})
    where = ", ".join(f"{s.path}:{s.line}" for s in sites[:3]) + (", …" if len(sites) > 3 else "")
    verb = "still read it as before" if change.what == "retyped" else f"still use `{f.name}`"
    return f"{model.kind} field `{model.qual}.{f.name}` {what}; {len(sites)} use(s) in {files} other file(s) {verb}: {where}"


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


def _finding(ctx: Context, change: FieldChange, sites: list[Read]) -> Finding:
    """Removed or renamed: an error when a use names the class, else a warning. Retyped: a warning, since the
    uses may already handle the new type. Anchored on the changed field line: the head's, or the base's when the
    field is gone."""
    certain = any(s.certain for s in sites)
    broken = change.what != "retyped"
    after = change.after
    path, line, side = (change.model.path, after.line, "RIGHT") if after else (change.base_path, change.before.line, "LEFT")
    message, suggestion = _ADVICE[broken]
    return Finding(
        rule="field-contract",
        severity="error" if broken and certain else "warning",
        confidence=_CONFIDENCE[broken, certain],
        title=_title(change, sites),
        message=message,
        path=path,
        line=line,
        side=side,
        symbol=change.model.id,
        evidence=[_evidence(ctx, change, s) for s in sites[:_MAX_SITES]],
        facts=_facts(change, sites),
        suggestion=suggestion.format(name=change.before.name),
    )


# (broken, a use names the class) -> confidence. A retyped field's uses may already handle the new type.
_CONFIDENCE = {(True, True): 0.9, (True, False): 0.6, (False, True): 0.5, (False, False): 0.5}
# broken -> (message, suggestion)
_ADVICE = {
    True: (
        "These uses still expect the old field: they fail at run time (AttributeError, KeyError or TypeError).",
        "Update these uses, or keep `{name}` readable (a property or an alias) until they move.",
    ),
    False: ("These uses were not changed with the field: check that they handle the new type.", "Check each use against the new type."),
}


def _facts(change: FieldChange, sites: list[Read]) -> dict[str, object]:
    after = change.after
    renamed = {"new_name": after.name} if after is not None and change.what == "renamed" else {}
    return {
        "field": change.before.name,
        "model": change.model.qual,
        "model_kind": change.model.kind,
        "change": change.what,
        "before": change.before.annotation,
        "after": after.annotation if after else None,
        **renamed,
        "uses": len(sites),
        "use_files": len({s.path for s in sites}),
        "certain_uses": sum(s.certain for s in sites),
    }


def check_field_contracts(ctx: Context) -> list[Finding]:
    base, head = _Side(ctx.base, ctx.bix), _Side(ctx.head, ctx.hix)
    findings: list[Finding] = []
    for change in field_changes(ctx, base, head):
        sites = readers(ctx, head, change)
        if sites:
            findings.append(_finding(ctx, change, sites))
    return findings
