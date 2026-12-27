"""``query.where("a").limit(2).run()``: each call of a chain runs a method of what the one before it gives, however long the chain is."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_requests import _build

QUERY = """export class Query {
  where(column: string): Query { return this }
  limit(count: number): Query { return this }
  later(): Promise<Query> { return Promise.resolve(this) }
  maybe(): Query | undefined { return this }
  each(): Query[] { return [this] }
  same: Query = this
  run() { return 1 }
}
export class Sub extends Query {
  where(column: string): Sub { return this }
  run() { return 2 }
}
"""


def test_a_chain_is_followed_to_its_end(tmp_path: Path) -> None:
    """As long as it is, by an update as by a whole build. One of 300 is deeper than calls are looked for, and builds."""
    repo = Repo(tmp_path / "repo")
    repo.write("web/package.json", json.dumps({"name": "web"}))
    names = [f"step{number}" for number in range(190)]
    repo.write(
        "web/steps.ts", "export class Steps {\n" + "".join(f"  {name}(n: number): Steps {{ return this }}\n" for name in names) + "}\n"
    )
    for length in (14, 40, 190, 300):
        chain = "".join(f"\n    .{names[at % 190]}({at})" for at in range(length))
        use = f'import {{ Steps }} from "./steps"\nexport function use{length}(steps: Steps) {{\n  return steps{chain}\n}}\n'
        repo.write(f"web/use{length}.ts", use)
    repo.commit("base")

    _build(repo, tmp_path / "graph.db")
    again = "export function again(steps: Steps) { return steps.step0(1).step1(2).step2(3) }\n"
    repo.write("web/use14.ts", (repo.path / "web/use14.ts").read_text() + again)
    repo.write("web/steps.ts", (repo.path / "web/steps.ts").read_text().replace("step7(n: number)", "step7(n: number, more = 1)"))
    repo.commit("another call, and another method")
    graph = _build(repo, tmp_path / "graph.db", "--incremental")
    _build(repo, tmp_path / "fresh.db")
    assert stored_db_diff(tmp_path / "graph.db", tmp_path / "fresh.db") == ""
    for length in (14, 40, 190):
        called = {edge.target_id for edge in graph.get_edges(EdgeType.CALLS, source_id=f"web/use{length}.ts:use{length}:Function")}
        assert called == {f"web/steps.ts:Steps.{name}:Method" for name in names[:length]}, length


@pytest.mark.parametrize(
    "step",
    [".where('a')", ".same", ".maybe()!", ".each()[0]", ".each().filter((one) => one)[0]!"],
    ids=["a call", "a field", "one that is there", "an entry", "an entry of another list"],
)
def test_each_kind_of_step_goes_on(tmp_path: Path, step: str) -> None:
    use = f"""import {{ Query }} from "./query"
export function use(query: Query) {{ query{step * 20}.run() }}
export async function wait(query: Query) {{ (await query{step * 20}.later())!.run() }}
"""
    calls = build_graph(tmp_path, {"query.ts": QUERY, "use.ts": use}).get_edges(edge_type=EdgeType.CALLS)
    assert {e.source_id.split(":")[1] for e in calls if "Query.run" in e.target_id} == {"use", "wait"}


def test_a_step_is_not_remembered_from_before_its_names_are_known(tmp_path: Path) -> None:
    """The type of a parameter is asked for when the names of its function are not known yet, and that of ``this`` where they still are."""
    use = """import { Query, Sub } from "./query"
const query = new Sub()
export function outer({ query, act = query.where("a").run }: { query: Query; act?(): void }) { act(); query.run() }
export const all = [new Query()].map((query) => query.where("a").run())
"""
    # what ``this`` is stands behind the function, in the code around it, and is asked for inside
    script = """import { Query } from "./query"
export function each(all) { const query = new Query(); all.forEach(function (query) { this.run() }, query.where("a").limit(1)) }
"""
    calls = build_graph(tmp_path, {"query.ts": QUERY, "use.ts": use, "each.js": script}).get_edges(edge_type=EdgeType.CALLS)
    of = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in calls if e.source_id.startswith("use.ts:") and e.confidence >= 0.7
    }
    assert of >= {("outer", "Query.where"), ("outer", "Query.run"), ("all", "Query.where"), ("all", "Query.run")}
    assert not {target for _, target in of} & {"Sub.where", "Sub.run"}
    assert {"Query.where", "Query.limit"} <= {e.target_id.split(":")[1] for e in calls if e.source_id.startswith("each.js:")}


@pytest.mark.parametrize(
    "gives", ["return next()", "const one = next(); return one", "const all = [next()]; return all[0]", "return { it: next() }.it"]
)
def test_what_fifty_functions_hand_on_is_known(tmp_path: Path, gives: str) -> None:
    """The caller is read first, so each function asks the next one while its own answer is still open."""
    row = "".join(f"export function give{i}() {{ {gives.replace('next', f'give{i + 1}')} }}\n" for i in range(50))
    files = {"query.ts": QUERY, "row.ts": f"import {{ Query }} from './query'\n{row}export function give50() {{ return new Query() }}\n"}
    files["a.ts"] = "import { give0 } from './row'\nexport function use() { give0().run() }\n"
    calls = build_graph(tmp_path, files).get_edges(EdgeType.CALLS, source_id="a.ts:use:Function")
    assert {e.target_id.split(":")[1] for e in calls} == {"give0", "Query.run"}
