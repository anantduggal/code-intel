"""CommonJS imports name the value actually exported by the source file."""

import json

import pytest
from click.testing import CliRunner
from tree_sitter import QueryCursor

from code_intel.commands import cli
from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph, each_call, places_of, sure_places
from code_intel.graph_diff import diff_graphs, load_graph
from code_intel.tests.differential import Repo, build, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from pipeline import ts_parser, ts_scopes
from pipeline.languages.ts_calls import TsCallTracer
from pipeline.ts_parser import MEMBER_BODY


@pytest.mark.parametrize("extension", ["ts", "js"])
def test_commonjs_receiver_replay_does_not_parse_ineligible_targets(tmp_path, monkeypatch, extension):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"typed-calls","type":"module"}')
    repo.write(f"use.{extension}", "import { speak } from './target'; export function run() { return speak(); }")
    repo.write(f"target.{extension}", 'export function speak() { return "exports and this"; }')
    repo.write(f"edit.{extension}", "export function tick() { return 1; }")
    for index in range(8):
        repo.write(f"spare{index}.{extension}", f"export const spare{index} = {index};")
    repo.commit("typed calls before the edit")
    db = tmp_path / "updated" / "graph.db"
    build(repo.path, db, incremental=False)
    repo.write(f"edit.{extension}", "export function tick() { return 2; }")
    repo.commit("change one unrelated function")

    parsed = set()
    parse = ts_parser.parse_file

    def note(path, text):
        parsed.add(path)
        return parse(path, text)

    with monkeypatch.context() as watch:
        watch.setattr(ts_parser, "parse_file", note)
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--json", "--incremental"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["mode"] == "incremental"
    updated = load_graph(db)
    calls = updated.get_edges(edge_type=EdgeType.CALLS, source_id=f"use.{extension}:run:Function")
    assert {edge.target_id for edge in calls} == {f"target.{extension}:speak:Function"}
    assert parsed == {f"edit.{extension}"}
    file = updated.get_node(f"target.{extension}:target.{extension}:File")
    assert file is not None and (file.metadata or {}).get("no_commonjs_receiver") is True

    fresh = tmp_path / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    difference = diff_graphs(updated, load_graph(fresh), all_columns=True)
    assert difference.identical, difference.to_dict(samples=5)


@pytest.mark.parametrize("imports", ["", "import './base.js';\n"])
def test_commonjs_receiver_eligibility_follows_an_export_edit(tmp_path, imports):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-receiver-edit"}')
    repo.write("base.js", "export const base = 1;")
    repo.write("use.js", "const lib = require('./target'); function run() { lib.x?.(); }")
    for index in range(8):
        repo.write(f"spare{index}.js", f"function spare{index}() {{ return {index}; }}")
    db = tmp_path / "updated" / "graph.db"
    plain = imports + "exports.y = function y() {}\n"
    eligible = plain + "exports.x = function x() { this.y(); }\n"
    for step, source in enumerate((plain, eligible, plain)):
        repo.write("target.js", source)
        repo.commit(f"edit export {step}")
        command = ["build", "--repo", str(repo.path), "--db", str(db), "--json"]
        result = CliRunner().invoke(cli, command + (["--incremental"] if step else []))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["mode"] == ("incremental" if step else "full")
        graph = load_graph(db)
        file = graph.get_node("target.js:target.js:File")
        assert file is not None
        assert bool((file.metadata or {}).get("no_commonjs_receiver")) == (step != 1)
        receiver_calls = [
            call
            for edge in graph.get_edges(edge_type=EdgeType.CALLS)
            if edge.source_id.startswith("target.js:")
            for call in each_call(edge)
            if (call.metadata or {}).get("commonjs_receiver")
        ]
        assert bool(receiver_calls) == (step == 1)
        if step:
            fresh = tmp_path / f"fresh-{step}" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert not (difference := stored_db_diff(db, fresh)), difference


@pytest.mark.parametrize(
    ("writes", "use"),
    (
        (
            "exports.a = exports.b = { f() { first(); } };\nexports.c = exports.d = { g() { second(); } };",
            "lib.a.f(); lib.b.f(); lib.c.g(); lib.d.g();",
        ),
        (
            "const x = {}, y = {};\nx.a = x.b = { f() { first(); } };\ny.c = y.d = { g() { second(); } };\nmodule.exports = { x, y };",
            "lib.x.a.f(); lib.x.b.f(); lib.y.c.g(); lib.y.d.g();",
        ),
        (
            "function A() {} function B() {} function C() {} function D() {}\n"
            "A.prototype = B.prototype = { f() { first(); } };\n"
            "C.prototype = D.prototype = { g() { second(); } };\n"
            "module.exports = { A, B, C, D };",
            "new lib.A().f(); new lib.B().f(); new lib.C().g(); new lib.D().g();",
        ),
        (
            "const extra = {}; extra.maker = class { static make() { second(); } };\n"
            "module.exports = module.exports.default = { f() { first(); } };",
            "lib.f(); lib.default.f();",
        ),
    ),
    ids=("exports", "local-objects", "prototypes", "class-beside-chain"),
)
def test_two_chained_objects_keep_the_same_graph_when_query_order_reverses(tmp_path, monkeypatch, writes, use):
    files = {
        "package.json": '{"name":"commonjs-assignment-order"}',
        "lib.js": f"function first() {{}}\nfunction second() {{}}\n{writes}\n",
        "use.js": f"const lib = require('./lib');\nfunction use() {{ {use} }}\n",
    }
    capture = QueryCursor.captures

    def build_with_assignment_order(root, *, reverse):
        saw_member_assignments = False

        def captures_in_order(cursor, node):
            nonlocal saw_member_assignments
            groups = capture(cursor, node)
            for name, assignments in groups.items():
                if name.rsplit(".", 1)[-1] == "member_assignment" and len(assignments) > 1:
                    saw_member_assignments = True
                    assignments.sort(key=lambda assignment: assignment.start_byte, reverse=reverse)
            return groups

        monkeypatch.setattr(QueryCursor, "captures", captures_in_order)
        graph = build_graph(root, files)
        assert saw_member_assignments
        return graph

    forward = build_with_assignment_order(tmp_path / "forward", reverse=False)
    backward = build_with_assignment_order(tmp_path / "backward", reverse=True)
    diff = diff_graphs(forward, backward, all_columns=True)
    assert diff.identical, diff.to_dict()


