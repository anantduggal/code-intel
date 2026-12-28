"""The code of a symbol, and the lines of files, as they are now, with their numbers."""

from __future__ import annotations

import dataclasses
import functools
import io
import re
import tokenize
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from code_intel.freshness.seen import Seen
from pipeline.fingerprint import BuildManifest
from pipeline.languages.of_file import as_text_says, suffix
from pipeline.source import python_tree, read_source
from search.text_repr import resolve_source_path, resolve_source_paths

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator

    from tree_sitter import Node, Tree

    from code_intel.models import Node as Symbol

#: What belongs to a definition and begins above it, by the names of the grammars: what stands around it, and what stands before it.
_AROUND = frozenset({"decorated_definition", "export_statement", "template_declaration"})
_BEFORE = frozenset({"decorator", "attribute_item", "annotated_expression"})
_OVERLOADS = frozenset({"function_signature", "method_signature"})
#: What stands in a Go file outside of all else (https://go.dev/ref/spec#Source_file_organization): the grammar takes statements there, too.
_OF_A_GO_FILE = frozenset(
    {
        "comment",
        "const_declaration",
        "function_declaration",
        "import_declaration",
        "method_declaration",
        "package_clause",
        "type_declaration",
        "var_declaration",
    }
)

_LONGEST = 400  # characters shown of one line

#: A symbol as the graph has it: a row of ``GraphStore.find_node``, and the columns that are read here.
Row = Sequence[Any]
_ID, _NAME, _PATH, _LINE, _END, _DOCSTRING, _PARAMETERS = 0, 1, 3, 4, 5, 6, 11


class Code(NamedTuple):
    """The lines of a symbol, with its decorators and the comment on it."""

    path: str
    first: int  # the number of the first line
    lines: list[str]

    def shown(self, room: int, whole: str = "", weigh: Callable[[str], int] = len) -> str:
        """The lines with their numbers under a heading. Of more than ``room`` characters the first lines, where the others are, and
        what gives the ``whole``."""
        last = self.first + len(self.lines) - 1
        out = [f"## Code {self.path}:{self.first}-{last}"]
        for number, line in enumerate(self.lines, self.first):
            shown = f"{number} | {cut(line)}".rstrip()
            room -= weigh(f"{shown}\n")
            if room < 0 and len(out) > 1:
                out.append(f"… {last - number + 1} more lines: {self.path}:{number}-{last}{whole}")
                break
            out.append(shown)
        return "\n".join(out)


def cut(line: str) -> str:
    """A line of code as an answer shows it: of a picture written into the text, or of a file that is one line, the beginning."""
    return line if len(line) <= _LONGEST else f"{line[:_LONGEST]}… {len(line) - _LONGEST:,} more characters in this line"


