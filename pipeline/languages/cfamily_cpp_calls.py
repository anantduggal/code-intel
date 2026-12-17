"""C++ calls (L3): each call in a function body linked to the repository function or method its name reaches.

A C++ name is looked up from where it is written, the way the compiler does, by the qualified names the graph
already holds (`leveldb::DBImpl::Get`):
  scope      `f(x)` and `A::f(x)`: a member of the calling method's class or of a class it derives from, else the
             innermost enclosing namespace that has the name (`Free` in `ns::Run` is `ns::Free`, else `::Free`);
  receiver   `x.f()`, `x->f()`: a member of `x`'s declared type, as written for a parameter, a local (`auto x = new
             T` is a T), a field of the calling class, or `this`. A smart pointer (`std::unique_ptr<T>`) is its T. A
             virtual call reaches the method of the declared type, as the compiler resolves it;
  constructor  `T x(..)`, `T(..)` and `new T(..)` call T's constructor;
  unique     a call on a receiver of unknown type, when one class alone has a method of that name. A receiver
             declared with a type from outside the repository (`std::string s`) gets no edge.
Of overloads (one qualified name defined several times), the one whose parameters fit the number of arguments.
A macro the file sees is called as in C (cfamily_calls.py), and so are the calls its body makes. Calls of operators,
implicit conversions and calls through a function pointer get no edge.
"""

from __future__ import annotations

import re
from collections import defaultdict

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.languages.cfamily_calls import CallLinker, Functions, function_bodies
from pipeline.languages.cfamily_emit import ParsedFile, _core

_SCOPED = frozenset({"identifier", "qualified_identifier", "template_function"})
_RECORDS = frozenset({"class_specifier", "struct_specifier", "union_specifier"})
_TYPE_WORDS = re.compile(r"\b(?:const|volatile|struct|class|union|typename|mutable|static|constexpr)\b|[*&]")
_SMART = re.compile(r"^(?:std::)?(?:unique_ptr|shared_ptr|weak_ptr)\s*<(.+)>$")
_TEMPLATE_ARGS = re.compile(r"<[^<>]*>")
# words before a return type that are not part of it, and a project's specifier macros (`FMT_CONSTEXPR20`)
_SPECIFIERS = re.compile(r"\b(?:virtual|static|inline|constexpr|consteval|explicit|friend|extern|[A-Z][A-Z0-9_]{2,})\b")
_OUTSIDE = ""  # the class of a value declared with a type from outside the repository (`std::string s`)
_TWIN = re.compile(r"#\d+$")  # a second definition of one name carries its line: `kv::DB::Get#5`


def _qual(n: Node) -> str:
    """A node's qualified name, as written: an overload's or `#if` twin's line left out."""
    return _TWIN.sub("", n.qualified_name or n.name)


def _text(f: ParsedFile, node) -> str:
    return f.source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _scopes(qual: str) -> list[tuple[str, ...]]:
    """The scopes a name written in ``qual`` is looked up in, innermost first: `a::B::f` gives a::B, a, and ::."""
    parts = tuple(qual.split("::")[:-1])
    return [parts[:i] for i in range(len(parts), -1, -1)]


def _bare(text: str) -> str:
    """A written name or type without template arguments, qualifiers, `*` or `&`, a smart pointer as what it holds."""
    text = _TYPE_WORDS.sub(" ", text).strip()
    smart = _SMART.match(text.replace(" ", ""))
    if smart:
        text = smart.group(1)
    while "<" in text and _TEMPLATE_ARGS.search(text):
        text = _TEMPLATE_ARGS.sub("", text)
    return "".join(text.split()).lstrip(":")


def _arity(parameters: str | None) -> tuple[int, int]:
    """How many arguments a parameter list takes: at least, at most (`(int a, int b = 2)` is 1, 2)."""
    inner = (parameters or "()").strip()[1:-1].strip()
    if inner in ("", "void"):
        return 0, 0
    depth, params, defaults = 0, 1, 0
    for ch in inner:
        depth += ch in "(<[{"
        depth -= ch in ")>]}"
        params += ch == "," and depth == 0
        defaults += ch == "=" and depth == 0
    return (params - defaults, 1 << 30) if inner.endswith("...") else (params - defaults, params)


