"""The code of a TypeScript file may begin further down: behind blank lines, a byte order mark, or the markup of a component. The parser counts from
the first byte of the file, so a text that is taken from the first word on has other lines and other bytes."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import places_of
from code_intel.review.snapshot import build_graph
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.test_ts_update_equals_fresh import FILES

MEMBERS = {
    "Box.get": "get(id: string): number",
    "Box.keep": "keep: (a: number) => string",
    "Box.load": "load: Save",
    "Shop.till": "till!: (a: number) => string",
    "Shop.close": "abstract close(): void",
}
TYPES = """type Save = (item: string) => void
interface Box {{
  {}
  {}
  {}
}}
abstract class Shop {{
  {}
  {}
}}
""".format(*MEMBERS.values())
CODE = """import { tax } from "./tax"
const é = 1
import(`./plugins/${process.argv[2]}`).then((all) => Object.values(all))
function f() { return ["déjà", tax(é)] }
"""


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("use.ts", "\n\n", ""),
        ("use.tsx", "\n// shop\n\n", ""),
        ("use.js", "\n\n", ""),
        ("use.mts", "\ufeff\n\n", ""),
        ("App.vue", '<template>\n  <p>é</p>\n</template>\n\n<script setup lang="ts">\n', "</script>\n"),
        ("App.svelte", '\n\n<script lang="ts">\n', "</script>\n"),
    ],
)
def test_code_that_begins_further_down_keeps_its_places_and_texts(tmp_path: Path, name: str, before: str, after: str) -> None:
    members = {} if name.endswith(".js") else MEMBERS
    text = f"{before}{TYPES if members else ''}{CODE}{after}"  # the call on the last line: main looked for it further down
    files = {"tax.ts": "export const tax = (n: number) => n\n", "plugins/one.ts": "export function one() {\n  return 1\n}\n", name: text}
    graph = build_graph(write_repo(tmp_path / "repo", files), None)
    [call] = [e for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.target_id.startswith("tax.ts:tax:")]
    [[line, column]] = places_of(call.metadata)
    assert text.split("\n")[line - 1][column:] == "tax(é)] }"
    assert {n.id.split(":")[1]: n.source for n in graph.iter_nodes() if n.kind == NodeKind.METHOD} == members
    one = graph.get_node("plugins/one.ts:one:Function")
    assert one is not None and (one.metadata or {})["dead_status"] == "alive"  # ``Object.values(all)`` takes each export


def test_blank_lines_in_front_move_every_line_and_nothing_else(tmp_path: Path) -> None:
    """Each symbol keeps its text, and each link its column, in a project that has every kind of them."""
    files = {name: f"const é = 'é' // é\n{text}" if name.endswith((".ts", ".tsx", ".js")) else text for name, text in FILES.items()}
    files["src/shapes.ts"] = (
        f"const é = 1\n{TYPES}export enum Kind {{ Big, Small = é }}\nexport class Lot {{ static #n = 0; #m = é; get n() {{ return this.#m }} }}\n"
    )

    def told(name: str, front: str) -> tuple[dict[str, tuple[Any, ...]], Counter[tuple[Any, ...]]]:
        there = {path: f"{front}{text}" if path.startswith("src/") else text for path, text in files.items()}
        graph, down = build_graph(write_repo(tmp_path / name, there), None), front.count("\n")
        moved = {n.id: down if n.file_path.startswith("src/") else 0 for n in graph.iter_nodes()}
        symbols: dict[str, tuple[Any, ...]] = {
            n.id: (n.kind, n.source, n.start_line and n.start_line - moved[n.id]) for n in graph.iter_nodes() if n.kind != NodeKind.FILE
        }
        links: Counter[tuple[Any, ...]] = Counter(
            (
                e.type,
                e.source_id,
                e.target_id,
                e.confidence,
                *((line - moved[e.source_id], *column) for line, *column in places_of(e.metadata)),
            )
            for e in graph.iter_edges()
            if e.source_id in moved
        )
        return symbols, links

    (symbols, links), (symbols_below, links_below) = told("at-once", ""), told("below", "\n\n\n")
    assert len(symbols) > 30 and symbols_below == symbols
    assert sum(links.values()) > 60 and links_below == links
