"""Call tracing: passes."""

from __future__ import annotations

import functools
import itertools
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from tree_sitter import Node as SyntaxNode
from tree_sitter import Parser, Query

from code_intel.constants import CONSTRUCTOR_INIT, MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline._call_tracing.bindings import _NOBODY_KNOWS
from pipeline._call_tracing.dispatch import _DISPATCH_IF, _on_class_object, _resolve_guarded, _resolve_tier3, _text_target
from pipeline._call_tracing.expressions import _CONTEXT_MANAGER_HOOKS
from pipeline._call_tracing.imports import _has_method, _links
from pipeline._call_tracing.model import _FIELD, _USED, PY_LANGUAGE, _is_property, _is_typing_only
from pipeline._call_tracing.scope_syntax import _LOCAL_BINDING_TYPES, _SCOPE_NODES, _build_edge_metadata, _names_bound_by, _param_names
from pipeline._call_tracing.type_text import _holds_class
from pipeline.checker import TIER as CHECKER
from pipeline.checker import Answers, Declaration
from pipeline.languages.of_file import is_python
from pipeline.parse_cache import cached_parse
from pipeline.py_declared_types import name_text, scope_statements
from pipeline.py_field_links import FieldLinks, Fields, Place, declared_in, given_to_fields, one_line, use_of, user_of, where
from pipeline.py_imports import records
from pipeline.py_variables import variable_id
from pipeline.source import Places, python_literal
from pipeline.syntax_search import captures

if TYPE_CHECKING:
    from pipeline._call_tracing.model import RawCall
    from pipeline._call_tracing.resolver import _ClassResolver


class _VariableUses:
    """Who reads and who sets a variable of a module (:mod:`pipeline.py_variables`): beside the answers for every other name, which stay
    as they are."""

    def __init__(self, graph: KnowledgeGraph, classes: _ClassResolver) -> None:
        self._classes, self.links = classes, FieldLinks()
        self._found: dict[tuple[object, ...], tuple[list[str], bool]] = {}
        sources = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and is_python(n)]
        self._lines = {n.id: n.start_line for n in graph.iter_nodes() if n.kind == NodeKind.VARIABLE}
        names = {variable.rsplit(":", 2)[1] for variable in self._lines}
        imported = (pair for n in sources for imp in records(n) for pair in imp.get("names") or () if pair[0] in names)
        classes.names_of_variables = frozenset(names | {pair[1] for pair in imported if len(pair) > 1 and pair[1]})

    def note(self, call: RawCall) -> bool:
        """Whether the use is surely one of a variable; its links are kept."""
        dotted = f"{call.receiver}.{call.call_name}" if call.call_type == "attribute" else call.call_name
        if call.call_name not in self._classes.names_of_variables or call.call_type not in ("simple", "attribute"):
            return False
        if call.unread or call.postponed or dotted.partition(".")[0] in call.local_names:
            return False
        surely = False
        for does in ([EdgeType.WRITES] if call.only_sets or call.sets is not None else []) + ([] if call.only_sets else [EdgeType.READS]):
            key = (call.caller_node_id, call.read_in, dotted, does)
            if key not in self._found:
                self._found[key] = self._classes.ways.answers(
                    lambda does=does: self._variable(call.caller_file, dotted, reads=does == EdgeType.READS)
                )
            found, unsure = self._found[key]
            targets = [each for each in found if each]
            surely = bool(targets) and not unsure
            for target in targets:
                sure = surely and not call.one_of
                if does == EdgeType.READS:
                    self.links.add(call.caller_node_id, target, does, _place_of_use(call), sure=sure)
                elif call.sets is not None and not (
                    call.caller_node_id.endswith(f":{NodeKind.FILE}") and call.call_line == self._lines[target]
                ):
                    self.links.add(call.caller_node_id, target, does, _place_of_use(call), call.sets, sure)
        return surely

    def _variable(self, path: str, dotted: str, *, reads: bool) -> str:
        """The variable that a name of the file, or ``lib.router``, is: of the file itself, or of the one that it is imported from. Who sets it
        sets that one; who *reads* it gets what bound the name last there, which can be an import (``ways_to``)."""
        own = () if "." in dotted else ((path, dotted),)
        at = self._first(itertools.chain(own, self._classes._origins(self._classes._value_origin(path, dotted))))
        seen = set[tuple[str, str]]()
        while reads and at is not None and at not in seen:
            seen.add(at)
            if (way := self._classes.ways.take(self._classes.ways_to(*at), False)) is None:
                break
            at = self._first(self._classes._origins(way)) if way[0] else None
        return variable_id(*at) if at is not None else ""

    def _first(self, origins: Iterable[tuple[str, str]]) -> tuple[str, str] | None:
        """The first of these files and names that has a variable."""
        for each in origins:
            self._classes._note(each[0])
            if variable_id(*each) in self._lines:
                return each
        return None


