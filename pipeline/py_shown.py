"""What a Python file shows to the files that read it, by name.

When a file changes, another one has to be read again only if it can see what changed. Of the body of a function nobody outside looks
into more than what it returns and yields, the attributes and globals that it sets, and what leads there; and of a number or a sum
of numbers nobody learns anything (:func:`_unseen`). The rest of the file is compared statement by statement, and a statement stands for the names
that others know it by.

**Every look for something in another file begins at a name in a text, and there are six ways to it**: an import of the name, a member
of a module, whatever the file calls it (``shop.make``), a path in quotes (``setattr("shop.db.make", ...)``), any word of who loads a file by its
path, the parameter of a test that is called like a fixture, and a call of a name that only one file defines. So a name
goes from file to file: who takes it sees it, and what that file shows by a statement that says it goes on from there, under the
statement's own names (:class:`Readers`). What has no name to begin at stands for every reader (:data:`EVERYBODY`).

**Nothing may read more of a file on behalf of another one.** ``test_no_file_sees_more_of_another_one_than_it_shows`` holds the call
tracer to it: with every other file :func:`masked` it has to find the same links.
``test_who_is_not_led_to_a_statement_by_a_name_has_the_same_links_without_it`` holds it to the names.
"""

from __future__ import annotations

import functools
import hashlib
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from dataclasses import dataclass, field, replace
from typing import NamedTuple

import tree_sitter_python
from tree_sitter import Language, Node, Query, Tree

from pipeline.py_imports import PyImport, module_keys
from pipeline.shown import came_or_went
from pipeline.syntax_search import captures

#: Stands for every reader of the file: a module's ``__getattr__`` answers for any name, a star brings names that the text has not.
EVERYBODY = "*"
#: Before a name that only counts where a reader itself says it as a member: the path of an import (``shop.auth`` is there once anybody
#: loads it).
_BESIDE = "/"
#: Before the name of a fixture: a test takes it by the name of a parameter, without an import.
_FIXTURE = "@"
_MARKS = frozenset({EVERYBODY, _BESIDE, _FIXTURE})
_WORD = re.compile(rb"(\.\s*)?([^\W\d]\w*)")
_STAR = re.compile(rb"\bimport[ \t]*\*")
_QUOTE_OR_NAME = re.compile(rb"[\"']|:=")
_NAMED = re.compile(rb"\bname\s*=\s*[\"'](\w+)[\"']")
_PARTS = re.compile(rb"[ \t]*;[ \t]*")
_LAYOUT = re.compile(rb"[ \t;]*\n(?:[ \t;]*\n)*")  # the end of a line, and blank ones after it
_DEFINITIONS = frozenset({"function_definition", "class_definition"})
_IMPORTS = frozenset({"import_statement", "import_from_statement", "future_import_statement"})
_GIVES = frozenset({"return_statement", "yield"})
_TARGETS = frozenset(
    {"assignment", "augmented_assignment", "for_statement", "with_item", "as_pattern", "delete_statement", "named_expression"}
)
#: What loads a file by its path, see `loads_by_path`.
_LOADERS = frozenset({"run_path", "SourceFileLoader", "spec_from_file_location"})
#: A dotted path in quotes, ``"shop.db.make"`` or ``"shop.db:make"``.
_QUOTED = re.compile(rb"[\"']([^\W\d]\w*(?:\.\w+)*[.:]\w+)[\"']")
_PLAIN_NAME = re.compile(rb"[\"']([^\W\d]\w*)[\"']")
#: Who calls one of these can bind a name that the text does not say.
_BY_ANY_NAME = re.compile(rb"(?<![\w.])(?:globals|vars|exec|eval|setattr)\s*\(")


