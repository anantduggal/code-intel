"""What a line of today can mean by the name of a definition that went. The same letters are no use of it: a variable of the function, a parameter, an
import from elsewhere, a member of another type and a word of a comment have them, too."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from functools import cached_property
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from tree_sitter import Parser

from code_intel.constants import NodeKind
from code_intel.graph import places_of
from code_intel.review.checks import _Names, _now, answers_every_name, class_id_of, qual_of
from code_intel.review.go_uses import lost_to
from code_intel.review.removed_uses import Use, Verdict, can_take, uses_left, written_as
from code_intel.review.ts_names import either
from code_intel.review.ways.links import has_parser, owner_of
from code_intel.review.written import Does, _grammar, _what
from pipeline.import_resolver import PY_LANGUAGE
from pipeline.languages.engine import lines_with_name
from pipeline.languages.of_file import is_python

if TYPE_CHECKING:
    from code_intel.models import Edge, Node
    from code_intel.review.checks import Context

#: A comment, in what most files are written in that no parser reads: a line of it, or what stands behind the value.
COMMENT = re.compile(r"^\s*(?:#|//|/\*|\*|;|--|<!--|REM\b).*|\s(?:#|//|--)\s.*$")
#: The files that stand for their folder.
_OF_THE_FOLDER = frozenset({"__init__", "index", "mod", "lib"})


class Meant:
    """For the definitions *gone*, all of one name. Where another one of it stands, who means that one means none of these."""

    def __init__(self, ctx: Context, gone: Sequence[Node], uses: Sequence[Use] | None = None) -> None:
        """``uses``: what :func:`uses_left` says of them, for who has asked it."""
        self._ctx, self._gone, self._name, self._uses = ctx, gone, gone[0].name, uses
        self._lines: dict[str, dict[int, bool | None]] = {}
        self._python: dict[tuple[str, int], bool | None] | None = None
        self._by_type: set[tuple[str, int]] = set()
        self._said: dict[str, set[int]] = {}  # the lines of a file whose code has the name, whole
        self._word = re.compile(rf"(?<![\w$]){re.escape(self._name)}(?![\w$])")

    def at(self, path: str, line: int, *, by_link: bool = True) -> bool | None:
        """True: the line can mean nothing else. False: it means another thing, or says nothing that runs. None: the code does not say, as for a
        member of an object that nobody typed. ``by_link``: where the code does not say, the link that the line had is asked."""
        if not has_parser(path):
            text = COMMENT.sub("", self._ctx.head.line(path, line))
            sure = (
                self._whole.search(text)
                or self._is_the_template(path)
                or (by_link and self._word.search(text) and self._by_its_link(path, line))
            )
            return False if self._name not in text else True if sure else None
        if path not in self._lines:
            self._lines[path] = self._in(path)
        lines = self._lines[path]
        # what reads a file has no word for a key, ``{ rate: 1 }``, or an attribute, ``<Card rate={1} />``: there the link that the line had says it.
        # A link can lead through another name, too, ``Rules = dict[str, Rule]``: who says ``Rules`` does not say ``Rule``
        is_open = lines.get(line) is None and (line in lines or line in self._said[path])
        return True if is_open and by_link and self._by_its_link(path, line) else lines.get(line, False)

    def went_by_its_type(self, path: str, line: int) -> bool:
        """The type that the code gives the object on the line has it no more, and a class below that one has it: it works as long as each is of such a one."""
        return self.at(path, line) is None and (path, line) in self._by_type

    def further(self, path: str, line: int) -> tuple[int, ...]:
        """The lines that use what a pattern on this one takes out of an object: they fail with it, and say nothing of their own."""
        ts = self._ctx.names.ts
        return tuple(sorted({n for gone in self._gone for n in ts.taken_by_a_pattern(path, gone).get(line, ())})) if ts.reads(path) else ()

    @cached_property
    def can_have_it(self) -> bool:
        """Whether an object that had the member can have it still, though this definition of it went: the change defines it in the same type at another
        place, or in a class above that one, or the class answers every name now (``__getattr__``). In Python an object with the type of a class can
        be one of a class below it that has the member itself; elsewhere the type that is written decides."""
        ctx = self._ctx
        if any(map(self._is_of_another_now, self._gone)):
            return True
        there = [*ctx.hix.by_name.get(self._name, ()), *ctx.hix.fields_by_name.get(self._name, ())]
        now_is = ctx.moved | ctx.renamed
        was = {new: old for old, new in now_is.items()}
        new = [n for n in there if n.id not in ctx.bix.nodes]
        if {qual_of(n.id) for n in new} & {qual_of(gone.id) for gone in self._gone if _owner(gone)}:
            return True
        came = {owner for n in new if (owner := class_id_of(n))}
        in_python = all(map(is_python, self._gone))
        if in_python:
            owners = {now_is.get(owner, owner) for gone in self._gone if (owner := class_id_of(gone))}
            if any(owners & {*ctx.hix.ancestors(below)} for n in there if (below := class_id_of(n))):
                return True
        if any(ctx.names.ts.reads(gone.file_path) and _owner(gone) and self._is_open(gone) for gone in self._gone):
            return True
        for owner in filter(None, map(class_id_of, self._gone)):
            now = now_is.get(owner, owner)
            for each in came:
                before = was.get(each, each)
                if before in ctx.bix.ancestors(owner) or (in_python and owner in ctx.bix.ancestors(before)):
                    return True
            if now in ctx.hix.symbols and any(answers_every_name(ctx.hix, each) for each in (now, *ctx.hix.ancestors(now))):
                return True
        return False

    def _by_its_link(self, path: str, line: int) -> bool:
        """Whether the line means what is gone since a link of before led there."""
        return self._led_there(path, line) and not self.is_given_anew(path) and not self.can_have_it

    def is_given_anew(self, path: str) -> bool:
        """Whether the change writes the name in this file again, as an import from a package in place of a constant of its own: then the other lines
        of the file can mean that one, and the links of before say nothing of them. A member has its name from its type."""
        return not all(map(_owner, self._gone)) and self._is_written_again(self._name, path)

    def _is_of_another_now(self, gone: Node) -> bool:
        """Whether the type that had the member went as a whole, and the change writes its name again: it comes from a package now, or from another
        file. What the objects are of that had it, and whether that has the member, the link of before does not know."""
        ctx, above = self._ctx, owner_of(self._ctx.bix, gone)
        if above is None or self._where_it_stands(above):
            return False
        # in Go the package is brought, and not the type
        package = f'/{PurePosixPath(gone.file_path).parent.name}"' if gone.file_path.endswith(".go") else None
        return any(
            self._is_written_again(above.name, path)
            or (package is not None and any(package in ctx.head.line(path, n) for n in ctx.added_by_file[path]))
            for path in ctx.added_by_file
        )

    def _is_written_again(self, name: str, path: str) -> bool:
        """Whether a line that the change brings has the name in its code: no comment, and no text."""
        lines = [n for n in self._ctx.added_by_file.get(path, ()) if name in self._ctx.head.line(path, n)]
        root = _tree(self._ctx, path) if lines and has_parser(path) else None
        return root is not None and not lines_with_name(root, name).isdisjoint(lines)

    def _where_it_stands(self, above: Node) -> str:
        """The place of a type now, "" where it is gone. An interface can be written as a type now, and is the same for who uses it."""
        place = (_now(self._ctx, above) or above.id).rsplit(":", 1)[0]
        kinds = (NodeKind.INTERFACE, NodeKind.TYPE_ALIAS, NodeKind.CLASS, NodeKind.ENUM)
        return place if any(f"{place}:{kind}" in self._ctx.hix.nodes for kind in kinds) else ""

    def _is_open(self, gone: Node) -> bool:
        """Whether the type of TypeScript that had the member is one now of which nobody can say here that it has not."""
        above = owner_of(self._ctx.bix, gone)
        path, _, name = (self._where_it_stands(above) if above is not None else "").partition(":")
        return bool(path) and self._ctx.names.ts.can_have(path, name.rpartition(".")[2], self._name)

    def _in(self, path: str) -> dict[int, bool | None]:
        root = _tree(self._ctx, path)
        text = self._ctx.head.lines(path)
        self._said[path] = (
            lines_with_name(root, self._name) if root is not None else {n for n, line in enumerate(text, 1) if self._word.search(line)}
        )
        if self._ctx.head.is_python(path):
            out = self._in_python(path, root)
        elif self._ctx.names.ts.reads(path):
            out = self._in_typescript(path)
        else:
            out = self._in_another(path, root)
        for line, says in self._by_a_text(path, root).items() if root is not None else ():
            out[line] = either(out.get(line, False), says)
        return out

    def _in_typescript(self, path: str) -> dict[int, bool | None]:
        out: dict[int, bool | None] = {}
        for gone in self._gone:
            home = self._ctx.names.moved.get(gone.file_path, gone.file_path)
            for line, says in self._ctx.names.ts.meant(path, gone, home).items():
                out[line] = either(out.get(line, False), says)
        return out

    def _in_another(self, path: str, root: Any) -> dict[int, bool | None]:
        """The code of any other language: what binds the name there says that it is another one. Of Go its own rules are asked. All else the link of
        before says."""
        out: dict[int, bool | None] = {}
        if root is None:
            return out
        is_set = _set_and_not_declared(root, self._name)
        for gone in self._gone:
            names_it = _Names(self._ctx, gone, None)
            in_go = path.endswith(".go") and gone.file_path.endswith(".go") and gone.kind != NodeKind.FIELD
            for line in lines_with_name(root, self._name):
                says: bool | None = None if line in is_set or names_it.at(path, line) else False
                if line in is_set:  # ``now = time.Now`` sets what the package has, or had
                    beside = in_go and not _owner(gone) and PurePosixPath(gone.file_path).parent == PurePosixPath(path).parent
                    says = True if beside and self._stands_bare(path, line) else None
                elif says is None and in_go:
                    if lost_to(self._ctx, gone, path, line) is None:
                        says = None if root.has_error else False  # what is not read means nothing else by that
                    elif self._stands_bare(path, line):  # behind a dot, ``time.After``, the link of before says whose it was
                        says = True
                out[line] = either(out.get(line, False), says)
        return out

    def _in_python(self, path: str, root: Any) -> dict[int, bool | None]:
        """A member is never a bare name, in a file that cannot be read as in any other."""
        is_none = _only_bare(root, self._name) if root is not None and all(map(_owner, self._gone)) else set[int]()
        return {line: False if says is None and line in is_none else says for line, says in self._of_python(path, root).items()}

    def _of_python(self, path: str, root: Any) -> dict[int, bool | None]:
        if self._ctx.names.module(path) is None and root is not None:  # of Python 2, or in the middle of a change
            text = self._ctx.head.lines(path)
            takes = any(can_take(self._name, written_as(gone.file_path), text) for gone in self._gone if not _owner(gone))
            return {line: True if takes and self._stands_bare(path, line) else None for line in lines_with_name(root, self._name)}
        if self._python is None:
            self._python = {}
            for uses in uses_left(self._ctx.names, list(self._gone)).values() if self._uses is None else [self._uses]:
                for use in uses:
                    says = True if use.verdict is Verdict.BROKEN else None if use.verdict in (Verdict.UNCLEAR, Verdict.UNSEEN) else False
                    self._python[use.path, use.line] = either(self._python.get((use.path, use.line), False), says)
                    self._by_type |= {(use.path, use.line)} if use.by_type else set()
        return {line: says for (there, line), says in self._python.items() if there == path}

    def _by_a_text(self, path: str, root: Any) -> dict[int, bool | None]:
        """The lines with a text that says the module and the name, ``"shop.tasks.charge"``, or just the name of a member. Beside the class that had it
        that is the member, ``const CALL: keyof Cart = "charge"``, ``patch.object(Cart, "charge")``, and so it is where an object is asked for it in a
        file that uses the class. Any other text, the value of a constant or a key of a row, can be it."""
        out: dict[int, bool | None] = {}
        owners = {owner for gone in self._gone if (owner := _owner(gone))}
        uses_it = any(lines_with_name(root, owner) for owner in owners)
        for node, text in _texts_of(root):
            if (is_whole := self._whole.search(text)) or text == self._name:
                sure = is_whole or (uses_it and (_asks_an_object(node) or any(_stands_beside(node, owner) for owner in owners)))
                line = node.start_point[0] + 1
                out[line] = either(out.get(line, False), True if sure else None)
        return out

    @cached_property
    def _whole(self) -> re.Pattern[str]:
        """The module and the name together, as settings, scripts and texts write them: ``shop.tasks.charge``, ``shop.tasks:charge``, ``cart::charge``,
        ``from shop.tasks import charge``."""
        said = set()
        for gone in self._gone:
            file = PurePosixPath(gone.file_path)
            of = re.escape(file.parent.name if file.stem in _OF_THE_FOLDER or file.suffix == ".go" else file.stem)
            if of:
                said.add(rf"(?<![\w-])(?:[\w-]+[./]|\w+::)*{of}(?:::|[.:#]){re.escape(qual_of(gone.id))}(?![\w-])")
                said.add(rf"\bfrom\s+[\w.]*(?<!\w){of}\s+import\b[^;]*\b{re.escape(self._name)}\b")
        return re.compile("|".join(sorted(said)) or r"(?!)")

    def _is_the_template(self, path: str) -> bool:
        """``cart.component.html`` beside ``cart.component.ts``: what it names are the members of that class."""
        return any(
            _owner(gone) and PurePosixPath(gone.file_path).with_suffix("") == PurePosixPath(path).with_suffix("") for gone in self._gone
        )

    def _stands_bare(self, path: str, line: int) -> bool:
        return re.search(rf"(?<![\w.]){re.escape(self._name)}(?!\w)", self._ctx.head.line(path, line)) is not None

    def _led_there(self, path: str, line: int) -> bool:
        """Whether a link of the graph as it was led from the line to one of them."""
        file, before = self._ctx.diff.by_new().get(path), line
        was = path if file is None else file.old_path
        if was is None:
            return False
        if file is not None:
            before = next((n for n in range(1, len(self._ctx.base.lines(was)) + 1) if file.map_line(n) == line), 0)
        return any(self._ctx.bix.file_of(e.source_id) == was and before in _places(e) for e in self._links)

    @cached_property
    def _links(self) -> list[Edge]:
        """The links of before to them. An import can lead to their file and say the name beside it."""
        ix, homes = self._ctx.bix, {_file_id(gone.file_path) for gone in self._gone}
        by_file = [e for home in homes for e in ix.incoming.get(home, ()) if (e.metadata or {}).get("name") == self._name]
        return by_file + [e for gone in self._gone for e in (*ix.incoming.get(gone.id, ()), *ix.other_in.get(gone.id, ()))]


def _owner(gone: Node) -> str:
    """The class or type that it was a member of."""
    return qual_of(gone.id).rpartition(".")[0].rpartition(".")[2]


def _tree(ctx: Context, path: str) -> Any:
    grammar = PY_LANGUAGE if ctx.head.is_python(path) else _grammar(path)
    return Parser(grammar).parse("\n".join(ctx.head.lines(path)).encode()).root_node if grammar is not None else None


def _set_and_not_declared(root: Any, name: str) -> set[int]:
    """The lines that set a name, ``now = 1``, in a file that declares it nowhere, with ``:=`` or ``var`` or as a parameter: then it is another file's."""
    lines, todo = set[int](), [root]
    while todo:
        node = todo.pop()
        todo += node.children
        if node.child_count or node.text != name.encode() or Does.BOUND not in _what(node, False):
            continue
        around = node.parent
        while around is not None and around.type in ("expression_list", "parenthesized_expression"):
            around = around.parent
        if around is None or not (around.type.startswith("assignment") or around.type == "compound_assignment_expr"):
            return set()
        lines.add(node.start_point[0] + 1)
    return lines


