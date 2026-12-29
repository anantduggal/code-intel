"""What a variable of a TypeScript or JavaScript file can hold at each place that reads it: ``let x = a; x = b`` leaves b there, and an
assignment that only some runs come to leaves both."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Container, Generator, Iterable, Iterator
from dataclasses import dataclass
from typing import NamedTuple

from tree_sitter import Node

from pipeline.ts_scopes import DECLARATIONS, FUNCTIONS, NO_CALLS, pattern_names

_NAMES = ("identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern")
#: The spaces and ends of lines beyond ASCII: https://tc39.es/ecma262/#sec-white-space and #sec-line-terminators. Every other such
#: character in the code stands in a name.
SPACES = "\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_SPACE = re.compile(b"|".join(space.encode() for space in SPACES))
_WORD = re.compile(rb"[\w$\x80-\xff]+")
_JUMPS = (b"break", b"continue", b"return", b"throw")
_LEAVES = {"break_statement": "break", "continue_statement": "continue", "return_statement": "return", "throw_statement": "throw"}
Outcome = tuple[str, str]  # how a statement is left, and the label of a jump
_GOES_ON: frozenset[Outcome] = frozenset({("on", "")})
_OF_A_LOOP: frozenset[Outcome] = frozenset({("break", ""), ("continue", "")})
_WAITS = frozenset({"await_expression", "yield_expression"})
_CALLS = _WAITS | {"call_expression", "new_expression"}
_CHAINED = frozenset({"call_expression", "member_expression", "non_null_expression", "subscript_expression"})
_FIELDS = frozenset({"field_definition", "public_field_definition"})
_HOISTED = frozenset({"function_declaration", "generator_function_declaration"})
_DECLARES = {"variable_declarator": "name", "required_parameter": "pattern", "optional_parameter": "pattern"}
_WRITES = {
    "assignment_expression": "left",
    "augmented_assignment_expression": "left",
    "for_in_statement": "left",
    "update_expression": "argument",
}
_LOOPS = frozenset({"do_statement", "for_in_statement", "for_statement", "while_statement"})
_WRAPS = frozenset({"parenthesized_expression", "non_null_expression", "as_expression", "satisfies_expression", "type_assertion"})


class Held(NamedTuple):
    """One thing a variable can hold. ``set``: the value *node*; ``declared``: what the declarator *node* gives it; ``taken``: a part of
    what the assignment *node* takes apart; ``iterated``: an element from a ``for...of`` *node*; ``own``: what the parameter, function,
    class or loop that declares it says; ``nothing``;
    ``changed``: something else, ``x += 1``."""

    how: str
    node: Node | None = None


State = frozenset[Held] | None  # None where no run comes
_NOTHING, _OWN, _CHANGED = Held("nothing"), Held("own"), Held("changed")


def _text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


def _join(a: State, b: State) -> State:
    return b if a is None else a if b is None else a | b


def _bare(node: Node | None) -> Node | None:
    """``x`` of ``(x)``, ``x!`` and ``x as T``."""
    while node is not None and node.type in _WRAPS and node.named_children:
        node = node.named_children[-1 if node.type == "type_assertion" else 0]
    return node


def _is_endless(loop: Node) -> bool:
    """Whether a loop ends only where something leaves it: ``for (;;)``, ``while (true)``."""
    test = loop.child_by_field_name("condition")
    return loop.type != "for_in_statement" and (test is None or _text(_bare(test)).rstrip(";") in ("", "true", "1"))


def _runs_later(node: Node) -> bool:
    """Whether code runs only when something calls it or makes an object."""
    return node.type in FUNCTIONS or (node.type in _FIELDS and not any(c.type == "static" for c in node.children))


def _called_immediately(function: Node) -> bool:
    if function.type not in ("function_expression", "arrow_function") or any(child.type == "async" for child in function.children):
        return False
    wrapper = function
    while wrapper.parent is not None and wrapper.parent.type == "parenthesized_expression":
        wrapper = wrapper.parent
    call = wrapper.parent
    return call is not None and call.type == "call_expression" and call.child_by_field_name("function") == wrapper


def _own_calls(node: Node) -> tuple[int, int, Iterator[Node]]:
    """For `Marks.calls`: a node, what it says itself, and the parts of it that can say more."""
    if _runs_later(node) or node.type in NO_CALLS:
        return node.id, 0, iter(())
    if node.type in _WAITS:
        return node.id, 2, iter(())
    return node.id, 1 if node.type in _CALLS else 0, iter(node.named_children)


class _Row(NamedTuple):
    """The parts of a node, and which of them do more than go on to the next one."""

    parts: list[Node]
    starts: list[int]
    calling: list[int]  # the places of those that call something
    leaving: dict[Outcome, list[int]]  # how a part can be left -> the places of those
    ending: list[int]  # the places of those after which nothing runs


class Marks:
    """What all variables of a file have in common: where each name stands, and what each statement does that does not concern them. Each
    is found once, so that a variable costs what its own places cost, however long the file is. What a node says hangs on the nodes in it, and a
    long ``else if``, ``a + b + c`` or ``.then().then()`` is nested as deep as it is long: they are gone through with a list, not by calls."""

    def __init__(self, root: Node) -> None:
        self.root = root
        source = root.text or b""
        self.at: dict[bytes, list[int]] = {}
        for word in _WORD.finditer(_SPACE.sub(lambda space: b" " * len(space[0]), source)):
            self.at.setdefault(word[0], []).append(word.start() + root.start_byte)
        self.jumps = sorted(at for word in _JUMPS for at in self.at.get(word, ()))
        self._calls: dict[int, int] = {}
        self._outcomes: dict[int, frozenset[Outcome]] = {}
        self._rows: dict[int, _Row] = {}
        self._hoisted: dict[int, set[str]] = {}

    def places(self, name: str, scope: Node) -> list[Node]:
        """Each place in a scope where a name is written as a value or a binding."""
        return [node for node in self.words(name, scope) if node.type in _NAMES]

    def words(self, name: str, scope: Node) -> list[Node]:
        """Each place where it is written at all, but for comments and texts."""
        starts, length = self.at.get(name.encode(), []), len(name.encode())
        found = []
        for start in starts[bisect_left(starts, scope.start_byte) : bisect_left(starts, scope.end_byte)]:
            node = self.root.descendant_for_byte_range(start, start + length)
            if node is not None and node.start_byte == start and node.end_byte == start + length:
                found.append(node)
        return found

    def calls(self, node: Node) -> int:
        """Whether running a node calls something, 2 when it waits for it as well; a function that it only makes is not run."""
        found = self._calls
        if node.id not in found:
            around: list[tuple[int, int, Iterator[Node]]] = []
            at, most, parts = _own_calls(node)
            while True:
                part = next(parts, None)
                if part is None:
                    found[at] = most
                    if not around:
                        break
                    inside = most
                    at, most, parts = around.pop()
                    most = max(most, inside)
                elif part.id in found:
                    most = max(most, found[part.id])
                else:
                    around.append((at, most, parts))
                    at, most, parts = _own_calls(part)
        return found[node.id]

    def row(self, node: Node) -> _Row:
        if node.id not in self._rows:
            parts = node.named_children
            leaving: dict[Outcome, list[int]] = {}
            ending = []
            for i, part in enumerate(parts):
                for outcome in (outcomes := self.outcomes(part)) - _GOES_ON:
                    leaving.setdefault(outcome, []).append(i)
                if not outcomes >= _GOES_ON:
                    ending.append(i)
            calling = [i for i, part in enumerate(parts) if self.calls(part)]
            self._rows[node.id] = _Row(parts, [part.start_byte for part in parts], calling, leaving, ending)
        return self._rows[node.id]

    def hoisted(self, block: Node) -> set[str]:
        """The names of the functions and classes that a block declares: they are there where it begins."""
        if block.id not in self._hoisted:
            declared = (c.child_by_field_name("declaration") or c if c.type == "export_statement" else c for c in self.row(block).parts)
            self._hoisted[block.id] = {_text(c.child_by_field_name("name")) for c in declared if c.type in DECLARATIONS}
        return self._hoisted[block.id]

    def outcomes(self, node: Node | None) -> frozenset[Outcome]:
        """How a statement can be left: it goes on, returns, throws, or jumps out of what is around it."""
        if node is None or _runs_later(node):
            return _GOES_ON
        if node.id not in self._outcomes:
            jumping, todo = [], [node]
            while todo:
                one = todo.pop()
                if one.id in self._outcomes or _runs_later(one):
                    continue
                i = bisect_left(self.jumps, one.start_byte)
                if i < len(self.jumps) and self.jumps[i] < one.end_byte:
                    jumping.append(one)
                    todo += one.named_children
                else:
                    self._outcomes[one.id] = _GOES_ON
            for one in reversed(jumping):  # those inside before those around them
                self._outcomes[one.id] = self._outcomes_of(one)
        return self._outcomes[node.id]

    def _outcomes_of(self, node: Node) -> frozenset[Outcome]:
        t = node.type
        if t in _LEAVES:
            return frozenset({(_LEAVES[t], _text(node.child_by_field_name("label")))})
        if t in ("if_statement", "ternary_expression"):
            return self.outcomes(node.child_by_field_name("consequence")) | self.outcomes(node.child_by_field_name("alternative"))
        body = self.outcomes(node.child_by_field_name("body"))
        if t in _LOOPS:
            goes_on = not _is_endless(node) or ("break", "") in body
            return body - _GOES_ON - _OF_A_LOOP | (_GOES_ON if goes_on else frozenset())
        if t == "labeled_statement":
            label = _text(node.child_by_field_name("label"))
            own = body & {("break", label), ("continue", label)}
            return body - own | (_GOES_ON if own else frozenset())
        if t == "switch_body":
            cases = [case for case in node.named_children if case.type in ("switch_case", "switch_default")]
            each = [self._one_after_the_other(case) for case in cases]
            found = frozenset[Outcome]().union(*each)
            goes_on = ("break", "") in found or not each or each[-1] >= _GOES_ON or all(case.type == "switch_case" for case in cases)
            return found - _GOES_ON - {("break", "")} | (_GOES_ON if goes_on else frozenset())
        if t == "try_statement":
            handler, final = node.child_by_field_name("handler"), self.outcomes(node.child_by_field_name("finalizer"))
            found = body if handler is None else body - {("throw", "")} | self.outcomes(handler)
            return found | final - _GOES_ON if final >= _GOES_ON else final  # a ``finally`` that ends, or none, adds no way on
        return self._one_after_the_other(node)

    def _one_after_the_other(self, node: Node) -> frozenset[Outcome]:
        found = _GOES_ON
        for part in node.named_children:
            found = found - _GOES_ON | self.outcomes(part)
            if not found >= _GOES_ON:
                break
        return found


def _next(places: list[int], at: int, end: int) -> int | None:
    """The first of some places from *at* on and before *end*."""
    i = bisect_left(places, at)
    return places[i] if i < len(places) and places[i] < end else None


@dataclass
class _Around:
    """A loop, ``switch`` or labelled statement that a jump can leave, and what the variable holds where one does."""

    labels: list[str]
    is_loop: bool
    is_switch: bool
    finals: int  # how many ``finally`` were open around it
    left: State = None
    again: State = None


@dataclass
class _Later:
    """A function that uses the variable, and what it can hold when the function starts."""

    node: Node
    since: int  # calls from here on may run it
    entry: frozenset[Held] = frozenset()


@dataclass
class _Immediate:
    finals: int
    returns: State = None


_Walk = Generator[tuple[Node | None, State], State, State]


class Flow:
    """Follow a variable through a scope. Callers tracking a property can supply its write sites and values."""

    def __init__(
        self,
        marks: Marks,
        scope: Node,
        name: str,
        binds: Callable[[Node], Container[str]],
        *,
        writes: dict[Node, tuple[Held, bool]] | None = None,
        reads: Iterable[Node] = (),
        takes_right: Callable[[Node, str, Held], bool | None] | None = None,
        initial: Held | None = None,
        condition: Callable[[Node], bool | None] | None = None,
        cannot_throw: Callable[[Node], bool] | None = None,
        callable_guards: bool = False,
    ) -> None:
        self.marks, self.scope, self.name = marks, scope, name
        self.reads: dict[int, set[Held]] = {}
        self.path: set[int] = set()  # the nodes around a place that means this variable
        self.later: dict[int, _Later] = {}
        self.written_later: frozenset[Held] = frozenset()  # by functions: any call may run one
        self.called: dict[Held, int] = {}  # what it holds at a call, and where the last such call ends
        self.ends: frozenset[Held] = frozenset()  # what it holds when the scope is left
        self.arounds: list[_Around] = []
        self.finals: list[Node] = []
        self.seen: list[set[Held]] = []  # what it held somewhere in each ``try`` that is open
        self.labels: list[str] = []
        self.inside: _Later | None = None
        self.declarations: list[Node] = []  # the declarators and typed parameters that bind it
        self.values = 0  # one: it keeps what its declaration gives it
        self.track_iterated = False
        self.done = False
        self.spots: list[int] = []  # where it stands
        self.writes = writes or {}
        self.track_properties = writes is not None
        self.immediate: list[_Immediate] = []
        read_sites = tuple(reads)
        self.watched = {node.id for node in read_sites}
        self.takes_right = takes_right
        self.initial = initial
        self.condition = condition
        self.cannot_throw = cannot_throw
        self.callable_guards = callable_guards
        places = (
            sorted({*self.writes, *read_sites}, key=lambda node: (node.start_byte, node.end_byte))
            if writes is not None
            else marks.places(name, scope)
        )
        self._find(binds, places)

    def at(self, name: Node) -> frozenset[Held] | None:
        """What it can hold where *name* reads it; None where no run comes."""
        self._work_out()
        found = self.reads.get(name.start_byte)
        return frozenset(found) if found is not None else None

    def at_last(self) -> frozenset[Held]:
        """What it can hold when the scope has run: what other files find."""
        self._work_out()
        return self.ends | self.written_later

    def _find(self, binds: Callable[[Node], Container[str]], places: Iterable[Node]) -> None:
        """The places that mean this variable, and the functions among what is around them."""
        # node -> None where something gives the name another meaning, else (from where on calls may run it, the first loop around it)
        known: dict[int, tuple[int | None, int | None] | None] = {self.scope.id: (None, None)}
        for place in places:
            way, node = [place], place.parent
            while node is not None and node.id not in known:
                if self.name and self.name in binds(node):
                    known[node.id] = None
                    break
                way.append(node)
                node = node.parent
            above = known[node.id] if node is not None else None
            for node in reversed(way[1:]):
                if above is not None:
                    since, loop = above
                    if _runs_later(node) and not (self.track_properties and _called_immediately(node)):
                        if since is None:
                            since = self.scope.start_byte if node.type in _HOISTED else node.start_byte if loop is None else loop
                        self.later[node.id] = _Later(node, since)
                    elif node.type in _LOOPS and loop is None:
                        loop = node.start_byte
                    above = since, loop
                known[node.id] = above
            if above is not None:
                self.path.update(node.id for node in way)
                self.spots.append(place.start_byte)
                if self.name:
                    self._note(place)

    def _note(self, place: Node) -> None:
        """Whether a place declares or sets it."""
        part, holder = place, place.parent
        while holder is not None and (holder.type.endswith("_pattern") or holder.type in _WRAPS):
            part, holder = holder, holder.parent
        if holder is not None and holder.child_by_field_name(_DECLARES.get(holder.type, "none")) == part:
            self.declarations.append(holder)
            self.values += holder.type == "variable_declarator" and holder.child_by_field_name("value") is not None
        elif holder is not None and holder.child_by_field_name(_WRITES.get(holder.type, "none")) == part:
            self.values += 2 if holder.child_by_field_name("kind") is None else 0

    def _work_out(self) -> None:
        if self.done:
            return
        self.done = True
        try:
            self._follow()
        except RecursionError:  # code nested deeper than the calls of a function are looked for
            self.reads = {spot: {_CHANGED} for spot in self.spots}
            self.ends = frozenset({_CHANGED})
        # What it has found stays. The rest is as large as the code around the variable, and nobody asks for it again.
        del self.marks
        self.path, self.spots, self.later, self.called = set(), [], {}, {}
        self.writes, self.watched = {}, set()
        self.takes_right = self.condition = self.cannot_throw = None  # these can lead back to this flow

    def _follow(self) -> None:
        later = sorted(self.later.values(), key=lambda f: f.node.start_byte)
        for f in later:  # what they write does not depend on what they find
            self.seen = [set()]
            self._run_later(f)
            self.written_later |= self.seen[0]
        self.reads, self.seen, self.called, self.ends = {}, [], {}, frozenset()
        state = self._start()
        if self.scope.type == "for_in_statement":
            state = self._loop(self.scope, state, True)
        elif self.scope.type in _WALKS:
            state = self._finish(_WALKS[self.scope.type](self, self.scope, state))
        else:
            state = _STEPS.get(self.scope.type, Flow._parts)(self, self.scope, state)
        self._leave(state)
        for f in later:
            f.entry = self.ends.union(self.written_later, (held for held, at in self.called.items() if at >= f.since))
            self._run_later(f)

    def _start(self) -> State:
        """What it holds where its scope begins."""
        if self.initial is not None:
            return frozenset({self.initial})
        scope = self.scope
        if scope.type in FUNCTIONS:
            names: set[str] = set()
            params = scope.child_by_field_name("parameters") or scope.child_by_field_name("parameter")
            for p in params.named_children if params is not None and params.named_child_count else [params]:
                pattern_names(p.child_by_field_name("pattern") or p if p is not None else None, names)
            own = _text(scope.child_by_field_name("name")) if scope.type == "function_expression" else ""
            return frozenset({_OWN if self.name in names or self.name == own else _NOTHING}) | self._hoisted(
                scope.child_by_field_name("body")
            )
        if scope.type in ("catch_clause", "class", "for_in_statement"):
            return frozenset({_OWN})
        return self._hoisted(scope) or frozenset({_NOTHING})

    def _hoisted(self, block: Node | None) -> frozenset[Held]:
        return frozenset({_OWN}) if block is not None and self.name in self.marks.hoisted(block) else frozenset()

    def _run_later(self, later: _Later) -> None:
        self.inside, self.arounds, self.finals = later, [], []
        self._parts(later.node, later.entry)
        self.inside = None

    # -- one node ------------------------------------------------------------------------------------------------------

    def _put(self, held: Held) -> State:
        for seen in self.seen:
            seen.add(held)
        return frozenset({held})

    def _call(self, node: Node, state: State, kind: int) -> State:
        """A call may run a function that writes the variable; while a function waits, the code around it goes on."""
        if state is None or not self.later or not kind:
            return state
        if self.inside is None:
            for held in state:
                self.called[held] = max(node.end_byte, self.called.get(held, 0))
        elif kind == 2:
            state |= self.inside.entry
        for seen in self.seen:
            seen |= self.written_later
        return state | self.written_later

    def _parts(self, node: Node, state: State) -> State:
        return self._finish(self._children(node, state))

    def _children(self, node: Node, state: State) -> _Walk:
        """The parts of a node one after the other. Of those that do not name the variable, only what they have in common counts."""
        row = self.marks.row(node)
        at, count = 0, len(row.parts)
        while at < count and state is not None:
            spot = bisect_left(self.spots, row.starts[at])
            here = bisect_right(row.starts, self.spots[spot]) - 1 if spot < len(self.spots) else count
            if here > at:
                state = self._pass_over(row, at, here, state)
            if here < count:
                state = yield row.parts[here], state
            at = here + 1
        return state

    def _pass_over(self, row: _Row, at: int, end: int, state: State) -> State:
        stop = _next(row.ending, at, end)
        until = end if stop is None else stop + 1
        last = bisect_left(row.calling, until) - 1
        if self.later and last >= 0 and row.calling[last] >= at:
            waits = (
                any(self.marks.calls(row.parts[i]) == 2 for i in row.calling[bisect_left(row.calling, at) : last + 1])
                if self.inside
                else False
            )
            state = self._call(row.parts[row.calling[last]], state, 2 if waits else 1)
        self._leave_by((outcome for outcome, places in row.leaving.items() if _next(places, at, until) is not None), state)
        return state if stop is None else None

    def _leave_by(self, outcomes: Iterable[Outcome], state: State) -> None:
        for how, label in outcomes:
            if how == "return":
                self._return(state)
            elif how == "throw":
                self._leave(state)
            else:
                self._go_to(label, how == "continue", state)

    def _run(self, node: Node | None, state: State) -> State:
        return self._finish(self._step(node, state))

    def _finish(self, step: _Walk) -> State:
        """A child gets the state before it runs and sends the state after it back to the parent."""
        pending = [step]
        after: State = None
        while pending:
            try:
                child, before = pending[-1].send(after)
            except StopIteration as done:
                pending.pop()
                after = done.value
            else:
                pending.append(self._step(child, before))
                after = None
        return after

    def _step(self, node: Node | None, state: State) -> _Walk:
        if state is None or node is None or node.type in NO_CALLS:
            return state
        if self.watched and node.id in self.watched:
            self.reads.setdefault(node.start_byte, set()).update(state)
        t = node.type
        if _runs_later(node):
            name = node.child_by_field_name("name")
            return self._run(name, state) if name is not None and name.type == "computed_property_name" else state
        if node.id not in self.path:
            state = self._call(node, state, self.marks.calls(node)) if self.later else state
            outcomes = self.marks.outcomes(node)
            self._leave_by(outcomes - _GOES_ON, state)
            return state if outcomes >= _GOES_ON else None
        if t in _NAMES:
            if node.id in self.path:
                self.reads.setdefault(node.start_byte, set()).update(state)
            return state
        write = self.writes.get(node) if self.writes else None
        if write is not None and t != "for_in_statement":
            if t in ("augmented_assignment_expression", "update_expression"):
                return (yield from self._changed(node, state))
            held, possible = write
            after = yield from (self._chain(node, state) if t in _CHAINED else self._children(node, state))
            if after is None:
                return None
            written = self._put(held)
            return _join(after, written) if possible else written
        if t in _WALKS:
            return (yield from _WALKS[t](self, node, state))
        run = _STEPS.get(t)
        if run is not None:
            return run(self, node, state)
        if t in _CHAINED:
            return (yield from self._chain(node, state))
        state = yield from self._children(node, state)
        return self._call(node, state, 2 if t in _WAITS else 1) if t in _CALLS else state

    def _chain(self, node: Node, state: State) -> _Walk:
        """Evaluate the receiver first. Paths stopped by ?. rejoin only after the last call."""
        links = []
        while True:
            head = node.child_by_field_name("function") or node.child_by_field_name("object") or node.named_children[0]
            links.append((node, head))
            if head.type not in _CHAINED or head in self.writes:
                break
            if state is not None and head.id in self.watched:
                self.reads.setdefault(head.start_byte, set()).update(state)
            node = head
        state = yield head, state
        ended: State = None
        for node, head in reversed(links):
            if any(c.type in ("?.", "optional_chain") for c in node.children):  # the grammar's names for one sign
                ended = _join(ended, state)
            for c in node.named_children:
                if c != head and c.type != "optional_chain":
                    state = yield c, state
            function = _bare(head) if self.track_properties and node.type == "call_expression" else None
            if function is not None and function.id in self.path and _called_immediately(function):
                active = _Immediate(len(self.finals))
                self.immediate.append(active)
                state = yield function.child_by_field_name("body"), state
                self.immediate.pop()
                state = _join(state, active.returns)
            if node.type == "call_expression":
                state = self._call(node, state, 1)
        return _join(state, ended)

    def _default(self, node: Node, state: State) -> State:
        """``{ a = b }`` and ``[a = b]``: b is found only where a is missing."""
        state = self._run(node.child_by_field_name("left"), state)
        return _join(state, self._run(node.child_by_field_name("right"), state))

    def _binds(self, pattern: Node | None) -> bool:
        names: set[str] = set()
        pattern_names(pattern, names)
        return self.name in names and pattern is not None and pattern.id in self.path

    def _declarator(self, node: Node, state: State) -> State:
        name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        state = self._run(value, state)
        if name is not None and name.type != "identifier":
            state = self._run(name, state)
        if state is None or not self._binds(name):
            return state
        if value is None:  # ``var x`` a second time changes nothing
            return state if node.parent is not None and node.parent.type == "variable_declaration" else self._put(_NOTHING)
        return self._put(Held("declared", node))

    def _assignment(self, node: Node, state: State) -> _Walk:
        left, right = _bare(node.child_by_field_name("left")), node.child_by_field_name("right")
        if left is not None and left.type == "identifier":
            guarded = _bare(right) if self.callable_guards else None
            if state and self._binds(left) and guarded is not None and guarded.type == "binary_expression":
                first = _bare(guarded.child_by_field_name("left"))
                operator = _text(guarded.child_by_field_name("operator"))
                if (
                    operator in ("||", "??", "&&")
                    and self._is_guarded_name(first)
                    and any(self._is_known_callable(prior) for prior in state)
                ):
                    state = yield first, state
                    return (yield from self._guarded_write(guarded.child_by_field_name("right"), state, operator))
            state = yield right, state
            return self._put(Held("set", right)) if state is not None and self._binds(left) else state
        state = yield left, state
        state = yield right, state
        return self._put(Held("taken", node)) if state is not None and self._binds(left) else state

    def _changed(self, node: Node, state: State) -> _Walk:
        """``x += 1``, ``x++`` and ``x ??= value``."""
        left = _bare(node.child_by_field_name("left") or node.child_by_field_name("argument"))
        right = node.child_by_field_name("right")
        state = yield left, state
        operator = _text(node.child_by_field_name("operator"))
        if state is not None and (custom := self.writes.get(node)) is not None:
            held, possible = custom
            decisions = {prior: self.takes_right(node, operator, prior) for prior in state} if self.takes_right is not None else {}
            kept = frozenset(prior for prior in state if decisions.get(prior) is not True) or None
            apply = frozenset(prior for prior in state if decisions.get(prior) is not False) or None
            if operator not in ("&&=", "||=", "??="):
                kept, apply = None, state
            after = yield right, apply
            written = self._put(held) if after is not None else None
            return _join(_join(kept, written), after) if possible else _join(kept, written)
        if self.callable_guards and state and operator in ("&&=", "||=", "??=") and self._is_guarded_name(left):
            return (yield from self._guarded_write(right, state, operator[:-1]))
        after = yield right, state
        may_stop = operator in ("&&=", "||=", "??=")
        if after is not None and left is not None and left.type == "identifier" and self._binds(left):
            after = self._put(Held("set", right) if may_stop else _CHANGED)
        return _join(state, after) if may_stop else after

    def _is_guarded_name(self, node: Node | None) -> bool:
        return node is not None and node.type == "identifier" and self._binds(node)

    @staticmethod
    def _is_known_callable(held: Held) -> bool:
        value = held.node
        if value is not None and held.how == "declared":
            value = value.child_by_field_name("value")
        value = _bare(value)
        return held.how in ("declared", "set") and value is not None and value.type in (*FUNCTIONS, "class")

    def _guarded_write(self, right: Node | None, state: State, operator: str) -> _Walk:
        if state is None:
            return None
        proven = frozenset(prior for prior in state if self._is_known_callable(prior))
        if operator == "&&":
            keep, apply = state - proven, state
        else:
            keep, apply = state, state - proven
        after = yield right, apply or None
        return _join(keep or None, self._put(Held("set", right)) if after is not None else None)

    def _binary(self, node: Node, state: State) -> _Walk:
        state = yield node.child_by_field_name("left"), state
        after = yield node.child_by_field_name("right"), state
        return _join(state, after) if _text(node.child_by_field_name("operator")) in ("&&", "||", "??") else after

    def _either(self, node: Node, state: State) -> _Walk:
        """``if`` and ``a ? b : c``."""
        condition = node.child_by_field_name("condition")
        state = yield condition, state
        known = self.condition(condition) if state is not None and condition is not None and self.condition is not None else None
        if self.callable_guards and known is None and state:
            test = _bare(condition)
            negated = test is not None and test.type == "unary_expression" and _text(test.child_by_field_name("operator")) == "!"
            name = _bare(test.child_by_field_name("argument")) if negated and test is not None else test
            if self._is_guarded_name(name):
                unknown = frozenset(prior for prior in state if not self._is_known_callable(prior))
                yes_state, no_state = (unknown or None, state) if negated else (state, unknown or None)
                yes = yield node.child_by_field_name("consequence"), yes_state
                no = yield node.child_by_field_name("alternative"), no_state
                return _join(yes, no)
        yes = (yield node.child_by_field_name("consequence"), state) if known is not False else None
        no = (yield node.child_by_field_name("alternative"), state) if known is not True else None
        return _join(yes, no)

    def _loop(self, node: Node, state: State, is_scope: bool = False) -> State:
        around = _Around(self._taken_labels(), True, False, len(self.finals))
        self.arounds.append(around)
        test, body = node.child_by_field_name("condition"), node.child_by_field_name("body")
        test_last, step = node.type == "do_statement", node.child_by_field_name("increment")
        endless = _is_endless(node)
        if node.type == "for_statement":
            state = self._run(node.child_by_field_name("initializer"), state)
        elif node.type == "for_in_statement":
            state = self._run(node.child_by_field_name("right"), state)
        entry, out = state, None
        while True:
            now = entry
            if not test_last:
                now = self._run(test, now)
                out = None if endless else now
            if node.type == "for_in_statement" and now is not None:
                now = self._each(node, now, is_scope)
            now = _join(self._run(body, now), around.again)
            if test_last:
                now = self._run(test, now)
                out = None if endless else now
            again = _join(entry, self._run(step, now))
            if again == entry:
                break
            entry = again
        self.arounds.pop()
        return _join(out, around.left)

    def _each(self, node: Node, state: State, is_scope: bool) -> State:
        if any(c.type == "await" for c in node.children):
            state = self._call(node, state, 2)
        left = _bare(node.child_by_field_name("left"))
        if is_scope:
            return self._put(_OWN)
        if node.child_by_field_name("kind") is None and left is not None and left.type != "identifier":
            state = self._run(left, state)
        if state is not None and (write := self.writes.get(node)) is not None:
            held, possible = write
            written = self._put(held)
            return _join(state, written) if possible else written
        held = Held("iterated", node) if self.track_iterated and any(c.type == "of" for c in node.children) else _CHANGED
        return self._put(held) if self._binds(left) else state

    def _switch(self, node: Node, state: State) -> State:
        """The body of a ``switch``. The tests run one after the other until one fits, wherever ``default`` stands: that comes last. A
        case starts from there or from the end of the case above it."""
        around = _Around(self._taken_labels(), False, True, len(self.finals))
        self.arounds.append(around)
        cases = [case for case in node.named_children if case.type in ("switch_case", "switch_default")]
        starts: list[State] = []
        for case in cases:
            state = self._run(case.child_by_field_name("value"), state)
            starts.append(state)
        starts = [state if case.type == "switch_default" else start for case, start in zip(cases, starts, strict=True)]
        running = None
        for case, start in zip(cases, starts, strict=True):
            value, running = case.child_by_field_name("value"), _join(running, start)
            for c in case.named_children:
                running = self._run(c, running) if c != value else running
        self.arounds.pop()
        has_default = any(case.type == "switch_default" for case in cases)
        return _join(_join(running, around.left), None if has_default else state)

    def _taken_labels(self) -> list[str]:
        labels, self.labels = self.labels, []
        return labels

    def _labelled(self, node: Node, state: State) -> State:
        label, body = _text(node.child_by_field_name("label")), node.child_by_field_name("body")
        if body is not None and body.type in _LOOPS | {"labeled_statement"}:
            self.labels.append(label)
            state = self._run(body, state)
            self.labels.clear()
            return state
        around = _Around([label], False, False, len(self.finals))
        self.arounds.append(around)
        state = self._run(body, state)
        self.arounds.pop()
        return _join(state, around.left)

    def _jump(self, node: Node, state: State) -> State:
        self._go_to(_text(node.child_by_field_name("label")), node.type == "continue_statement", state)
        return None

    def _go_to(self, label: str, goes_on: bool, state: State) -> None:
        for around in reversed(self.arounds):
            if label in around.labels if label else around.is_loop or (around.is_switch and not goes_on):
                state = self._through_finals(state, around.finals)
                if goes_on:
                    around.again = _join(around.again, state)
                else:
                    around.left = _join(around.left, state)
                return
        self._leave(self._through_finals(state, 0))

    def _leaves(self, node: Node, state: State) -> State:
        """``return`` and ``throw``."""
        state = self._parts(node, state)
        if node.type == "return_statement":
            self._return(state)
        else:
            self._leave(state)
        return None

    def _return(self, state: State) -> None:
        if self.immediate:
            active = self.immediate[-1]
            active.returns = _join(active.returns, self._through_finals(state, active.finals))
        else:
            self._leave(self._through_finals(state, 0))

    def _leave(self, state: State) -> None:
        if self.inside is None:
            self.ends |= state or frozenset()

    def _through_finals(self, state: State, down_to: int) -> State:
        """What a jump out of ``try`` blocks holds after their ``finally``, innermost first."""
        finals = self.finals
        for i in range(len(finals) - 1, down_to - 1, -1):
            self.finals = finals[:i]
            state = self._run(finals[i], state)
        self.finals = finals
        return state

    def _try(self, node: Node, state: State) -> State:
        handler, final = node.child_by_field_name("handler"), node.child_by_field_name("finalizer")
        body = node.child_by_field_name("body")
        if state is None:
            return None
        if body is not None and self.cannot_throw is not None and self.cannot_throw(body):
            return self._run(final, self._run(body, state))
        if final is not None:
            self.finals.append(final)
        self.seen.append(set(state))
        after = self._run(body, state)
        thrown = frozenset(self.seen.pop())
        if handler is not None:
            self.seen.append(set(thrown))
            after = _join(after, self._run(handler, thrown))
            thrown = frozenset(self.seen.pop())
        if final is None:
            return after
        self.finals.pop()
        self._leave(self._run(final, thrown))  # on its way out with what was thrown
        return self._run(final, after)


_WALKS: dict[str, Callable[[Flow, Node, State], _Walk]] = {
    "binary_expression": Flow._binary,
    "if_statement": Flow._either,
    "ternary_expression": Flow._either,
    "assignment_expression": Flow._assignment,
    "augmented_assignment_expression": Flow._changed,
    "update_expression": Flow._changed,
}

_STEPS: dict[str, Callable[[Flow, Node, State], State]] = {
    "assignment_pattern": Flow._default,
    "object_assignment_pattern": Flow._default,
    "variable_declarator": Flow._declarator,
    "do_statement": Flow._loop,
    "for_in_statement": Flow._loop,
    "for_statement": Flow._loop,
    "while_statement": Flow._loop,
    "switch_body": Flow._switch,
    "labeled_statement": Flow._labelled,
    "break_statement": Flow._jump,
    "continue_statement": Flow._jump,
    "return_statement": Flow._leaves,
    "throw_statement": Flow._leaves,
    "try_statement": Flow._try,
}