@dataclass(frozen=True)
class Statement:
    """One statement at the top of a file, as others see it; of an import, one name that it binds."""

    names: frozenset[str]  # that others know it by
    text: bytes  # without what nobody sees, blank lines and comments
    says: bytes = b""  # the part of it by which it means something else
    place: tuple[int, int] = (0, 0)  # from byte, to byte, in the file

    @functools.cached_property
    def said(self) -> frozenset[str]:
        """The words by which it means something else, but for members."""
        return _apart(self.says)[0]

    @functools.cached_property
    def members(self) -> frozenset[str]:
        """Those behind a dot."""
        return _apart(self.says)[1]

    def __str__(self) -> str:
        return " ".join((hashlib.blake2b(self.text, digest_size=6).hexdigest(), *sorted(self.names)))


def imported_names(imports: Iterable[PyImport]) -> frozenset[str]:
    """The names that the imports of a file take from modules, ``*`` for a star import."""
    names = {str(name) for each in imports if each.get("style") != "import" for name, _alias in each.get("names") or []}
    return frozenset(names | {EVERYBODY for each in imports if each.get("is_star")})


def digest(tree: Tree) -> list[str]:
    """What :func:`changed` compares a later text of the file with. Empty for a file with a syntax error, which shows all of itself."""
    return [] if tree.root_node.has_error else [str(statement) for statement in statements(tree)]


def changed(before: list[str], tree: Tree) -> set[str]:
    """The names that stand for something else than when the file's digest was *before*, those that went and those that came included,
    and the names of the file that say one of them."""
    now = statements(tree)
    after = [str(statement) for statement in now]
    if tree.root_node.has_error or (not before and after):
        return {EVERYBODY}
    moved = came_or_went(before, after)
    if _has_a_list(before) != _has_a_list(after):  # it says which names a star import takes: without one, every name
        moved = [*before, *after]
    return along({name for statement in moved for name in statement.split(" ")[1:]}, now)


def _has_a_list(shown: list[str]) -> bool:
    return any("__all__" in statement.split(" ")[1:] for statement in shown)


def along(names: Set[str], now: Iterable[Statement], members: Set[str] = frozenset()) -> set[str]:
    """These names, and those of the statements that say one, or one of the *members* behind a dot, to the end."""
    found, left = {name.removeprefix(_FIXTURE) for name in names}, list(now)
    out = set(names)

    def says(statement: Statement) -> bool:
        return not found.isdisjoint(statement.said) or not members.isdisjoint(statement.members)

    while more := [statement for statement in left if says(statement)]:
        left = [statement for statement in left if not says(statement)]
        for name in (name for statement in more for name in statement.names if not name.startswith(_BESIDE)):
            out.add(name)
            found.add(name.removeprefix(_FIXTURE))
    return out


