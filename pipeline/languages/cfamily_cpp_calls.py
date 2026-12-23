"""C++ calls (L3): each call in a function body linked to the repository function or method its name reaches.

A C++ name is looked up from where it is written, the way the compiler does, by the qualified names the graph
already holds (`leveldb::DBImpl::Get`):
  scope        `f(x)` and `A::f(x)`: a member of the calling method's class or of a class it derives from, else the
               innermost enclosing namespace that has the name (`Free` in `ns::Run` is `ns::Free`, else `::Free`);
  receiver     `x.f()`, `x->f()`: a member of `x`'s declared type, read from a parameter, a local (`auto x = new T`
               is a T), a field of the calling class or its bases, `this`, or a call's result by the return type its
               signature writes. A smart pointer (`std::unique_ptr<T>`) is its T, an alias the class it names. A
               virtual call reaches the method of the declared type, as the compiler resolves it;
  constructor  `T x(..)` (the most vexing parse `T x(a)` included), `T(..)`, `new T(..)` and a constructor's
               initializer `: Base(..)` call T's constructor;
  unique       a call on a receiver of unknown type, when one class alone has a method of that name. A receiver
               declared with a type from outside the repository (`std::string s`) gets no edge.
Of overloads (one qualified name defined several times), cfamily_overloads.py chooses. A macro the file sees is called
as in C (cfamily_calls.py), and so are the calls its body makes. Calls of operators, implicit conversions and calls
through a function pointer get no edge.
"""

from __future__ import annotations

import re
from collections import defaultdict
from copy import copy
from pathlib import PurePosixPath
from typing import NamedTuple

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Node
from pipeline.languages.cfamily import SPEC_CPP
from pipeline.languages.cfamily_calls import _HEADER_SUFFIXES, CallLinker, Functions, function_bodies
from pipeline.languages.cfamily_emit import _DEFINE_HEAD, ParsedFile, _core, _fn_declarator
from pipeline.languages.cfamily_overloads import Hint, choose, plain, template_header
from pipeline.languages.engine import Grammar

_LITERAL_TYPES = {
    "string_literal": "char*",
    "raw_string_literal": "char*",
    "concatenated_string": "char*",
    "char_literal": "char",
    "true": "bool",
    "false": "bool",
    "null": "nullptr_t",
}
_SCOPED = frozenset({"identifier", "qualified_identifier", "template_function"})
_RECORDS = frozenset({"class_specifier", "struct_specifier", "union_specifier"})
# words before a return type that are not part of it, and a project's specifier macros (`FMT_CONSTEXPR20`)
_SPECIFIERS = re.compile(r"\b(?:virtual|static|inline|constexpr|consteval|explicit|friend|extern|[A-Z][A-Z0-9_]{2,})\b")
_OUTSIDE = ""  # the class of a value declared with a type from outside the repository (`std::string s`)
_TWIN = re.compile(r"#\d+$")  # a second definition of one name carries its ordinal: `kv::DB::Get#2`


def _qual(n: Node) -> str:
    """A node's qualified name, as written: an overload's or `#if` twin's line left out."""
    return _TWIN.sub("", n.qualified_name or n.name)


def _text(f: ParsedFile, node) -> str:
    return f.source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _scopes(qual: str) -> list[tuple[str, ...]]:
    """The scopes a name written in ``qual`` is looked up in, innermost first: `a::B::f` gives a::B, a, and ::."""
    parts = tuple(qual.split("::")[:-1])
    return [parts[:i] for i in range(len(parts), -1, -1)]


class Layout(NamedTuple):
    """What a class's definition says, read once: its fields (name -> type as written), its base classes, and the
    methods it declares virtual (`virtual`, `= 0`, `override`, `final`; `~` for its destructor)."""

    fields: dict[str, str]
    bases: list[str]
    virtuals: frozenset[str]


_NO_LAYOUT = Layout({}, [], frozenset())
_MEMBER_ITEMS = frozenset({"field_declaration", "declaration", "function_definition"})


