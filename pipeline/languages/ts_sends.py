"""The project's own functions that send requests: ``request("GET", url)`` where its code says ``fetch(url, { method })``.

A function is one by what its code does: a parameter goes into the address of a request, through as many functions of the project as hand it
on, ``get(url)``, or build a text of it, ``joinPath(base, url)``. Each file notes on its File node (``SENDS``) what it says of that itself:

- ``requests``: those whose address or method has a parameter of the function around them;
- ``calls``: the calls of such a function, with what it gets;
- ``texts``: what a function gives back that makes a part of an address.

Every text has a place for each parameter in it. :mod:`pipeline.own_clients` puts them together, in each build and update, and no file is
read for that: after an edit of ``request`` the requests of all its callers are other ones, and none of these files changed.
"""

from __future__ import annotations

import re
import weakref
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, NamedTuple, TypeVar

from code_intel.constants import SENDS, EdgeType, NodeKind
from pipeline.frameworks.route_match import ANY
from pipeline.languages.ts_requests import Unset
from pipeline.own_clients import Extending, Given, Said, SendNotes, SentCall, SentRequest, extending, reached, replaced_by
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_scopes import FUNCTIONS, parameters, pattern_names
from pipeline.ts_texts import is_number, is_text, may_have, member, text_of

if TYPE_CHECKING:
    from tree_sitter import Node as SyntaxNode

    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Node
    from pipeline.languages.ts_calls import ClassInfo, Module, TsCallTracer, _Walker
    from pipeline.languages.ts_requests import OneWay, Reader, Written

_PART = re.compile("\2(\\d+)\2")  # stands in a text for one of its parts that is no written text
_NAMES = ("identifier", "shorthand_property_identifier")
_SYMBOLS = (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.HOOK, NodeKind.COMPONENT)
_MOST_KEYS = 30  # of an object that a call gives
_MOST_RETURNS = 6
_MOST_PARTS = 300  # of the texts that one call or request leads through
_LONGEST = 500  # characters of a text, else it is no address
_GIVES = {"assignment_expression": "left", "augmented_assignment_expression": "left", "update_expression": "argument"}
_GIVES_RIGHT = ("=", "+=", "??=", "||=", "&&=")
_SAME_TEXT = frozenset({"toString", "valueOf"})  # of a string and of a URL
_FRONTEND = "frontend/"
_T = TypeVar("_T")


