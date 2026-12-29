"""Work a dead-code pass can leave out without losing a path or an alias."""

import re

import pytest

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline import config_paths, dead_code
from pipeline.globs import Glob, Paths
from pipeline.references import MAX_LINES_PER_NAME


def test_plain_strings_are_only_needed_again_for_command_folders() -> None:
    data = {"place": "jobs", "pair": ["@", "./src"], "run": ["node", "-r", "./src/a.ts"], "points": [1, 2]}
    values = [value for value, _, _ in config_paths._values(data)]
    assert "jobs" not in values
    assert data["run"] in values
    said = config_paths._said(
        '{"place":"jobs","pair":["@","./src"],"run":["node","-r","./src/a.ts"]}',
        frozenset({"jobs", "src", "a"}),
        "tool.json",
    )
    assert said is not None and "jobs" in said.folders
    assert said.values[0] == ("./src", ("pair", "@"), "")


def test_a_required_piece_before_a_choice_limits_the_glob_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    files = ["src/a.ts", "src/b.ts", "src/c.spec.ts", "src/d.spec.js"]
    paths = Paths(files)
    examined = []
    match = Glob.matches

    def count(self: Glob, path: str) -> bool:
        examined.append(path)
        return match(self, path)

    monkeypatch.setattr(Glob, "matches", count)
    assert list(paths.matching(["src/**/*.spec.{js,ts}"])) == files[2:]
    assert examined == files[2:]
    for pattern in ["src/{*.spec.ts,a.ts}", "src/@(*.spec.ts|a.ts)", "src/[a*].ts", "src/**/?.ts"]:
        assert list(paths.matching([pattern])) == [p for p in files if match(Glob(pattern), p)]


def test_capped_reads_still_count_for_a_path_in_text() -> None:
    # A subscript can read the quote character, also the key used for a path in a string.
    graph = KnowledgeGraph()
    path = "app.ts"
    reads = {dead_code._PATH_IN_TEXT: list(range(1, MAX_LINES_PER_NAME + 1))}
    graph.add_node(Node(path, "app", NodeKind.FILE, path, metadata={"name_reads": reads}))
    reader = Node("reader", "reader", NodeKind.FUNCTION, path, 1, MAX_LINES_PER_NAME)
    target = Node("target", "target", NodeKind.FUNCTION, path, MAX_LINES_PER_NAME + 1)
    symbols = {n.id: n for n in (reader, target)}
    kept, _, _, _ = dead_code._name_read_demotions(graph, symbols, set(symbols), {}, {target.id: [(path, 1)]})
    assert target.id in kept


def test_numeric_map_values_do_not_need_key_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[str] = []
    pattern = config_paths._LOOKED_AT

    class CountKeys:
        @staticmethod
        def search(key: str) -> re.Match[str] | None:
            checked.append(key)
            return pattern.search(key)

    monkeypatch.setattr(config_paths, "_LOOKED_AT", CountKeys)
    data = {str(i): i for i in range(4_000)}
    assert list(config_paths._values(data)) == []
    assert not checked
