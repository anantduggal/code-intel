"""A large pull request for several first readers: what each of them gets of it.

A model names hardly more problems in a long question than in a short one. So a change with more than :data:`ROOM` characters of code is read in parts, side by
side, and each reader has the text of its own files alone. What belongs together stands in one part:

- **By names.** A function, a class, a method or a constant that one file defines and another one uses links the two, the rarer the name, the more. The two parts
  with the strongest link become one while they fit, then those with files of one folder, then the smallest.
- **Tests and prose** open no part: each goes to the code that it belongs to. Where there is no room for it whole, its diff belongs to that part.
- **A file longer than a part** is cut between its functions, never in one. A stretch without a change opens no part: it stands beside another one of its file, or
  beside what is tied to it, where there is room.
- **At most** :data:`MOST_PARTS`: where there would be more, each part gets more room.
- **Whole**, in all parts together, stand up to :data:`IN_ALL` characters: code before tests and prose, the files with the most altered lines first.
- **What no person wrote** belongs to nobody. Of a data file the few lines that somebody altered by hand are read, and a bulk of them is not (:func:`of_people`).
- **The whole diff** of what persons wrote stands in each part where it has at most :data:`FOR_ALL` characters: what goes wrong between two files is seen by whoever
  has both, and by several. A longer one is shared out like the files.
- **To compare.** Where it is shared out, the hunks of other parts that change what this one uses, or that use what this one changes, stand there as well, as far as there is room.

Nothing here needs the graph, which is built at the same time: the files are read by a parser of their own (:func:`pipeline.languages.grammars.syntax_tree`)."""

from __future__ import annotations

import heapq
import itertools
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.review import checks
from code_intel.review.code_view import changed_in
from code_intel.review.heads import _bodies, _is_function, _names, _text
from code_intel.review.ways.links import has_parser
from code_intel.review.ways.relying import DATA, NO_SETTINGS
from code_intel.review.whole import Patch
from pipeline import test_paths
from pipeline.languages.grammars import syntax_tree

if TYPE_CHECKING:
    from tree_sitter import Node

#: Characters of the changed files, with their line numbers, that one reader gets. A change that has no more is read by one alone.
ROOM = 50_000
#: Parts of one review, for each of them costs an answer. Where that is too few, each gets more room, and nothing is left out for it.
MOST_PARTS = 6
#: Characters of text in all the parts together, and of that text and the diff together, which is what the money allows (:data:`code_intel.review.flows.REVIEW`).
IN_ALL, WITH_THE_DIFF = 350_000, 540_000
FOR_ALL = 40_000  # characters of a diff that each part has whole
TO_COMPARE = 5  # one part in how many of that is, at most, for the hunks of others
OF_DATA = ROOM // 10  # characters of data in the diff of a large change: lines that somebody altered by hand, and no table
_PROSE = re.compile(r"\.(?:mdx?|rst|txt|adoc)$", re.I)
_HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)")
_EACH_HUNK = re.compile(r"(?m)^(?=@@ )")
#: How the grammars call what gives a name to something that other files can use, and what only looks like it.
_DEFINES = re.compile(
    r"(?:definition|declaration|signature|item|spec|alias|elem|declarator|assignment)$|^(?:class|method|module|singleton_method)$"
)
_DEFINES_NOT = re.compile(r"import|extern|package|parameter|field|property")
_WORDS = ("identifier", "constant", "name")  # how the types of the leaves end that are names
_ABOVE = re.compile(r"comment|^(?:attribute_item|decorator)$")  # what stands above a function and belongs to it
_STRONG = 1.0  # a tie of a stretch without a change to a part: one name that nobody else has, or several that few have
_COMMON = 400  # links that one name makes: with more of them it says nothing of any two files


@dataclass(frozen=True)
class File:
    """A changed file as it is now."""

    path: str
    lines: Sequence[str]  # none of a file that is gone, or that is no text
    was: Sequence[str]  # before the change
    diff: str


@dataclass(frozen=True)
class Hunk:
    path: str
    text: str
    alters: frozenset[str]  # the names of what it changes, or takes away
    says: frozenset[str]  # every word in it