class Sends:
    """What the walk over the files finds."""

    def __init__(self, tracer: TsCallTracer) -> None:
        self.tr: TsCallTracer = weakref.proxy(tracer)  # its owner, see Requests
        self._requests: dict[str, list[SentRequest]] = defaultdict(list)  # by file
        self._calls: dict[str, list[tuple[_Walker, SyntaxNode]]] = defaultdict(list)  # function of the project -> its calls
        self._functions: dict[str, tuple[_Walker, dict[str, SyntaxNode]]] = {}  # file -> its functions by their symbols
        self._asked: set[str] = set()  # the functions that send something
        self._blocks: dict[tuple[str, int, int], _Block] = {}
        self._read: dict[tuple[str, str], Written] = {}  # (file, one of its notes) -> what that is read from
        self._extends: Extending | None = None

    # -- what the walk meets -------------------------------------------------------------------------------------------

    def inside(self, walker: _Walker, call: SyntaxNode, target: str) -> None:
        """A call of one of the project's functions. Which of them send something is known at the end (:meth:`finish`)."""
        self._calls[target].append((walker, call))

    def request(
        self, walker: _Walker, call: SyntaxNode, read: Callable[[Reader], tuple[str, str]], settable: Iterable[str], unsure: Iterable[str]
    ) -> None:
        """A request of which the code around it does not say all: ``read`` gives its method and address."""
        for symbol, function in _around(walker, call):
            reader = _Reader(self, walker, function)
            method, address = (reader.said(text) for text in read(reader))
            if reader.has_holes:
                sent = SentRequest(
                    of=_plain(symbol),
                    line=walker.line_of(call),
                    column=walker.written_at(call)[1] + 1,
                    method=method,
                    address=address,
                    settable=sorted(settable),
                    unsure=sorted(unsure),
                )
                self._requests[walker.m.path].append(sent)
                self._read[walker.m.path, _name_of(sent)] = reader.read
                return

    # -- at the end ----------------------------------------------------------------------------------------------------

    def finish(self, files: Collection[str] | None) -> None:
        """Writes the notes. An update has walked through the changed files and those that can see the change; of the others the notes are in
        the graph. Where a function sends something only now, who calls it is walked through as well."""
        nodes = {n.file_path: n for n in self.tr.graph.iter_nodes() if n.kind == NodeKind.FILE}
        held: dict[str, SendNotes] = {path: notes for path, n in nodes.items() if (notes := (n.metadata or {}).get(SENDS))}
        calls = self._calls_of_senders(held)
        while files is not None and (more := self._not_walked(calls, held)):
            for path in sorted(more):
                if (m := self.tr.module(path)) is not None:
                    self.tr._walk(m)
                self.tr.walked.add(path)
            calls = self._calls_of_senders(held)
        requests = self._all_requests(held)
        given_back, of_fields = self._asked_for(held, requests, calls)
        texts, fields = _by_file(given_back), _by_file(of_fields)
        for path, node in nodes.items():
            own, of_classes = texts.get(_plain(path), {}), fields.get(_plain(path), {})
            notes = SendNotes(file=_plain(path), requests=requests.get(path, []), calls=calls.get(path, []), texts=own, fields=of_classes)
            names = [_name_of(one) for one in (*notes["requests"], *notes["calls"])]
            names += [*own, *(f"{name}.{one}" for name, those in of_classes.items() for one in those)]
            before = held[path].get("read", {}) if path in held and path not in self.tr.walked else {}
            if read := {
                name: dict(sorted(those.items())) for name in sorted(names) if (those := self._read.get((path, name)) or before.get(name))
            }:
                notes["read"] = read
            _note(node, notes if notes["requests"] or notes["calls"] or own or of_classes else None)
        self._calls.clear()
        self._functions.clear()
        self._blocks.clear()
        self._read.clear()
        self._extends = None

    def block(self, m: Module, scope: SyntaxNode) -> _Block:
        """What a function or a block gives its variables, read once."""
        key = (m.path, scope.start_byte, scope.end_byte)
        if key not in self._blocks:
            self._blocks[key] = _Block.read(scope)
        return self._blocks[key]

    def _all_requests(self, held: Mapping[str, SendNotes]) -> dict[str, list[SentRequest]]:
        return {path: notes["requests"] for path, notes in held.items() if path not in self.tr.walked} | {
            path: sorted(those, key=str) for path, those in self._requests.items()
        }

    def _calls_of_senders(self, held: Mapping[str, SendNotes]) -> dict[str, list[SentCall]]:
        """By file the calls of each function that sends a request with a parameter of its own in it, itself or through another one."""
        said: dict[str, list[tuple[str, SentCall]]] = defaultdict(list)
        for path, notes in held.items():
            for call in notes["calls"] if path not in self.tr.walked else ():
                said[call["function"]].append((path, call))
        found: dict[str, list[SentCall]] = defaultdict(list)
        todo, asked = [r["of"] for those in self._all_requests(held).values() for r in those], set[str]()
        bases = replaced_by(self.tr.graph) if todo else {}
        while todo:
            if (function := todo.pop()) in asked:
                continue
            asked.add(function)
            calls = [*said[function], *((w.m.path, self._call(w, call, function)) for w, call in self._calls_named(function))]
            for path, call in calls:
                found[path].append(call)
            todo += [call["of"] for _, call in calls if call["of"]]
            todo += bases.get(function, ())  # who calls that one may run this one
        self._asked = asked
        return {
            path: sorted(those, key=lambda c: (c["line"], c["column"], c["function"], str(c["given"]))) for path, those in found.items()
        }

    def _calls_named(self, function: str) -> list[tuple[_Walker, SyntaxNode]]:
        return [*self._calls.get(function, ()), *self._calls.get(f"{_FRONTEND}{function}", ())]

    def _not_walked(self, calls: Mapping[str, list[SentCall]], held: Mapping[str, SendNotes]) -> set[str]:
        """The files with a call of a function that sends something, of which there is no note: it did not when they were read. Only one in a
        file that was read again can be such a function."""
        asked = {
            name for name in self._asked if not {name.partition(":")[0], f"{_FRONTEND}{name.partition(':')[0]}"}.isdisjoint(self.tr.walked)
        }
        there = {(path, call["function"]) for path, those in calls.items() for call in those}
        links = (e for kind in (EdgeType.CALLS, EdgeType.USES_HOOK) for e in self.tr.graph.get_edges(kind)) if asked else ()
        new = {(e.source_id.partition(":")[0], name) for e in links if (name := _plain(e.target_id)) in asked}
        return {path for path, _ in new - there if path not in self.tr.walked}

    def _asked_for(
        self, held: Mapping[str, SendNotes], requests: Mapping[str, list[SentRequest]], calls: Mapping[str, list[SentCall]]
    ) -> tuple[dict[str, list[Said]], dict[str, dict[str, Said]]]:
        """What each function gives back that makes a part of an address, and what each class gives a field that is one, with what these ask for."""
        said = [text for those in requests.values() for r in those for text in (r["method"], r["address"])]
        said += [text for those in calls.values() for call in those for _, text in call["given"]]
        kept = [notes for path, notes in held.items() if path not in self.tr.walked]
        stored = {name: back for notes in kept for name, back in notes["texts"].items()}
        given = {name: fields for notes in kept for name, fields in notes["fields"].items()}
        texts: dict[str, list[Said]] = {}
        fields: dict[str, dict[str, Said]] = defaultdict(dict)
        todo = [part for text in said for part in _asking(text)]
        while todo:
            kind, name, field_name = todo.pop()
            if kind == "result" and name not in texts:
                texts[name] = stored[name] if name in stored else self._given_back(name)
                todo += [part for text in texts[name] for part in _asking(text)]
            for one in self._family(name) if kind == "field" else ():
                if field_name not in fields[one]:
                    fields[one][field_name] = (
                        given[one][field_name] if field_name in given.get(one, ()) else self._field_of(one, field_name)
                    )
                    todo += _asking(fields[one][field_name])
        return dict(sorted(texts.items())), {name: dict(sorted(fields[name].items())) for name in sorted(fields)}

    def _family(self, name: str) -> list[str]:
        """A class, those that extend it, and those that it extends, over any others between."""
        if self._extends is None:
            self._extends = extending(self.tr.graph)
        return [name, *reached(name, self._extends.above), *reached(name, self._extends.below)]

    def _field_of(self, name: str, field_name: str) -> Said:
        """What a class gives a field of its objects itself: in its constructor, else where it declares it. An empty list for nothing, and ANY
        where any code of it can give it something else."""
        c = self.tr.class_of(name) or self.tr.class_of(f"{_FRONTEND}{name}")
        if c is None or c.body is None:
            return []
        reader = _Reader(self, self.tr.walker(c.module), None)
        value = self.tr.requests.given_by(c, field_name)
        others = [other for other in self.tr.set_on_this(c).get(field_name, []) if other != value]
        texts = [reader.said(reader.text(c.module, one)) if one is not None else ANY for one in (value, *others)]
        self._read[c.module.path, f"{_plain(name)}.{field_name}"] = reader.read
        if field_name in self._counted(c):
            return ANY
        if others:
            return ANY if value is None or ANY in texts else ["either", *texts]
        return texts[0] if value is not None else []

    @staticmethod
    def _counted(c: ClassInfo) -> set[str]:
        """The fields that a class changes by what they are: ``this.page++``, ``this.url += "/x"``."""
        found, todo = set[str](), [c.body]
        while todo:
            for node in todo.pop().named_children:
                if node.type == "update_expression" or (
                    node.type == "augmented_assignment_expression" and _text(node.child_by_field_name("operator")) not in _GIVES_RIGHT[2:]
                ):
                    target = unwrap_expression(node.child_by_field_name(_GIVES[node.type]))
                    if target is not None and target.type == "member_expression" and _text(target.child_by_field_name("object")) == "this":
                        found.add(_text(target.child_by_field_name("property")))
                if node.named_child_count:
                    todo.append(node)
        return found

    def _given_back(self, name: str) -> list[Said]:
        """The texts that a function returns, ANY for one that cannot be read."""
        path = name.partition(":")[0]
        for mounted in (path, f"{_FRONTEND}{path}"):
            if mounted not in self._functions and mounted in self.tr.nodes_by_file and (m := self.tr.module(mounted)) is not None:
                self._functions[mounted] = _functions_in(self.tr.walker(m))
            walker, functions = self._functions.get(mounted, (None, {}))
            function = functions.get(name) or functions.get(f"{_FRONTEND}{name}")
            if walker is not None and function is not None:
                values = self.tr.results(walker.m, function)[:_MOST_RETURNS]
                reader = _Reader(self, walker, function)
                texts = [reader.said(reader.text(walker.m, value)) for value in values]
                self._read[mounted, name] = reader.read
                return texts or [ANY]
        return [ANY]

    def _call(self, walker: _Walker, call: SyntaxNode, function: str) -> SentCall:
        """What a call gives to a function that sends it, with the holes of the nearest function around it that hands on a parameter."""
        line, column = walker.line_of(call), walker.written_at(call)[1] + 1
        of, alone = "", _Reader(self, walker, None)
        given, read = alone.given(call), alone.read
        for symbol, around in _around(walker, call):
            reader = _Reader(self, walker, around)
            handed = reader.given(call)
            if reader.has_holes:
                of, given, read = _plain(symbol), handed, reader.read
                break
        sent = SentCall(function=function, of=of, line=line, column=column, owner=_plain(walker.owner(line)), given=given)
        self._read[walker.m.path, _name_of(sent)] = read
        return sent


