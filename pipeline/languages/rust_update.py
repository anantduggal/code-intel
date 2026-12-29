"""What an update of Rust code leaves as it was.

What a file declares is kept as a record (rust_records.py), so a file that did not change is not parsed again, whatever other files say.

Of a file whose calls are followed it is noted what was looked up for it: a name in a module, the members and impls of a type, the traits that stand in a
module, also in vain (pipeline/what_was_read.py). The names of a path are noted by who asks, the links from one declaration to another by the declaration
itself (`rust._noted`). In an update the old and the new records of the changed files say which declarations differ. A file is followed again if one of
these is what it looked up; the links of all others, and their calls without a link, come from the stored graph. A name that a `use` gives is another one
where the name behind it is (`_along_uses`), and a type goes by each of its names (`_names`).

Some changes can mean anything: a macro, an impl for a type parameter, what a glob brings, a library that comes or goes, a file that stands under another
`cfg` or in another place. Then all files are followed.

The names in the rules of a macro are looked up where it is used, and the links stand at the macro. So where a file uses macros at other places than before,
the files with such macros and those that use them are read as well.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import replace
from functools import cache
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.constants import GIVES_OUT, EdgeType, NodeKind
from pipeline import repo_files
from pipeline.languages.rust_cargo import LENT_LOCKS
from pipeline.languages.rust_unplaced import UnplacedCall
from pipeline.source import read_source
from pipeline.what_was_read import Entry

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

    from tree_sitter import Node as SyntaxNode

    from code_intel.graph import KnowledgeGraph
    from pipeline.languages.base import RepoCtx
    from pipeline.languages.rust import Item, RustFile, Use, _RepoState
    from pipeline.languages.rust_records import Declared, Head

#: To be raised when what is kept means something else, or when the tracer gives other links for the same code: then all files are read once.
VERSION = 9
#: The links that reading a function gives (rust_calls.py). No other stage writes one of these from a Rust file.
_FROM_BODIES = frozenset({EdgeType.CALLS, EdgeType.READS, EdgeType.WRITES, EdgeType.USES_TYPE, EdgeType.REFERENCES})
#: And those of a macro to what its rules name.
_FROM_RULES = frozenset({EdgeType.USES_TYPE, EdgeType.READS, EdgeType.REFERENCES})
_NOTES = ("dead_code_refs", "used_by_tests", "made_on")  # what it writes on the nodes of the file that it reads, in this order
_TYPE_PATH = r"(?:[A-Za-z_]\w*\s*::\s*)*[A-Za-z_]\w*"
_NAME = re.compile(r"[^\W\d]\w*")
_ATTR_START = re.compile(rb"#!?\s*\[")
# `name = path`, `name = "path"`: the value of an attribute argument that may name a function
_ATTR_PATH = re.compile(rb'=\s*"?(' + _TYPE_PATH.encode() + rb')"?')


def file_id(path: str) -> str:
    return f"{path}:{PurePosixPath(path).name}:{NodeKind.FILE}"


def rules_in(source: bytes, root: SyntaxNode) -> str:
    """A digest of the macros that a file writes outside of functions, "" for none."""
    written, todo = [], [root]
    while todo and b"macro_rules" in source:
        node = todo.pop()
        if node.type == "macro_definition":
            written.append(source[node.start_byte : node.end_byte])
        elif node.type in ("source_file", "declaration_list", "mod_item"):
            todo += node.named_children
    return hashlib.blake2b(b"\0".join(written), digest_size=12).hexdigest() if written else ""


def named_paths(src: bytes) -> Iterator[tuple[tuple[str | None, str], int]]:
    """((qualifier or None, name), line) for each `name = path` / `name = "path"` argument of each attribute."""
    for m in _ATTR_START.finditer(src):
        body = src[m.end() : _attribute_end(src, m.end() - 1)]
        if b"=" not in body:
            continue
        line = src.count(b"\n", 0, m.start()) + 1
        for pm in _ATTR_PATH.finditer(body):
            segs = [x.strip() for x in pm.group(1).decode(errors="replace").split("::")]
            if segs[-1] not in ("true", "false"):
                yield (segs[-2] if len(segs) > 1 else None, segs[-1]), line


def _attribute_end(src: bytes, open_bracket: int) -> int:
    """The offset of the `]` that closes the attribute's `[` (string contents are not scanned for brackets)."""
    depth, j = 0, open_bracket
    while j < len(src):
        c = src[j : j + 1]
        if c == b'"':
            k = src.find(b'"', j + 1)
            j = k if k > 0 else len(src)
        else:
            depth += {b"[": 1, b"]": -1}.get(c, 0)
            if depth == 0 and c == b"]":
                return j
        j += 1
    return j


