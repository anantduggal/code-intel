"""Named TypeScript functions can be installed by mutable bindings."""

import json

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.constants import INSTALLED_FUNCTION_BODY, MAY_RUN, EdgeType
from code_intel.graph import each_call, places_of
from code_intel.graph_diff import diff_graphs, load_graph
from code_intel.review.checks import Index
from code_intel.review.graph_tools import impact as review_impact
from code_intel.review.sources import Snapshot
from code_intel.tests.differential import Repo, build
from pipeline.languages.ts_calls import TsCallTracer


def test_callers_and_impact_find_mutable_functions_by_name(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "bindings.ts",
        """
export function first() { return 1 }
export function second() { return 2 }
export var immediate = () => first()
export let delayed: () => number
delayed = () => first()
export let replaceable = () => first()
export function replace(next: () => number) { replaceable = next }
export function factory() {
    let stop;
    function install() { stop = () => second() }
    return () => { install(); return stop() }
}
""",
    )
    repo.write(
        "using.ts",
        """
import { delayed, immediate, replace, replaceable, second } from "./bindings"
export function install() { replace(second) }
export function read() { immediate(); delayed(); replaceable() }
""",
    )
    repo.commit("mutable functions")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    calls = {(edge.source_id, edge.target_id, edge.confidence) for edge in graph.get_edges(edge_type=EdgeType.CALLS)}
    reader = "using.ts:read:Function"
    for name in ("immediate", "delayed", "replaceable"):
        binding = f"bindings.ts:{name}:Function"
        assert (reader, binding, 1.0) in calls
        for tool in ("callers", "impact"):
            answer = CliRunner().invoke(cli, [tool, f"bindings.ts:{name}", "--repo", str(repo.path), "--db", str(db), "--json"])
            assert answer.exit_code == 0, answer.output
            assert json.loads(answer.output)["symbol"]["id"] == binding
    assert ("bindings.ts:delayed:Function", "bindings.ts:first:Function", 1.0) in calls
    assert (reader, "bindings.ts:replaceable#1:Function", MAY_RUN) in calls
    assert (reader, "bindings.ts:second:Function", MAY_RUN) in calls
    assert ("bindings.ts:factory.stop:Function", "bindings.ts:second:Function", 1.0) in calls
    assert any(target == "bindings.ts:factory.stop:Function" and source.startswith("bindings.ts:factory") for source, target, _ in calls)


@pytest.mark.parametrize(
    ("write", "target"),
    (
        ("({ on } = make());", "make.on"),
        ("({ go: on } = make());", "make.go"),
        ("[on] = [chosen];", "chosen"),
        ("for (on of [chosen]) { on(); }", "chosen"),
    ),
)
@pytest.mark.parametrize("in_function", (False, True))
def test_reassignment_patterns_keep_the_body_that_runs(tmp_path, write, target, in_function):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    if in_function:
        write = f"function init() {{ {write} }}\ninit();"
    repo.write(
        "binding.ts",
        "function chosen() { return 2; }\n"
        "const make = () => ({ on: () => chosen(), go: () => chosen() });\n"
        f"let on = () => 1;\n{write}\n"
        "export function use() { on(); }\n",
    )
    repo.commit("write to a callable through a pattern or loop")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    calls = {edge.target_id for edge in graph.get_edges(edge_type=EdgeType.CALLS, source_id="binding.ts:use:Function")}
    assert {f"binding.ts:{target}:Function", "binding.ts:on:Function"} <= calls


def test_assignments_keep_definitions_in_the_function_that_creates_them(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "binding.ts",
        """
export function letBefore() {
    let cb = () => 1;
    function holder() {
        function early() {}
        cb = () => 2;
        function inner() {}
        inner();
    }
    holder();
    return cb();
}
export function letAfter() {
    function holder2() { late = () => 2; }
    let late = () => 1;
    holder2();
    return late();
}
let ShopClass;
export function installClass() {
    ShopClass = class Shop {
        open() { function innerOfOpen() {} innerOfOpen(); }
    };
}
""",
    )
    repo.commit("definitions made inside an assignment holder")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    nodes = {node.id: node for node in load_graph(db).iter_nodes()}
    owners = {
        "letBefore.holder.early:Function": "letBefore.holder:Function",
        "letBefore.holder.inner:Function": "letBefore.holder:Function",
        "letBefore.cb#2:Function": "letBefore.holder:Function",
        "letAfter.late#2:Function": "letAfter.holder2:Function",
        "installClass.ShopClass:Class": "installClass:Function",
        "installClass.ShopClass.open.innerOfOpen:Function": "installClass.ShopClass.open:Method",
    }
    for symbol, owner in owners.items():
        assert (nodes[f"binding.ts:{symbol}"].metadata or {})["nested_in"] == f"binding.ts:{owner}"


