"""Who reads a field of TypeScript or JavaScript code, and who sets it, to what (docs/concepts.md: `READS`, `WRITES`).

The tracer walks the code and knows the type of ``x`` in ``x.count``. Here each place that takes or sets a field is noted, and one link is made for
each function and field, with all its lines. A field is found by the type that declares it, never by its name alone: ``x.count`` on a value without
a known type has no link.
"""

from __future__ import annotations

import weakref
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import joined_places, without_the_name
from code_intel.models import Edge
from pipeline.ts_fields import EXTERNAL_LITERAL, alias_of, is_static, one_line
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_scopes import member_key

if TYPE_CHECKING:
    from pipeline.languages.ts_calls import ClassInfo, _Walker

TIER = "field"
_TRANSPARENT = frozenset({"as_expression", "satisfies_expression", "parenthesized_expression", "non_null_expression"})


@dataclass
class _Uses:
    """What one function does with one field."""

    lines: dict[int, float] = field(default_factory=dict)  # each with how sure it is
    named: set[int] = field(default_factory=set)  # those of them where the field's name stands
    values: list[tuple[int, str]] = field(default_factory=list)


#: Beside the type that a type parameter extends, where a value of it can be more than that, and declare a name itself.
MORE = ("unknown", "more")
OWN = (
    "own"  # with the names that a value may have of its own, whatever the type that is asked for says of them, or with all that it has not
)