_CLASS_PATTERNS = Query(PY_LANGUAGE, "(class_pattern) @pattern")


class _FieldUses:
    """Who reads and who sets a field, where no type checker is asked: whose field ``cart.size`` is, is the question whose method
    ``cart.size()`` would be."""

    def __init__(self, graph: KnowledgeGraph, classes: _ClassResolver, files: set[str] | None) -> None:
        self._graph, self._classes = graph, classes
        held = defaultdict[str, dict[int, str]](dict)
        for node in graph.iter_nodes():
            if node.kind == NodeKind.CLASS and is_python(node) and node.start_line and (files is None or node.file_path in files):
                held[node.file_path][node.start_line] = node.id
        asked = files if files is not None else held.keys()
        named = (each for path in sorted(held) for each in declared_in(path, held[path], classes._defs(path)))
        declared = [
            each for each in named if classes.lookup(each.owner, each.name) is None
        ]  # ``self.size = 4`` of a property runs its setter
        self._links = FieldLinks()
        self._places = functools.cache(lambda path: Places(classes._source(path)))
        Fields(graph, classes._lineage, asked).declare(declared, self._links, self._places)
        self._links.into(graph)
        for node in graph.iter_nodes():
            if node.kind == NodeKind.FIELD and is_python(node):
                classes.fields[(node.metadata or {})["owner"], node.name] = node.id
        self._names = {name for _, name in classes.fields}
        self._links, self._seen = FieldLinks(), dict[tuple[object, ...], list[tuple[str, bool]]]()
        self._made: dict[str, dict[str, tuple[bool, tuple[str, ...]]]] = {}

    def note(self, call: RawCall) -> None:
        if call.call_name not in self._names or call.call_type in ("simple", "path", "named") or call.unread or call.postponed:
            return
        key = (
            call.caller_node_id,
            call.read_in,
            call.call_type,
            call.receiver,
            *(call.attr_chain or ()),
            call.receiver_hint,
            call.ordinary_hint,
            call.ordinary_guard_at,
            call.ordinary_guard_steps,
            call.guarded,
            call.one_of,
            call.call_name,
        )
        if key not in self._seen:
            self._seen[key] = self._fields_of(call)
        at = _place_of_use(call)
        for target, sure in self._seen[key]:
            if not call.only_sets:
                self._links.add(call.caller_node_id, target, EdgeType.READS, at, sure=sure)
            if call.sets is not None:
                self._links.add(call.caller_node_id, target, EdgeType.WRITES, at, call.sets, sure)

    def _fields_of(self, call: RawCall) -> list[tuple[str, bool]]:
        """The fields that the attribute can be, each with whether it is that one for certain."""
        name = f"{_FIELD}{call.call_name}"
        classes, asked = self._classes, replace(call, call_name=name, attr_chain=[*call.attr_chain[:-1], name] if call.attr_chain else None)
        classes.imports.own = classes.own_imports.seen_from(call.read_in or call.caller_node_id)
        found, unsure, _, _ = _resolve_guarded(
            asked, classes, lambda raw: _resolve_tier3(raw, classes.methods, classes.imports, classes.same_file, self._graph, classes)
        )
        others = classes.beside - {_NOBODY_KNOWS}
        unsure = unsure or call.one_of or any(_has_method(each, call.call_name) for each in others)
        return [(edge.target_id, edge.confidence > MAY_RUN) for edge in _links(found, unsure)]

    def note_built(self, call: RawCall, links: Sequence[Edge]) -> None:
        """``Order(4)`` and ``Order(total=4)`` set the fields that the constructor keeps them in."""
        built = [edge for edge in links if edge.target_id.endswith(f":{NodeKind.CLASS}")]
        made = {edge.target_id: parameters for edge in built if (parameters := self._parameters(edge.target_id))}
        if not made or call.span is None:
            return
        line, column, end_line, end_column = call.span
        tree = cached_parse(Parser(PY_LANGUAGE), self._classes._source(call.caller_file))
        node = tree.root_node.descendant_for_point_range((line - 1, column), (end_line - 1, end_column))
        arguments = node.child_by_field_name("arguments") if node is not None and node.type == "call" else None
        if node is None or arguments is None:
            return
        named = [(name_text(a.child_by_field_name("name")), a, True) for a in arguments.named_children if a.type == "keyword_argument"]
        for edge in built:
            self._note_lineage(edge.target_id)
            parameters = made.get(edge.target_id, {})
            places = [(name, by_place) for name, (by_place, _) in parameters.items()]
            for name, part, sure in [*given_to_fields(node, places), *named] if parameters else ():
                for kept in parameters.get(name, (False, ()))[1]:
                    if (target := self._classes.lookup(edge.target_id, f"{_FIELD}{kept}")) is not None:
                        sure = sure and len(links) == 1 and edge.confidence > MAY_RUN
                        value = part.child_by_field_name("value") if part.type == "keyword_argument" else part
                        self._links.add(
                            call.caller_node_id, target, EdgeType.WRITES, self._place(call.caller_file, part, kept), one_line(value), sure
                        )

    def _place(self, path: str, part: SyntaxNode, field: str) -> Place:
        """Where ``Order(total=4)`` or ``case Order(total=t)`` uses the field: at its name, if it stands there."""
        name = part.named_children[0] if part.type in ("keyword_argument", "keyword_pattern") else None
        return where(self._places(path), name if name is not None and name_text(name) == field else None, part)

    def _note_lineage(self, class_id: str) -> None:
        """What a class above declares decides, too: a change of it is a change for who builds this one."""
        for cid in self._classes._lineage(class_id):
            self._classes._note(cid.rsplit(":", 2)[0])

    def _parameters(self, class_id: str) -> dict[str, tuple[bool, tuple[str, ...]]]:
        """The parameters of a class's constructor, each with whether it can be given by its place, and the fields that it is kept in."""
        if class_id not in self._made:
            classes, lineage = self._classes, self._classes._lineage(class_id)
            own = classes.runs_to_make(class_id, "__init__")
            if own is not None:
                self._made[class_id] = self._kept_by(own)
            elif classes.lookup(class_id, "__new__") is not None:
                self._made[class_id] = {}
            else:  # Python makes it, or a library does: by their places only the fields of a dataclass and a named tuple
                by_place = [cid for cid in lineage if self._is_by_place(cid)]
                asked = reversed(by_place or lineage)
                self._made[class_id] = {
                    name: (place, (name,)) for cid in asked for name, place in self._fields_in(cid, bool(by_place)).items()
                }
        return self._made[class_id]

    def _matched(self, class_id: str) -> list[tuple[str, bool]]:
        """What ``case Row(a, b)`` reads by its place: the names in ``__match_args__``, or those that a dataclass and a named tuple have there."""
        for cid in self._classes._lineage(class_id):
            if (field := self._classes.fields.get((cid, "__match_args__"))) is not None:
                node = self._graph.get_node(field)
                try:
                    names = python_literal(((node.metadata if node is not None else None) or {}).get("default") or "()")
                except (ValueError, SyntaxError):  # worked out as the class is made
                    return []
                return [(name, True) for name in names if isinstance(name, str)] if isinstance(names, tuple) else []
            if self._is_by_place(cid):
                return [(name, True) for name, (place, _) in self._parameters(cid).items() if place]
        return []

    def _note_patterns(self, path: str) -> None:
        source = self._classes._source(path)
        root = cached_parse(Parser(PY_LANGUAGE), source).root_node if b"case" in source else None
        for pattern in captures(_CLASS_PATTERNS, root).get("pattern", ()) if root is not None else ():
            user = user_of(self._graph, path, pattern)
            self._classes.imports.own = self._classes.own_imports.seen_from(user)
            found, unsure = self._classes.ways.answers(
                functools.partial(self._classes.class_ref, name_text(pattern.named_children[0]), path)
            )
            for cls in filter(None, found):
                self._note_lineage(cls)
                for name, part, sure in given_to_fields(pattern, self._matched(cls)):
                    if (target := self._classes.lookup(cls, f"{_FIELD}{name}")) is not None:
                        self._links.add(
                            user, target, EdgeType.READS, self._place(path, part, name), sure=sure and not unsure and len(found) == 1
                        )

    def _kept_by(self, method_id: str) -> dict[str, tuple[bool, tuple[str, ...]]]:
        """``def __init__(self, total): self.total = total``: outside any branch, where no statement before it sets ``total`` to something else,
        and none behind it the field."""
        written, _ = self._written(method_id)
        body = written.child_by_field_name("body") if written is not None else None
        if written is None or body is None:
            return {}
        own, *names = [*_param_names(written.child_by_field_name("parameters"))] or [""]
        as_given, kept = set(names), dict[str, str]()  # field -> the parameter
        for statement in body.named_children:
            for again in _own_fields_set(statement, own):
                kept.pop(again, None)
            stored = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else statement
            target, value = (
                (stored.child_by_field_name(part) for part in ("left", "right")) if stored.type == "assignment" else (None, None)
            )
            if target is not None and value is not None and target.type == "attribute" and value.type == "identifier":
                if name_text(target.child_by_field_name("object")) == own and name_text(value) in as_given:
                    kept[name_text(target.child_by_field_name("attribute"))] = name_text(value)
            as_given -= _bound_anywhere_in(statement)
        return {name: (by_place, tuple(at for at, held in kept.items() if held == name)) for name, by_place in _given_by(written)}

    def _written(self, class_id: str) -> tuple[SyntaxNode | None, str]:
        node = self._graph.get_node(class_id)
        return (self._classes._defs(node.file_path).get(node.start_line or 0), node.file_path) if node is not None else (None, "")

    def _is_by_place(self, class_id: str) -> bool:
        """Whether it is a dataclass or a named tuple, by the imports of its file."""
        if (options := self._classes.dataclass_options(class_id)) is not None:
            return options.get("kw_only") is not True
        written, path = self._written(class_id)
        bases = written.child_by_field_name("superclasses") if written is not None else None
        return any(
            self._classes.typing_name(path, name_text(base)) == "NamedTuple" for base in (bases.named_children if bases is not None else ())
        )

    def _fields_in(self, class_id: str, by_place: bool) -> dict[str, bool]:
        """The fields with a type in the body of a class that its constructor takes, in their order."""
        written, path = self._written(class_id)
        body = written.child_by_field_name("body") if written is not None else None
        found: dict[str, bool] = {}
        for statement, _ in scope_statements(body) if body is not None else ():
            stored = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
            name, written_type = (
                (stored.child_by_field_name(part) for part in ("left", "type"))
                if stored is not None and stored.type == "assignment"
                else (None, None)
            )
            if stored is None or name is None or written_type is None or name.type != "identifier":
                continue
            kind = self._classes.typing_name(path, name_text(written_type).partition("[")[0])
            if kind is None and ("dataclasses", "KW_ONLY") in self._classes.imported_as(path, name_text(written_type)):
                by_place = False  # those behind it are given by their names alone
                continue
            value = stored.child_by_field_name("right")
            options = value.child_by_field_name("arguments") if value is not None and value.type == "call" else None
            if kind != "ClassVar" and not _has_option(options, "init", "false"):
                found[name_text(name)] = by_place and not _has_option(options, "kw_only", "true")
        return found

    def done(self, path: str) -> None:
        """At the end of a file."""
        self._note_patterns(path)
        self._links.into(self._graph)
        self._links = FieldLinks()
        self._seen.clear()


