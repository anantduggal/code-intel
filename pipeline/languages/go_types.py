"""Go types as the call tracer needs them: what a value's methods, fields, elements and results are.

A pointer reads as what it points to, since Go selects through it, and a basic type as None: it has no methods. ``error``
is the one builtin type that has one.
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from collections.abc import Callable, Container, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from code_intel.constants import NodeKind
from pipeline.languages.engine import text
from pipeline.languages.go_parse import own_type_parameters, type_param_nodes

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.go import GoFile

GO_BASIC_TYPES = frozenset(
    "bool byte complex64 complex128 error float32 float64 int int8 int16 int32 int64 rune string uint uint8 "
    "uint16 uint32 uint64 uintptr any comparable".split()
)
_PLAIN = GO_BASIC_TYPES - {"error", "any", "comparable"}  # the interfaces among them can hold a value of another type


TYPE_PARAMETER = "type parameter"  # stands where the import path of a TypeRef does


@dataclass(frozen=True)
class TypeRef:
    """A type with a name, of the module or not."""

    pkg: str  # import path
    name: str
    args: tuple[GoType | None, ...] = field(default=(), compare=False)  # of a generic type: Option[Cart]
    keys: tuple[str, ...] = field(default=(), compare=False)  # their text in a signature, see type_key

    @property
    def written(self) -> str:
        """The import path and the name as in the source: a function's own type has more behind a "#"."""
        return f"{self.pkg}.{self.name.partition('#')[0]}"


@dataclass(frozen=True)
class ParamOf:
    """The type parameter at a position of the generic function or type that a signature or a field belongs to."""

    index: int


@dataclass(frozen=True)
class ListOf:
    """A slice, array, map or channel. ``key`` is what a range gives first: a map's key, what a channel carries."""

    elem: GoType | None
    key: GoType | None = None
    plain: bool = field(default=False, compare=False)  # what it holds is of a type of Go itself (`[]string`): not followed, but known


@dataclass(frozen=True)
class FuncOf:
    results: tuple[GoType | None, ...] = ()
    params: tuple[GoType | None, ...] = ()
    variadic: bool = False
    # of a generic function or method, one per type parameter of its own: what its constraint says it is made of (`~[]E`), if anything
    type_params: tuple[GoType | None, ...] = ()
    plain: bool = field(default=False, compare=False)  # each result without a type here is of a type of Go itself, see ListOf


@dataclass(frozen=True)
class StructOf:
    fields: tuple[tuple[str, GoType | None], ...] = ()  # an embedded type is a field of its own name too
    embedded: tuple[TypeRef, ...] = ()
    plain: frozenset[str] = field(default=frozenset(), compare=False)  # the fields of a type of Go itself, see ListOf
    embeds_unknown: bool = field(default=False, compare=False)  # beside ``embedded``: a type of a package that nobody can name


@dataclass(frozen=True)
class InterfaceOf:
    """An interface written in place, without a name: ``x.(interface{ Close() error })``."""

    methods: tuple[tuple[str, FuncOf, tuple[str, str]], ...] = ()  # its own: name, type and signature
    embedded: tuple[GoType, ...] = ()
    node_ids: tuple[str, ...] = field(default=(), compare=False)  # of its methods here: the same interface may be written elsewhere


Signature = tuple[str, str]  # the parameters and the results of a method, see signature()
ERROR = TypeRef("", "error")
ERROR_METHODS = {"Error": ("()", "(string)")}  # Go spec, "Errors": name -> signature


@dataclass(frozen=True)
class EitherOf:
    """What a name is when its declarations for different builds give it different types."""

    types: tuple[GoType, ...]


GoType = TypeRef | ParamOf | ListOf | FuncOf | StructOf | InterfaceOf | EitherOf
LocalType = Callable[[str], tuple[GoType | None] | None]  # the type a local name means, or None: not a local


def in_place_id(gf: GoFile, method, source: bytes) -> str:
    """The node of a method of an interface without a name: known by the declaration of the file in which that is written,
    and by its turn there. By its line it would be another one after each edit above it."""
    start = method.parent.start_point  # the value of a variable is parsed again on its own, as standing where it does
    if start not in gf.in_place:
        gf.in_place.update(_interfaces_of(method.parent, source))
    return f"{gf.path}:interface#{gf.in_place[start]}.{text(method.child_by_field_name('name'), source)}:{NodeKind.METHOD}"