#: Entries that are no name in a module and no type: the traits and the `use`s that stand in a module; who declares a method of a name.
TRAITS, METHODS, CHOICE = "<traits>", "<methods>", "<choice>"
#: A macro of the project by its id, and what its names are looked up in where it is used: a module, a function with names of its own, or another macro.
Uses = tuple[str, str]


#: The words that the tracer looks at are the names in the project: of a function, a type, a constant, a field, or of a `use`.
Word = tuple[str, str]


def words_of(items: Iterable[Item], uses: Iterable[Use]) -> Counter[Word]:
    kinds = {"fn": "function", "method": "function", "const": "constant", "static": "constant", "assoc_const": "constant", "macro": "macro"}
    found = Counter[Word]()
    for item in items:
        found[kinds.get(item.kind, "type"), item.name] += 1
        found.update(("type", variant) for variant in item.variants)
        found.update(("field", name) for fields in (item.fields, *item.variants.values()) for name in fields)
    for use in uses:
        found["use", use.name] += 1
        found.update(("renamed", use.name) for _ in range(use.path[-1:] != (use.name,)))
    return found


def _libraries(st: _RepoState) -> list[list[str]]:
    return [[crate.root, crate.name, crate.package, crate.manifest_dir] for crate in st.crates if crate.kind == "lib"]


