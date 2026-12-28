"""Flags and settings: an option, a field of an options type, a key of a table, an environment name that the change adds, changes or takes away.

Two ways lead on from there, and the graph has a link for neither. The same setting has another spelling in another place: ``--no-capture`` on the
command line is ``no_capture`` where it is read and ``NO_CAPTURE`` in the environment. And who handles its neighbours, the other options of the same
command, the other fields of the same type, the other keys of the same table, handles all of them one by one: one that does not know the new one
drops it in silence."""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from heapq import heappop, heappush
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal, TypeAlias

from code_intel.constants import EdgeType, NodeKind
from code_intel.review.checks import TEST_SEARCH_EXCLUDES, is_test_path, qual_of, span
from code_intel.review.sources import WORKTREE
from code_intel.review.ways import Place
from code_intel.review.ways.links import VALUES, Around, owner_of
from code_intel.review.ways.relying import NO_SETTINGS, SETTINGS_SEARCH_EXCLUDES
from code_intel.review.word_search import locations_with, spelled, spelled_groups
from pipeline.frameworks.context import language_for_path

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.checks import Context, Index

_FEW = 10  # places for one family: who shares the most of it, and the rarest, comes first
_SAID = 12  # places that say a name in any spelling: one with more of them is a word like any other
_MOST = 300  # names that are looked for at once

#: A name in quotes, with the dashes of an option in front.
_QUOTED = re.compile(r"""(?P<q>["'`])(?P<name>-{0,2}[A-Za-z_][\w-]{2,60})(?P=q)""")
#: The name that begins a line and is given something: an entry of a table, an argument by its name.
_ENTRY = re.compile(r"""(?P<indent>\s*)(?P<q>["'`]?)(?P<name>[A-Za-z_][\w-]{2,60})(?P=q)\s*(?::(?!:)|=(?![=>]))\s*(?P<value>.*)""")
_READ_FROM_ENV = re.compile(r"\benv\.(?P<name>[A-Z][A-Z0-9_]{2,60})\b")
_IS_ENV = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_NAME = re.compile(r"[A-Za-z_][\w-]*")
_ASCII_NAME = re.compile(_NAME.pattern.encode())

_TYPES = (NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS)

Words: TypeAlias = tuple[str, ...]


@dataclass
class _Family:
    """Settings that stand side by side: what is new among them, and what was there."""

    of: str  # what they belong to, in words
    others: set[str]
    owner: str = ""  # the id of the type that got the new one
    types: set[str] = field(
        default_factory=set
    )  # the ids of the type and of what it is made of; none for a table or the options of a command
    new: list[str] = field(default_factory=list)
    home: set[tuple[str, int]] = field(default_factory=set)  # where the new ones stand


@dataclass(frozen=True)
class _Altered:
    name: str
    how: Literal["adds", "changes", "takes away"]
    path: str
    line: int


@dataclass(frozen=True, order=True)
class _Block:
    """A definition, or some lines of a file that stand in none."""

    path: str
    first: int
    last: int
    of: str
    id: str = ""  # of the definition in the graph


def places(ctx: Context, links: Around) -> Iterator[Place]:
    altered, families = _altered(ctx, links)
    family_names = [n for family in families for n in (*family.new, *sorted(family.others))]
    family_words = {spelled(name) for name in family_names}
    options = {spelled(one.name) for one in altered if _is_said_alike(one)}
    wanted = options | family_words
    names = dict.fromkeys([one.name for one in altered] + family_names)
    asked = [name for name in names if (words := spelled(name)) and words in wanted][:_MOST]
    said, weights = _said(ctx, links, asked, families, options)
    yield from _in_another_spelling(ctx, altered, said)
    for family in families:
        yield from _handled_without(ctx, links, family, said, weights)
    yield from _made_of_it(ctx, links)


# -- what the change alters ------------------------------------------------------------------------------------------------


