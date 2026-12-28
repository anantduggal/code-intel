"""Python operations that can enter a hook without a written call to the hook."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache

from tree_sitter import Node as SyntaxNode

from code_intel.constants import PYTHON_PROTOCOL_ENTRY, TYPING_ONLY, NodeKind
from code_intel.models import Node
from pipeline.frameworks import pyast
from pipeline.py_imports import bound_by_record, imported_as

_MODEL = "https://docs.python.org/3.13/reference/datamodel.html"
_PICKLE = "https://docs.python.org/3.13/library/pickle.html#pickling-class-instances"
_COPY = "https://docs.python.org/3.13/library/copy.html"
_MODULE = "https://peps.python.org/pep-0562/"
_INDEX = "https://docs.python.org/3.13/library/operator.html#operator.index"


@dataclass(frozen=True)
class Hook:
    when: str
    sources: tuple[str, ...]


def _model(when: str, section: str = "basic-customization") -> Hook:
    return Hook(when, (f"{_MODEL}#{section}",))


_ATTRIBUTES = "customizing-attribute-access"
_CONTAINERS = "emulating-container-types"
_NUMERIC = "emulating-numeric-types"
_CHECKS = "customizing-instance-and-subclass-checks"

_BINARY_OPERATIONS = {
    "add": "+",
    "sub": "-",
    "mul": "*",
    "matmul": "@",
    "truediv": "/",
    "floordiv": "//",
    "mod": "%",
    "divmod": "divmod()",
    "pow": "** or pow()",
    "lshift": "<<",
    "rshift": ">>",
    "and": "&",
    "xor": "^",
    "or": "|",
}
_IN_PLACE = {name: symbol for name, symbol in _BINARY_OPERATIONS.items() if name not in {"divmod", "pow"}} | {"pow": "**"}

# The pair is (class hook, module hook). A missing entry cannot be installed in that scope.
HOOKS: dict[str, tuple[Hook | None, Hook | None]] = {
    "__new__": (_model("an instance is created"), None),
    "__init__": (_model("construction returns an instance of the class"), None),
    "__del__": (_model("an object is finalized"), None),
    "__repr__": (_model("repr or a representation of an object is requested, including a fallback from str"), None),
    "__str__": (_model("str, print, or a text conversion requests informal text"), None),
    "__format__": (_model("format, a format field, or an f-string formats an object"), None),
    "__eq__": (_model("an equality test runs, including != fallback, list comparison or membership, and dict or set lookup"), None),
    "__ne__": (_model("a != comparison asks whether objects differ"), None),
    "__lt__": (_model("a less-than comparison runs, including ordering tests in sorted or min"), None),
    "__le__": (_model("a <= comparison, or its reflected equivalent, runs"), None),
    "__gt__": (_model("a greater-than comparison runs, including max or reflection of a less-than test"), None),
    "__ge__": (_model("a >= comparison, or its reflected equivalent, runs"), None),
    "__hash__": (_model("hash or a dictionary or set operation hashes an object"), None),
    "__bool__": (_model("truth testing or bool converts an object to a truth value"), None),
    "__len__": (_model("len requests a length or truth testing falls back to length", _CONTAINERS), None),
    "__length_hint__": (_model("operator.length_hint or an iterator consumer asks for an estimated length", _CONTAINERS), None),
    "__getitem__": (_model("subscription reads an item, or iteration or membership falls back to sequence indexing", _CONTAINERS), None),
    "__setitem__": (_model("subscription assigns an item", _CONTAINERS), None),
    "__delitem__": (_model("del deletes an item by subscription", _CONTAINERS), None),
    "__iter__": (_model("iter or an iteration, unpacking or membership operation asks for an iterator", _CONTAINERS), None),
    "__contains__": (_model("in or not in checks membership", _CONTAINERS), None),
    "__reversed__": (_model("reversed asks an object for its reverse iterator", _CONTAINERS), None),
    "__missing__": (
        Hook(
            "dict subscription cannot find a key in a dict subclass",
            ("https://docs.python.org/3.13/library/stdtypes.html#mapping-types-dict",),
        ),
        None,
    ),
    "__next__": (
        Hook("next or iteration advances an iterator", ("https://docs.python.org/3.13/library/stdtypes.html#iterator-types",)),
        None,
    ),
    "__getattribute__": (_model("ordinary attribute access reads an attribute", _ATTRIBUTES), None),
    "__getattr__": (
        _model("ordinary attribute access fails to find an attribute", _ATTRIBUTES),
        Hook("module attribute access fails to find an attribute", (_MODULE,)),
    ),
    "__setattr__": (_model("attribute assignment or setattr sets an attribute", _ATTRIBUTES), None),
    "__delattr__": (_model("del or delattr deletes an attribute", _ATTRIBUTES), None),
    "__dir__": (
        _model("dir asks an object to list its attributes"),
        Hook("dir asks a module to list its attributes", (_MODULE,)),
    ),
    "__get__": (_model("attribute lookup reads a descriptor", "implementing-descriptors"), None),
    "__set__": (_model("attribute assignment writes through a descriptor", "implementing-descriptors"), None),
    "__delete__": (_model("attribute deletion goes through a descriptor", "implementing-descriptors"), None),
    "__set_name__": (_model("class creation tells an attribute its name", "creating-the-class-object"), None),
    "__init_subclass__": (_model("a subclass is created", "customizing-class-creation"), None),
    "__mro_entries__": (_model("class creation resolves a base that is not itself a type", "resolving-mro-entries"), None),
    "__prepare__": (_model("class creation asks its metaclass for the class namespace", "preparing-the-class-namespace"), None),
    "__instancecheck__": (_model("isinstance asks its second argument whether an object is an instance", _CHECKS), None),
    "__subclasscheck__": (_model("issubclass asks its second argument whether a class is a subclass", _CHECKS), None),
    "__class_getitem__": (
        _model("a class is subscripted and its metaclass does not handle the subscription", "emulating-generic-types"),
        None,
    ),
    "__call__": (_model("an instance is used as a callable", "emulating-callable-objects"), None),
    "__enter__": (_model("with enters a context", "with-statement-context-managers"), None),
    "__exit__": (_model("with leaves an entered context", "with-statement-context-managers"), None),
    "__aenter__": (_model("async with enters a context", "asynchronous-context-managers"), None),
    "__aexit__": (_model("async with leaves an entered context", "asynchronous-context-managers"), None),
    "__aiter__": (_model("aiter or async iteration asks for an asynchronous iterator", "asynchronous-iterators"), None),
    "__anext__": (_model("anext or async iteration advances an asynchronous iterator", "asynchronous-iterators"), None),
    "__await__": (_model("an await expression asks an object for its await iterator", "awaitable-objects"), None),
    "__bytes__": (_model("bytes asks for the object's bytes representation"), None),
    "__fspath__": (
        Hook(
            "os.fspath or a path-taking operation asks for a string or bytes path",
            ("https://docs.python.org/3.13/library/os.html#os.PathLike",),
        ),
        None,
    ),
    "__buffer__": (_model("memoryview or another buffer consumer acquires a buffer", "emulating-buffer-types"), None),
    "__release_buffer__": (_model("a consumer releases an acquired buffer", "emulating-buffer-types"), None),
    **{
        f"__{name}__": (_model(f"{symbol} asks the left operand to perform the operation", _NUMERIC), None)
        for name, symbol in _BINARY_OPERATIONS.items()
    },
    **{
        f"__r{name}__": (_model(f"{symbol} tries the right operand's reflected operation", _NUMERIC), None)
        for name, symbol in _BINARY_OPERATIONS.items()
    },
    **{
        f"__i{name}__": (_model(f"{symbol}= asks the left operand to perform the operation in place", _NUMERIC), None)
        for name, symbol in _IN_PLACE.items()
    },
    "__neg__": (_model("unary - negates an object", _NUMERIC), None),
    "__pos__": (_model("unary + is applied to an object", _NUMERIC), None),
    "__abs__": (_model("abs requests an absolute value", _NUMERIC), None),
    "__invert__": (_model("unary ~ inverts an object", _NUMERIC), None),
    "__complex__": (_model("complex converts an object", _NUMERIC), None),
    "__int__": (_model("int converts an object", _NUMERIC), None),
    "__float__": (_model("float converts an object", _NUMERIC), None),
    "__index__": (
        Hook("a slice, index, integral conversion, or bin, hex or oct requests an integer", (f"{_MODEL}#{_NUMERIC}", _INDEX)),
        None,
    ),
    "__round__": (_model("round rounds an object", _NUMERIC), None),
    "__trunc__": (_model("math.trunc truncates an object or int falls back to truncation through Python 3.13", _NUMERIC), None),
    "__floor__": (_model("math.floor rounds an object down", _NUMERIC), None),
    "__ceil__": (_model("math.ceil rounds an object up", _NUMERIC), None),
    "__getnewargs__": (Hook("pickle asks for construction arguments when saving an object", (_PICKLE,)), None),
    "__getnewargs_ex__": (
        Hook("pickle asks for positional and keyword construction arguments when saving an object", (_PICKLE,)),
        None,
    ),
    "__getstate__": (Hook("pickle saves an object or copy.copy or copy.deepcopy obtains its state", (_PICKLE, _COPY)), None),
    "__setstate__": (Hook("pickle, copy.copy or copy.deepcopy restores saved state", (_PICKLE, _COPY)), None),
    "__reduce__": (
        Hook("pickle saves an object or copy.copy or copy.deepcopy requests reconstruction instructions", (_PICKLE, _COPY)),
        None,
    ),
    "__reduce_ex__": (
        Hook("pickle, copy.copy or copy.deepcopy requests protocol-specific reconstruction instructions", (_PICKLE, _COPY)),
        None,
    ),
    "__copy__": (Hook("copy.copy asks for a shallow copy", (_COPY,)), None),
    "__deepcopy__": (Hook("copy.deepcopy asks for a deep copy", (_COPY,)), None),
    "__replace__": (Hook("copy.replace replaces fields on Python 3.13 or later", (_COPY,)), None),
}
_HOOK_USE = re.compile(rb"\b(?:" + b"|".join(name.encode() for name in HOOKS) + rb")\b")
_BINDING = re.compile(rb"[ \t]*(?::[^=\r\n]+)?=(?!=)")
_LITERAL_SLOT = re.compile(rb"\s*[:\],'\"]")
_DELETION = re.compile(rb"(?m)(?:^[ \t]*|[;:][ \t]*)del(?=\s|\()")
_NON_DICT_BUILTINS = frozenset(
    {
        "object",
        "type",
        "list",
        "tuple",
        "str",
        "bytes",
        "bytearray",
        "int",
        "float",
        "complex",
        "set",
        "frozenset",
        "range",
        "memoryview",
    }
)


def _mark(node: Node, name: str, line: int, *, module: bool = False) -> None:
    if (node.metadata or {}).get(TYPING_ONLY):
        return
    hook = HOOKS[name][int(module)]
    if hook is not None:
        entry = f"{PYTHON_PROTOCOL_ENTRY}{name} when {hook.when} at {node.file_path}:{line}"
        previous = (node.metadata or {}).get("dead_code_root", "").removeprefix("alive_dunder: ")
        if entry not in previous.splitlines():
            entries = "\n".join(filter(None, (previous, entry)))
            node.metadata = {**(node.metadata or {}), "dead_code_root": f"alive_dunder: {entries}"}


def mark_protocol_entries(
    root: SyntaxNode,
    source: bytes,
    nodes: list[Node],
    imports: Callable[[], list[dict[str, object]]],
    assigned: dict[str, SyntaxNode],
) -> None:
    """Store reasons on the actual functions; no operation is represented as a call site."""
    if _HOOK_USE.search(source) is None:
        return
    symbols = {line: node for node in nodes if node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and (line := node.start_line) is not None}
    if not symbols:
        return
    canonical = {node.id: node for node in nodes}
    classes = {node.id.rsplit(":", 2)[1]: node for node in nodes if node.kind == NodeKind.CLASS}

    @cache
    def known_non_dict(base: str) -> bool:
        name = base.partition(".")[0]
        if name in assigned:
            return False
        bindings = [imp for imp in imports() if imp.get("is_star") or name in bound_by_record(imp)]
        if not bindings:
            return base in _NON_DICT_BUILTINS
        if len(bindings) != 1 or any(bindings[0].get(flag) for flag in ("is_star", "deferred", "branch")):
            return False
        return any(
            (module == "builtins" and original in _NON_DICT_BUILTINS) or (module, original) == ("collections", "ChainMap")
            for module, original in imported_as(bindings, base)
        )

    def role(node: Node, name: str) -> bool:
        if name not in ("__prepare__", "__missing__"):
            return True
        if node.kind != NodeKind.METHOD or node.name != name:
            return name == "__missing__"
        owner = node.id.rsplit(":", 2)[1].rsplit(".", 1)[0]
        if name == "__missing__" and "." in owner:
            return True  # an enclosing function or class can bind a base name
        todo, seen = [owner], set()
        while todo:
            current = todo.pop()
            if current in seen:
                continue
            seen.add(current)
            cls = classes.get(current)
            if cls is not None:
                todo.extend(base.partition("[")[0] for base in (cls.metadata or {}).get("base_classes", ()))
            elif name == "__prepare__" and current in {"type", "builtins.type", "ABCMeta", "abc.ABCMeta"}:
                return True
            elif name == "__missing__" and not known_non_dict(current):
                # Another file can supply a dict base. Only a known non-dict ancestry rules the hook out.
                return True
        return False

    def mark(node: Node, name: str, line: int, module: bool) -> None:
        if not (node.metadata or {}).get(TYPING_ONLY) and role(node, name):
            _mark(canonical[node.id], name, line, module=module)

    direct = [node for node in symbols.values() if node.name in HOOKS]
    if len({node.id for node in direct}) != len(direct) or _DELETION.search(source):
        _Installations(root, symbols, mark).mark()
        return
    for match in _HOOK_USE.finditer(source):
        first, end = match.span()
        quote = source[first - 1 : first] if first else b""
        literal = quote in (b"'", b'"') and source[end : end + 1] == quote and _LITERAL_SLOT.match(source, end + 1)
        # Skip the AST pass for files that only define, call, import or discuss these names.
        if literal or _BINDING.match(source, end):
            _Installations(root, symbols, mark).mark()
            return
    for node in direct:
        line, name = node.start_line, node.name
        if line is not None and name in HOOKS and not (node.metadata or {}).get("nested_in"):
            mark(node, name, line, node.kind == NodeKind.FUNCTION)


_OWN_SCOPES = frozenset({"module", "class_definition", "function_definition", "lambda"})
_SEQUENCES = frozenset({"tuple", "list", "expression_list", "tuple_pattern", "list_pattern", "pattern_list"})

# Scalar callables and each possible unpacking arity remain separate as answers grow.
_Candidates = frozenset[SyntaxNode]
_Positions = tuple[_Candidates, ...]
_SCALAR = -1
_Value = tuple[tuple[int, _Positions], ...]
_Arguments = tuple[tuple[str, _Value], ...]
_Factory = tuple[SyntaxNode, _Arguments]
_Namespace = SyntaxNode | tuple[SyntaxNode, str]
_Selection = tuple[int, int, bool]
_DIRECT: _Selection = (_SCALAR, 0, False)


def _scope(place: SyntaxNode) -> SyntaxNode:
    current = place.parent
    while current is not None and current.type not in _OWN_SCOPES:
        current = current.parent
    return current if current is not None else place


def _parameters(fn: SyntaxNode) -> list[str]:
    params = fn.child_by_field_name("parameters")
    if params is None:
        return []
    names: list[str] = []
    for parameter in params.named_children:
        if parameter.type == "identifier":
            names.append(pyast.txt(parameter))
        elif parameter.type == "typed_parameter":
            names.append(pyast.txt(next((child for child in parameter.named_children if child.type == "identifier"), None)))
        elif parameter.type in ("default_parameter", "typed_default_parameter"):
            names.append(pyast.txt(parameter.child_by_field_name("name")))
    return names


def _pieces(node: SyntaxNode) -> list[SyntaxNode]:
    return node.named_children if node.type in _SEQUENCES else [node]


def _selection(site: SyntaxNode, targets: list[SyntaxNode], index: int) -> _Selection:
    left = site.child_by_field_name("left")
    if left is None or left.type not in _SEQUENCES:
        return _DIRECT
    for star, target in enumerate(targets):
        if target.type == "list_splat_pattern":
            # The suffix aligns with the end of the value, even when the star takes multiple items.
            return len(targets) - 1, index if index < star else index - len(targets), True
    return len(targets), index, False


class _Installations:
    """Follow explicitly named hooks to a module binding or a class namespace in this file."""

    def __init__(self, root: SyntaxNode, symbols: dict[int, Node], mark: Callable[[Node, str, int, bool], None]) -> None:
        self.root, self.symbols, self.record = root, symbols, mark
        self.bindings: dict[tuple[SyntaxNode, str], list[tuple[SyntaxNode, SyntaxNode]]] = defaultdict(list)
        self.fields: dict[tuple[SyntaxNode, str], list[SyntaxNode]] = defaultdict(list)
        self.returns: dict[SyntaxNode, list[SyntaxNode]] = defaultdict(list)
        self.calls: list[SyntaxNode] = []
        self.writes: list[tuple[list[SyntaxNode], SyntaxNode, SyntaxNode]] = []
        self.deletes: list[SyntaxNode] = []
        self.copies: dict[SyntaxNode, tuple[_Namespace, frozenset[str]]] = {}
        self.results: dict[_Factory, _Value] = {}
        self.dependents: dict[_Factory, dict[_Factory, None]] = defaultdict(dict)
        self.pending: set[_Factory] = set()
        self.work: deque[_Factory] = deque()
        self.working: _Factory | None = None
        for node in pyast.walk(
            root,
            {
                "function_definition",
                "class_definition",
                "assignment",
                "delete_statement",
                "call",
                "return_statement",
                "import_statement",
                "import_from_statement",
            },
        ):
            scope = _scope(node)
            if node.type in ("function_definition", "class_definition"):
                self.bindings[scope, pyast.txt(node.child_by_field_name("name"))].append((node, node))
            elif node.type == "assignment":
                left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
                if left is not None and right is not None:
                    self.writes.append((_pieces(left), right, node))
                    if left.type == "identifier":
                        self.bindings[scope, pyast.txt(left)].append((node, right))
                    elif (field := self._field(left)) is not None:
                        self.fields[field].append(right)
            elif node.type == "call":
                self.calls.append(node)
            elif node.type == "delete_statement":
                for child in node.named_children:
                    for target in _pieces(child):
                        if target.type == "identifier":
                            self.bindings[scope, pyast.txt(target)].append((node, node))
                        elif target.type == "subscript":
                            self.deletes.append(target)
            elif node.type in ("import_statement", "import_from_statement"):
                for name in node.children_by_field_name("name"):
                    bound = name.child_by_field_name("alias") if name.type == "aliased_import" else name
                    self.bindings[scope, pyast.txt(bound).split(".", 1)[0]].append((node, name))
            elif node.named_children:
                self.returns[scope].append(node.named_children[0])

    def _field(self, expr: SyntaxNode) -> tuple[SyntaxNode, str] | None:
        dotted = pyast.dotted(expr)
        if not dotted or "." not in dotted:
            return None
        receiver, name = dotted.split(".", 1)
        fn = _scope(expr)
        owner = _scope(fn)
        if owner.type == "class_definition" and self._has_receiver(fn) and receiver in _parameters(fn)[:1] and "." not in name:
            return owner, name
        return None

    def _has_receiver(self, fn: SyntaxNode) -> bool:
        node = self.symbols.get(fn.start_point.row + 1)
        return (
            node is not None
            and node.kind == NodeKind.METHOD
            and not any(decorator in ("@staticmethod", "@builtins.staticmethod") for decorator in node.decorators or ())
        )

    def _binding(self, name: str, at: SyntaxNode) -> SyntaxNode | None:
        scope = _scope(at)
        before = at.start_byte
        while True:
            local = self.bindings.get((scope, name), ())
            for statement, value in reversed(local):
                if statement.end_byte <= before:
                    return value
            if scope == self.root or (scope.type == "function_definition" and (local or name in _parameters(scope))):
                return None
            before = self.root.end_byte if scope.type == "function_definition" else scope.start_byte
            scope = _scope(scope)
            if scope.type == "class_definition":
                scope = _scope(scope)

    def _builtin(self, name: str, at: SyntaxNode) -> bool:
        scope = _scope(at)
        while scope.type == "function_definition":
            if (scope, name) in self.bindings or name in _parameters(scope):
                return False
            scope = _scope(scope)
        return self._binding(name, at) is None

    def _namespace(self, expr: SyntaxNode, seen: frozenset[SyntaxNode] = frozenset()) -> _Namespace | None:
        if expr in seen:
            return None
        seen |= {expr}
        if expr.type in ("identifier", "attribute"):
            field = self._field(expr)
            if field is not None:
                return field
            value = self._binding(pyast.txt(expr), expr)
            return self._namespace(value, seen) if value is not None else None
        if expr.type == "dictionary_comprehension":
            loop = next((n for n in expr.named_children if n.type == "for_in_clause"), None)
            pair = expr.child_by_field_name("body")
            if loop is not None and pair is not None and pair.type == "pair":
                left, right = loop.child_by_field_name("left"), loop.child_by_field_name("right")
                if left is not None and right is not None:
                    names = [pyast.txt(n) for n in _pieces(left)]
                    items = self._items(right)
                    if items is not None and names == [pyast.txt(pair.child_by_field_name(part)) for part in ("key", "value")]:
                        source = self._namespace(items, seen)
                        if source is not None:
                            self.copies[expr] = (source, _excluded_keys(expr, names[0]))
                            return expr
        call = pyast.as_call(expr)
        if expr.type == "dictionary" or (call is not None and call.func == "dict" and self._builtin("dict", expr)):
            return expr
        return None

    @staticmethod
    def _items(expr: SyntaxNode) -> SyntaxNode | None:
        call = pyast.as_call(expr)
        callee = expr.child_by_field_name("function")
        if call is not None and not call.args and not call.kwargs and callee is not None and callee.type == "attribute":
            if pyast.txt(callee.child_by_field_name("attribute")) == "items":
                return callee.child_by_field_name("object")
        return None

    def _value(self, expr: SyntaxNode, args: dict[str, _Value], seen: frozenset[SyntaxNode]) -> _Value:
        if expr in seen:
            return ()
        seen |= {expr}
        if expr.type == "function_definition":
            return ((_SCALAR, (frozenset({expr}),)),)
        if expr.type == "identifier":
            name = pyast.txt(expr)
            target = self._binding(name, expr)
            if name in args and (target is None or name not in _parameters(_scope(expr))):
                return args[name]
            return self._value(target, args, seen) if target is not None else ()
        if expr.type in _SEQUENCES:
            values = (self._value(item, args, seen) for item in expr.named_children)
            items = tuple(_at(value) for value in values)
            return ((len(items), items),)
        if expr.type in ("parenthesized_expression", "conditional_expression"):
            children = expr.named_children
            part = children if expr.type == "parenthesized_expression" else children[::2]
            return _union([self._value(item, args, seen) for item in part])
        if expr.type == "attribute":
            field = self._field(expr)
            if field is not None:
                owner, name = field
                assigned = self.fields.get(field, ())
                values = [self._value(rhs, args, seen) for rhs in assigned]
                if not values:
                    values = [self._value(rhs, args, seen) for _, rhs in self.bindings.get((owner, name), ())]
                return _union(values)
        if expr.type == "generator_expression":
            body = expr.child_by_field_name("body")
            loop = next((node for node in expr.named_children if node.type == "for_in_clause"), None)
            if body is not None and loop is not None:
                target, source = loop.child_by_field_name("left"), loop.child_by_field_name("right")
                if target is not None and target.type == "identifier" and source is not None:
                    name = pyast.txt(target)
                    return tuple(
                        (arity, tuple(_at(self._value(body, {**args, name: ((_SCALAR, (item,)),)}, seen)) for item in items))
                        for arity, items in self._value(source, args, seen)
                        if arity != _SCALAR
                    )
        call = pyast.as_call(expr)
        callee = expr.child_by_field_name("function")
        if call is not None and callee is not None:
            if (
                callee.type == "attribute"
                and pyast.txt(callee.child_by_field_name("attribute")) == "__get__"
                and len(call.args) == 2
                and not call.kwargs
                and call.args[0].type == "none"
                and call.args[1].type != "none"
            ):
                owner = callee.child_by_field_name("object")
                if owner is not None:
                    # Reading a function descriptor through a class returns the function.
                    functions = _at(self._value(owner, args, seen))
                    if functions:
                        return ((_SCALAR, (functions,)),)
            fns = _at(self._value(callee, args, seen))
            return _union([self._result(fn, call, args, seen) for fn in sorted(fns, key=lambda f: f.start_byte)])
        return ()

    def _result(self, fn: SyntaxNode, call: pyast.Call, args: dict[str, _Value], seen: frozenset[SyntaxNode]) -> _Value:
        params = _parameters(fn)
        callee = call.node.child_by_field_name("function")
        if callee is not None and callee.type == "attribute" and self._has_receiver(fn):
            params = params[1:]
        passed = dict(zip(params, call.args)) | {name: value for name, value in call.kwargs.items() if name in params}
        values = {name: self._value(value, args, seen) for name, value in passed.items()}
        key = fn, tuple(sorted(values.items()))
        if key not in self.results:
            self.results[key] = ()
            self._schedule(key)
        if self.working is not None:
            self.dependents[key][self.working] = None
        else:
            self._settle_returns()
        return self.results[key]

    def _schedule(self, key: _Factory) -> None:
        if key not in self.pending:
            self.pending.add(key)
            self.work.append(key)

    def _settle_returns(self) -> None:
        """A return can only add candidates. Revisit just the calls that read a changed answer."""
        try:
            while self.work:
                key = self.work.popleft()
                self.pending.remove(key)
                fn, args = key
                self.working = key
                previous = self.results[key]
                values = dict(args)
                returned = [self._value(expr, values, frozenset()) for expr in self.returns.get(fn, ())]
                if (result := _union([previous, *returned])) != previous:
                    self.results[key] = result
                    for dependent in self.dependents[key]:
                        self._schedule(dependent)
        finally:
            self.working = None

    def _installation_receiver(self, expr: SyntaxNode, seen: frozenset[SyntaxNode] = frozenset()) -> bool:
        if expr in seen or expr.type != "identifier":
            return False
        name = pyast.txt(expr)
        target = self._binding(name, expr)
        if target is not None:
            return (
                target.type == "class_definition"
                or self._class_namespace(target) is not None
                or self._installation_receiver(target, seen | {expr})
                or self._class_from_call(target, name, seen | {expr})
            )

        # A parameter may receive a class from outside the file. A local binding that
        # replaces that parameter is resolved above instead of taking this route.
        scope = _scope(expr)
        while scope.type in ("function_definition", "lambda"):
            if name in _parameters(scope):
                return True
            if (scope, name) in self.bindings:
                return False
            scope = _scope(scope)
            if scope.type == "class_definition":
                scope = _scope(scope)
        return False

    def _class_from_call(self, target: SyntaxNode, name: str, seen: frozenset[SyntaxNode]) -> bool:
        call = pyast.as_call(target)
        if call is None:
            return False
        # A call that receives the previous class can return it or a replacement class.
        if any(
            arg.type == "identifier" and pyast.txt(arg) == name and self._installation_receiver(arg, seen)
            for arg in (*call.args, *call.kwargs.values())
        ):
            return True
        if not call.func:
            return False
        root, _, member = call.func.partition(".")
        binding = self._binding(root, target)
        statement = binding.parent if binding is not None else None
        if binding is None or statement is None:
            return False
        imported = binding.child_by_field_name("name") if binding.type == "aliased_import" else binding
        if statement.type == "import_statement":
            return pyast.txt(imported) == "types" and member == "new_class"
        return (
            statement.type == "import_from_statement"
            and pyast.txt(statement.child_by_field_name("module_name")) == "types"
            and pyast.txt(imported) == "new_class"
            and not member
        )

    def _class_namespace(self, expr: SyntaxNode) -> SyntaxNode | None:
        call = pyast.as_call(expr)
        if call is None or len(call.args) != 3:
            return None
        callee = expr.child_by_field_name("function")
        factory = pyast.as_call(callee)
        if call.func == "type" and self._builtin("type", expr):
            return call.args[2]
        if factory is not None and factory.func == "type" and len(factory.args) == 1 and self._builtin("type", expr):
            receiver = pyast.dotted(factory.args[0])
            if receiver is not None and [pyast.dotted(arg) for arg in call.args[:2]] == [f"{receiver}.__name__", f"{receiver}.__bases__"]:
                return call.args[2]
        return None

    def _install(self, name: str, candidates: frozenset[SyntaxNode], site: SyntaxNode, *, module: bool = False) -> None:
        if name not in HOOKS:
            return
        for fn in sorted(candidates, key=lambda candidate: candidate.start_byte):
            node = self.symbols.get(fn.start_point.row + 1)
            if node is not None:
                self.record(node, name, site.start_point.row + 1, module)

    def _places(self) -> dict[_Namespace, list[SyntaxNode]]:
        namespaces: dict[_Namespace, list[SyntaxNode]] = defaultdict(list)
        for node in self.calls:
            source = self._class_namespace(node)
            if source is None:
                source = self._installed_items(node)
            if source is not None and (namespace := self._namespace(source)) is not None:
                namespaces[namespace].append(node)
        return namespaces

    def _installed_items(self, node: SyntaxNode) -> SyntaxNode | None:
        """A loop attaches each item of a known class namespace to a known class."""
        call = pyast.as_call(node)
        if call is None or call.func != "setattr" or len(call.args) != 3 or not self._builtin("setattr", node):
            return None
        owner, key, value = call.args
        if key.type != "identifier" or value.type != "identifier" or not self._installation_receiver(owner):
            return None
        loop = node.parent
        while loop is not None and loop.type not in (*_OWN_SCOPES, "for_statement"):
            loop = loop.parent
        if loop is not None and loop.type == "for_statement":
            left, right = loop.child_by_field_name("left"), loop.child_by_field_name("right")
            if left is not None and right is not None and [pyast.txt(n) for n in _pieces(left)] == [pyast.txt(key), pyast.txt(value)]:
                return self._items(right)
        return None

    def _mark_bindings(self) -> None:
        for (scope, name), definitions in self.bindings.items():
            if name not in HOOKS or scope.type not in ("module", "class_definition"):
                continue
            outer = scope if scope.type == "module" else scope.child_by_field_name("body")
            for index, (site, value) in enumerate(definitions):
                block = _block(site)
                if any(_block(later) in (block, outer) for later, _ in definitions[index + 1 :]):
                    continue
                self._install(name, _at(self._value(value, {}, frozenset())), site, module=scope.type == "module")

    def _mark_namespaces(self, namespaces: dict[_Namespace, list[SyntaxNode]]) -> None:
        writes: dict[tuple[_Namespace, str], list[tuple[SyntaxNode, SyntaxNode | None, _Selection]]] = defaultdict(list)
        origins = set(namespaces) | {source for source, _ in self.copies.values()}

        def contents(namespace: _Namespace, mapping: SyntaxNode) -> None:
            for item in mapping.named_children:
                name = pyast.string_value(item.child_by_field_name("key"))
                value = item.child_by_field_name("value")
                if name is not None and name in HOOKS and value is not None:
                    writes[namespace, name].append((item, value, _DIRECT))

        for namespace in origins:
            if not isinstance(namespace, SyntaxNode):
                continue
            if namespace.type == "dictionary":
                contents(namespace, namespace)
            elif (call := pyast.as_call(namespace)) is not None and call.func == "dict":
                if call.args and call.args[0].type == "dictionary":
                    contents(namespace, call.args[0])
                for name, value in call.kwargs.items():
                    if name in HOOKS:
                        writes[namespace, name].append((value, value, _DIRECT))
        for node in self.calls:
            callee = node.child_by_field_name("function")
            if callee is None or callee.type != "attribute" or pyast.txt(callee.child_by_field_name("attribute")) != "update":
                continue
            receiver = callee.child_by_field_name("object")
            namespace = self._namespace(receiver) if receiver is not None else None
            if namespace is None or namespace not in origins:
                continue
            call = pyast.as_call(node)
            if call is not None:
                if call.args and call.args[0].type == "dictionary":
                    contents(namespace, call.args[0])
                for name, value in call.kwargs.items():
                    if name in HOOKS:
                        writes[namespace, name].append((value, value, _DIRECT))
        for targets, value, site in self.writes:
            for index, target in enumerate(targets):
                if target.type != "subscript":
                    continue
                slot = self._slot(target, origins)
                if slot is not None:
                    writes[slot].append((target, value, _selection(site, targets, index)))
        for target in self.deletes:
            slot = self._slot(target, origins)
            if slot is not None:
                writes[slot].append((target, None, _DIRECT))

        copies_from: dict[_Namespace, list[tuple[SyntaxNode, frozenset[str]]]] = defaultdict(list)
        for copy, (source, excluded) in self.copies.items():
            copies_from[source].append((copy, excluded))

        @cache
        def reaches_class(namespace: _Namespace, name: str, site: SyntaxNode) -> bool:
            def survives(use: SyntaxNode) -> bool:
                # A later write or deletion in the same straight-line block replaces the old slot before use.
                return _scope(site) != _scope(use) or (
                    site.start_byte < use.end_byte
                    and not any(
                        site.start_byte < later.start_byte < use.end_byte and _block(site) == _block(later) == _block(use)
                        for later, *_ in writes.get((namespace, name), ())
                    )
                )

            return any(survives(use) for use in namespaces.get(namespace, ())) or any(
                name not in excluded and survives(copy) and reaches_class(copy, name, copy)
                for copy, excluded in copies_from.get(namespace, ())
            )

        for (namespace, name), entries in writes.items():
            for site, value, selection in entries:
                if value is not None and reaches_class(namespace, name, site):
                    self._install(name, _at(self._value(value, {}, frozenset()), *selection), site)

    def _slot(self, target: SyntaxNode, origins: set[_Namespace]) -> tuple[_Namespace, str] | None:
        owner = target.child_by_field_name("value")
        name = pyast.string_value(target.child_by_field_name("subscript"))
        if name is not None and name in HOOKS and owner is not None:
            namespace = self._namespace(owner)
            if namespace is not None and namespace in origins:
                return namespace, name
        return None

    def mark(self) -> None:
        self._mark_bindings()
        self._mark_namespaces(self._places())
        for targets, value, site in self.writes:
            for index, target in enumerate(targets):
                if target.type == "attribute":
                    owner = target.child_by_field_name("object")
                    name = pyast.txt(target.child_by_field_name("attribute"))
                    if name in HOOKS and owner is not None and self._installation_receiver(owner):
                        self._install(name, _at(self._value(value, {}, frozenset()), *_selection(site, targets, index)), site)

        for node in self.calls:
            call = pyast.as_call(node)
            if call is None or call.func != "setattr" or len(call.args) != 3 or not self._builtin("setattr", node):
                continue
            owner, key, value = call.args
            name = pyast.string_value(key)
            if name is not None and name in HOOKS and self._installation_receiver(owner):
                self._install(name, _at(self._value(value, {}, frozenset())), node)


def _union(values: list[_Value]) -> _Value:
    positions: dict[int, _Positions] = {}
    for value in values:
        for arity, items in value:
            if arity in positions:
                positions[arity] = tuple(old | new for old, new in zip(positions[arity], items, strict=True))
            else:
                positions[arity] = items
    return tuple(sorted(positions.items()))


def _at(value: _Value, arity: int = _SCALAR, index: int = 0, at_least: bool = False) -> _Candidates:
    if at_least:
        return frozenset().union(*(items[index] for shape, items in value if shape >= arity))
    return next((items[index] for shape, items in value if shape == arity), frozenset())


def _block(node: SyntaxNode) -> SyntaxNode:
    while node.parent is not None and node.type not in ("block", "module"):
        node = node.parent
    return node


def _excluded_keys(copy: SyntaxNode, key: str) -> frozenset[str]:
    """Keys a literal comparison can prove a namespace comprehension discards."""
    excluded: set[str] = set()
    for clause in copy.named_children:
        if clause.type != "if_clause" or len(clause.named_children) != 1:
            continue
        condition = clause.named_children[0]
        if condition.type != "comparison_operator" or len(condition.named_children) != 2:
            continue
        left, right = condition.named_children
        operators = condition.children_by_field_name("operators")
        if pyast.txt(left) != key or len(operators) != 1:
            continue
        operator = pyast.txt(operators[0])
        if operator == "!=" and (value := pyast.string_value(right)) is not None:
            excluded.add(value)
        elif operator == "not in" and right.type in _SEQUENCES:
            excluded.update(value for item in right.named_children if (value := pyast.string_value(item)) is not None)
    return frozenset(excluded)