class FieldUses:
    """The uses of fields in one file, noted while it is walked."""

    def __init__(self, walker: _Walker) -> None:
        self.walker: _Walker = weakref.proxy(walker)  # it holds this: no circle, or every tree of the build stays in memory
        self.graph = walker.tr.graph
        self.found: dict[tuple[str, str, EdgeType], _Uses] = {}

    # -- which field -----------------------------------------------------------------------------------------------------

    def named(self, ty: Any, name: str) -> dict[str, float]:
        """The fields that ``x.name`` can mean for an ``x`` of this type, each with how sure that is."""
        return self.of_any([ty], name)

    def of_any(self, types: list[Any], name: str) -> dict[str, float]:
        """The fields of a name that a value has where one of these types is asked for, as by the overloads of a function. Certain is only one
        that nothing else can be meant instead of: no type that cannot be read, and none that is written in place, ``{ count: number }``,
        and is no symbol."""
        each = [meant for ty in types if (meant := self._meant(ty, name)) is not None]
        sure = set.intersection(*(always for always, _ in each)) if each else set()
        return {field: 1.0 if field in sure else MAY_RUN for field in sorted({field for _, found in each for field in found})}

    def _meant(self, ty: Any, name: str, *, or_more: bool = False) -> tuple[set[str], set[str]] | None:
        """The fields that a name means in each value of a type, both of ``A & B`` where both have it, and all that it can mean, as in ``A | B``.
        None where the type surely has no such name. *or_more*: a value of it can be more than that, see `MORE`."""
        if ty is None or ty[0] in ("unknown", "package"):
            return set(), set()
        if ty[0] == OWN:
            return (set(), set()) if (name in ty[1]) == (len(ty) == 2) else None
        if ty[0] == "one of":  # one of them without the name keeps it from being certain
            each = [self._meant(option, name, or_more=MORE in ty[1]) or (set(), set()) for option in ty[1] if option != MORE]
            return set.intersection(*(always for always, _ in each)), {field for _, found in each for field in found}
        if ty[0] == "obj" and len(ty) > 3:  # ``form = { count: 1 }`` where the first value has said what ``form`` is
            return self._meant(ty[3], name)
        if ty[0] not in ("class", "static"):
            return None
        tr, info, static = self.walker.tr, ty[1].side(ty[0]), ty[0] == "static"
        ways = tr._ways(info, name)
        if ways is None:  # a part of it cannot be read, and may have the name
            described = (
                {
                    field
                    for way in (tr._ways(info, name, known=True) or [])
                    if way[-1].described
                    if (field := self._declared(way[-1], name, static=static)) is not None
                }
                if tr.has_described_fields(info)
                else set()
            )
            return set(), described
        if not ways:
            return None
        found = {self._declared(way[-1], name, static=static) for way in ways}
        # The only one there is can be no other, also where it is that of ``A`` in ``Base & (A | B)``: code reads it of an ``A``.
        # Not so where the value can be more than its type says, and declare the name itself.
        always = (
            found if len(found) == 1 and not or_more else {self._declared(holder, name, static=static) for holder in tr.in_each(info, name)}
        )
        return {field for field in always if field is not None}, {field for field in found if field is not None}

    def _declared(self, info: ClassInfo, name: str, *, static: bool = False) -> str | None:
        """The field that a type itself declares by a name, looked up once for each: most reads of a file are of the same few fields."""
        if (name, static) not in info.declared:
            # A part without a name of its own, ``type Seat = Readonly<{ no: number }> & ...``, has the fields of the type that it is written in.
            owner = info.name or (alias_of(info.typed[name]) if name in info.typed else "")
            path = info.node_id.rsplit(":", 1)[0] if info.node_id is not None else f"{info.module.path}:{owner}"
            field = _field(self.graph, path, name, static=static) if owner else None
            info.declared[name, static] = field.id if field is not None else None
        return info.declared[name, static]

    def _of_a_named_value(self, obj: Any, name: str, *, called: bool) -> dict[str, float]:
        """An enum member or a key declared by the object that a package was given."""
        tr, module = self.walker.tr, self.walker.m
        if name not in tr.named_value_keys:
            return {}
        obj = root = unwrap_expression(obj)
        while root is not None and root.type == "member_expression":
            root = root.child_by_field_name("object")
        if root is None or root.type != "identifier" or self.walker.lookup(member_key(root)) is not None:
            return {}
        if (binding := tr.bind_reference(module, obj)) is None:
            return {}
        at, key = binding[1], binding[2]
        symbol = at.decls.get(key)
        if symbol is None:
            return {}
        id_ = f"{symbol.rsplit(':', 1)[0]}.{name}:{NodeKind.FIELD}"
        field = self.graph.get_node(id_)
        if field is None or ((field.metadata or {}).get("typescript") or {}).get(EXTERNAL_LITERAL):
            return {}
        if symbol.endswith(f":{NodeKind.ENUM}"):
            return {id_: 1.0}
        if called or not symbol.endswith(f":{NodeKind.CONSTANT}"):
            return {}
        if tr.flow(at, key, at.tree.root_node) or tr.flow(module, member_key(root), module.tree.root_node):
            return {}
        return {id_: MAY_RUN}  # The package may expose the described key or a member of its own.

    # -- where it is used --------------------------------------------------------------------------------------------------

    def member(self, node: Any, obj: Any, name: str, *, called: bool = False) -> None:
        """``x.count`` and ``x["count"]``. An expression always stands in something, the program at last."""
        ty = self.walker.infer(obj)
        fields = self.named(ty, name) or self._of_a_named_value(obj, name, called=called)
        if (
            not fields
            and not called
            and name in self.walker.tr.described_keys
            and obj.type == "member_expression"
            and member_key(obj.child_by_field_name("property")) == "shape"
            and (owner := self.walker.description_at(obj.child_by_field_name("object"))) is not None
            and "shape" not in owner.fields
            and (id_ := owner.declared.get((name, False))) is not None
        ):
            fields = {id_: MAY_RUN}
        if not fields and obj.type == "this":
            fields = self.of_any(self.walker.said_of_this(obj), name)
        whole, around = node, node.parent
        while around.type in _TRANSPARENT:
            whole, around = around, around.parent
        kind = around.type
        if kind in ("assignment_expression", "augmented_assignment_expression") and around.child_by_field_name("left") == whole:
            if kind == "augmented_assignment_expression":
                self._read(fields, node, obj, name, called)
            value = around if kind == "augmented_assignment_expression" else around.child_by_field_name("right")
            self.note(fields, node, EdgeType.WRITES, self._written(value))
        elif kind == "update_expression":
            self._read(fields, node, obj, name, called)
            self.note(fields, node, EdgeType.WRITES, self._written(around))
        elif kind == "unary_expression" and member_key(around.child_by_field_name("operator")) == "delete":
            self.note(fields, node, EdgeType.WRITES, self._written(around))
        elif kind in ("array_pattern", "object_pattern", "rest_pattern", "pair_pattern", "assignment_pattern") or (
            kind == "for_in_statement" and around.child_by_field_name("left") == whole
        ):  # ``[a.size] = sizes``: what it is set to stands elsewhere
            self.note(fields, node, EdgeType.WRITES)
        else:
            self._read(fields, node, obj, name, called)

    def _read(self, fields: dict[str, float], key: Any, value: Any, name: str, called: bool = False) -> None:
        if not fields and value is not None:
            fields = self.walker.possible_result_fields(value, name, called=called)
        self.note(fields, key, EdgeType.READS)

    def taken(self, key: Any, ty: Any, name: str, value: Any = None) -> None:
        """``const { count } = till``, and a parameter ``({ count }: Till)``."""
        self._read(self.named(ty, name), key, value, name)

    def literal(self, node: Any) -> None:
        """``{ count: 4 }`` where a type is written for the place it stands in sets the fields of that type."""
        pairs = [c for c in node.named_children if c.type in ("pair", "shorthand_property_identifier")]
        types = self.walker.said_of(node) if pairs else []
        for part in pairs if types else ():
            key = part.child_by_field_name("key") if part.type == "pair" else part
            if key is None or key.type == "computed_property_name":
                continue
            self.note(
                self.of_any(types, member_key(key)),
                key,
                EdgeType.WRITES,
                self._written(part.child_by_field_name("value") if part.type == "pair" else part),
            )

    def properties(self, tag: Any, types: list[Any]) -> None:
        """``<Item name={x} open />`` sets the fields of what the component gets."""
        for part in tag.named_children if types else ():
            name = part.named_children[0] if part.type == "jsx_attribute" else None
            if name is None or name.type != "property_identifier":
                continue
            value = part.named_children[1] if len(part.named_children) > 1 else None
            inner = (
                next((c for c in value.named_children if c.type != "comment"), None)
                if value is not None and value.type == "jsx_expression"
                else value
            )
            self.note(self.of_any(types, member_key(name)), name, EdgeType.WRITES, self._written(inner) if inner is not None else "true")

    def made(self, node: Any, info: ClassInfo | None, arguments: list[Any]) -> None:
        """``new Till(4)`` where the constructor makes a field of its parameter, ``constructor(private count: number)``."""
        at = info
        seen: set[ClassInfo] = set()
        while at is not None and at not in seen and "constructor" not in at.functions:
            seen.add(at)
            at = self.walker.tr.base_of(at)
        if at is None or any(a.type == "spread_element" for a in arguments):
            return
        functions = [f for f in at.functions.get("constructor", ()) if f.type == "method_definition"]
        parameters = functions[-1].child_by_field_name("parameters") if functions else None
        given = [p for p in parameters.named_children if p.type != "comment"] if parameters is not None else []
        for parameter, argument in zip(given, arguments, strict=False):
            pattern = parameter.child_by_field_name("pattern")
            if pattern is not None and any(
                c.type in ("accessibility_modifier", "readonly", "override_modifier") for c in parameter.children
            ):
                id_ = self._declared(at, member_key(pattern))
                self.note({id_: 1.0} if id_ is not None else {}, argument, EdgeType.WRITES, self._written(argument), named=False)

    def _written(self, node: Any) -> str:
        return one_line(node, self.walker.m.source)

    def note(self, fields: dict[str, float], place: Any, kind: EdgeType, value: str = "", *, named: bool = True) -> None:
        for id_, sure in fields.items():
            line = self.walker.line_of(place)
            use = self.found.setdefault((self.walker.owner(line), id_, kind), _Uses())
            use.lines[line] = max(sure, use.lines.get(line, 0.0))
            if named:
                use.named.add(line)
            if value:
                use.values.append((line, value))

    # -- the links -----------------------------------------------------------------------------------------------------------

    def edges(self) -> Iterator[Edge]:
        for (user, id_, kind), use in self.found.items():
            metadata: dict[str, Any] = {"lines": sorted(use.lines), "resolution_tier": TIER, "language": "typescript"}
            surest = max(use.lines.values())
            if min(use.lines.values()) < surest:  # the link is as sure as its surest line, and one that is less sure says so itself
                metadata["places"] = joined_places(((line, None, sure) for line, sure in use.lines.items()), below=surest)
            metadata |= without_the_name((line, None) for line in use.lines.keys() - use.named)
            if use.values:
                metadata["values"] = [list(each) for each in dict.fromkeys(sorted(use.values))]
            yield Edge(source_id=user, target_id=id_, type=kind, confidence=surest, metadata=metadata)


