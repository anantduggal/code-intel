"""Python written in the syntax of a newer version, for the parser of the Python that runs.

``ast.parse`` reads what its own version knows: on Python 3.11 it refuses a file with ``type Reply = Order | Item`` or ``def first[T](...)``
altogether, and nothing would be known of what else the file binds. The grammar of the graph reads both on every version. Here such places
are written as the older version knows them, each other name at the line and column where it was.
"""

from __future__ import annotations

import re

import tree_sitter_python
from tree_sitter import Language, Parser, Query

from pipeline.syntax_search import captures

_LANGUAGE = Language(tree_sitter_python.language())
#: ``type X = ...``; ``[T]`` behind the name of a function, a class or such a type (3.12); a string in the braces of an f-string, which can
#: have the quotes of the string around it since 3.12.
_NEWER = Query(
    _LANGUAGE,
    """
    (type_alias_statement . "type" @keyword)
    (type_alias_statement left: (type (generic_type (type_parameter) @parameters)))
    (_ type_parameters: (type_parameter) @parameters)
    (string (interpolation (_ (string)))) @text
    (string (interpolation (string))) @text
    """,
)


def in_older_syntax(source: bytes) -> bytes | None:
    """*source* without what only a newer Python knows; None when the grammar cannot read it either, or there is nothing of that kind."""
    root = Parser(_LANGUAGE).parse(source).root_node  # not ``cached_parse``: that one repairs, and asks here whether Python reads it
    if root.has_error:
        return None
    found = sorted((node.start_byte, -node.end_byte, how) for how, nodes in captures(_NEWER, root).items() for node in nodes)
    out, done = bytearray(source), 0
    for start, end, how in found:
        if start >= done:  # else it stands in a string that has none of it any more
            done = -end
            out[start:done] = _WRITTEN[how](source[start:done])
    return bytes(out) if found else None


def _blank(text: bytes) -> bytes:
    """As many spaces; a line that ends in it goes on, since the bracket that let it is gone."""
    return re.sub(rb"[^\n]", b" ", text).replace(b" \n", b"\\\n")


def _plain(text: bytes) -> bytes:
    """A string without a value, of the same length and lines."""
    quotes = b'"""' if b"\n" in text else b'"'
    return quotes + re.sub(rb"[^\n]", b"x", text[len(quotes) : -len(quotes)]) + quotes


_WRITTEN = {"keyword": lambda _: b"0;  ", "parameters": _blank, "text": _plain}
