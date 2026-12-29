"""Written TypeScript types keep their callable members after object assignments."""

import pytest

from code_intel.constants import EdgeType
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build


@pytest.mark.parametrize(
    ("declaration", "source"),
    [
        (
            "interface Tool { run(x: number): number }",
            "class Host { tool: Tool; constructor() { this.tool = {run: (x) => x}; } use() { return this.tool.run(1); } }",
        ),
        (
            "type Tool = { run: (x: number) => number };",
            "class Host { tool!: Tool; fill() { this.tool = {run: (x) => x}; } use() { return this.tool.run(1); } }",
        ),
        (
            "class Tool { run(x: number) { return x; } }",
            "class Host { tool!: Tool; } function use(host: Host) { host.tool = {run: (x) => x}; return host.tool.run(1); }",
        ),
        (
            "interface Tool { run(x: number): number }",
            "class Host { tool!: Tool; } function use() { const host = new Host(); host.tool = {run: (x) => x}; return host.tool.run(1); }",
        ),
        (
            "interface Tool { run(x: number): number }",
            "class Host { static tool: Tool; } function use() { Host.tool = {run: (x) => x}; return Host.tool.run(1); }",
        ),
    ],
    ids=("constructor", "method-type-alias", "parameter-class-type", "local-instance", "static-field"),
)
def test_a_written_field_type_keeps_its_callable_members(tmp_path, declaration, source):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write("tool.ts", declaration + "\n" + source)
    repo.commit("assign a function to a tool with a written type")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = {
        (edge.target_id.split(":")[1], edge.confidence)
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id.split(":")[1].rsplit(".", 1)[-1] == "use"
    }
    assert ("Tool.run", 0.8) in calls, calls


@pytest.mark.parametrize("result_type", ["Store", "any"])
def test_a_factory_call_keeps_existing_typescript_lookup(tmp_path, result_type):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write(
        "store.ts",
        """interface Inner { deep(): number }
interface Store { inner: Inner }
function create(install: (api: object) => void): RESULT_TYPE {
    const api = {};
    install(api);
    return api as RESULT_TYPE;
}
const init = () => (api: object) => { (api as any).inner = { deep: () => 1 }; };
export function use() { return create(init()).inner.deep(); }
""".replace("RESULT_TYPE", result_type),
    )
    repo.commit("assign an initializer method to a factory with a written result")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = {
        (edge.target_id, edge.confidence)
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "store.ts:use:Function"
    }
    deep_calls = {(target, confidence) for target, confidence in calls if target.split(":")[1].endswith(".deep")}
    assert deep_calls == ({("store.ts:Inner.deep:Method", 0.8)} if result_type == "Store" else set())
