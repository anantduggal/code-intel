"""Object literals installed on members keep their callable values."""

from collections import Counter

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import places_of
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build
from pipeline.languages.ts_calls import TsCallTracer


def test_nested_object_members_follow_aliases_and_the_returned_value(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write(
        "store.js",
        """function help() { return 1; }
export function create() {
    const api = {};
    const alias = api;
    alias.persist = {
        clearStorage: () => help(),
        deep: { rehydrate: () => help() },
    };
    return api;
}
""",
    )
    repo.write(
        "user.js",
        """import { create } from './store';
export function use() {
    const store = create();
    const persist = store.persist;
    persist.clearStorage();
    store.persist.deep.rehydrate();
    const other = { persist: { clearStorage: () => 7 } };
    other.persist.clearStorage();
}
""",
    )
    repo.commit("install nested callable values")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = {
        (edge.source_id, edge.target_id, line)
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
        if edge.confidence > MAY_RUN
        for line, _column in places_of(edge.metadata)
    }
    clear = "store.js:create.alias.persist.clearStorage:Function"
    hydrate = "store.js:create.alias.persist.deep.rehydrate:Function"
    assert {(source, target, line) for source, target, line in calls if target in {clear, hydrate}} == {
        ("user.js:use:Function", clear, 5),
        ("user.js:use:Function", hydrate, 6),
    }
    assert {(clear, "store.js:help:Function", 6), (hydrate, "store.js:help:Function", 7)} <= calls


def test_factory_installs_members_through_the_initializer_it_actually_calls(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write(
        "store.js",
        """function core(initialize) {
    const api = {};
    initialize(api);
    return api;
}
export const create = (initialize) => initialize ? core(initialize) : core;
export function replaced(initialize) {
    let api = {};
    initialize(api);
    api = {};
    return api;
}
export const detached = () => (api) => {
    api = {};
    api.persist = { clearStorage: () => 3 };
};
export const persist = () => (api) => {
    api.persist = { clearStorage: () => 1 };
};
export const devtools = () => (api) => {
    api.devtools = { cleanup: () => 2 };
};
""",
    )
    repo.write(
        "user.js",
        """import { create, persist, devtools, replaced, detached } from './store';
export function use() {
    const saved = create()(persist());
    const traced = create(devtools());
    saved.persist.clearStorage();
    traced.devtools.cleanup();
    traced.persist.clearStorage();
    saved.devtools.cleanup();
    replaced(persist()).persist.clearStorage();
    create(detached()).persist.clearStorage();
}
""",
    )
    repo.commit("initializer updates the returned value")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    calls = {
        (target.name, line)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "user.js:use:Function" and edge.confidence > MAY_RUN and (target := graph.get_node(edge.target_id)) is not None
        for line, _column in places_of(edge.metadata)
    }
    assert {(name, line) for name, line in calls if name in {"cleanup", "clearStorage"}} == {("clearStorage", 5), ("cleanup", 6)}


def test_initializer_inference_can_read_a_recursive_type_elsewhere(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write("tsconfig.json", '{"compilerOptions":{"strict":true}}')
    repo.write("src/views.ts", "export const views = ['a'];\n")
    repo.write("src/setup.js", "export function setup(app) { app.config = { read() { return 1; } }; }\n")
    repo.write(
        "src/sort.ts",
        """import { views } from './views';
export function chain(v: string): string[] {
    let list = [v];
    for (const x of views) { list = list.concat(chain(x)); }
    return list;
}
export function use() { return chain('a'); }
""",
    )
    repo.commit("recursive array type next to an initializer")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    assert any(
        edge.source_id == "src/sort.ts:use:Function" and edge.target_id == "src/sort.ts:chain:Function"
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
    )


@pytest.mark.parametrize("forward", ["factory", "initializer", "ring3", "ring5", "ring7"])
def test_branching_forwarders_reuse_the_result_of_a_function(tmp_path, monkeypatch, forward):
    calls = Counter()
    results = TsCallTracer.results

    def counted(self, module, function):
        name = function.child_by_field_name("name")
        if name is not None and name.text.startswith(b"forward"):
            calls[name.text] += 1
        return results(self, module, function)

    monkeypatch.setattr(TsCallTracer, "results", counted)
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    body = """
function core(initialize) {
    const api = {};
    initialize(api);
    return api;
}
function attach(api) { api.hooks = { run: () => 1 }; }
const makeAttach = () => attach;
"""
    ring = forward.startswith("ring")
    depth = int(forward[-1]) if ring else 5
    shapes = forward == "factory" or ring
    args = "init, flag" if shapes else "flag"
    parameters = "init, flag" if shapes else "flag"
    leaf = "core(init)" if shapes else "attach"
    for index in range(depth):
        next_value = leaf if index == depth - 1 else f"forward{index + 1}({args})"
        if ring:
            branches = "\n".join(f"if (flag === {peer}) return forward{peer}({args});" for peer in range(depth) if peer != index)
            next_value = leaf
        else:
            branches = "\n".join(f"if (flag === {choice}) return {next_value};" for choice in range(4))
        body += f"function forward{index}({parameters}) {{ {branches} return {next_value}; }}\n"
    make = "forward0(makeAttach(), 0)" if shapes else "core(forward0(0))"
    repo.write("store.js", body + f"export function use() {{ const api = {make}; api.hooks.run(); }}")
    repo.commit("share each forwarding body")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    assert any(
        edge.source_id == "store.js:use:Function"
        and edge.target_id == "store.js:attach.api.hooks.run:Function"
        and edge.confidence > MAY_RUN
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
    )
    assert len(calls) == depth
    assert max(calls.values()) <= 4, calls


@pytest.mark.parametrize("first", ["root", "back"])
def test_recursive_forwarders_do_not_cache_an_answer_from_inside_the_cycle(tmp_path, first):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    other = "back" if first == "root" else "root"
    repo.write(
        "store.js",
        f"""function core(initialize) {{
    const api = {{}};
    initialize(api);
    return api;
}}
function attach(api) {{ api.hooks = {{ run: () => 1 }}; }}
const makeAttach = () => attach;
function root(init, repeat) {{
    if (repeat) return back(init, false);
    return core(init);
}}
function back(init, repeat) {{ return root(init, repeat); }}
export function before() {{ const api = {first}(makeAttach(), true); return api.hooks.run(); }}
export function after() {{ const api = {other}(makeAttach(), true); return api.hooks.run(); }}
""",
    )
    repo.commit("check both entries into the recursive forwarding pair")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    assert {
        edge.source_id
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id == "store.js:attach.api.hooks.run:Function" and edge.confidence > MAY_RUN
    } == {"store.js:before:Function", "store.js:after:Function"}


def test_updating_a_local_initializer_matches_a_fresh_build(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    core = """
export function build(init) {
    const api = {};
    init(api);
    return api;
}
export function wrap() {
    const install = (api) => { api.hooks = { MEMBER: () => 1 }; };
    return install;
}
"""
    repo.write("store.js", core.replace("MEMBER", "read"))
    repo.write(
        "use.js",
        """import { build, wrap } from './store';
export function use() {
    const api = build(wrap());
    api.hooks.read();
    api.hooks.write();
}
""",
    )

    def calls(db):
        graph = load_graph(db)
        return {
            (edge.source_id, edge.target_id, edge.confidence)
            for edge in graph.get_edges(edge_type=EdgeType.CALLS)
            if edge.source_id == "use.js:use:Function"
        }

    db = tmp_path / "updated.db"
    repo.commit("install the read method")
    build(repo.path, db, incremental=False)
    assert any(target.endswith(".hooks.read:Function") for _, target, _ in calls(db))
    repo.write("store.js", core.replace("MEMBER", "write"))
    repo.commit("replace the installed method")
    build(repo.path, db, incremental=True)
    fresh = tmp_path / "fresh.db"
    build(repo.path, fresh, incremental=False)
    assert calls(db) == calls(fresh)
    assert {target.rsplit(".", 1)[-1] for _, target, _ in calls(db) if ".hooks." in target} == {"write:Function"}


@pytest.mark.parametrize(("before", "after"), [("api", None), ("api", "{}"), (None, "api")])
def test_updating_only_the_factory_body_refreshes_its_callers(tmp_path, before, after):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write("init.js", "export const persist = () => api => { api.store = { clear: () => 1 }; };\n")
    repo.write(
        "use.js",
        "import { make } from './factory';\nimport { persist } from './init';\n"
        "const store = make(persist());\nexport function use() { return store.store.clear(); }\n",
    )

    def write_factory(arg):
        setup = f"init({arg}); " if arg is not None else ""
        repo.write("factory.js", f"export function make(init) {{ const api = {{}}; {setup}return api; }}\n")

    def calls(db):
        return {
            (edge.target_id, edge.confidence)
            for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
            if edge.source_id == "use.js:use:Function"
        }

    installed = ("init.js:persist.api.store.clear:Function", 0.8)
    updated, fresh = tmp_path / "updated.db", tmp_path / "fresh.db"
    write_factory(before)
    repo.commit("first factory body")
    build(repo.path, updated, incremental=False)
    assert (installed in calls(updated)) == (before == "api")
    write_factory(after)
    repo.commit("change only the factory body")
    build(repo.path, updated, incremental=True)
    build(repo.path, fresh, incremental=False)
    assert (installed in calls(fresh)) == (after == "api")
    assert calls(updated) == calls(fresh)