class Members:
    """C++ functions, methods and classes by qualified name, and each class's layout, read once."""

    def __init__(self, graph, files: list[ParsedFile]) -> None:
        self.by_qual: dict[str, list[Node]] = defaultdict(list)
        self.methods_named: dict[str, list[Node]] = defaultdict(list)
        self.classes: dict[str, Node] = {}
        self.aliases: dict[str, str] = {}  # `using string_view = basic_string_view<char>;`: what each alias names
        self.by_start: dict[tuple[str, int], Node] = {}
        self.methods_in: dict[str, list[Node]] = defaultdict(list)  # a class's methods, by its qualified name
        for n in graph.iter_nodes():
            if (n.metadata or {}).get("language") == "cpp" and n.qualified_name:
                self._index(n)
        self.files = {f.path: f for f in files}
        self._layouts: dict[str, Layout] = {}

    def _index_class(self, n: Node) -> None:
        """Of two classes of one name, a header's is the one files share; a source file's (a test's local
        `struct Comparator`) is that file's own."""
        held = self.classes.get(_qual(n))
        if held is None or (not _in_header(held) and _in_header(n)):
            self.classes[_qual(n)] = n

    def _index(self, n: Node) -> None:
        if n.kind == NodeKind.CLASS:
            self._index_class(n)
        elif n.kind == NodeKind.TYPE_ALIAS and (target := _aliased(n.source or "", n.name)):
            self.aliases.setdefault(_qual(n), target)
        elif n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and not (n.metadata or {}).get("macro"):
            self.by_qual[_qual(n)].append(n)
            self.by_start[(n.file_path, n.start_line or 0)] = n
            if n.kind == NodeKind.METHOD:
                self.methods_named[n.name].append(n)
                self.methods_in[_qual(n).rsplit("::", 1)[0]].append(n)

    def lookup(self, written: str, scopes: list[tuple[str, ...]]) -> list[Node]:
        """The functions a name written in these scopes reaches: the innermost scope that has it."""
        for scope in scopes:
            found = self.by_qual.get("::".join((*scope, written)))
            if found:
                return found
        return []

    def class_named(self, written: str, scopes: list[tuple[str, ...]], depth: int = 0) -> str | None:
        """The class a type written in these scopes names (its qualified name), through aliases, which are looked
        up from their own scopes (`fmt::string_view` names `fmt::basic_string_view`)."""
        name = plain(written)
        for q in ("::".join((*s, name)) for s in scopes):
            if q in self.classes:
                return q
            if q in self.aliases and depth < 8:
                return self.class_named(self.aliases[q], _scopes(q), depth + 1)
        return None

    def member(self, cls: str, name: str, depth: int = 0) -> list[Node]:
        """The methods named ``name`` of class ``cls``, or of the nearest base class that has them."""
        found = self.by_qual.get(f"{cls}::{name}")
        if found or depth > 8:
            return found or []
        return next((m for b in self.layout(cls).bases if (m := self.member(b, name, depth + 1))), [])

    def returned(self, n: Node) -> str | None:
        """The class a function returns (or a pointer to it), read from its signature: `UnitTestImpl* impl()`,
        `auto out() const -> iterator`; looked up from the function's own scopes. A constructor makes its class.
        _OUTSIDE when it names none."""
        owner = _qual(n).rsplit("::", 1)[0]
        if owner in self.classes and owner.rsplit("::", 1)[-1] == n.name:
            return owner
        written = _return_type(n)
        return (self.class_named(written, _scopes(_qual(n))) or _OUTSIDE) if written else None

    def constructors(self, cls: str) -> list[Node]:
        return self.by_qual.get(f"{cls}::{cls.rsplit('::', 1)[-1]}", [])

    def field_type(self, cls: str, name: str, depth: int = 0) -> str | None:
        """The class a field of ``cls`` (or of a base) holds, by its declared type; _OUTSIDE for a type from outside
        the repository, None for no such field."""
        fields, bases, _virtuals = self.layout(cls)
        if name in fields:
            return self.class_named(fields[name], _scopes(f"{cls}::x")) or _OUTSIDE
        return next((t for b in bases if depth < 8 and (t := self.field_type(b, name, depth + 1))), None)

    def layout(self, cls: str) -> Layout:
        """A class's layout, read from its definition's tree."""
        if cls not in self._layouts:
            self._layouts[cls] = _NO_LAYOUT  # a class deriving from itself through a typo ends here
            self._layouts[cls] = self._read_layout(cls)
        return self._layouts[cls]

    def _read_layout(self, cls: str) -> Layout:
        node = self.classes.get(cls)
        f = self.files.get(node.file_path) if node is not None else None
        record = _record_at(f, (node.start_line or 1) - 1) if f is not None and node is not None else None
        if record is None or f is None:
            return _NO_LAYOUT
        scopes = _scopes(f"{cls}::x")[1:]
        bases = [b for c in record.named_children if c.type == "base_class_clause" for b in self._bases(c, f, scopes)]
        body = record.child_by_field_name("body")
        return Layout(_declared(body, f, ("field_declaration",)), bases, _virtual_names(body, f))

    def _bases(self, clause, f: ParsedFile, scopes) -> list[str]:
        kinds = ("type_identifier", "qualified_identifier", "template_type")
        names = (_text(f, c) for c in clause.named_children if c.type in kinds)
        return [q for q in (self.class_named(n, scopes) for n in names) if q is not None]