def _interfaces_of(node, source: bytes) -> Iterator[tuple[tuple[int, int], str]]:
    """Where each interface with methods begins in the file of ``node``, and its name: `run-1`, `Handler-Level-2`."""
    while node.parent is not None:
        node = node.parent
    turns: Counter[str] = Counter()
    open_nodes = [(each, "") for each in reversed(node.named_children) if b"interface" in source[each.start_byte : each.end_byte]]
    while open_nodes:
        each, declared = open_nodes.pop()
        if not declared and (name := each.child_by_field_name("name")) is not None:
            receiver = each.child_by_field_name("receiver")
            of = re.search(r"([^\W\d]\w*)\s*(?:\[.*\]\s*)?,?\s*\)$", text(receiver, source), re.DOTALL) if receiver is not None else None
            declared = f"{of[1]}-{text(name, source)}" if of else text(name, source)
        if each.type == "interface_type" and any(c.type == "method_elem" for c in each.named_children):
            turns[declared] += 1
            yield each.start_point, f"{declared}-{turns[declared]}"
        open_nodes += [(child, declared) for child in reversed(each.named_children)]


def substitute(t: GoType | None, args: Sequence[GoType | None], keys: Sequence[str] = ()) -> GoType | None:
    """``t`` with each type parameter replaced by its argument, or by None when that is not known; ``keys``: their text."""

    def each(types: tuple[GoType | None, ...]) -> tuple[GoType | None, ...]:
        return tuple(substitute(x, args, keys) for x in types)

    if isinstance(t, ParamOf):
        return args[t.index] if t.index < len(args) else None
    if isinstance(t, TypeRef):
        return replace(t, args=each(t.args), keys=tuple(filled(k, keys) for k in t.keys)) if t.args else t
    if isinstance(t, ListOf):
        return ListOf(substitute(t.elem, args, keys), substitute(t.key, args, keys), t.plain)
    if isinstance(t, FuncOf):
        results = each(t.results)
        plain = t.plain and all(now is not None or was is None for was, now in zip(t.results, results, strict=True))
        return replace(t, results=results, params=each(t.params), type_params=each(t.type_params), plain=plain)
    if isinstance(t, EitherOf):
        return EitherOf(tuple(x for x in each(t.types) if x is not None))
    if isinstance(t, StructOf):
        embedded = tuple(e for e in each(t.embedded) if isinstance(e, TypeRef))
        return StructOf(tuple((name, substitute(x, args, keys)) for name, x in t.fields), embedded, t.plain, t.embeds_unknown)
    if isinstance(t, InterfaceOf):
        methods = tuple((name, replace(m, results=each(m.results), params=each(m.params)), key) for name, m, key in t.methods)
        return InterfaceOf(methods, tuple(e for e in each(t.embedded) if isinstance(e, TypeRef)), t.node_ids)
    return t


def agreed(a: GoType | None, b: GoType | None) -> GoType | None:
    """What two declarations of one name for different builds say together."""
    if isinstance(a, ListOf) and isinstance(b, ListOf):
        return ListOf(agreed(a.elem, b.elem), agreed(a.key, b.key), a.plain and b.plain)
    if isinstance(a, StructOf) and isinstance(b, StructOf):
        fields = dict(b.fields) | {name: agreed(t, dict(b.fields).get(name, t)) for name, t in a.fields}
        plain = frozenset(name for name in fields if all(name in x.plain or name not in dict(x.fields) for x in (a, b)))
        embedded = tuple(dict.fromkeys((*a.embedded, *b.embedded)))
        return StructOf(tuple(fields.items()), embedded, plain, a.embeds_unknown or b.embeds_unknown)
    if isinstance(a, FuncOf) and isinstance(b, FuncOf) and len(a.results) == len(b.results) and a.type_params == b.type_params:
        params = tuple(map(agreed, a.params, b.params)) if len(a.params) == len(b.params) else ()
        results, plain = tuple(map(agreed, a.results, b.results)), a.plain and b.plain and a.results == b.results
        return replace(a, results=results, params=params, variadic=a.variadic and b.variadic, plain=plain)
    if a == b and (not isinstance(a, InterfaceOf) or not isinstance(b, InterfaceOf) or a.node_ids == b.node_ids):
        return a
    named = (TypeRef, InterfaceOf, EitherOf)
    if isinstance(a, named) and isinstance(b, named):
        each = [t for x in (a, b) for t in (x.types if isinstance(x, EitherOf) else (x,))]
        return EitherOf(tuple({(t, t.node_ids if isinstance(t, InterfaceOf) else ()): t for t in each}.values()))
    return None