def _altered(ctx: Context, links: Around) -> tuple[list[_Altered], list[_Family]]:
    altered: dict[Words, _Altered] = {}
    families: dict[tuple[str, ...], _Family] = {}
    for thing in links.things:
        node = thing.node
        owner = owner_of(ctx.hix, node) if thing.side == "head" and node.kind in VALUES else None
        if owner is not None and node.id not in ctx.bix.nodes and not node.name.startswith("_"):
            types = _made_of(ctx.hix, owner)
            of_it = {field.name for sid in types for field in links.fields.get(sid, ())}
            family = families.setdefault(("type", owner.id), _Family(owner.name, of_it, owner.id, types))
            family.new.append(node.name)
            family.home.add((node.file_path, node.start_line or 1))
    for f in ctx.diff.files:
        old, new = f.old_path or "", f.new_path or ""
        if any(is_test_path(path) or NO_SETTINGS.search(path) for path in (old, new) if path):
            continue
        before, after = ctx.base.lines(old) if old else [], ctx.head.lines(new) if new else []
        was, now = [*_names(before, ctx.removed_by_file.get(old, ()))], [*_names(after, ctx.added_by_file.get(new, ()))]
        there, still, touched = _spellings(before), _spellings(after), {spelled(name) for name, _ in was}
        for name, line in now:
            words = spelled(name)
            if words in there:
                if words in touched:  # else it is used on a new line, and is what it was
                    altered.setdefault(words, _Altered(name, "changes", new, line))
                continue
            altered.setdefault(words, _Altered(name, "adds", new, line))
            if (beside := _beside(ctx, after, new, name, line)) is not None:
                key, of, others = beside
                family = families.setdefault((new, *key), _Family(of, others))
                family.new.append(name)
                family.home.add((new, line))
        for name, line in was:
            if spelled(name) not in still:
                altered.setdefault(spelled(name), _Altered(name, "takes away", old, line))
    return list(altered.values()), [family for family in list(_apart(families.values())) if len(family.others) > 1]


def _apart(families: Iterable[_Family]) -> Iterator[_Family]:
    """One for all that got the same new setting, the first: the type that declares it, then the options, then the tables of defaults and texts."""
    seen: dict[Words, _Family] = {}
    for family in families:
        words = {spelled(name) for name in family.new}
        if (first := next((seen[one] for one in sorted(words) if one in seen), None)) is not None:
            first.home |= family.home
            continue
        seen |= dict.fromkeys(words, family)
        family.new = list(dict.fromkeys(family.new))
        family.others = {name for name in family.others if spelled(name) not in words}
        yield family


def _made_of(ix: Index, owner: Node) -> set[str]:
    """A type and those that it is made of: what stands before its first field, ``class A(Base)``, ``type A = Base & {``."""
    found, queue = set[str](), [owner]
    while queue:
        one = queue.pop()
        if one.id not in found:
            found.add(one.id)
            queue += _named_first(ix, one)
    return found


def _named_first(ix: Index, one: Node) -> list[Node]:
    """The types of the project that a type names before its first field: ``class A(Base):``, ``interface A extends Base {``, ``type A = Base & {``.
    In Go and Rust nothing stands there that brings fields along."""
    language = language_for_path(one.file_path)
    if not one.start_line or language not in ("python", "typescript", "tsx", "javascript", "java", "kotlin", "csharp"):
        return []
    first, last = span(one)
    head = "\n".join(ix.snap.lines(one.file_path)[first - 1 : last])
    head = head.partition(":\n")[0] if language == "python" else re.sub(r"\([^()]*\)", "", head.partition("{")[0])
    for _ in range(3 if language != "python" else 0):  # what stands in <...> is handed to a type, and brings no field
        head = re.sub(r"<[^<>]*>", "", head)
    if "|" in head:  # one of several, and nobody knows which
        return []
    found = []
    for name in sorted(set(_NAME.findall(head)) - {one.name}):
        known = [n for n in ix.by_name.get(name, []) if n.kind in _TYPES and not ix.is_test(n)]
        here = [n for n in known if n.file_path == one.file_path]
        found += here or (known if len(known) == 1 else [])  # of two with one name nobody knows here which it is
    return found