def _only_bare(root: Any, name: str) -> set[int]:
    """The lines of a file of Python that have the name as a variable alone, ``items(env)``: not behind a dot, as the key of an argument or a pattern, or
    in a text."""
    bare, other, todo = set[int](), set[int](), [root]
    while todo:
        node = todo.pop()
        todo += node.children
        if node.type == "identifier" and node.text == name.encode():
            around = node.parent
            is_key = around.type.startswith("keyword") and around.children[0] == node
            is_named = is_key or (around.type == "attribute" and around.child_by_field_name("attribute") == node)
            (other if is_named else bare).add(node.start_point[0] + 1)
    return bare - other - {node.start_point[0] + 1 for node, text in _texts_of(root) if name in text}


def _texts_of(root: Any) -> Iterator[tuple[Any, str]]:
    todo = [root]
    while todo:
        node = todo.pop()
        if "string" in node.type and not node.type.endswith(("content", "fragment")):
            yield node, (node.text or b"").decode("utf-8", errors="replace").strip("\"'`")
        todo += node.children


def texts_in(root: Any) -> Iterator[tuple[int, str]]:
    """The texts of a file of code, each with the line that it begins on."""
    return ((node.start_point[0] + 1, text) for node, text in _texts_of(root))


#: What asks an object for a member by a text, in the languages' own libraries: ``operator`` of Python, ``reflect`` of Go. That of an object
#: with a type, ``getattr(cart, "charge")``, is read with the types.
_ASKS = frozenset({"methodcaller", "attrgetter", "MethodByName", "FieldByName"})


