"""Every query goes to Kuzu through ``KuzuAdapter``, and the reader of the conditions knows our own query texts.

It sees each text that holds its MATCH and its WHERE in one piece. A condition that is put together elsewhere is not seen.

``with_safe_conditions`` sends a query that it cannot read as it is. That is right for a user's text. A text of our own
would silently get Kuzu's wrong rows back (code_intel/cypher_conditions.py).
"""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from code_intel.cypher_conditions import _rewritten, _Unreadable

ROOT = Path(__file__).resolve().parents[2]


def _trees() -> Iterator[tuple[str, ast.Module]]:
    for top in ("code_intel", "pipeline", "search"):
        for path in sorted((ROOT / top).rglob("*.py")):
            if "tests" not in path.parts:
                yield path.relative_to(ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _own_queries() -> Iterator[tuple[str, str]]:
    """Each text with a MATCH and a WHERE. A part that is filled in while the program runs becomes a name."""
    for path in sorted((ROOT / "code_intel/explorer/frontend/src").rglob("*.ts*")):
        source = re.sub(r"\$\{[^{}]*\}", "filled_in", path.read_text(encoding="utf-8"))
        for m in re.finditer(r"`[^`]*`", source):
            if "WHERE " in m[0]:
                yield f"{path.name}:{source.count(chr(10), 0, m.start()) + 1}", m[0].strip("`")
    for rel, tree in _trees():
        pieces = {id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in ast.walk(node) if part is not node}
        for node in ast.walk(tree):
            if id(node) in pieces or not isinstance(node, ast.Constant | ast.JoinedStr):
                continue
            values = node.values if isinstance(node, ast.JoinedStr) else [node]
            text = "".join(str(v.value) if isinstance(v, ast.Constant) else "filled_in" for v in values)
            if "MATCH (" in text and "WHERE " in text:
                yield f"{rel}:{node.lineno}", text


@pytest.mark.parametrize(("place", "query"), [pytest.param(*q, id=q[0]) for q in _own_queries()])
def test_the_reader_knows_our_own_query(place: str, query: str) -> None:
    try:
        _rewritten(query)
    except (_Unreadable, IndexError):
        pytest.fail(f"{place}: write this query so that code_intel/cypher_conditions.py can read it:\n{query}")


def test_only_the_adapter_uses_the_connection() -> None:
    uses = [
        f"{rel}:{node.lineno}"
        for rel, tree in _trees()
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in {"_conn", "_get_conn", "Connection"} and rel != "code_intel/db.py"
    ]
    assert not uses, "ask through KuzuAdapter.query, query_read_only or read_columns instead: " + ", ".join(uses)