def _in_header(n: Node) -> bool:
    return PurePosixPath(n.file_path).suffix in _HEADER_SUFFIXES or "." not in PurePosixPath(n.file_path).name


def _virtual_names(body, f: ParsedFile) -> frozenset[str]:
    """The methods a class body declares virtual: `virtual ..`, `.. = 0`, `.. override`, `.. final`; `~` for the
    destructor, whose name differs from class to class."""
    items = (c for c in (body.named_children if body is not None else ()) if c.type in _MEMBER_ITEMS)
    return frozenset(name for name in (_virtual_name(item, f) for item in items) if name is not None)


def _virtual_name(item, f: ParsedFile) -> str | None:
    """The name a member declaration or inline definition declares virtual, or None."""
    fn = _fn_declarator(item.child_by_field_name("declarator"))
    name = fn.child_by_field_name("declarator") if fn is not None else None
    if fn is None or name is None:
        return None
    if not _declared_virtual(item, fn, f):
        return None
    return "~" if name.type == "destructor_name" else _text(f, name)


def _declared_virtual(item, fn, f: ParsedFile) -> bool:
    """`virtual` before it, `override` or `final` after its parameters, or `= 0`."""
    pure = item.child_by_field_name("default_value")
    if any(c.type == "virtual" for c in item.children) or (pure is not None and _text(f, pure) == "0"):
        return True
    return any(c.type == "virtual_specifier" for c in fn.children)


def _aliased(source: str, name: str) -> str | None:
    """The type an alias declaration names: `using X = T;`, `typedef T X;`."""
    using = re.match(rf"\s*using\s+{re.escape(name)}\s*=\s*(.+?)\s*;", source, re.DOTALL)
    if using:
        return using.group(1)
    typedef = re.match(rf"\s*typedef\s+(.+?)\b{re.escape(name)}\s*;", source, re.DOTALL)
    return typedef.group(1) if typedef else None


