"""What became of a function or a type that a diff touches, for who uses it: its body alone, or something that they rely on.

"Its body alone" is found by exclusion. All else that the declaration says has to be what it was (its decorators, its visibility, its receiver, its
parameters, their types and defaults, its bounds, what it returns), and a call of it has to make a generator, or not, exactly as before. Of the body
of a type only the members are left out that are told by themselves: an abstract method, ``__slots__`` or Rust's ``type Out;`` are none.
Nothing is on a list of things that may differ, so what nobody thought of is never taken for a change of the body.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Collection, Generator, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import zip_longest
from pathlib import PurePosixPath
from typing import Any

from tree_sitter import Node

from code_intel.review.parameters import C, Parameter, _each, declarator, parameters_of
from code_intel.review.wording import COMMENTS, says

#: What a declaration can stand in and be one with
_AROUND = frozenset({"export_statement", "lexical_declaration", "variable_declaration", "variable_declarator"})
BASES = "base classes"
DECORATORS = "decorators"
TYPE_PARAMETERS = "type parameters"
#: Its parts by the names that the grammars give them, and in words
_PARTS = {
    "parameters": "parameters",
    "parameter": "parameters",
    "return_type": "return type",
    "result": "return type",
    "receiver": "receiver",
    "type_parameters": TYPE_PARAMETERS,
    "superclasses": BASES,
}
_HERITAGE = frozenset({"class_heritage", "extends_type_clause"})  # TypeScript: what stands behind the name of a class, or of an interface
_PARAMETERS, DECLARES, SIGNATURES = "parameters", "what it declares", "other signatures"
_TYPE = "type"  # of a field, and what an alias stands for: told with the declaration that it is a part of
#: Of a Rust tuple struct: what everybody sees of its parts, and what its own module sees
OUTSIDE, WITHIN = "what it declares to others", "what it declares to its module"
_HIDDEN = "a part that nobody else sees"
#: To whom something is closed that others cannot see: TypeScript's ``export``, ``private`` (TypeScript, Java), Rust's ``pub``
FILE, CLASS, MODULE = "its file", "its class", "its module"
#: The words that keep a name from others (TypeScript, Java), and those that give it to them
_HIDES, _SHOWS = frozenset({"private"}), frozenset({"export", "pub"})
#: Words that let more use it by coming, or by going; ``protected`` only for ``public``, since without either fewer see a method in Java (JLS 6.6.1)
_OPENS, _CLOSES = _SHOWS | {"public"}, _HIDES | {"crate", "super", "(", ")"}
_BY_PLACE = "ordered_field_declaration_list"  # the body of a Rust tuple struct
_TO = " to "  # between a part of it and who sees that
_BODIES = frozenset({"function_body", "class_body", "compound_statement"})  # where a grammar gives the body no name of a field
#: What a class runs by itself when it is loaded or built (TypeScript, Java), as a body does
_RUNS = frozenset({"class_static_block", "static_initializer", "block"})
#: Where a grammar keeps the name in ``lib.Log`` and in ``Log[int]``
_NAMED_IN = ("attribute", "property", "name", "value")
IS_NEW = "it is new here"
LESS_TO_SET = "a setter or a deleter of it is gone"


@dataclass(frozen=True)
class Head:
    """All that a declaration says but for its body."""

    parts: dict[str, tuple[str, ...]]  # by what they are called in words; "declaration" is what has no name of its own
    is_generator: bool
    parameters: tuple[Parameter, ...] | None  # one by one, where a call gives them by their place
    bases: tuple[str, ...]  # of a type in Python, TypeScript or JavaScript: the names of those that it takes its members from
    nodes: dict[str, list[Any]]  # where the parts stand
    function: Any = None  # the function itself, or the type of one


@dataclass(frozen=True)
class Differs:
    """``what``: in words, what is another now; nothing where only the body is. ``unseen``: what of it makes no call another one. ``parameters``:
    these are among it. ``closed_to``: it was open to others and is not any more, only to its FILE, its CLASS or its MODULE; ``is_only_closed``: and these find it as it was. ``is_new``: there was
    nothing of it before, and with ``is_asked`` whoever is taken for its interface has to have it now. ``has_no_constructor``: a class of TypeScript
    or JavaScript lost the one it had, which who builds one can see, and nobody else."""

    what: tuple[str, ...] = ()
    parameters: bool = False
    closed_to: str = ""
    is_only_closed: bool = False
    is_new: bool = False
    is_asked: bool = False
    bases_gone: tuple[str, ...] = ()
    bases_new: tuple[str, ...] = ()
    bases_were: tuple[str, ...] = ()  # all of them, in their order, where one went, came or has another place
    moved: str = ""  # in words, among ``what``: names of parameters that stand in another place, where the types say nothing of it
    has_no_constructor: bool = False
    retyped: frozenset[str] = frozenset()  # Python: the parameters that it had, and has, whose type does not take all that it took
    is_run_otherwise: bool = (
        False  # beside that its body, or what a call has to know but the types: who gives none of these can get something else
    )
    unseen: frozenset[str] = frozenset()

    @property
    def is_of_names(self) -> bool:
        """Whether nothing but names of parameters is another."""
        return bool(self.moved) and self.what == (self.moved,)


NEW = Differs((IS_NEW,), is_new=True)
ASKED = Differs((IS_NEW,), is_new=True, is_asked=True)


def head_of(
    root: Any,
    path: str,
    name: str,
    first: int,
    last: int,
    members: Collection[tuple[int, int]] = (),
    function_at: tuple[int, int] | None = None,
    *,
    fields: FieldDeclarations | None = None,
) -> Head | None:
    """The head of what is declared as *name* in these lines; None where nothing is found there, or it cannot be read. *members*: the lines of
    those that are told by themselves. *function_at*: the syntax point of a supplied function, such as ``exports.run = (x) => ...``."""
    node = _declaration(root, name, first, last, function_at, fields=fields)
    if node is None:
        return None
    holder = next(_functions(node), None) or function_type(node) or node  # an interface declares a method without a body
    if node.has_error and (not (within := _bodies(holder)) or any(body.has_error for body in within)):
        return None  # nobody knows where it ends; a macro before the name is a part of its head, and is compared as one
    is_function = _is_function(holder)
    bodies = {body.id for one in (_functions(node) if is_function else [holder]) for body in _bodies(one)}
    parts: dict[str, tuple[str, ...]] = {}
    nodes: dict[str, list[Any]] = {}
    apart = set(bodies)
    listed = parameters_of(path, holder) if is_function else None
    said_at = (declarator(holder) if PurePosixPath(path).suffix in C and is_function else None) or holder
    for field, called in _PARTS.items():
        for part in said_at.children_by_field_name(field):
            apart.add(part.id)
            if (sign := part.prev_sibling) is not None and sign.type == "->":  # it says nothing beside what is returned
                apart.add(sign.id)
            if field == "receiver":  # Go: what it is called is its own matter
                part = next((kind for one in part.named_children if (kind := one.child_by_field_name("type")) is not None), part)
            if field == "result" and part.type == "parameter_list":  # and so is what a result is called: ``(total int)`` is ``int``
                results = [each for one in part.named_children if one.type not in COMMENTS for each in _each(one)]
                parts[called] = tuple(word for each in results for word in (*each.type, ","))[:-1]
                nodes[called] = [each.kind for each in results]
            elif called != _PARAMETERS or listed is None:
                parts[called] = (*parts.get(called, ()), *says(part, bodies))
                nodes.setdefault(called, []).append(part)
    if not is_function and not bodies and (kind := holder.child_by_field_name("type")) is not None:
        apart.add(kind.id)
        parts[_TYPE], nodes[_TYPE] = says(kind), [kind]
    for part in holder.children:
        if part.type in _HERITAGE and not is_function:
            apart.add(part.id)
            parts[BASES] = says(part)
    if not is_function:
        parts[DECLARES] = tuple(
            word for body in _bodies(holder) if body.type != _BY_PLACE for n in body.children for word in _says_of_its_type(n, members)
        )
        for body in _bodies(holder):
            if body.type == _BY_PLACE:
                parts[OUTSIDE], parts[WITHIN] = _by_place(body)
    around = node
    while around.parent is not None and around.parent.type in _AROUND and len(_declarators(around.parent)) < 2:
        around = around.parent
    for mark in (n for n in _marks(node, around) if n.id not in apart):
        parts[DECORATORS] = (*parts.get(DECORATORS, ()), *says(mark))
        apart.add(mark.id)
    parts["declaration"] = says(around, apart)
    for beside in (around.prev_sibling, around.next_sibling):  # nobody knows whether that belongs to it: ``SHOP_API int price(int n)`` in C
        if beside is not None and beside.type == "ERROR":
            parts["declaration"] += says(beside)
    if beside_it := _signatures(around, node, name):
        parts[SIGNATURES], nodes[SIGNATURES] = tuple(word for one in beside_it for word in says(one)), beside_it
    has_bases = () if is_function else tuple(bases_of(holder))
    is_generator = any(_yields(body) for body in _bodies(holder))
    return Head(parts, is_generator, tuple(listed) if listed is not None else None, has_bases, nodes, holder if is_function else None)


def differs(before: Head, after: Head, *, is_exported_apart: bool, is_one: Callable[..., bool] | None = None) -> Differs:
    """*is_exported_apart*: the file gives it to others in another line (``export { price }``). *is_one*: whether two types that are written in
    other words are one, *is_taken* where a parameter has them. Another name of a parameter alone is no difference where a call gives by the place."""
    if is_one is not None and (before.parts, before.parameters) != (after.parts, after.parameters):  # the same line says nothing new
        after = _in_the_words_of(before, after, is_one)
    what = [
        called
        for called in {**before.parts, **after.parts}
        if called not in ("declaration", _TYPE) and before.parts.get(called) != after.parts.get(called)
    ]
    if OUTSIDE in what and before.parts.get(OUTSIDE) and _shows_what_it_did(before.parts[OUTSIDE], after.parts.get(OUTSIDE, ())):
        what.remove(OUTSIDE)
    has_other, moved = _PARAMETERS in what or SIGNATURES in what, ""
    if before.parameters is not None and after.parameters is not None and before.parameters != after.parameters:
        is_renamed = [replace(p, name="") for p in before.parameters] == [replace(p, name="") for p in after.parameters]
        moved = _moved(before.parameters, after.parameters) if is_renamed else ""
        if moved or not is_renamed:
            has_other = True
            what.insert(0, moved or _PARAMETERS)
    was, now = ((*one.parts["declaration"], *one.parts.get(_TYPE, ())) for one in (before, after))
    gone, new = [w for w in was if w not in now], [w for w in now if w not in was]
    closed_to = CLASS if _HIDES.intersection(new) else ""
    if not closed_to and _SHOWS.intersection(gone) and not is_exported_apart:
        closed_to = MODULE if "pub" in gone else FILE
    is_only_closed = bool(closed_to) and not what and before.is_generator == after.is_generator and _is_opened(now, was, new, gone)
    words = [w for w in (*gone, *new) if w.isalpha() and w.islower()]
    if _is_opened(was, now, gone, new):
        was = now
    if was != now and len(words) == len({w for w in (*gone, *new) if not w.startswith("<") and not w.endswith(">")}) and words:
        what += [f"`{w}` {'is gone' if w in gone else 'is new'}" for w in dict.fromkeys(words)]
    elif was != now:
        what.append("declaration")
    if before.is_generator != after.is_generator:
        what.append("it is a generator now" if after.is_generator else "it is no generator any more")
    gone_bases, new_bases = (tuple(b for b in one.bases if b not in other.bases) for one, other in ((before, after), (after, before)))
    return Differs(
        tuple(what),
        has_other,
        closed_to,
        is_only_closed,
        bases_gone=gone_bases,
        bases_new=new_bases,
        bases_were=before.bases if before.bases != after.bases else (),
        moved=moved,
    )


def _moved(before: Sequence[Parameter], after: Sequence[Parameter]) -> str:
    """In words, which names stand in another place among the same types: ``(from, to string)`` that becomes ``(to, from string)``. Names say what is
    meant, and here they say that a call gives one for the other, while the compiler takes it."""
    at = {p.name: i for i, p in enumerate(before) if p.name.strip("_")}
    names = [p.name for i, p in enumerate(after) if at.get(p.name, i) != i]
    if not names:
        return ""
    listed = " and ".join(filter(None, (", ".join(f"`{name}`" for name in names[:-1]), f"`{names[-1]}`")))
    kinds = {before[at[name]].type for name in names}
    if len(names) == 2 and {at[name] for name in names} == {i for i, p in enumerate(after) if p.name in names}:
        kind = _text(before[at[names[0]]].kind).lstrip(": ")
        both = f", both are `{kind}`" if kind and len(kinds) == 1 else ""
        return f"{' and '.join(f'`{name}`' for name in sorted(names, key=at.__getitem__))} have changed places{both}: the compiler does not see it"
    return f"{listed} {'stands' if len(names) == 1 else 'stand'} in another place now: the compiler does not see it"


def _in_the_words_of(before: Head, after: Head, is_one: Callable[..., bool]) -> Head:
    """*after*, where a type that is the same one is written as it was *before*, and one that is another in the same words is not."""
    parts = dict(after.parts)
    for called, nodes in after.nodes.items():
        had = before.nodes.get(called, ())
        if called in before.parts and len(had) == len(nodes):
            parts[called] = _said(before.parts[called], parts[called], all(map(is_one, had, nodes)))
    listed = after.parameters
    if before.parameters is not None and listed is not None:
        pairs = zip_longest(before.parameters[: len(listed)], listed)
        listed = tuple(_said_as(was, now, is_one) if was is not None else now for was, now in pairs)
    return replace(after, parts=parts, parameters=listed)


def _said_as(was: Parameter, now: Parameter, is_one: Callable[..., bool]) -> Parameter:
    if None not in (was.kind, now.kind):
        now = replace(now, type=_said(was.type, now.type, is_one(was.kind, now.kind, is_taken=True)))
    if None not in (was.given, now.given) and is_one(was.given, now.given):
        now = replace(now, default=was.default)
    return now


def _said(was: tuple[str, ...], now: tuple[str, ...], is_one: bool) -> tuple[str, ...]:
    return was if is_one else now if now != was else (*now, "<another type of that name>")


def _is_opened(was: Collection[str], now: Collection[str], gone: Collection[str], new: Collection[str]) -> bool:
    """Whether it can be used from more places, and is what it was to all others: nothing but such a word came or went. The names of the nodes
    around it (``<export_statement``) are no words."""
    came, left = ({w for w in words if not w.strip("<>").isidentifier() or w.isidentifier()} for words in (new, gone))
    same = [w for w in was if w not in gone] == [w for w in now if w not in new]
    left -= {"protected"} if "public" in came else set()
    return bool(came or left) and _OPENS.issuperset(came) and _CLOSES.issuperset(left) and same


def bases_of(type_: Any) -> Iterator[str]:
    """The names of the types that this one takes its members from, each without the module before it and the types that are given to it. One that
    is worked out has none: ``class Cart(with_log(Base))``."""
    listed = type_.child_by_field_name("superclasses")  # Python
    said = [n for n in listed.named_children if n.type != "keyword_argument"] if listed is not None else []
    for part in (n for child in type_.children if child.type in _HERITAGE for n in (child, *child.named_children)):
        said += [*part.children_by_field_name("value"), *part.children_by_field_name("type")] if part.type.startswith("extends") else []
    for one in said:
        while (inner := next((n for name in _NAMED_IN if (n := one.child_by_field_name(name)) is not None), None)) is not None:
            one = inner
        if one.type in ("identifier", "type_identifier", "property_identifier"):
            yield _text(one)


def exported_apart(root: Any, name: str) -> bool:
    lines = [n for n in root.named_children if n.type == "export_statement" and n.child_by_field_name("declaration") is None]
    return any(name.encode() == leaf.text for n in lines for leaf in _leaves(n))


def is_asked_for(root: Any, name: str, first: int, last: int, *, fields: FieldDeclarations | None = None) -> bool:
    """Whether what an interface, a trait or an abstract class declares there has to be given by whoever is taken for one: it has no body, and can not
    be left out."""
    node = _declaration(root, name, first, last, fields=fields)
    return node is not None and not any(True for _ in _functions(node)) and all(c.type != "?" for c in node.children)


def function_type(node: Any) -> Any | None:
    """The type of a member that is a function: ``onSave: (n: number) => void``."""
    kind = node.child_by_field_name("type")
    while kind is not None and kind.type in ("type_annotation", "parenthesized_type") and kind.named_children:
        kind = kind.named_children[0]
    return kind if kind is not None and kind.type == "function_type" else None


def _in_lines(root: Node, first: int, last: int) -> Generator[tuple[Node, bool], None, None]:
    """Breadth first, with the whole declaration preferred to one that just begins here."""
    todo = deque([root])
    while todo:
        node = todo.popleft()
        if node.end_point[0] + 1 < first or node.start_point[0] + 1 > last:
            continue
        if node.start_point[0] + 1 >= first - 1:
            yield node, node.start_point[0] + 1 >= first and node.end_point[0] + 1 <= last
        todo.extend(node.children)


class FieldDeclarations:
    """One side of one type. Resume after a hit so the next field can be a child of that very node."""

    def __init__(self) -> None:
        self.remaining: Generator[tuple[Node, bool], None, None] | None = None
        self.whole: dict[str, Node] = {}
        self.begins: dict[str, Node] = {}

    def close(self) -> None:
        if self.remaining is not None:
            self.remaining.close()
            self.remaining = None  # A closed generator can still hold its queue while the traceback lives.
        self.whole.clear()
        self.begins.clear()


def _declaration(
    root: Node, name: str, first: int, last: int, function_at: tuple[int, int] | None = None, *, fields: FieldDeclarations | None = None
) -> Node | None:
    """The outermost node declaring *name*. A Java constructor has the name of the class around it."""
    if function_at is not None:
        return _function_at(root, function_at)
    if fields is None:
        begins = None
        for node, whole in _in_lines(root, first, last):
            if name in _names(node):
                if whole:
                    return node
                begins = begins or node
        return begins

    if fields.remaining is None:
        fields.remaining = _in_lines(root, first, last)
    if name not in fields.whole:
        for node, whole in fields.remaining:
            found = fields.whole if whole else fields.begins
            for spelling in _names(node):
                found.setdefault(spelling, node)
            if name in fields.whole:
                break
    return fields.whole.get(name) or fields.begins.get(name)


def _function_at(root: Any, at: tuple[int, int]) -> Any | None:
    node = root.descendant_for_point_range(at, at)
    while node is not None and node.start_point == at and not _bodies(node):
        node = node.parent
    return node if node is not None and node.start_point == at else None


def _names(node: Any) -> Iterator[str]:
    for field in ("name", "key"):
        if (named := node.child_by_field_name(field)) is not None:
            yield _text(named).strip("'\"")
    if node.type == "function_definition" and (inner := declarator(node)) is not None:  # C and C++
        yield _text(inner.child_by_field_name("declarator")).rpartition("::")[2]


def _functions(node: Any) -> Iterator[Any]:
    """The function that *node* is or holds, or the type: the outermost nodes with a body."""
    todo = [node]
    while todo:
        one = todo.pop(0)
        if _bodies(one):
            yield one
        else:
            todo[:0] = one.children


def _bodies(node: Any) -> list[Any]:
    return node.children_by_field_name("body") or [n for n in node.children if n.type in _BODIES]


def _by_place(body: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Rust, ``struct Cart(i32, pub i32)``: what everybody sees, each part that is shown, with its place and to whom, and whether one is
    hidden; and what its own module sees, each part (https://doc.rust-lang.org/reference/visibility-and-privacy.html)."""
    shown: list[str] = []
    every: list[str] = []
    marks, to, is_hidden = "", "", False
    for n in body.named_children:
        if n.type in COMMENTS:
            continue
        said = " ".join(says(n))
        if n.type == "visibility_modifier":
            to = "".join(n.text.decode("utf-8", "replace").split())
        elif n.type == "attribute_item":
            marks += f"{said} "
        else:
            if to or marks:  # ``#[from]`` writes code that others use
                shown.append(f"{len(every)} {marks}{said}{_TO}{to}")
            every.append(marks + said)
            marks, to, is_hidden = "", "", is_hidden or not to
    return (*shown, *([_HIDDEN] if is_hidden else [])), tuple(every)