@dataclass(frozen=True)
class Source:
    """The files that a graph was built from: where they are, and what the build read of each."""

    roots: dict[str, Path]  # by the prefix that their paths have in the graph
    index: Path  # the folder of the graph's files
    seen: Seen | None = None  # what the look at the disk for this question found, see `at`

    def at(self, seen: Seen | None) -> Source:
        """The same files for one question, with what the look found that was taken for it."""
        for_it = dataclasses.replace(self, seen=seen)
        vars(for_it)["_manifest"] = self._manifest  # read once for all questions
        return for_it

    @functools.cached_property
    def _manifest(self) -> BuildManifest | None:
        return BuildManifest.load(self.index)

    def now(self, row: Row, *, syntax: Syntax | None = None) -> Row | None:
        """What the graph says of a symbol, with its lines, its signature and its docstring as they are now: in a file that was
        edited since the build, its parser finds the symbol again. None when the file does not have it any more, or has an error
        that leaves its lines uncertain."""
        file_path = row[_PATH]
        path = resolve_source_path(file_path, self.roots)
        there = path is not None and path.is_file()
        if row[_LINE] is None:
            return row
        if self._manifest is None or self._manifest.changed_since_build(file_path, path) is not False:
            prefix = max((p for p in self.roots if file_path.startswith(p)), key=len)
            node = _parsed_again(row[_ID].removeprefix(prefix), self.roots[prefix], file_path.removeprefix(prefix)) if there else None
            if node is None or node.start_line is None:
                return None
            again = list(row)
            again[_LINE], again[_END], again[_DOCSTRING], again[_PARAMETERS] = (
                node.start_line,
                node.end_line,
                node.docstring,
                node.parameters,
            )
            row = again
        if path is not None and there:
            source = read_source(path, fresh=True)
            if not _is_certain(source, _ending(path, source), row, syntax or _shared):
                return None
        return row

    def why_gone(self, row: Row) -> str:
        """Why :meth:`now` finds no symbol, and where it was."""
        path = resolve_source_path(row[_PATH], self.roots)
        was = f"In the last build it began at line {row[_LINE]}."
        if path is None or not path.is_file():
            return f"{row[_PATH]} is not there as a file of the project now. {was}"
        source = read_source(path, fresh=True)
        fault = _shared.fault(source, _ending(path, source))
        if fault is not None:
            return f"{row[_PATH]}: its parser cannot read line {fault}, so which lines are the code of this is not certain. {was}"
        return f"{row[_PATH]} does not have it as the file is now. {was}"

    def code_of(self, row: Row, *, syntax: Syntax | None = None) -> Code | None:
        """The code of a symbol at the lines of its row (:meth:`now`); None when it has none, or its file cannot be shown."""
        path = resolve_source_path(row[_PATH], self.roots)
        if row[_LINE] is None or path is None or not path.is_file():
            return None
        first, last = row[_LINE], row[_END] or row[_LINE]
        source = read_source(path, fresh=True)
        first = _with_head(source, _ending(path, source), first, last, syntax or _shared)
        return Code(row[_PATH], first, _lines(source)[first - 1 : last])

    def lines_of(self, file_paths: Collection[str]) -> dict[str, list[str]]:
        """The lines of each of these files that is there to be read."""
        found = resolve_source_paths(file_paths, self.roots)
        return {path: _lines(read_source(place, fresh=True)) for path, place in found.items() if place.is_file()}

    def edited(self, file_paths: Collection[str]) -> set[str]:
        """Those of the files that are known to have changed since the build read them."""
        if self._manifest is None:
            return set()
        found = resolve_source_paths(file_paths, self.roots)
        looked_at = {path for path, place in found.items() if self.seen is not None and self.seen.noted(str(place)) is not None}
        changed = {path for path in found.keys() - looked_at if self._manifest.changed_since_build(path, found[path]) is True}
        return changed | (looked_at & self.seen.left.keys() if self.seen is not None else set())


def _ending(path: Path, source: bytes) -> str:
    """The ending of a file, or that of its language where it has none."""
    return suffix(as_text_says(path.name, source))


def _parsed_again(node_id: str, root: Path, name: str) -> Symbol | None:
    """The symbol in its file as it is now, by the build's parser."""
    from code_intel.review.touched import parsed_files  # here: only an edited file needs the parsers, half a second to load
    from pipeline.parser import extract_file_symbols

    node = parsed_files(root, [name]).get_node(node_id)
    if node is None and suffix(name) in ("", ".py"):  # a build leaves out a file with a syntax error
        symbols = extract_file_symbols(root, name, broken=True)
        node = next((symbol for symbol in symbols[0] if symbol.id == node_id), None) if symbols is not None else None
    return node


def _is_certain(source: bytes, extension: str, row: Row, syntax: Syntax) -> bool:
    """Whether the lines of a symbol are all of it, and it is the one that was asked for. In a file without an error, always. In one
    with an error it holds none, and none has parted it from its comment or its end. And nothing else in the file is defined with its
    name: after a brace that is missing a function stands in the class before it."""
    tree = syntax.tree(source, extension)
    if tree is None or syntax.fault(source, extension) is None:
        return True
    found = [node for node in _nodes(tree) if _text(_name(node)) == row[_NAME].encode()]
    first, last = row[_LINE], row[_END] or row[_LINE]
    if len(found) != 1 or found[0].has_error or found[0].start_point.row + 1 < first or found[0].end_point.row + 1 > last:
        return False
    head = _head(tree, source, first, last)
    return head is None or (_is_declared_once(source, found[0]) and _begins_there(head, found[0]) and _ends_there(found[0]))


def _nodes(tree: Node) -> Iterator[Node]:
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.children)


