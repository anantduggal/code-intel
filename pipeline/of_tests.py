"""Which files are of the application and which of tests, by who loads them. A test starts servers of its own and mounts routers alone, so not
every route in a project is one of the application."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Set

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from pipeline.languages.of_file import is_python
from pipeline.test_paths import is_test_path

#: pytest reads it wherever it lies: https://docs.pytest.org/en/stable/reference/fixtures.html
_CONFTEST = re.compile(r"(^|/)conftest\.py$")


class FilesOfTests:
    """A file that the application loads is the application's, whatever it is called (``server/tests/routes.py``). What nobody loads is where
    a program begins, so it is the application's as well, but for what is a test by its path."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        files = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
        by_path = {path for path, n in files.items() if n.is_test or (is_python(n) and (is_test_path(path) or _CONFTEST.search(path)))}
        self._loaded_by: dict[str, set[str]] = defaultdict(set)
        loads: dict[str, set[str]] = defaultdict(set)
        for edge in graph.get_edges(EdgeType.IMPORTS) if by_path else ():
            source, target = graph.get_node(edge.source_id), graph.get_node(edge.target_id)
            if source is not None and target is not None and target.file_path in files and target.file_path != source.file_path:
                self._loaded_by[target.file_path].add(source.file_path)
                loads[source.file_path].add(target.file_path)
        application = _reached((path for path in files if path not in by_path and path not in self._loaded_by), loads) if by_path else set()
        self.tests: Set[str] = by_path - application
        #: Not a test by its path, and loaded by tests alone, over any files between: a server that they start in place of the real one, or the
        #: real one, which somebody starts by hand (``app/main.py`` in FastAPI's guide, https://fastapi.tiangolo.com/tutorial/testing/).
        self.loaded_by_tests_alone: Set[str] = _reached(self.tests, loads) - by_path - application

    def that_load(self, path: str) -> Set[str]:
        """The files that load a file, over any others between, and itself."""
        return _reached([path], self._loaded_by)


def _reached(paths: Iterable[str], links: Mapping[str, Set[str]]) -> set[str]:
    found = set(paths)
    todo = list(found)
    while todo:
        new = links.get(todo.pop(), set()) - found
        found |= new
        todo += new
    return found
