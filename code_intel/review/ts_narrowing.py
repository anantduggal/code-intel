"""The receiver of a TypeScript access after the checks that reach it."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from functools import cached_property, lru_cache
from typing import NamedTuple

from tree_sitter import Language, Node, Query

from pipeline.frameworks.tsast import string_value
from pipeline.languages.ts_calls import (
    _FUNCTIONS,
    ClassInfo,
    Module,
    _agreed,
    _arguments,
    _options,
    _overloads,
    _parameters,
    _plain_type,
    _taken,
    _text,
    _Walker,
)
from pipeline.syntax_search import captures
from pipeline.ts_checks import Check, check_regions, path_of
from pipeline.ts_parser import unwrap_expression

_UNKNOWN = ("unknown", "narrowing")


class _FilteredItem(tuple[object, ...]):
    """An item type established by a resolved built-in array filter."""


class Narrowed(NamedTuple):
    type: tuple | None
    checked: bool = False


@lru_cache(maxsize=2)
def _conditions(language: Language) -> Query:
    return Query(
        language,
        """
        (call_expression) @call
        (binary_expression operator: ["in" "instanceof" "===" "!==" "==" "!="]) @comparison
        """,
    )


class ReceiverChecks:
    """Use the graph walker's bindings and the shared check regions for exact review sites."""

    def __init__(self, walker: _Walker) -> None:
        self.walker = walker
        self.module = walker.m
        self.tracer = walker.tr
        self.formals: dict[int, list[tuple[Module, Node | None]]] = {}
        self.choice_sources: dict[tuple[int, int], Node] = {}

    @cached_property
    def checks(self) -> dict[tuple[str, ...], list[Check]]:
        marks = self.tracer.marks(self.module)
        found = captures(_conditions(self.module.tree.language), self.module.tree.root_node)
        by_path: dict[tuple[str, ...], list[Check]] = defaultdict(list)

        def same_binding(left: Node, right: Node) -> bool:
            return self.tracer.scope_of(self.module, left) == self.tracer.scope_of(self.module, right)

        for call in found.get("call", ()):
            for argument in _arguments(call):
                if (path := path_of(argument)) is not None:
                    by_path[path].extend(check_regions(call, argument, call, marks, same_binding=same_binding, include_rejected=True))
                    by_path[path].extend(check_regions(call, argument, call, marks, assertion=True, include_rejected=True))
                    by_path[path].extend(self._choice_regions(call, argument, same_binding))
        for test in found.get("comparison", ()):
            value = _comparison_receiver(test)
            if value is not None and (path := path_of(value)) is not None:
                by_path[path].extend(check_regions(test, value, test, marks, same_binding=same_binding, include_rejected=True))
                by_path[path].extend(self._choice_regions(test, value, same_binding))
        for checks in by_path.values():
            checks.sort(key=lambda check: check.until)
        return by_path

    def _choice_regions(self, node: Node, value: Node, same_binding: Callable[[Node, Node], bool]) -> list[Check]:
        """A true OR or false AND does not establish either operand's type."""
        out = []
        origin = node
        marks = self.tracer.marks(self.module)
        while (around := node.parent) is not None and around.type in ("parenthesized_expression", "unary_expression", "binary_expression"):
            if around.type == "binary_expression":
                op = _text(around.child_by_field_name("operator"))
                if op not in ("&&", "||"):
                    break
                for check in check_regions(around, value, around, marks, same_binding=same_binding):
                    if check.holds == (op == "||"):
                        self.choice_sources[around.id, value.id] = origin
                        out.append(check)
            node = around
        return out

    def at(self, receiver: Node, member: str) -> Narrowed:
        ty = self.walker.infer_operand(receiver, 0)
        checked = all(isinstance(option, _FilteredItem) for option in _options(ty))
        path = path_of(receiver)
        if path is None:
            return Narrowed(ty, checked)
        checked = checked or self._has_assignment(receiver)
        rejected = False
        for check in self.walker.checks_seen(receiver, path, self.checks.get(path, ())):
            result = self._apply(check, ty, member, checked)
            if result.checked:
                if check.narrows:
                    ty, checked = result.type, True
                else:
                    rejected = True
        return Narrowed(ty, checked or rejected)

    def filtered(self, callback: Node, ty: tuple | None, public_members: Callable[[ClassInfo], dict[str, bool]]) -> tuple | None:
        """Read the predicate overload of the built-in filter and carry its item type."""
        callback = unwrap_expression(callback)
        functions = self._function_signatures(callback)
        if (
            not functions
            and callback is not None
            and _text(callback) == "Boolean"
            and self.tracer.is_builtin(self.module, callback)
            and self.tracer.scope_of(self.module, callback) is None
        ):
            item = ty
        else:
            answers = [self._filter_signature(module, fn, ty) for module, fn in functions] or [_UNKNOWN]
            item = answers[0] if all(answer == answers[0] for answer in answers) else _UNKNOWN
            if (
                item is not None
                and item != ty
                and item[0] == "class"
                and isinstance(target := item[1], ClassInfo)
                and all(
                    option[0] == "class"
                    and any(
                        required and self.tracer.has_member(target, name) is False for name, required in public_members(option[1]).items()
                    )
                    for option in _options(ty)
                )
            ):
                # The predicate overload requires its result to fit the input item type.
                item = ty
        if item is None:
            return None
        return _agreed([_FilteredItem(option) if option[0] in ("class", "static") else option for option in _options(item)])

    def _filter_signature(self, module: Module, function: Node | None, ty: tuple | None) -> tuple | None:
        if function is None:
            return _UNKNOWN
        parameter = next(iter(_parameters(function)), None)
        if parameter is None:
            return ty
        name = _text(parameter.child_by_field_name("pattern") or parameter)
        if (annotation := function.child_by_field_name("return_type")) is not None:
            predicate = _written_predicate(annotation)
            if predicate is None or _text(predicate.child_by_field_name("name")) != name:
                return ty
            return self.tracer.ty_from_annotation(module, predicate.child_by_field_name("type")) or _UNKNOWN

        value = _single_result(function)
        if not _can_infer_predicate(function):
            return ty
        if value is not None and value.type == "call_expression":
            inferred = self._inferred_predicate(module, value, name)
            if inferred is not None and inferred != _UNKNOWN:
                return inferred
        if module is self.module and value is not None and value.type == "binary_expression":
            item = _comparison_receiver(value)
            if item is not None and path_of(item) == (name,):
                result = self._comparison(value, True, ty, "", False)
                if result.checked and result.type != _UNKNOWN:
                    return result.type

        # A predicate can introduce a type or a property that the input type does not have.
        body = function.child_by_field_name("body")
        return _UNKNOWN if body is None or self._may_add_item_members(module, body, name) else ty

    def _may_add_item_members(self, module: Module, body: Node, name: str) -> bool:
        found = captures(_conditions(module.tree.language), body)
        for test in found.get("comparison", ()):
            if _text(test.child_by_field_name("operator")) in ("in", "instanceof") and path_of(_comparison_receiver(test)) == (name,):
                return True
        for call in found.get("call", ()):
            passed = {i for i, arg in enumerate(_arguments(call)) if path_of(arg) == (name,)}
            if not passed:
                continue
            signatures = self._signatures(call) if module is self.module else []
            if not signatures:
                return True
            for _, function in signatures:
                if function is None or (annotation := function.child_by_field_name("return_type")) is None:
                    return True
                if (predicate := _written_predicate(annotation)) is None:
                    continue
                parameter = _text(predicate.child_by_field_name("name"))
                if any(
                    i in passed and _text(formal.child_by_field_name("pattern") or formal) == parameter
                    for i, formal in enumerate(_parameters(function))
                ):
                    return True
        return False

    def _has_assignment(self, receiver: Node) -> bool:
        """The common flow walker already selects written union members from reaching assignments."""
        if receiver.type != "identifier" or (scope := self.tracer.scope_of(self.module, receiver)) is None:
            return False
        flow = self.tracer.flow(self.module, _text(receiver), scope)
        values = flow.at(receiver) if flow is not None else None
        annotation = self.walker.written_type(receiver)
        declared = self.tracer.ty_from_annotation(self.module, annotation) if annotation is not None else None
        return bool(values and declared and declared[0] == "one of" and all(value.how == "set" for value in values))

    def _apply(self, check: Check, ty: tuple | None, member: str, checked: bool) -> Narrowed:
        test = check.cls
        if test.type == "call_expression":
            return self._predicate(check, ty, member, checked)
        operator = _text(test.child_by_field_name("operator"))
        if operator in ("&&", "||"):
            source = self.choice_sources[test.id, check.value.id]
            if source.type == "call_expression" and not self._predicate(check._replace(cls=source), ty, member, checked).checked:
                return Narrowed(ty)
            return Narrowed(_UNKNOWN, True)
        return self._comparison(test, check.holds, ty, member, checked)

    def _comparison(self, test: Node, holds: bool, ty: tuple | None, member: str, checked: bool) -> Narrowed:
        operator = _text(test.child_by_field_name("operator"))
        left, right = test.child_by_field_name("left"), test.child_by_field_name("right")
        if operator == "instanceof" and right is not None:
            cls = self.walker.standing_at(right, lambda: self.walker.class_value(right))
            return self._by_type(ty, ("class", cls), holds, member, checked) if cls is not None else Narrowed(_UNKNOWN, True)
        if operator == "in":
            prop = _literal(left)
            if prop is None or prop[0] != "string":
                return Narrowed(_UNKNOWN, True)
            return self._filter(ty, holds, lambda option: self._has(option, prop[1]), adds_other_member=bool(member) and prop[1] != member)
        compared, literal = (left, _literal(right)) if _literal(right) is not None else (right, _literal(left))
        if literal is not None and compared is not None:
            key = _text(compared.child_by_field_name("property"))
            holds = holds == (operator in ("===", "=="))
            return self._filter(ty, holds, lambda option: self._matches_literal(option, key, literal))
        return Narrowed(ty)

    def _filter(
        self, ty: tuple | None, holds: bool, matches: Callable[[tuple], bool | None], *, adds_other_member: bool = False
    ) -> Narrowed:
        choices = [(option, matches(option)) for option in _options(ty)]
        if any(result is None for _, result in choices):
            return Narrowed(_UNKNOWN, True)
        left = [option for option, result in choices if result is holds]
        if not left and adds_other_member and holds:
            # An unlisted property adds a constraint to the object rather than replacing its declared members.
            return Narrowed(ty, True)
        return Narrowed(_agreed(left) if left else _UNKNOWN, True)

    def _has(self, option: tuple, name: str) -> bool | None:
        if option[0] not in ("class", "static"):
            return None
        info = option[1].side(option[0])
        if (ways := self.tracer._ways(info, name)) is None:
            return None
        if any(
            any(child.type == "?" for child in definition.children) for way in ways if (definition := way[-1].typed.get(name)) is not None
        ):
            return None
        return bool(ways)

    def _matches_literal(self, option: tuple, name: str, wanted: tuple[str, str]) -> bool | None:
        if option[0] not in ("class", "static"):
            return None
        ways = self.tracer._ways(option[1].side(option[0]), name)
        if not ways:
            return None
        values = set()
        for way in ways:
            how, field = way[-1].fields.get(name, ("", None))
            values.add(_literal(field) if how == "ann" else None)
        if None in values or len(values) != 1:
            return None
        return wanted in values

    def _by_type(self, ty: tuple | None, target: tuple, holds: bool, member: str, checked: bool) -> Narrowed:
        if target[0] != "class":
            return Narrowed(_UNKNOWN, True)
        if ty == _UNKNOWN:
            return Narrowed(_UNKNOWN, True)
        related = [option for option in _options(ty) if option[0] == "class" and self.tracer.is_one(option[1], target[1])]
        if holds:
            if related:
                return Narrowed(_agreed(related), True)
            if not all(option[0] == "class" and self.tracer.is_one(target[1], option[1]) for option in _options(ty)):
                # Unrelated positive guards intersect. A member from either constituent survives.
                supplied = self.tracer.has_member(target[1], member)
                if supplied is False or all(self._has(option, member) is True for option in _options(ty)):
                    return Narrowed(ty, True)
                if checked and supplied is None:
                    return Narrowed(_UNKNOWN, True)
            return Narrowed(target, True)
        rest = [option for option in _options(ty) if option not in related]
        return Narrowed(_agreed(rest) if rest else _UNKNOWN, True)

    def _predicate(self, check: Check, ty: tuple | None, member: str, checked: bool) -> Narrowed:
        call = check.cls
        if call.id not in self.formals:
            self.formals[call.id] = self._signatures(call)
        signatures = self.formals[call.id]
        if not signatures:
            return Narrowed(_UNKNOWN, True)
        parent = call.parent
        while parent is not None and parent.type == "parenthesized_expression":
            parent = parent.parent
        assertion = parent is not None and parent.type == "expression_statement"
        answers = []
        for module, definition in signatures:
            if definition is None:
                return Narrowed(_UNKNOWN, True)
            annotation = definition.child_by_field_name("return_type")
            if annotation is None and not assertion and _can_infer_predicate(definition):
                parameter = next(
                    (
                        _parameter_name(formal)
                        for formal, actual in zip(_parameters(definition), _arguments(call), strict=False)
                        if actual == check.value
                    ),
                    "",
                )
                inferred = self._inferred_predicate(module, _single_result(definition), parameter) if parameter else None
                if inferred == _UNKNOWN:
                    answers.append(Narrowed(_UNKNOWN, True))
                elif inferred is not None:
                    answers.append(self._by_type(ty, inferred, check.holds, member, checked))
                else:
                    answers.append(Narrowed(ty))
                continue
            if annotation is None or (annotation.type == "asserts_annotation") != assertion:
                answers.append(Narrowed(ty))
                continue
            predicate = _written_predicate(annotation)
            if predicate is None:
                answers.append(Narrowed(ty))
                continue
            parameter = _text(predicate.child_by_field_name("name"))
            for formal, actual in zip(_parameters(definition), _arguments(call), strict=False):
                if _text(formal.child_by_field_name("pattern") or formal) == parameter and actual == check.value:
                    narrowed = self.tracer.ty_from_annotation(module, predicate.child_by_field_name("type"))
                    answers.append(self._by_type(ty, narrowed, check.holds, member, checked) if narrowed else Narrowed(_UNKNOWN, True))
                    break
            else:
                answers.append(Narrowed(ty))
        if not any(result.checked for result in answers):
            return Narrowed(ty)
        return Narrowed(answers[0].type if all(result == answers[0] for result in answers) else _UNKNOWN, True)

    def _inferred_predicate(self, module: Module, value: Node | None, parameter: str) -> tuple | None:
        """Follow a written guard returned over the same parameter in a single expression."""
        # TypeScript carries a predicate through parentheses, non-null and satisfies, but not through casts.
        if value is not None and value.type in ("true", "false", "as_expression", "type_assertion"):
            return None
        if (
            value is not None
            and value.type == "binary_expression"
            and _text(value.child_by_field_name("operator")) in ("<", "<=", ">", ">=")
        ):
            # Ordered numeric comparisons do not establish a narrower object type.
            left, right = value.child_by_field_name("left"), value.child_by_field_name("right")
            for operand, limit in ((left, right), (right, left)):
                if limit is not None and limit.type == "number" and (path := path_of(operand)) and path[0] == parameter:
                    return None
        if value is None or value.type != "call_expression" or _unresolved_guard_call(value):
            return _UNKNOWN
        args = _arguments(value)
        if len(args) != 1 or path_of(args[0]) != (parameter,):
            return _UNKNOWN
        resolver = self if module is self.module else ReceiverChecks(self.tracer.walker(module))
        answers = []
        for origin, function in resolver._signatures(value):
            if function is None or (annotation := function.child_by_field_name("return_type")) is None:
                return _UNKNOWN
            formal = next(iter(_parameters(function)), None)
            predicate = _written_predicate(annotation)
            if annotation.type == "asserts_annotation" or formal is None or predicate is None:
                return _UNKNOWN
            if _parameter_name(formal) != _text(predicate.child_by_field_name("name")):
                return _UNKNOWN
            answers.append(self.tracer.ty_from_annotation(origin, predicate.child_by_field_name("type")) or _UNKNOWN)
        return _agreed(answers) if answers and all(answer == answers[0] for answer in answers) else _UNKNOWN

    def _signatures(self, call: Node) -> list[tuple[Module, Node | None]]:
        return self._function_signatures(self.walker.callee(call))

    def _function_signatures(self, callee: Node | None) -> list[tuple[Module, Node | None]]:
        if callee is None:
            return []
        functions = self.walker.given_functions(callee)
        if not functions:
            functions = self.tracer.functions_of(self.walker.written_for(callee))
        if functions:
            # A held function from another file may have a syntax node paired with the caller's module.
            functions = [(module, fn if _belongs_to(fn, module) else None) for module, fn in functions]
            if len(functions) == 1 and (fn := functions[0][1]) is not None and fn.type == "function_declaration":
                module, _ = functions[0]
                return _overloads(module, _local_overloads(fn))
            return functions
        ty = self.walker.infer_there(callee)
        if ty and ty[0] == "held":
            node = self.tracer.graph.get_node(ty[1])
            if node is not None and (module := self.tracer.module(node.file_path)) is not None:
                body = self.tracer.installed_body(module, ty[1])
                if body is not None:
                    return [(module, body)]
        if (member := _taken(callee)) is not None:
            holder, name = member
            if holder is not None and (obj := self.tracer.object_literal(self.walker.infer_there(holder))) is not None:
                module, literal = obj
                if self.tracer.requests.changes.may_differ(module, literal, name):
                    return []
                for part in reversed(literal.named_children):
                    if part.type == "comment":
                        continue
                    key, definition = self.tracer._object_property(part)
                    if not key:
                        return []
                    if key == name:
                        if definition is not None and definition.type in _FUNCTIONS:
                            return [(module, definition)]
                        break
        return []