def _in_statement(statement: SyntaxNode, kinds: Collection[str]) -> Iterator[SyntaxNode]:
    """The nodes of these kinds in a statement, itself among them; not those in a function or class inside."""
    todo = [statement]
    while todo:
        node = todo.pop()
        if node.type in kinds:
            yield node
        todo += [child for child in node.named_children if child.type not in _SCOPE_NODES]


def _bound_anywhere_in(statement: SyntaxNode) -> set[str]:
    return {name for node in _in_statement(statement, _LOCAL_BINDING_TYPES) for name in _names_bound_by(node)}


def _own_fields_set(statement: SyntaxNode, own: str) -> set[str]:
    """The ``x`` of each ``own.x`` that a statement sets or deletes."""
    parts = (
        (node.child_by_field_name("object"), node.child_by_field_name("attribute")) for node in _in_statement(statement, ("attribute",))
    )
    return {
        name_text(name) for held, name in parts if held is not None and name is not None and name_text(held) == own and use_of(name).writes
    }


def _given_by(function: SyntaxNode) -> list[tuple[str, bool]]:
    """The parameters behind a method's own object, each with whether a call can give it by its place."""
    found: list[tuple[str, bool]] = []
    parameters, by_place = function.child_by_field_name("parameters"), True
    for each in [p for p in parameters.named_children if p.type != "comment"][1:] if parameters is not None else ():
        name = each.child_by_field_name("name") or (each.named_children[0] if each.type == "typed_parameter" else each)
        by_place = by_place and name.type not in ("list_splat_pattern", "keyword_separator")
        if name.type == "identifier":
            found.append((name_text(name), by_place))
    return found


