"""``export default { rawQuery, parse }`` is a value like any other: who takes a function out of it calls that function."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph

LIB = """export async function rawQuery(sql: string) { return sql }
function parse() {}
function other() {}
const base = { parse: other }
"""
BOTH = {("rawQuery", True), ("parse", True)}


def _graph(tmp_path: Path, lib: str, use: str) -> KnowledgeGraph:
    return build_graph(tmp_path, {"lib.ts": LIB + lib, "use.ts": use})


def _called(graph: KnowledgeGraph) -> set[tuple[str, bool]]:
    calls = (e for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.source_id.startswith("use.ts:"))
    return {(e.target_id.split(":")[1], e.confidence >= 0.7) for e in calls}


DEFINE = "function define(given: any): any { return { rawQuery: other } }\n"
OBJECT = "export default { enabled: true, rawQuery, parse: parse }\n"


@pytest.mark.parametrize(
    ("lib", "use", "called"),
    [
        (OBJECT, "export async function f() { const { rawQuery, parse } = lib; await rawQuery('a'); parse() }", BOTH),
        (OBJECT, "export async function f() { await lib.rawQuery('a'); lib.parse() }", BOTH),
        (OBJECT, "export async function f() { const rows = lib.rawQuery('a'); const { parse } = lib; parse(); return rows }", BOTH),
        (OBJECT, "const { rawQuery, parse } = lib\nexport async function f() { await rawQuery('a'); parse() }", BOTH),
        (OBJECT, "const again = lib\nexport function f() { again.rawQuery('a'); again.parse() }", BOTH),
        ("export default { rawQuery, parse } as const\n", "export function f() { lib.rawQuery('a'); lib.parse() }", BOTH),
        ("export default { rawQuery, parse } satisfies object\n", "export function f() { lib.rawQuery('a'); lib.parse() }", BOTH),
        ("export default { ...base, rawQuery, parse }\n", "export function f() { lib.rawQuery('a'); lib.parse() }", BOTH),
        ("export default { parse, ...base, rawQuery }\n", "export function f() { lib.rawQuery('a'); lib.parse() }", {("rawQuery", True)}),
        ("export default { inner: { rawQuery }, parse }\n", "export function f() { lib.inner.rawQuery('a'); lib.parse() }", BOTH),
        (OBJECT, "export function f(lib: any) { lib.rawQuery('a') }", set()),  # another ``lib``
        (OBJECT, "export function f() { const { rawQuery } = { rawQuery: () => 1 }; rawQuery() }", set()),
        (
            DEFINE + "export default define({ rawQuery })\n",
            "export function f() { lib.rawQuery('a') }",
            set(),
        ),  # it may give another object
        (DEFINE + "export default define({ rawQuery } as any)\n", "export function f() { lib.rawQuery('a') }", set()),
        (DEFINE + "export default define({ rawQuery } satisfies object)\n", "export function f() { lib.rawQuery('a') }", set()),
        ("export default [rawQuery, parse]\n", "export function f() { lib.rawQuery('a') }", set()),
    ],
)
def test_a_function_of_an_object_that_is_exported_as_the_default(tmp_path: Path, lib: str, use: str, called: set[tuple[str, bool]]) -> None:
    assert _called(_graph(tmp_path, lib, f"import lib from './lib'\n{use}\n")) == called


def test_through_other_files_and_names(tmp_path: Path) -> None:
    files = {
        "lib.ts": LIB + OBJECT,
        "index.ts": "export { default as db } from './lib'\n",
        "all.ts": "import db from './lib'\nexport { db }\n",
        "use.ts": "import { db } from './index'\nimport { db as again } from './all'\nexport function f() { db.rawQuery('a'); again.parse() }\n",
    }
    assert _called(build_graph(tmp_path, files)) == BOTH


def test_what_only_such_an_object_hands_out_is_in_use(tmp_path: Path) -> None:
    graph = _graph(tmp_path, OBJECT, "import lib from './lib'\nexport function f() { lib.parse() }\nf()\n")
    dead = {n.name for n in graph.iter_nodes() if n.kind == NodeKind.FUNCTION and (n.metadata or {}).get("dead_status") == "dead"}
    assert dead == set()
