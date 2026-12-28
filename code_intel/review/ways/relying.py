"""Who took for granted what is other now: who uses it, what runs in its place, who does the other end of its data, and who still says a name that is
gone."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Node
from code_intel.review.checks import TEST_SEARCH_EXCLUDES, is_test_path, qual_of, span
from code_intel.review.cited import RUN
from code_intel.review.users_outside import UsedOutside, User, _code
from code_intel.review.ways import OVERRIDES, READS, RELIES, SAYS, Place
from code_intel.review.ways.links import (
    COMMON,
    CONSTRUCTORS,
    DOES,
    Around,
    Links,
    Thing,
    has_parser,
    on_changed_lines,
    owner_of,
    said_by_a_program,
)
from code_intel.review.ways.meant import COMMENT, Meant, brought_by, texts_that_are
from code_intel.review.word_search import _DEEPEST, _joined, groups_with, matching_groups

if TYPE_CHECKING:
    from pathlib import Path

    from code_intel.review.checks import Context, Index

_FEW = 8


def places(ctx: Context, links: Around) -> Iterator[Place]:
    ix, inside = ctx.hix, ctx.diff.changed_paths()
    for thing in links.things:
        node = thing.node
        name, said = qual_of(node.id), said_by_a_program(ctx, thing)
        other = f"{name} ({said[0]})" if said and len(said[0]) < 160 else f"{name}, which is changed"
        asks = "does it still hold here, and does this bring what that needs now?"
        used = links.used.get(node.id) or _of_the_class(ctx, links, thing)
        for user in used.users if used is not None and thing.side == "head" else ():  # who uses what went: _gone
            lines = [n for n in user.lines if (user.path, n) not in links.broken]  # of the others it is said that they break
            if not user.test and (lines or not user.lines):
                does = " and ".join(user.does) + (" this one or another of its name," if user.may else "")
                yield Place(
                    user.path,
                    tuple(lines),
                    f"{does} {other}: {asks}",
                    1,
                    node.id,
                    RELIES,
                )
        if thing.side == "head":
            direct = links.users(node.id)
            for who, at in direct.items():
                if who != node.id and ix.file_of(who) in inside:
                    lines = tuple(sorted(n for n in at if n)) or (ix.nodes[who].start_line or 1,)
                    if not (lines := tuple(n for n in lines if (ix.file_of(who), n) not in links.broken)):
                        continue
                    if ctx.added_by_file.get(ix.file_of(who), set()).issuperset(lines):
                        continue  # it came with the change, and is read there
                    roles = at[lines[0]] if lines[0] in at else next(iter(at.values()))
                    does = roles[0]
                    so = f"{does.partition(' ')[0]} {other}"
                    yield Place(ix.file_of(who), lines, f"{so}: {asks}", 1, node.id, RELIES)
            for one in overriding(ix, links, node):
                yield Place(
                    one.file_path,
                    (span(one)[0],),
                    f"runs in place of {other}: does it still fit?",
                    1,
                    node.id,
                    OVERRIDES,
                )
            yield from _by_its_base(ix, links, node, name)
        yield from _other_end(ctx, links, thing, name)
    yield from _gone(ctx, links)


def _of_the_class(ctx: Context, links: Links, thing: Thing) -> UsedOutside | None:
    """Who makes a class relies on its constructor: a call of the class has an edge to the class, not to that."""
    node, ix = thing.node, ctx.hix
    owner = f"{node.id.rsplit(':', 1)[0].rpartition('.')[0]}:{NodeKind.CLASS}"
    if thing.side != "head" or node.name not in CONSTRUCTORS or owner not in ix.nodes:
        return None
    users = []
    for who, at in links.users(owner).items():
        user, lines = ix.nodes[who], sorted(n for n, roles in at.items() if n and DOES[EdgeType.CALLS] in roles)
        if lines and not ctx.changed_file(user.file_path):
            users.append(User(qual_of(who), user.file_path, lines, ["makes one"], False, False, _code(ix, user, lines)))
    return (
        UsedOutside(owner, qual_of(owner), str(NodeKind.CLASS), node.file_path, ix.nodes[owner].start_line, "modified", users)
        if users
        else None
    )


def overriding(ix: Index, links: Links, node: Node) -> list[Node]:
    """The methods of that name in every class below the one of *node*: they stay as they are when it changes, and run in its place."""
    if node.kind != NodeKind.METHOD:
        return []
    below, seen, found = [f"{node.id.rsplit(':', 1)[0].rpartition('.')[0]}:"], set(), []
    owners = [n for n in ix.by_file.get(node.file_path, []) if n.id.rsplit(":", 1)[0] + ":" == below[0]]
    queue = [n.id for n in owners]
    while queue:
        for sub, at in links.to.get(queue.pop(), {}).items():
            if sub in seen or not any(DOES[EdgeType.EXTENDS] in roles or DOES[EdgeType.IMPLEMENTS] in roles for roles in at.values()):
                continue
            seen.add(sub)
            queue.append(sub)
            other = ix.nodes.get(f"{sub.rsplit(':', 1)[0]}.{node.name}:{node.kind}")
            if other is not None and not ix.is_test(other):
                found.append(other)
    return found


def _by_its_base(ix: Index, links: Links, node: Node, name: str) -> Iterator[Place]:
    """Who works with the base or the interface that the class of a method is one of: it meets what is changed under that name."""
    owner = owner_of(ix, node) if node.kind == NodeKind.METHOD else None
    if owner is None:
        return
    own = owner.id.rsplit(":", 1)[0]
    for base in sorted({t for t, _, how in links.made.get(owner.id, ()) if how in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS)}):
        others = {who: at for who, at in links.users(base).items() if not who.startswith(own) and ix.nodes[who].kind != NodeKind.FILE}
        others = {
            w: at
            for w, at in others.items()
            if not any(DOES[EdgeType.EXTENDS] in roles or DOES[EdgeType.IMPLEMENTS] in roles for roles in at.values())
        }
        for who, at in others.items() if len(others) <= _FEW else ():
            if lines := tuple(sorted(n for n in at if n)):
                question = f"works with any {ix.nodes[base].name}, and {name}, which is changed, is of one: does it still hold for that?"
                yield Place(ix.file_of(who), lines, question, 5, node.id)


def _other_end(ctx: Context, links: Around, thing: Thing, name: str) -> Iterator[Place]:
    """Of a field or a setting that the changed lines set, or set no longer: who reads it."""
    ix = ctx.hix
    now, gone = on_changed_lines(ctx, links, thing)
    for word, found in (("", now), ("no longer ", gone)):
        for shared, how in sorted(found):
            if how != EdgeType.WRITES or shared not in ix.nodes:  # who sets what is only read here does not rely on it
                continue
            other = DOES[EdgeType.READS]
            ends = {w: tuple(sorted(n for n, roles in at.items() if n and other in roles)) for w, at in links.users(shared).items()}
            ends = {w: lines for w, lines in ends.items() if lines and w != thing.node.id}
            does = f"{word}sets"
            for who, lines in ends.items():
                question = (
                    f"{other.removesuffix(' it')} {qual_of(shared)}, which {name} {does} now: is that still what this one means by it?"
                )
                yield Place(ix.file_of(who), lines, question, 3 if len(ends) <= COMMON else 7, thing.node.id, READS)


# -- by the word alone: where no edge leads --


_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{3,}")
_QUOTED = re.compile(r"""(?P<q>["'`])(?P<text>[^"'`\n]{3,120})(?P=q)""")
_LETTERS = re.compile(r"[A-Za-z]{3}")
_OPEN = re.compile(r"[<{$:*]")  # begins what is put in, in the text of an address: ``/orders/<id>``, ``/orders/${id}``
#: What no person wrote, or wrote for readers alone: locked versions, data, pictures, documents. A name with "lock" or "doc" in it is none by that.
_IGNORED_SUFFIXES = ("md", "rst", "svg", "csv", "snap", "map", "lock", "sum", "lockb")
_LOCK_SUFFIXES = ("json", "yaml", "yml")
_DOC_FOLDERS = ("doc", "docs")
_DOC_PREFIXES = ("CHANGELOG", "LICENSE")
_SHRINKWRAP = "npm-shrinkwrap.json"
NO_SETTINGS = re.compile(
    rf"(?:\.(?:{'|'.join(_IGNORED_SUFFIXES)}|min\.\w+)|(?:^|/)(?:[^/]*-lock\.(?:{'|'.join(_LOCK_SUFFIXES)})|{re.escape(_SHRINKWRAP)}))$"
    rf"|(?:^|/)(?:{'|'.join(f'{name}/' for name in _DOC_FOLDERS)}|{'|'.join(_DOC_PREFIXES)})",
    re.I,
)
SETTINGS_SEARCH_EXCLUDES = (
    *TEST_SEARCH_EXCLUDES,
    *(f":(exclude,glob,icase)**/*.{ending}" for ending in _IGNORED_SUFFIXES),
    *(f":(exclude,glob,icase)**/*-lock.{ending}" for ending in _LOCK_SUFFIXES),
    f":(exclude,glob,icase)**/{_SHRINKWRAP}",
    *(f":(exclude,glob,icase)**/{folder}/**" for folder in _DOC_FOLDERS),
    *(f":(exclude,glob,icase)**/{prefix}*{suffix}" for prefix in _DOC_PREFIXES for suffix in ("", "/**")),
)
#: A line that gives a name its value, also one that the graph has no node for, in a block under a condition.
_GIVES = re.compile(r"\s*(?:(?:export|const|let|var|type|static|pub|final)\s+)*([A-Za-z_]\w*)\s*(?::[^=]+)?=(?!=)")
_SQL = frozenset(
    "TABLE ALTER CREATE COLUMN RENAME INSERT INTO SELECT FROM WHERE UPDATE DELETE DROP INDEX PRIMARY FOREIGN REFERENCES CONSTRAINT DEFAULT NULL "
    "VARCHAR INTEGER TEXT BOOLEAN TIMESTAMP UNIQUE CASCADE EXISTS VALUES BEGIN COMMIT TRUE FALSE".split()
)
_MOST_WORDS = 400  # git takes tenths of a second for so many in a large project, and half a minute for two thousand
_SAME_WORD = 12  # lines that have it: a word that stands in more says little
FRESH_LINES = 6  # as many lines as following can show for a word that is new


@dataclass
class Words:
    gone: dict[str, str] = field(default_factory=dict)  # word -> where it was
    new: dict[str, str] = field(default_factory=dict)  # a text in quotes that the change brings into a file -> which file
    names: set[str] = field(default_factory=set)  # those of them that were the name of something
    keys: dict[str, str] = field(default_factory=dict)  # those that were a key, of a setting or a word in quotes in code -> in which file
    found: dict[str, list[tuple[str, int, bytes]]] = field(default_factory=dict)  # word -> path, line and text of who still says it
    lost: set[tuple[str, str, int]] = field(default_factory=set)  # those of them that can mean nothing but what is gone: word, path, line
    further: dict[tuple[str, str, int], tuple[int, ...]] = field(default_factory=dict)  # the lines that fail with one of them
    defined: dict[str, str] = field(
        default_factory=dict
    )  # those of the names that a definition had, with its id: each line is asked what it means
    not_asked: int = 0  # how many of what is gone was not looked for, since there is too much of it
    often: Counter[str] = field(default_factory=Counter)  # words of gone whose lines are counted but not shown


def _texts(lines: list[str]) -> set[str]:
    """What stands in quotes: a key, an event, a table, a message; of an address with parts that are put in, what comes before the first."""
    texts = {m["text"] for line in lines for m in _QUOTED.finditer(line)}
    texts = {_OPEN.split(text)[0].rstrip("/") if text.startswith("/") else text.strip() for text in texts}
    return {text for text in texts if _LETTERS.search(text)}


def _put_otherwise(removed: list[str], added: list[str]) -> set[str]:
    """The texts in whose place the same line has another one now: ``emit("order.paid")`` that is ``emit("order_paid")``. One that goes with its line
    is not called otherwise by anybody."""
    left = {_QUOTED.sub('""', line).strip() for line in added}
    return _texts([line for line in removed if _QUOTED.sub('""', line).strip() in left])


#: What no word of prose has: an underscore, a digit, or capitals inside or throughout.
_NO_PROSE = re.compile(r"_|\d|[a-z][A-Z]|^[A-Z]{3,}$")
_KEY = re.compile(r"\s*(?:-\s+|export\s+)?[\"']?([A-Za-z_][\w.-]{2,})[\"']?\s*[:=]")


#: What a step of a database takes away or calls otherwise (``ALTER TABLE`` and ``DROP TABLE`` of the SQL standard).
_GOES = re.compile(r"\b(?:DROP|RENAME)\s+(?:COLUMN|TABLE)\s+(?:IF\s+EXISTS\s+)?[\"`\[]?(\w+)", re.I)
_A_SENTENCE = 6  # words: a longer line that sets nothing is text, such as a licence's


def _keys(lines: list[str]) -> set[str]:
    return {m[1] for line in lines if (m := _KEY.match(COMMENT.sub("", line)))}


def _names(lines: list[str], path: str) -> set[str]:
    """The names in a file that no parser reads: every word of a database script; elsewhere a key with its value, a text in quotes, a flag, and what
    no prose has: a word with an underscore, a digit or capitals inside. What a comment says is none."""
    lines = [COMMENT.sub("", line) for line in lines]
    prose = [line for line in lines if len(line.split()) > _A_SENTENCE and not _KEY.match(line)]
    words = {word for line in lines if line not in prose or path.endswith(".sql") for word in _WORD.findall(line)}
    if path.endswith(".sql"):
        return words
    keys = _keys(lines)
    flags = {flag for line in lines for flag in re.findall(r"(?<![\w-])--[a-z][\w-]+", line)}
    return keys | flags | _texts(lines) | {word for word in words if _NO_PROSE.search(word)}


def _is_code(path: str) -> bool:
    """Whether what the file sets are names of code, also where no graph is made of it: a stub of Python says again what the code beside it has."""
    return has_parser(path) or path.endswith(".pyi")


def _said_again(ctx: Context) -> set[str]:
    """The texts and settings that the change brings into some file: what it takes away in another one has moved. A step of a database names what it
    takes away, and a comment what is called otherwise now."""
    out = set[str]()
    for f in ctx.diff.files:
        if (new := f.new_path) is not None and not is_test_path(new) and not NO_SETTINGS.search(new) and not new.endswith(".sql"):
            after = ctx.head.lines(new)
            added = [COMMENT.sub("", after[n - 1]) for n in sorted(ctx.added_by_file.get(new, ())) if n <= len(after)]
            out |= _texts(added) if _is_code(new) else _names(added, new)
    return out


def said_elsewhere(ctx: Context) -> Words:
    """What the change takes away or renames, and that somebody else still says: a definition of any kind, a text in quotes (a key, an event, a
    table), and the names in files that no parser reads (a setting, a column, a route). No edge leads from there to the code."""
    gone: dict[str, str] = {}
    fresh: dict[str, str] = {}
    names, keys = set[str](), dict[str, str]()
    nodes: defaultdict[str, list[Node]] = defaultdict(list)
    ix, bix = ctx.hix, ctx.bix
    defined = {
        n.name for n in ix.nodes.values() if n.kind != NodeKind.EXTERNAL_MODULE
    }  # a name that nobody defines any more is one, for who imports it
    said_again = _said_again(ctx)
    for f in ctx.diff.files:
        old, new = f.old_path or f.new_path or "", f.new_path or f.old_path or ""
        before, after = ctx.base.lines(old) if f.old_path else [], ctx.head.lines(new) if f.new_path else []
        removed = [before[n - 1] for n in sorted(ctx.removed_by_file.get(old, ())) if n <= len(before)]
        added = [after[n - 1] for n in sorted(ctx.added_by_file.get(new, ())) if n <= len(after)]
        if is_test_path(new) or NO_SETTINGS.search(new):
            continue
        in_code = _is_code(new)
        still, how = "\n".join(after), "gone from"
        for n in bix.in_files([old]) if in_code else ():
            if n.start_line in ctx.removed_by_file.get(old, ()) and n.name not in defined and len(n.name) > 1:
                gone.setdefault(n.name, f"gone from {old}:{n.start_line}")
                names.add(n.name)
                nodes[n.name].append(n)
        if f.old_path and f.new_path != f.old_path and in_code:  # the file is gone or has another name: who still imports it says it so
            folder_of, stem = PurePosixPath(old).parent.name, PurePosixPath(old).stem
            gone.setdefault(f"{folder_of}.{stem}" if old.endswith((".py", ".pyi")) else f"{folder_of}/{stem}", f"gone from {old}")
        inside = [span(n) for n in bix.by_file.get(old, ()) if n.kind in RUN and n.start_line] if in_code else []
        at_the_top = [n for n in ctx.removed_by_file.get(old, ()) if n <= len(before) and not any(a < n <= b for a, b in inside)]
        for name in sorted(
            {m[1] for n in at_the_top if in_code and (m := _GIVES.match(before[n - 1]))} - defined
        ):  # a function's own is nobody else's
            if len(name) > 1 and not re.search(rf"\b{name}\b", still):
                gone.setdefault(name, f"gone from {old}")
                names.add(name)
                nodes[name].append(Node(f"{old}:{name}:{NodeKind.CONSTANT}", name, NodeKind.CONSTANT, old))
        said = (_texts(removed) - brought_by(ctx, old) if in_code else _names(removed, new)) - said_again
        for word in said & (_put_otherwise(removed, added) if in_code else _keys(removed)):
            if re.fullmatch(r"\S+", word):
                keys.setdefault(word, old)
        names |= {m[1] for line in added if new.endswith(".sql") for m in _GOES.finditer(line)}
        if not in_code and not removed and len(added) <= 200:  # a new migration, a new setting: what it names was there before
            said = _names(added, new)
            still, how = "", "named by"
        for word in sorted(said):
            if word not in still and word.upper() not in _SQL:
                gone.setdefault(word, f"{how} {old}")
        if in_code:
            old_text = "\n".join(before)
            for word in sorted(_texts(added) - gone.keys()):
                if word not in old_text:
                    fresh.setdefault(word, new)
    if not gone and not fresh:
        return Words()
    folder, at = ix.snap.where_git_looks
    found: defaultdict[str, list[tuple[str, int, bytes]]] = defaultdict(list)
    often: Counter[str] = Counter()
    too_many_new: set[str] = set()
    names_first = sorted(gone, key=lambda word: word not in names)
    asked = [*names_first, *sorted(fresh.keys() - gone.keys(), key=lambda word: (-len(word), word))][:_MOST_WORDS]
    addresses = [word for word in asked if word.startswith("/")]  # one can have a beginning of its own in front: ``/api/orders``
    # Of names that can match at the same offset, one is a prefix of the other. Reverse lexicographic order still tries the longer first.
    any_of = _joined(sorted(asked, reverse=True), _DEEPEST)
    pattern = rf"(?:(?<![\w-])|(?<=\w)(?=/))(?:{any_of})(?![\w-])"
    one_of = re.compile(pattern)
    ascii_words = {word.encode("ascii"): word for word in asked if word.isascii()}
    ascii_one_of = re.compile(pattern.encode("ascii")) if len(ascii_words) == len(asked) else None
    for path, line, text in _word_rows(folder, at, asked, addresses, ctx.added_by_file):
        prefix = text[:2_000]
        if ascii_one_of is not None and prefix.isascii():
            words_here = (ascii_words[word] for word in sorted(set(ascii_one_of.findall(prefix))))
        else:
            words_here = iter(sorted(set(one_of.findall(text.decode(errors="replace")[:2_000]))))
        for word in words_here:
            if word in often:
                often[word] += 1
            elif word not in too_many_new:
                places = found[word]
                if word not in nodes:
                    if word in gone and len(places) == (COMMON if word in names else _SAME_WORD):
                        often[word] = len(places) + 1
                        del found[word]
                        continue
                    if word not in gone and len(places) == FRESH_LINES:
                        too_many_new.add(word)
                        del found[word]
                        continue
                places.append((path, line, text))
    lost, further = set[tuple[str, str, int]](), dict[tuple[str, str, int], tuple[int, ...]]()
    for word, of in nodes.items():
        meant, places = Meant(ctx, of), found.pop(word, [])
        says = {(path, line): meant.at(path, line) for path, line, _ in places}
        lost |= {(word, *at) for at, one in says.items() if one}
        further |= {(word, *at): lines for at, one in says.items() if one and (lines := meant.further(*at))}
        can_be = [each for each in places if says[each[0], each[1]] is not False]
        if left := can_be if len(can_be) <= _SAME_WORD else [each for each in can_be if (word, *each[:2]) in lost]:
            found[word] = left
    fresh = {word: at for word, at in fresh.items() if word not in gone}
    return Words(
        gone,
        fresh,
        names,
        keys,
        found,
        lost,
        further,
        {word: of[0].id for word, of in nodes.items()},
        max(0, len(gone) - _MOST_WORDS),
        often,
    )


def _word_rows(
    folder: Path, at: str | None, asked: list[str], addresses: list[str], added_by_file: dict[str, set[int]]
) -> Iterator[tuple[str, int, bytes]]:
    """The same unique rows in the order of the word search, then the literal address search."""
    ordinary = groups_with(folder, at, asked, *SETTINGS_SEARCH_EXCLUDES)
    literal = re.compile(_joined(sorted(addresses), _DEEPEST).encode()) if addresses else None
    address_rows = (
        matching_groups(folder, at, ["-F", *(part for word in addresses for part in ("-e", word))], *SETTINGS_SEARCH_EXCLUDES)
        if addresses
        else ()
    )
    held: set[tuple[str, int, bytes]] = set()
    ambiguous: set[tuple[str, int, str]] = set()
    for first, groups in ((True, ordinary), (False, address_rows)):
        for path, rows in groups:
            if is_test_path(path) or NO_SETTINGS.search(path):
                continue
            added = added_by_file.get(path, ())
            for line, text in rows:
                if line in added:
                    continue
                row = path, line, text
                if "\ufffd" in path:
                    decoded = path, line, text.decode(errors="replace")
                    if decoded in ambiguous:
                        continue
                    ambiguous.add(decoded)
                elif first:
                    if literal is not None and literal.search(text):
                        held.add(row)
                elif row in held:
                    continue
                yield row


def said_too_often(ctx: Context) -> dict[str, str]:
    """Of what is gone, the texts that stand in too many places to show them: the text -> half a sentence that says so. Nobody has looked there."""
    words = ctx.said_elsewhere
    most = {word: COMMON if word in words.names else _SAME_WORD for word in words.gone}
    often = dict(words.often)
    often.update({word: len(at) for word, at in words.found.items() if word in words.gone and len(at) > most[word]})
    said = {word: f"`{word}`, {words.gone[word]}, still stands in {count} lines" for word, count in sorted(often.items())}
    if words.not_asked:
        said[""] = f"{words.not_asked} more names and texts that the change takes away were not looked for"
    return said


_NOTHING_THERE = "it may find nothing now, or something else"
_ONE_BELOW = "the type that the code gives the object has it no more, and a class below that one has"


def _users_of_what_went(ctx: Context, links: Around) -> Iterator[Place]:
    """Who had a link to a definition that is gone, also where another one of its name still stands, and does not mean that one now."""
    for thing in links.things:
        node, used = thing.node, links.used.get(thing.node.id)
        users = [*(used.users if used is not None else ()), *links.inside.get(node.id, ())] if thing.side == "base" else []
        if not users:
            continue
        meant, gone = Meant(ctx, [node]), f"gone from {node.file_path}:{node.start_line}"
        for user in users:
            says = {n: meant.at(user.path, n) for n in user.lines if not user.test}
            by_link = not user.may and None in says.values() and not meant.can_have_it and not meant.is_given_anew(user.path)
            lost = tuple(n for n, one in says.items() if one or (one is None and by_link))
            by_type = tuple(n for n in user.lines if meant.went_by_its_type(user.path, n))
            can_be = tuple(n for n, one in says.items() if one is None and n not in (*lost, *by_type))
            if lost:  # one question for one name that is gone, however it is found
                said = f"still says `{node.name}`, {gone}"
                lost = tuple(sorted({*lost, *(more for n in lost for more in meant.further(user.path, n))}))
                yield Place(user.path, lost, f"{said}: what does it find now?", 1, node.id, SAYS, claims=f"{said}: {_NOTHING_THERE}")
            if by_type:  # it broke by its type; whether each object is of the class below, somebody has to look
                said = f"still says `{node.name}`, {gone}"
                yield Place(user.path, by_type, f"{said}: which class is it of?", 2, node.id, SAYS, claims=f"{said}: {_ONE_BELOW}")
            if can_be:
                question = f"{' and '.join(user.does)} `{node.name}`, {gone}: what does it find now?"
                yield Place(user.path, can_be, question, 4, node.id, SAYS)


def _gone(ctx: Context, links: Around) -> Iterator[Place]:
    told = set[tuple[str, str, int]]()
    for place in _users_of_what_went(ctx, links):
        told |= {(qual_of(place.of).rpartition(".")[2], place.path, n) for n in place.lines}
        yield place
    words = ctx.said_elsewhere
    for word, at in words.found.items():
        named = word in words.names
        if word in words.gone and len(at) <= (
            COMMON if named else _SAME_WORD
        ):  # what stands in many places is another thing in most of them
            for path, line, text in at:
                if (word, path, line) in told:
                    continue
                claims = (word, path, line) in words.lost or (
                    not named and word in words.keys and _as_a_key(ctx, word, words.keys[word], path, line, text.decode(errors="replace"))
                )
                claims = claims or (
                    named and word not in words.defined
                )  # a column of a database has no definition that the graph could ask
                yield Place(
                    path,
                    (line, *words.further.get((word, path, line), ())),
                    f"{'still says' if claims else 'has the word'} `{word}`, {words.gone[word]}: what does it find now?",
                    1 if named and claims else 4,
                    words.defined.get(word, ""),
                    SAYS,
                    claims=f"still says `{word}`, {words.gone[word]}: {_NOTHING_THERE}" if claims else "",
                )


def _as_a_key(ctx: Context, word: str, was_in: str, path: str, line: int, text: str) -> bool:
    """The line has the word in quotes, and nothing else in these; or in a file of settings, gives it a value. A plain word, ``test``, is the same key
    only in files of one kind."""
    in_quotes = bool(re.search(rf"""["'`]{re.escape(word)}["'`]""", text))
    if has_parser(path):  # ``version = 2`` in code is a name of its own
        return in_quotes and line in texts_that_are(ctx, path, word)
    if not _NO_PROSE.search(word) and PurePosixPath(was_in).suffix.replace("yaml", "yml") != PurePosixPath(path).suffix.replace(
        "yaml", "yml"
    ):
        return False
    return word in _keys([text]) or (in_quotes and bool(_keys([text])))  # a line that sets something is read; any other may be printed text
