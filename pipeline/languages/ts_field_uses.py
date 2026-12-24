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
from code_intel.models import Edge
from pipeline.ts_fields import is_static, one_line
from pipeline.ts_scopes import member_key

if TYPE_CHECKING:
    from pipeline.languages.ts_calls import ClassInfo, _Walker

TIER = "field"
_TRANSPARENT = frozenset({"as_expression", "satisfies_expression", "parenthesized_expression", "non_null_expression"})


@dataclass
class _Uses:
    """What one function does with one field."""

    lines: dict[int, float] = field(default_factory=dict)  # each with how sure it is
    values: list[tuple[int, str]] = field(default_factory=list)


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
        """The fields of a name that a value has where one of these types is asked for, as by the overloads of a function. Certain is only the
        one that nothing else can be meant instead of: no type that cannot be read, and none that is written in place, ``{ count: number }``,
        and is no symbol."""
        meant = {field for ty in types for field in self._meant(ty, name)}
        sure = 1.0 if len(meant) == 1 and all(ty is None or ty[0] != "one of" for ty in types) else MAY_RUN
        return dict.fromkeys(sorted(filter(None, meant)), sure)

    def _meant(self, ty: Any, name: str) -> list[str | None]:
        """Each declaration of a name in a type, None for one that is no symbol or not known: several in ``A & (B | C)``."""
        if ty is None or ty[0] in ("unknown", "package"):
            return [None]
        if ty[0] == "one of":
            return [field for option in ty[1] for field in self._meant(option, name)]
        ways = self.walker.tr._ways(ty[1], name) if ty[0] in ("class", "static") else []
        if ways is None:  # a part of it cannot be read, and may have the name
            return [None]
        # A part without a name of its own, ``type Seat = Readonly<{ no: number }> & ...``, has the fields of the type that it is part of.
        holders = [way[-1] if way[-1].name else ty[1] for way in ways]
        return [self._declared(holder, name, static=ty[0] == "static") for holder in holders]

    def _declared(self, info: ClassInfo, name: str, *, static: bool = False) -> str | None:
        """A class can have a static field and one of its objects' with the same name."""
        path = info.node_id.rsplit(":", 1)[0] if info.node_id is not None else f"{info.module.path}:{info.name}"
        fields = [
            node for end in ("", "#2") if info.name and (node := self.graph.get_node(f"{path}.{name}{end}:{NodeKind.FIELD}")) is not None
        ]
        return next((node.id for node in fields if is_static(node) == static), None)  # ``Cat.name`` is what the class is called

    def _of_an_enum(self, obj: Any, name: str) -> dict[str, float]:
        """``Kind.Big``."""
        if obj is None or obj.type not in ("identifier", "member_expression") or self.walker.lookup(one_line(obj)) is not None:
            return {}
        b = self.walker.tr.bind_reference(self.walker.m, obj)
        symbol = b[1].decls.get(b[2]) if b is not None else None
        if symbol is None or not symbol.endswith(f":{NodeKind.ENUM}"):
            return {}
        id_ = f"{symbol.rsplit(':', 1)[0]}.{name}:{NodeKind.FIELD}"
        return {id_: 1.0} if self.graph.get_node(id_) is not None else {}

    # -- where it is used --------------------------------------------------------------------------------------------------

    def member(self, node: Any, obj: Any, name: str) -> None:
        """``x.count`` and ``x["count"]``. An expression always stands in something, the program at last."""
        ty = self.walker.infer(obj)
        if obj.type == "this" and ty is not None and ty[0] == "class" and _is_the_class(obj):
            ty = ("static", ty[1])
        fields = self.named(ty, name) or self._of_an_enum(obj, name)
        if not fields and obj.type == "this":
            fields = self.of_any(self.walker.said_of_this(obj), name)
        if not fields:
            return
        whole, around = node, node.parent
        while around.type in _TRANSPARENT:
            whole, around = around, around.parent
        kind = around.type
        if kind in ("assignment_expression", "augmented_assignment_expression") and around.child_by_field_name("left") == whole:
            if kind == "augmented_assignment_expression":
                self.note(fields, node, EdgeType.READS)
            value = around if kind == "augmented_assignment_expression" else around.child_by_field_name("right")
            self.note(fields, node, EdgeType.WRITES, one_line(value))
        elif kind == "update_expression":
            self.note(fields, node, EdgeType.READS)
            self.note(fields, node, EdgeType.WRITES, one_line(around))
        elif kind == "unary_expression" and one_line(around.child_by_field_name("operator")) == "delete":
            self.note(fields, node, EdgeType.WRITES, one_line(around))
        elif kind in ("array_pattern", "object_pattern", "rest_pattern", "pair_pattern", "assignment_pattern") or (
            kind == "for_in_statement" and around.child_by_field_name("left") == whole
        ):  # ``[a.size] = sizes``: what it is set to stands elsewhere
            self.note(fields, node, EdgeType.WRITES)
        else:
            self.note(fields, node, EdgeType.READS)

    def taken(self, key: Any, ty: Any, name: str) -> None:
        """``const { count } = till``, and a parameter ``({ count }: Till)``."""
        self.note(self.named(ty, name), key, EdgeType.READS)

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
                one_line(part.child_by_field_name("value") if part.type == "pair" else part),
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
            self.note(self.of_any(types, member_key(name)), name, EdgeType.WRITES, one_line(inner) if inner is not None else "true")

    def made(self, node: Any, info: ClassInfo | None, arguments: list[Any]) -> None:
        """``new Till(4)`` where the constructor makes a field of its parameter, ``constructor(private count: number)``."""
        at, seen = info, set[int]()
        while at is not None and id(at) not in seen and "constructor" not in at.functions:
            seen.add(id(at))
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
                id_ = self._declared(at, one_line(pattern))
                self.note({id_: 1.0} if id_ is not None else {}, argument, EdgeType.WRITES, one_line(argument))

    def note(self, fields: dict[str, float], place: Any, kind: EdgeType, value: str = "") -> None:
        for id_, sure in fields.items():
            line = self.walker.line_of(place)
            use = self.found.setdefault((self.walker.owner(line), id_, kind), _Uses())
            use.lines[line] = max(sure, use.lines.get(line, 0.0))
            if value:
                use.values.append((line, value))

    # -- the links -----------------------------------------------------------------------------------------------------------

    def edges(self) -> Iterator[Edge]:
        for (user, id_, kind), use in self.found.items():
            metadata: dict[str, Any] = {"lines": sorted(use.lines), "resolution_tier": TIER, "language": "typescript"}
            surest = max(use.lines.values())
            if unsure := sorted(line for line, sure in use.lines.items() if sure < surest):
                metadata["possible"] = unsure  # the link is as sure as its surest line, and these are less
            if use.values:
                metadata["values"] = [list(each) for each in dict.fromkeys(sorted(use.values))]
            yield Edge(source_id=user, target_id=id_, type=kind, confidence=surest, metadata=metadata)