def test_editing_a_binding_agrees_with_a_fresh_graph(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write("use.ts", 'import { stop } from "./bindings"; export function use() { stop() }')
    for i in range(8):
        repo.write(f"other_{i}.ts", f"export function other{i}() {{ return {i} }}")
    constant = "export const stop = () => helper()"
    declarations = (
        (constant, True),
        (constant.replace("const", "let"), True),
        (constant, True),
        ("export let stop: () => number; stop = () => helper()", True),
        ("export let stop: () => number", False),
    )
    db = tmp_path / "updated" / "graph.db"
    for step, (declaration, has_function) in enumerate(declarations):
        repo.write("bindings.ts", declaration + "\nfunction helper() { return 1 }\n")
        repo.commit(str(step))
        command = ["build", "--repo", str(repo.path), "--db", str(db), "--json"]
        result = CliRunner().invoke(cli, command + (["--incremental"] if step else []))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["mode"] == ("incremental" if step else "full"), result.output
        updated = load_graph(db)
        assert (updated.get_node("bindings.ts:stop:Function") is not None) == has_function
        if step:
            fresh = tmp_path / f"fresh-{step}" / "graph.db"
            build(repo.path, fresh, incremental=False)
            difference = diff_graphs(updated, load_graph(fresh), all_columns=True)
            assert difference.identical, difference.to_dict(samples=5)


def test_calls_on_an_assignment_line_belong_to_the_code_that_runs_them(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "bindings.ts",
        """function check() { return true }
function read() { return 1 }
export let on = () => read(); check();
if (check()) on = () => read();
check(); on = () => read(); check();
export let installed: () => number;
export function install() { installed = () => read(); check() }
export var repeated = () => read(); check(); var repeated = () => read();
export let alone: () => number;
if (check()) alone = () => read();
""",
    )
    revision = repo.commit("calls next to assignments")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    checks = {
        edge.source_id: [line for line, _ in places_of(edge.metadata)]
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id == "bindings.ts:check:Function"
    }
    file = next(node.id for node in graph.iter_nodes() if node.file_path == "bindings.ts" and node.kind == "File")
    assert checks == {file: [3, 4, 5, 5, 8, 10], "bindings.ts:install:Function": [7]}
    assert {edge.source_id for edge in graph.get_edges(edge_type=EdgeType.CALLS) if edge.target_id == "bindings.ts:read:Function"} == {
        "bindings.ts:on#1:Function",
        "bindings.ts:on#2:Function",
        "bindings.ts:on#3:Function",
        "bindings.ts:installed:Function",
        "bindings.ts:repeated#1:Function",
        "bindings.ts:repeated#2:Function",
        "bindings.ts:alone:Function",
    }
    assert any(
        edge.source_id == "bindings.ts:install:Function" and edge.target_id == "bindings.ts:installed:Function"
        for edge in graph.get_edges(edge_type=EdgeType.REFERENCES)
    )
    answer = CliRunner().invoke(cli, ["impact", "bindings.ts:read", "--repo", str(repo.path), "--db", str(db), "--json"])
    assert answer.exit_code == 0, answer.output
    assert "bindings.ts:install:Function" in answer.stdout
    index = Index.of(Snapshot("head", revision, repo.path, graph, ["bindings.ts", "package.json"]))
    assert "bindings.ts:install:Function" in review_impact(index, "bindings.ts:read")


@pytest.mark.parametrize("keyword", ["let", "var", "const"])
def test_calls_for_each_initial_value_keep_their_own_caller(tmp_path, keyword):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "values.ts",
        f"""function setup() {{ return 1 }}
function read() {{ return 2 }}
export {keyword} first = () => read(); setup();
export {keyword} x = setup(), a = function () {{ return read() }},
    b = function () {{ return read() }}, y = setup();
export {keyword}
    c = function () {{ return read() }};
export {keyword} X = class {{ static n = read() }}; setup();
""",
    )
    repo.commit("calls in and beside initializers")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    calls = graph.get_edges(edge_type=EdgeType.CALLS)
    assert {
        edge.source_id: [line for line, _ in places_of(edge.metadata)] for edge in calls if edge.target_id == "values.ts:setup:Function"
    } == {"values.ts:values.ts:File": [3, 4, 5, 8]}
    assert {edge.source_id for edge in calls if edge.target_id == "values.ts:read:Function"} == {
        "values.ts:first:Function",
        "values.ts:a:Function",
        "values.ts:b:Function",
        "values.ts:c:Function",
        "values.ts:X:Class",
    }