def _has_option(arguments: SyntaxNode | None, name: str, value: str) -> bool:
    """Whether a call gives ``name=<value>``, a constant by its kind in the syntax tree (``true``)."""
    options = [a for a in (arguments.named_children if arguments is not None else ()) if a.type == "keyword_argument"]
    given = [a.child_by_field_name("value") for a in options if name_text(a.child_by_field_name("name")) == name]
    return any(each is not None and each.type == value for each in given)


_DISPATCH_TIER = "override_dispatch"


_INIT_TIER = CONSTRUCTOR_INIT


#: What Python may run to make an object, in its order (``_ClassResolver.runs_to_make``).
_MAKERS = ("__new__", "__init__", "__post_init__")


_FUZZY_TIER = "global_fuzzy"


#: File node metadata: its calls on a value of just one class, unless a class below one of those named has a member of its own by the
#: name: [caller, target, class of the value, [[class, member], ...], the link's metadata]. Override dispatch decides on every build.
_MADE_UNLESS = "made_unless"


#: File node metadata: its ``self.x(...)`` calls that no method of the class or its bases answers, for each caller
#: [caller, class, [[x, line, argument count, place], ...]]. Override dispatch reads them on every build, for a subclass that
#: comes later answers one.
_OPEN_SELF_CALLS = "open_self_calls"