def _body(graph: KnowledgeGraph, target: str) -> str:
    """The function that a symbol stands for, which can be one that was put on an object by its name."""
    node = graph.get_node(target)
    assert node is not None
    return (node.metadata or {}).get(MEMBER_BODY, target).removeprefix("frontend/")


def test_a_long_commonjs_assignment_only_resolves_scope_at_the_start(tmp_path, monkeypatch):
    roots = ("exports", "module.exports")
    chain = " = ".join(f"{roots[i % len(roots)]}.f{i}" for i in range(128)) + " = void 0;\n"
    definitions = "".join(f"function f{i}() {{}}\nexports.f{i} = f{i};\n" for i in range(128))
    shadowed = "function local(exports, module) { exports.f0 = (module.exports.f1 = local); }\n"
    lookup_sites = []
    original_binder = ts_parser.binder
    original_scope = TsCallTracer.scope_around

    def record(site, name):
        if name in ("exports", "module") and 0 < site.start_byte < len(chain):
            lookup_sites.append((site.start_byte, name))

    def binder(site, name, binds=ts_scopes.names_bound_by):
        record(site, name)
        return original_binder(site, name, binds)

    def scope_around(tracer, module, site, name):
        if module.path.endswith("lib.js"):
            record(site, name)
        return original_scope(tracer, module, site, name)

    monkeypatch.setattr(ts_parser, "binder", binder)
    monkeypatch.setattr(TsCallTracer, "scope_around", scope_around)
    graph = build_graph(
        tmp_path,
        {
            "lib.js": chain + definitions + shadowed,
            "use.js": "const lib = require('./lib'); function use() { lib.f0(); lib.f127(); }",
        },
    )
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {
        _body(graph, edge.target_id)
        for edge in calls
        if any(confidence == 1.0 for _, _, confidence in sure_places(edge.confidence, places_of(edge.metadata)))
    } == {
        "lib.js:f0:Function",
        "lib.js:f127:Function",
    }
    assert not lookup_sites


def test_own_commonjs_reads_skip_assignment_pattern_targets(tmp_path, monkeypatch):
    reads = set()
    original = TsCallTracer._own_commonjs_read

    def record(tracer, module, receiver, name, place, *, through_receiver):
        if module.path.endswith("lib.js") and name == "f":
            reads.add(place.start_point.row + 1)
        return original(tracer, module, receiver, name, place, through_receiver=through_receiver)

    monkeypatch.setattr(TsCallTracer, "_own_commonjs_read", record)
    graph = build_graph(
        tmp_path,
        {
            "lib.js": "function f() {}\nexports.f = f;\n({ a: exports.f } = { a: f });\n"
            "exports.f ||= f;\nexports.f.extra = 1;\nexports.f();\n",
        },
    )

    assert {4, 5, 6} <= reads
    assert reads.isdisjoint({2, 3})
    assert any(
        _body(graph, edge.target_id) == "lib.js:f:Function" and any(line == 6 for line, *_ in places_of(edge.metadata))
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
    )


def test_own_commonjs_reads_follow_the_object_reaching_each_place(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"own-commonjs-exports"}')
    for index in range(8):
        repo.write(f"other{index}.js", f"export function other{index}() {{ return {index} }}")
    db = tmp_path / "updated" / "graph.db"
    for edit, replacement in enumerate(("replacement", "edited")):
        lines = [
            "function original() { return 'original' }",
            "function replacement() { return 'replacement' }",
            "const edited = () => 'edited';",
            "try { exports.a() } catch {}",
            "exports.a = original;",
            f"module.exports = {{a: {replacement}}};",
            "exports.a();",
            "module.exports.a();",
            "exports = module.exports;",
            "exports.a();",
            "exports = {a: original};",
            "exports.a();",
            "module.exports.a();",
            "function shadow(exports) { exports.a(); }",
            "const detached = exports.a;",
            "detached();",
        ]
        repo.write("lib.js", "\n".join(lines) + "\n")
        repo.commit(f"install {replacement} on module.exports")
        args = ["build", "--repo", str(repo.path), "--db", str(db), "--json"]
        result = CliRunner().invoke(cli, args + (["--incremental"] if edit else []))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["mode"] == ("incremental" if edit else "full")
        graph = load_graph(db)
        relevant = {4, 7, 8, 10, 12, 13, 14, 16}
        assert {
            (line, _body(graph, edge.target_id), confidence)
            for edge in graph.get_edges(edge_type=EdgeType.CALLS)
            if edge.source_id.removeprefix("frontend/").startswith("lib.js:")
            for line, _, confidence in sure_places(edge.confidence, places_of(edge.metadata))
            if line in relevant
        } == {
            (7, "lib.js:original:Function", 1.0),
            (8, f"lib.js:{replacement}:Function", 1.0),
            (10, f"lib.js:{replacement}:Function", 1.0),
            (12, "lib.js:original:Function", 1.0),
            (13, f"lib.js:{replacement}:Function", 1.0),
            (16, "lib.js:original:Function", 0.8),
        }
        if edit:
            fresh = tmp_path / "fresh" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert not (difference := stored_db_diff(db, fresh)), difference