def in_each_build(t: GoType | None, made_of: Callable[[GoType | None], GoType | None]) -> list[GoType | None]:
    """What a type is in one build or another: what ``made_of`` makes of it and, where that differs between builds, of each of those.

    Two names may stand for each other, each on another system. So a name is not asked again on the way from itself, whatever its type
    arguments are by then: they can grow with every turn."""
    out: list[GoType | None] = []
    asked: set[TypeRef] = set()
    todo: list[tuple[GoType | None, frozenset[tuple[str, str]]]] = [(t, frozenset())]
    while todo:
        t, way = todo.pop()
        if isinstance(t, TypeRef):
            if t in asked or (t.pkg, t.name) in way:
                continue
            asked.add(t)
            way |= {(t.pkg, t.name)}
        found = made_of(t)
        if isinstance(found, EitherOf):
            todo += [(each, way) for each in reversed(found.types)]
        else:
            out.append(found)
    return out


def names_around(node, source: bytes) -> dict[str, Node]:
    """The type names declared around a node inside its top-level declaration, each with the node that declares it, the
    innermost first: type parameters, and the types declared before it in the blocks that hold it."""
    out: dict[str, Node] = {}
    while node is not None and node.type != "source_file":
        if node.type in _DECLARATIONS:
            for name, _constraint in type_param_nodes(node, source):
                out.setdefault(text(name, source), name)
        before = None
        if node.parent is not None and node.parent.type != "source_file":
            before = node if node.type in ("type_spec", "type_alias") else node.prev_named_sibling
        while before is not None:
            decl = before
            while decl.type == "labeled_statement":  # `L: type T struct{}`
                decl = decl.named_children[-1]
            specs = decl.named_children if decl.type == "type_declaration" else [decl]
            for name in (s.child_by_field_name("name") for s in reversed(specs) if s.type in ("type_spec", "type_alias")):
                out.setdefault(text(name, source), name)
            before = before.prev_named_sibling
        node = node.parent
    return out


def type_bounds(decl, source: bytes, gf: GoFile) -> tuple[GoType | None, ...]:
    """What the type parameters of a declaration must satisfy, one per parameter."""
    return tuple(read_type(constraint, source, gf, within=decl) for _name, constraint in type_param_nodes(decl, source))


TYPE_ALIASES = {"any": "interface { }", "byte": "uint8", "rune": "int32"}


def numbered_params(node, source: bytes) -> dict[str, str]:
    """The type parameters of the declarations around a node, each as `$` and its position."""
    of: dict[str, str] = {}
    while node is not None:
        for i, (name, _constraint) in enumerate(type_param_nodes(node, source) if node.type in _DECLARATIONS else ()):
            of.setdefault(text(name, source), f"${i}")
        node = node.parent
    return of


def signature(decl, source: bytes, gf: GoFile) -> tuple[str, str]:
    """The parameter and result types of a method, as the compiler compares them: without names, and each named
    type with its package, so that `Save(o *Order)` in package store is `Save(*store.Order)` elsewhere. A type parameter
    is `$` and its position. A method with a small first letter belongs to its package, so that comes first (Go spec,
    "Uniqueness of identifiers"); `=` marks a name that is none of a type."""
    if gf.dot_imports:
        gf = gf.inside(names_around(decl, source))
    of = numbered_params(decl, source)
    name = text(decl.child_by_field_name("name"), source)
    params, results = _function_key(decl, source, gf, of)
    if decl.type == "method_declaration" and (own := own_type_parameters(decl, source)):  # no interface asks for such a method
        params = f"[{len(own)}] {params}"
    return params if name[:1].isupper() else f"={gf.package.import_path}.{name} {params}", results