def test_closures_find_the_object_members_they_receive(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "store.ts",
        """
export function create() {
    let local = { set(n: number) { return n }, reset() { return local.set(0) } }
    return local
}
export function use() {
    let before = () => store.set(1)
    let store = create()
    before()
    type Input = { store: ReturnType<typeof create> }
    let run = (receive: (item: Input) => number) => receive({ store })
    return run(({ store: alias }) => alias.set(2))
}
""",
    )
    repo.commit("captured object members")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    found = {
        (edge.source_id, place[0])
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id == "store.ts:create.local.set:Function"
        for place in places_of(edge.metadata)
    }
    assert {("store.ts:create.local.reset:Function", 3), ("store.ts:use.before:Function", 7)} <= found
    assert any(line == 12 for _, line in found)


def test_a_closure_calls_what_is_declared_after_it_when_another_file_asked_first(tmp_path):
    """``a.ts`` comes first, and asks what ``make`` gives back."""
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write("a.ts", "import { make } from './b'\nmake().later.go()\n")
    repo.write(
        "b.ts",
        """export class A { go() {} }
export function make() { const read = () => later.go(); const later = new A(); return { later, read } }
""",
    )
    repo.commit("a closure before what it reads")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = {edge.source_id for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS) if edge.target_id == "b.ts:A.go:Method"}
    assert calls == {"a.ts:a.ts:File", "b.ts:make.read:Function"}


def test_nested_reads_of_unknown_parameters_do_not_build_flow(tmp_path, monkeypatch):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "store.ts",
        """
export function use(untyped) {
    const call = () => untyped.set()
    if (true) { const untyped = { set() {} }; untyped.set() }
    return call()
}
""",
    )
    repo.commit("untyped parameter with a later declaration in another scope")
    variable = TsCallTracer.variable
    built_for_parameter = []

    def record(self, module, name, scope):
        if name == "untyped" and scope.type == "function_declaration":
            built_for_parameter.append(name)
        return variable(self, module, name, scope)

    monkeypatch.setattr(TsCallTracer, "variable", record)
    build(repo.path, tmp_path / "graph.db", incremental=False)
    assert built_for_parameter == []