def test_commonjs_this_follows_actual_invocations_including_after_an_edit(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-this"}')
    repo.write(
        "lib.js",
        """'use strict';
function original() { return 1; }
function viaExports() { return this.a(); }
function detached() { return this.a(); }
function borrowed() { return this.a(); }
function withArrow() {
    const another = { a: () => 9, run: () => this.a() };
    return another.run();
}
module.exports = { a: original, viaExports, detached, borrowed, withArrow };
""",
    )
    for index in range(8):
        repo.write(f"other{index}.js", f"export function other{index}() {{ return {index} }}")
    db = tmp_path / "updated" / "graph.db"
    for edit, target in enumerate(("second", "third")):
        repo.write(
            "use.js",
            f"""const lib = require('./lib');
function second() {{ return 2; }}
function third() {{ return 3; }}
lib.viaExports();
const taken = lib.detached;
try {{ taken() }} catch {{}}
const other = {{ a: {target} }};
lib.borrowed.call(other);
lib.withArrow();
""",
        )
        repo.commit(f"borrow with {target}")
        args = ["build", "--repo", str(repo.path), "--db", str(db), "--json"]
        result = CliRunner().invoke(cli, args + (["--incremental"] if edit else []))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["mode"] == ("incremental" if edit else "full")
        graph = load_graph(db)
        assert {
            (row, _body(graph, edge.target_id), confidence)
            for edge in graph.get_edges(edge_type=EdgeType.CALLS)
            if edge.source_id.removeprefix("frontend/").startswith("lib.js:")
            for row, _, confidence in sure_places(edge.confidence, places_of(edge.metadata))
            if row in {3, 4, 5, 7}
        } == {
            (3, "lib.js:original:Function", 0.8),
            (5, f"use.js:{target}:Function", 0.8),
            (7, "lib.js:original:Function", 0.8),
        }
        if edit:
            fresh = tmp_path / "fresh" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert not (difference := stored_db_diff(db, fresh)), difference


def test_exported_method_retains_its_library_receiver_when_borrowed(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-library-receiver"}')
    repo.write("lib.js", "module.exports = { a() { return this.b(); }, b() { return 1; } };")
    for index in range(8):
        repo.write(f"other{index}.js", f"export function other{index}() {{ return {index} }}")
    db = tmp_path / "updated" / "graph.db"
    for step, use in enumerate(("lib.a.call({ b: other });", "void lib;")):
        repo.write("use.js", "const lib = require('./lib');\nfunction other() { return 2; }\n" + use)
        repo.commit(f"library receiver case {step}")
        args = ["build", "--repo", str(repo.path), "--db", str(db), "--json"]
        result = CliRunner().invoke(cli, args + (["--incremental"] if step else []))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["mode"] == ("incremental" if step else "full")
        graph = load_graph(db)
        calls = graph.get_edges(source_id="lib.js:a:Function", edge_type=EdgeType.CALLS)
        expected = {"lib.js:b:Function": 0.8}
        if not step:
            expected["use.js:other:Function"] = 0.8
        assert {_body(graph, edge.target_id): edge.confidence for edge in calls} == expected
        if step:
            fresh = tmp_path / "fresh" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert not (difference := stored_db_diff(db, fresh)), difference


@pytest.mark.parametrize(
    ("exported", "targets"),
    (
        ("unread({ run: other })", {"lib.js:run:Function"}),
        ("require('unread')", {"lib.js:run:Function"}),
        ("{ run: other }", {"lib.js:other:Function"}),
        ("{ other }", set()),
        ("process.env.A ? {} : { run }", {"lib.js:run:Function"}),
    ),
)
def test_unknown_commonjs_export_preserves_the_original_binding(tmp_path, exported, targets):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("lib.js", f"function run() {{}}\nfunction other() {{}}\nmodule.exports = {exported};\n")
    repo.write("member.js", "const lib = require('./lib');\nfunction use() { lib.run() }\n")
    repo.write("named.js", "const { run } = require('./lib');\nfunction use() { run() }\n")
    repo.commit("CommonJS exports with and without a known member")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    for name in ("member.js", "named.js"):
        edges = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{name}:use:Function")
        assert {_body(graph, edge.target_id) for edge in edges} == targets
        assert all(edge.confidence == 1.0 for edge in edges)


@pytest.mark.parametrize("exported", ("Object.create({ run() {} })", "(() => ({ run: () => 1 }))()"))
def test_typescript_import_equals_does_not_guess_a_private_member(tmp_path, exported):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("lib.js", f"function run() {{}}\nmodule.exports = {exported};\n")
    repo.write("use.ts", "import lib = require('./lib');\nexport function use() { lib.run() }\n")
    repo.commit("read a member through TypeScript import-equals")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.ts:use:Function")
    assert all(edge.target_id != "lib.js:run:Function" for edge in calls)


@pytest.mark.parametrize(
    ("exported", "targets"),
    (
        ("opaque()", {"lib.js:run:Function"}),
        ("{ run: replacement }", {"wrapper.js:replacement:Function"}),
        ("{}", set()),
    ),
)
def test_commonjs_forwarding_replaces_the_original_binding_only_when_known(tmp_path, exported, targets):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("lib.js", "function run() {}\nmodule.exports = require('./wrapper');\n")
    repo.write("wrapper.js", f"function replacement() {{}}\nmodule.exports = {exported};\n")
    repo.write("use.js", "const lib = require('./lib');\nfunction use() { lib.run() }\n")
    repo.commit("forward a CommonJS export")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {_body(graph, edge.target_id) for edge in calls} == targets
    assert all(edge.confidence == 1.0 for edge in calls)


@pytest.mark.parametrize(("exported", "calls_default"), (("{}", True), ("{ run: undefined }", True), ("{ run: null }", False)))
def test_a_missing_commonjs_member_uses_its_destructuring_default(tmp_path, exported, calls_default):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("lib.js", f"module.exports = {exported};\n")
    repo.write("use.js", "const lib = require('./lib');\nfunction fallback() {}\nconst { run = fallback } = lib;\nfunction use() { run() }")
    repo.commit("take a CommonJS property with a default")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {(edge.target_id, edge.confidence) for edge in calls} == ({("use.js:fallback:Function", 0.8)} if calls_default else set())


@pytest.mark.parametrize("source", ("lib", "held", "get()"))
def test_named_commonjs_writes_survive_through_a_required_value(tmp_path, source):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write(
        "lib.js",
        "function run() {}\nclass K { make() {} }\nconst whole = JSON.parse('{}');\n"
        "module.exports = whole;\nmodule.exports.run = run;\nmodule.exports.K = K;\n",
    )
    repo.write(
        "use.js",
        "const lib = require('./lib');\nconst held = lib;\nconst get = () => lib;\n"
        f"function use() {{ const {{ run, K }} = {source}; run(); new K().make(); }}\n",
    )
    repo.commit("take named properties from a required value")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {"lib.js:run:Function", "lib.js:K.make:Method"} <= {edge.target_id for edge in calls if edge.confidence >= 0.7}


@pytest.mark.parametrize(
    ("files", "target"),
    (
        (
            {
                "list.js": "const list = { comma(s) { return s } }; module.exports = list;",
                "index.js": "module.exports.list = require('./list');",
                "use.mjs": "import { list } from './index.js'; export function use() { return list.comma('x') }",
            },
            "list.js:list.comma:Function",
        ),
        (
            {
                "box.js": "class Box { open() {} }; module.exports = Box;",
                "use.mjs": "import Box from './box.js'; export function use() { return new Box() }",
            },
            "box.js:Box:Class",
        ),
        (
            {
                "box.js": "class Box { open() {} }; module.exports = Box;",
                "index.js": "const Box = require('./box'); module.exports = { Box };",
                "use.mjs": "import { Box } from './index.js'; class More extends Box {} ; export function use() { return new More().open() }",
            },
            "box.js:Box.open:Method",
        ),
    ),
)
def test_commonjs_imports_name_the_exported_value(tmp_path, files, target):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    for path, source in files.items():
        repo.write(path, source)
    repo.commit("CommonJS exports")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    edges = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.mjs:use:Function")
    assert target in {edge.target_id for edge in edges}


def test_both_commonjs_export_branches_are_possible(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("first.js", "module.exports = class First { run() {} };")
    repo.write("second.js", "module.exports = class Second { run() {} };")
    repo.write("index.js", "if (process.env.X) { module.exports = require('./first') } else { module.exports = require('./second') }")
    repo.write("use.js", "const Box = require('./index'); function use() { return new Box().run() }")
    repo.commit("exports with two branches")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    found = {
        edge.target_id: edge.confidence
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
        if ".run:" in edge.target_id
    }
    assert set(found) == {"first.js:First.run:Method", "second.js:Second.run:Method"}
    assert all(0 < confidence < 0.7 for confidence in found.values())


def test_commonjs_class_can_keep_its_receiver_through_a_copy_helper(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write(
        "box.js",
        """
function copy(value) {
    const result = new value.constructor();
    return result;
}
class Box {
    clone() { return copy(this); }
    cloneAfter() { const cloned = this.clone(); return cloned; }
}
class DeepBox extends Box { open() {} }
module.exports = DeepBox;
""",
    )
    repo.write("use.mjs", "import Box from './box.js'; export function use() { return new Box().cloneAfter().open() }")
    repo.commit("CommonJS class cloned through its constructor")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    calls = {edge.target_id for edge in graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.mjs:use:Function")}
    assert {"box.js:Box.cloneAfter:Method", "box.js:DeepBox.open:Method"} <= calls


def test_changing_a_commonjs_export_agrees_with_a_fresh_graph(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("use.mjs", "import Box from './box.js'; export function use() { return new Box().open() }")
    for index in range(8):
        repo.write(f"other{index}.js", f"export function other{index}() {{ return {index} }}")
    definitions = "class First { open() {} }\nclass Second { open() {} }\n"
    db = tmp_path / "updated" / "graph.db"
    for step, exported in enumerate(("First", "Second", "First")):
        repo.write("box.js", definitions + f"module.exports = {exported};\n")
        repo.commit(f"export {exported}")
        command = ["build", "--repo", str(repo.path), "--db", str(db), "--json"]
        result = CliRunner().invoke(cli, command + (["--incremental"] if step else []))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["mode"] == ("incremental" if step else "full"), result.output
        calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.mjs:use:Function")
        assert {edge.target_id for edge in calls if ".open:" in edge.target_id} == {f"box.js:{exported}.open:Method"}
        if step:
            fresh = tmp_path / f"fresh-{step}" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert not (difference := stored_db_diff(db, fresh)), difference


def test_a_declaration_can_alias_the_commonjs_export_object(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write(
        "application.js",
        "const app = exports = module.exports = {};\napp.get = function (setting) { return setting; };\n",
    )
    repo.write(
        "detached.js",
        "let app = exports = module.exports = {};\napp = {};\napp.lost = function () {};\n",
    )
    repo.write(
        "use.js",
        "const app = require('./application'); const detached = require('./detached');\n"
        "function use() { detached.lost(); return app.get('port') }",
    )
    repo.write("use.mjs", "import { get } from './application.js'; export function use() { return get('port') }")
    repo.commit("declare a local alias of the CommonJS export object")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    for path in ("use.js", "use.mjs"):
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{path}:use:Function")
        assert {call.target_id for call in calls} == {"application.js:app.get:Function"}


def test_relinking_exports_adds_members_to_the_exported_function(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("factory.js", "function create() {}\nexports = module.exports = create;\nexports.json = function () { return 1; };\n")
    repo.write("use.js", "const create = require('./factory'); function use() { create(); return create.json() }")
    repo.write("use.mjs", "import create, { json } from './factory.js'; export function use() { create(); return json() }")
    repo.commit("relink exports to the CommonJS function")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    for path in ("use.js", "use.mjs"):
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{path}:use:Function")
        assert {call.target_id for call in calls} == {"factory.js:create:Function", "factory.js:json:Function"}


@pytest.mark.parametrize("function", ("function f() {}", "const f = () => {};"))
def test_a_held_commonjs_member_retains_the_existing_call_target(tmp_path, function):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("factory.js", f"{function}\nfunction api() {{}}\napi.f = f;\nmodule.exports = api;\n")
    repo.write("use.js", "const lib = require('./factory'); const go = lib.f; function use() { return go() }")
    repo.commit("call a member under a local name")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert any(call.target_id == "factory.js:f:Function" and call.confidence == 1.0 for call in calls)


@pytest.mark.parametrize(("imported", "local"), (("f", "f"), ("f: original", "original")))
def test_an_import_installed_on_a_commonjs_object_keeps_its_import_resolution(tmp_path, imported, local):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("source.js", "function f() {}\nmodule.exports = { f };\n")
    repo.write("library.js", f"const {{ {imported} }} = require('./source');\nconst api = {{}};\napi.f = {local};\nmodule.exports = api;\n")
    repo.write("use.js", "const lib = require('./library'); function use() { return lib.f() }")
    repo.commit("install an imported function on the exported object")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert any(call.target_id == "source.js:f:Function" and call.confidence == 1.0 for call in calls)


@pytest.mark.parametrize(
    ("export", "call"),
    (
        ("module.exports = before; module.exports.default = after;", "lib.default()"),
        ("module.exports = require('./base'); module.exports.f = after;", "lib.f()"),
        ("const api = require('./base'); api.f = after; module.exports = api;", "lib.f()"),
        ("const api = require('./base'); Object.assign(api, { f: after }); module.exports = api;", "lib.f()"),
        ("const api = require('./base'); const alias = api; alias.f = after; module.exports = api;", "lib.f()"),
    ),
)
def test_commonjs_property_write_replaces_the_value_seen_by_require(tmp_path, export, call):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("base.js", "exports.f = function before() {};")
    repo.write("library.js", "function before() {}\nfunction after() {}\n" + export)
    repo.write("use.js", f"const lib = require('./library'); function use() {{ return {call} }}")
    repo.commit("write a member on a CommonJS export")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    call_targets = {edge.target_id for edge in graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")}
    forwarded = graph.get_edges(edge_type=EdgeType.REFERENCES, source_id="library.js:f:Function")
    if forwarded and {edge.target_id for edge in forwarded} == {"library.js:after:Function"}:
        call_targets.discard("library.js:f:Function")
    assert call_targets == {"library.js:after:Function"}


@pytest.mark.parametrize(
    "write",
    (
        "if (process.env.CHANGE) exports.f = alternate;",
        "try { exports.f = alternate; } catch (error) {}",
        "function change() { exports.f = alternate; }",
    ),
)
def test_commonjs_member_can_change_at_runtime(tmp_path, write):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("library.js", f"function initial() {{}}\nfunction alternate() {{}}\nexports.f = initial;\n{write}")
    repo.write("use.js", "const lib = require('./library'); function use() { return lib.f() }")
    repo.commit("conditionally change a CommonJS member")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {edge.target_id for edge in calls} == {"library.js:initial:Function", "library.js:alternate:Function"}
    assert all(0 < edge.confidence < 0.7 for edge in calls)


@pytest.mark.parametrize(
    ("writes", "member", "targets"),
    (
        ("exports.f = a; { exports.f = b; }", True, {"b"}),
        ("exports.f = a; exports.f &&= b;", True, {"b"}),
        ("exports.f = a; if (flag) return; exports.f = b;", True, {"a", "b"}),
        ("module.exports = { f: a }; if (flag) module.exports = { f: b };", True, {"a", "b"}),
        ("module.exports = { f: a }; if (flag) Object.assign(module.exports, { f: b });", True, {"a", "b"}),
        ("exports.f = a; if (flag) globalThis.Object.assign(exports, { f: b });", True, {"a", "b"}),
        ("exports.f = a; if (flag) Object.defineProperty(exports, 'f', { value: b });", True, {"a", "b"}),
        ("exports.f = a; if (flag) Object.defineProperty(exports, 'f', { get: () => b });", True, {"a", "b"}),
        ("exports.f = a; if (flag) Object.defineProperties(exports, { f: { value: b } });", True, {"a", "b"}),
        ("exports.f = f; if (flag) exports.f = b;", True, {"f", "b"}),
        ("module.exports = { f }; if (flag) module.exports.f = b;", True, {"f", "b"}),
        ("const api = { f: a }; module.exports = api; if (flag) api.f = b;", True, {"a", "b"}),
        ("const api = { f: a }; if (flag) api.f = b; module.exports = api;", True, {"a", "b"}),
        ("const api = { f: a }; module.exports = api; if (flag) Object.assign(api, { f: b });", True, {"a", "b"}),
        ("const api = {}; api.f = b; if (flag) module.exports = api; else module.exports = { f: a };", True, {"a", "b"}),
        (
            "class M { static f() {} } if (flag) M.f = b; if (process.env.KIND) module.exports = M; else module.exports = {};",
            True,
            {"M.f", "b"},
        ),
        ("const Object = { assign() {} }; exports.f = a; Object.assign(exports, { f: b });", True, {"a"}),
        ("exports.f = a; module.exports ||= { f: b };", True, {"a"}),
        ("exports.f = a; module.exports ??= { f: b };", True, {"a"}),
        ("exports.f = a; module.exports &&= { f: b };", True, {"b"}),
        ("exports.f = module.exports = b;", True, set()),
        ("module.exports.f = module.exports = b;", True, set()),
        ("module.exports = { f: a }; if (flag) exports.f = b;", True, {"a"}),
        ("if (flag) exports.f = a; exports.f = b;", True, {"b"}),
        ("module.exports = a; { module.exports = b; }", False, {"b"}),
        ("module.exports = a; if (flag) return; module.exports = b;", False, {"a", "b"}),
        ("module.exports = a; try { if (flag) throw 1; module.exports = b; } catch {}", False, {"a", "b"}),
    ),
)
def test_commonjs_exports_follow_execution_paths(tmp_path, writes, member, targets):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write(
        "library.js",
        "function a() { return 'a'; }\nfunction b() { return 'b'; }\nfunction f() { return 'f'; }\nconst flag = process.env.CHANGE;\n"
        + writes,
    )
    calls = (
        (
            ("const lib = require('./library');", "lib.f()"),
            ("const { f } = require('./library');", "f()"),
            ("", "require('./library').f()"),
            ("const lib = require('./library'); const f = lib.f;", "f()"),
        )
        if member
        else (
            ("const lib = require('./library');", "lib()"),
            ("", "require('./library')()"),
        )
    )
    for i, (imports, call) in enumerate(calls):
        repo.write(f"use{i}.js", f"{imports}\nfunction use() {{ return {call}; }}")
    repo.commit("CommonJS export paths")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    for i in range(len(calls)):
        edges = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"use{i}.js:use:Function")
        actual = {}
        for edge in edges:
            symbol = graph.get_node(edge.target_id)
            body = ((symbol.metadata or {}).get(MEMBER_BODY) if symbol is not None else None) or edge.target_id
            name = body.split(":")[1]
            actual[name] = max(actual.get(name, 0), edge.confidence)
        assert set(actual) == targets, (i, actual)
        assert all((confidence > 0.7) == (len(targets) == 1) for confidence in actual.values())


@pytest.mark.parametrize(
    ("export", "expected"),
    (
        ("module.exports = { f: real };", "library.js:real:Function"),
        ("class Api { f() {} } module.exports = new Api();", "library.js:Api.f:Method"),
        ("function make() { return { f: real }; } module.exports = make();", "library.js:real:Function"),
        ("module.exports = {};", None),
        ("exports.other = real;", None),
    ),
)
def test_a_commonjs_reexport_keeps_private_names_private(tmp_path, export, expected):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-reexports"}')
    repo.write("library.js", "function f() {}\nfunction real() {}\n" + export)
    repo.write("pass.js", "module.exports = require('./library');")
    repo.write("forward.js", "const exported = require('./pass'); module.exports = exported;")
    for name in ("library", "pass", "forward"):
        repo.write(f"use-{name}.js", f"const lib = require('./{name}'); function use() {{ return lib.f() }}")
        repo.write(f"use-{name}.ts", f"import lib = require('./{name}'); export function use() {{ return lib.f() }}")
    repo.commit("read an exported property through require")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    for name in ("library", "pass", "forward"):
        for extension in ("js", "ts"):
            calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"use-{name}.{extension}:use:Function")
            actual = {edge.target_id for edge in calls}
            assert "library.js:f:Function" not in actual, (name, extension, actual)
            if expected is not None:
                assert expected in actual, (name, extension, actual)
            else:
                assert not actual, (name, extension, actual)


@pytest.mark.parametrize(
    "guard",
    (
        "{}",
        "if (typeof module === 'object' && module.exports) {{ {} }}",
        "if (typeof window === 'undefined') {{ {} }}",
        "(function () {{ {} }}).call(this);",
        "if (process.env.NOT_INSTALLED) throw new Error('unavailable'); {}",
    ),
)
def test_a_guard_without_a_second_export_keeps_the_call_targets(tmp_path, guard):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"guarded-commonjs"}')
    repo.write(
        "library.js",
        "function f() {}\nclass K { go() {} }\nconst api = { f, K };\n" + guard.format("module.exports = api;"),
    )
    repo.write("use.js", "const { f, K } = require('./library'); function use() { f(); return new K().go(); }")
    repo.write("use.mjs", "import { f, K } from './library.js'; export function use() { f(); return new K().go(); }")
    repo.commit("require the members of a guarded CommonJS export")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    for extension in ("js", "mjs"):
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"use.{extension}:use:Function")
        assert {"library.js:f:Function", "library.js:K.go:Method"} <= {edge.target_id for edge in calls if edge.confidence >= 0.7}


@pytest.mark.parametrize("export", ("exports.K = K;", "module.exports = { K };"))
@pytest.mark.parametrize(
    "write",
    (
        "var wrap = function (_, target) { return target; };\nK = wrap([], K);\n",
        "function other(K) { K = 1; return K; }\n",
        "function reset() { K = null; }\n",
        "function late() { K = wrap(K); }\n",
        "if (process.env.CHANGE) K = null;\n",
    ),
)
def test_an_exported_class_keeps_its_binding_without_a_known_replacement(tmp_path, export, write):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"wrapped-commonjs-class"}')
    repo.write(
        "library.js",
        "class K { run() {} static make() {} }\n" + write + export,
    )
    repo.write(
        "use.js",
        "const { K } = require('./library');\nclass M extends K {}\nfunction use() { new K().run(); K.make(); new M().run(); }",
    )
    repo.commit("export a class through its assigned name")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {"library.js:K.run:Method", "library.js:K.make:Method"} <= {edge.target_id for edge in calls if edge.confidence >= 0.7}


def test_a_commonjs_class_keeps_its_local_static_call_and_possible_replacement(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-static-replacement"}')
    repo.write(
        "library.js",
        "class M { static debug() {} static make() { M.debug(); } }\nif (process.env.CHANGE) M.debug = () => 2;\nmodule.exports = M;",
    )
    repo.commit("a conditional static method replacement")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="library.js:M.make:Method")
    assert {edge.target_id: edge.confidence for edge in calls} == {
        "library.js:M.debug:Method": 1.0,
        "library.js:M.debug#2:Function": 0.6,
    }


def test_named_require_does_not_resolve_an_ambiguous_block_binding(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-block-binding"}')
    repo.write(
        "library.js",
        "var f = () => 1; { function f() { return 2; } }\nexports.run = f; exports.default = f;",
    )
    for name, binding in (("named", "run"), ("default", "default: run")):
        repo.write(f"{name}.js", f"const {{ {binding} }} = require('./library'); function use() {{ return run(); }}")
    repo.commit("take apart exports that mention a block function binding")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    for name in ("named", "default"):
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{name}.js:use:Function")
        assert not any(edge.confidence >= 0.7 for edge in calls)


def test_a_named_require_does_not_restore_a_reassigned_base_class(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-base-binding"}')
    repo.write(
        "library.js",
        "class Base { run() { return 1; } }\nBase = class { run() { return 2; } };\nclass Child extends Base {}\nexports.Child = Child;",
    )
    repo.write("use.js", "const { Child } = require('./library'); function use() { return new Child().run(); }")
    repo.commit("require a class whose heritage binding was reassigned")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert not any(edge.target_id == "library.js:Base.run:Method" for edge in calls)


def test_readable_commonjs_member_can_survive_an_unknown_spread(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("library.js", "function installed() {}\nconst rest = require('path');\nmodule.exports = { f: installed, ...rest };")
    repo.write("use.js", "const lib = require('./library'); function use() { return lib.f() }")
    repo.commit("spread an object with unreadable members")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {edge.target_id for edge in calls} == {"library.js:installed:Function"}
    assert all(0 < edge.confidence < 0.7 for edge in calls)


def test_commonjs_spreads_visit_only_the_objects_that_can_supply_each_name(tmp_path, monkeypatch):
    count = 48
    definitions = "".join(f"function f{i}() {{ return {i}; }}\nconst part{i} = {{ f{i} }};\n" for i in range(count))
    spreads = ", ".join(f"...part{i}" for i in range(count))
    uses = "".join(f"function use{i}() {{ return lib.f{i}(); }}\n" for i in range(count))
    visits = []
    original = TsCallTracer.copied_commonjs_property

    def copied_property(tracer, module, source, name):
        if source is not None and source.type == "identifier" and (source.text or b"").startswith(b"part"):
            visits.append((source.start_byte, name))
        return original(tracer, module, source, name)

    monkeypatch.setattr(TsCallTracer, "copied_commonjs_property", copied_property)
    graph = build_graph(
        tmp_path,
        {
            "lib.js": definitions + f"module.exports = {{ {spreads} }};",
            "use.js": "const lib = require('./lib');\n" + uses,
        },
    )
    for i in range(count):
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"use.js:use{i}:Function")
        assert {_body(graph, edge.target_id) for edge in calls} == {f"lib.js:f{i}:Function"}
    assert len(set(visits)) == count


def test_a_commonjs_loader_binding_can_be_reassigned_before_a_type_check(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write(
        "library.js",
        "function f() {}\nfunction other() {}\nexports.f = f;\nexports = f;\n"
        "if (typeof exports === 'object') module.exports = { f: other };\n",
    )
    repo.write("use.js", "const lib = require('./library'); function use() { return lib.f() }")
    repo.commit("reassign the loader's exports alias")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {edge.target_id for edge in calls if edge.confidence > 0.6} == {"library.js:f:Function"}


def test_typescript_commonjs_default_import_follows_the_emitted_interop_mode(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write(
        "library.js",
        "class Full { open() {} }\nclass Partial { open() {} }\n"
        "function whole() { return new Full(); }\nfunction property() { return new Partial(); }\n"
        "module.exports = whole; module.exports.default = property;",
    )
    repo.write(
        "use.ts",
        "import def, { default as named } from './library';\nimport * as ns from './library';\n"
        "export function fromDefault() { def().open(); }\nexport function fromNamed() { named().open(); }\n"
        "export function fromNamespace() { ns.default().open(); }\n",
    )
    for index in range(8):
        repo.write(f"other{index}.ts", f"export const other{index} = {index};")
    db = tmp_path / "updated" / "graph.db"
    for step, (interop, target) in enumerate(((None, "property"), (True, "whole"), (False, "property"), (True, "whole"))):
        if interop is not None:
            repo.write("tsconfig.json", json.dumps({"compilerOptions": {"module": "commonjs", "esModuleInterop": interop}}))
        repo.commit(f"set esModuleInterop to {interop}")
        build(repo.path, db, incremental=step > 0)
        graph = load_graph(db)
        receiver = "Full" if interop else "Partial"
        for caller in ("fromDefault", "fromNamed", "fromNamespace"):
            calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"use.ts:{caller}:Function")
            assert {edge.target_id for edge in calls} == {f"library.js:{target}:Function", f"library.js:{receiver}.open:Method"}
        if step:
            fresh = tmp_path / f"fresh-{step}" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert not (difference := stored_db_diff(db, fresh)), difference


@pytest.mark.parametrize(
    "use",
    (
        "function use() { return require('./library').f() }",
        "function use() { const lib = require('./library'); return lib.f() }",
        "function use() { const { f } = require('./library'); return f() }",
        "const held = require('./library').f; function use() { return held() }",
    ),
)
def test_require_reads_the_member_of_the_value_it_loads(tmp_path, use):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("library.js", "function f() {}\nclass Api { f() {} }\nmodule.exports = new Api();")
    repo.write("use.js", use)
    repo.commit("a private function shares an exported method's name")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = load_graph(db).get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {call.target_id for call in calls} == {"library.js:Api.f:Method"}


@pytest.mark.parametrize(
    ("declaration", "kind"),
    (
        ("function item() {}", "Function"),
        ("const item = () => 1;", "Function"),
        ("class item {}", "Class"),
        ("const item = { name: 'box' };", "Constant"),
        ("const item = [1, 2];", "Constant"),
        ("function item() {}\nitem.mount = function () {};", "Function"),
    ),
)
def test_passing_a_whole_commonjs_import_references_its_value(tmp_path, declaration, kind):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"commonjs-exports"}')
    repo.write("library.js", f"{declaration}\nmodule.exports = item;")
    uses = {
        "pass": "take(item)",
        "give": "item",
        "wrap": "{ item }",
        "keyed": "{ value: item }",
        "list": "[item]",
        "compare": "item === other",
    }
    callers = "\n".join(f"function {caller}(other) {{ return {expression}; }}" for caller, expression in uses.items())
    repo.write("use.js", "const item = require('./library');\nfunction take(value) { return value; }\n" + callers)
    repo.commit("pass on the whole CommonJS import")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    target = f"library.js:item:{kind}"
    for caller in uses:
        references = graph.get_edges(edge_type=EdgeType.REFERENCES, source_id=f"use.js:{caller}:Function")
        assert target in {edge.target_id for edge in references}


@pytest.mark.parametrize(
    ("key", "target"),
    (("'f'", "f"), ('"on-end"', "onEnd"), ("['f']", "f"), ("[key]", None)),
)
def test_destructuring_default_uses_the_property_key(tmp_path, key, target):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"property-keys"}',
            "lib.js": "function f() {}\nfunction onEnd() {}\nmodule.exports = { f, 'on-end': onEnd };",
            "use.js": "const lib = require('./lib');\nfunction fallback() {}\n"
            f"function use(key) {{ const {{ {key}: run = fallback }} = lib; run(); }}",
        },
    )
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    if target:
        expected = f"lib.js:{target}:Function"
        resolved = {_body(graph, edge.target_id): edge.confidence for edge in calls}
        assert expected in resolved
        assert all(symbol == expected or confidence < 0.8 for symbol, confidence in resolved.items())
    else:
        assert not calls


def test_an_imported_object_member_use_does_not_read_its_siblings(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"schema-members"}',
            "schema.js": """function assertSeverity() {}
function mergeOptions() {}
const rules = { validate() { assertSeverity(); } };
const languageOptions = { merge: mergeOptions };
const schema = { rules, languageOptions };
module.exports = { schema, assertSeverity };
""",
            "user.js": """const { schema } = require('./schema');
function consume(value) { return value; }
function use() {
    consume(schema);
    schema.languageOptions.merge();
    return schema.languageOptions.merge;
}
module.exports = { use };
""",
        },
    )
    source = "user.js:use:Function"
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=source)
    references = graph.get_edges(edge_type=EdgeType.REFERENCES, source_id=source)

    def lines(edges, name):
        return {
            line
            for edge in edges
            if edge.target_id == f"schema.js:{name}:Function"
            for line, _, _ in sure_places(edge.confidence, places_of(edge.metadata))
        }

    assert lines(calls, "mergeOptions") == {5}
    assert lines(references, "assertSeverity") == {4}
    assert 6 in lines(references, "mergeOptions")