@dataclass(frozen=True)
class Piece:
    """What a part has of a changed file: all of it, some of its lines, or its diff alone."""

    path: str
    diff: str  # what the change does to it; "" where it does nothing to these lines
    code: str = ""  # its lines with their numbers; "" where the diff alone is there
    first: int = 1
    last: int = 0
    of: int = 0  # how many lines the file has, where it is cut
    altered: int = 0  # how many the change writes or takes away in the whole file
    functions: tuple[str, ...] = ()  # those that the change alters, and those that it takes away
    hunks: tuple[Hunk, ...] = ()
    defines: frozenset[str] = frozenset()
    uses: frozenset[str] = frozenset()
    gone: frozenset[str] = frozenset()  # what it defined before the change

    @property
    def size(self) -> int:
        """The characters that it takes of a part."""
        return len(self.code or self.diff)


@dataclass(frozen=True)
class Share:
    """What one reader gets."""

    pieces: list[Piece]
    beside: list[Hunk]  # those of others, to compare


@dataclass(frozen=True)
class Shared:
    parts: list[Share]
    unchanged: list[Piece]  # stretches of long files that are in none of them, for the change leaves them as they are


def numbered(lines: Sequence[str], first: int = 1) -> str:
    return "\n".join(f"{n} | {line}" for n, line in enumerate(lines, first))