def test_later_declarators_and_wrapper_references_keep_their_definitions(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings","dependencies":{"react":"18"}}')
    repo.write(
        "more.tsx",
        """import { memo } from 'react';
function Inner() { return <b /> }
export const Card = memo(Inner);
function first() { return 1 }
function second() { return 2 }
export const c = 0,
    K = class { go() { return first() } };
let d = 0,
    run = () => first();
run = () => second();
export function use() { return run() }
""",
    )
    repo.commit("wrapper and later declarator")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    card = next(node.id for node in graph.iter_nodes() if node.name == "Card")
    assert {edge.source_id for edge in graph.get_edges(edge_type=EdgeType.REFERENCES) if edge.target_id == "more.tsx:Inner:Component"} == {
        card
    }
    classes = {node.id for node in graph.iter_nodes() if node.kind == "Class"}
    assert classes == {"more.tsx:K:Class"}
    calls = {(edge.source_id, edge.target_id, edge.confidence) for edge in graph.get_edges(edge_type=EdgeType.CALLS)}
    assert ("more.tsx:K.go:Method", "more.tsx:first:Function", 1.0) in calls
    assert ("more.tsx:use:Function", "more.tsx:run#2:Function", 0.8) in calls
    assert ("more.tsx:run#2:Function", "more.tsx:second:Function", 1.0) in calls


def test_trace_follows_the_installer_and_impact_follows_reads_of_late_bindings(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "worker.ts",
        """function run() {}
let held: () => void;
let saved: () => void;
let other: () => void;
other = () => run();
export function register(worker: Worker) {
    held = () => run();
    worker.addEventListener('message', held);
}
export function onlyAssign() { saved = () => run() }
export function passOther(worker: Worker) {
    worker.addEventListener('message', other);
}
export function passShadow(worker: Worker, other: EventListener) {
    worker.addEventListener('message', other);
}
let twice: (() => void) | null = null;
export function installOne() { twice = () => run() }
export function installTwo() { twice = () => run() }
export function passTwice(worker: Worker) { if (twice) worker.addEventListener('message', twice) }
""",
    )
    repo.commit("hand on a callback")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)

    def paths(source: str):
        answer = CliRunner().invoke(cli, ["trace", f"worker.ts:{source}", "worker.ts:run", "--db", str(db), "--json"])
        assert answer.exit_code == 0, answer.output
        return json.loads(answer.stdout)["paths"]

    found = paths("register")
    assert found and found[0]["hops"] == 2
    installed = found[0]["steps"][1]
    assert installed["id"] == "worker.ts:held:Function"
    assert installed["via"] == "installed function"
    assert installed["call_line"] == 7
    assert paths("onlyAssign")[0]["steps"][1]["id"] == "worker.ts:saved:Function"
    assert paths("installOne")[0]["steps"][1]["id"] == "worker.ts:twice#1:Function"
    assert paths("installTwo")[0]["steps"][1]["id"] == "worker.ts:twice#2:Function"
    assert not paths("passOther")
    assert not paths("passShadow")
    refs = load_graph(db).get_edges(edge_type=EdgeType.REFERENCES)
    assert any(
        edge.source_id == "worker.ts:register:Function"
        and edge.target_id == installed["id"]
        and any(use.metadata.get(INSTALLED_FUNCTION_BODY) and places_of(use.metadata) == [[7]] for use in each_call(edge))
        for edge in refs
    )
    assert {edge.source_id for edge in refs if edge.target_id == "worker.ts:other:Function"} == {"worker.ts:passOther:Function"}
    answer = CliRunner().invoke(cli, ["impact", "worker.ts:run", "--repo", str(repo.path), "--db", str(db), "--json"])
    assert answer.exit_code == 0, answer.output
    assert "worker.ts:passOther:Function" in answer.stdout
    assert "worker.ts:passTwice:Function" in answer.stdout