def _is_the_class(this: Any) -> bool:
    """Whether ``this`` stands in a static method, a static field or a ``static {}`` block: there it is the class, and no object of it."""
    node = this.parent
    while node is not None and node.type not in ("function_declaration", "function_expression", "generator_function", "program"):
        if node.type == "class_static_block":
            return True
        if node.type in ("method_definition", "public_field_definition", "field_definition"):
            return any(c.type == "static" for c in node.children)
        node = node.parent
    return False


def set_anew(tr: Any, classes: Iterable[tuple[str, Any]]) -> Iterator[Edge]:
    """A field that a class declares anew sets the one above it: ``rate = 4`` in a class below ``Till``."""
    for class_id, info in classes:
        base = tr.base_of(info) if info is not None else None
        if info is None or base is None:
            continue
        for name in info.fields:
            own = tr.graph.get_node(f"{class_id.rsplit(':', 1)[0]}.{name}:{NodeKind.FIELD}")
            above = next((k for k in tr._chain(base, name) if name in k.fields), None) if own is not None else None
            path = above.node_id.rsplit(":", 1)[0] if above is not None and above.node_id is not None else ""
            target = f"{path}.{name}:{NodeKind.FIELD}"
            if own is not None and path and tr.graph.get_node(target) is not None:
                lines: dict[str, Any] = {"lines": [own.start_line], "resolution_tier": TIER, "language": "typescript"}
                if default := (own.metadata or {}).get("default"):
                    lines["values"] = [[own.start_line, default]]
                yield Edge(source_id=own.id, target_id=target, type=EdgeType.WRITES, confidence=1.0, metadata=lines)