def _names(lines: list[str], at: Iterable[int]) -> Iterator[tuple[str, int]]:
    """The settings that these lines name, as they write them."""
    for n in sorted(at):
        text = lines[n - 1] if n <= len(lines) else ""
        for m in (*_QUOTED.finditer(text), *_READ_FROM_ENV.finditer(text)):
            if m["name"].startswith("--") or _IS_ENV.fullmatch(m["name"]):
                yield m["name"], n
        if (entry := _entry(text)) is not None:
            yield entry["name"], n


def _entry(text: str) -> re.Match[str] | None:
    """An entry of a table ends with a comma or opens a table of its own. A statement does neither."""
    m = _ENTRY.match(text)
    return m if m is not None and m["value"].rstrip().endswith((",", "{", "[", "(")) else None


def _spellings(lines: list[str]) -> set[Words]:
    return {spelled(name) for text in lines for name in _NAME.findall(text)}


def _beside(ctx: Context, lines: list[str], path: str, name: str, line: int) -> tuple[tuple[str, str], str, set[str]] | None:
    """What stands beside a new one, as a key, in words, and the names: the options of the same definition, the entries of the same table."""
    if name.startswith("--"):
        around = _block(ctx.hix, path, line) or _Block(path, 1, len(lines), path)
        text = "\n".join(lines[around.first - 1 : around.last])
        return (
            ("options", around.of),
            f"the options of {around.of}",
            {n for m in _QUOTED.finditer(text) if (n := m["name"]).startswith("--")},
        )
    entry = _entry(lines[line - 1])
    if entry is None or entry["name"] != name:
        return None
    first, names, indent = line, set[str](), len(entry["indent"])
    for step in (-1, 1):
        n = line
        while 0 < n <= len(lines):
            text = lines[n - 1]
            deep = len(text) - len(text.lstrip())
            if text.strip() and deep < indent:
                break
            if deep == indent and (other := _entry(text)) is not None:
                names.add(other["name"])
            first, n = min(first, n), n + step
    return ("table", str(first)), f"the table at {path}:{max(1, first - 1)}", names


# -- where that leads ------------------------------------------------------------------------------------------------------


def _said(
    ctx: Context, links: Around, names: list[str], families: list[_Family], options: set[Words]
) -> tuple[dict[Words, dict[_Block, list[int]]], Counter[Words]]:
    """Keep lines for the places that can be shown, and count the other blocks that give a family its weights."""
    ix = ctx.hix
    folder, at = ix.snap.where_git_looks
    asked, means = {spelled(name) for name in names}, dict[str | bytes, Words | None]()
    patterns = {key: rf"(?<!\w){'[-_]?'.join(key)}(?!\w)" for key in asked}
    ascii_rules = {key: re.compile(pattern.encode(), re.I) for key, pattern in patterns.items()}
    text_rules = {key: re.compile(pattern, re.ASCII | re.I) for key, pattern in patterns.items()}
    old_words = [tuple(map(spelled, sorted(family.others))) for family in families]
    new_words = [set(map(spelled, family.new)) for family in families]
    other = {word for words in old_words for word in words}
    new = {word for words in new_words for word in words}
    option_only = options - other - new
    saturated: set[Words] = set()
    recorded_paths = set(ix.snap.files) if ix.snap.repo is not None and at != WORKTREE else set()
    weights: Counter[Words] = Counter()
    ambiguous: defaultdict[str, defaultdict[Words, set[_Block]]] = defaultdict(lambda: defaultdict(set))
    out: defaultdict[Words, defaultdict[_Block, dict[int, None]]] = defaultdict(lambda: defaultdict(dict))
    for path, rows in spelled_groups(folder, at, names, *SETTINGS_SEARCH_EXCLUDES):
        if is_test_path(path) or NO_SETTINGS.search(path):
            continue
        added = ctx.added_by_file.get(path, ())
        picked: list[tuple[int, set[Words]]] = []
        before: set[Words] = set()
        for line, text in rows:
            prefix = text[:2_000]
            if prefix.isascii():
                words = _ASCII_NAME.findall(prefix)
                source = None
            else:
                source = text.decode(errors="replace")
                words = _NAME.findall(source[:2_000])
            found = set()
            for word in words:
                if word not in means:
                    means[word] = name if (name := spelled(word.decode("ascii") if isinstance(word, bytes) else word)) in asked else None
                if (name := means[word]) is not None and name not in saturated and name not in found:
                    match = ascii_rules[name].search(text) if source is None else text_rules[name].search(source)
                    if match is not None:
                        found.add(name)
            if line in added:
                found &= new
            else:
                before.update(found)
            if found:
                picked.append((line, found))
        if not picked:
            continue
        # A path with replacement characters can represent two Git names. Keep their block counts together.
        may_repeat = "\ufffd" in path
        possible = [
            (family, words, set(words) | introduced)
            for family, words, introduced in zip(families, old_words, new_words, strict=True)
            if may_repeat or sum(word in before for word in words) > 1
        ]
        possible_words = {word for _, _, words in possible for word in words}
        file = _Laid(ix, path, path in recorded_paths and not may_repeat and "\n" not in path)
        family_at: defaultdict[_Block, defaultdict[Words, list[int]]] = defaultdict(lambda: defaultdict(list))
        blocks: defaultdict[Words, set[_Block]] = ambiguous[path] if may_repeat else defaultdict(set)
        for line, found in picked:
            if not (found := found - saturated) or (where := file.around(line)) is None:
                continue
            if line not in added:
                for word in found & other:
                    if where not in blocks[word]:
                        blocks[word].add(where)
                        weights[word] += 1
            for word in found & possible_words:
                family_at[where][word].append(line)
            for word in found & options:
                used = out[word]
                if word in option_only and where not in used and len(used) == _SAID:
                    saturated.add(word)
                    del out[word]
                else:
                    used[where][line] = None
        for where, matches in family_at.items():
            before = {word for word, lines in matches.items() if any(line not in added for line in lines)}
            shown = set()
            for family, others, words in possible:
                if (
                    where.id not in family.types
                    and (may_repeat or sum(word in before for word in others) > 1)
                    and _has_to_do_with(ix, links, family, where)
                ):
                    shown.update(words)
            for word in (shown - options) & matches.keys():
                out[word][where].update(dict.fromkeys(matches[word]))
    return {name: {where: [*lines] for where, lines in found.items()} for name, found in out.items()}, weights


