"""The language plug-in contract.

A language plug-in turns the files of one language in one repository into graph nodes and edges. The build
(``pipeline/build.py``) runs the plug-ins phase by phase over every repository: all ``parse`` calls first, then
all ``resolve_imports``, then all ``trace_calls``, so a phase can rely on every symbol of every language being in
the shared symbol table. Language-independent stages (heritage, types, communities, dead code, ...) run after.

Out-of-tree plug-ins register an object (or a zero-argument class) under the ``code_intel.languages`` entry-point
group; see ``pipeline/languages/__init__.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from code_intel.constants import NodeKind

if TYPE_CHECKING:
    from tree_sitter import Node as SyntaxNode
    from tree_sitter import Tree

    from code_intel.graph import KnowledgeGraph
    from pipeline.checker import Answers
    from pipeline.fingerprint import ChangedFileSet
    from pipeline.scan import ScanContext
    from pipeline.symbol_table import SymbolTable

Maturity = Literal["L0", "L1", "L2", "L3", "L4"]
"""L0 files only · L1 symbols · L2 + imports · L3 + calls · L4 + types/heritage/dead code tuned."""

PHASES: tuple[str, ...] = ("parse", "resolve_imports", "trace_calls")

#: The languages of which an update does the changed files again and those that depend on them. It runs the phases of any
#: other as a build does, over all of that language's files.
UPDATED_BY_FILE = frozenset({"python", "typescript"})


@dataclass
class RepoCtx:
    """One repository of the build, as a plug-in sees it."""

    name: str
    root: Path  # absolute repository root
    mount: str = ""  # graph path prefix of this repository ("" or "frontend/")
    side: str = "be"  # scan side for include/exclude filters ("be" for the root repo, "fe" for the frontend)
    scan: ScanContext | None = None
    answers: Answers | None = None  # what the language's checker says of the names, while its calls are traced
    said: Mapping[str, Answers] = field(default_factory=dict)  # by language, what a checker was asked before in this run: of all files
    # In an update, for a language of which all phases run again: its source files that changed, with those of the languages it
    # shares code with, and their part of the stored graph (one link per pair of symbols) with what they ``kept``. A phase may
    # put nodes and links in again from there. None in a build, and when a file changed that says how all others are read, unless the
    # language asks such files again by itself (``asks_settings_again``).
    changed: ChangedFileSet | None = None
    before: KnowledgeGraph | None = None
    workspace_root: Path | None = None  # root repository, which repo-level stages read (git history, AGENTS.md)
    log: Callable[[str], None] = field(default=lambda _msg: None)
    with_file_uses: bool = True  # Compute the TypeScript file's public surface and reads of names alongside its definitions.

    def walk_kwargs(self) -> dict:
        """``files=`` and ``path_filter=`` for this repository's walker, from the build's scan: ``files`` is the scan's
        one cached git file list of ``root`` (None when git failed: the walker then lists the files itself), and
        ``path_filter`` the scan's include/exclude filter for ``side`` (None when it has no patterns). ``{}`` when
        there is no scan."""
        return self.scan.walk_kwargs(self.side, self.root) if self.scan is not None else {}


@runtime_checkable
class LanguagePlugin(Protocol):
    """What the build needs from a language plug-in: its identity, whether it can run here, the paths it owns, how far
    its analysis goes (``maturity``), its own File/Folder skeleton if any (``walk``), and the build phases
    (``PHASES``). :class:`BaseLanguagePlugin` provides a default for each; a plug-in must still set ``id``."""

    id: str
    display_name: str
    extensions: frozenset[str]
    # What runs a file of this language without an ending, as its first line names it, without a version; and the ending that says the same.
    programs: Mapping[str, str]
    maturity: Maturity
    shares_code_with: frozenset[str]  # the ids of the languages that its code can use without a binding, and that can use it
    # A question waits for the edits of this language before it is answered. Yes only where the whole update after an edit was measured, and
    # takes no longer than in the languages that say yes on a project of the same size.
    quick_update: bool
    # A file beside its sources that its phases look for (``go.mod``) may change, and what the last build kept still serves: in each run
    # they ask all such files again, and take over only what depends on answers that are the same.
    asks_settings_again: bool
    heritage_phase: str  # the phase that adds its EXTENDS and IMPLEMENTS

    def available(self) -> bool:
        """True when the grammar and anything else the plug-in needs can be imported."""

    def owns(self, rel_path: str) -> bool:
        """True for a repository-relative path this plug-in indexes."""

    def walk(self, ctx: RepoCtx) -> KnowledgeGraph | None:
        """File/Folder skeleton for a repository whose skeleton the plug-ins provide (the legacy frontend mount).

        Return None when the plug-in has no skeleton of its own (the root repository is walked in full).
        """

    def parse(self, graph: KnowledgeGraph, symtab: SymbolTable, ctx: RepoCtx) -> KnowledgeGraph:
        """Add symbols (and their DEFINES/CONTAINS-level edges) for this language's files; register them in symtab."""

    def resolve_imports(self, graph: KnowledgeGraph, symtab: SymbolTable, ctx: RepoCtx) -> KnowledgeGraph:
        """Add IMPORTS (and import-implied) edges."""

    def ask_checker(self, graph: KnowledgeGraph, ctx: RepoCtx, files: Collection[str] | None = None) -> Answers | None:
        """What the language's own type checker says of the names in ``files`` (None: in all); None when there is none."""

    def trace_calls(self, graph: KnowledgeGraph, symtab: SymbolTable, ctx: RepoCtx) -> KnowledgeGraph:
        """Add CALLS edges, each with a resolution_tier; ``ctx.answers`` decide where they say something."""


