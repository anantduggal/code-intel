"""What a large Python project asks for thousands of times is looked up once: a first build took ten minutes and more."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest
from tree_sitter import Language, Tree

from code_intel.review.snapshot import build_graph
from code_intel.tests.graph_fixture import write_repo
from pipeline.parse_cache import parse_session
from pipeline.parser import parse_tree
from pipeline.py_field_links import one_line


def test_the_folder_of_a_package_is_listed_once_for_all_names_that_are_asked_of_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "big/__init__.py": "bag = make()\n",
        "big/fast.pyx": "",
        "use.py": "".join(f"from big import name{n}\n" for n in range(50)) + "from big import fast\n",
    }
    write_repo(tmp_path, files)
    listed, iterdir = Counter[Path](), Path.iterdir

    def noted(folder: Path) -> Iterator[Path]:
        listed[folder] += 1
        return iterdir(folder)

    monkeypatch.setattr(Path, "iterdir", noted)
    graph = build_graph(tmp_path, sorted(files))
    asked = {e.metadata["name_without_node"] for e in graph.iter_edges() if "name_without_node" in (e.metadata or {})}
    assert asked == {f"name{n}" for n in range(50)} | {"fast"}
    assert listed[tmp_path / "big"] <= 2


def test_a_file_is_not_hashed_again_for_each_function_in_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = "".join(f"def f{n}(a):\n    return a.go(f{n - 1 if n else 0}(a))\n\n\n" for n in range(300))
    write_repo(tmp_path, {"all.py": text})
    hashed, asked_by, blake2b = [0], dict[int, bytes](), hashlib.blake2b

    def noted(data: bytes = b"", *, digest_size: int = 64) -> object:
        hashed[0] += len(data)
        return blake2b(data, digest_size=digest_size)

    class Trees(dict[tuple[bytes, Language | None], Tree]):
        def get(self, key: tuple[bytes, Language | None], default: Tree | None = None) -> Tree | None:  # type: ignore[override]
            asked_by[id(key[0])] = key[0]  # Python hashes a text once for each object that holds it
            return super().get(key, default)

    monkeypatch.setattr(hashlib, "blake2b", noted)
    with parse_session() as session:
        session.trees = Trees()
        build_graph(tmp_path, ["all.py"])
    assert asked_by
    assert hashed[0] + sum(map(len, asked_by.values())) < 30 * len(text)


def test_a_long_value_is_told_by_its_beginning() -> None:
    table = "ROWS = [\n" + "".join(f"    'the {n}th  row',\n" for n in range(200)) + "]\n"
    said = one_line(parse_tree(table.encode()).root_node)
    assert said == ("ROWS = [ " + " ".join(f"'the {n}th  row'," for n in range(200)))[:400]