class _Members:
    """C++ functions, methods and classes by qualified name, and each class's fields and bases, read once."""

    def __init__(self, graph, files: list[ParsedFile]) -> None:
        self.by_qual: dict[str, list[Node]] = defaultdict(list)
        self.methods_named: dict[str, list[Node]] = defaultdict(list)
        self.classes: dict[str, Node] = {}
        self.by_start: dict[tuple[str, int], Node] = {}
        for n in graph.iter_nodes():
            if (n.metadata or {}).get("language") == "cpp" and n.qualified_name:
                self._index(n)
        self.files = {f.path: f for f in files}
        self._layouts: dict[str, tuple[dict[str, str], list[str]]] = {}

    def _index(self, n: Node) -> None:
        if n.kind == NodeKind.CLASS:
            self.classes.setdefault(_qual(n), n)
        elif n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and not (n.metadata or {}).get("macro"):
            self.by_qual[_qual(n)].append(n)
            self.by_start[(n.file_path, n.start_line or 0)] = n
            if n.kind == NodeKind.METHOD:
                self.methods_named[n.name].append(n)

    def lookup(self, written: str, scopes: list[tuple[str, ...]]) -> list[Node]:
        """The functions a name written in these scopes reaches: the innermost scope that has it."""
        for scope in scopes:
            found = self.by_qual.get("::".join((*scope, written)))
            if found:
                return found
        return []

    def class_named(self, written: str, scopes: list[tuple[str, ...]]) -> str | None:
        """The class a type written in these scopes names (its qualified name)."""
        name = _bare(written)
        return next(("::".join((*s, name)) for s in scopes if "::".join((*s, name)) in self.classes), None)

    def member(self, cls: str, name: str, depth: int = 0) -> list[Node]:
        """The methods named ``name`` of class ``cls``, or of the nearest base class that has them."""
        found = self.by_qual.get(f"{cls}::{name}")
        if found or depth > 8:
            return found or []
        return next((m for b in self.layout(cls)[1] if (m := self.member(b, name, depth + 1))), [])

    def returned(self, n: Node) -> str | None:
        """The class a function returns (or a pointer to it), read from its signature: `UnitTestImpl* impl()`,
        `auto out() const -> iterator`; looked up from the function's own scopes. _OUTSIDE when it names none."""
        written = _return_type(n)
        return (self.class_named(written, _scopes(_qual(n))) or _OUTSIDE) if written else None

    def constructors(self, cls: str) -> list[Node]:
        return self.by_qual.get(f"{cls}::{cls.rsplit('::', 1)[-1]}", [])

    def field_type(self, cls: str, name: str, depth: int = 0) -> str | None:
        """The class a field of ``cls`` (or of a base) holds, by its declared type; _OUTSIDE for a type from outside
        the repository, None for no such field."""
        fields, bases = self.layout(cls)
        if name in fields:
            return self.class_named(fields[name], _scopes(f"{cls}::x")) or _OUTSIDE
        return next((t for b in bases if depth < 8 and (t := self.field_type(b, name, depth + 1))), None)

    def layout(self, cls: str) -> tuple[dict[str, str], list[str]]:
        """A class's fields (name -> type as written) and its base classes, read from its definition's tree."""
        if cls not in self._layouts:
            self._layouts[cls] = ({}, [])  # a class deriving from itself through a typo ends here
            self._layouts[cls] = self._read_layout(cls)
        return self._layouts[cls]

    def _read_layout(self, cls: str) -> tuple[dict[str, str], list[str]]:
        node = self.classes.get(cls)
        f = self.files.get(node.file_path) if node is not None else None
        record = _record_at(f, (node.start_line or 1) - 1) if f is not None and node is not None else None
        if record is None or f is None:
            return {}, []
        scopes = _scopes(f"{cls}::x")[1:]
        bases = [b for c in record.named_children if c.type == "base_class_clause" for b in self._bases(c, f, scopes)]
        return _declared(record.child_by_field_name("body"), f, ("field_declaration",)), bases

    def _bases(self, clause, f: ParsedFile, scopes) -> list[str]:
        kinds = ("type_identifier", "qualified_identifier", "template_type")
        names = (_text(f, c) for c in clause.named_children if c.type in kinds)
        return [q for q in (self.class_named(n, scopes) for n in names) if q is not None]