def _function_key(node, source: bytes, gf: GoFile, of: Mapping[str, str]) -> tuple[str, str]:
    params, result = node.child_by_field_name("parameters"), node.child_by_field_name("result")
    returned = type_key(result, source, gf, of) if result is not None else "()"
    return type_key(params, source, gf, of), returned if result is None or result.type == "parameter_list" else f"({returned})"


_POSITION = re.compile(r"\$(\d+)(?![\d.])")
UNKNOWN = "?"  # stands in a signature for a type, or the length of an array, that could be any


def filled(key: str, args: Sequence[str] | None) -> str:
    """The text of a type with the arguments for its type parameters; None: they stay."""
    return key if args is None else _POSITION.sub(lambda m: args[int(m[1])] if int(m[1]) < len(args) else UNKNOWN, key)


_TOKEN = re.compile(r"\.\.\.|[^\s(),*\[\]]+|\S")  # of a signature


def instances(asked: Sequence[tuple[str, str]], given: Sequence[tuple[str, str]]) -> bool:
    """Whether some choice of type arguments makes each two signatures the same."""
    if asked == given:
        return True
    written = f"{asked}{given}"
    if "$" not in written and UNKNOWN not in written:
        return False
    a, b = ([_TOKEN.findall(" ".join(key)) for key in keys] for keys in (asked, given))
    of_a: dict[str, list[str]] = {}
    of_b: dict[str, list[str]] = {}
    return all(_same(x, y, of_a, of_b) for x, y in zip(a, b, strict=True))


def _same(a: list[str], b: list[str], of_a: dict[str, list[str]], of_b: dict[str, list[str]]) -> bool:
    i = j = 0
    while i < len(a) and j < len(b):
        if UNKNOWN in (a[i], b[j]):
            both = _type_at(a, i), _type_at(b, j)
            if not all(both):
                return False
            i, j = i + len(both[0]), j + len(both[1])
            continue
        if a[i][0] == "$":
            chosen = _type_at(b, j)
            before = of_a.setdefault(a[i], chosen)
            i, j = i + 1, j + len(chosen)
        elif b[j][0] == "$":
            chosen = _type_at(a, i)
            before = of_b.setdefault(b[j], chosen)
            i, j = i + len(chosen), j + 1
        else:
            before = chosen = [a[i]]
            if a[i] != b[j]:
                return False
            i, j = i + 1, j + 1
        if not chosen or (before != chosen and not {"$", UNKNOWN} & {token[0] for token in (*before, *chosen)}):
            return False
    return i == len(a) and j == len(b)


def _type_at(tokens: list[str], start: int) -> list[str]:
    """The type that begins at a token of a signature; none where there is no type, or a variadic parameter."""
    depth, end = 0, start
    while end < len(tokens) and (depth or tokens[end] not in ("...", ",", ";", ")", "]", "}")):
        depth += (tokens[end] in ("(", "[", "{")) - (tokens[end] in (")", "]", "}"))
        end += 1
    return tokens[start:end]


def type_arguments(said: str, start: int) -> tuple[list[str], int]:
    """The types up to the bracket that closes a list of type arguments, and where the text goes on."""
    args, depth, at = [], 0, start
    for m in re.compile(r"[(\[\])]|,").finditer(said, start):
        if depth == 0 and m[0] in ",]":
            args.append(said[at : m.start()].strip())
            at = m.end()
            if m[0] == "]":
                break
        depth += (m[0] in "([") - (m[0] in ")]")
    return args, at


