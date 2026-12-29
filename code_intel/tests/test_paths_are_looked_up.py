"""What a text means that a project hands to a package is looked up in the list of its files (pipeline/handed_over.py). It was held against
every one of them: in ghostfolio, a service of 1,847 files, a sixth of the first answer after an edit."""

import posixpath
import random
from collections.abc import Iterable, Iterator

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import handed_over as module
from pipeline.globs import Glob, literal
from pipeline.handed_over import Handed, handed_over
from pipeline.languages.ts_loads import with_endings


def _project(paths: Iterable[str]) -> KnowledgeGraph:
    """Each file with one function that it exports."""
    graph = KnowledgeGraph()
    for path in paths:
        graph.add_node(Node(f"{path}:{posixpath.basename(path)}:File", posixpath.basename(path), NodeKind.FILE, path))
        graph.add_node(Node(f"{path}:run:Function", "run", NodeKind.FUNCTION, path, 1, metadata={"exported": True}))
    return graph


def _files_used(graph: KnowledgeGraph, *texts: Handed) -> set[str]:
    used, perhaps = handed_over(graph, texts)
    return {symbol.split(":")[0] for symbol in (*used, *perhaps)}


TEXTS = ["dd.MM.yyyy", "https://shop.example/a", "gone/cart", "src/cart7", "src/jobs", "gone/*.ts", "src/jobs/*.job.ts"]


def test_a_text_is_not_held_against_every_file(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    real_files, matches = module._files, Glob.matches

    class Files(dict[str, module._File]):
        def __iter__(self) -> Iterator[str]:
            for path in super().__iter__():
                asked.append(path)
                yield path

    monkeypatch.setattr(module, "_files", lambda graph: Files(real_files(graph)))
    monkeypatch.setattr(Glob, "matches", lambda self, path: asked.append(path) or matches(self, path))

    def looked_at(size: int, *texts: str) -> int:
        """How many files more than for a text that is one."""
        graph = _project([*(f"src/cart{n}.ts" for n in range(size)), "src/jobs/one.job.ts", "src/jobs/two.job.ts"])
        counts = []
        for those in (["src/cart7.ts"], texts):
            asked.clear()
            handed_over(graph, [Handed(text, ("", "web", "api"), "is given") for text in those])
            counts.append(len(asked))
        return counts[1] - counts[0]

    assert looked_at(400, *TEXTS) == looked_at(200, *TEXTS) <= 4  # the two jobs
    # Only the two jobs contain the required .job.ts, even without a fixed folder.
    assert looked_at(400, "**/*.job.ts") == looked_at(200, "**/*.job.ts") == 2
    # Before the choice only a dot is required, so the counter must see every file.
    every = "**/*.{job,task}.ts"
    assert looked_at(400, every) == 402 and looked_at(200, every) == 202


def test_a_folder_of_tests_alone_does_not_end_the_search() -> None:
    graph = _project(["web/jobs/one.test.ts", "jobs/one.ts"])
    assert _files_used(graph, Handed("jobs", ("web", ""), "is given"), Handed("jobs/*.ts", ("web", ""), "is given")) == {"jobs/one.ts"}


def test_a_glob_with_a_part_of_the_name_means_the_files_that_the_project_leaves_to_it() -> None:
    """The project imports one of its jobs itself. The package runs the other one all the same, but ``*.ts`` may mean any file beside them."""
    start, mail = "src/start.ts:start.ts:File", "src/jobs/mail.job.ts:mail.job.ts:File"
    graph = _project(["src/start.ts", "src/jobs/mail.job.ts", "src/jobs/clean.job.ts"])
    takes = {"imports": [{"source": "./jobs/mail.job", "specifiers": [{"name": "run"}]}]}
    graph.add_node(Node(start, "start.ts", NodeKind.FILE, "src/start.ts", metadata=takes))
    graph.add_edge(Edge(start, mail, EdgeType.IMPORTS, metadata={"source_specifier": "./jobs/mail.job"}))
    assert _files_used(graph, Handed("**/*.job.ts", ("",), "is given")) == {"src/jobs/clean.job.ts"}
    assert _files_used(graph, Handed("src/jobs/*.ts", ("",), "is given")) == set()


def test_the_same_files_are_meant_as_by_a_look_at_each() -> None:
    chance = random.Random(956)
    folders = ["", "src", "src/jobs", "src/jobs-old", "src/[id]", "app/(shop)", "app/(shop)/cart", "lib.v2"]
    names = ["cart.ts", "cart.js", "cart.tsx", "index.ts", "index.mjs", "one.job.ts", "cart", "cart.d.ts", "[slug].tsx", "a+(b).ts"]

    def slow(path: str, files: list[str]) -> tuple[set[str], bool]:
        """(the files, whether the text is the path of one)"""
        if path in files:
            return {path}, True
        if module._GLOB.search(path):
            return {file for file in files if any(Glob(glob).matches(file) for glob in module._compiled(path))}, False
        if below := {file for file in files if file.startswith(f"{path}/")}:
            return below, False
        return {file for file in files if any(Glob(glob).matches(file) for glob in with_endings(literal(path)))}, True

    def text() -> str:
        path = posixpath.join(
            chance.choice(folders), chance.choice([*names, "cart.job", "jobs", "gone.ts", "", "*", "*.ts", "**/*.js", "{cart,one}*"])
        )
        return chance.choice([path, path.rpartition(".")[0] or path, path[: chance.randint(1, len(path) or 1)], f"./{path}"])

    met = set[tuple[bool, bool]]()
    for _ in range(3000):
        files = sorted({posixpath.join(chance.choice(folders), chance.choice(names)) for _ in range(chance.randint(1, 12))})
        path = posixpath.normpath(text())
        if path.startswith(("..", "/")) or path == "." or not ("/" in path or "." in path):
            continue
        meant, is_file, _ = module._meant(Handed(path, ("",), "is given"), dict.fromkeys(files), module.Paths(files))
        expected, as_file = slow(path, files)
        assert (set(meant), is_file) == (expected, as_file and bool(expected)), (path, files)
        assert len(meant) == len(expected)
        met.add((bool(meant), is_file))
    assert met == {(True, True), (True, False), (False, False)}


def test_a_name_that_imports_begin_with_is_an_alias() -> None:
    said = {"@/cart", "@shop/api/one", "~lib", "react"}
    beginnings = module._beginnings(said)
    names = ["@", "@/*", "^@shop/(.*)$", "@shop/api", "@shop/ap", "@sho", "~lib", "~", "react/jsx", "react", "", "*"]
    starts = {name: module._REGEX.split(name.lstrip("^"), maxsplit=1)[0].rstrip("/") for name in names}
    assert {name for name in names if module._is_alias(name, beginnings)} == {
        name for name, start in starts.items() if start and any(one == start or one.startswith(f"{start}/") for one in said)
    }