class _Laid:
    """A file and its definitions, laid out once for all its lines that somebody asks for."""

    def __init__(self, ix: Index, path: str, committed: bool) -> None:
        self._ix, self._path, self._committed = ix, path, committed
        self._is_code = language_for_path(path) is not None
        spans = ix.spans_in(path) if self._is_code else ()
        changes: defaultdict[int, list[_Block]] = defaultdict(list)
        for first, last, node in spans:
            if node.kind not in (NodeKind.FILE, *VALUES):
                changes[first].append(_Block(path, first, last, qual_of(node.id), node.id))
                changes.setdefault(last + 1, [])
        self._starts: list[int] = []
        self._owners: list[_Block | None] = []
        active: list[tuple[int, _Block]] = []
        for line, starting in sorted(changes.items()):
            for block in starting:
                heappush(active, (block.last - block.first, block))
            while active and active[0][1].last < line:
                heappop(active)
            owner = active[0][1] if active else None
            if not self._owners or self._owners[-1] != owner:
                self._starts.append(line)
                self._owners.append(owner)

    @cached_property
    def lines(self) -> list[str]:
        return self._ix.snap.lines(self._path)

    @cached_property
    def _edges(self) -> list[int]:
        """The lines that begin at the edge."""
        return [n for n, text in enumerate(self.lines, 1) if text.strip() and not text[0].isspace()]

    def around(self, line: int) -> _Block | None:
        """The smallest definition around it, else from the last line before it that begins at the edge to the next one, as ``register({`` to ``});``."""
        if not self._committed and line > len(self.lines):
            return None
        start = bisect_right(self._starts, line)
        if start and (found := self._owners[start - 1]) is not None:
            return found
        if line > len(self.lines):
            return None
        if not self._is_code:
            return _Block(self._path, 1, len(self.lines), self._path)
        at = bisect_right(self._edges, line)
        last = self._edges[at] if at < len(self._edges) else len(self.lines)
        return _Block(self._path, self._edges[at - 1] if at else 1, last, self._path)