def _return_type(n: Node) -> str | None:
    """A function's return type as its signature writes it, without specifiers; None for `auto` with no `->`."""
    head = (n.source or "").split("{", 1)[0]
    name = re.search(rf"(?:\b[\w:]+::)?\b{re.escape(n.name)}\s*\(", head)
    if name is None:
        return None
    trailing = head[name.end() :].rsplit("->", 1)
    before = head[: name.start()]
    header = template_header(before)
    before = before[before.index(header) + len(header) :] if header else before
    written = trailing[1] if len(trailing) == 2 else _SPECIFIERS.sub(" ", before)
    written = written.strip()
    return written if written and written != "auto" else None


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

    def __init__(self, node: Node, definition, f: ParsedFile, members: Members, resolve) -> None:
        self.node, self.f, self.path, self.members = node, f, f.path, members
        self.source = f.source  # what `text` reads: the file, or a macro body expanded here (`reading`)
        self.resolve = resolve  # _CppResolver.resolve: a call's result is typed by what the call reaches
        self.scopes = _scopes(_qual(node))
        owner = _qual(node).rsplit("::", 1)[0]
        self.cls = owner if node.kind == NodeKind.METHOD and owner in members.classes else None
        self.locals = _declared(definition, f, ("parameter_declaration", "optional_parameter_declaration", "declaration"))

    def text(self, node) -> str:
        return self.source[node.start_byte : node.end_byte].decode("utf-8", "replace")

    def reading(self, source: bytes) -> _Caller:
        """This caller reading another text: a macro's body, expanded in it."""
        view = copy(self)
        view.source = source
        return view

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

    def declared(self, name: str) -> str | None:
        """A name's type as its declaration writes it: a parameter's or local's, else a field's of the calling class."""
        if name in self.locals:
            return self.locals[name]
        return self.members.layout(self.cls).fields.get(name) if self.cls else None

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

    def __init__(self, members: Members, functions: Functions) -> None:
        self.members, self.functions = members, functions

    def resolve(self, call, caller: _Caller) -> tuple[Node | None, str, str]:
        """(target, rule, the name as written) for a call, a `new T(..)`, or a declaration constructing `T x(..)`."""
        if call.type != "call_expression":
            return self._construction(call, caller)
        callee = call.child_by_field_name("function")
        args = self._hints(call.child_by_field_name("arguments"), caller)
        if callee is None:
            return None, "unread", ""
        if callee.type in _SCOPED:
            return self._scoped(callee, caller, args)
        if callee.type == "field_expression":
            return self._on_receiver(callee, caller, args)
        return None, "through_a_pointer", ""

    def _scoped(self, callee, caller: _Caller, args: list[Hint]) -> tuple[Node | None, str, str]:
        written = plain(caller.text(callee.child_by_field_name("name") if callee.type == "template_function" else callee))
        macro, rule = self._macro(written, caller) if callee.type == "identifier" else (None, "")
        if macro is not None:
            return macro, rule, written
        found = self.members.member(caller.cls, written) if caller.cls and "::" not in written else []
        found = found or self.members.lookup(written, caller.scopes)
        if not found and (cls := self.members.class_named(written, caller.scopes)):  # `Slice(x)`: a temporary
            return (*choose(self.members.constructors(cls), args, "constructor"), written)
        return (*choose(found, args, "scope"), written)

    def _hints(self, arguments, caller: _Caller) -> list[Hint]:
        """What is known of each argument (cfamily_overloads.py): a literal's type, a name's declared type and the name,
        a cast's type. In the vexing parse `T x(a)`, the arguments are parameters typed by their names."""
        if arguments is None:
            return []
        out = []
        for arg in (a for a in arguments.named_children if a.type != "comment"):
            if arg.type == "parameter_declaration":  # `T x(a)` read as a function: `a` is its parameter's type
                arg = arg.child_by_field_name("type") or arg
            out.append(self._hint(arg, caller))
        return out

    def _hint(self, arg, caller: _Caller) -> Hint:
        if arg.type in _LITERAL_TYPES:
            return _LITERAL_TYPES[arg.type], None
        if arg.type == "number_literal":
            text = caller.text(arg)
            return ("double" if re.search(r"[.eEpP]", text) and not text.startswith(("0x", "0X")) else "int"), None
        if arg.type in ("identifier", "type_identifier"):
            name = caller.text(arg)
            return caller.declared(name), name
        callee = arg.child_by_field_name("function") if arg.type == "call_expression" else None
        if callee is not None and self.members.class_named(caller.text(callee), caller.scopes):  # `Slice(x)`
            return caller.text(callee), None
        return None, None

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
        return (*choose(self.members.constructors(cls), self._hints(arguments, caller), "constructor"), cls)

    def _on_receiver(self, callee, caller: _Caller, args: list[Hint]) -> tuple[Node | None, str, str]:
        receiver, field = callee.child_by_field_name("argument"), callee.child_by_field_name("field")
        if field is None or field.type not in ("field_identifier", "template_method"):
            return None, "unread", ""
        name = plain(caller.text(field.child_by_field_name("name") if field.type == "template_method" else field))
        cls = caller.type_of(receiver) if receiver is not None else None
        if cls:
            return (*choose(self.members.member(cls, name), args, "receiver"), name)
        if cls == _OUTSIDE:  # `s.clear()` on a std::string is not the one repository class with a `clear`
            return None, "receiver_outside_the_repository", name
        owners = {_qual(m).rsplit("::", 1)[0] for m in self.members.methods_named.get(name, [])}
        if len(owners) == 1:
            return (*choose(self.members.methods_named[name], args, "unique_method"), name)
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