class Readers:
    """Who of the readers of an edited file can see the edit.

    ``reading``: a file -> those that read it: whose imports were looked up or whose calls were typed in it. ``by_name_alone``: a file ->
    those that call a name of it without an import, with the names."""

    def __init__(
        self,
        reading: Mapping[str, set[str]],
        by_name_alone: Mapping[str, Mapping[str, Set[str]]],
        imported: Callable[[str], frozenset[str]],
        text: Callable[[str], bytes],
        shown: Callable[[str], list[Statement]],
    ) -> None:
        self._reading, self._alone, self._imported = reading, by_name_alone, functools.cache(imported)
        self._said = functools.cache(lambda path: _apart(text(path)))
        self._quoted = functools.cache(lambda path: _quoted(text(path)))
        self._shown = functools.cache(shown)
        self._behind = functools.cache(self._who_reads)
        self._stars_behind = functools.cache(self._stars_that_read)
        self._behind_stars = functools.cache(self._who_reads_stars)
        self._who_say, self._who_quote = defaultdict[str, list[str]](list), defaultdict[str, set[str]](set)
        self._with_a_star, self._looked_into = set[str](), set[str]()
        self._from_star, self._same = dict[str, frozenset[str]](), dict[frozenset[str], frozenset[str]]()

    def of(self, edited: str, names: Set[str]) -> set[str]:
        """The readers of the *edited* file to whom one of the *names* leads (what :func:`changed` said). What stands between the two they
        have read as well, so the way goes only through files that one of them reads.

        In a large project a file has thousands of readers, and thousands of names come to nearly every file. So a reader is asked about a name once,
        whichever file hands it on, and a file with a star import, which hands on all that comes to it, carries none: whoever reads it stands behind
        each file that it reads (:meth:`_stars_that_read`). Where the graph does not know all who read a file over another one, these rules can find a file
        too many, which is read again for nothing, and none too few."""
        wanted = self._reading.get(edited, set()) - {edited}
        offers = {edited: set(names)}
        todo = {edited: set(names)} if names else {}  # of these, what the readers of a file have not been asked about
        led = defaultdict[str, tuple[set[str], set[str]]](lambda: (set(), set()))  # file -> the names and members that it was led on from
        by_stars, left = defaultdict[frozenset[str], set[str]](set), defaultdict[tuple[str, str], _Left](_Left)
        found, stars = set[str](), set[str]()
        nowhere = set[str]()  # readers who are not wanted, and no way goes on from them to one who is
        leads = functools.cache(lambda other: not wanted.isdisjoint(self._reading.get(other, set())))
        while todo and not wanted <= found:
            path, new = todo.popitem()
            readers = self._behind(path).readers
            stars |= readers & self._with_a_star
            nowhere.update(other for other in readers - self._looked_into - nowhere if other not in wanted and not leads(other))
            self._look_into(readers - nowhere)
            for whose, each, by_a_star in self._to_ask(path, new, path in stars, by_stars):
                able, by_mark, asked = self._who_can_take(whose, each, left), _apart_by_mark(each), set[str]()
                for other in sorted(set().union(*able.values())):
                    on_the_way = leads(other)
                    if not on_the_way and other not in wanted and not by_a_star:
                        continue
                    asked.add(other)
                    sees, took, members = self._takes(other, whose, by_mark)
                    if sees:
                        found.add(other)
                    names_, members_ = led[other]
                    if on_the_way and not (took <= names_ and members <= members_):  # else it is known where that leads
                        more = along(took - names_, self._shown(other), members - members_) - {EVERYBODY} - offers.setdefault(other, set())
                        names_ |= took
                        members_ |= members
                        if more:
                            offers[other] |= more
                            todo.setdefault(other, set()).update(more)
                for way, files in able.items():
                    left[way].files -= files & asked
                if wanted <= found:  # nobody is left to look for, so who stands behind the star imports is not worked out
                    break
        # a file with a star import never says the names that it hands on: they count for it only if somebody takes one from there, also
        # one who found nothing by it until now and is no reader of the edited file yet
        return (found | stars if found else found) & wanted

    def _to_ask(
        self, path: str, new: Set[str], by_a_star: bool, by_stars: defaultdict[frozenset[str], set[str]]
    ) -> Iterator[tuple[_Behind, Set[str], bool]]:
        """Who is asked about the *new* names of a file, and whether they come by a star import: first who reads it, then who reads the files with a star
        import behind it, about what these have not been given yet (*by_stars*)."""
        whose = self._behind(path)
        yield whose._replace(quoting=self._who_quotes(path, whose.readers)), new, by_a_star
        if behind := self._stars_behind(path):
            further = _apart_by_mark(new).plain - by_stars[behind]
            by_stars[behind] |= further
            yield self._behind_stars(behind), further, True

    def _who_can_take(self, whose: _Behind, new: Set[str], left: Mapping[tuple[str, str], _Left]) -> dict[tuple[str, str], set[str]]:
        """The readers for whom one of the *new* names can be anything, by the name and the way it comes to them. Whether one says the name is the same
        whichever file hands it on, so each is asked once (*left*: who has not been). With the path of the file in quotes it takes more, and is asked
        once more. Only a call without an import hangs on the file."""
        able = dict[tuple[str, str], set[str]]()
        for name in new:
            says = self._who_say.get(name[1:] if name[0] in (_BESIDE, _FIXTURE) else name, [])
            able["says", name] = whose.readers & left["says", name].with_those_of(says)
            able["quotes", name] = left["quotes", name].with_those_of(says) & whose.quoting
            able["calls", name] = {*whose.calling.get(name, ())}
        return able

    def _who_reads(self, path: str) -> _Behind:
        """Who stands behind a file. What they say, and who has its path in quotes, is known for those only that were looked into (:meth:`_look_into`)."""
        readers, calling = self._reading.get(path, set()), defaultdict[str, set[str]](set)
        for user, names in self._alone.get(path, {}).items():
            for name in names:
                calling[name].add(user)
        readers = readers.union(*calling.values()) if calling else readers
        self._with_a_star.update(other for other in readers if EVERYBODY in self._imported(other))
        return _Behind(readers, calling)

    def _look_into(self, files: Set[str]) -> None:
        """Reads what files say, and which paths they have in quotes, each once."""
        for path in files - self._looked_into:
            self._looked_into.add(path)
            for word in self._imported(path).union(*self._said(path)):
                self._who_say[word].append(path)
            for quoted in self._quoted(path):
                self._who_quote[quoted].add(path)

    def _who_quotes(self, path: str, readers: Set[str]) -> set[str]:
        return set().union(*(self._who_quote.get(name, set()) & readers for name in _names_of_module(path)))

    def _stars_that_read(self, path: str) -> frozenset[str]:
        """The files with a star import to which all names of a file come: they read it, or one that does."""
        found = set[str]()
        for star in self._behind(path).readers & self._with_a_star:
            if star not in found:  # else all to which it leads are found as well
                found |= self._from_a_star(star)
        return self._one_of(found)

    def _from_a_star(self, first: str) -> frozenset[str]:
        """A file with a star import and all those to which its names come, worked out once: hundreds of packages that read each other stand behind nearly
        every file. A way that comes to one that is worked out ends there."""
        found, todo = set[str](), [first]
        while todo:
            star = todo.pop()
            if star in found:
                continue
            if known := self._from_star.get(star):
                found |= known
            else:
                found.add(star)
                todo += (self._behind(star).readers & self._with_a_star) - found
        self._from_star[first] = self._one_of(found)
        return self._from_star[first]

    def _one_of(self, stars: set[str]) -> frozenset[str]:
        """The same set for the same files, so that it is held once."""
        return self._same.setdefault(kept := frozenset(stars), kept)

    def _who_reads_stars(self, stars: frozenset[str]) -> _Behind:
        """Who stands behind some files with a star import. All of them are looked into: each can take a name that comes to such a file."""
        each, calling = {star: self._behind(star) for star in stars}, defaultdict[str, set[str]](set)
        for behind in each.values():
            for name, users in behind.calling.items():
                calling[name] |= users
        readers = set[str]().union(*(behind.readers for behind in each.values()))
        self._look_into(readers)
        return _Behind(readers, calling, set().union(*(self._who_quotes(star, behind.readers) for star, behind in each.items())))

    def _takes(self, other: str, whose: _Behind, new: _ByMark) -> tuple[bool, set[str], Set[str]]:
        """Whether a file comes to one of the *new* names, those that it takes, and what it says of them behind a dot."""
        imported, (words_, behind_a_dot) = self._imported(other), self._said(other)
        taken = set(new.plain & imported) | {name for name in whose.calling.keys() & new.plain if other in whose.calling[name]}
        members = new.plain & behind_a_dot  # whatever the file calls the module: ``from hub import u``, where hub has ``u = shop``
        if other in whose.quoting:  # its words stand there with a dot or with none
            taken |= new.plain & {part for each in self._quoted(other) for part in each.split(".")}
            members |= taken
        if not _LOADERS.isdisjoint(words_) or not _LOADERS.isdisjoint(behind_a_dot):  # ``run_path("bin/ship")["ship"]``
            taken |= new.plain & (words_ | behind_a_dot)
        if EVERYBODY in imported:
            taken |= new.plain & words_
        taken |= {f"{_FIXTURE}{word}" for word in new.fixtures & words_}
        return bool(taken or members or not new.beside.isdisjoint(behind_a_dot)), taken, members