def _shows_what_it_did(was: Sequence[str], now: Sequence[str]) -> bool:
    """Whether others see all of a tuple struct that they saw, and can still build one, if they could: nobody can where a part is hidden."""
    if _HIDDEN not in was and (_HIDDEN in now or len(was) != len(now)):
        return False
    return all(one in now or f"{one.partition(_TO)[0]}{_TO}pub" in now for one in was if one != _HIDDEN)


def _is_function(node: Any) -> bool:
    fields = ("parameters", "parameter")
    return any(node.child_by_field_name(name) is not None for name in fields) or declarator(node) is not None


def _says_of_its_type(node: Any, members: Collection[tuple[int, int]]) -> tuple[str, ...]:
    """What a part of a type's body says of the type. Of a field, which is told by itself, that there is one: who builds the type gives each. What
    stands between two parts says nothing: a formatter writes it behind the last one, too."""
    from code_intel.review.class_fields import _declared  # here: that module is read without a function's head

    if node.type in (",", ";"):
        return ()
    if not node.is_named or not _is_told(node, members):
        return says(node)
    return ("field",) if node.parent.type != "block" and _declared(node) else ()  # Python: what makes its constructor is read apart


def _is_told(node: Any, members: Collection[tuple[int, int]]) -> bool:
    """Whether a part of a type's body is a symbol, a field, or no code: each of these is told by itself."""
    from code_intel.review.class_fields import _declared, _is_docstring  # here: that module is read without a function's head

    if node.type in (*COMMENTS, "pass_statement") or _is_docstring(node) or _declared(node):
        return True
    if node.type in _RUNS:
        return True
    if node.type == "decorator" and node.next_named_sibling is not None:  # TypeScript: of the member behind it
        return _is_told(node.next_named_sibling, members)
    a, b = node.start_point[0] + 1, node.end_point[0] + 1
    return any(first <= a and b <= last for first, last in members)