def _parameter_name(formal: Node) -> str:
    return _text(formal.child_by_field_name("pattern") or formal)


def _belongs_to(node: Node | None, module: Module) -> bool:
    while node is not None and node.parent is not None:
        node = node.parent
    return node == module.tree.root_node


def _can_infer_predicate(function: Node) -> bool:
    return "generator" not in function.type and not any(child.type in ("async", "*") for child in function.children)


def _unresolved_guard_call(call: Node) -> bool:
    value: Node | None = call
    while value is not None:
        if value.type in ("as_expression", "type_assertion") or any(child.type in ("?.", "optional_chain") for child in value.children):
            return True
        field = "function" if value.type == "call_expression" else "object"
        value = _predicate_expression(value.child_by_field_name(field))
    return False


def _local_overloads(function: Node) -> list[Node]:
    """An overloaded implementation has signatures in the same statement block immediately before it."""
    name = _text(function.child_by_field_name("name"))
    found = [function]
    previous = function.prev_named_sibling
    while previous is not None:
        if previous.type != "comment":
            if previous.type != "function_signature" or _text(previous.child_by_field_name("name")) != name:
                break
            found.append(previous)
        previous = previous.prev_named_sibling
    return found[::-1]


def _written_predicate(annotation: Node) -> Node | None:
    while annotation.type != "type_predicate" and annotation.named_children:
        annotation = annotation.named_children[0]
    return annotation if annotation.type == "type_predicate" else None