def type_key(node, source: bytes, gf: GoFile, of: Mapping[str, str]) -> str:
    """The text of a type expression that is the same wherever the same type is written; ``of``: the type parameters."""
    if node.type == "type_identifier":
        name = text(node, source)
        if name in of:
            return of[name]
        if name in gf.own_keys:
            return gf.own_keys[name]
        return TYPE_ALIASES.get(name, name) if name in GO_BASIC_TYPES - gf.package.hides else f"{gf.home(name)}.{name}"
    if node.type == "qualified_type":
        alias = text(node.child_by_field_name("package"), source)
        return f"{gf.imports.get(alias, alias)}.{text(node.child_by_field_name('name'), source)}"
    if node.type == "parameter_list":
        types: list[str] = []
        for pd in node.named_children:
            tnode = pd.child_by_field_name("type")
            if tnode is not None:
                dots = "..." if pd.type == "variadic_parameter_declaration" else ""
                types += [dots + type_key(tnode, source, gf, of)] * max(1, len(pd.children_by_field_name("name")))
        return f"({','.join(types)})"
    if node.type == "parenthesized_type":
        return type_key(node.named_children[0], source, gf, of)
    if node.type == "function_type":
        return " ".join(("func", *_function_key(node, source, gf, of)))
    if node.type == "array_type":
        element = type_key(node.child_by_field_name("element"), source, gf, of)
        return f"[ {array_length(text(node.child_by_field_name('length'), source))} ] {element}"
    if node.type == "channel_type":
        return _channel_key(node, source, gf, of)
    if node.type == "struct_type":
        return _struct_key(node, source, gf, of)
    if node.type == "interface_type":
        members = [m for m in node.named_children if m.type != "comment"]
        if any(m.type != "method_elem" for m in members):  # what it embeds is declared elsewhere
            return UNKNOWN
        methods = sorted(text(m.child_by_field_name("name"), source) + "".join(signature(m, source, gf)) for m in members)
        return f"interface {{ {''.join(f'{m} ; ' for m in methods)}}}"
    parts = [type_key(c, source, gf, of) for c in node.children if c.type != "comment"]
    return " ".join(parts) if parts else text(node, source)


def _channel_key(node, source: bytes, gf: GoFile, of: Mapping[str, str], words: str = "") -> str:
    """An arrow belongs to the leftmost `chan` possible (Go spec, "Channel types"): the grammar reads `chan<- chan T` as
    `chan (<-chan T)`."""
    words = words or "".join(text(c, source) for c in node.children if not c.is_named)
    value = node.child_by_field_name("value")
    if words == "chan" and value.type == "channel_type" and value.children[0].type == "<-":
        return f"chan<- {_channel_key(value, source, gf, of, 'chan')}"
    return f"{words} {type_key(value, source, gf, of)}"


def array_length(written: str) -> str:
    """The length of an array as a number: one that a constant gives is not known here."""
    digits = written.replace("_", "")
    try:
        return str(int(digits, 8 if digits.isdigit() and digits[0] == "0" else 0))
    except ValueError:
        return UNKNOWN


def _struct_key(node, source: bytes, gf: GoFile, of: Mapping[str, str]) -> str:
    """Go spec, "Type identity": the same fields in the same order, with the same names, types and tags. A name without
    export belongs to its package. An embedded type is a field of the name that is written there."""
    fields = []

    def own(name: str) -> str:
        return f"={name}" if name[:1].isupper() else f"={gf.package.import_path}.{name}"

    for decl in (d for body in node.named_children for d in body.named_children if d.type == "field_declaration"):
        tag = decl.child_by_field_name("tag")
        label = unquoted(text(tag, source)) if tag is not None else ""  # an empty one is as none
        written = decl.child_by_field_name("type")
        said = (f"#{label} " if label else "") + type_key(written, source, gf, of)
        names = [text(name, source) for name in decl.children_by_field_name("name")]
        if names:
            fields += [f"{own(name)} {said}" for name in names]
        else:
            pointer = "* " if any(c.type == "*" for c in decl.children) else ""
            fields.append(f"embeds {own(_EMBEDDED_AS.findall(text(written, source).split('[')[0])[-1])} {pointer}{said}")
    return " ".join(("struct {", " ; ".join(fields), "}"))


_EMBEDDED_AS = re.compile(r"\w+")  # the last of `pkg.T`


