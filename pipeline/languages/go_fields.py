"""Go's struct fields, constants and package variables as symbols, and who reads and sets them.

Whose field `x.count` is follows from the type of `x`, through embedded types as in Go (Go spec, "Selectors"); one of another
module, or of a struct without a name, is no symbol. The graph keeps one link for a function, a symbol and a kind, so each
says all its lines.
"""

from __future__ import annotations

from collections import defaultdict
from itertools import chain
from typing import TYPE_CHECKING

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import joined_places
from code_intel.models import Edge, Node
from pipeline.languages.engine import text
from pipeline.languages.go_build import meant
from pipeline.languages.go_parse import part
from pipeline.languages.go_types import EitherOf, GoType, StructOf, TypeRef, embedded_name, repeated

if TYPE_CHECKING:
    from collections.abc import Callable

    from tree_sitter import Node as SyntaxNode

    from pipeline.languages.go import GoFile, _CallWalker


_LONGEST = 400  # characters of a declaration or a value
MEMBER_TIER = "field"  # `resolution_tier` of the links to fields, constants and package variables
_SELECTED = {"selector_expression": ("operand", "field"), "qualified_type": ("package", "name")}
Name = tuple[str, str, str]  # the package, the type ("" for a constant or a variable) and the name


class Members:
    """The fields, constants and package variables of a module: the node and the build_condition of each declaration."""

    def __init__(self) -> None:
        self.declared: dict[Name, list[tuple[str, str]]] = defaultdict(list)

    def struct(self, spec: SyntaxNode, source: bytes, gf: GoFile, type_id: str, type_key: str, add: Callable[[Node], str]) -> None:
        """The fields of a type that is declared as a struct."""
        shape = spec.child_by_field_name("type")
        for body in shape.named_children if shape is not None and shape.type == "struct_type" else ():
            for decl in body.named_children:
                if decl.type != "field_declaration":
                    continue
                written = decl.child_by_field_name("type")
                names = [text(n, source) for n in decl.children_by_field_name("name")] or [embedded_name(written, source)]
                for name in names:
                    if name != "_":
                        at = f"{type_id.rsplit(':', 1)[0]}.{name}"
                        # `owner`, no DEFINES link: fields are no members to those who walk these
                        made = _symbol(at, NodeKind.FIELD, name, decl, source, gf, {"owner": type_id}, type=written)
                        self.declared[gf.package.import_path, type_key, name].append((add(made), gf.condition))

    def value(self, name: str, spec: SyntaxNode, source: bytes, gf: GoFile, value: SyntaxNode | None, add: Callable[[Node], str]) -> None:
        """A constant, or a variable, of the package."""
        given = repeated(spec) if spec.type == "const_spec" else spec
        made = _symbol(
            f"{gf.path}:{name}", NodeKind.CONSTANT, name, spec, source, gf, {}, type=given.child_by_field_name("type"), default=value
        )
        self.declared[gf.package.import_path, "", name].append((add(made), gf.condition))


def _symbol(
    at: str, kind: NodeKind, name: str, decl: SyntaxNode, source: bytes, gf: GoFile, more: dict[str, str], **said: SyntaxNode | None
) -> Node:
    owner = at.rsplit(":", 1)[1]
    metadata = more | {key: _short(n, source) for key, n in said.items() if n is not None}
    return Node(
        id=f"{at}:{kind}",
        name=name,
        kind=kind,
        file_path=gf.path,
        start_line=decl.start_point[0] + 1,
        end_line=decl.end_point[0] + 1,
        qualified_name=f"{gf.package.import_path}:{owner}",
        is_test=gf.is_test,
        source=_short(decl, source),
        # no verdict: a field that nobody reads can be what the program writes out, a constant one of a row (`iota`)
        metadata={"language": "go", "exported": name[:1].isupper(), "dead_code_roots": False, **metadata},
    )


def _short(n: SyntaxNode, source: bytes) -> str:
    """The text on one line."""
    return " ".join(text(n, source).split())[:_LONGEST]