def _asks_an_object(text: Any) -> bool:
    called = text.parent.parent.child_by_field_name("function") if text.parent.type in ("argument_list", "arguments") else None
    return called is not None and re.split(r"\W", (called.text or b"").decode("utf-8", errors="replace"))[-1] in _ASKS


def _stands_beside(text: Any, name: str) -> bool:
    """Whether what holds the text says the name, too: the arguments of one call, a variable with its type, a type with its key."""
    if text.parent.type == "literal_type":  # ``Pick<Cart, "charge">``, ``Cart["charge"]``
        text = text.parent
    return any(lines_with_name(each, name) for each in text.parent.children if each != text)


def texts_that_are(ctx: Context, path: str, word: str) -> set[int]:
    """The lines of a file of code with a text that is just *word*: no part of a longer one, and no comment."""
    root = _tree(ctx, path)
    return {line for line, text in texts_in(root) if text == word} if root is not None else set()


def _places(edge: Edge) -> set[object]:
    said = edge.metadata or {}
    return {said.get("call_line"), said.get("line"), *(at[0] for at in places_of(said) if at)}


def _file_id(path: str) -> str:
    return f"{path}:{PurePosixPath(path).name}:{NodeKind.FILE}"


def brought_by(ctx: Context, path: str) -> set[str]:
    """The texts by which the imports of a file of before name what they bring: one that goes takes nothing away."""
    file = ctx.bix.nodes.get(_file_id(path))
    if file is None:
        return set()
    said = [e.metadata or {} for e in ctx.bix.outgoing.get(file.id, ())]
    written = {str(way.get(key)) for way in said for key in ("source_specifier", "import_path") if way.get(key)}
    return written | {str(one.get("source")) for one in (file.metadata or {}).get("imports") or () if isinstance(one, dict)}