def _block(ix: Index, path: str, line: int) -> _Block | None:
    """The smallest definition around a line that is more than a value."""
    near = [
        (last - first, _Block(path, first, last, qual_of(n.id), n.id))
        for first, last, n in ix.spans_in(path)
        if first <= line <= last and n.kind not in (NodeKind.FILE, *VALUES)
    ]
    return min(near)[1] if near else None


def _statement(lines: list[str], path: str, line: int) -> _Block:
    """What stands in no definition: from the last line before it that begins at the edge to the next one, as ``register({`` to ``});``."""

    def at_the_edge(n: int) -> bool:
        return bool(lines[n - 1].strip()) and not lines[n - 1][0].isspace()

    first = next((n for n in range(line, 0, -1) if at_the_edge(n)), 1)
    last = next((n for n in range(line + (first == line), len(lines) + 1) if at_the_edge(n)), len(lines))
    return _Block(path, first, last, path)


def _as_before(ctx: Context, found: dict[_Block, list[int]]) -> dict[_Block, list[int]]:
    """Those of the lines that the change did not write."""
    kept = {
        where: [n for n in lines if n not in added] if (added := ctx.added_by_file.get(where.path)) else lines
        for where, lines in found.items()
    }
    return {where: lines for where, lines in kept.items() if lines}


def _is_said_alike(one: _Altered) -> bool:
    """An option, or a name of the environment. An entry of a table is a word like any other, and a field is followed by the graph."""
    return one.name.startswith("--") or _IS_ENV.fullmatch(one.name) is not None


def _in_another_spelling(ctx: Context, altered: list[_Altered], said: dict[Words, dict[_Block, list[int]]]) -> Iterator[Place]:
    """Who names the same setting, in its own way."""
    for one in filter(_is_said_alike, altered):
        found = _as_before(ctx, said.get(spelled(one.name), {}))
        if len(found) <= _SAID:
            for where, lines in found.items():
                question = (
                    f"names the setting `{one.name}`, which the change {one.how} at {one.path}:{one.line}: do both still mean the same?"
                )
                yield Place(where.path, tuple(lines[:6]), question, 1 if one.how == "takes away" else 2, f"setting {one.name}")


