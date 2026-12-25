"""A comment behind a decorator, or in its arguments, is no part of it: the same links and verdicts as without."""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import run_replay
from code_intel.tests.graph_fixture import build_graph

#: ``{c}`` is the comment, ``{line}`` a line that is one.
SHOP = """\
import contextlib
from dataclasses import dataclass
from functools import cached_property
from typing import Iterator, overload


def route(path, *, name=None):
    return lambda f: f


class Item:
    def go(self): ...


@dataclass{c}
class Box:
    size: int = 0

    @property{c}
    def wide(self): return 1

    @wide.setter{c}
{line}    def wide(self, value): self.size = value

    @cached_property{c}
    def item(self) -> Item: return Item()

    @classmethod{c}
    def made(cls): return cls()

    @staticmethod{c}
    def of(item: Item): item.go()

    @contextlib.contextmanager{c}
    def opened(self) -> Iterator[Item]: yield Item()


@overload{c}
def pick(x: int) -> Item: ...
@overload{c}
def pick(x: str) -> Box: ...
def pick(x): return x


@route("/a#b"){c}
{line}@route(
    "/a",{c}
    name="a",
)
async def shown(): ...


def nobody(): ...
"""
USE = """\
from shop import Box, Item, pick


def use(box: Box, x):
    box.wide = box.wide + 1
    box.item.go()
    Box.made().of(Item())
    with box.opened() as item:
        item.go()
    pick(1).go()


if __name__ == "__main__":
    use(Box(), 1)
"""
PLAIN, SAID = SHOP.format(c="", line=""), SHOP.format(c="  # type: ignore[misc]", line="    # why\n")


def _links(graph: KnowledgeGraph) -> set[tuple[str, str, str, float]]:
    return {(e.source_id, e.target_id, e.type.value, e.confidence) for e in graph.iter_edges()}


def _about(graph: KnowledgeGraph) -> dict[str, tuple[object, ...]]:
    return {
        n.id: (
            tuple(d.partition("(")[0] for d in n.decorators or ()),
            *((n.metadata or {}).get(k) for k in ("dead_status", "dead_reason", "alive_reason")),
        )
        for n in graph.iter_nodes()
    }


def test_it_changes_no_link_and_no_verdict(tmp_path: Path) -> None:
    plain, said = (build_graph(tmp_path / name, {"shop.py": text, "app.py": USE}) for name, text in (("plain", PLAIN), ("said", SAID)))
    assert ("app.py:use:Function", "shop.py:Box.wide:Method", "CALLS", 0.8) in _links(plain)  # the property is read
    assert _links(said) == _links(plain)
    assert _about(said) == _about(plain)
    assert {d for n in said.iter_nodes() for d in n.decorators or () if "#" in d} == {
        '@route("/a#b")', '@route(\n    "/a",  # type: ignore[misc]\n    name="a",\n)',
    }  # fmt: skip


def test_an_update_that_only_adds_the_comment_changes_nothing(tmp_path: Path) -> None:
    others = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}
    (step,) = run_replay(
        tmp_path, [("said", lambda repo: repo.write("shop.py", SAID))], initial_files={"shop.py": PLAIN, "app.py": USE} | others
    )
    assert step.incremental_path_taken and not step.db_diff
    assert _links(step.full) == _links(build_graph(tmp_path / "plain", {"shop.py": PLAIN, "app.py": USE} | others))
    assert any(e.type == EdgeType.CALLS and e.target_id.endswith("Box.wide:Method") for e in step.incremental.iter_edges())