#: Text calls with a runtime receiver whose declared class has no indexed hook: [caller, class, link metadata].
_OPEN_TEXT_CALLS = "open_text_calls"


def _through_aliases(calls: list[RawCall], classes: _ClassResolver) -> Iterator[RawCall]:
    """*calls*, and for each name of an annotation that is a type alias (``SessionDep = Annotated[Session,
    Depends(get_db)]``) what the alias's value calls and is handed, for the def that names it."""
    for call in calls:
        if call.call_type != "annotation":
            yield call
            continue
        for used in classes.alias_uses(call.caller_file, call.call_name) if classes.is_type(call.caller_file, call.no_type_if) else ():
            if used.as_value:
                yield replace(used, caller_node_id=call.caller_node_id, call_line=call.call_line)
            else:
                yield replace(used, for_def=call.caller_node_id, call_line=call.call_line, postponed=True)


_BY_NAME = frozenset({"same_file", "import_resolved"})


def _said(call: RawCall, answers: Answers, symbol: Callable[[Declaration], str | None], classes: _ClassResolver) -> dict[str, bool] | None:
    """What the checker says that a name leads to, each with whether it is that in every case; {}: nothing of the repository. None
    where it says nothing, or names something the graph has no symbol for (a variable that holds the function)."""
    if call.at is None:
        return None
    declared = answers.at(call.caller_file, *call.at)
    if declared is None:
        return None
    if call.span is not None and (called := answers.called(call.caller_file, call.span, later=call.via_alias is not None)) is not None:
        declared = called
    targets = {node_id: all(d.everywhere for d in declared if symbol(d) == node_id) for d in declared if (node_id := symbol(d)) is not None}
    if len(targets) < len({(d.file, d.line) for d in declared}) or any(classes.is_replaced(t, call.caller_file) for t in targets):
        return None
    return targets