class Kept:
    """What the last build kept for this one, and what this one keeps for the next."""

    def __init__(self, ctx: RepoCtx, build_scripts: list[str]) -> None:
        from pipeline.languages.rust_records import Records, heads_of  # a cycle: it holds the classes of the plug-in

        self._before, self._root = ctx.before, ctx.root
        was = ctx.before.kept.get("rust") if ctx.before is not None and ctx.changed is not None and not ctx.mount else None
        self._was: dict = was if isinstance(was, dict) and was.get("version") == VERSION else {}
        self._changed = {*ctx.changed.added, *ctx.changed.modified, *ctx.changed.removed} if ctx.changed is not None else set()
        # Cargo scripts can set cfgs and generate code. Check the previous roots too, in case a script went away.
        self._build_scripts = build_scripts
        if self._was and (self._was["build_scripts"] != build_scripts or not self._changed.isdisjoint(build_scripts)):
            self._was = {}
        self._heads_before = heads_of(self._was["heads"]) if self._was else {}
        self.heads: dict[str, Head] = {}
        #: of the files that did not change, as long as the macros of the project are what they were
        self.kept_heads = {path: head for path, head in self._heads_before.items() if path not in self._changed}
        self.records = Records(self._was.get("records", {}), ctx.before)
        self._anew: set[str] = set()  # the macros whose rules name something that is another one, or that are used elsewhere
        self._words: set[str] = set()  # that are newly a name in the project, or no longer
        self._fn_macros = ""  # of which macros the ones that write a function are
        self.attribute_macros: set[str] = set()
        self.changed: set[str] = set()
        self.says_the_same = False  # each file declares what it did
        self.as_before: frozenset[str] = frozenset()  # the files whose calls nobody follows again
        self._users: dict[str, set[str]] = {}

    def has_other_macros(self, heads: Mapping[str, Head]) -> bool:
        """Whether one of the project's macros is another one than before: what stands in a call of it is read by its rules."""
        now, was = ({path: head.rules for path, head in each.items() if head.rules} for each in (heads, self._heads_before))
        return now != was

    def forget(self) -> None:
        """Nothing of the last build holds: all files are read."""
        self.kept_heads = {}

    def settle(self, heads: dict[str, Head], st: _RepoState) -> None:
        """All files are read, or their records are put in."""
        self.heads = heads
        self.changed = self._changed & heads.keys()
        stand_as_before = self._heads_before.keys() == heads.keys() and not self.records.stand_elsewhere(heads.keys() - self.changed)
        self.says_the_same = stand_as_before and all(map(self.records.says_the_same, self.changed))
        if self.says_the_same:
            self.as_before = frozenset(heads.keys() - self.changed)
            self._anew = set(self._was.get("macros", ())) - self._was.get("reads", {}).keys()
        elif self._was and (dirty := self._dirty(st)) is not None:
            are = {at for at, entry in enumerate(self._was["entries"]) if tuple(entry) in dirty}
            asked = self._was["reads"]
            self.as_before = frozenset(path for path in heads.keys() - self.changed if path in asked and are.isdisjoint(asked[path]))
            having = {macro: macro.partition(":")[0] for macro in self._was["macros"]}
            with_a_word = self._with_a_word(st, self.as_before | ({*having.values()} & heads.keys()))
            self.as_before -= with_a_word
            self._anew = {
                macro for macro, path in having.items() if macro not in asked or path in with_a_word or not are.isdisjoint(asked[macro])
            }
        self.attribute_macros = self._attribute_names(st)
        if self.as_before and (new_names := self.attribute_macros - set(self._was["attribute_macros"])):
            # An attribute excluded by the old name check has no resolver read to invalidate.
            self.as_before -= {
                path
                for path, attributes in st.macro_attributes.items()
                if path in self.as_before and any(attribute.path.rsplit("::", 1)[-1] in new_names for attribute in attributes)
            }
        if self.as_before:
            choices = {at: name for at, (kind, name) in enumerate(self._was["entries"]) if kind == CHOICE}
            if choices:
                for path, entries in self._was["reads"].items():
                    for at in choices.keys() & entries:
                        self._users.setdefault(choices[at], set()).add(path.partition(":")[0])

    @staticmethod
    def _attribute_names(st: _RepoState) -> set[str]:
        """Names by which a workspace attribute or derive can be used, including through re-exports."""
        names = {name[:-1] for module in st.modules.values() for name in module.items if name.endswith("#")}
        while more := {use.name for use in st.uses if use.path and use.path[-1] in names} - names if names else set():
            names |= more
        return names

    def include_callers(self, reads: Mapping[str, set[Entry]]) -> bool:
        """Keep the first caller of each shared conditional type the same as in a whole build.

        Before tracing, include the old callers of any changed or removed caller's types. A new
        caller may only be discovered while tracing. Include its peers and their peers as well.
        """
        if not self._users or not self.as_before:
            return False
        before = self.as_before
        for entries in reads.values():
            for kind, key in entries:
                if kind == CHOICE and key in self._users:
                    self.as_before -= self._users[key]
        while more := {path for users in self._users.values() if not users <= self.as_before for path in users & self.as_before}:
            self.as_before -= more
        return self.as_before != before

    def _dirty(self, st: _RepoState) -> set[Entry] | None:
        """The entries that say something else than before; None where a file can mean anything else now."""
        from pipeline.languages.rust import of_a_module, of_a_type  # a cycle: that module asks this one

        if (
            _libraries(st) != self._was["libraries"]
            or self.has_other_macros(self.heads)
            or self.records.stand_elsewhere(self.heads.keys() - self.changed)
        ):
            return None
        dirty, types, came, went = set[Entry](), set[str](), Counter[Word](), Counter[Word]()
        names = self._names(st)
        for path in self._changed & (self.heads.keys() | self._heads_before.keys()):
            differs = self.records.differs(path)
            if differs is None or any(use.glob for use in differs.uses) or not all(names[0] for names in differs.impls):
                return None  # what a glob brings nobody can name, nor the type of `impl Pay for [u8]`
            came += differs.came
            went += differs.went
            dirty |= {*differs.names}
            types |= {name for names in differs.impls for name in names}
            for item in differs.items:
                module = of_a_module(item.module)
                dirty |= {(module, item.name), (METHODS, item.name), *((module, variant) for variant in item.variants)}
                types |= {item.name, item.owner or "", item.trait or "", *_NAME.findall(item.alias_of or "")}
                if item.kind == "trait":
                    dirty.add((module, TRAITS))
                    types |= self._having(st, item.name, names)
            for use in differs.uses:
                module = of_a_module(use.module)
                dirty |= {(module, use.name), (module, TRAITS)}
        found = self._along_uses(st, dirty)
        if found is None:
            return None
        types |= self._of_impls_by(st, found)
        found |= {of_a_type(each) for name in types for each in names(name)}
        there = words_of(st.items.values(), st.uses)
        self._words = {
            word
            for kind, word in came.keys() | went.keys()
            if bool(there[kind, word]) != (there[kind, word] - came[kind, word] + went[kind, word] > 0)
        }
        return self._along_uses(st, found)

    @staticmethod
    def _names(st: _RepoState) -> Callable[[str], frozenset[str]]:
        """Gives for the name of a type or trait that one, and the names of what it stands for: `Cart` too for `Basket` with `type Basket = Cart;` or
        `use shop::Cart as Basket;`."""
        stand_for: dict[str, set[str]] = defaultdict(set)
        for item in st.items.values():
            stand_for[item.name].update(_NAME.findall(item.alias_of or ""))
        for use in st.uses:
            stand_for[use.name].update(use.path[-1:])

        @cache
        def names(name: str) -> frozenset[str]:
            found, todo = {name}, [name]
            while todo:
                more = stand_for.get(todo.pop(), set[str]()) - found
                found |= more
                todo += more
            return frozenset(found)

        return names

    @staticmethod
    def _having(st: _RepoState, trait: str, names: Callable[[str], frozenset[str]]) -> set[str]:
        """The last names of the types that an impl gives a trait of this name, of those that take it as a supertrait too."""
        given = [(names(to[-1]), of[-1]) for _block, of, to, _how in st.impls if of and to]
        given += [(names(name), item.name) for item in st.items.values() for bound in item.supertraits for name in _NAME.findall(bound)]
        found, todo = set[str](), [trait]
        while todo:
            name = todo.pop()
            more = {has for traits, has in given if name in traits} - found
            found |= more
            todo += more
        return found

    @staticmethod
    def _of_impls_by(st: _RepoState, dirty: set[Entry]) -> set[str]:
        """The names of the types and traits of each impl whose head comes to one of them by a name that is another one, `use shop::Cart;`: it can be for
        another type than before, with the same text."""
        assert st.resolver is not None
        found = set[str]()
        for block, of, to, _how in st.impls:
            for path in (of, to):
                with st.reads.apart() as asked:
                    st.resolver.type_path(block.module, path or ())
                if not asked.isdisjoint(dirty):
                    found |= {*(of or ())[-1:], *(to or ())[-1:]}
        return found

    @staticmethod
    def _along_uses(st: _RepoState, dirty: set[Entry]) -> set[Entry] | None:
        """These, and each name that a `use` gives to what one of them says: `pub use x::Cart;`, and by `pub use x::*;` every name of x. None where one of
        them says where a glob leads."""
        from pipeline.languages.rust import of_a_module  # a cycle: that module asks this one

        assert st.resolver is not None
        named: dict[Entry, set[Entry]] = defaultdict(set)
        globs: dict[str, set[str]] = defaultdict(set)  # a module -> the modules with a glob of it, or of an enum in it
        leads_a_glob = set[Entry]()
        for use in st.uses:
            into, on = of_a_module(use.module), st.resolver.stands_on(use)
            if use.glob:
                leads_a_glob |= on
                for target in st.resolver.targets_of(use):
                    if target[0] != "external":
                        globs[of_a_module(target[1] if target[0] == "module" else target[1].module)].add(into)
            else:
                for entry in on:
                    named[entry].add((into, use.name))
        found, todo = set(dirty), list(dirty)
        while todo:
            entry = todo.pop()
            more = (named.get(entry, set[Entry]()) | {(into, entry[1]) for into in globs.get(entry[0], ())}) - found
            found |= more
            todo += more
        return found if found.isdisjoint(leads_a_glob) else None

    def _with_a_word(self, st: _RepoState, paths: Iterable[str]) -> set[str]:
        """Those of these files with one of the words that the project has newly as a name, or no longer: the tracer looks at a word only if it is a name."""
        words = {word for word in self._words if re.fullmatch(r"\w+", word)}
        is_there = re.compile(rb"\b(?:%s)\b" % b"|".join(sorted(word.encode() for word in words))).search if words else None
        return {path for path in paths if is_there is not None and is_there(read_source(st.files[path].abs_path))}

    def fn_macros(self, macros: str) -> dict | None:
        """What `RustPlugin._collect_fn_macros` finds in these ``macros``, if it is kept."""
        key, found = self._was.get("fn_macros", ("", None))
        self._fn_macros = macros
        return {name: [tuple(each) for each in of] for name, of in found.items()} if key == macros and found is not None else None

    def declared(self, rf: RustFile, st: _RepoState, macros: str) -> Declared | None:
        """What a file declares, from its record; None for one that has to be read."""
        return self.records.read(rf, st, macros) if rf.path in self.kept_heads else None

    def also_read(self, graph: KnowledgeGraph, uses: Mapping[str, set[Uses]]) -> frozenset[str]:
        """The files that have to be read as well, now that those are that changed or asked for what did. A macro whose rules name something is looked at anew
        where one of these names is another one, where it moved or can have other rules, or where one of the files uses it at another place than before: with
        it the file that has it and all that use it. ``uses``: by file, of those that were read."""
        was = self._was.get("uses", {})
        places = [(path, macro, place) for path, used in {**was, **uses}.items() for macro, place in used]
        through = [
            (macro, place) for _path, macro, place in places if place.endswith("!:Function")
        ]  # used in the rules of another macro: where that one is counts
        self._anew |= {macro for path, used in uses.items() for macro, _place in {*map(tuple, was.get(path, ()))} ^ used}
        self._anew |= {
            macro for macro in self._was.get("macros", ()) if macro.partition(":")[0] in self.changed and self._is_another(graph, macro)
        }
        while more := {macro for macro, over in through if over in self._anew} - self._anew:
            self._anew |= more
        self._anew &= {*self._was.get("macros", ())}
        users = set(self._anew)
        while more := {over for macro, over in through if macro in users} - users:
            users |= more
        together = {path for path, macro, _place in places if macro in users} | {macro.partition(":")[0] for macro in users}
        found = self.as_before & together
        self.as_before -= found
        return found

    def _is_another(self, graph: KnowledgeGraph, macro: str) -> bool:
        """Whether a macro of a file that changed stands on another line, or in a function: whose rules are no part of what the file declares (`rules_in`)."""
        assert self._before is not None
        now, was = graph.get_node(macro), self._before.get_node(macro)
        return now is None or was is None or now.start_line != was.start_line or "." in macro.split(":")[1]

    def is_anew(self, macro: str) -> bool:
        """Whether what the rules of a macro name is looked up in this update: its links are not taken from the stored graph."""
        return not self.as_before or macro in self._anew or macro not in self._was["macros"]

    def take_over_imports(self, graph: KnowledgeGraph) -> None:
        """Where every file declares what it did: where the imports of those that did not change lead, and what each file gives out."""
        assert self._before is not None
        for edge in self._before.iter_edges():
            if edge.type == EdgeType.IMPORTS and edge.source_id.partition(":")[0] in self.as_before:
                if graph.get_node(edge.target_id) is None and (outside := self._before.get_node(edge.target_id)) is not None:
                    graph.add_node(replace(outside))
                graph.add_edge(edge)
        for path in self.heads:
            now, was = graph.get_node(file_id(path)), self._before.get_node(file_id(path))
            if now is not None and was is not None and GIVES_OUT in (was.metadata or {}):
                now.metadata = {**(now.metadata or {}), GIVES_OUT: (was.metadata or {})[GIVES_OUT]}

    def take_over(self, graph: KnowledgeGraph) -> None:
        """The links and the notes of the files that nobody reads again."""
        if self._before is None or not self.as_before:
            return
        rules = {macro for macro in self._was["macros"] if not self.is_anew(macro)}
        for edge in self._before.iter_edges():
            is_a_rule_s = edge.source_id in rules and edge.type in _FROM_RULES
            if edge.type in _FROM_BODIES and (is_a_rule_s or edge.source_id.partition(":")[0] in self.as_before):
                graph.add_edge(edge)
        for node in self._before.iter_nodes():
            kept = node.metadata or {}
            notes = {key: kept[key] for key in _NOTES if key in kept} if node.file_path in self.as_before else {}
            now = graph.get_node(node.id) if notes else None
            if now is not None:
                now.metadata = {**(now.metadata or {}), **notes}

    def public_reach(self, graph: KnowledgeGraph, st: _RepoState, find: Callable[[], set[int]]) -> set[int]:
        """What `rust_roots._public_reach` finds, the ids of items: it stands on declarations alone, so it is as before where each file says the same."""
        kept = self._was.get("public") if self.says_the_same else None
        found = find() if kept is None else {id(st.items[node_id]) for node_id in kept}
        named = [node_id for node_id, item in st.items.items() if id(item) in found]
        graph.kept["rust"]["public"] = (
            named if len(named) == len(found) else None
        )  # an item that has no name of its own cannot be found again
        return found

    def unplaced(self) -> Iterator[tuple[str, UnplacedCall]]:
        """The calls without a link in these files, by the name called: dead code asks those of all files."""
        for path, calls in self._was.get("unplaced", {}).items():
            if path in self.as_before:
                yield from ((name, UnplacedCall(caller, path, *rest)) for name, caller, *rest in calls)

    def keep(
        self,
        graph: KnowledgeGraph,
        unplaced: Mapping[str, Iterable[UnplacedCall]],
        naming: Iterable[str],
        uses: Mapping[str, set[Uses]],
        fn_macros: dict,
        reads: Mapping[str, set[Entry]],
        st: _RepoState,
    ) -> None:
        """``naming``: the macros whose rules name a type or a constant; ``uses``: the places of macros by file; ``reads``: what was looked up for each file, and
        for each such macro. All of the files that were read."""
        from pipeline.languages.rust_records import packed  # a cycle: it holds the classes of the plug-in

        by_file: dict[str, list] = defaultdict(list)
        for name in sorted(unplaced):
            for call in sorted(unplaced[name], key=repr):
                by_file[call.path].append([name, call.caller, *call[2:]])
        before = self._was if self.as_before else {"macros": [], "uses": {}}
        macros = {*naming, *(macro for macro in before["macros"] if macro.partition(":")[0] in self.as_before)}
        places = {path: used for path, used in before["uses"].items() if path in self.as_before} | {
            path: sorted(map(list, used)) for path, used in uses.items()
        }
        kept = {*self.as_before, *(macro for macro in macros if not self.is_anew(macro))}
        asked = {of: {tuple(self._was["entries"][at]) for at in read} for of, read in self._was.get("reads", {}).items() if of in kept}
        asked |= {of: read for of, read in reads.items() if of in uses or (of in macros and of not in kept)}
        # Folder paths belong in the build manifest, never in the graph.
        notes = repo_files.noted()
        # What a lock of the user's folder was judged by counts for each file that is as before, though none asks for it again.
        lent = LENT_LOCKS.get() or () if self.as_before else ()
        notes.rust_kept = {*kept, *(path.relative_to(self._root).as_posix() for path in lent)}
        if st.cargo is not None:
            notes.rust_locks = st.cargo.take_queries(asked)
        if notes.folders:
            folders = {(repo_files.FOLDER_READ, path) for language, path in notes.folders if language == "rust"}
            for caller, seen in asked.items():
                if found := seen & folders:
                    notes.rust_folders[caller] = sorted(path for _, path in found)
                    seen -= found
        entries = sorted(set[Entry]().union(*asked.values()))
        number = {entry: at for at, entry in enumerate(entries)}
        graph.kept["rust"] = {
            "version": VERSION,
            "attribute_macros": sorted(self.attribute_macros),
            "build_scripts": self._build_scripts,
            "heads": packed({path: tuple(head) for path, head in self.heads.items()}),
            "records": self.records.now,
            "macros": sorted(macros),
            "fn_macros": [self._fn_macros, fn_macros],
            "uses": dict(sorted(places.items())),
            "libraries": _libraries(st),
            "entries": [[*entry] for entry in entries],
            "reads": {path: sorted(map(number.__getitem__, asked[path])) for path in sorted(asked)},
            "unplaced": dict(sorted(by_file.items())),
        }
