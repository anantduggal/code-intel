"""What the imports of a Python file say is read once, however many calls and tests of the file ask for it. Counted, not timed."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph
from pipeline import py_fixtures, py_imports
from pipeline._call_tracing import passes, resolver_names, resolver_returns, resolver_values

LIB = "from typing import Any\n\n\nclass Cart:\n    def total(self) -> Any:\n        return 1\n\n\ncart = Cart()\n"
IMPORTS = "".join(f"from lib import cart as cart{n}\n" for n in range(9)) + "from typing import Optional, cast\nimport lib\n\n\n"
CONFTEST = "import pytest\n\nfrom lib import Cart\n\n\n@pytest.fixture\ndef cart():\n    return Cart()\n"


def _calls(uses: int) -> dict[str, str]:
    """A file with eleven imports, and so many functions that all ask the same of them."""
    body = "    lib.cart.total(), cart8.total(), cast('lib.Cart', given).total(), given.missing()\n"
    return {
        "lib.py": LIB,
        "app.py": IMPORTS + "\n\n".join(f"def use{n}(given: Optional[lib.Cart]) -> Optional[lib.Cart]:\n{body}" for n in range(uses)),
    }


def _tests(uses: int) -> dict[str, str]:
    tests = "\n\n".join(f"@pytest.mark.slow\ndef test_{n}(cart):\n    assert cart.total()\n" for n in range(uses))
    return {"lib.py": LIB, "tests/conftest.py": CONFTEST, "tests/test_app.py": "import pytest\n" + IMPORTS + tests}


@pytest.mark.parametrize("files", [_calls, _tests], ids=["calls", "tests that ask for a fixture"])
def test_twice_the_questions_read_the_imports_no_more_often(files, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read = []
    for module in (passes, resolver_names, resolver_returns, resolver_values, py_fixtures, py_imports):
        for name in ("records", "imported_name", "bound_by"):
            if (work := getattr(module, name, None)) is not None:
                monkeypatch.setattr(module, name, lambda *args, work=work: (read.append(1), work(*args))[1])
    seen, linked = [], []
    for uses in (6, 12):
        read.clear()
        graph = build_python_graph(tmp_path / str(uses), files(uses), dead_code=False)
        seen.append(len(read))
        linked.append(sum(edge.target_id == "lib.py:Cart.total:Method" for edge in graph.get_edges(edge_type=EdgeType.CALLS)))
    assert linked[1] == 2 * linked[0] > 0
    assert seen[0] == seen[1]