def _caller_node(members: Members, f: ParsedFile, definition) -> Node | None:
    """The graph node of a definition: it starts at the definition, or at the `template <..>` line above it."""
    node = members.by_start.get((f.path, definition.start_point[0] + 1))
    parent = definition.parent
    if node is None and parent is not None and parent.type == "template_declaration":
        node = members.by_start.get((f.path, parent.start_point[0] + 1))
    return node


class _Expansions:
    """C++ macro bodies parsed as C++, once each, and the calls an invocation makes through one, resolved where it is
    expanded: in the caller's scopes, with its names' types (`GTEST_LOG_(..)` constructs `GTestLog` and calls its
    `GetStream()`). Macros within a body are followed, each once, and are not linked from the caller (cfamily_calls)."""

    def __init__(self, resolver: _CppResolver) -> None:
        self.resolver = resolver
        self._grammar: Grammar | None = None
        self._bodies: dict[str, tuple[bytes, object] | None] = {}
        self._reached: dict[tuple, list[tuple[Node, str]]] = {}

    def calls(self, macro: Node, caller: _Caller) -> list[tuple[Node, str]]:
        """What invoking ``macro`` in ``caller`` calls; the same for every invocation in one file, scope and class
        (a macro body rarely names the caller's own locals)."""
        key = (macro.id, caller.path, caller.cls, tuple(caller.scopes))
        if key not in self._reached:
            self._reached[key] = self._resolve(macro, caller)
        return self._reached[key]

    def _resolve(self, macro: Node, caller: _Caller) -> list[tuple[Node, str]]:
        out: list[tuple[Node, str]] = []
        queue, seen = [macro], {macro.id}
        while queue:
            parsed = self._body(queue.pop())
            if parsed is None:
                continue
            source, body = parsed
            for call in _calls(body):
                target, rule, _ = self.resolver.resolve(call, caller.reading(source))
                if target is None or target.id in seen:
                    continue
                seen.add(target.id)
                if (target.metadata or {}).get("macro"):
                    queue.append(target)
                else:
                    out.append((target, rule))
        return out

    def _body(self, macro: Node) -> tuple[bytes, object] | None:
        if macro.id not in self._bodies:
            self._bodies[macro.id] = self._parse(macro)
        return self._bodies[macro.id]

    def _parse(self, macro: Node) -> tuple[bytes, object] | None:
        """The body as the statement of a function: line continuations joined, `a ## b` pasted, `#x` a string."""
        text = (macro.source or "").lstrip()
        head = _DEFINE_HEAD.match(text)
        if head is None:
            return None
        body = re.sub(r"\\\r?\n", " ", text[head.end() :])
        body = re.sub(r"(?<![\w#])#\s*(\w+)", r'"\1"', re.sub(r"\s*##\s*", "", body))
        source = f"void expansion_() {{ {body}\n; }}".encode()
        self._grammar = self._grammar or Grammar(SPEC_CPP)
        found = next(function_bodies(self._grammar.parse(source).root_node), None)
        return (source, found[1]) if found is not None else None


