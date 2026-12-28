"""Parse Go, with what tree-sitter-go 0.25.0 does not know yet."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Generator, Iterator, Mapping
from functools import cache, lru_cache
from typing import TYPE_CHECKING, Any, TypeAlias, TypeVar

from pipeline.languages.engine import Grammar, text

if TYPE_CHECKING:
    from tree_sitter import Node, Tree

# Go spec, "Comments", "String literals" and "Rune literals": what stands in one is no code
_NO_CODE = rb"""//[^\n]*|/\*.*?\*/|`[^`]*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])+'"""
_TOKEN = re.compile(_NO_CODE + rb"|\b(?:new|make)(?=\s*\()|[()]", re.S)
_LETTERS = rb"[\w\x80-\xff]"  # of names, also those beyond ASCII (Go spec, "Letters and digits")
_WORDS = re.compile(_NO_CODE + rb"|" + _LETTERS + rb"+|[^\s\w]", re.S)
_WORD = re.compile(_LETTERS)


_Answer = TypeVar("_Answer")
# a function that asks others like it, or itself, by `yield` and goes on with their answer
Asking: TypeAlias = Generator["Asking[_Answer]", _Answer, _Answer]


def settled(asking: Asking[_Answer]) -> _Answer:
    """The answer of such a function. Its questions wait in a list and not on Python's stack, so an expression may be as deep as it
    likes: generated code writes a text as a sum of thousands of lines, and each `+` holds the ones before it."""
    waiting: list[Asking[_Answer]] = []
    given: list[_Answer] = []  # the answer to the last question, until it is handed on
    question: Asking[_Answer] | None = asking
    while True:
        try:
            if question is None:
                question = waiting[-1].send(given.pop())
            else:
                waiting.append(question)
                question = next(question)
        except StopIteration as done:
            waiting.pop()
            question = None
            given.append(done.value)
            if not waiting:
                return given.pop()


@cache
def go_grammar() -> Grammar:
    from pipeline.languages.go import SPEC  # not at the top: the plug-in imports much that a question about names does without

    return Grammar(SPEC)


def parse_go(grammar: Grammar, source: bytes) -> Tree:
    """The syntax tree of a file or a part of one, its positions those of ``source``. ``new`` takes any expression since Go 1.26
    (Go spec, "Allocation"), but the grammar reads only a type there, as in ``make``, whose name a local function may have:
    a call it cannot read is read as one of a function with a name as long. A method has type parameters of its own since Go 1.27 ("Method declarations"): it is read without them, and
    :func:`own_type_parameters` gives them."""
    return _as_read(grammar, source)[0]


def _as_read(grammar: Grammar, source: bytes) -> tuple[Tree, bytes]:
    """The tree of :func:`parse_go`, and the text that it was made from."""
    tree = grammar.parse(source)
    if not tree.root_node.has_error:
        return tree, source
    read = source
    for start, end in _own_type_parameters(source):
        read = read[:start] + re.sub(rb"[^\n]", b" ", read[start:end]) + read[end:]
    for start, end in _calls_of_new(source):
        call = read[start:end]
        as_function = b"_" + call[1:]
        if _fails(grammar, call) and not _fails(grammar, as_function):
            read = read[:start] + as_function + read[end:]
    return (tree, source) if read == source else (grammar.parse(read), read)


# What looks like the body of a function, as gofmt sets it, from the line after its brace; `)` ends a long signature.
_PLAIN = rb"""[^\n"'`/]++|""" + _NO_CODE + rb"""|["'`/]"""  # all but the end of a line
_BODY = rb"(?:func\b|\))[^\n]*\{[^\n{}]*\n(?P<block>(?:(?!\})(?>(?:" + _PLAIN + rb"|\n(?!\}))*+\n))?+)\}"
_NUMBERS = rb"(?P<source_file>const \(\n(?:[ \t]*(?://[^\n]*|\w+[ \t]*=[ \t]*(?:[-+]?\d[\w.]*|\"[^\"\n]*\"))?\n)+\))"
# Up to the next line that may begin one, and that; each is named by the node that it has to stand in.
_MAY_GO = re.compile(rb"(?:" + _PLAIN + rb"|\n(?!func\b|\)|const \())*+(?:\n(?:" + _BODY + rb"|" + _NUMBERS + rb")?|\Z)", re.S)
_DECLARES = re.compile(rb"(?>" + _NO_CODE + rb")|\b(type\b(?!\s*\))|interface\b(?!\s*\{\s*\}))", re.S)  # not `x.(type)`
_COMMENT_OR_TEXT = re.compile(_NO_CODE, re.S)
_NO_BRACES = bytes(each for each in range(256) if each not in b"{}")
_AS_BLANK = bytes(each if each == ord("\n") else ord(" ") for each in range(256))