_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|([0-7]{3})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|(.))", re.S)
_ESCAPED = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def unquoted(literal: str) -> str:
    """The bytes that a string literal says, as digits, so that no bracket in them counts. Go spec, "String literals": `\\xc3` and `\\303`
    are a byte each, `\\u00e9` is a character; a raw one has no escapes, and no carriage return counts in it."""
    if literal[0] == "`":
        return literal[1:-1].replace("\r", "").encode(errors="replace").hex()
    out, at = [], 1
    for m in _ESCAPE.finditer(literal, 1, len(literal) - 1):
        byte, octal, *characters, other = m.groups()
        code = next(filter(None, characters), None)
        said = chr(int(code, 16)) if code and int(code, 16) <= sys.maxunicode else _ESCAPED.get(other, other or "")
        out += literal[at : m.start()], bytes([int(byte, 16) if byte else int(octal, 8) & 0xFF]) if byte or octal else said
        at = m.end()
    parts = (each if isinstance(each, bytes) else each.encode(errors="replace") for each in (*out, literal[at:-1]))
    return b"".join(parts).hex()


def repeated(spec):
    """The constant whose type and value a constant takes: the nearest above it that has them, or itself."""
    while spec.child_by_field_name("value") is None:
        above = spec.prev_named_sibling
        while above is not None and above.type == "comment":
            above = above.prev_named_sibling
        if above is None or above.type != "const_spec":
            break
        spec = above
    return spec


_DECLARATIONS = ("function_declaration", "method_declaration", "type_spec", "type_alias")
_WRAPPERS = ("pointer_type", "parenthesized_type", "type_constraint", "type_elem", "negated_type")


def is_plain(n, source: bytes, gf: GoFile, local: LocalType | None = None, parameters: Container[str] = ()) -> bool:
    """Whether a type expression is a boolean, numeric or string type of Go itself, or a pointer to one: what `read_type` does not follow,
    but knows. ``parameters``: the type parameters there."""
    while n is not None and n.type in _WRAPPERS and len(n.named_children) == 1:
        n = n.named_children[0]
    if n is None or n.type != "type_identifier" or (name := text(n, source)) in parameters:
        return False
    return name in _PLAIN - gf.package.hides and (local(name) if local is not None else gf.own.get(name)) is None


def declares_plain(spec, source: bytes, gf: GoFile) -> bool:
    """The same of what a declaration gives its name: `type Level int`."""
    return is_plain(
        spec.child_by_field_name("type"), source, gf, None, {text(name, source) for name, _constraint in type_param_nodes(spec, source)}
    )