def trace_calls(graph, files: list[ParsedFile], language: str = "cpp") -> dict[str, int]:
    """Add a CALLS edge for each C++ call that resolves; return how many calls each rule linked or left out."""
    members = Members(graph, files)
    functions = Functions(graph, files, language)
    linker = CallLinker(graph, functions, language)
    tracer = _Tracer(members, linker, _CppResolver(members, functions), _Overrides(graph))
    for f in files:
        for definition, body in function_bodies(f.tree.root_node):
            tracer.trace(f, definition, body)
    return dict(tracer.linker.stats)


class _Tracer:
    """Links the calls of one function definition after another: its initializers' and its body's."""

    def __init__(self, members: Members, linker: CallLinker, resolver: _CppResolver, overrides: _Overrides) -> None:
        self.members, self.linker, self.resolver, self.overrides = members, linker, resolver, overrides
        self.expansions = _Expansions(resolver)

    def trace(self, f: ParsedFile, definition, body) -> None:
        node = _caller_node(self.members, f, definition)
        if node is None:
            self.linker.stats["caller_not_a_node"] += 1
            return
        caller = _Caller(node, definition, f, self.members, self.resolver.resolve)
        initializers = [c for c in definition.named_children if c.type == "field_initializer_list"]
        for call in (c for part in (*initializers, body) for c in _calls(part)):
            line = call.start_point[0] + 1
            if node.end_line and line > node.end_line:
                # the grammar read the body on past its real end (cfamily_emit's _recover_overrun); a C++ call is
                # resolved in its caller's scope, so one written in a later definition is left out, not moved
                self.linker.stats["past_its_function"] += 1
            else:
                self._link(node, caller, call, f.path, line)

    def _link(self, node: Node, caller: _Caller, call, path: str, line: int) -> None:
        target, rule, name = self.resolver.resolve(call, caller)
        self.linker.link(node.id, target, rule, path, line, name, self._expanded(target, caller))
        if target is not None and _dispatches(call):
            for override in self.overrides.of(target.id):
                self.linker.dispatch(node.id, override, line, target.id)

    def _expanded(self, target: Node | None, caller: _Caller) -> list[tuple[Node, str]] | None:
        """The calls a macro's body makes where it is expanded; None for a call that is not of a macro."""
        if target is None or not (target.metadata or {}).get("macro"):
            return None
        return self.expansions.calls(target, caller)


class _Overrides:
    """The methods overriding each method, from the IMPLEMENTS edges heritage added: an override's overrides too."""

    def __init__(self, graph) -> None:
        self.graph = graph
        self.direct: dict[str, list[str]] = defaultdict(list)
        for e in graph.get_edges(edge_type=EdgeType.IMPLEMENTS):
            if (e.metadata or {}).get("language") == "cpp":
                self.direct[e.target_id].append(e.source_id)
        self._all: dict[str, list[Node]] = {}

    def of(self, method_id: str) -> list[Node]:
        if method_id not in self._all:
            found, seen, stack = [], {method_id}, list(self.direct.get(method_id, ()))
            while stack:
                m = stack.pop()
                if m not in seen and (n := self.graph.get_node(m)) is not None:
                    seen.add(m)
                    found.append(n)
                    stack.extend(self.direct.get(m, ()))
            self._all[method_id] = found
        return self._all[method_id]


def _dispatches(call) -> bool:
    """Whether a call is virtual if its target is: through a receiver (`x.f()`, `x->f()`) or `this` (`f()` in a
    method). `Base::f()` names its class, and calls that very method."""
    callee = call.child_by_field_name("function") if call.type == "call_expression" else None
    return callee is not None and callee.type in ("field_expression", "identifier")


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