def uses_are_resolved(graph: KnowledgeGraph, paths: Iterable[str]) -> None:
    """Say of files that their plug-in looked up what each use of a name in them means: dead code then gives a verdict on
    their symbols without the names that are read (decision 0060)."""
    for path in set(paths):
        node = graph.get_node(f"{path}:{path.rsplit('/', 1)[-1]}:{NodeKind.FILE}")
        if node is not None:
            node.metadata = {**(node.metadata or {}), "dead_code_uses": "resolved"}


class BaseLanguagePlugin:
    """Defaults: extension ownership, no own skeleton, every phase a no-op."""

    id = ""
    display_name = ""
    extensions: frozenset[str] = frozenset()
    programs: Mapping[str, str] = MappingProxyType({})
    maturity: Maturity = "L0"
    shares_code_with: frozenset[str] = frozenset()
    quick_update = False
    asks_settings_again = False
    heritage_phase: str = "parse"
    grammar_module: str | None = None
    import_statements: frozenset[str] = frozenset()  # what the grammar calls the statements that bring names into a file

    def grammar_function(self, ending: str) -> str:
        """The function of ``grammar_module`` that gives the grammar for files with this *ending*."""
        return "language"

    def reads_a_key(self, name: SyntaxNode) -> bool:
        """Whether the word at this place of a syntax tree can be a function in an object literal that is read off that object."""
        return True

    def says_a_key(self, name: SyntaxNode, readers: Collection[str]) -> bool:
        """Whether the word at this place of a syntax tree is a text that is handed to one of the functions *readers*."""
        return False

    def read_by_a_key(self, root: SyntaxNode, line: int, name: str) -> frozenset[str]:
        """The functions that read an object literal with the key *name* on this *line* by a key that is handed to them."""
        return frozenset()

    def runs_through_its_class(self, method: str) -> bool:
        """Whether the language itself calls a *method* of this name, so that code which uses it names the class."""
        return False

    def available(self) -> bool:
        """True when there is no ``grammar_module``, or ``importlib.util.find_spec`` finds it."""
        if not self.grammar_module:
            return True
        import importlib.util

        return importlib.util.find_spec(self.grammar_module) is not None

    def owns(self, rel_path: str) -> bool:
        """True when the path's extension is one of ``extensions``."""
        return Path(rel_path).suffix in self.extensions

    def tree(self, path: str, source: bytes) -> tuple[Tree, bytes] | None:
        """The syntax tree of one file, as a build reads it, and the text that it is of: of a page with a script that is the code in it, line for
        line. None for a plug-in that has no grammar of its own."""
        grammar = getattr(self, "_grammar", None)
        return (grammar.parse(source), source) if grammar is not None else None

    def walk(self, ctx: RepoCtx):
        """None: no skeleton of its own. In the root repository the full walk already lists this plug-in's files (its
        extensions are among those walked); in a plan whose skeleton the plug-ins provide (a separate frontend), this
        plug-in adds none."""
        return None

    def parse(self, graph, symtab, ctx):
        """No symbols: ``graph`` unchanged."""
        return graph

    def resolve_imports(self, graph, symtab, ctx):
        """No import edges: ``graph`` unchanged."""
        return graph

    def ask_checker(self, graph, ctx, files=None):
        """No checker: None."""
        return None

    def trace_calls(self, graph, symtab, ctx):
        """No call edges: ``graph`` unchanged."""
        return graph

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.id}>"