def _checked(
    call: RawCall, ours: list[Edge], targets: dict[str, bool], graph: KnowledgeGraph, classes: _ClassResolver, sure: bool
) -> list[Edge]:
    """The links of a name after the checker was asked: to the ``targets`` it says, with what our own rules know of the same link.

    What our rules follow by its name alone, with certainty, stands: a definition of the file, or what an import binds. Of a name that
    is bound twice pyrefly takes the first import, Python the last; and a link to a library's module is ours, too.

    ``sure`` is False where no type can decide: one of several imports binds a name on the way (``try``, ``if``, a folder that
    nothing names). Then what the checker says is one more that may be meant, beside ours."""
    if sure and len(ours) == 1 and ours[0].confidence == 1.0 and (ours[0].metadata or {}).get("resolution_tier") in _BY_NAME:
        return ours
    known = {edge.target_id: edge for edge in ours}
    out = [] if sure else [edge for edge in ours if edge.target_id not in targets]
    for target, everywhere in targets.items():
        confidence = 1.0 if sure and len(targets) == 1 and everywhere else MAY_RUN
        edge = known.get(target)
        if target == call.caller_node_id and edge is None:
            continue  # a function that calls itself
        if edge is None:
            meta = _build_edge_metadata(call, CHECKER)
            if target.endswith(f":{NodeKind.METHOD}") and call.call_type not in ("simple", "super_method"):
                path, qualified, _ = target.rsplit(":", 2)
                meta["dispatch_from"] = f"{path}:{qualified.rpartition('.')[0]}:{NodeKind.CLASS}"
            edge = Edge(source_id=call.caller_node_id, target_id=target, type=EdgeType.CALLS, confidence=confidence, metadata=meta)
            if call.as_value:
                edge = _as_reference(
                    edge, graph, only_sets=call.only_sets, on_class=functools.partial(_on_class_object, call, classes), as_base=call.as_base
                )
        elif edge.metadata is not None:
            edge = replace(edge, confidence=confidence, metadata={**edge.metadata, "resolution_tier": CHECKER})
        if edge is not None:
            out.append(edge)
    return out


def _is_open_self_call(call: RawCall) -> bool:
    """Whether an unresolved call may run a subclass's method or build a class an attribute holds."""
    return call.on_own and call.enclosing_class_id is not None and not call.as_value


def is_fuzzy(edge: Edge) -> bool:
    return (edge.metadata or {}).get("resolution_tier") == _FUZZY_TIER


def _set_own(call: RawCall, graph: KnowledgeGraph, setters: FieldLinks) -> None:
    """``LIMIT = 4`` where that is the name of the file: in a function that says ``global LIMIT``, and at the top of the file, but for the
    line that the constant has there."""
    constant = graph.get_node(f"{call.caller_file}:{call.call_name}:{NodeKind.CONSTANT}")
    if constant is None or call.call_name in call.local_names or call.sets is None:
        return
    if call.caller_node_id.endswith(f":{NodeKind.FILE}") and call.call_line == constant.start_line:
        return
    setters.add(call.caller_node_id, constant.id, EdgeType.WRITES, _place_of_use(call), call.sets)


def _place_of_use(call: RawCall) -> Place:
    """Where the field or the constant is named; ``f()`` after ``f = self.price`` has another name, so it is the line alone."""
    return call.call_at if call.call_at is not None and call.via_alias is None else (call.call_line,)


def _as_reference(
    edge: Edge,
    graph: KnowledgeGraph,
    only_sets: bool = False,
    on_class: Callable[[], bool] = lambda: False,
    as_base: bool = False,
) -> Edge | None:
    """A name that is read without being called, resolved as a call to it would be, with the call's metadata (``call_line``
    is where it stands): a ``REFERENCES`` edge to the function, method, class or constant. A property read through an instance runs
    its getter: a ``CALLS`` edge of call type ``property`` that keeps ``dispatch_from``, so it reaches the getter's overrides as a
    method call reaches a method's; *on_class* (``Box.size``, ``cls.size``) gives the property object, which runs nothing: a value used, as any
    other. *only_sets*: what a module holds (``lib.LIMIT = 9``), or the property that such a write runs, its setter or deleter, or the error that it has none. *as_base*, no class: ``EXTENDS`` says that. Never by a fuzzy match on the name alone (``global_fuzzy``), and never to the scope
    itself."""
    meta = edge.metadata or {}
    if is_fuzzy(edge) or edge.source_id == edge.target_id:
        return None
    if meta.get("call_type") in ("path", "named"):
        return edge
    kind, named = edge.target_id.rpartition(":")[2], graph.get_node(edge.target_id)
    is_property = _is_property(named)
    if kind not in _USED or (only_sets and kind == NodeKind.METHOD and not is_property) or (as_base and kind == NodeKind.CLASS):
        return None
    kept = {k: v for k, v in meta.items() if k != "arg_count"}
    if is_property:
        if only_sets and _keeps_what_is_set(named):
            return None
        if not on_class():  # ``dispatch_from`` stays: a read through a base type reaches every override, as a method call does.
            return Edge(
                source_id=edge.source_id,
                target_id=edge.target_id,
                type=EdgeType.CALLS,
                confidence=edge.confidence,
                metadata=kept | {"call_type": "property"},
            )
        kept.pop(_DISPATCH_IF, None)  # and ``k.size`` of a ``k: type[Box]`` every override as well: k may be a class below
    else:
        for mark in ("dispatch_from", _DISPATCH_IF):
            kept.pop(mark, None)
    return Edge(source_id=edge.source_id, target_id=edge.target_id, type=EdgeType.REFERENCES, confidence=edge.confidence, metadata=kept)