def read_type(node, source: bytes, gf: GoFile, local: LocalType | None = None, within: Node | None = None) -> GoType | None:
    """The type a type expression of ``gf`` denotes, or that a declaration gives its name. The type parameters are those
    of the declaration ``within``, or of ``node`` when it is one."""
    decl = within or node
    generic = type_param_nodes(decl, source) if decl is not None and decl.type in _DECLARATIONS else []
    positions = {text(name, source): i for i, (name, _constraint) in enumerate(generic)}

    def read(n) -> GoType | None:
        while n is not None and n.type in _WRAPPERS:
            if len(n.named_children) != 1:  # a union of types
                return None
            n = n.named_children[0]
        if n is None:
            return None
        if n.type == "generic_type":
            t, args = read(n.child_by_field_name("type")), n.child_by_field_name("type_arguments")
            if not isinstance(t, TypeRef) or args is None:
                return t
            of = {name: f"${i}" for name, i in positions.items()}
            given = args.named_children
            return replace(t, args=tuple(map(read, given)), keys=tuple(type_key(a, source, gf, of) for a in given))
        if n.type in ("type_spec", "type_alias"):
            return read(n.child_by_field_name("type"))
        if n.type == "type_identifier":
            name = text(n, source)
            if name in positions:
                return ParamOf(positions[name])
            found = local(name) if local is not None else gf.own.get(name)
            if found is not None:
                return found[0]
            if name in GO_BASIC_TYPES - gf.package.hides:
                return ERROR if name == ERROR.name else None
            return TypeRef(gf.home(name), name)
        if n.type == "qualified_type":
            path = gf.imports.get(text(n.child_by_field_name("package"), source))
            return TypeRef(path, text(n.child_by_field_name("name"), source)) if path else None
        if n.type in ("slice_type", "array_type", "implicit_length_array_type"):
            element = n.child_by_field_name("element")
            return ListOf(read(element), plain=is_plain(element, source, gf, local, positions))
        if n.type == "map_type":
            value = n.child_by_field_name("value")
            return ListOf(read(value), read(n.child_by_field_name("key")), is_plain(value, source, gf, local, positions))
        if n.type == "channel_type":
            value = n.child_by_field_name("value")
            return ListOf(carried := read(value), carried, is_plain(value, source, gf, local, positions))
        if n.type in ("function_type", "func_literal", "function_declaration", "method_declaration", "method_elem"):
            params = n.child_by_field_name("parameters")
            variadic = params is not None and any(c.type == "variadic_parameter_declaration" for c in params.named_children)
            own = (
                generic
                if n.type == "function_declaration"
                else [p for p in generic if p[1] is not None]
                if n.type == "method_declaration"
                else []
            )
            result = n.child_by_field_name("result")
            results = listed(result)
            return FuncOf(results, listed(params), variadic, tuple(read(c) for _name, c in own), None not in results or basic(result))
        if n.type == "struct_type":
            return struct(n)
        if n.type == "interface_type":
            methods = [(m, f) for m in n.named_children if m.type == "method_elem" and isinstance(f := read(m), FuncOf)]
            named = tuple((text(m.child_by_field_name("name"), source), f, signature(m, source, gf)) for m, f in methods)
            ids = tuple(in_place_id(gf, m, source) for m, _f in methods)
            elems = [read(c) for c in n.named_children if c.type == "type_elem"]
            for inner in elems:  # `interface{ interface{ Close() } }`
                if isinstance(inner, InterfaceOf):
                    named, ids, elems = named + inner.methods, ids + inner.node_ids, [*elems, *inner.embedded]
            embedded = tuple(e for e in elems if isinstance(e, TypeRef))
            return InterfaceOf(named, embedded, ids) if named or embedded else None
        return None

    def basic(n) -> bool:
        """Whether each type of a result list that `read` leaves out is one of Go itself."""
        types = [d.child_by_field_name("type") for d in n.named_children if d.type != "comment"] if n.type == "parameter_list" else [n]
        return all(is_plain(t, source, gf, local, positions) or read(t) is not None for t in types)

    def listed(n) -> tuple[GoType | None, ...]:
        """The types of a parameter or result list, one per value."""
        if n is None:
            return ()
        if n.type != "parameter_list":
            return (read(n),)
        out: list[GoType | None] = []
        for decl in n.named_children:
            if decl.type in ("parameter_declaration", "variadic_parameter_declaration"):
                t = read(decl.child_by_field_name("type"))
                out += [ListOf(t) if decl.type == "variadic_parameter_declaration" else t] * max(
                    1, len(decl.children_by_field_name("name"))
                )
        return tuple(out)

    def struct(n) -> StructOf:
        fields: list[tuple[str, GoType | None]] = []
        embedded: list[TypeRef] = []
        plain: set[str] = set()
        unknown = False
        for body in n.named_children:
            for decl in body.named_children if body.type == "field_declaration_list" else ():
                if decl.type != "field_declaration":
                    continue
                t, names = read(decl.child_by_field_name("type")), decl.children_by_field_name("name")
                fields += [(text(name, source), t) for name in names]
                plain |= {text(name, source) for name in names if is_plain(decl.child_by_field_name("type"), source, gf, local, positions)}
                if not names:
                    fields.append((embedded_name(decl.child_by_field_name("type"), source), t))
                    if isinstance(t, TypeRef):
                        embedded.append(t)
                    elif not is_plain(decl.child_by_field_name("type"), source, gf, local, positions):
                        unknown = True
        return StructOf(tuple(fields), tuple(embedded), frozenset(plain), unknown)

    return read(node)


def embedded_name(n: Node | None, source: bytes) -> str:
    """The field name of an embedded type: its own, without package and type arguments (Go spec, "Struct types")."""
    while n is not None and n.type in ("pointer_type", "generic_type", "qualified_type", "parenthesized_type"):
        n = n.child_by_field_name("name") or n.child_by_field_name("type") or next(iter(n.named_children), None)
    return text(n, source) if n is not None else ""
