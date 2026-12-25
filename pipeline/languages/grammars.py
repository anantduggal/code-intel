"""The grammar that a language plug-in names, for whoever asks what one place in a file is, without a graph."""

from __future__ import annotations

from collections.abc import Collection
from functools import cache
from importlib import import_module
from pathlib import PurePosixPath

from tree_sitter import Language, Node, Parser, Tree

from pipeline.languages import BaseLanguagePlugin, load_plugins


@cache
def _grammar(ending: str) -> tuple[Language, BaseLanguagePlugin] | None:
    """The grammar of the files with this *ending*, and the plug-in that names it; None when no plug-in has one that is installed."""
    plugin = next((p for p in load_plugins() if ending in p.extensions), None)
    if not isinstance(plugin, BaseLanguagePlugin) or plugin.grammar_module is None or not plugin.available():
        return None
    return Language(getattr(import_module(plugin.grammar_module), plugin.grammar_function(ending))()), plugin


def syntax_tree(path: str, source: bytes, *, in_part: bool = False) -> Tree | None:
    """The text of the file *path* as the grammar of its language reads it; None when there is no grammar, or it cannot read all of it. *in_part*:
    who asks looks for errors itself (``has_error`` of the node that matters)."""
    grammar = _grammar(PurePosixPath(path).suffix)
    tree = Parser(grammar[0]).parse(source) if grammar is not None else None
    return tree if tree is not None and (in_part or not tree.root_node.has_error) else None


def import_statements(path: str) -> frozenset[str]:
    """What the grammar of the file *path* calls the statements that bring names into it."""
    grammar = _grammar(PurePosixPath(path).suffix)
    return grammar[1].import_statements if grammar is not None else frozenset()


def reads_a_key(path: str, name: Node) -> bool:
    """Whether the word at *name*, in the file *path*, can be a function in an object literal that is read off that object."""
    grammar = _grammar(PurePosixPath(path).suffix)
    return grammar is None or grammar[1].reads_a_key(name)


def says_a_key(path: str, name: Node, readers: Collection[str]) -> bool:
    """Whether the word at *name*, in the file *path*, is a text that is handed to one of the functions *readers*."""
    grammar = _grammar(PurePosixPath(path).suffix)
    return grammar is not None and grammar[1].says_a_key(name, readers)


def read_by_a_key(path: str, root: Node, line: int, name: str) -> frozenset[str]:
    """The functions that read the object literal with the key *name* on this *line* by a key that is handed to them."""
    grammar = _grammar(PurePosixPath(path).suffix)
    return grammar[1].read_by_a_key(root, line, name) if grammar is not None else frozenset()