def _keeps_what_is_set(prop: Node | None) -> bool:
    """A ``cached_property``: a write puts the value beside it and runs nothing (the documentation of ``functools``)."""
    decorators = (prop.decorators or ()) if prop is not None else ()
    return any(d.lstrip("@").split("(")[0].rsplit(".", 1)[-1] == "cached_property" for d in decorators)


def _add_constructor_inits(graph: KnowledgeGraph, classes: _ClassResolver) -> int:
    """A class that is called (a CALLS edge into it: something constructs it) runs its ``__new__`` and ``__init__``, the
    class's own or the nearest base's, and a dataclass its ``__post_init__``: one ``constructor_init`` CALLS edge from the
    class to each. A caller keeps its one edge to the class, so what it calls is counted as before, and a walk along CALLS
    goes on from the class into what runs, an inherited one too.

    Whole-graph and idempotent, like override dispatch: old edges are dropped and derived again, so a base's
    ``__init__`` added in a file the constructing file never references is found by an incremental build too.
    """
    graph.remove_edges(
        [
            e
            for e in graph.get_edges(edge_type=EdgeType.CALLS)
            if (e.metadata or {}).get("resolution_tier") == _INIT_TIER and (e.metadata or {}).get("language") is None
        ]
    )
    constructed = sorted({e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith(f":{NodeKind.CLASS}")})
    added = 0
    written = {name for _, name in classes.methods}
    for class_id, name in itertools.product(constructed, [name for name in _MAKERS if name in written]):

        def link(class_id: str = class_id, name: str = name) -> Edge | None:
            method = classes.runs_to_make(class_id, name)
            return (
                None
                if method is None
                else Edge(
                    source_id=class_id,
                    target_id=method,
                    type=EdgeType.CALLS,
                    metadata={"resolution_tier": _INIT_TIER, "call_type": "constructor"},
                )
            )

        for edge in _links(*classes.ways.answers(link)):
            graph.add_edge(edge)
            added += 1
    return added