def test_a_quoted_require_key_binds_the_export(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"property-keys"}',
            "lib.js": "function f() {}\nmodule.exports = { f };",
            "use.js": "const { 'f': h } = require('./lib');\nfunction use() { h(); }",
        },
    )
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {edge.target_id for edge in calls} == {"lib.js:f:Function"}


def test_a_quoted_outer_destructuring_key_preserves_the_getter(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"property-keys"}',
            "lib.js": "class Box { get x() { return 1; } }\nconst a = new Box();\nmodule.exports = { a };",
            "use.js": "const lib = require('./lib');\nfunction g() {}\nfunction use() { const { 'a': { x = g } } = lib; return x; }",
        },
    )
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {edge.target_id for edge in calls} == {"lib.js:Box.x:Method"}


@pytest.mark.parametrize("write", ["K ||= Other;", "K ??= Other;", "if (!K) K = Other;", "K = K || Other;"])
@pytest.mark.parametrize(
    "export",
    [
        pytest.param("module.exports = { K };", id="literal"),
        pytest.param("const api = {}; api.K = K; module.exports = api;", id="named"),
        pytest.param("const api = {}; api['K'] = K; module.exports = api;", id="quoted"),
        pytest.param("const api = module.exports = {}; api.K = K;", id="shared"),
    ],
)
def test_a_proven_commonjs_class_skips_an_unreachable_guarded_replacement(tmp_path, write, export):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"class-options"}',
            "lib.js": "let K = class { go() {} static inspect() {} };\n"
            f"class Other {{ go() {{}} static inspect() {{}} }}\n{write}\n{export}",
            "use.js": """const lib = require('./lib');
const { K } = require('./lib');
const Saved = lib.K;
function use() { new lib.K().go(); lib.K.inspect(); }
function viaDestructuring() { new K().go(); K.inspect(); }
function viaSavedName() { new Saved().go(); Saved.inspect(); }
""",
        },
    )
    expected = {
        "lib.js:K:Class": 1.0,
        "lib.js:K.go:Method": 0.8,
        "lib.js:K.inspect:Method": 1.0,
    }
    for function in ("use", "viaDestructuring", "viaSavedName"):
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"use.js:{function}:Function")
        assert {edge.target_id: edge.confidence for edge in calls} == expected, function


