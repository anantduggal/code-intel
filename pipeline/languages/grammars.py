"""The grammar that a language plug-in names, for whoever asks what one place in a file is, without a graph."""

from __future__ import annotations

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


def syntax_tree(path: str, source: bytes) -> Tree | None:
    """The text of the file *path* as the grammar of its language reads it; None when there is no grammar, or it cannot read all of it."""
    grammar = _grammar(PurePosixPath(path).suffix)
    tree = Parser(grammar[0]).parse(source) if grammar is not None else None
    return tree if tree is not None and not tree.root_node.has_error else None


def import_statements(path: str) -> frozenset[str]:
    """What the grammar of the file *path* calls the statements that bring names into it."""
    grammar = _grammar(PurePosixPath(path).suffix)
    return grammar[1].import_statements if grammar is not None else frozenset()


def names_a_member(path: str, node: Node) -> bool:
    """Whether the name at *node*, in the file *path*, is one that is read off an object: ``x.key``, ``x["key"]``, ``{ key }`` taken apart.
    True, too, where the grammar has the same word for it as for a plain name."""
    grammar = _grammar(PurePosixPath(path).suffix)
    if grammar is None or not grammar[1].member_names or node.type in grammar[1].member_names:
        return True
    text = node.parent if node.type == "string_fragment" else node
    return text is not None and text.type == "string" and text.parent is not None and text.parent.type == "subscript_expression"