class Uses:
    """Who reads and sets the members of a module in one file, seen by the walker that visits it."""

    def __init__(self, walker: _CallWalker) -> None:
        self.w, self.p = walker, walker.p
        # (user, node, kind) -> how sure it is at each place (the column is None where the name is not written), and what is put into it there
        self._found: dict[tuple[str, str, EdgeType], tuple[dict[tuple[int, int | None], float], set[tuple[int, str]]]] = {}

    def visit(self, n: SyntaxNode, user: str) -> None:
        # the grammar reads `c.handlers[i](x)` as a conversion to a type with a type argument
        if n.type in _SELECTED:
            if (member := self.member(n)) is not None:
                self._used(n, member, user)
        elif n.type in ("identifier", "type_identifier"):
            if (member := self._value(n)) is not None:
                self._used(n, member, user)
        elif n.type == "composite_literal":
            self._literal(self.w.type_of(n.child_by_field_name("type")), n.child_by_field_name("body"), user)

    def converted(self, value: SyntaxNode, to: GoType | None, user: str) -> None:
        """`Box(o)` puts what a struct of another type holds into each field of `Box`, and names none of them. Those of `type Box Other` are the
        fields of `Other`, so nothing gets into them that was not there."""
        shape, box, held = self.p.underlying(to), self.p.unaliased(to), self.p.unaliased(self.w.infer(value))
        if value.type != "nil" and isinstance(shape, StructOf) and isinstance(box, TypeRef) and held != box:
            for name, _type in shape.fields:
                if (member := self._field(box, name)) is not None and member != self._field(held, name):
                    self._say(user, member, EdgeType.WRITES, value, None, value=value, sure=held is not None)

    def give(self) -> None:
        """Add the links of the file."""
        for (user, target, kind), (places, values) in self._found.items():
            surest, lines = max(places.values()), sorted({line for line, _column in places})
            says = {"values": [list(value) for value in sorted(values)]} if values else {}
            where = {
                "source_line": lines[0],
                "lines": lines,
                "places": joined_places(((*at, sure) for at, sure in places.items()), below=surest),
            }
            metadata = {**where, "language": "go", "resolution_tier": MEMBER_TIER, **says}
            self.w.graph.add_edge(Edge(source_id=user, target_id=target, type=kind, confidence=surest, metadata=metadata))

    # -- which one is meant

    def member(self, n: SyntaxNode) -> Name | None:
        """The member that `x.name` or `pkg.Name` means."""
        ipath, name = self.w._qualified(n)
        if ipath:
            return self._known((ipath, "", name))
        operand, field = _SELECTED[n.type]
        return self._field(self.w.infer(n.child_by_field_name(operand)), text(n.child_by_field_name(field), self.w.src))

    def _field(self, t: GoType | None, name: str) -> Name | None:
        t = self.p.unaliased(t)
        outer = t.embedded if isinstance(t, StructOf) else (t,)  # one without a name has no field of its own that is a symbol
        inner = (e for one in outer if isinstance(one, TypeRef) for e in self.p._embedded_in(one))
        for each in chain(outer, inner):
            shape = self.p.underlying(each)
            shapes = shape.types if isinstance(shape, EitherOf) else (shape,)
            if any(isinstance(x, StructOf) and name in dict(x.fields) for x in shapes):
                return self._declared(each, name)
        return None

    def _declared(self, t: GoType | None, name: str) -> Name | None:
        """The type that writes the field down: `type Copy Till` has the fields of `Till`."""
        seen: set[TypeRef] = set()
        while isinstance(t, TypeRef) and t not in seen:
            if known := self._known((t.pkg, t.name, name)):
                return known
            seen.add(t)
            info = self.p._info(t)
            t = info.underlying if info is not None else None
        return None

    def _value(self, n: SyntaxNode) -> Name | None:
        name = text(n, self.w.src)
        return self._known((self.w.gf.home(name), "", name)) if self.w.scopes.get(name) is None else None

    def _known(self, member: Name) -> Name | None:
        return member if member in self.p.members.declared else None

    # -- what is done with it

    def _used(self, n: SyntaxNode, member: Name, user: str) -> None:
        reads = EdgeType.READS if member[1] else EdgeType.REFERENCES
        written, how = self._written(n)
        if written is None:
            return self._say(user, member, reads, n, _word(n))
        if how != "=":  # `+=`, `++` and `&` take the value as well
            self._say(user, member, reads, n, _word(n))
        self._say(user, member, EdgeType.WRITES, n, _word(n), value=written, sure=how != "&")

    def _written(self, n: SyntaxNode) -> tuple[SyntaxNode | None, str]:
        """What is put into a member at this place, and how; None where it is only read. What is put into an entry of it, or into
        a struct without a name inside it, is put into the member."""
        at, up = n, n.parent
        while up is not None and (
            up.type == "parenthesized_expression"
            or (up.type == "index_expression" and up.child_by_field_name("operand") == at)
            or (up.type == "selector_expression" and self._inside(up))
        ):
            at, up = up, up.parent
        if up is None:
            return None, ""
        if up.type in ("inc_statement", "dec_statement"):
            return up, "++"
        if up.type == "unary_expression" and up.children[0].type == "&":
            return up, "&"
        if up.type != "expression_list" or up.parent is None or up.parent.child_by_field_name("left") != up:
            return None, ""
        if up.parent.type not in ("assignment_statement", "range_clause", "receive_statement"):
            return None, ""
        operator = up.parent.child_by_field_name("operator")
        how = text(operator, self.w.src) if operator is not None else "="
        right = up.parent.child_by_field_name("right")
        if how != "=" or at != n or right is None:  # the whole of it says more than its right side
            return up.parent, how if at == n else "entry"
        values = right.named_children if right.type == "expression_list" else [right]
        place = [c.start_byte for c in up.named_children].index(at.start_byte)
        return values[place] if len(values) == len(up.named_children) else values[0], how

    def _inside(self, n: SyntaxNode) -> bool:
        """Whether `x.a.b` selects from a struct without a name, so that `b` is no symbol: then it belongs to `a`."""
        owner = self.p.unaliased(self.w.infer(n.child_by_field_name("operand")))
        return isinstance(owner, StructOf) and text(n.child_by_field_name("field"), self.w.src) in dict(owner.fields)

    def _literal(self, t: GoType | None, body: SyntaxNode | None, user: str) -> None:
        """`Till{count: 4}` and `Till{4}`; those inside a list or a table leave out their type."""
        shape = self.p.underlying(t)
        elements = [e for e in body.named_children if e.type != "comment"] if body is not None else []
        for i, element in enumerate(elements):
            key = element.child_by_field_name("key") if element.type == "keyed_element" else None
            value = _inner(part(element, "value") if key is not None else element)
            if isinstance(shape, StructOf):
                name = text(key, self.w.src) if key is not None else shape.fields[i][0] if i < len(shape.fields) else ""
                if (member := self._field(t, name)) is not None:  # of an embedded type, too, since Go 1.27
                    self._say(user, member, EdgeType.WRITES, value, _inner(key) if key is not None else None, value=value)
                inner = self.p.member_type(t, name, self.w.gf) if isinstance(t, TypeRef) else dict(shape.fields).get(name)
            else:
                inner = getattr(shape, "elem", None)
                if key is not None and _inner(key).type == "identifier":  # which the walk leaves out, as a field's name
                    self.visit(_inner(key), user)
            if value.type == "literal_value":
                self._literal(inner, value, user)

    def _say(
        self,
        user: str,
        member: Name,
        kind: EdgeType,
        n: SyntaxNode,
        word: SyntaxNode | None,
        value: SyntaxNode | None = None,
        sure: bool = True,
    ) -> None:
        """``word``: the name as it is written there; None where the place says it, as in `Till{4}`."""
        declared = self.p.members.declared[member]
        alone, possible = meant(self.w.gf.condition, tuple(condition for _node, condition in declared), self.w.gf.release)
        line, column = self.w.place(word) if word is not None else (n.start_point[0] + 1, None)
        certain = 1.0 if sure and alone is not None and not self._elsewhere_another(member, len(possible)) else MAY_RUN
        for i in (alone,) if alone is not None else possible:
            places, values = self._found.setdefault((user, declared[i][0], kind), ({}, set()))
            places[line, column] = max(places.get((line, column), 0.0), certain)
            if value is not None:
                values.add((line, _short(value, self.w.src)))

    def _elsewhere_another(self, member: Name, with_it: int) -> bool:
        """Whether the name is something else, a method or a field of what is embedded, in a build that has this file too. A build where the
        type has nothing of that name does not compile the line, so it takes nothing away."""
        package, (path, owner, name) = self.p._packages.get(member[0]), member
        if package is None or not owner or len(package.declared.get(owner, ())) <= with_it:
            return False
        return sum(each.found for each in self.p.select(TypeRef(path, owner), name, self.w.gf)) > 1


def _word(n: SyntaxNode) -> SyntaxNode:
    """The name that `x.name` ends in; a plain one is it itself."""
    return part(n, _SELECTED[n.type][1]) if n.type in _SELECTED else n


def _inner(n: SyntaxNode) -> SyntaxNode:
    return n.named_children[0] if n.type == "literal_element" and n.named_children else n