@dataclass
class _Block:
    """The variables of a function or a block."""

    declared: dict[str, SyntaxNode] = field(
        default_factory=dict
    )  # ``url = BASE + path`` of ``let url = BASE + path``, by each of its names
    #: What ``url`` and ``options.url`` are given later, also deeper inside: whether it is added to what was there, and the value, None for one
    #: that is not written, ``i++``. ``options.*`` is any key.
    set_again: dict[str, list[tuple[bool, SyntaxNode | None]]] = field(default_factory=lambda: defaultdict(list))

    @classmethod
    def read(cls, scope: SyntaxNode) -> _Block:
        found = cls()
        for statement in scope.named_children:
            for d in statement.named_children if statement.type == "lexical_declaration" else ():
                for name in _names(d.child_by_field_name("name")) if d.type == "variable_declarator" else ():
                    found.declared.setdefault(name, d)
        todo = [(c, False) for c in reversed(scope.named_children)]
        while todo:
            node, is_deeper = todo.pop()
            for name, is_added, value in _set_by(node, with_var=not is_deeper):
                found.set_again[name].append((is_added, value))
            todo += [(c, is_deeper or node.type in FUNCTIONS) for c in reversed(node.named_children) if c.named_child_count]
        return found


def _names(pattern: SyntaxNode | None) -> set[str]:
    names = set[str]()
    pattern_names(pattern, names)
    return names