class _Behind(NamedTuple):
    """Who stands behind a file, or behind some files with a star import."""

    readers: set[str]
    calling: Mapping[str, Set[str]]  # name -> those that call it without an import
    quoting: Set[str] = frozenset()  # of those that were looked into, the ones that have its path in quotes


@dataclass
class _Left:
    """Who has not been asked about a name yet, out of a list that grows while files are looked into."""

    files: set[str] = field(default_factory=set)
    known: int = 0  # how many of the list have come in here

    def with_those_of(self, files: list[str]) -> set[str]:
        self.files.update(files[self.known :])
        self.known = len(files)
        return self.files


class _ByMark(NamedTuple):
    plain: frozenset[str]
    fixtures: frozenset[str]  # these without their mark
    beside: frozenset[str]


def _apart_by_mark(names: Set[str]) -> _ByMark:
    marked = {mark: frozenset(name[1:] for name in names if name[0] == mark) for mark in (_FIXTURE, _BESIDE)}
    return _ByMark(frozenset(name for name in names if name[0] not in marked), marked[_FIXTURE], marked[_BESIDE])


@functools.lru_cache(maxsize=4096)
def _names_of_module(path: str) -> frozenset[str]:
    """The dotted names by which a file, or a package around it, can be imported."""
    parts = [key.split(".") for key in module_keys(path)]
    return frozenset(".".join(key[:n]) for key in parts for n in range(1, len(key) + 1))