def test_assigned_bodies_keep_components_and_their_own_nested_functions(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings","dependencies":{"react":"18"}}')
    repo.write(
        "views.tsx",
        """declare const app: { get(path: string, action: () => number): void };
function read() { return 1 }
function useSize() { return 2 }
function Badge() { return <b /> }
export let View = () => 0;
View = () => { useSize(); return <Badge /> };
export function install() {
    make = () => {
        app.get('/thing', () => read());
        return { go() { return read() } };
    };
}
export let make;
""",
    )
    repo.commit("callbacks and methods in assigned bodies")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    edges = {(edge.source_id, edge.target_id, edge.type) for edge in graph.iter_edges()}
    assert ("views.tsx:View#2:Component", "views.tsx:useSize:Hook", EdgeType.USES_HOOK) in edges
    assert ("views.tsx:View#2:Component", "views.tsx:Badge:Component", EdgeType.RENDERS) in edges
    assert ("views.tsx:make.go:Function", "views.tsx:read:Function", EdgeType.CALLS) in edges
    route = next(node for node in graph.iter_nodes() if (node.metadata or {}).get("handed") is not None)
    assert (route.metadata or {}).get("nested_in") == "views.tsx:make:Function"
    assert (route.metadata or {}).get("dead_code_root") is None
    assert (route.metadata or {}).get("said") == [["'/thing'", 9, "get"]]
    assert (route.id, "views.tsx:read:Function", EdgeType.CALLS) in edges


def test_a_binding_call_reaches_only_its_available_bodies(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "calls.ts",
        """function one() { return 1 }
function readX() { return 2 }
function other() { return 3 }
export function invoke() {
    let step = one;
    step();
    step = null;
}
let on: () => number;
export function installOne() { on = () => readX() }
export function installTwo() { on = () => other() }
export function use() { return on() }
let top = () => readX();
top = () => other();
export function after() { return top() }
""",
    )
    repo.commit("calls use the body that reaches the site")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    calls = {(edge.source_id, edge.target_id, edge.confidence) for edge in graph.get_edges(edge_type=EdgeType.CALLS)}
    assert ("calls.ts:invoke:Function", "calls.ts:one:Function", 0.8) in calls
    assert ("calls.ts:use:Function", "calls.ts:on#1:Function", MAY_RUN) in calls
    assert ("calls.ts:use:Function", "calls.ts:on#2:Function", MAY_RUN) in calls

    def paths(source: str):
        result = CliRunner().invoke(cli, ["trace", f"calls.ts:{source}", "calls.ts:readX", "--db", str(db), "--json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)["paths"]

    found = paths("use")
    assert found and {path["confidence"] for path in found} == {MAY_RUN}
    assert not paths("after")
    result = CliRunner().invoke(cli, ["impact", "calls.ts:readX", "--repo", str(repo.path), "--db", str(db), "--json"])
    assert result.exit_code == 0, result.output
    affected = {row["id"]: row["confidence"] for tier in json.loads(result.stdout)["tiers"].values() for row in tier}
    assert affected["calls.ts:use:Function"] == MAY_RUN
    assert "calls.ts:after:Function" not in affected


def test_redeclarations_and_assignments_keep_the_binding_and_possible_values(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "forms.ts",
        """
export function first() { return 1 }
export function second() { return 2 }
export function impossible() { return 3 }
export var repeated = () => first()
export var repeated = () => second()
export let late: unknown
late = undefined
late = () => second()
export let logical: undefined | (() => number)
logical ??= () => first()
let alias = first
if (process.env.SWITCH) alias = second
let viaSetter = () => first()
function set(_ignored: unknown, selected: () => number) { viaSetter = selected }
set(...[first, second] as const, impossible)
export function use() { repeated(); late(); logical(); alias(); viaSetter() }
""",
    )
    repo.commit("mutable values")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    graph_calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="forms.ts:use:Function")
    targets = {edge.target_id for edge in graph_calls}
    assert {
        "forms.ts:repeated:Function",
        "forms.ts:late:Function",
        "forms.ts:logical:Function",
        "forms.ts:alias:Constant",
        "forms.ts:viaSetter:Function",
    } <= targets
    assert "forms.ts:impossible:Function" not in targets
    assert any(edge.target_id == "forms.ts:repeated#2:Function" and edge.confidence == 0.8 for edge in graph_calls)
    assert "forms.ts:repeated#1:Function" not in targets
    assert {"forms.ts:first:Function", "forms.ts:second:Function"} <= {edge.target_id for edge in graph_calls if edge.confidence == MAY_RUN}


def test_later_classes_objects_wrappers_and_aliases_use_their_named_bindings(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"bindings"}')
    repo.write(
        "defs.ts",
        """
function helper() { return 1 }
export let Thing
Thing = class { go() { return helper() } }
export let api
api = { go() { return helper() } }
export let alias
alias = helper
export let Wrapped
Wrapped = memo(() => helper())
""",
    )
    repo.write(
        "use.ts",
        """
import { Thing, api, alias, Wrapped } from "./defs"
export function use() { new Thing().go(); api.go(); alias(); Wrapped() }
""",
    )
    repo.commit("late values")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    callers = {(edge.source_id, edge.target_id) for edge in graph.get_edges(EdgeType.CALLS)}
    assert {
        ("defs.ts:Wrapped:Function", "defs.ts:helper:Function"),
        ("use.ts:use:Function", "defs.ts:Thing.go:Method"),
        ("use.ts:use:Function", "defs.ts:Thing:Class"),
        ("use.ts:use:Function", "defs.ts:api.go:Function"),
        ("use.ts:use:Function", "defs.ts:helper:Function"),
        ("use.ts:use:Function", "defs.ts:Wrapped:Function"),
    } <= callers