Span = tuple[int, int, str]  # from, to, and the kind of node that it has to stand in


def _declares(body: bytes) -> bool:
    return (b"type" in body or b"interface" in body) and any(word[1] for word in _DECLARES.finditer(body))


def _closes_all(code: bytes) -> bool:
    """Whether each brace of a piece of code has its other one in it, so that the next one closes what was open before."""
    braces = _COMMENT_OR_TEXT.sub(b" ", code).translate(None, _NO_BRACES)
    while b"{}" in braces:
        braces = braces.replace(b"{}", b"")
    return not braces


def declarations(grammar: Grammar, source: bytes, *, own: bool) -> Tree:
    """The syntax tree of a file with blanks for the bodies of its functions; all else stands where it does in ``source``. ``own``: a
    file of the project. There a body that declares a type, or an interface with methods, is read; in one of another module it is not,
    nor are lists of constants that are numbers or strings, which say nothing about types.

    The patterns only propose what may go: of `func rows() []struct {` they take the fields for a body. The tree says whether a blank stands in
    a block. The text before it is the same, so the brace before it opens that block in the whole file, too, and what is left out closes
    all that it opens, so the brace after it is the one that ends the block. Where the rest cannot be read, the whole file is."""
    return outlined(grammar, source, own=own)[0]


def outlined(grammar: Grammar, source: bytes, *, own: bool) -> tuple[Tree, bytes]:
    """The tree of :func:`declarations`, and the text that it was made from: as long as ``source``, with each thing where it stands there."""
    gone: list[Span] = []
    for m in _MAY_GO.finditer(source):
        if (kind := m.lastgroup) is not None and (text_of := m[kind]).strip():
            if (_closes_all(text_of) and not (own and _declares(text_of))) if kind == "block" else not own:
                gone.append((*m.span(kind), kind))
    while gone:
        root = (tree := grammar.parse(read := _blanked(source, gone))).root_node
        if root.has_error:
            break
        sure = [span for span in gone if (at := root.named_descendant_for_byte_range(*span[:2])) is not None and at.type == span[2]]
        if len(sure) == len(gone):
            return tree, read
        gone = sure
    return _as_read(grammar, source)


def _blanked(source: bytes, spans: list[Span]) -> bytes:
    out, at = [], 0
    for start, end, _kind in spans:
        out += source[at:start], source[start:end].translate(_AS_BLANK)
        at = end
    return b"".join((*out, source[at:]))


def imports_of(root: Node, source: bytes) -> list[tuple[str, str]]:
    """What a file imports: the name that is written before the path, "" for none, and the path."""
    out = []
    for decl in root.named_children:
        if decl.type == "import_declaration":
            for spec in (s for c in decl.named_children for s in (c.named_children if c.type == "import_spec_list" else [c])):
                if spec.type == "import_spec":
                    name = spec.child_by_field_name("name")
                    out.append((text(name, source) if name is not None else "", text(part(spec, "path"), source).strip('"`')))
    return out


#: What holds the names that are declared in it (Go spec, "Blocks").
_BLOCKS = frozenset(
    "function_declaration method_declaration func_literal block if_statement for_statement expression_switch_statement type_switch_statement "
    "select_statement expression_case type_case default_case communication_case type_spec type_alias".split()
)
#: What declares names for the code after it, and its field that holds them (Go spec, "Declarations and scope").
_DECLARING = {
    "var_spec": "name",
    "const_spec": "name",
    "short_var_declaration": "left",
    "range_clause": "left",
    "receive_statement": "left",
}
FUNCTIONS = ("function_declaration", "method_declaration", "func_literal")


def in_scope(root: Node, source: bytes) -> Iterator[tuple[Node, list[dict[str, Node]]]]:
    """Each node of a file in the order of the text, with the names that are declared where it stands, each with the node that
    declares it: of the file first, the innermost block last. The lists change as the walk goes on."""
    blocks: list[dict[str, Node]] = [{}]
    todo: list[Node | list[Node] | None] = [root]  # names: declared from here on; None: the end of a block
    while todo:
        node = todo.pop()
        if node is None:
            blocks.pop()
        elif isinstance(node, list):
            blocks[-1].update((text(name, source), name) for name in node)
        else:
            yield node, blocks
            if node.type in ("type_spec", "type_alias"):  # the type sees its own name
                blocks[-1][text(part(node, "name"), source)] = part(node, "name")
            if node.type in _BLOCKS:
                blocks.append({text(name, source): name for name, _constraint in type_param_nodes(node, source)})
                todo.append(None)
            todo += reversed(_in_order(node))