def _field(graph: Any, path: str, name: str, *, static: bool) -> Any:
    """A class can have a static field and one of its objects' with the same name."""
    found = (graph.get_node(f"{path}.{name}{end}:{NodeKind.FIELD}") for end in ("", "#2"))
    return next(
        (node for node in found if node is not None and is_static(node) == static), None
    )  # ``Cat.name`` is what the class is called


def set_anew(tr: Any, classes: Iterable[tuple[str, Any]]) -> Iterator[Edge]:
    """A field that a class declares anew sets the one above it: ``rate = 4`` in a class below ``Till``."""
    sides = [(class_id, side) for class_id, info in classes if info is not None for side in (info, info.itself) if side is not None]
    for class_id, info in sides:
        base, static = tr.base_of(info), info.whose is not None
        for name in info.fields if base is not None else ():
            own = _field(tr.graph, class_id.rsplit(":", 1)[0], name, static=static)
            above = next((k for k in tr._chain(base, name) if name in k.fields), None) if own is not None else None
            path = above.node_id.rsplit(":", 1)[0] if above is not None and above.node_id is not None else ""
            target = _field(tr.graph, path, name, static=static) if path else None
            if own is not None and target is not None:
                lines: dict[str, Any] = {"lines": [own.start_line], "resolution_tier": TIER, "language": "typescript"}
                if default := (own.metadata or {}).get("default"):
                    lines["values"] = [[own.start_line, default]]
                yield Edge(source_id=own.id, target_id=target.id, type=EdgeType.WRITES, confidence=1.0, metadata=lines)