def _name(node: Node) -> Node | None:
    """The name that a node gives to a body or a value. In C it stands inside what is declared: ``int *f(int a)``."""
    if (node.child_by_field_name("body") or node.child_by_field_name("value")) is None:
        return None
    name = node.child_by_field_name("name")
    declared = node.child_by_field_name("declarator") if name is None else None
    while declared is not None:
        name, declared = declared, declared.child_by_field_name("declarator")
    return name


def _text(node: Node | None) -> bytes | None:
    return node.text if node is not None else None


def _is_declared_once(source: bytes, definition: Node) -> bool:
    """Whether the words that declare it, ``fn open``, stand once in the text: another definition of the name can be hidden in the
    error, and then this one is not the one that was asked for."""
    name = _name(definition)
    word = _text(name.prev_sibling) if name is not None else None
    if name is None or word is None or not word.isalpha():
        return True
    return len(re.findall(rb"\b%s\s+%s\b" % (word, re.escape(name.text or b"")), source)) == 1


def _begins_there(head: Node, definition: Node) -> bool:
    """Whether nothing stands right above that can have taken a line of it: only what opens the block that it stands in may be there."""
    above = _before(head)
    if above is None or head.start_point.row - _last_row(above) > 1:
        return True
    return _is_edge(above, definition)


def _ends_there(definition: Node) -> bool:
    """Whether what follows is no rest of it. That stands right below, or further in, or is an error that begins as no definition does."""
    node, below, begins = definition, definition.next_sibling, {_first_leaf(definition).type}
    while below is None or "comment" in below.type:  # a comment says nothing about what comes after it
        if below is not None and below.start_point.column > node.start_point.column:
            return False
        if below is not None:
            below = below.next_sibling
        elif node.parent is None or node.parent.parent is None:
            return True
        else:
            node = node.parent
            below = node.next_sibling
            begins.add(_first_leaf(node).type)
    if _is_edge(below, definition):
        return True
    if below.start_point.column > node.start_point.column:
        return False
    if below.is_error:
        return _first_leaf(below).type in begins
    return below.type == node.type or (below.start_point.row - _last_row(node) > 1 and not _goes_on_after(below, node))


def _goes_on_after(below: Node, node: Node) -> bool:
    """Whether lines that stand further in follow before the next definition: ``print(x)`` at the margin, left in the middle of a function."""
    while below.next_sibling is not None and below.child_by_field_name("body") is None and below.type not in _AROUND:
        above, below = below, below.next_sibling
        if (
            below.is_named
            and "comment" not in below.type
            and _last_row(above) < below.start_point.row
            and below.start_point.column > node.start_point.column
        ):
            return True
    return False


def _is_edge(token: Node, definition: Node) -> bool:
    """Whether it opens or closes a sound block that the definition stands in."""
    block = token.parent
    if token.is_named or block is None or block.is_error:
        return False
    return block.start_byte <= definition.start_byte and definition.end_byte <= block.end_byte


def _first_leaf(node: Node) -> Node:
    while node.children:
        node = node.children[0]
    return node


def _fault(parse: Callable[[bytes, str], Node | None], source: bytes, extension: str) -> int | None:
    """The line of the first syntax error, also of one that the grammar takes: a line of Python that stands out of its block, a ``{`` of
    Go on a line of its own below its function."""
    tree = parse(source, extension)
    line = _out_of_line(source) if extension == ".py" else None
    if line is None and tree is not None and tree.has_error:
        try:
            python_tree(source) if extension == ".py" else None
        except SyntaxError as error:  # it knows the line, where the grammar only knows what it could not read
            line = error.lineno
        return line or min((node.start_point.row + 1 for node in _nodes(tree) if node.is_error or node.is_missing), default=1)
    if extension == ".go" and tree is not None:
        return next((node.start_point.row + 1 for node in tree.named_children if node.type not in _OF_A_GO_FILE), None)
    return line


def _out_of_line(source: bytes) -> int | None:
    """The first line of Python that no block can have where it stands: further in than the one before it, which does not end in ``:``, or
    as no line around it. Python's own reader of words says where; its parser would refuse what a later Python has."""
    before = ""
    try:
        for token in tokenize.tokenize(io.BytesIO(source).readline):
            if token.type == tokenize.INDENT and before != ":":
                return token.start[0]
            if token.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
                before = token.string
    except IndentationError as error:
        return error.lineno or 1
    except (SyntaxError, tokenize.TokenError):
        pass
    return None