def _add_override_dispatch(
    graph: KnowledgeGraph,
    classes: _ClassResolver,
    class_method_index: dict[tuple[str, str], str],
) -> int:
    """A call bound to ``B.m`` on a receiver whose type is declared as C (``self`` in C, ``x: C``) also reaches
    every in-repo override of ``m`` in C's descendants: one ``override_dispatch`` CALLS edge each (confidence 0.6).
    A property that is used on a class (``k: type[C]``) reaches them the same way, as the ``REFERENCES`` edge that it is.
    So does a ``self.m()`` that nothing in C or its bases answers (``open_self_calls``): it runs a descendant's ``m``, or
    builds the class an attribute ``m`` holds.

    For the whole graph, from which the old ones are gone: derived from the marked edges (``dispatch_from``) and the current
    class hierarchy, so an override added in a file the caller's file never references is picked up by an incremental build too.
    A resolved call of a dunder dispatches only for protocols with a runtime receiver. Context manager hooks use the same
    receiver information as other method calls.
    """
    children: dict[str, set[str]] = {}
    held: set[str] = set()  # the attribute names that hold a class somewhere
    for node in graph.iter_nodes():
        if node.kind == NodeKind.CLASS:
            held.update(a for a, hint in ((node.metadata or {}).get("attr_types") or {}).items() if _holds_class(hint))
            for base in classes.possible_bases(node.id):
                children.setdefault(base, set()).add(node.id)
    descendants: dict[str, list[str]] = {}

    def below(class_id: str) -> list[str]:
        if class_id not in descendants:
            out, seen, stack = [], {class_id}, [class_id]
            while stack:
                for child in sorted(children.get(stack.pop(), ())):
                    if child not in seen:
                        seen.add(child)
                        out.append(child)
                        stack.append(child)
            descendants[class_id] = out
        return descendants[class_id]

    added: list[Edge] = []
    direct = [e for kind in (EdgeType.CALLS, EdgeType.REFERENCES) for e in graph.get_edges(edge_type=kind)]
    # with the place: two calls on one line are two, and a call that leads to an override by itself needs no second link to it
    seen_edges: set[tuple[str, str, int, tuple[int, ...]]] = {
        (e.source_id, e.target_id, e.metadata["call_line"], tuple(e.metadata.get("call_at") or ()))
        for e in direct
        if e.metadata and e.metadata.get("call_line")
    }

    def reach(caller: str, target: str | None, origin: str, meta: dict[str, Any], kind: EdgeType = EdgeType.CALLS) -> None:
        name = target.rsplit(":", 2)[1].rsplit(".", 1)[-1] if target is not None else ""
        text_hooks = meta.get("text_hooks")
        if not text_hooks and name.startswith("__") and name.endswith("__") and name != "__call__" and name not in _CONTEXT_MANAGER_HOOKS:
            return
        for sub in below(origin):
            if text_hooks:
                override = _text_target(sub, text_hooks, classes)
            else:
                override = class_method_index.get((sub, name))
            key = (caller, override or "", meta.get("call_line") or 0, tuple(meta.get("call_at") or ()))
            if override is None or override == target or key in seen_edges or _is_typing_only(graph, override):
                continue
            seen_edges.add(key)
            extra = {k: v for k, v in meta.items() if k not in ("dispatch_from", "places")}
            extra.update(resolution_tier=_DISPATCH_TIER, derived=True)
            if target is not None:
                extra["dispatch_of"] = target
            if text_hooks:
                extra["arg_count"] = int(override.rsplit(":", 2)[1].endswith(".__format__"))
            if len(places := meta.get("places") or ()) > 1:
                extra["places"] = [at[:2] for at in places]
            added.append(Edge(source_id=caller, target_id=override, type=kind, confidence=MAY_RUN, metadata=extra))

    def has_its_own(class_id: str, member: str) -> bool:
        node = graph.get_node(class_id)
        kept = (node.metadata or {}) if node is not None else {}
        return (class_id, member) in class_method_index or any(member in (kept.get(key) or ()) for key in ("attr_types", "fields"))

    # Where one call may mean several methods, the first says what an override stands for: by its name, for an update finds them in another order.
    marked = [edge for edge in direct if edge.metadata.get("dispatch_from") is not None]
    for edge in sorted(marked, key=lambda edge: (edge.source_id, edge.target_id)):
        reach(edge.source_id, edge.target_id, edge.metadata["dispatch_from"], edge.metadata, edge.type)
    for file_node in graph.iter_nodes():
        for caller, target, origin, members, meta in (file_node.metadata or {}).get(_MADE_UNLESS, ()):
            if any(has_its_own(sub, member) for class_id, member in members for sub in below(class_id)):
                reach(caller, target, origin, meta)
    for file_node in graph.iter_nodes():
        for caller, owner, meta in (file_node.metadata or {}).get(_OPEN_TEXT_CALLS, ()):
            reach(caller, None, owner, meta)
        open_calls = (file_node.metadata or {}).get(_OPEN_SELF_CALLS, ())
        for caller, owner, name, line, args, at, *said in ((*who, *call) for *who, made in open_calls for call in made):
            for target in (*_open_targets(owner, below(owner), name, classes, name in held), *said):  # said: by the type checker
                key = (caller, target, line, tuple(at or ()))
                if key in seen_edges or graph.get_node(target) is None:
                    continue
                seen_edges.add(key)
                added.append(
                    Edge(
                        source_id=caller,
                        target_id=target,
                        type=EdgeType.CALLS,
                        confidence=MAY_RUN,
                        metadata={
                            "call_line": line,
                            "resolution_tier": _DISPATCH_TIER,
                            "derived": True,
                            "call_type": "self_method",
                            "arg_count": args,
                            "is_method": True,
                            "source_line": line,
                            **({"call_at": list(at)} if at else {}),
                        },
                    )
                )
    for edge in added:
        graph.add_edge(edge)
    return len(added)


def _open_targets(owner: str, below: list[str], name: str, classes: _ClassResolver, held: bool) -> Iterator[str]:
    """What an unresolved ``self.<name>(...)`` in ``owner`` may run: its own or a base's method, that of each class below
    it, and the class the attribute holds on ``owner``, a base or a class below. A private name
    (``__m``) is ``owner``'s alone: Python stores it under the class's own name. *held*: some class's attribute ``name``
    holds a class."""
    private = name.startswith("__") and not name.endswith("__")
    yield from classes.own_or_inherited(owner, name, inherited=not private)
    if held:
        yield from classes.held_classes(owner, name, inherited=not private)
    for sub in () if private else below:
        if (method := classes.methods.get((sub, name))) is not None:
            yield method
        if held:
            yield from classes.held_classes(sub, name, inherited=False)