def _quoted(text: bytes) -> frozenset[str]:
    """The paths in quotes, each with those that it begins with: ``shop.db.make``, ``shop.db``, ``shop``."""
    paths = {path.decode(errors="replace").replace(":", ".") for path in _QUOTED.findall(text)}
    return frozenset(path[:end] for path in paths for end in (*(at for at, sign in enumerate(path) if sign == "."), len(path)))


def words(text: bytes) -> frozenset[str]:
    return frozenset(word.decode(errors="replace") for _, word in _WORD.findall(text))


def _apart(text: bytes) -> tuple[frozenset[str], frozenset[str]]:
    """The words of a text, and of these the ones behind a dot."""
    found = set(_WORD.findall(text))  # most of them stand there many times
    return tuple(frozenset(word.decode(errors="replace") for dot, word in found if bool(dot) == behind) for behind in (False, True))  # type: ignore[return-value]


def masked(tree: Tree, source: bytes) -> bytes:
    """The text of a file without what nobody sees of it. Every other character keeps its place."""
    text = bytearray(source)
    for start, end, needed in _unseen(source, *_scopes(tree)):
        text[start:end] = re.sub(rb"[^\n]", b" ", source[start:end])
        if needed:
            text[start] = ord("0")
    return bytes(text)


def statements(tree: Tree) -> list[Statement]:
    """The statements at the top of a file, without those that are only text."""
    source, scopes = tree.root_node.text or b"", _scopes(tree)
    unseen, inside = _unseen(source, *scopes), {scope.node.id: scope for scope in scopes[0].inner}
    found, own, at, lists = list[Statement](), set[str](), 0, _plain_lists(tree.root_node) if b"__all__" in source else {}
    for node in tree.root_node.named_children:
        if node.type == "comment" or _is_text(node):
            continue
        while at < len(unseen) and unseen[at][1] <= node.start_byte:
            at += 1
        pieces, here = [], node.start_byte
        while at < len(unseen) and unseen[at][0] < node.end_byte:
            pieces += [source[here : unseen[at][0]], b"0" if unseen[at][2] else b""]
            here = unseen[at][1]
            at += 1
        text = _LAYOUT.sub(b"\n", b"".join((*pieces, source[here : node.end_byte]))).rstrip(b" \t\n;")
        if node.type in _IMPORTS or node.id in lists:
            each = [*_of_an_import(node)] if node.type in _IMPORTS else [*_of_a_list(lists[node.id])]
            own |= {name for statement in each for name in statement.names}
        elif (definition := _definition(node)) is not None:
            globals_, with_attributes = _set_from_inside(inside[definition.id])
            name = words(_text_of(definition.child_by_field_name("name")))
            each = [Statement(_known_by(node, name, text) | globals_ | with_attributes, text, text, (node.start_byte, node.end_byte))]
            own |= name | globals_
        else:
            each = [Statement(_bound_at_the_top(node, text), text, text, (node.start_byte, node.end_byte))]
            own |= each[0].names
        found += each
    if EVERYBODY in own:  # a star import brings names that the text has not
        return found
    # ``n`` of ``n.x = 1`` in a function is mostly a name of that function, and nothing to anybody else
    return [replace(each, names=frozenset(n for n in each.names if n in own or n[0] in _MARKS)) for each in found]