def _parse(source: bytes, extension: str) -> Node | None:
    """The syntax tree that the build has of a file."""
    read = _reader(extension)
    return read(source).root_node if read is not None else None


class Syntax:
    """While reading one file at a time, keep only its tree. A later pass over the same bytes can reuse the syntax check."""

    def __init__(self, *, trees: int = 1, faults: int | None = None) -> None:
        self.tree = functools.lru_cache(maxsize=trees)(_parse)
        self.fault = functools.lru_cache(maxsize=faults)(functools.partial(_fault, self.tree))


_shared = Syntax(trees=4, faults=4)
_tree = _shared.tree


def _lines(source: bytes) -> list[str]:
    return [line.rstrip("\r") for line in source.decode(errors="replace").split("\n")]


@functools.cache
def _reader(extension: str) -> Callable[[bytes], Tree] | None:
    """What the build parses such a file with: it reads some valid code that the grammar alone does not."""
    from tree_sitter import Parser  # here, all of them: the grammars take 0.1 s to load

    from pipeline.languages import cfamily, go, java, kotlin, rust
    from pipeline.languages.engine import Grammar
    from pipeline.languages.go_parse import parse_go
    from pipeline.parser import parse_tree
    from pipeline.ts_file_walker import _TS_EXTENSIONS
    from pipeline.ts_parser import _TS_GRAMMAR_EXTENSIONS, TS_LANGUAGE, TSX_LANGUAGE
    from pipeline.ts_recover import parse_ts

    if extension in (".py", ".pyi"):
        return parse_tree
    if extension in _TS_EXTENSIONS:
        language = TS_LANGUAGE if extension in _TS_GRAMMAR_EXTENSIONS else TSX_LANGUAGE
        return lambda source: parse_ts(Parser(language), source)
    if extension in go.SPEC.extensions:
        return lambda source: parse_go(Grammar(go.SPEC), source)
    specs = (java.SPEC, kotlin.SPEC, rust.SPEC, cfamily.SPEC_CPP, cfamily.SPEC_C)
    spec = next((spec for spec in specs if extension in spec.extensions), None)
    return (lambda source: Grammar(spec).parse(source)) if spec is not None else None


def _with_head(source: bytes, extension: str, first: int, last: int, syntax: Syntax) -> int:
    """The line where the decorators or attributes of the definition at these lines begin, or the comment on it: a symbol of the
    graph begins at its own name's statement."""
    tree = syntax.tree(source, extension)
    head = _head(tree, source, first, last) if tree is not None else None
    return min(first, head.start_point.row + 1) if head is not None else first


def _head(tree: Node, source: bytes, first: int, last: int) -> Node | None:
    """What the definition at these lines begins with."""
    line = source.split(b"\n")[first - 1]
    at = (first - 1, len(line) - len(line.lstrip()))
    node = tree.descendant_for_point_range(at, at)
    if node is None:
        return None
    while (around := node.parent) is not None and around.parent is not None and _last_row(around) < last:
        if around.start_point.row < node.start_point.row and around.type not in _AROUND:
            break
        node = around
    name = next((_name(one) for one in _nodes(node) if _name(one) is not None), None)
    while (before := _before(node)) is not None and node.start_point.row - _last_row(before) <= 1:
        before = before.prev_sibling if before.type == ";" else before
        if before is None or not (_is_head(before) or _is_overload(before, name)):
            break
        node = before
    return node


def _before(node: Node) -> Node | None:
    """What stands before the node, also where it begins the block around it."""
    while node.prev_sibling is None and node.parent is not None and node.parent.start_point == node.start_point:
        node = node.parent
    return node.prev_sibling


def _is_head(node: Node) -> bool:
    """Whether the node belongs to the definition after it: a decorator, or a comment with a line of its own."""
    if "comment" not in node.type:
        return node.type in _BEFORE
    return (before := _before(node)) is None or _last_row(before) < node.start_point.row


def _is_overload(node: Node, name: Node | None) -> bool:
    """Whether it is one more signature of the function with this name: ``open(a: string): string;`` above the ``open`` with the code."""
    node = node.child_by_field_name("declaration") or node
    return node.type in _OVERLOADS and name is not None and _text(node.child_by_field_name("name")) == name.text


def _last_row(node: Node) -> int:
    return node.end_point.row - (node.end_point.column == 0)  # some comments end with their line, at the start of the next