def _single_result(function: Node) -> Node | None:
    body = function.child_by_field_name("body")
    if body is not None and body.type == "statement_block":
        statements = [child for child in body.named_children if child.type != "comment"]
        body = next(iter(statements[0].named_children), None) if len(statements) == 1 and statements[0].type == "return_statement" else None
    return _predicate_expression(body)


def _predicate_expression(value: Node | None) -> Node | None:
    while value is not None and value.type in ("parenthesized_expression", "non_null_expression", "satisfies_expression"):
        value = next((child for child in value.named_children if child.type != "comment"), None)
    return value


def _comparison_receiver(test: Node) -> Node | None:
    left, right = test.child_by_field_name("left"), test.child_by_field_name("right")
    operator = _text(test.child_by_field_name("operator"))
    if left is None or right is None:
        return None
    if operator in ("in", "instanceof"):
        return right if operator == "in" else left
    if operator not in ("===", "!==", "==", "!="):
        return None
    if _literal(right) is not None and left.type == "member_expression":
        return left.child_by_field_name("object")
    if _literal(left) is not None and right.type == "member_expression":
        return right.child_by_field_name("object")
    return None


def _literal(node: Node | None) -> tuple[str, str] | None:
    node = _plain_type(node)
    if node is not None and node.type == "literal_type" and node.named_children:
        node = node.named_children[0]
    if node is None:
        return None
    if node.type == "string" and (value := string_value(node)) is not None:
        return "string", value
    if node.type in ("true", "false", "number", "null"):
        return node.type, _text(node)
    return None