# -- what nobody sees ----------------------------------------------------------------------------------------------


@dataclass
class _Scope:
    """A function, a class or a lambda, or the file."""

    node: Node
    own: list[Node] = field(default_factory=list)  # what is in it that gives, binds or sets, and not in another scope within
    inner: list[_Scope] = field(default_factory=list)


def _scopes(tree: Tree) -> tuple[_Scope, list[Node], list[Node]]:
    """The file with all that is in it, its comments and statements that are only text, and its numbers and sums."""
    groups = captures(_query(), tree.root_node)
    kinds = {node.id: kind for kind in ("scope", "part") for node in groups.get(kind, ())}
    nodes = sorted((*groups.get("scope", ()), *groups.get("part", ())), key=lambda node: (node.start_byte, -node.end_byte))
    top = _Scope(tree.root_node)
    around = [top]
    for node in nodes:
        while around[-1].node.end_byte <= node.start_byte and len(around) > 1:
            around.pop()
        around[-1].own.append(node)
        if kinds[node.id] == "scope":
            around[-1].inner.append(scope := _Scope(node))
            around.append(scope)
    return top, groups.get("text", []), groups.get("value", [])


def _unseen(source: bytes, top: _Scope, only_text: list[Node], values: list[Node]) -> list[tuple[int, int, bool]]:
    """Where the parts stand that no other file learns anything from, in the order of the file, none inside another; and whether
    something has to stand there: a value, or the only statement of a body."""
    found = [(value.start_byte, value.end_byte, True) for value in values if not _tells_something(value)]
    left = list(top.inner)
    while left:
        scope = left.pop()
        if scope.node.type != "function_definition":
            left += scope.inner
            continue
        parts = _body(scope.node)
        kept = _kept(scope, parts)
        hidden = [part for part in parts if part.id not in kept]
        found += [(part.start_byte, _behind(source, part), len(hidden) == len(parts) and part is hidden[0]) for part in hidden]
        left += [inner for inner in scope.inner if not any(p.start_byte <= inner.node.start_byte < p.end_byte for p in hidden)]
    for node in only_text:
        alone = node.type != "comment" and node.parent is not None and node.parent.type == "block" and _body_of(node.parent) == [node]
        found.append((node.start_byte, node.end_byte, alone))
    found.sort(key=lambda part: (part[0], -part[1]))
    apart: list[tuple[int, int, bool]] = []
    for part in found:
        if not apart or part[0] >= apart[-1][1]:
            apart.append(part)
    return apart


def _behind(source: bytes, part: Node) -> int:
    """Where a statement ends, with the sign that parts it from the next one in its line."""
    sign = _PARTS.match(source, part.end_byte)
    return sign.end() if sign is not None else part.end_byte


def _tells_something(value: Node) -> bool:
    """A number or a sum that others learn from: types, a path, ``ROOT / "bin/ship"``, or one with a name for a part, ``(cart := Cart()).n + 1``."""
    return _is_a_union(value) or (value.type == "binary_operator" and _QUOTE_OR_NAME.search(value.text or b"") is not None)


def _is_a_union(value: Node) -> bool:
    """``A | None``, which names types."""
    operator = value.child_by_field_name("operator")
    return operator is not None and operator.text == b"|"


def _body(function: Node) -> list[Node]:
    body = function.child_by_field_name("body")
    return _body_of(body) if body is not None else []