def _set_by(node: SyntaxNode, *, with_var: bool) -> Iterator[tuple[str, bool, SyntaxNode | None]]:
    """What one piece of code gives a variable or a member of one: see `_Block.set_again`."""
    if node.type in _GIVES:
        left = unwrap_expression(node.child_by_field_name(_GIVES[node.type]))
        operator = _text(node.child_by_field_name("operator")) if node.type != "assignment_expression" else "="
        right = node.child_by_field_name("right") if operator in _GIVES_RIGHT else None  # ``i++`` and ``i *= 2`` say no value
        of = left.child_by_field_name("object") if left is not None else None
        if left is not None and left.type == "identifier":
            yield _text(left), operator == "+=", right
        elif left is not None and left.type == "member_expression" and of is not None and of.type == "identifier":
            yield f"{_text(of)}.{_text(left.child_by_field_name('property'))}", operator == "+=", right
        elif left is not None and left.type == "subscript_expression" and of is not None and of.type == "identifier":
            yield f"{_text(of)}.*", False, None
        else:
            yield from ((name, False, None) for name in _names(left))
    elif node.type == "for_in_statement" and node.child_by_field_name("kind") is None:
        yield from ((name, False, None) for name in _names(node.child_by_field_name("left")))
    elif node.type == "variable_declaration" and with_var:  # ``var`` belongs to the function, wherever it stands
        for d in node.named_children:
            value, names = d.child_by_field_name("value"), _names(d.child_by_field_name("name"))
            if value is not None:
                is_plain = (d.child_by_field_name("name") or d).type == "identifier"
                yield from ((name, False, value if is_plain else None) for name in names)
    elif node.type == "call_expression" and _text(node.child_by_field_name("function")) == "Object.assign":
        given = node.child_by_field_name("arguments")
        to, *others = [a for a in given.named_children if a.type != "comment"] if given is not None and given.named_child_count else [node]
        for part in (
            (part for other in others for part in (other.named_children if other.type == "object" else [other]))
            if to.type == "identifier"
            else ()
        ):
            key, value = _key_and_value(part) if part.type in ("pair", "shorthand_property_identifier") else ("*", None)
            yield f"{_text(to)}.{key}", False, value


def _name_of(sent: SentRequest | SentCall) -> str:
    return f"{sent['line']}:{sent['column']}:{sent.get('function', '')}"


class _Place(NamedTuple):
    """Where a function gets something: ``1``, or ``1.method`` for a key of an object."""

    at: str
    default: SyntaxNode | None  # of the key, where the object is given without it
    whole: SyntaxNode | None  # what it is where nothing is given there


class _Value(NamedTuple):
    """What a variable or a key is given."""

    text: str
    counts: bool = False  # a number, ``2`` and not ``"2"``