def _handled_without(
    ctx: Context, links: Around, family: _Family, said: dict[Words, dict[_Block, list[int]]], weights: Counter[Words]
) -> Iterator[Place]:
    """Who handles several of the family and none of the new ones. A name says the more, the fewer say it."""
    knows = {where for name in family.new for where in said.get(spelled(name), {})}
    knows |= {where for path, line in family.home if (where := _block(ctx.hix, path, line)) is not None}
    shares: defaultdict[_Block, dict[str, list[int]]] = defaultdict(dict)
    weight = dict[str, float]()
    for name in sorted(family.others):
        words = spelled(name)
        found = _as_before(ctx, said.get(words, {}))
        count = weights[words]
        weight[name] = max(math.log(max(len(ctx.hix.symbols), 1) / count), 0.0) if count else 0.0
        for where, lines in found.items():
            shares[where][name] = lines
    # what the change touches is read anyway, and a file of settings or texts does nothing with them
    rows = [
        (ctx.changed_file(where.path), language_for_path(where.path) is None, -sum(weight[name] for name in names), where)
        for where, names in shares.items()
        if len(names) > 1
        and where not in knows
        and where.id not in family.types
        and _has_to_do_with(ctx.hix, links, family, where)
        and not _is_linked(ctx.hix, links, family, where, names)
    ]
    new = ", ".join(f"`{name}`" for name in family.new[:3]) + (" ..." if family.new[3:] else "")
    for *_, where in sorted(rows)[: _FEW if family.types else _FEW // 2]:
        names = shares[where]
        some = ", ".join(sorted(names, key=lambda name: (-weight[name], name))[:3])
        lines = sorted({line for at in names.values() for line in at})
        question = f"handles {some} of {family.of}, and not the new {new}: does it have to know that?"
        yield Place(where.path, tuple(lines[:8]), question, 2, f"family {family.of}")


def _has_to_do_with(ix: Index, links: Around, family: _Family, where: _Block) -> bool:
    """Whether the code there has to do with the type of the family, by a link of the graph: it uses a field of it, it names it, or its file imports it.
    The names of two fields are words like any others: ``to``, ``path`` and ``asked`` stand in every second function."""
    if not family.types:
        return True
    file = f"{where.path}:{PurePosixPath(where.path).name}:{NodeKind.FILE}"
    used = {target for user in (where.id, file) for target, _, _ in links.made.get(user, ())}
    used |= {edge.target_id for edge in ix.outgoing.get(file, ()) if edge.type == EdgeType.IMPORTS}
    owners = {owner.id for target in used if (node := ix.nodes.get(target)) is not None and (owner := owner_of(ix, node)) is not None}
    return not family.types.isdisjoint(used | owners)


def _is_linked(ix: Index, links: Around, family: _Family, where: _Block, names: Iterable[str]) -> bool:
    """Whether the graph knows whose fields a function reads and sets by these names: another type's, or two of this one, and then
    :mod:`code_intel.review.ways.following` asks."""
    if not family.types or not where.id or ix.nodes[where.id].kind in _TYPES:
        return False
    words = {spelled(name) for name in names}
    fields = [
        ix.nodes[target] for target in sorted({target for target, _, _ in links.made.get(where.id, ())}) if ix.nodes[target].kind in VALUES
    ]
    owners = [owner.id for node in fields if spelled(node.name) in words and (owner := owner_of(ix, node)) is not None]
    return bool(owners) and (not family.types & {*owners} or owners.count(family.owner) > 1)


def _made_of_it(ctx: Context, links: Around) -> Iterator[Place]:
    """Who takes a type that is made of the one with the new field: it is handed the new one, too, and nothing says so."""
    ix, new = ctx.hix, defaultdict[str, list[str]](list)
    for thing in links.things:
        if (
            thing.side == "head"
            and thing.node.kind in VALUES
            and thing.node.id not in ctx.bix.nodes
            and not thing.node.name.startswith("_")
        ):
            owner = owner_of(ix, thing.node)
            if owner is not None and owner.id in ctx.bix.nodes:
                new[owner.id].append(thing.node.name)
    if not new:
        return
    below: defaultdict[str, list[Node]] = defaultdict(list)
    for node in ix.symbols.values():
        if node.kind in _TYPES and not ix.is_test(node):
            for base in _named_first(ix, node):
                below[base.id].append(node)
    by_owner: dict[str, list[Node]] = {}
    for owner in new:
        seen, queue = {owner}, [*below[owner]]
        subtypes = by_owner[owner] = []
        while queue:
            node = queue.pop(0)
            if node.id in seen:
                continue
            seen.add(node.id)
            queue += below[node.id]
            subtypes.append(node)
    folder, at = ix.snap.where_git_looks
    matches = locations_with(folder, at, {node.name for nodes in by_owner.values() for node in nodes}, *TEST_SEARCH_EXCLUDES)
    for owner, names in new.items():
        shown: set[_Block] = set()
        for node in by_owner[owner]:
            question = f"takes a {node.name}, which has the new `{names[0]}` of {ix.nodes[owner].name}, too: does it honour that?"
            for where, lines in sorted(_naming(ctx, node, matches.get(node.name, ())).items())[: _FEW // 2]:
                if where not in shown and len(shown) < _FEW:  # the nearest types first
                    shown.add(where)
                    yield Place(where.path, tuple(lines[:4]), question, 2, f"made of {owner}")


def _naming(ctx: Context, node: Node, matches: Iterable[tuple[str, int]]) -> dict[_Block, list[int]]:
    """The functions that name a type, by its name as it is written: the graph has no link from a function to the type of what it takes in every
    language."""
    ix = ctx.hix
    out: defaultdict[_Block, list[int]] = defaultdict(list)
    for path, line in matches:
        if language_for_path(path) == language_for_path(node.file_path) and not is_test_path(path) and not ctx.changed_file(path):
            where = _block(ix, path, line)
            if where is not None and ix.nodes[where.id].kind not in _TYPES:
                out[where].append(line)
    return out