def _body_of(block: Node) -> list[Node]:
    return [part for part in block.named_children if part.type != "comment"]


def _kept(function: _Scope, parts: list[Node]) -> set[int]:
    """The statements of a function's body that others can learn from: what it gives, the attributes and globals that it sets, and what
    binds a name that one of these says, to the end."""
    outside = {name for node in function.own if node.type == "global_statement" for name in words(node.text or b"")}
    binds = [(node, bound) for node in function.own if (bound := _bound(node))]
    wanted = [n for n in function.own if n.type in _GIVES or (n.type in _TARGETS and b"." in _target(n))]
    wanted += [node for node, bound in binds if not outside.isdisjoint(bound)]
    need, taken = {name for node in wanted for name in words(node.text or b"")}, {node.id for node in wanted}
    while more := [node for node, bound in binds if node.id not in taken and not need.isdisjoint(bound)]:
        wanted += more
        taken |= {node.id for node in more}
        need |= {name for node in more for name in words(node.text or b"")}
    return {part.id for part in parts if any(part.start_byte <= node.start_byte and node.end_byte <= part.end_byte for node in wanted)}


def _target(node: Node) -> bytes:
    """What a statement gives something to, as it is written."""
    if node.type == "delete_statement":
        return node.text or b""
    if node.type == "with_item":  # its name is in an ``as_pattern``
        return b""
    target = node.named_children[-1] if node.type == "as_pattern" else node.child_by_field_name("left") or node.child_by_field_name("name")
    return (target.text or b"") if target is not None else b""


def _bound(node: Node) -> frozenset[str]:
    """The names that a part of a body binds."""
    return words(node.text or b"" if node.type in _IMPORTS else _target(node)) if node.type not in _GIVES else frozenset()


# -- by what name others know it -----------------------------------------------------------------------------------


def _is_text(node: Node) -> bool:
    return node.type == "expression_statement" and [child.type for child in node.named_children] == ["string"]


def _definition(node: Node) -> Node | None:
    """The function or class that a statement defines."""
    inner = node.child_by_field_name("definition") if node.type == "decorated_definition" else node
    return inner if inner is not None and inner.type in _DEFINITIONS else None


def _binds_any_name(text: bytes) -> bool:
    return _BY_ANY_NAME.search(text) is not None or _STAR.search(text) is not None


def _known_by(node: Node, own: frozenset[str], text: bytes) -> frozenset[str]:
    """The names by which others know a function or a class with its *own* name."""
    found = own | {EVERYBODY} if "__getattr__" in own or _binds_any_name(text) else own
    decorators = b" ".join(child.text or b"" for child in node.children if child.type == "decorator")
    if b"fixture" not in decorators:
        return found
    given = _NAMED.search(decorators)  # ``fixture(name="thing")``; by a name that is no text it can be called like any word there
    called = words(given[1]) if given is not None else words(decorators) if b"name" in decorators else own
    return found | {f"{_FIXTURE}{word}" for word in called}


def _bound_at_the_top(node: Node, text: bytes) -> frozenset[str]:
    """The names by which others know a statement that is neither an import nor a definition."""
    said = words(text)
    found = frozenset({EVERYBODY}) if _binds_any_name(text) else frozenset()
    if "__all__" in said:  # the names that it lists
        return found | said
    assigns = node.type == "expression_statement" and [child.type for child in node.named_children] == ["assignment"]
    return found | _bound_in(node) | (frozenset() if assigns else frozenset(f"{_BESIDE}{word}" for word in said))


def _bound_in(node: Node) -> frozenset[str]:
    """The names that a statement binds, with those in its branches."""
    found: set[str] = set()
    left = [node]
    while left:
        part = left.pop()
        if part.type in _IMPORTS:
            found |= {name for each in _of_an_import(part) for name in each.names}
        elif part.type in _DEFINITIONS or part.type in _TARGETS:
            found |= _bound(part)
        if part.type not in _DEFINITIONS and part.type != "lambda":
            left += part.named_children
    return frozenset(found)