class _Reader:
    """Reads texts in a function: a parameter of it is a hole."""

    def __init__(self, sends: Sends, walker: _Walker, function: SyntaxNode | None) -> None:
        self.tr, self.sends, self.walker, self.function = sends.tr, sends, walker, function
        self.has_holes = False
        self.read: Written = {}
        self._parts: list[list[Said]] = []
        self._before: dict[tuple[int, str], str] = {}  # what a variable was before the value that is being read

    def text(self, m: Module, node: SyntaxNode | None, steps: int = 0) -> str:
        """The text an expression gives, with a sign for each part that is no written text (:meth:`beyond`)."""
        return text_of(m, node, self._declared, self.beyond, steps)

    def _declared(self, m: Module, node: SyntaxNode) -> tuple[Module, SyntaxNode] | None:
        return self.tr.requests.declared(m, node) if self._ways(m, node) is None else None

    def _ways(self, m: Module, node: SyntaxNode) -> list[OneWay] | None:
        """The values of a name or a member that may have several. Of a variable of the function :meth:`_hole` knows more: ``url = BASE + url``."""
        is_own = self.function is not None and node.type in _NAMES and self.tr.scope_of(m, node) is not None
        return self.tr.requests.ways(self.read, m, node) if not is_own else None

    def said(self, text: str) -> Said:
        """A text as it is noted."""
        if len(text) > _LONGEST or (
            text and int(max(_PART.findall(text), key=int, default="-1")) >= len(self._parts)
        ):  # it has such a sign itself
            return ANY
        parts: list[Said] = []
        for n, piece in enumerate(_PART.split(text)):
            one = self._parts[int(piece)] if n % 2 else piece
            if one in (["nothing"], ["null"]) and not _PART.fullmatch(text):  # ``/${id}``: what it is when it is asked for nobody knows
                one = ANY
            if isinstance(one, str) and parts and isinstance(parts[-1], str):
                parts[-1] += one
            elif one != "":
                parts.append(one)
        return "" if not parts else parts[0] if len(parts) == 1 else ["joined", *parts]

    def given(self, call: SyntaxNode, m: Module | None = None, steps: int = 0) -> Given:
        """What a call gives, place by place."""
        m = m or self.walker.m
        read = partial(self.text, m, steps=steps)
        arguments, found = call.child_by_field_name("arguments"), self._on(m, call)
        for i, argument in enumerate(a for a in (arguments.named_children if arguments is not None else ()) if a.type != "comment"):
            if argument.type == "spread_element":
                return [*found, ["*", ANY]]
            held = self.tr.requests.object_of(m, argument)
            if held is None:
                found.append([str(i), self.said(read(argument)) if unwrap_expression(argument).type not in FUNCTIONS else ANY])
                continue
            texts: dict[str, str] = {"": ""}  # the object itself: it is given, also an empty one
            for part in [p for p in held[1].named_children if p.type != "comment"][:_MOST_KEYS]:
                key, value = _key_and_value(part)
                if value is not None:
                    ways = self.tr.requests.ways_of_key(self.read, held, key) if key != "*" else None
                    text = self._one_of(ways, steps) if ways is not None else self.text(held[0], value, steps=steps)
                    before = texts.pop(key, None)  # the last one counts, but of two objects that are spread each can have a key
                    texts[key] = text if before is None or key != "*" else ANY
            for key in self._set_later(m, argument):
                has_none = key not in texts and not may_have(held[1], key) and not self.tr.requests.is_just_given(m, argument, held, key)
                texts[key] = self.with_later(m, argument, key, self._part("nothing") if has_none else texts.get(key, ""), steps)
            found += [[f"{i}.{key}", self.said(text)] for key, text in texts.items()]
        return found

    def _on(self, m: Module, call: SyntaxNode) -> Given:
        """The class of the object that a method is called on, as its place ``this``: ``made`` where the code around makes one of that very class,
        ``new Api().get(url)``, ``typed`` where it can be one of a class that extends it, and ``same`` for ``this.get(url)``."""
        fn = unwrap_expression(call.child_by_field_name("function"))
        of = unwrap_expression(fn.child_by_field_name("object")) if fn is not None and fn.type == "member_expression" else None
        if of is None:
            return []
        walker = self._at(m)
        if of.type in ("this", "super"):
            c = walker.class_at(of)
            return [["this", ["same", _plain(c.node_id)]]] if c is not None and c.node_id is not None and c.of_this(of) is c else []
        there, value = self.tr.requests.declared(m, of) or (m, of)
        value = unwrap_expression(value)
        is_made = value is not None and value.type == "new_expression"
        at, asked = (self._at(there), value) if is_made else (walker, of)
        kind, c = (*(at.standing_at(asked, lambda: at.infer(asked)) or ()), None, None)[:2]
        if kind != "class" or c is None or c.node_id is None:
            return []
        return [["this", ["made" if is_made else "typed", _plain(c.node_id)]]]

    def _set_later(self, m: Module, name: SyntaxNode) -> list[str]:
        """The keys of an object that code gives a value after it was made: ``init.method = "POST"``."""
        block = self._block_of(m, name)
        return [
            key
            for of, _, key in (each.partition(".") for each in (block.set_again if block is not None else ()))
            if key and of == _text(name)
        ]

    def _block_of(self, m: Module, name: SyntaxNode) -> _Block | None:
        """The one that declares a name, of the file where no other does."""
        if name.type not in _NAMES:
            return None
        scope = self.tr.scope_of(m, name)
        return self.sends.block(m, scope if scope is not None else m.tree.root_node)

    def with_later(self, m: Module, name: SyntaxNode, key: str, text: str, steps: int = 0) -> str:
        """The text of a key of an object, or what that is given later."""
        block = self._block_of(m, name) if name.type in _NAMES else None
        later = (
            [*block.set_again.get(f"{_text(name)}.{key}", ()), *block.set_again.get(f"{_text(name)}.*", ())] if block is not None else []
        )
        if not later:
            return text
        held = self.tr.requests.object_of(m, name)
        own = member(held[1], key) if held is not None else None
        first = _Value(text, held is not None and own is not None and is_number(held[0], own, self.tr.requests.declared))
        return self._either([first, *(self._set_to(m, first, each, steps) for each in later[:_MOST_RETURNS])])

    def _set_to(self, m: Module, before: _Value, given: tuple[bool, SyntaxNode | None], steps: int) -> _Value:
        """What a variable or a key is after ``url = right`` or ``url += right``, which of two numbers is their sum."""
        is_added, right = given
        if right is None:
            return _Value(ANY)
        text, declared = self.text(m, right, steps=steps + 1), self.tr.requests.declared
        counts = is_number(m, right, declared)
        if not is_added:
            return _Value(text, counts)
        is_known = before.text == "" or _PART.sub("", before.text).strip(ANY) != ""  # else ``before`` may be a number as well
        adds = not is_text(m, right, declared) if before.counts else counts and not is_known
        return _Value(ANY if adds else before.text + text)

    def _either(self, values: list[_Value]) -> str:
        """One of these. A number that is given anew is counted on, and which one it is nobody can say; ``"1"`` is a text."""
        return self._part("either", *(self.said(ANY if value.counts else value.text) for value in values))

    def beyond(self, m: Module, node: SyntaxNode, steps: int) -> str:
        """What the reader of texts cannot read."""
        if len(self._parts) > _MOST_PARTS:
            return ANY
        read = partial(self.text, m, steps=steps + 1)
        t = node.type
        if self.tr.requests.is_nothing(m, node):
            return self._part("null" if t == "null" else "nothing")
        if t in (*_NAMES, "member_expression") and (ways := self._ways(m, node)) is not None:
            return self._one_of(ways, steps + 1)
        if t in _NAMES:
            return self._hole(m, node, steps)
        if t == "member_expression":
            return self._member(m, node, steps)
        if t == "await_expression":
            return read(next(iter(node.named_children), None))
        if t == "binary_expression":
            return self._or_else(m, node, steps)
        if t == "ternary_expression":
            return self._part("either", *(self.said(read(node.child_by_field_name(side))) for side in ("consequence", "alternative")))
        if t == "subscript_expression":  # ``url.split("?")[0]``
            return self._changed(read(node.child_by_field_name("object")))
        if t == "new_expression":
            return self._url(m, node, steps)
        return self._result(m, node, steps) if t == "call_expression" else ANY

    def _one_of(self, ways: list[OneWay], steps: int) -> str:
        texts = [
            self._part("nothing") if isinstance(way, Unset) else self.text(*way, steps=steps) if way is not None else ANY for way in ways
        ]
        return texts[0] if len(texts) == 1 else self._part("either", *map(self.said, texts))

    def _part(self, kind: str, *more: Said) -> str:
        self._parts.append([kind, *more])
        return f"\2{len(self._parts) - 1}\2"

    def _changed(self, text: str) -> str:
        return self._part("changed", self.said(text)) if text.strip(ANY) else ANY

    # -- parameters ----------------------------------------------------------------------------------------------------

    def _hole(self, m: Module, name: SyntaxNode, steps: int, key: str = "") -> str:
        """The place of a parameter, or of its member *key*; or what a variable of the function is given, one time after the other."""
        scope, text = self.tr.scope_of(m, name) if self.function is not None else None, f"{_text(name)}.{key}" if key else _text(name)
        if scope is None:
            return ANY
        if (at := (scope.id, text)) in self._before:
            return self._before[at]
        first = self._first(m, name, steps, key)
        again = self.sends.block(m, scope).set_again
        later = [*again.get(text, ()), *(((False, None),) if key and (f"{_text(name)}.*" in again or _text(name) in again) else ())]
        if not later:
            return first.text if first is not None else ANY
        before = first if first is not None else _Value(ANY)
        self._before[at] = before.text  # that of ``url`` in ``url = BASE + url``
        try:
            values = [self._set_to(m, before, each, steps) for each in later[:_MOST_RETURNS]]
        finally:
            del self._before[at]
        if first is None and not key and self.tr.requests.may_be_unset(m, name):
            first = _Value(self._part("nothing"))
        return self._either([first, *values] if first is not None else values)

    def _first(self, m: Module, name: SyntaxNode, steps: int, key: str) -> _Value | None:
        """What a parameter or a variable is at the beginning; None for one that gets no value there, ``let url``."""
        found = self._place(m, name)
        read = partial(self.text, m, steps=steps + 1)
        if found is None:
            scope = self.tr.scope_of(m, name) if not key else None
            block = self.sends.block(m, scope) if scope is not None else _Block()
            declared = block.declared.get(_text(name))
            if declared is None:
                return None if _text(name) in block.set_again else _Value(ANY)  # a ``var``
            if (whole := declared.child_by_field_name("name")) is not None and whole.type != "identifier":
                return _Value(ANY)  # ``const { url } = made()``
            value = declared.child_by_field_name("value")
            return _Value(read(value), is_number(m, value, self.tr.requests.declared)) if value is not None else None
        if key and "." in found.at:  # an object in an object
            return _Value(ANY)
        self.has_holes = True
        place = _Place(f"{found.at}.{key}", None, _key_in(found.whole, key)) if key else found
        defaults: list[Said] = [self.said(read(node)) if node is not None else [] for node in (place.default, place.whole)]
        return _Value(self._part("hole", place.at, *(defaults if place.default is not None or place.whole is not None else ())))

    def of_key(self, m: Module, node: SyntaxNode, name: str) -> str:
        return self._hole(m, node, 0, name) if node.type in _NAMES else ANY

    def _place(self, m: Module, name: SyntaxNode) -> _Place | None:
        """Where a parameter of the function stands that a name means; also of ``const { method } = options``."""
        scope = self.tr.scope_of(m, name) if self.function is not None else None
        if scope is None:
            return None
        text = _text(name)
        if scope == self.function:
            for i, parameter in enumerate(parameters(scope)):
                pattern, whole = parameter.child_by_field_name("pattern") or parameter, parameter.child_by_field_name("value")
                if pattern.type == "assignment_pattern":
                    pattern, whole = pattern.child_by_field_name("left"), pattern.child_by_field_name("right")
                if pattern is not None and pattern.type == "identifier" and _text(pattern) == text:
                    return _Place(str(i), None, whole)
                if pattern is not None and pattern.type == "object_pattern" and (key := _key_of(pattern, text)) is not None:
                    return _Place(f"{i}.{key[0]}", key[1], _key_in(whole, key[0])) if key[0] else _Place(str(i), None, whole)
            return None
        declared = self.sends.block(m, scope).declared.get(text)
        pattern = declared.child_by_field_name("name") if declared is not None else None
        value = unwrap_expression(declared.child_by_field_name("value")) if declared is not None else None
        if pattern is None or pattern.type != "object_pattern" or value is None or value.type != "identifier" or _text(value) == text:
            return None
        key, whole = _key_of(pattern, text), self._place(m, value)
        if key is None or whole is None or "." in whole.at:
            return None
        return _Place(f"{whole.at}.{key[0]}", key[1], _key_in(whole.whole, key[0])) if key[0] else whole

    def _member(self, m: Module, node: SyntaxNode, steps: int) -> str:
        """``options.url`` of a parameter, ``this.base`` of a class, ``new URL(url, base).href``."""
        of, name = unwrap_expression(node.child_by_field_name("object")), _text(node.child_by_field_name("property"))
        if of is None:
            return ANY
        if of.type == "this":
            return self._field(m, node, name)
        if of.type in _NAMES and (hole := self._hole(m, of, steps, name)) != ANY:
            return hole
        return self.text(m, of, steps=steps + 1) if name == "href" else ANY

    def _field(self, m: Module, node: SyntaxNode, name: str) -> str:
        """``this.base``: what the class that the object is of gives it (:meth:`Sends._field_of`)."""
        c = self._at(m).class_at(node)
        if c is None or c.node_id is None or c.of_this(node.child_by_field_name("object")) is not c:
            return ANY
        return self._part("field", _plain(c.node_id), name)

    def _or_else(self, m: Module, node: SyntaxNode, steps: int) -> str:
        """``method ?? "GET"`` and ``options.method || "GET"``."""
        kind = {"??": "else", "||": "or"}.get(_text(node.child_by_field_name("operator")))
        if kind is None:
            return ANY
        left, right = (self.text(m, node.child_by_field_name(side), steps=steps + 1) for side in ("left", "right"))
        return self._part(kind, self.said(left), self.said(right)) if _PART.search(left) is not None or not left else left

    # -- what a function makes of a text ---------------------------------------------------------------------------------

    def _at(self, m: Module) -> _Walker:
        return self.walker if m is self.walker.m else self.tr.walker(m)

    def _result(self, m: Module, call: SyntaxNode, steps: int) -> str:
        """``getApiUrl(url)`` is what that function of the project gives back; ``url.replace(..)`` is a text that something was done to."""
        fn = unwrap_expression(call.child_by_field_name("function"))
        if fn is None:
            return ANY
        target = self._at(m).target_of(fn)
        node = self.tr.graph.get_node(target) if target is not None else None
        if node is not None:
            return self._part("result", _plain(node.id), *self.given(call, m, steps + 1)) if node.kind in _SYMBOLS else ANY
        if fn.type != "member_expression":
            return ANY
        text = self.text(m, fn.child_by_field_name("object"), steps=steps + 1)
        return text if _text(fn.child_by_field_name("property")) in _SAME_TEXT else self._changed(text)

    def _url(self, m: Module, node: SyntaxNode, steps: int) -> str:
        """``new URL(path, base)``: https://url.spec.whatwg.org/#dom-url-url"""
        made = unwrap_expression(node.child_by_field_name("constructor"))
        arguments = node.child_by_field_name("arguments")
        given = [a for a in arguments.named_children if a.type != "comment"] if arguments is not None else []
        if made is None or _text(made) != "URL" or not self.tr.is_builtin(m, made) or not given:
            return ANY
        read = partial(self.text, m, steps=steps + 1)
        return self._part("resolved", *(self.said(read(a)) for a in given[:2]))


