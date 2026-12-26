"""Settings that a change moves to another file. None is gone from the project, and yet the code that asks for one fails where it runs before the second file
is read: ``conf.getint("worker", "POOL_SIZE")`` finds nothing then, and has no value to fall back on. Nothing in the code says which file a setting comes from,
so all of its askers are one lead with one question."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, TypeAlias

import yaml

from code_intel.review import unread
from code_intel.review.checks import is_test_path
from code_intel.review.config_keys import _MAX_BYTES
from code_intel.review.ways import Place
from code_intel.review.ways.links import Around, has_parser
from code_intel.review.ways.meant import _texts_of, _tree
from code_intel.review.ways.relying import NO_SETTINGS
from code_intel.review.word_search import _knows_perl, lines_matching, lines_with

if TYPE_CHECKING:
    from code_intel.review.checks import Context

#: The names around a setting and its own: ``("worker", "options", "pool_size")``.
Chain: TypeAlias = tuple[str, ...]

_IN_BLOCKS = (".yml", ".yaml", ".json")
_IN_SECTIONS = (".toml", ".ini", ".cfg", ".conf", ".properties")
_SECTION = re.compile(r"\s*\[{1,2}\s*([^\[\]]+?)\s*\]{1,2}\s*(?:[#;].*)?$")
_KEY = re.compile(r"\s*[\"']?([A-Za-z_][\w.-]*)[\"']?\s*[:=]")
_NAME = re.compile(r"[\w.-]+")
_AT_ONCE = 200  # names in one search of git
_NAMED = 3  # files that the question names
_DEEPEST = 100  # mappings and lists in each other: what lies deeper is data, no settings

_ARGUMENTS = frozenset({"argument_list", "arguments", "value_arguments"})
_INDEXES = frozenset({"subscript", "subscript_expression", "index_expression", "array_access"})
#: ``(a)``, ``a as T``, ``a!``, ``await a``: the same thing with something around it.
_WRAPPED = frozenset({"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression", "await_expression"})
_INNER = ("function", "object", "value", "operand", "receiver")  # the fields that hold what an expression asks something of
_FUNCTION = re.compile(r"function|method|lambda|closure")
#: What reads a folder as a whole, in the libraries of the languages.
_LISTS = r"glob|iterdir|listdir|scandir|os\.walk|WalkDir|ReadDir|read_dir|readdir"


@dataclass(frozen=True)
class _Move:
    was: str
    now: tuple[str, ...]  # one file, or each that has these settings now, as one for each place where the program runs
    settings: frozenset[Chain]
    stay: frozenset[Chain]  # those of all these files that were there before and are there now


@dataclass(frozen=True)
class _Ask:
    path: str
    line: int
    section: str
    said: str  # the name as the code writes it
    name: str  # ... and as the file does
    fails: int  # 0: nothing beside it to fall back on; 1: asked first whether it is there; 2: a value beside it; 3: it gives one to all who ask


def places(ctx: Context, _links: Around) -> Iterator[Place]:
    moves = list(_moves(ctx))
    said = _said_in(ctx, [chain for move in moves for chain in move.settings])
    for move in moves:
        asks = list(_asks(ctx, move, said))
        by_code = {(ask.section, ask.name) for ask in asks if ask.fails == 3}
        asks = [replace(ask, fails=2) if (ask.section, ask.name) in by_code else ask for ask in asks if ask.fails < 3]
        asks.sort(key=lambda ask: (ask.fails, ask.path, ask.line))
        given = _given_by_another(ctx, move, {(ask.section, ask.name) for ask in asks})
        asks = [ask for ask in asks if (ask.section, ask.name) not in given]
        if not any(ask.fails < 2 for ask in asks) or any(_read_together(ctx, move.was, now) for now in move.now):
            continue
        question = _question(move, asks)
        at: dict[tuple[int, str], list[int]] = defaultdict(list)
        for ask in asks:
            at[ask.fails, ask.path].append(ask.line)
        for (fails, path), lines in at.items():
            yield Place(path, tuple(dict.fromkeys(lines)), question, 1 + fails, "", unread.SAYS, claims=question)


def _question(move: _Move, asks: list[_Ask]) -> str:
    of = ", ".join(f"`{name}`" for name in dict.fromkeys(ask.section for ask in asks))
    lines = list({(ask.path, ask.line): ask.fails for ask in reversed(asks)}.values())
    bare, checked = lines.count(0), lines.count(1)
    how = [f"the first {bare} without a value beside them to fall back on"] if bare else []
    how += [f"{'then ' if bare else 'the first '}{checked} that ask first whether it is there"] if checked else []
    other = next((f" (`{ask.said}` in the code is `{ask.name}` in the file)" for ask in asks if ask.said != ask.name), "")
    to = ", ".join(f"`{path}`" for path in move.now[:_NAMED]) + (f" and {len(move.now) - _NAMED} more" if len(move.now) > _NAMED else "")
    read = (
        "is the second file read before each of these runs? Where it is not"
        if len(move.now) == 1
        else ("is one of these files read before each of these runs? Where none is")
    )
    return (
        f"settings of {of} moved from `{move.was}` to {to}, and {len(lines)} line{'s' if len(lines) > 1 else ''} of code ask for "
        f"them{other}, {', '.join(how)}: {read}, the setting has no value"
    )


# -- what moves --------------------------------------------------------------------------------------------------------------


def _moves(ctx: Context) -> Iterator[_Move]:
    """Each file is read once before and once after, however many the change has: a release that raises the version of every package has hundreds."""
    gone, stay, fresh = dict[str, set[Chain]](), dict[str, set[Chain]](), defaultdict[Chain, list[tuple[str, Chain]]](list)
    for f in ctx.diff.files:
        if f.old_path and f.new_path and f.old_path != f.new_path:
            continue  # the file itself has another name: who names it is asked by another way
        path = f.new_path or f.old_path or ""
        if not path.endswith(_IN_BLOCKS + _IN_SECTIONS) or NO_SETTINGS.search(path) or is_test_path(path):
            continue
        before, after = ctx.base.lines(path) if f.old_path else [], ctx.head.lines(path) if f.new_path else []
        if sum(map(len, before)) + sum(map(len, after)) > _MAX_BYTES:
            continue
        had, has = _settings(before, path), _settings(after, path)
        if had is None or has is None:
            continue
        gone[path], stay[path] = had - has, had & has
        for chain in has - had:
            fresh[chain[-2:]].append((path, chain))
    for was, chains in gone.items():
        moved = defaultdict[tuple[str, ...], set[Chain]](set)
        for chain in sorted(chains):
            to = {now for now, other in fresh.get(chain[-2:], ()) if now != was and _ends_alike(chain, other)} if len(chain) > 1 else ()
            if to:
                moved[tuple(sorted(to))].add(chain)
        for now, settings in moved.items():
            yield _Move(was, now, frozenset(settings), frozenset(stay[was].union(*(stay[path] for path in now))))


def _ends_alike(one: Chain, other: Chain) -> bool:
    """The second file can have a name or two around all that it holds."""
    short = min(len(one), len(other))
    return one[-short:] == other[-short:]


def _settings(lines: list[str], path: str) -> set[Chain] | None:
    """Each setting of a file, by the names around it; None for a text that is no such file, as a template, data, or several documents in one."""
    return _in_blocks(lines) if path.endswith(_IN_BLOCKS) else _in_sections(lines, dotted=path.endswith((".toml", ".properties")))


#: In place of a name that is itself a mapping or a list, ``? {a: 1} : 2``. What stands in it or below it is no setting, but an alias can lead there.
_NO_NAME = "\0"


@dataclass
class _Open:
    """A mapping or a list whose end has not come yet."""

    around: Chain  # the names around what is in it
    is_mapping: bool
    brings: list[Chain] | None  # what an alias of it stands for, nothing before its end; None: it has no anchor
    since: int  # how many settings were written before it
    key: Chain | None = None  # that of the value which comes next, with the names around it; None: next comes a name


def _in_blocks(lines: list[str]) -> set[Chain] | None:
    """Event by event, as the file is written, for YAML's own tree of a file can lead back into itself and be deeper than its reader has room for. An alias,
    ``*shared``, has what is written below its anchor so far, so one inside of it adds nothing. Aliases of aliases can stand for more settings than the file has
    letters: then it is no file of settings."""
    text = "\n".join(lines).replace("\t", "  ")
    out, above, documents = list[Chain](), [_Open(Chain(), False, None, 0)], 0
    shared = dict[str, str | list[Chain]]()  # by its anchor a text, or the settings of a part
    try:
        for event in yaml.parse(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
            documents += isinstance(event, yaml.DocumentStartEvent)
            if documents > 1 or len(above) > _DEEPEST or len(out) > len(text):
                return None
            if isinstance(event, yaml.CollectionEndEvent):
                ended = above.pop()
                if ended.brings is not None:
                    ended.brings += dict.fromkeys(chain[len(ended.around) :] for chain in out[ended.since :])
            if not isinstance(event, yaml.NodeEvent):
                continue
            means: str | list[Chain] = event.value if isinstance(event, yaml.ScalarEvent) else []
            if event.anchor is not None:
                is_alias = isinstance(event, yaml.AliasEvent)
                if (event.anchor in shared) != is_alias:
                    return None  # an alias without an anchor, an anchor given twice: YAML's own reader takes neither
                means = shared.setdefault(event.anchor, means)
            here = above[-1]
            within = here.key or here.around
            if here.is_mapping and here.key is None:
                within, here.key = (*here.around, _NO_NAME), (*here.around, means if isinstance(means, str) else _NO_NAME)
                out.append(here.key)
            else:
                here.key = None
            if isinstance(event, yaml.CollectionStartEvent) and isinstance(means, list):
                above.append(
                    _Open(within, isinstance(event, yaml.MappingStartEvent), means if event.anchor is not None else None, len(out))
                )
            elif isinstance(means, list):
                out += [(*within, *chain) for chain in means]
    except yaml.YAMLError:
        return None
    return {chain for chain in out if _NO_NAME not in chain}


def _in_sections(lines: list[str], *, dotted: bool) -> set[Chain]:
    out, around = set[Chain](), Chain()
    for line in lines:
        if m := _SECTION.match(line):
            around = tuple(part.strip(" \"'") for part in m[1].split(".")) if dotted else (m[1].strip(" \"'"),)
        elif m := _KEY.match(line):
            out.add((*around, *(m[1].split(".") if dotted else (m[1],))))
    return out


# -- who asks for it ---------------------------------------------------------------------------------------------------------


def _asks(ctx: Context, move: _Move, words: Mapping[str, set[str]]) -> Iterator[_Ask]:
    """The lines of code that ask for a setting by the name of its section and its own. One name alone, ``pool``, is a word like any other. Written in
    other letters it counts where the project asks for the settings that stay in other letters, too: then the reader of its settings takes any."""
    others = {chain[-1] for chain in move.stay}
    free: bool | None = None
    for ask in _asked(ctx, move.settings, words):
        if ask.said != ask.name:
            if ask.said in others:
                continue  # it is a setting of its own
            if free is None:
                free = any(one.said != one.name and one.said not in others for one in _asked(ctx, move.stay, _said_in(ctx, move.stay)))
            if not free:
                continue
        yield ask


def _asked(ctx: Context, settings: Collection[Chain], said: Mapping[str, set[str]]) -> Iterator[_Ask]:
    by_name = defaultdict[str, list[Chain]](list)
    for chain in settings:
        if len(chain) > 1:
            by_name[chain[-1].lower()].append(chain)
    for path, words in sorted(said.items()):
        wanted = {
            name: [chain for chain in chains if not words.isdisjoint(part.lower() for part in chain[:-1])]
            for name, chains in by_name.items()
            if name in words
        }
        if any(wanted.values()) and has_parser(path) and not is_test_path(path):
            yield from _asked_in(ctx, path, wanted)


def _said_in(ctx: Context, settings: Collection[Chain]) -> dict[str, set[str]]:
    """By file of code, which names of these settings and of what is around them it has in quotes."""
    names = {name.lower() for chain in settings for name in chain if _NAME.fullmatch(name)}
    said = defaultdict[str, set[str]](set)
    quoted = re.compile(r"""["'`]([\w.-]+)["'`]""")
    for path, _, text in _in_quotes(ctx, sorted(names)):
        said[path] |= {part for one in quoted.findall(text) for part in (one.lower(), *one.lower().split("."))}
    return said


def _in_quotes(ctx: Context, names: list[str]) -> Iterator[tuple[str, int, str]]:
    """The lines of code that have one of *names* in quotes, in any letters, or at the end of names with dots between them."""
    folder, at = ctx.hix.snap.where_git_looks
    endings = sorted({f"*{PurePosixPath(path).suffix}" for path in ctx.head.files if has_parser(path)})
    kind = "-P" if _knows_perl() else "-E"  # many names in one pattern take git's own kind a hundred times as long
    for i in range(0, len(names) if endings else 0, _AT_ONCE):
        any_of = "|".join(name.replace(".", "[.]") for name in names[i : i + _AT_ONCE])
        yield from lines_matching(folder, at, ["-i", kind, "-e", rf"""["'`]([[:alnum:]_.-]+[.])?({any_of})["'`]"""], *endings)


def _asked_in(ctx: Context, path: str, wanted: Mapping[str, list[Chain]]) -> Iterator[_Ask]:
    root = _tree(ctx, path)
    for node, text in _texts_of(root) if root is not None else ():
        above, _, said = text.rpartition(".")
        chains = wanted.get(said.lower())
        if not chains or node.parent.type not in _ARGUMENTS | _INDEXES:
            continue
        beside = [part for part in node.parent.named_children if part.type != "comment"] if node.parent.type in _ARGUMENTS else [node]
        around = {*above.lower().split("."), *(part.lower() for part in _asked_of(node.parent))}
        around |= {_bare(part) for part in beside if part != node and "string" in part.type}
        found = [(name, chain[-1]) for chain in chains for name in chain[:-1] if name.lower() in around]
        if not found:
            continue
        section, name = next((one for one in found if one[1] == said), found[0])
        more = [part for part in beside if part.start_byte > node.start_byte and _bare(part) != section.lower()]
        if (fails := _how_it_fails(node, said, more)) is not None:
            yield _Ask(path, node.start_point[0] + 1, section, said, name, fails)


def _asked_of(holder: Any) -> Iterator[str]:
    """The texts by which the thing was got that is asked now: ``config["worker"]["pool_size"]``, ``config.section("worker").get("pool_size")``."""
    at = holder.parent if holder.type in _ARGUMENTS else holder
    while (at := _inner(at)) is not None:
        parts = [part for child in at.named_children for part in (child.named_children if child.type in _ARGUMENTS else (child,))]
        yield from (_bare(part) for part in parts if "string" in part.type)


def _inner(at: Any) -> Any:
    if (inner := next((inner for name in _INNER if (inner := at.child_by_field_name(name)) is not None), None)) is not None:
        return inner
    # the first part has no name in Rust's ``config["worker"]``, nor in what only stands around a thing, ``config["worker"]!``, ``table("worker")?``
    return at.named_children[0] if at.type in _INDEXES | _WRAPPED | {"try_expression"} else None


# -- how a line asks ---------------------------------------------------------------------------------------------------------

#: ``has_option`` of Python's configparser, ``IsSet`` of Go's viper, ``has`` of a map: such a question fails nowhere.
_WHETHER = re.compile(r"has|exist|contain|include|is_?set", re.I)
_WRITES = re.compile(r"[sS]et(?:$|_|[A-Z]|default)|[bB]ind")  # ``conf.set``, ``viper.SetDefault``, ``viper.BindEnv``; not ``settings``
#: A value for all who ask, from the code itself: https://pkg.go.dev/github.com/spf13/viper, https://docs.rs/config, a flag of the command with its own.
_FOR_ALL = re.compile(r"set_?default|bind_?p?flag", re.I)
_GIVEN = re.compile(r"default|fallback", re.I)  # the name of an argument that gives a value; ``raw=True`` and ``{infer: true}`` give none
#: What is called on the answer and has another one: ``unwrap_or``, ``map_or``, ``or_else`` of Rust's Option and Result, ``MustInt(4)`` of Go's ini.
_INSTEAD = re.compile(r"(?:^|_)or(?:_|$)|^Must")
_FAILS = frozenset({"unwrap", "expect"})
_CALLED = ("field", "property", "attribute")  # the fields that hold the name behind the dot
_ASSIGNS = frozenset({"assignment", "assignment_expression", "assignment_statement"})


def _how_it_fails(node: Any, said: str, more: list[Any]) -> int | None:
    """What becomes of the line where the setting has no value, as :class:`_Ask` says; None for a line that writes it."""
    asks, called = node.parent, ""
    if asks.type in _ARGUMENTS:
        asks = asks.parent
        called = re.split(r"\W", _text(asks.child_by_field_name("function")).partition("<")[0].rstrip(":"))[-1]
    if _WRITES.match(called):
        return 3 if more and _FOR_ALL.match(called) else None
    if not called and _is_written(asks):
        return None
    if any(map(_is_a_value, more)) or _has_another_answer(asks):
        return 2
    return 1 if _WHETHER.search(called) or _is_asked_first(asks, said) else 0


def _is_written(at: Any) -> bool:
    """``conf["worker"]["pool_size"] = 4``; one that adds to it, ``+=``, reads it first."""
    while at.parent is not None and at.parent.type in ("expression_list", "pattern_list", "parenthesized_expression"):
        at = at.parent
    to = at.parent
    return (
        to is not None
        and to.type in _ASSIGNS
        and to.child_by_field_name("left") == at
        and _text(to.child_by_field_name("operator")) in ("", "=")
    )


def _is_a_value(part: Any) -> bool:
    """Whether an argument behind the name is what the call gives where the setting is not there."""
    if part.type == "keyword_argument":
        return _GIVEN.search(_text(part.child_by_field_name("name"))) is not None
    if part.type == "object" and part.named_children:  # the options of a call in TypeScript
        return any(_GIVEN.search(_text(each.child_by_field_name("key"))) for each in part.named_children)
    return not (part.type == "unary_expression" and _text(part).startswith("&"))  # in Go the place that is written to


def _has_another_answer(at: Any) -> bool:
    """``conf["worker"]["pool_size"] or 4``, ``conf.get("worker.pool_size") ?? 4``, ``conf.get("worker.pool_size").unwrap_or(4)``."""
    is_itself = True
    while (above := at.parent) is not None:
        if above.type in _WRAPPED:
            at = above
        elif is_itself and _text(above.child_by_field_name("operator")) in ("or", "||", "??"):
            return above.child_by_field_name("left") == at
        elif (
            name := next((each for one in _CALLED if (each := above.child_by_field_name(one)) is not None), None)
        ) is not None and name != at:
            if _INSTEAD.search(_text(name)):
                return True
            if _text(name) in _FAILS or above.parent is None or above.parent.child_by_field_name("function") != above:
                return False
            at, is_itself = above.parent, False
        else:
            return False
    return False


def _is_asked_first(node: Any, said: str) -> bool:
    """Whether it stands behind an ``if`` that asks for the same name, or in one that takes what is there, ``if let Ok(size) = ..``. A ``try``
    is no such question: its handler ends the program with another error, or goes on without what the user has set, and nobody hears of it."""
    while (above := node.parent) is not None and not _FUNCTION.search(node.type):
        asks = above.child_by_field_name("condition")
        if above.type == "conditional_expression" and asks is None:  # Python's ``a if b else c`` has no names for its parts
            asks = above.named_children[1]
        if asks is not None and asks != node and re.search(rf"""["'`.]{re.escape(said)}["'`]""", _text(asks), re.I):
            return True
        if above.type == "let_condition" or (above.type == "match_expression" and above.child_by_field_name("value") == node):
            return True
        node = above
    return False


# -- whether one reader has both files ---------------------------------------------------------------------------------------


def _given_by_another(ctx: Context, move: _Move, wanted: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Those of the settings, by section and name, that a third file gives as it did before. It has to give most of them: then it is the file from which
    the code has them, and the two of the change only say some of them again, as for the tests. One or two can stand in any file."""
    folder, at = ctx.hix.snap.where_git_looks
    names = sorted({name for _, name in wanted if _NAME.fullmatch(name)})
    if not names:
        return set()
    any_of = "|".join(name.replace(".", "[.]") for name in names)
    pattern = rf"""(^|[^[:alnum:]_-])({any_of})["']?[[:space:]]*[:=]"""
    found = defaultdict[str, int](int)
    for path, _, _ in lines_matching(folder, at, ["-E", "-e", pattern], *(f"*{ending}" for ending in _IN_BLOCKS + _IN_SECTIONS)):
        found[path] += 1
    for path, many in sorted(found.items(), key=lambda one: -one[1]):
        if many * 2 <= len(wanted):
            break
        if path in (move.was, *move.now) or NO_SETTINGS.search(path) or is_test_path(path) or not ctx.base.lines(path):
            continue
        gives = {(part, chain[-1]) for chain in _settings(ctx.head.lines(path), path) or () for part in chain[:-1]} & wanted
        if len(gives) * 2 > len(wanted):
            return gives
    return set()


def _read_together(ctx: Context, one_file: str, second: str) -> bool:
    """Whether one function names both files, or reads the folder that holds both. Only what the code shows: else the question is asked."""
    was, now = PurePosixPath(one_file), PurePosixPath(second)
    folder, at = ctx.hix.snap.where_git_looks
    if was.name != now.name:
        named = defaultdict[str, dict[str, list[int]]](lambda: defaultdict(list))
        for path, line, text in lines_with(folder, at, [was.name, now.name]):
            for name in (was.name, now.name):
                if name in text:
                    named[path][name].append(line)
        for path, lines in named.items():
            if len(lines) == 2 and has_parser(path) and not is_test_path(path):
                root = _tree(ctx, path)
                one, other = ({_function_at(root, line) or (line, line) for line in lines[name]} for name in (was.name, now.name))
                if one & other:  # at the top of a file one line that names both
                    return True
    if was.parent != now.parent:
        return False
    named = rf"|\b{re.escape(now.parent.name)}\b" if now.parent.name else ""
    whole = re.compile(rf"""["'`][^"'`]*(?:\*{re.escape(now.suffix)}{named})[^"'`]*["'`]""")
    for path, line, text in lines_matching(folder, at, ["-E", "-e", _LISTS]):
        if has_parser(path) and not is_test_path(path):
            first, last = _function_at(_tree(ctx, path), line) or (line, line)
            if whole.search("\n".join(ctx.head.lines(path)[first - 1 : last]) or text):
                return True
    return False


def _function_at(root: Any, line: int) -> tuple[int, int] | None:
    """The first and the last line of the innermost function around a line."""
    found, node = None, root
    while node is not None:
        node = next((child for child in node.children if child.start_point[0] < line <= child.end_point[0] + 1), None)
        if node is not None and node.is_named and _FUNCTION.search(node.type) and node.child_count:
            found = (node.start_point[0] + 1, node.end_point[0] + 1)
    return found


def _bare(node: Any) -> str:
    return _text(node).strip("\"'`").lower()


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""