def test_editing_a_constructor_guard_keeps_fresh_and_incremental_calls_equal(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"constructor-guard"}')
    repo.write("use.js", "const { K } = require('./lib'); function use() { return new K().go(); }")
    for index in range(8):
        repo.write(f"other{index}.js", f"export function other{index}() {{ return {index} }}")
    db = tmp_path / "updated" / "graph.db"
    definition = "let K = class { go() {} };\nclass Other { go() {} }\n"
    for edit, write in enumerate(("if (process.env.REPLACE) K = Other;", "if (!K) K = Other;")):
        repo.write("lib.js", definition + write + "\nmodule.exports = { K };")
        repo.commit(f"constructor choice {edit}")
        args = ["build", "--repo", str(repo.path), "--db", str(db), "--json"]
        result = CliRunner().invoke(cli, args + (["--incremental"] if edit else []))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["mode"] == ("incremental" if edit else "full")
        graph = load_graph(db)
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
        expected = {"lib.js:K:Class": 1.0, "lib.js:K.go:Method": 0.8}
        if not edit:
            expected.update({"lib.js:Other:Class": 0.6, "lib.js:Other.go:Method": 0.6})
        assert {edge.target_id: edge.confidence for edge in calls} == expected
        if edit:
            fresh = tmp_path / "fresh" / "graph.db"
            build(repo.path, fresh, incremental=False)
            assert not (difference := stored_db_diff(db, fresh)), difference


@pytest.mark.parametrize("binding", ["const { K } = require('./lib');", "const lib = require('./lib'); const K = lib.K;"])
def test_an_imported_class_alias_keeps_the_other_possible_constructors(tmp_path, binding):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"class-options"}',
            "lib.js": "let K = class { go() {} };\nclass Other { go() {} }\nif (process.env.REPLACE) K = Other;\nmodule.exports = { K };",
            "use.js": binding + "\nfunction use() { new K().go(); }",
        },
    )
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="use.js:use:Function")
    assert {edge.target_id: edge.confidence for edge in calls} == {
        "lib.js:K:Class": 1.0,
        "lib.js:K.go:Method": 0.8,
        "lib.js:Other:Class": 0.6,
        "lib.js:Other.go:Method": 0.6,
    }