def take_over_notes(graph: KnowledgeGraph, done: KnowledgeGraph) -> None:
    """For an update, which takes only the files that it did again from ``done``: the notes of all others."""
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and (new := done.get_node(node.id)) is not None and new is not node:
            _note(node, (new.metadata or {}).get(SENDS))


def _note(file: Node, notes: SendNotes | None) -> None:
    """Behind what else a file says of itself, as in a build from nothing: an update may have set the rest anew."""
    if notes or SENDS in (file.metadata or {}):
        file.metadata = {
            **{key: value for key, value in (file.metadata or {}).items() if key != SENDS},
            **({SENDS: notes} if notes else {}),
        }


def _around(walker: _Walker, node: SyntaxNode) -> Iterator[tuple[str, SyntaxNode]]:
    """The functions around a place that are symbols, the nearest first."""
    around = node.parent
    while around is not None:
        if around.type in FUNCTIONS and (symbol := walker.symbol_of(around)) is not None:
            yield symbol, around
        around = around.parent


def _functions_in(walker: _Walker) -> tuple[_Walker, dict[str, SyntaxNode]]:
    """The functions of a file by their symbols."""
    found: dict[str, SyntaxNode] = {}
    todo = [walker.m.tree.root_node]
    while todo:
        node = todo.pop()
        if node.type in FUNCTIONS and (symbol := walker.symbol_of(node)) is not None:
            found.setdefault(symbol, node)
        todo += [c for c in node.named_children if c.named_child_count]
    return walker, found