def shares(
    files: Sequence[File], tools: Collection[str] = (), room: int = ROOM, in_all: int | None = None, most: int = MOST_PARTS
) -> Shared:
    """At most so many parts, in the order of *files*; none where no code is changed. *tools*: the files that a program writes. Each altered line of every other
    file is in one part. *in_all*: how many characters of their text stand in all the parts together; what has no room is there by its diff."""
    written = [(file, _both(file)) for file in files if file.path not in tools]
    to_compare = room // TO_COMPARE
    while len((shared := _shared(written, room, in_all, to_compare)).parts) > most:
        room += max(room // 10, 1)
    return shared


def _shared(written: Sequence[tuple[File, tuple[_Code, _Code]]], room: int, in_all: int | None, to_compare: int) -> Shared:
    """The same with parts of so much *room*, however many they are."""
    code = [piece for file, says in written if not _is_beside(file.path) for piece in _pieces(file, says, room)]
    changed = sorted((piece for piece in code if piece.diff), key=lambda piece: -piece.altered)
    if not changed:
        return Shared([], [])
    beside = sorted(
        (piece for file, says in written if _is_beside(file.path) for piece in _pieces(file, says)), key=lambda piece: len(piece.code)
    )
    pieces = _with_room([*changed, *beside, *(piece for piece in code if not piece.diff)], in_all)
    links, many = _links(pieces), len(changed) + len(beside)
    parts = _joined(pieces[: len(changed)], links, room)
    full = [sum(len(pieces[n].code) for n in part) for part in parts]
    for n in range(len(changed), many):
        k = _home(n, pieces, parts, full, links, room)
        if full[k] + len(pieces[n].code) > room:
            pieces[n] = replace(pieces[n], code="")
        parts[k].add(n)
        full[k] += len(pieces[n].code)
    unchanged = list[Piece]()
    for n in range(many, len(pieces)):
        tied = {k: sum(links.get(n, {}).get(one, 0.0) for one in part) for k, part in enumerate(parts)}
        fits = [k for k in tied if pieces[n].code and full[k] + len(pieces[n].code) <= room]
        fits = [k for k in fits if tied[k] >= _STRONG or any(pieces[one].path == pieces[n].path for one in parts[k])]
        if not fits:
            unchanged.append(pieces[n])
            continue
        k = max(fits, key=lambda k: (tied[k], -full[k]))
        parts[k].add(n)
        full[k] += len(pieces[n].code)
    place = {file.path: n for n, (file, _says) in enumerate(written)}
    own = sorted(
        (sorted((pieces[n] for n in part), key=lambda piece: (place[piece.path], piece.first)) for part in parts),
        key=lambda part: (place[part[0].path], part[0].first),
    )
    users = Counter(name for piece in pieces for name in piece.uses)
    others = [[piece for other in own if other is not part for piece in other] for part in own]
    return Shared([Share(part, _to_compare(part, rest, users, to_compare)) for part, rest in zip(own, others, strict=True)], unchanged)


def _with_room(pieces: Sequence[Piece], in_all: int | None) -> list[Piece]:
    """The *pieces*, the first ones with their text as long as there is room for it, and each later one that still fits."""
    out, left = list[Piece](), in_all
    for piece in pieces:
        if left is not None and len(piece.code) > left:
            piece = replace(piece, code="")
        left = left - len(piece.code) if left is not None else None
        out.append(piece)
    return out


def is_nobodys(path: str, tools: Collection[str]) -> bool:
    """What no person wrote: *tools*, lock files, data and pictures. No other name says who wrote a file: ``license-check`` is a script."""
    return path in tools or DATA.search(path) is not None


def of_people(files: Sequence[Patch], tools: Collection[str]) -> tuple[list[Patch], dict[str, str]]:
    """A diff without what no person wrote: the files that a program writes (*tools*), and a bulk of data. The name of a data file does not say that nobody altered a
    line of it by hand, so of all of them together the shortest hunks stay, up to :data:`OF_DATA`. And how much is missing of each data file, for whoever reads the rest."""
    data = {n: _EACH_HUNK.split(patch.text) for n, patch in enumerate(files) if patch.path not in tools and DATA.search(patch.path)}
    taken, left = set[tuple[int, int]](), OF_DATA
    for size, n, k in sorted((len(hunk), n, k) for n, rows in data.items() for k, hunk in enumerate(rows) if k):
        if (left := left - size) < 0:
            break
        taken.add((n, k))
    out, missing = list[Patch](), Counter[str]()
    for n, patch in enumerate(files):
        if patch.path in tools:
            continue
        head, *hunks = data.get(n, [patch.text])
        kept = [hunk for k, hunk in enumerate(hunks, 1) if (n, k) in taken]
        if kept or not hunks:
            out.append(Patch(patch.path, head + "".join(kept)))
        if len(kept) < len(hunks):
            gone = head + "".join(hunk for k, hunk in enumerate(hunks, 1) if (n, k) not in taken)
            missing[patch.path] += sum(map(len, changed_in(gone)))
    return out, {path: f"{many} changed lines of data" for path, many in missing.items()}


def _is_beside(path: str) -> bool:
    """Tests, and what is written for readers."""
    is_test = checks.is_test_path(path) or test_paths.is_test_path(path)
    return is_test or _PROSE.search(path) is not None or (NO_SETTINGS.search(path) is not None and not has_parser(path))


# -- what a file says ------------------------------------------------------------------------------------------------------


@dataclass
class _Code:
    functions: list[tuple[int, int, str]] = field(default_factory=list)  # the outermost ones: first and last line, and the name
    defined: list[tuple[str, int]] = field(default_factory=list)  # each name with its line
    used: list[tuple[str, int]] = field(default_factory=list)


def _both(file: File) -> tuple[_Code, _Code]:
    """What a *file* says now, and what it said before, where the change takes a line of it away."""
    return _read(file.path, file.lines), _read(file.path, file.was) if changed_in(file.diff)[1] else _Code()


def _pieces(file: File, says: tuple[_Code, _Code], room: int | None = None) -> Iterator[Piece]:
    """The *file* in one piece, or, where it is longer than *room*, in as few as its functions allow; one that only got another name is there by its diff then."""
    (code, before), whole = says, numbered(file.lines)
    rows = [row for row in re.split(r"(?m)^(?=diff --git |@@ )", file.diff) if row]  # the head of the file, and each hunk
    head, hunks = "".join(row for row in rows if not row.startswith("@@ ")), [_hunk(row) for row in rows if row.startswith("@@ ")]
    there, still = {name for name, _line in code.defined}, {name for _first, _last, name in code.functions}
    gone = [(name, line) for name, line in before.defined if name not in there]
    gone_functions = [(first, last, name) for first, last, name in before.functions if name not in still]

    def altered_in(hunk: _Rows) -> tuple[list[str], set[str]]:
        """The functions that a hunk alters or takes away, and the names of all that it does so to."""
        functions = [name for a, b, name in code.functions if any(a <= n <= b for n in hunk.altered)]
        functions += [name for a, b, name in gone_functions if any(a <= n <= b for n in hunk.removed)]
        names = {name.rpartition(".")[2] for name in functions}
        names |= {name for name, line in code.defined if line in hunk.altered} | {name for name, line in gone if line in hunk.removed}
        return functions, set(filter(_says_much, names))

    is_long = room is not None and len(whole) > room
    spans = _cut(file.lines, code.functions, room) if room is not None and is_long and hunks else [(1, len(file.lines))]
    told = set[str]()
    for first, last in spans:
        held, is_all = range(first, last + 1), len(spans) == 1
        own = [hunk for hunk in hunks if is_all or any(min(max(n, 1), len(file.lines)) in held for n in hunk.altered)]
        altered = [altered_in(hunk) for hunk in own]
        functions = [name for names, _all in altered for name in names]
        theirs = {name for a, _b, name in code.functions if a not in held} - {name for a, _b, name in code.functions if a in held}
        functions = [name for name in dict.fromkeys(functions) if name not in theirs | told]  # each is told once, where it stands
        told |= set(functions)
        yield Piece(
            file.path,
            head + "".join(hunk.text for hunk in own) if own or is_all else "",
            ("" if is_long and not hunks else whole) if is_all else numbered(file.lines[first - 1 : last], first),
            first,
            last,
            0 if is_all else len(file.lines),
            sum(map(len, changed_in(file.diff))),
            tuple(functions),
            tuple(
                Hunk(file.path, hunk.text, frozenset(names), frozenset(re.findall(r"\w+", hunk.text)))
                for hunk, (_functions, names) in zip(own, altered, strict=True)
            ),
            frozenset(name for name, line in code.defined if line in held),
            frozenset(name for name, line in code.used if line in held),
            frozenset(name for name, line in gone if any(line in hunk.removed for hunk in own)),
        )


@dataclass(frozen=True)
class _Rows:
    """The text of a hunk, and which lines it is about."""

    text: str
    altered: frozenset[int]  # of the new file: those that it writes, and those on both sides of what it only takes away
    removed: frozenset[int]  # of the old one


def _hunk(text: str) -> _Rows:
    out, at, is_gone = set[int](), int(said[1]) if (said := _HUNK.match(text)) else 0, False
    for row in [*text.split("\n")[1:], " "]:
        if row[:1] == "-":
            is_gone = True
        elif row[:1] == "+":
            out.add(at)
            at, is_gone = at + 1, False
        elif row[:1] == " ":
            out |= {at - 1, at} if is_gone else set()
            at, is_gone = at + 1, False
    return _Rows(text, frozenset(out), frozenset(changed_in(text)[1]))


def _cut(lines: Sequence[str], functions: Sequence[tuple[int, int, str]], room: int) -> list[tuple[int, int]]:
    """The first and the last line of each piece: as many whole functions as there is *room* for, with what stands between them."""
    spans = list[tuple[int, int]]()
    for first, last, _name in sorted(functions):
        if spans and first <= spans[-1][1]:  # two that share a line stay together
            spans[-1] = (spans[-1][0], max(spans[-1][1], last))
        else:
            spans.append((first, last))
    edges = sorted({1, *(edge for first, last in spans for edge in (first, last + 1) if edge <= len(lines))})
    out, held = list[tuple[int, int]](), 0
    for first, after in zip(edges, [*edges[1:], len(lines) + 1], strict=True):
        size = len(numbered(lines[first - 1 : after - 1], first)) + 1
        if out and held + size <= room:
            out[-1], held = (out[-1][0], after - 1), held + size
        else:
            out.append((first, after - 1))
            held = size
    return out


def _read(path: str, lines: Sequence[str]) -> _Code:
    """What the grammar of its language finds in a file; nothing where there is none. What a function defines inside of it is its own."""
    out, end = _Code(), 0
    tree = syntax_tree(path, "\n".join(lines).encode(errors="replace"), in_part=True) if lines else None
    todo = [(tree.root_node, "")] if tree is not None else []
    while todo:
        node, around = todo.pop()
        children = node.children
        if not children:
            if node.is_named and node.type.endswith(_WORDS) and _says_much(name := _text(node)):
                out.used.append((name, node.start_point[0] + 1))
            continue
        if node.start_byte >= end:  # in no function
            if _DEFINES.search(node.type) and not _DEFINES_NOT.search(node.type):
                named = node.children_by_field_name("name") or node.children_by_field_name("left")
                words = [_text(one) for one in named if not one.children] or list(_names(node))
                out.defined += [(name, node.start_point[0] + 1) for name in words if _says_much(name)]
            if _bodies(node):
                if _is_function(node) or "method" in node.type:
                    end = node.end_byte
                    out.functions.append((_begins(node), node.end_point[0] + 1, _called(node, around)))
                elif name := next(_names(node), "") or _type_of(node, "type"):
                    around = f"{around}{name}."
        todo.extend((child, around) for child in reversed(children))
    return out


def _says_much(name: str) -> bool:
    """Whether a word can link two files: ``i`` and ``__init__`` stand everywhere."""
    return len(name) > 2 and name.isidentifier() and not name.startswith("__")


def _begins(node: Node) -> int:
    """The first line of a function, with its decorators, its attributes and the comment right above it."""
    while (
        (up := node.parent) is not None
        and up.parent is not None
        and (up.start_point[0] == node.start_point[0] or up.type == "decorated_definition")
    ):
        node = up
    row = node.start_point[0]
    while (above := node.prev_named_sibling) is not None and _ABOVE.search(above.type) and above.end_point[0] >= row - 1:
        if (before := above.prev_named_sibling) is not None and before.end_point[0] == above.start_point[0] and before.end_point[1]:
            break  # it stands behind the code of its line
        node, row = above, above.start_point[0]
    return row + 1


def _called(function: Node, around: str) -> str:
    """The name of a *function*, or of what it is the value of, with the type *around* it."""
    node: Node | None = function
    while node is not None:
        if name := next(_names(node), "") or _text(node.child_by_field_name("left")):
            of = around or (f"{of}." if (of := _type_of(function, "receiver")) else "")
            return " ".join(f"{of}{name}".split())[:120]
        node = up if (up := node.parent) is not None and not _bodies(up) else None
    return f"{around}the function at line {function.start_point[0] + 1}"


def _type_of(node: Node, part: str) -> str:
    """The type that stands in a *part* of a head: ``Cart`` in Go's ``(c *Cart[T])`` and in Rust's ``impl Total for Cart<T>``."""
    names = re.findall(r"\w+", re.split(r"[<\[]", _text(node.child_by_field_name(part)))[0])
    return names[-1] if names else ""


# -- what belongs together -------------------------------------------------------------------------------------------------


def _links(pieces: Sequence[Piece]) -> dict[int, dict[int, float]]:
    """How strongly each two pieces hang together: a name that one defines and the other one uses counts once, shared out over all that it links. A file that
    defines a name itself means its own. What one does not define any more it has given to another one that does, or it leaves its users without it."""
    defined, used = defaultdict[str, set[int]](set), defaultdict[str, set[int]](set)
    for n, piece in enumerate(pieces):
        for name in piece.defines:
            defined[name].add(n)
        for name in piece.uses:
            used[name].add(n)
    moved = {name for piece in pieces for name in piece.gone if name in defined}
    for n, piece in enumerate(pieces):
        for name in piece.gone:
            (used if name in moved else defined)[name].add(n)
    out: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for name, there in defined.items():
        users = used[name] - there
        if len(there) * len(users) > _COMMON:
            continue
        pairs = [(a, b) for b in users for a in ({a for a in there if pieces[a].path == pieces[b].path} or there)]
        for a, b in pairs:
            out[a][b] += 1 / len(pairs)
            out[b][a] += 1 / len(pairs)
    return out


def _joined(pieces: Sequence[Piece], links: Mapping[int, Mapping[int, float]], room: int) -> list[set[int]]:
    """The numbers of the *pieces* in groups of at most *room* characters; one that is longer is alone. Two groups become a new one with a number of its own, so
    whatever was known of the two is out of date by their numbers."""
    groups, sizes = {n: {n} for n in range(len(pieces))}, {n: piece.size for n, piece in enumerate(pieces)}
    folders = {n: {PurePosixPath(piece.path).parent} for n, piece in enumerate(pieces)}
    near = {n: Counter({other: strong for other, strong in links.get(n, {}).items() if other in groups}) for n in groups}
    numbers = itertools.count(len(pieces))

    def pair(a: int, b: int) -> tuple[float, int, int, int, int]:
        return -near[a][b], -len(folders[a] & folders[b]), sizes[a] + sizes[b], a, b

    def join(a: int, b: int) -> int:
        new = next(numbers)
        groups[new], sizes[new], folders[new] = groups.pop(a) | groups.pop(b), sizes[a] + sizes[b], folders[a] | folders[b]
        near[new] = Counter({other: near[a][other] + near[b][other] for other in {*near[a], *near[b]} if other in groups})
        for other, strong in near[new].items():
            near[other][new] = strong
        return new

    strongest = [pair(a, b) for a in groups for b in near[a] if a < b]
    heapq.heapify(strongest)
    while strongest:
        *_, size, a, b = heapq.heappop(strongest)
        if a in groups and b in groups and size <= room:
            new = join(a, b)
            for other in near[new]:
                heapq.heappush(strongest, pair(other, new))
    for folder in [*dict.fromkeys(PurePosixPath(piece.path).parent for piece in pieces), None]:  # None: wherever they are
        while True:
            two = heapq.nsmallest(2, (n for n in groups if folder is None or folder in folders[n]), key=lambda n: (sizes[n], n))
            if len(two) < 2 or sizes[two[0]] + sizes[two[1]] > room:
                break
            join(*two)
    return list(groups.values())


def _home(
    n: int, pieces: Sequence[Piece], parts: Sequence[set[int]], full: Sequence[int], links: Mapping[int, Mapping[int, float]], room: int
) -> int:
    """The part that a test or a page belongs to: of those with room for it the one that it names most of, then one with files of its folder, then the emptiest."""
    folder, near = PurePosixPath(pieces[n].path).parent, links.get(n, {})

    def fits(k: int) -> tuple[bool, float, bool, int]:
        is_beside = any(PurePosixPath(pieces[one].path).parent == folder for one in parts[k])
        return full[k] + len(pieces[n].code) <= room, sum(near.get(one, 0.0) for one in parts[k]), is_beside, -full[k]

    return max(range(len(parts)), key=fits)


def _to_compare(part: Sequence[Piece], others: Sequence[Piece], users: Mapping[str, int], room: int) -> list[Hunk]:
    """The hunks of *others* that change what this *part* uses, or that say the name of what it changes: those with the strongest links that there is *room* for, whole,
    in their order."""
    uses, defines = (frozenset[str]().union(*names) for names in ([p.uses for p in part], [p.defines for p in part]))
    alters, own = (
        frozenset[str]().union(*(hunk.alters for p in part for hunk in p.hunks)),
        {(h.path, h.text) for p in part for h in p.hunks},
    )
    found = dict[tuple[str, str], tuple[float, int, Hunk]]()
    for piece in others:
        for hunk in piece.hunks:
            names = (hunk.alters & (uses - defines)) | (alters & (hunk.says - piece.defines))
            if names and (hunk.path, hunk.text) not in own:
                found.setdefault((hunk.path, hunk.text), (sum(1 / max(users[name], 1) for name in names), len(found), hunk))
    taken = list[tuple[int, Hunk]]()
    for _strong, n, hunk in sorted(found.values(), key=lambda one: (-one[0], one[1])):
        if len(hunk.text) <= room:
            taken.append((n, hunk))
            room -= len(hunk.text)
    return [hunk for _n, hunk in sorted(taken, key=lambda one: one[0])]