def names_declared(node: Node) -> list[Node]:
    """The names that a node declares in the block around it or in its own."""
    return [name for each in _in_order(node) if isinstance(each, list) for name in each]


def not_declared(root: Node, source: bytes) -> set[str]:
    """The names with which a file selects something exported, as with the name of a package, where no block around the
    place declares them: each is imported, or declared in the package, or the language's own."""
    out: set[str] = set()
    for node, blocks in in_scope(root, source):
        if node.type in ("selector_expression", "qualified_type"):
            before, name = (part(node, f) for f in (("operand", "field") if node.type == "selector_expression" else ("package", "name")))
            if before.type in ("identifier", "package_identifier") and text(name, source)[:1].isupper():
                out |= {text(before, source)}.difference(*blocks)
    return out


def _in_order(node: Node) -> list[Node | list[Node] | None]:
    """The parts of a node, with the names that it declares where they begin to count."""
    parts: list[Node | list[Node] | None] = [*node.named_children]
    if node.type in _DECLARING and (node.type in ("var_spec", "const_spec") or any(c.type == ":=" for c in node.children)):
        return [*parts, _names_in(node, _DECLARING[node.type])]
    if node.type in FUNCTIONS and (body := node.child_by_field_name("body")) is not None:  # what it takes and gives counts in there only
        lists = [found for f in ("receiver", "parameters", "result") if (found := node.child_by_field_name(f)) is not None]
        return [
            *(n for n in parts if n != body),
            [name for found in lists for each in found.named_children for name in _names_in(each, "name")],
            body,
        ]
    if node.type in ("type_case", "default_case") and node.parent is not None and node.parent.type == "type_switch_statement":
        types = node.children_by_field_name("type")  # `switch opts := x.(type)`: declared in each case, after its types
        return [*types, _names_in(node.parent, "alias"), *(n for n in parts if n not in types)]
    if node.type == "type_switch_statement":
        names = node.children_by_field_name("alias")
        return [n for n in parts if n not in names]
    return parts


def _names_in(node: Node, field: str) -> list[Node]:
    """The names in a field that holds one, or several in a list."""
    found = node.children_by_field_name(field)
    return [n for each in found for n in (each.named_children if each.type == "expression_list" else [each]) if n.type == "identifier"]


def top_level(root: Node, source: bytes, *, types_only: bool = False) -> set[str]:
    """The names a file declares at package level."""
    out: set[str] = set()
    for decl in root.named_children:
        if decl.type == "type_declaration" or (not types_only and decl.type in ("var_declaration", "const_declaration")):
            specs = [s for c in decl.named_children for s in (c.named_children if c.type == "var_spec_list" else [c])]
            out.update(text(name, source) for spec in specs for name in spec.children_by_field_name("name"))
        elif decl.type == "function_declaration" and not types_only:
            out.add(text(part(decl, "name"), source))
    out.discard("_")
    return out


class Texts:
    """What each text says by itself, wherever it stands and whatever is beside it, for whoever asks. It is known by the text alone, so
    nothing else can make it wrong: a file that has the same one under another name, in another folder or beside others says the same,
    and an update reads only the texts that are new."""

    def __init__(self, grammar: Grammar) -> None:
        self._grammar = grammar
        self._before: Mapping[str, Mapping[str, Any]] = {"names": {}, "uses": {}}
        self._names: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        self._uses: dict[str, tuple[tuple[tuple[str, str], ...], frozenset[str]]] = {}

    def names(self, source: bytes) -> tuple[frozenset[str], frozenset[str]]:
        """What it declares, see `top_level`: all names, and those of types."""
        key = _key(source)
        if key not in self._names:
            if (said := self._before["names"].get(key)) is None:
                root = declarations(self._grammar, source, own=True).root_node
                said = top_level(root, source), top_level(root, source, types_only=True)
            self._names[key] = frozenset(said[0]), frozenset(said[1])
        return self._names[key]

    def uses(self, source: bytes) -> tuple[tuple[tuple[str, str], ...], frozenset[str]]:
        """What it imports, see `imports_of`, and the names before a dot that it does not declare, see `not_declared`."""
        key = _key(source)
        if key not in self._uses:
            if (said := self._before["uses"].get(key)) is None:
                root = parse_go(self._grammar, source).root_node
                said = imports_of(root, source), not_declared(root, source)
            self._uses[key] = tuple([(name, path) for name, path in said[0]]), frozenset(said[1])
        return self._uses[key]

    def go_by(self, data: Mapping[str, Any]) -> None:
        """Take over what the last build kept."""
        self._before = data

    def as_data(self) -> dict[str, Any]:
        """What was asked for in this build, as a database can keep it: text, lists, and mappings by text."""
        return {
            "names": {key: [sorted(declared), sorted(types)] for key, (declared, types) in self._names.items()},
            "uses": {key: [[list(each) for each in imports], sorted(free)] for key, (imports, free) in self._uses.items()},
        }