def _asking(said: Said) -> Iterator[tuple[str, str, str]]:
    """What a text needs from elsewhere: ``result`` with a function, or ``field`` with a class and the name."""
    if isinstance(said, list) and said:
        if said[0] in ("result", "field") and isinstance(said[1], str):
            yield str(said[0]), said[1], str(said[2]) if said[0] == "field" else ""
        for part in said[1:]:
            yield from _asking(part)


def _by_file(said: Mapping[str, _T]) -> dict[str, dict[str, _T]]:
    """By the file of each symbol."""
    found: dict[str, dict[str, _T]] = defaultdict(dict)
    for name, one in said.items():
        found[name.partition(":")[0]][name] = one
    return found


def _key_of(pattern: SyntaxNode | None, name: str) -> tuple[str, SyntaxNode | None] | None:
    """The key that ``{ url, method: verb = "GET", ...init }`` takes a name from, "" for the rest, and the default."""
    for part in pattern.named_children if pattern is not None else ():
        key, held, default = part, part, None
        if part.type == "object_assignment_pattern":
            key = held = part.child_by_field_name("left") or part
            default = part.child_by_field_name("right")
        elif part.type == "pair_pattern":
            key, held = part.child_by_field_name("key") or part, part.child_by_field_name("value") or part
            if held.type == "assignment_pattern":
                held, default = held.child_by_field_name("left") or held, held.child_by_field_name("right")
        if part.type == "rest_pattern" and part.named_children and _text(part.named_children[0]) == name:
            return "", None  # ``...init``: what is left of the whole
        if part.type != "rest_pattern" and _text(held) == name:
            return _text(key).strip("\"'"), default
    return None


def _key_in(options: SyntaxNode | None, key: str) -> SyntaxNode | None:
    """What an object literal gives a key."""
    options = unwrap_expression(options)
    parts = (
        [_key_and_value(p) for p in options.named_children if p.type != "comment"]
        if options is not None and options.type == "object"
        else []
    )
    return next((value for name, value in reversed(parts) if name == key), None)


def _key_and_value(part: SyntaxNode) -> tuple[str, SyntaxNode | None]:
    """Of a part of an object literal; the key ``*`` for one that is not known: ``...options``, ``[name]: 1``."""
    if part.type == "spread_element":
        return "*", next(iter(part.named_children), None)
    if part.type == "shorthand_property_identifier":
        return _text(part), part
    key = part.child_by_field_name("key") if part.type == "pair" else None
    if key is None or key.type == "computed_property_name":
        return "*", key
    return _text(key).strip("\"'"), part.child_by_field_name("value")


def _plain(symbol: str) -> str:
    """A path or an id without the folder that the build puts before a frontend."""
    return symbol.removeprefix(_FRONTEND)


def _text(node: SyntaxNode | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""