def _return_type(n: Node) -> str | None:
    """A function's return type as its signature writes it, without specifiers; None for `auto` with no `->`."""
    head = (n.source or "").split("{", 1)[0]
    name = re.search(rf"(?:\b[\w:]+::)?\b{re.escape(n.name)}\s*\(", head)
    if name is None:
        return None
    trailing = head[name.end() :].rsplit("->", 1)
    written = trailing[1] if len(trailing) == 2 else _SPECIFIERS.sub(" ", _after_template(head[: name.start()]))
    written = written.strip()
    return written if written and written != "auto" else None


def _after_template(text: str) -> str:
    """The text after a leading `template <..>` header (its brackets may nest)."""
    start = text.find("template")
    if start < 0 or "<" not in text[start:]:
        return text
    depth = 0
    for i in range(text.index("<", start), len(text)):
        depth += {"<": 1, ">": -1}.get(text[i], 0)
        if depth == 0:
            return text[i + 1 :]
    return text


def _record_at(f: ParsedFile, row: int):
    """The class, struct or union definition starting at ``row`` of a file."""
    stack = [f.tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in _RECORDS and node.start_point[0] == row and node.child_by_field_name("body") is not None:
            return node
        if node.start_point[0] <= row <= node.end_point[0]:
            stack.extend(node.named_children)
    return None


def _declared(container, f: ParsedFile, kinds: tuple[str, ...]) -> dict[str, str]:
    """Each name a declaration of ``kinds`` under ``container`` declares, with its type as written (`auto x = new
    T(..)`: T). Nested function bodies are skipped: their locals are their own."""
    out: dict[str, str] = {}
    stack = [container] if container is not None else []
    while stack:
        node = stack.pop()
        if node.type in kinds:
            _add_declared(node, f, out)
        elif node.type not in ("function_definition", "lambda_expression") or node is container:
            stack.extend(node.named_children)
    return out


def _add_declared(node, f: ParsedFile, out: dict[str, str]) -> None:
    kind = node.child_by_field_name("type")
    if kind is None:
        return
    for d in node.children_by_field_name("declarator"):
        core, nearest = _core(d)
        if core is not None and (nearest is None or nearest.type != "function_declarator"):
            out[_text(f, core)] = _text(f, _made(d) if kind.type == "placeholder_type_specifier" else kind)


def _made(declarator):
    """The type `auto x = new T(..)` makes, or the `auto` itself when the value is anything else."""
    value = declarator.child_by_field_name("value") if declarator.type == "init_declarator" else None
    made = value.child_by_field_name("type") if value is not None and value.type == "new_expression" else None
    return made if made is not None else declarator.parent.child_by_field_name("type")


class _Caller:
    """One function body being traced: where it is, its scopes, its class, and the types of its names."""

    def __init__(self, node: Node, definition, f: ParsedFile, members: _Members, resolve) -> None:
        self.node, self.f, self.path, self.members = node, f, f.path, members
        self.resolve = resolve  # _CppResolver.resolve: a call's result is typed by what the call reaches
        self.scopes = _scopes(_qual(node))
        owner = _qual(node).rsplit("::", 1)[0]
        self.cls = owner if node.kind == NodeKind.METHOD and owner in members.classes else None
        self.locals = _declared(definition, f, ("parameter_declaration", "optional_parameter_declaration", "declaration"))

    def text(self, node) -> str:
        return _text(self.f, node)

    def type_of(self, expr) -> str | None:
        """The class an expression's value is (or points to), when its declaration says so: `this`, a name, a field
        (`a.b`), a call's result, through parentheses and `*`. _OUTSIDE for a type from outside the repository."""
        read = _TYPE_READERS.get(expr.type)
        return read(self, expr) if read is not None else None

    def _this(self, _expr) -> str | None:
        return self.cls

    def _name(self, expr) -> str | None:
        return self._name_type(self.text(expr))

    def _inner(self, expr) -> str | None:
        return self.type_of(expr.named_children[-1]) if expr.named_children else None

    def _field(self, expr) -> str | None:
        inner, field = expr.child_by_field_name("argument"), expr.child_by_field_name("field")
        cls = self.type_of(inner) if inner is not None else None
        return self.members.field_type(cls, self.text(field)) if cls and field is not None else cls and None

    def _result(self, expr) -> str | None:
        target = self.resolve(expr, self)[0]
        return self.members.returned(target) if target is not None else None

    def _name_type(self, name: str) -> str | None:
        """A parameter's or local's declared class, else a field's of the calling class."""
        if name in self.locals:
            return self.members.class_named(self.locals[name], self.scopes) or _OUTSIDE
        return self.members.field_type(self.cls, name) if self.cls else None


_TYPE_READERS = {
    "this": _Caller._this,
    "identifier": _Caller._name,
    "parenthesized_expression": _Caller._inner,
    "pointer_expression": _Caller._inner,
    "field_expression": _Caller._field,
    "call_expression": _Caller._result,
}


class _CppResolver:
    """Which function or method a C++ call expression reaches, and by which rule."""

    def __init__(self, members: _Members, functions: Functions) -> None:
        self.members, self.functions = members, functions

    def resolve(self, call, caller: _Caller) -> tuple[Node | None, str, str]:
        """(target, rule, the name as written) for a call, a `new T(..)`, or a declaration constructing `T x(..)`."""
        if call.type != "call_expression":
            return self._construction(call, caller)
        callee = call.child_by_field_name("function")
        argc = _argc(call.child_by_field_name("arguments"))
        if callee is None:
            return None, "unread", ""
        if callee.type in _SCOPED:
            return self._scoped(callee, caller, argc)
        if callee.type == "field_expression":
            return self._on_receiver(callee, caller, argc)
        return None, "through_a_pointer", ""

    def _scoped(self, callee, caller: _Caller, argc: int) -> tuple[Node | None, str, str]:
        written = _bare(caller.text(callee.child_by_field_name("name") if callee.type == "template_function" else callee))
        macro, rule = self._macro(written, caller) if callee.type == "identifier" else (None, "")
        if macro is not None:
            return macro, rule, written
        found = self.members.member(caller.cls, written) if caller.cls and "::" not in written else []
        found = found or self.members.lookup(written, caller.scopes)
        if not found and (cls := self.members.class_named(written, caller.scopes)):  # `Slice(x)`: a temporary
            return (*_fitting(self.members.constructors(cls), argc, "constructor"), written)
        return (*_fitting(found, argc, "scope"), written)

    def _macro(self, written: str, caller: _Caller) -> tuple[Node | None, str]:
        """The macro a bare name calls, when the file sees one: the preprocessor replaces it before lookup."""
        found, rule = self.functions.resolve(written, caller.path)
        return (found, rule) if found is not None and (found.metadata or {}).get("macro") else (None, "")

    def _construction(self, node, caller: _Caller) -> tuple[Node | None, str, str]:
        """`new T(..)`, and `T x(..)`: T's constructor. `T x(a)` with a bare name for an argument reads to the grammar
        as a function `x` taking a parameter of type `a` (C++'s most vexing parse); in a body, it constructs a T."""
        kind, arguments = _constructed(node)
        if kind is None or arguments is None or arguments.type not in ("argument_list", "parameter_list"):
            return None, "not_a_construction", ""
        cls = self.members.class_named(caller.text(kind), caller.scopes)
        if cls is None:
            return None, "not_a_repository_class", ""
        return (*_fitting(self.members.constructors(cls), _argc(arguments), "constructor"), cls)

    def _on_receiver(self, callee, caller: _Caller, argc: int) -> tuple[Node | None, str, str]:
        receiver, field = callee.child_by_field_name("argument"), callee.child_by_field_name("field")
        if field is None or field.type not in ("field_identifier", "template_method"):
            return None, "unread", ""
        name = _bare(caller.text(field.child_by_field_name("name") if field.type == "template_method" else field))
        cls = caller.type_of(receiver) if receiver is not None else None
        if cls:
            return (*_fitting(self.members.member(cls, name), argc, "receiver"), name)
        if cls == _OUTSIDE:  # `s.clear()` on a std::string is not the one repository class with a `clear`
            return None, "receiver_outside_the_repository", name
        owners = {_qual(m).rsplit("::", 1)[0] for m in self.members.methods_named.get(name, [])}
        if len(owners) == 1:
            return (*_fitting(self.members.methods_named[name], argc, "unique_method"), name)
        return None, "receiver_unknown", name


def _constructed(node):
    """(the type written, the arguments) of a `new T(..)`, of a declarator in a declaration `T x(..)`, or of a
    constructor's initializer `: Base(..)` (a member's, `ptr_(..)`, names no class)."""
    if node.type == "new_expression":
        return node.child_by_field_name("type"), node.child_by_field_name("arguments")
    if node.type == "field_initializer":
        named = node.named_children
        return (named[0], named[-1]) if len(named) >= 2 else (None, None)
    field = "value" if node.type == "init_declarator" else "parameters"
    return node.parent.child_by_field_name("type"), node.child_by_field_name(field)


def _argc(arguments) -> int:
    return len([a for a in arguments.named_children if a.type != "comment"]) if arguments is not None else 0


def _fitting(found: list[Node], argc: int, rule: str) -> tuple[Node | None, str]:
    """Of the definitions under one name, the one whose parameters take ``argc`` arguments (overloads), or the only one.
    A copy or move constructor comes last: `FilePath(name)` written out converts a name, it does not copy a path."""
    if not found:
        return None, "not_a_repository_function"
    if len(found) == 1:
        return found[0], rule
    fit = [n for n in found if _arity(n.parameters)[0] <= argc <= _arity(n.parameters)[1]] or found
    return sorted(fit, key=_copies)[0], "overload"


def _copies(n: Node) -> bool:
    """Whether a method is a copy or move constructor: its one parameter is its own class, by reference."""
    params = (n.parameters or "").strip()[1:-1]
    return bool(re.fullmatch(rf"\s*(?:const\s+)?{re.escape(n.name)}\s*&{{1,2}}\s*\w*\s*", params))


def _caller_node(members: _Members, f: ParsedFile, definition) -> Node | None:
    """The graph node of a definition: it starts at the definition, or at the `template <..>` line above it."""
    node = members.by_start.get((f.path, definition.start_point[0] + 1))
    parent = definition.parent
    if node is None and parent is not None and parent.type == "template_declaration":
        node = members.by_start.get((f.path, parent.start_point[0] + 1))
    return node


def trace_calls(graph, files: list[ParsedFile], language: str = "cpp") -> dict[str, int]:
    """Add a CALLS edge for each C++ call that resolves; return how many calls each rule linked or left out."""
    members = _Members(graph, files)
    functions = Functions(graph, files, language)
    linker = CallLinker(graph, functions, language)
    resolver = _CppResolver(members, functions)
    for f in files:
        for definition, body in function_bodies(f.tree.root_node):
            node = _caller_node(members, f, definition)
            if node is None:
                linker.stats["caller_not_a_node"] += 1
                continue
            caller = _Caller(node, definition, f, members, resolver.resolve)
            initializers = [c for c in definition.named_children if c.type == "field_initializer_list"]
            for call in (c for part in (*initializers, body) for c in _calls(part)):
                target, rule, name = resolver.resolve(call, caller)
                linker.link(node.id, target, rule, f.path, call.start_point[0] + 1, name)
    return dict(linker.stats)


def _calls(body):
    """Each call, `new T(..)`, `T x(..)` and constructor initializer `: Base(..)` under a body or an initializer list,
    in source order; those inside arguments and lambdas included."""
    stack = [body]
    while stack:
        node = stack.pop()
        declarator = node.type in ("init_declarator", "function_declarator")
        if node.type in ("call_expression", "new_expression", "field_initializer") or (declarator and node.parent.type == "declaration"):
            yield node
        stack.extend(reversed(node.named_children))
