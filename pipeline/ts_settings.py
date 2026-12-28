"""What a configuration file in TypeScript or JavaScript says, as far as it is written out: ``nuxt.config.ts``, ``svelte.config.js``.

Such a file is code, and nothing of it is run here. So a setting is one of three things: not there, there as text, or there and not readable
(``srcDir: process.env.SRC``, ``...base`` of another file). The third is not the first: a reader must not take the default for it.
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterator
from enum import Enum

from tree_sitter import Node

from pipeline import repo_files
from pipeline.ts_parser import parse_file
from pipeline.ts_scopes import member_key

ENDINGS = ("js", "ts", "mjs", "mts", "cjs")
_GIVES_BACK = frozenset({"as_expression", "satisfies_expression", "parenthesized_expression", "non_null_expression"})
_NAMES = frozenset({"identifier", "shorthand_property_identifier"})
_PATH_MODULES = frozenset({"path", "node:path", "path/posix", "node:path/posix", "pathe"})
_HERE = frozenset({"__dirname", "import.meta.dirname", "process.cwd()"})
_DEEPEST = 8  # constants that lead from one to the next


class Unread(Enum):
    """The one value that says: this is set, or may be, and nobody can read to what."""

    IT = 0


class Settings:
    """An object of a configuration file. *value*: the object as it is written, None where there is none."""

    def __init__(self, tree: Node | None, value: Node | Unread | None, depth: int = 0) -> None:
        self.tree, self.value, self.depth = tree, value, depth

    def members(self) -> Iterator[tuple[str | None, Node | None]]:
        """The settings in the order in which they are written, the later one counts. A name of None: any setting may be meant."""
        if self.value is Unread.IT:
            yield None, None
        for part in self.value.named_children if isinstance(self.value, Node) else ():
            key = part if part.type in _NAMES else part.child_by_field_name("key") or part.child_by_field_name("name")
            if part.type == "spread_element":
                yield from self._object(part.named_children[0]).members()
            elif part.type != "comment":
                named = key is not None and key.type != "computed_property_name"
                yield (
                    (text_of(key) or member_key(key)) if named else None,
                    part.child_by_field_name("value") if part.type == "pair" else part,
                )

    def get(self, name: str) -> Node | Unread | None:
        found: Node | Unread | None = None
        for key, value in self.members():
            if key is None or key == name:
                found = value if key is not None and value is not None else Unread.IT
        return found

    def inside(self, name: str) -> Settings:
        """The object that a setting is."""
        value = self.get(name)
        return self._object(value) if isinstance(value, Node) else Settings(self.tree, value)

    def path(self, name: str) -> str | Unread | None:
        value = self.get(name)
        return self.path_of(value) if isinstance(value, Node) else value

    def path_of(self, value: Node | None, depth: int = 0) -> str | Unread:
        """A path from the folder of the file: a text, a constant that holds one, ``resolve(__dirname, "src")``, ``fileURLToPath(new
        URL("./src", import.meta.url))``."""
        value = _plain(value)
        if value is None or depth > _DEEPEST:
            return Unread.IT
        if (text := text_of(value)) is not None:
            return posixpath.normpath(text) + ("/*" if text.endswith("/*") and not posixpath.normpath(text).endswith("/*") else "")
        if value.type in _NAMES:
            return self.path_of(self._constant(_text(value)), depth + 1)
        if value.type == "member_expression" and _text(value.child_by_field_name("property")) == "pathname":
            return self.path_of(value.child_by_field_name("object"), depth + 1)
        given = _arguments(value)
        if value.type == "new_expression" and _text(value.child_by_field_name("constructor")) == "URL":
            return self.path_of(given[0], depth + 1) if len(given) == 2 and _text(given[1]) == "import.meta.url" else Unread.IT
        if value.type != "call_expression":
            return Unread.IT
        called = value.child_by_field_name("function")
        if _text(called) == "fileURLToPath" and len(given) == 1:
            return self.path_of(given[0], depth + 1)
        if not self._joins_paths(called):
            return Unread.IT
        parts = [self.path_of(part, depth + 1) for part in given if _text(part) not in _HERE]
        read = [part for part in parts if isinstance(part, str)]
        return posixpath.normpath(posixpath.join(".", *read)) if len(read) == len(parts) and given else Unread.IT

    def _object(self, value: Node) -> Settings:
        """What an expression is as an object: itself, or what a constant of the file holds."""
        found = _plain(value)
        if found is not None and found.type == "object":
            return Settings(self.tree, found, self.depth)
        held = self._constant(_text(found)) if found is not None and found.type in _NAMES and self.depth < _DEEPEST else None
        return Settings(self.tree, Unread.IT, self.depth + 1)._object(held) if held is not None else Settings(self.tree, Unread.IT)

    def _constant(self, name: str) -> Node | None:
        """What a ``const`` of the file holds."""
        return next((value for pattern, value in _constants(self.tree) if _text(pattern) == name), None)

    def _joins_paths(self, called: Node | None) -> bool:
        """Whether a function is ``resolve`` or ``join`` of Node's path module, or ``resolve`` of Nuxt's ``createResolver(import.meta.url)``."""
        if called is None or called.type not in ("identifier", "member_expression"):
            return False
        whole = called.child_by_field_name("object") if called.type == "member_expression" else called
        step = _text(called.child_by_field_name("property")) if called.type == "member_expression" else None
        if step is not None and step not in ("resolve", "join"):
            return False
        if whole is not None and whole.type == "call_expression":
            return _makes_paths(whole)
        name = _text(whole)
        for pattern, value in _constants(self.tree):
            if step is not None and _text(pattern) == name:
                return _makes_paths(value)
            if step is None and pattern is not None and pattern.type == "object_pattern" and name in ("resolve", "join"):
                if any(_text(part) == name for part in pattern.named_children):
                    return _makes_paths(value)
        return _imported(self.tree, name) in (("resolve", "join") if step is None else ("*",))


def read_settings(repository: repo_files.RepositoryFiles, home: str, name: str) -> Settings:
    """What the configuration file *name* in a folder exports."""
    tree = tree_of(repository, home, name)
    for statement in tree.named_children if tree is not None else ():
        value = None
        if statement.type == "export_statement" and any(c.type == "default" for c in statement.children):
            value = statement.child_by_field_name("value")
        elif statement.type == "expression_statement" and (whole := statement.named_children[0]).type == "assignment_expression":
            value = whole.child_by_field_name("right") if _text(whole.child_by_field_name("left")) == "module.exports" else None
        if value is not None:
            return given_to(tree, value)
    return Settings(tree, None if tree is None else Unread.IT)


def given_to(tree: Node | None, value: Node | None) -> Settings:
    """The object that an exported value is, also what is given to ``defineNuxtConfig`` or another function around it."""
    here = Settings(tree, Unread.IT)
    for _ in range(_DEEPEST):
        value = _plain(value)
        if value is not None and value.type in _NAMES:
            value = here._constant(_text(value))
        elif value is not None and value.type == "call_expression" and len(given := _arguments(value)) == 1:
            value = given[0]
        else:
            break
    return here._object(value) if value is not None else here


def tree_of(repository: repo_files.RepositoryFiles, home: str, name: str) -> Node | None:
    for ending in ENDINGS:
        path = repository.root / home / f"{name}.{ending}"
        if repository.is_file(path):
            return parse_file(path.name, repository.read_text(path, errors="replace").encode()).tree.root_node
    return None


def text_of(value: Node | Unread | None) -> str | None:
    """The text of a string without ``${...}``."""
    if (
        not isinstance(value, Node)
        or value.type not in ("string", "template_string")
        or any(c.type == "template_substitution" for c in value.children)
    ):
        return None
    return _text(value)[1:-1]


def _text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


def _plain(value: Node | None) -> Node | None:
    while value is not None and value.type in _GIVES_BACK:
        value = value.named_children[0]
    return value


def _arguments(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments")
    return [a for a in arguments.named_children if a.type != "comment"] if arguments is not None else []


def _constants(tree: Node | None) -> Iterator[tuple[Node | None, Node | None]]:
    """The name or the pattern of each ``const`` of a file, with its value."""
    for statement in tree.named_children if tree is not None else ():
        held = statement.child_by_field_name("declaration") or statement if statement.type == "export_statement" else statement
        if held.type == "lexical_declaration" and any(c.type == "const" for c in held.children):
            for declared in held.named_children:
                if declared.type == "variable_declarator":
                    yield declared.child_by_field_name("name"), declared.child_by_field_name("value")


def _makes_paths(value: Node | None) -> bool:
    """``require("path")`` and ``createResolver(import.meta.url)``."""
    if value is None or value.type != "call_expression" or len(given := _arguments(value)) != 1:
        return False
    called = _text(value.child_by_field_name("function"))
    return (called == "require" and text_of(given[0]) in _PATH_MODULES) or (
        called == "createResolver" and _text(given[0]) == "import.meta.url"
    )


def _imported(tree: Node | None, name: str) -> str | None:
    """What a name is of Node's path module: ``resolve``, or ``*`` for all of it."""
    for statement in tree.named_children if tree is not None else ():
        if statement.type != "import_statement" or text_of(statement.child_by_field_name("source")) not in _PATH_MODULES:
            continue
        clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
        for part in clause.named_children if clause is not None else ():
            if part.type == "identifier" and _text(part) == name:
                return "*"
            if part.type == "namespace_import" and _text(part.named_children[0]) == name:
                return "*"
            for each in part.named_children if part.type == "named_imports" else ():
                if _text(each.child_by_field_name("alias") or each.child_by_field_name("name")) == name:
                    return _text(each.child_by_field_name("name"))
    return None