def _set_from_inside(definition: _Scope) -> tuple[frozenset[str], frozenset[str]]:
    """What the functions in a definition set outside of it: the globals, and what has an attribute set. Which of these last words are names
    of the file, and not of a function, only the whole file says (:func:`statements`)."""
    globals_, targets, left = set[str](), set[bytes](), [definition]
    while left:
        scope = left.pop()
        left += scope.inner
        for part in scope.own:
            if part.type == "global_statement":
                globals_ |= words(part.text or b"")
            elif part.type in _TARGETS and b"." in (target := _target(part)):
                targets.add(target.partition(b".")[0])
    return frozenset(globals_ - {"global"}), frozenset().union(*map(words, targets))


def _text_of(node: Node | None) -> bytes:
    return node.text or b"" if node is not None else b""


def _plain_lists(root: Node) -> dict[int, list[str]]:
    """The statements by which a file lists the names for a star import, each with its names: one ``__all__ = ["shop", "cart"]`` and any
    ``__all__ += (...)`` behind it. None where anything else in the file says ``__all__``, or one of these has more than plain names: what
    the list holds then only the whole says."""
    those = [node for node in root.named_children if b"__all__" in (node.text or b"") and node.type != "comment"]
    found: dict[int, list[str]] = {}
    for number, node in enumerate(those):
        inner = node.named_children[0] if node.type == "expression_statement" and len(node.named_children) == 1 else None
        kind = "augmented_assignment" if number else "assignment"
        if inner is None or inner.type != kind or _text_of(inner.child_by_field_name("left")) != b"__all__":
            return {}
        operator, written = inner.child_by_field_name("operator"), inner.child_by_field_name("right")
        if written is None or written.type not in ("list", "tuple") or (operator is not None and operator.text != b"+="):
            return {}
        names = [_plain_name(part) for part in written.named_children if part.type != "comment"]
        if None in names:
            return {}
        found[node.id] = [name for name in names if name is not None]
    return found


def _plain_name(written: Node) -> str | None:
    """``shop`` for ``"shop"``; None for anything else, a text with an escape or in two pieces too."""
    match = _PLAIN_NAME.fullmatch(written.text or b"") if written.type == "string" else None
    return match[1].decode(errors="replace") if match is not None else None


def _of_a_list(names: list[str]) -> Iterator[Statement]:
    """One for each name that a file lists for a star import, in no order: another name in the list is an edit of that name alone, and an
    edit of what one of them means is none of the others. And one for that there is a list."""
    yield Statement(frozenset({"__all__"}), b"__all__")
    for name in sorted(set(names)):
        yield Statement(frozenset({name}), b"__all__ " + name.encode(), name.encode())


def _of_an_import(node: Node) -> Iterator[Statement]:
    """One for each name that an import binds, so that another name in the same line is an edit of that name alone."""
    module = node.child_by_field_name("module_name")
    path = module.text or b"" if module is not None else b""
    if any(child.type == "wildcard_import" for child in node.named_children):
        yield Statement(frozenset({EVERYBODY}), node.text or b"")
        return
    for name in node.children_by_field_name("name"):
        alias = name.child_by_field_name("alias")
        text = name.text or b""
        bound = alias.text or b"" if alias is not None else text if module is not None else text.partition(b".")[0]
        beside = frozenset(f"{_BESIDE}{word}" for word in words(path + b" " + text))
        if module is None:
            yield Statement(words(bound) | beside, b"import " + text)
            continue
        yield Statement(words(bound) | beside, b"from " + path + b" import " + text, _text_of(name.child_by_field_name("name") or name))


@functools.cache
def _query() -> Query:
    parts = " ".join(f"({kind}) @part" for kind in sorted(_TARGETS | _GIVES | _IMPORTS | {"global_statement"}))
    return Query(
        Language(tree_sitter_python.language()),
        f"""{parts} (function_definition) @scope (class_definition) @scope (lambda) @scope
        (comment) @text (expression_statement . (string) .) @text (binary_operator) @value (integer) @value (float) @value""",
    )