def _signatures(around: Any, node: Any, name: str) -> list[Any]:
    """The other signatures that a name has beside it (TypeScript)."""
    beside = around.parent.named_children if around.parent is not None else ()
    one = [n.child_by_field_name("declaration") or n for n in beside if n.id != around.id]
    return [n for n in one if n.type in ("function_signature", "method_signature") and n.id != node.id and name in _names(n)]


def _marks(node: Any, around: Any) -> Iterator[Any]:
    """Decorators, annotations and attributes: around it, in it, or before it as Rust has them."""
    for one in (
        (around.parent, around, node) if around.parent is not None and around.parent.type == "decorated_definition" else (around, node)
    ):
        for child in one.children:
            if child.type in ("decorator", "marker_annotation", "annotation") or child.type == "modifiers":
                yield from (
                    n for n in (child.children if child.type == "modifiers" else [child]) if "annotation" in n.type or n.type == "decorator"
                )
    before = around.prev_named_sibling
    while before is not None and before.type in ("attribute_item", "line_comment", "block_comment", "decorator"):
        if before.type in ("attribute_item", "decorator"):
            yield before
        before = before.prev_named_sibling


def _declarators(node: Any) -> list[Any]:
    return [n for n in node.named_children if n.type == "variable_declarator"]


def _yields(body: Any) -> bool:
    todo = [body] if b"yield" in body.text else []
    while todo:
        node = todo.pop()
        if node.type in ("yield", "yield_expression"):
            return True
        todo.extend(n for n in node.children if not _is_own(n))
    return False


def _is_own(node: Any) -> bool:
    """Whether what stands in *node* runs for itself: another function, or a class."""
    return (
        "lambda" in node.type
        or "class" in node.type
        or any(node.child_by_field_name(name) is not None for name in ("parameters", "parameter"))
    )


def _leaves(node: Any) -> Iterator[Any]:
    todo = [node]
    while todo:
        one = todo.pop()
        todo.extend(one.children)
        if not one.children:
            yield one


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", "replace") if node is not None else ""