def _key(source: bytes) -> str:
    return hashlib.blake2b(source, digest_size=16).hexdigest()


def _own_type_parameters(source: bytes) -> Iterator[tuple[int, int]]:
    """Where each method declares type parameters: the `[K any]` in `func (s *Shelf) Find[K any](key K)`."""
    words = [m for m in _WORDS.finditer(source) if not m[0].startswith((b"//", b"/*"))]

    def closed(i: int) -> int:
        """The place after the bracket that closes the one at ``i``."""
        depth = 0
        for j in range(i, len(words)):
            depth += (words[j][0] in (b"(", b"[", b"{")) - (words[j][0] in (b")", b"]", b"}"))
            if not depth:
                return j + 1
        return len(words)

    for i, word in enumerate(words[:-1]):
        if word[0] == b"func" and words[i + 1][0] == b"(":
            name = closed(i + 1)
            opened = name + 1
            if opened < len(words) and words[opened][0] == b"[" and _WORD.match(words[name][0]):
                after = closed(opened)
                if after < len(words) and words[after][0] == b"(" and after > opened + 2:
                    yield words[opened].start(), words[after - 1].end()


def type_param_nodes(decl, source: bytes) -> list[tuple[Node, Node | None]]:
    """The type parameters a declaration introduces: the node of each name and of its constraint. A method's are the
    names its receiver gives to those of its type, and then its own."""
    receiver, params = decl.child_by_field_name("receiver"), decl.child_by_field_name("type_parameters")
    declared, out = params.named_children if params is not None else [], []
    if receiver is not None:
        declared, stack = own_type_parameters(decl, source), [receiver]
        while stack:
            n = stack.pop()
            if n.type == "type_arguments":
                out = [(next(iter(a.named_children), a), None) for a in n.named_children]
                break
            stack.extend(n.named_children)
    return [*out, *((name, d.child_by_field_name("type")) for d in declared for name in d.children_by_field_name("name"))]


def own_type_parameters(method: Node, source: bytes) -> list[Node]:
    """The declarations between the name and the parameters of a method, which its tree leaves out: read where they stand, as those of a function."""
    name, params = part(method, "name"), part(method, "parameters")
    written = source[name.end_byte : params.start_byte]
    return _type_parameters(written, name.end_byte, name.end_point, params.start_point) if b"[" in written else []


@lru_cache(maxsize=4096)
def _type_parameters(written: bytes, at: int, begins: tuple[int, int], ends: tuple[int, int]) -> list[Node]:
    import tree_sitter_go  # as in engine.py: only where Go is read
    from tree_sitter import Language, Parser, Range

    before, after = b"func _", b"()"  # the first stands where the receiver and the name are, which are longer
    start, function = at - len(before), before + written + after
    ranges = [Range((0, 0), (0, len(before)), start, at), Range(begins, (ends[0], ends[1] + len(after)), at, start + len(function))]
    tree = Parser(Language(tree_sitter_go.language()), included_ranges=ranges).parse(lambda byte, _point: function[byte - start :])
    declared = tree.root_node.named_children[0].child_by_field_name("type_parameters")
    return [d for d in declared.named_children if d.type == "type_parameter_declaration"] if declared is not None else []


def _calls_of_new(source: bytes) -> Iterator[tuple[int, int]]:
    """Where each `new(...)` and `make(...)` starts and ends, one inside another first."""
    start: int | None = None
    opened: list[int | None] = []  # for each parenthesis that is open, where the word before it starts
    for m in _TOKEN.finditer(source):
        if m[0] in (b"new", b"make"):
            start = m.start()
        elif m[0] == b"(":
            opened.append(start)
            start = None
        elif m[0] == b")" and opened and (called := opened.pop()) is not None:
            yield called, m.end()


def _fails(grammar: Grammar, expression: bytes) -> bool:
    return grammar.parse(b"package p\nvar _ = " + expression).root_node.has_error


def part(node: Node, name: str) -> Node:
    """The field of a node that the grammar gives each of its kind."""
    found = node.child_by_field_name(name)
    assert found is not None, f"{node.type} without {name}"
    return found


def instantiated(call: Node) -> Node | None:
    """The type that a call with type arguments is read to convert to. `*f[T](x)` is read as a conversion to a pointer,
    but that one has parentheses (Go spec, "Conversions"): it takes what the call returns."""
    written = call.child_by_field_name("type")
    while written is not None and written.type in ("pointer_type", "parenthesized_type"):
        written = written.named_children[0]
    return written
