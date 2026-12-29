"""JavaScript member installations follow the receiver and own their callable bodies."""

import json

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.constants import MAY_RUN, MEMBER_DEPENDENCY, MEMBER_INSTALLATIONS, EdgeType
from code_intel.graph import places_of, sure_places
from code_intel.graph_diff import diff_graphs, load_graph
from code_intel.tests.differential import Repo, build
from code_intel.tests.graph_fixture import build_graph
from pipeline import ts_parser


@pytest.mark.parametrize(
    ("source", "receiver", "member", "line"),
    [
        (
            "class Base { static set run(value) {} }\nclass Holder extends Base {}\nHolder.run = function () {};",
            "Holder:Class",
            "Holder.run:Function",
            3,
        ),
        ("function Holder() {}\nHolder.run = function () {};", "Holder:Function", "Holder.run:Function", 2),
        ("export const holder = {};\nholder.run = function () {};", "holder:Constant", "holder.run:Function", 2),
        ("class Holder {}\nHolder.prototype['run'] = function () {};", "Holder:Class", "Holder.prototype.run:Function", 2),
        ("class Holder {}\nHolder.run = function () {};\nmodule.exports = Holder;", "Holder:Class", "Holder.run:Function", 2),
    ],
)
def test_member_installations_keep_the_use_of_the_receiver(tmp_path, source, receiver, member, line):
    graph = build_graph(tmp_path, {"package.json": '{"name":"members"}', "lib.js": source})
    references = {
        edge.target_id
        for edge in graph.get_edges(edge_type=EdgeType.REFERENCES)
        if edge.source_id == "lib.js:lib.js:File"
        and any(at == line and confidence == 1.0 for at, _, confidence in sure_places(edge.confidence, places_of(edge.metadata)))
    }
    assert {f"lib.js:{receiver}", f"lib.js:{member}"} <= references
    if line == 3:
        assert any(
            edge.source_id == "lib.js:lib.js:File"
            and edge.target_id.startswith("lib.js:Base.run")
            and any(at == line for at, _, _ in sure_places(edge.confidence, places_of(edge.metadata)))
            for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        )


@pytest.mark.parametrize("reverse", [False, True])
def test_member_installations_use_the_binding_at_the_assignment(tmp_path, monkeypatch, reverse):
    if reverse:
        original = ts_parser.found_in

        def reversed_captures(*args, **kwargs):
            return {kind: items[::-1] for kind, items in original(*args, **kwargs).items()}

        monkeypatch.setattr(ts_parser, "found_in", reversed_captures)
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": """function install(obj, key, fn) { return false; }
function install(obj, key, fn) { Object.defineProperty(obj, key, { value: fn }); }
install(exports, "first", () => 1);
function hidden(install) { install(exports, "shadow", () => 2); }
var install = function () {};
install(exports, "second", () => 3);
function assignable(obj, key, fn) { Object.defineProperty(obj, key, { value: fn }); }
assignable(exports, "before", () => 4);
assignable = () => {};
assignable(exports, "after", () => 5);
function chosen() { return 6; }
function chosen() { return 7; }
exports.direct = chosen;
""",
        },
    )
    installed = {write[2]: node for node in graph.iter_nodes() for write in (node.metadata or {}).get(MEMBER_INSTALLATIONS, ()) if write[2]}
    assert set(installed) == {"first", "before", "direct"}, installed
    body_id = (installed["direct"].metadata or {})[ts_parser.MEMBER_BODY]
    body = graph.get_node(body_id.removeprefix("frontend/"))
    assert body is not None and body.start_line == 12


def test_repeated_util_inherits_keeps_both_parents_possible(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": """const util = require('node:util');
function Base() {}
function Other() {}
function Child() {}
Base.prototype.open = () => 1;
Other.prototype.open = () => 2;
util.inherits(Child, Base);
util.inherits(Child, Other);
export function use() { return new Child().open(); }
""",
        },
    )
    calls = {
        (edge.target_id, edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "lib.js:use:Function" and edge.target_id.endswith(".open:Function")
    }
    assert calls == {("lib.js:Base.prototype.open:Function", MAY_RUN), ("lib.js:Other.prototype.open:Function", MAY_RUN)}


@pytest.mark.parametrize(
    "writes",
    [
        "var f = function () { return right() };\nfunction f() { return wrong() }\nEXPORT",
        "function f() { return right() }\nEXPORT\nvar f = function () { return wrong() };",
    ],
)
@pytest.mark.parametrize(
    "publish,use",
    [
        ("exports.run = f;", "lib.run()"),
        ("const api = {}; api.run = f; module.exports = api;", "lib.run()"),
        ("function Lib() {} Lib.prototype.run = f; module.exports = new Lib();", "lib.run()"),
        ("const api = {}; api.tool = { run: f }; module.exports = api;", "lib.tool.run()"),
        ("const api = {}; Object.assign(api, { run: f }); module.exports = api;", "lib.run()"),
        (
            "const api = {}; function put(o, key, v) { Object.defineProperty(o, key, { value: v }) } put(api, 'run', f); module.exports = api;",
            "lib.run()",
        ),
    ],
)
def test_a_shared_declaration_id_never_gives_only_the_wrong_body(tmp_path, writes, publish, use):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "function right() {}\nfunction wrong() {}\n" + writes.replace("EXPORT", publish),
            "use.js": f"const lib = require('./lib');\nexport function page() {{ return {use}; }}\n",
        },
    )
    links = {}
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        links.setdefault(edge.source_id, set()).add(edge.target_id)
    invoked = {target for body in links.get("use.js:page:Function", ()) for target in links.get(body, ())}
    assert "lib.js:wrong:Function" not in invoked or "lib.js:right:Function" in invoked


@pytest.mark.parametrize(
    "export",
    [
        "module.exports = new K();",
        "class Child extends K {} class Grandchild extends Child {} module.exports = new Grandchild();",
        "function mix(Base) { return class extends Base {}; } class Child extends mix(K) {} module.exports = new Child();",
        "function make(K) { class Child extends K {} return new Child(); } module.exports = make(class { run() { return 3; } });",
    ],
)
def test_commonjs_lookup_does_not_pin_a_class_with_a_changed_binding(tmp_path, export):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "let K = class { run() { return 1; } }; K = class { run() { return 2; } }; " + export,
            "use.js": "const lib = require('./lib'); export function read() { return lib.run(); }",
        },
    )
    assert not any(
        edge.source_id == "use.js:read:Function" and edge.target_id.endswith(".run:Method")
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
    )


@pytest.mark.parametrize(
    "whole,named",
    [
        ("exports.default = main;", "exports"),
        ("module.exports = function mainExport() {};", "module.exports"),
    ],
)
def test_commonjs_default_or_callable_export_keeps_named_members_visible(tmp_path, whole, named):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "function main() {}\nfunction f() {}\nclass K { go() {} static make() {} }\n"
            + whole
            + f"\n{named}.K = K;\n{named}.f = f;",
            "use.js": "const m = require('./lib');\n"
            "class Derived extends m.K {}\n"
            "const { f: moduleTake } = m;\n"
            "export function page() { const k = new m.K(); k.go(); m.K.make(); const go = m.f; go(); }\n"
            "export function byPattern() { const { f: take } = m; take(); }\n"
            "export function byModulePattern() { moduleTake(); }",
        },
    )
    calls = {
        edge.target_id: edge.confidence for edge in graph.get_edges(edge_type=EdgeType.CALLS) if edge.source_id == "use.js:page:Function"
    }
    assert calls == {"lib.js:K:Class": 1.0, "lib.js:K.go:Method": 0.8, "lib.js:K.make:Method": 1.0, "lib.js:f:Function": 0.8}
    pattern_callers = {
        edge.source_id
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id == "lib.js:f:Function" and edge.confidence == 0.8
    }
    assert {"use.js:byPattern:Function", "use.js:byModulePattern:Function"} <= pattern_callers
    assert any(
        (edge.source_id, edge.target_id) == ("use.js:Derived:Class", "lib.js:K:Class")
        for edge in graph.get_edges(edge_type=EdgeType.EXTENDS)
    )


def test_commonjs_destructuring_with_default_builds_when_the_whole_export_is_unknown(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "function f() {}\nconst primary = globalThis.makeExport();\nmodule.exports = primary;\nmodule.exports.f = f;\n",
            "use.js": "const m = require('./lib');\nfunction fallback() {}\n"
            "const { f: take = fallback } = m;\nexport function page() { take(); }",
        },
    )
    assert graph.get_node("use.js:page:Function") is not None


@pytest.mark.parametrize("binding", ["const { f } = m;", "let f; ({ f } = m);"])
def test_commonjs_local_destructuring_reads_names_beside_an_unknown_whole_export(tmp_path, binding):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "function f() {}\nclass K { go() {} static make() {} }\n"
            "const whole = require('pkg')();\nmodule.exports = whole;\nmodule.exports.f = f;\nmodule.exports.K = K;\n",
            "use.js": "const m = require('./lib');\nclass Other {}\n"
            f"export function page() {{ {binding} const {{ K = Other }} = m; f(); new K().go(); K.make(); }}",
        },
    )
    calls = {
        edge.target_id: edge.confidence for edge in graph.get_edges(edge_type=EdgeType.CALLS) if edge.source_id == "use.js:page:Function"
    }
    assert calls == {"lib.js:f:Function": 0.8, "lib.js:K:Class": 1.0, "lib.js:K.go:Method": 0.8, "lib.js:K.make:Method": 1.0}


def test_commonjs_destructuring_uses_the_default_for_a_member_missing_from_the_whole_export(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "function f() {}\nexports.f = f;\nconst whole = {};\nmodule.exports = whole;\n",
            "use.js": "const m = require('./lib');\nfunction fallback() {}\nconst { f = fallback } = m;\nexport function page() { f(); }",
        },
    )
    calls = {
        edge.target_id: edge.confidence for edge in graph.get_edges(edge_type=EdgeType.CALLS) if edge.source_id == "use.js:page:Function"
    }
    assert calls == {"use.js:fallback:Function": 0.8}


@pytest.mark.parametrize(
    "binding",
    [
        "let api = require('./lib'); api = replacement;",
        "const { api } = require('./bridge.mjs');",
    ],
)
@pytest.mark.parametrize("whole", ["function parse() {}\nmodule.exports = parse;", "module.exports = function parse() {};"])
def test_commonjs_call_projects_only_a_known_whole_require_value(tmp_path, binding, whole):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": whole,
            "bridge.mjs": "export * as api from './lib.js';",
            "use.js": "function replacement() {}\n"
            + binding
            + "\nfunction notParse() { const alias = api; alias(); }"
            + "\nconst parse = require('./lib'); function doesParse() { const alias = parse; alias(); }",
        },
    )
    callers = {
        edge.source_id
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id in ("lib.js:parse:Function", "lib.js:module.exports.default:Function") and edge.confidence > MAY_RUN
    }
    assert "use.js:doesParse:Function" in callers
    assert "use.js:notParse:Function" not in callers


def test_commonjs_whole_class_can_supply_a_mixin_base(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "base.js": "class Base { work() {} }\nmodule.exports = Base;",
            "use.js": "const Base = require('./base');\n"
            "function mix(Parent) { return class extends Parent {}; }\n"
            "const Child = mix(Base);\nfunction run() { new Child().work(); }",
        },
    )
    assert any(
        edge.source_id == "use.js:run:Function" and edge.target_id == "base.js:Base.work:Method" and edge.confidence > MAY_RUN
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
    )


@pytest.mark.parametrize("imp", ["./lib", "./other"])
@pytest.mark.parametrize("whole", ["process.env.PICK ? prior : {}", "Object.create(prior)"])
def test_commonjs_whole_export_can_revisit_its_module(tmp_path, imp, whole):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": f"const prior = require('{imp}');\nfunction f() {{}}\nmodule.exports = {whole};",
            "other.js": "const prior = require('./lib');\nmodule.exports = prior;",
            "use.js": "const lib = require('./lib');\nfunction run() { lib.f(); lib.missing(); }",
        },
    )
    assert graph.get_node("use.js:run:Function") is not None


def test_commonjs_uncertain_whole_write_keeps_the_declared_answer(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "function f() {}\nconst api = { f };\nif (false) api.f = function other() {};\nmodule.exports = api;",
            "use.js": "const lib = require('./lib');\nfunction run() { const fn = lib.f; fn(); }",
        },
    )
    assert any(
        edge.source_id == "use.js:run:Function" and edge.target_id == "lib.js:f:Function" and edge.confidence > MAY_RUN
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
    )


@pytest.mark.parametrize("whole", ["process.env.PICK ? {} : { K, f }", "globalThis.PICK || { K, f }"])
def test_commonjs_choice_with_only_the_declared_names_keeps_their_calls(tmp_path, whole):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": f"class K {{ static of() {{}} }}\nfunction f() {{}}\nmodule.exports = {whole};",
            "use.js": "const lib = require('./lib');\nfunction run() { lib.K.of(); const { f } = lib; f(); }",
        },
    )
    targets = {
        (edge.target_id, edge.confidence) for edge in graph.get_edges(edge_type=EdgeType.CALLS) if edge.source_id == "use.js:run:Function"
    }
    assert {("lib.js:K.of:Method", 1.0), ("lib.js:f:Function", 0.8)} <= targets


@pytest.mark.parametrize("write", ["K = __decorate([], K);", "K = K || Other;", "function set(value) { K = value; }"])
def test_a_javascript_class_keeps_its_links_when_a_write_is_unresolved(tmp_path, write):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "class Other {}\nlet K = class { run() { return 1 } };\n"
            "function __decorate(decorators, target) { for (const decorate of decorators) target = decorate(target); return target; }\n"
            f"{write}\nexport function page() {{ return new K().run(); }}\n",
        },
    )
    calls = {edge.target_id for edge in graph.get_edges(edge_type=EdgeType.CALLS) if edge.source_id == "lib.js:page:Function"}
    assert {"lib.js:K:Class", "lib.js:K.run:Method"} <= calls


@pytest.mark.parametrize(
    "source",
    [
        "class Model { static extend() { return class extends Model {} } } Model = Model.extend().extend(); module.exports = { Model };",
        "export let Model = class { static use() { return class extends Model {} } }; Model = Model.use().use();",
    ],
)
def test_build_finishes_when_a_reassigned_class_extends_itself_through_methods(tmp_path, source):
    graph = build_graph(tmp_path, {"package.json": '{"name":"members"}', "lib.js": source})
    assert graph.get_node("lib.js:Model:Class") is not None


@pytest.mark.parametrize(
    "directive,source",
    [
        ("", "var f = () => outer(); { function f() { return inner(); } } exports.run = f;"),
        ("", "var f = () => outer(); { f = () => outer(); function f() { return inner(); } } exports.run = f;"),
        ("", "var f = () => outer(); switch (1) { case 1: function f() { return inner(); } } exports.run = f;"),
        ("", "var f = () => outer(); { function f() { return inner(); } } module.exports = { run: f };"),
        ("", "var f = () => outer(); { function f() { return inner(); } } const api = { run: f }; module.exports = api;"),
        ("", "var f = () => outer(); { function f() { return inner(); } } const api = {}; api.run = f; module.exports = api;"),
        ("", "function make() { var f = () => outer(); { function f() { return inner(); } } return { run: f }; } module.exports = make();"),
        (
            "",
            "function make() { var f = () => outer(); { function f() { return inner(); } } "
            "const o = {}; o.run = f; return o; } module.exports = make();",
        ),
        ("'use strict'; ", "var f = () => outer(); { function f() { return inner(); } } exports.run = f;"),
    ],
)
def test_javascript_member_installation_leaves_block_function_collision_unresolved(tmp_path, directive, source):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": directive + "function outer() {} function inner() {} " + source,
            "use.js": "const lib = require('./lib'); export function page() { return lib.run(); }",
        },
    )
    calls = graph.get_edges(edge_type=EdgeType.CALLS)
    bodies = {edge.target_id for edge in calls if edge.source_id == "use.js:page:Function"}
    assert not {edge.target_id for edge in calls if edge.source_id in bodies} & {"lib.js:outer:Function", "lib.js:inner:Function"}


def test_javascript_assignments_keep_types_from_an_imported_typescript_module(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "store.ts": """export interface Tool { run(): number }
export class Base { tool!: Tool }
export function create(install: (api: object) => void): Base {
    const api = {};
    install(api);
    return api as Base;
}
""",
            "use.js": """import { Base, create } from './store';
export class Host extends Base {
    constructor() { super(); this.tool = { run: () => 1 }; }
    use() { return this.tool.run(); }
}
export function readFactory() {
    return create(api => { api.tool = { run: () => 1 }; }).tool.run();
}
""",
        },
    )
    calls = {
        (edge.source_id, edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id == "store.ts:Tool.run:Method"
    }
    assert {("use.js:Host.use:Method", 0.8), ("use.js:readFactory:Function", 0.8)} <= calls, calls


def test_member_body_and_callers_follow_the_installed_value(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write(
        "holder.js",
        """function help() { return 1 }
function Base() {}
const parent = Base.prototype;
parent.open = function original() { return help(); };
parent.again = function () { return this.open(); };
const util = require('node:util');
function Child() {}
util.inherits(Child, Base);
module.exports = Child;
""",
    )
    repo.write("use.js", "const Child = require('./holder');\nfunction use() { const box = new Child(); box.open(); box.again(); }\n")
    repo.commit("member installations")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    edges = {(edge.source_id, edge.target_id) for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS) if edge.confidence > MAY_RUN}
    member = "holder.js:parent.open:Function"
    assert ("use.js:use:Function", member) in edges
    assert ("holder.js:parent.again:Function", member) in edges
    assert (member, "holder.js:help:Function") in edges
    for command in ("callers", "impact"):
        result = CliRunner().invoke(cli, [command, "holder.js:parent.open", "--repo", str(repo.path), "--db", str(db), "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["symbol"]["id"] == member


def test_uncertain_writes_and_shadowed_exports_do_not_make_certain_calls(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write(
        "holder.js",
        """const box = {};
function use() { box.open(); box.change(); box.dynamic(); }
if (process.env.USE_OPEN) box.open = () => 1;
box.change = () => 2;
if (process.env.USE_OTHER) box.change = () => 3;
box[process.env.KEY] = () => 4;
function later() { module.exports.dormant = () => 5; }
function shadow(exports) { exports.shadowed = () => 6; }
exports.before = () => 7;
module.exports = {};
exports.detached = () => 8;
module.exports.active = () => 9;
""",
    )
    repo.write(
        "use.js",
        "const holder = require('./holder');\nfunction read() { holder.dormant(); holder.shadowed(); holder.before(); holder.detached(); holder.active(); }\n",
    )
    repo.commit("uncertain writes")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = list(load_graph(db).get_edges(edge_type=EdgeType.CALLS))
    selected = [edge for edge in calls if edge.source_id == "holder.js:use:Function" and edge.target_id.startswith("holder.js:box.")]
    assert all(edge.confidence == MAY_RUN for edge in selected)
    assert {edge.target_id for edge in selected} == {
        "holder.js:box.open:Function",
        "holder.js:box.change:Function",
        "holder.js:box.change#2:Function",
    }
    assert {edge.target_id for edge in calls if edge.source_id == "use.js:read:Function" and edge.confidence > MAY_RUN} == {
        "holder.js:active:Function"
    }


def test_incremental_commonjs_member_installation_and_removal(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write("use.js", "const holder = require('./holder');\nfunction use() { holder.go(); }\n")
    for index in range(8):
        repo.write(f"other{index}.js", f"function other{index}() {{ return {index}; }}\n")
    db = tmp_path / "updated" / "graph.db"
    for index, installed in enumerate((False, True, False)):
        repo.write("holder.js", "exports.go = () => 1;\n" if installed else "exports.other = 1;\n")
        repo.commit(str(index))
        command = ["build", "--repo", str(repo.path), "--db", str(db), "--json"]
        result = CliRunner().invoke(cli, command + (["--incremental"] if index else []))
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["mode"] == ("incremental" if index else "full"), result.output
        updated = load_graph(db)
        callers = {
            (edge.source_id, line)
            for edge in updated.get_edges(edge_type=EdgeType.CALLS)
            if edge.target_id == "holder.js:go:Function"
            for line, *_ in places_of(edge.metadata)
        }
        assert callers == ({("use.js:use:Function", 2)} if installed else set())
        if index:
            clean = tmp_path / f"fresh{index}" / "graph.db"
            build(repo.path, clean, incremental=False)
            difference = diff_graphs(updated, load_graph(clean), all_columns=True)
            assert difference.identical, difference.to_dict(samples=5)


def test_member_reexports_follow_the_required_value(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write("list.js", "const list = { space(value) { return value; } };\nmodule.exports = list;\n")
    repo.write("api.js", "const list = require('./list');\nfunction api() {}\napi.list = list;\nmodule.exports = api;\n")
    repo.write("public.js", "module.exports = require('./api');\n")
    repo.write(
        "use.ts", "import { list } from './public';\nexport function use() { const space = list.space; list.space('a'); space('b'); }\n"
    )
    repo.write("equivalent.ts", "import api = require('./api');\nexport function use() { return api.list.space('c'); }\n")
    repo.commit("required values re-exported as members")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = [
        edge
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "use.ts:use:Function" and edge.target_id == "list.js:list.space:Function"
    ]
    assert {(line, column) for edge in calls for line, column in places_of(edge.metadata)} == {(2, 55), (2, 67)}
    assert any(
        edge.source_id == "equivalent.ts:use:Function" and edge.target_id == "list.js:list.space:Function"
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
    )


def test_member_calls_respect_allocation_and_installation_order(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write(
        "holder.js",
        """function Box() {}
class Chair {}
const firstBox = new Box(), secondBox = new Box();
const firstChair = new Chair(), secondChair = new Chair();
const constructors = [Chair];
const indirect = new constructors[0]();
firstBox.go = function () {};
firstChair.go = function () {};
function otherInstances() { secondBox.go(); secondChair.go(); }
const item = {};
function early() { item.later(); }
early();
item.later = function () {};
item.go = function () {};
item.go = 1;
Object.assign(item, { stop() {} }, { stop: 2 });
function overwritten() { item.go(); item.stop(); }
""",
    )
    repo.commit("separate allocations and overwritten members")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    calls = list(load_graph(db).get_edges(edge_type=EdgeType.CALLS))
    assert not any(edge.source_id == "holder.js:otherInstances:Function" for edge in calls)
    assert not any(
        edge.source_id in {"holder.js:early:Function", "holder.js:overwritten:Function"} and edge.confidence > MAY_RUN for edge in calls
    )


def test_review_walks_keep_the_enclosing_function_and_the_installed_member(tmp_path):
    from code_intel.review.engine import review
    from code_intel.review.users_outside import users_inside, users_outside

    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write("helper.js", "exports.help = function help() { return 1; };\n")
    holder = """const { help } = require('./helper');
function outer() {
    const item = {};
    item.run = function () { return help(); };
    return item;
}
module.exports = outer;
"""
    repo.write("holder.js", holder)
    repo.write("holder.test.js", "const outer = require('./holder');\nfunction testUse() { outer().run(); }\n")
    repo.commit("install a member")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    bridges = [e for e in load_graph(db).get_edges(edge_type=EdgeType.REFERENCES) if (e.metadata or {}).get(MEMBER_DEPENDENCY)]
    assert bridges and all((e.metadata or {}).get(MEMBER_DEPENDENCY) is True for e in bridges)
    selected = CliRunner().invoke(cli, ["tests-for", "helper.js:help", "--repo", str(repo.path), "--db", str(db), "--json"])
    assert selected.exit_code == 0, selected.output
    assert any(test["run_id"] == "holder.test.js" and test["depth"] <= 2 for test in json.loads(selected.stdout)["tests"])
    repo.write("helper.js", "exports.help = function help() { return 2; };\n")
    repo.commit("change the function the member calls")
    checked = review(repo.path, "HEAD~1..HEAD").context
    users = [user for change in users_outside(checked) if change.name == "help" for user in change.users]
    assert [(user.name, user.enclosing, user.lines) for user in users] == [("outer.item.run", "outer", [4])]
    repo.write("helper.js", "")
    repo.write("holder.js", holder + "// changed outside the installed function\n")
    repo.commit("remove the function the member calls")
    checked = review(repo.path, "HEAD~1..HEAD").context
    users = [user for sid, callers in users_inside(checked).items() if sid == "helper.js:help:Function" for user in callers]
    assert [(user.name, user.enclosing, user.lines) for user in users] == [("outer.item.run", "outer", [4])]


def test_commonjs_uses_the_declared_callable_and_respects_assign_writes(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    repo.write("named.js", "const f = (x) => x;\nexports.f = f;\n")
    repo.write("whole.js", "const f = function (x) { return x };\nmodule.exports = f;\n")
    repo.write(
        "assign.js",
        """const api = {};
const f = (x) => x;
Object.assign(api, { f: f, replaced: f }, { replaced: 0 });
module.exports = api;
""",
    )
    repo.write(
        "use.js",
        """const { f } = require('./named');
const whole = require('./whole');
const api = require('./assign');
function use() {
    f(1);
    whole(2);
    api.f(3);
    api.replaced(4);
}
module.exports = use;
""",
    )
    repo.commit("one body for the exported callable")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    targets = {
        (edge.target_id, line)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "use.js:use:Function"
        for line, _column, confidence in sure_places(edge.confidence, places_of(edge.metadata))
        if confidence > MAY_RUN
    }
    assert {("named.js:f:Function", 5), ("whole.js:f:Function", 6), ("assign.js:f:Function", 7)} <= targets
    assert not any(line == 8 and target.startswith("assign.js:") for target, line in targets)
    confidence = {
        edge.target_id: certainty
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "use.js:use:Function"
        for line, _column, certainty in sure_places(edge.confidence, places_of(edge.metadata))
        if line == 7
    }
    assert confidence["assign.js:f:Function"] == 1.0
    assert confidence["assign.js:api.f:Function"] == 0.8


def test_commonjs_export_uses_the_last_assignment_on_each_path(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    functions = "function f(x) { return x; }\nfunction other(x) { return -x; }\n"
    repo.write("ordered.js", functions + "exports.f = other;\nexports.f = f;\n")
    repo.write("classlast.js", "class K { static make() {} }\nfunction other() {}\nexports.K = other;\nexports.K = K;\n")
    repo.write("branched.js", functions + "if (process.env.PICK) { exports.f = f; } else { exports.f = other; }\n")
    repo.write(
        "use.js",
        """const ordered = require('./ordered');
const branched = require('./branched');
const { f: direct } = require('./ordered');
const { f: conditional } = require('./branched');
function use() {
    ordered.f(1);
    branched.f(1);
    direct(1);
    conditional(1);
}
const { K } = require('./classlast');
function make() { K.make(); }
""",
    )
    repo.commit("call exports with several assignments")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    graph = load_graph(db)
    found = {
        (edge.target_id, line, confidence > MAY_RUN)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "use.js:use:Function"
        for line, _, confidence in sure_places(edge.confidence, places_of(edge.metadata))
    }
    assert {("ordered.js:f:Function", 6, True), ("ordered.js:f:Function", 8, True)} <= found
    assert not any(target == "ordered.js:other:Function" and line in (6, 8) for target, line, _ in found)
    assert {(f"branched.js:{name}:Function", line, False) for name in ("f", "other") for line in (7, 9)} == {
        row for row in found if row[1] in (7, 9)
    }
    assert any(
        edge.source_id == "use.js:make:Function" and edge.target_id == "classlast.js:K.make:Method" and edge.confidence == 1
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
    )


def test_required_object_keeps_class_members_set_by_property_writes(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name":"members"}')
    definition = "class K { static make() { return new K(); } go() {} }\nconst api = {};\n"
    repo.write("assign.js", definition + "api.K = K;\nmodule.exports = api;\n")
    repo.write("merge.js", definition + "Object.assign(api, { K: K });\nmodule.exports = api;\n")
    repo.write(
        "alias.js",
        definition + "class Actual { static make() {} go() {} }\nObject.assign(api, { K: Actual });\nmodule.exports = api;\n",
    )
    repo.write(
        "use.js",
        """const one = require('./assign');
const two = require('./merge');
const three = require('./alias');
function use() {
    one.K.make(); new one.K().go();
    two.K.make(); new two.K().go();
    three.K.make(); new three.K().go();
}
""",
    )
    repo.commit("a class belongs to the object that is exported")
    db = tmp_path / "graph.db"
    build(repo.path, db, incremental=False)
    callers = {
        edge.target_id
        for edge in load_graph(db).get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "use.js:use:Function" and edge.confidence > MAY_RUN
    }
    assert {f"{file}.js:{symbol}" for file in ("assign", "merge") for symbol in ("K:Class", "K.make:Method", "K.go:Method")} <= callers
    assert {"alias.js:Actual:Class", "alias.js:Actual.make:Method", "alias.js:Actual.go:Method"} <= callers
    assert not any(target.startswith(("alias.js:K:", "alias.js:K.")) for target in callers)


def test_top_level_calls_are_indexed_once_for_all_member_users(tmp_path, monkeypatch):
    from code_intel.tests.graph_fixture import build_graph
    from pipeline.languages.ts_calls import _Walker

    walks = []
    collect = _Walker._top_calls

    def counted(walker, *args):
        walks.append(walker.m.path)
        return collect(walker, *args)

    monkeypatch.setattr(_Walker, "_top_calls", counted)
    count = 16
    text = "const api = {};\n"
    text += "".join(f"api.f{i} = () => {i};\nfunction use{i}() {{ return api.f{i}(); }}\n" for i in range(count))
    text += "".join(f"use{i}();\n" for i in range(count))
    graph = build_graph(tmp_path, {"package.json": '{"name":"members"}', "a.js": text})
    assert len([edge for edge in graph.get_edges(edge_type=EdgeType.CALLS) if ":api.f" in edge.target_id]) == count
    assert len(walks) == 1, walks


def test_importer_write_makes_both_object_members_possible(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"members"}',
            "lib.js": "const api = { f() { return 1; }, untouched() { return 0; } };\nmodule.exports = api;\n",
            "use.js": """const lib = require('./lib');
lib.f = () => 2;
function use() { return lib.f(); }
function control() { return lib.untouched(); }
""",
        },
    )
    calls = {
        (edge.target_id.rsplit("/", 1)[-1], edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id.endswith("use.js:use:Function")
    }
    assert calls == {("lib.js:api.f:Function", MAY_RUN), ("use.js:lib.f:Function", MAY_RUN)}
    assert any(
        edge.source_id.endswith("use.js:control:Function")
        and edge.target_id.endswith("lib.js:api.untouched:Function")
        and edge.confidence > MAY_RUN
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
    )


@pytest.mark.parametrize(
    ("writes", "read"),
    [
        ("function api() {} api.f = f; module.exports = api;", "const lib = require('./lib'); function use() { lib.f(); }"),
        ("const api = { f: other }; api.f = f; module.exports = api;", "const lib = require('./lib'); function use() { lib.f(); }"),
        (
            "const api = { f: other }; api.f = f; module.exports = api;",
            "const lib = require('./lib'); const alias = lib; function use() { alias.f(); }",
        ),
        (
            "const api = { f: other }; api.f = f; module.exports = api;",
            "const lib = require('./lib'); function use() { lib.f.call(null); }",
        ),
        (
            "const api = { f: other }; api.f = f; module.exports = api;",
            "const lib = require('./lib'); function use() { lib.f.apply(null, []); }",
        ),
        (
            "Object.defineProperty(exports, 'f', { get: function () { return f; } });",
            "const lib = require('./lib'); function use() { lib.f(); }",
        ),
        (
            "Object.defineProperty(exports, 'f', { get: function () { return f; } });",
            "const { f } = require('./lib'); function use() { f(); }",
        ),
        (
            "Object.defineProperty(exports, 'f', { get: function () { return f; } });",
            "const lib = require('./lib'); const go = lib.f; function use() { go(); }",
        ),
    ],
)
def test_commonjs_member_calls_keep_the_import_resolved_answer(tmp_path, writes, read):
    graph = build_graph(tmp_path, {"lib.js": "function f() {} function other() {} " + writes, "use.js": read})
    targets = {
        (edge.target_id, edge.confidence)
        for edge in graph.iter_edges()
        if edge.type == EdgeType.CALLS and edge.source_id.endswith("use.js:use:Function")
    }
    assert any(target.endswith("lib.js:f:Function") and confidence == 1.0 for target, confidence in targets), targets


@pytest.mark.parametrize(
    ("placement", "replacement", "certainty"),
    [
        ("if (flag) this.run = () => 2;", "Box.constructor.this.run", MAY_RUN),
        ("this.run = () => 2;", "Box.constructor.this.run", 0.8),
        ("if (flag) return; this.run = () => 2;", "Box.constructor.this.run", MAY_RUN),
    ],
)
def test_class_method_and_constructor_installation_keep_their_certainty(tmp_path, placement, replacement, certainty):
    graph = build_graph(
        tmp_path,
        {
            "a.js": f"class Box {{ constructor(flag) {{ {placement} }} run() {{ return 1; }} }}\nfunction use() {{ return new Box(false).run(); }}"
        },
    )
    calls = {
        (edge.target_id.split(":")[1], edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id.endswith("a.js:use:Function")
    }
    assert (replacement, certainty) in calls
    assert (("Box.run", 0.8) in calls) == (certainty == MAY_RUN)


def test_conditional_static_and_prototype_writes_keep_declared_methods(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "a.js": """
class Box { run() {} static reset() {} }
if (flag) Box.prototype.run = () => 2;
if (flag) Box.reset = () => 3;
function use() { new Box().run(); Box.reset(); }
"""
        },
    )
    calls = {
        (edge.target_id.split(":")[1], edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id.endswith("a.js:use:Function")
    }
    assert {("Box.run", 0.8), ("Box.reset", 1.0), ("Box.prototype.run", MAY_RUN), ("Box.reset#2", MAY_RUN)} <= calls


def test_installed_callable_is_also_a_field_write(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "a.js": """
function noop() {}
class Client {
  fetch;
  constructor() {
    this.fetch = () => 1;
    this.baseline = noop;
  }
  get() { return this.fetch(); }
}
"""
        },
    )
    assert {(edge.source_id.split(":")[1], edge.target_id.split(":")[1]) for edge in graph.get_edges(edge_type=EdgeType.WRITES)} >= {
        ("Client.constructor", "Client.fetch"),
        ("Client.constructor", "Client.baseline"),
    }


def test_a_wrapped_class_instance_still_returns_its_methods_result(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "a.js": """
const unrelated = {};
unrelated.on = () => 1;
class Result { getLength() {} }
class Container { getSnapshot() { return new Result(); } }
function use() { return new Container().getSnapshot().getLength(); }
"""
        },
    )
    assert any(
        edge.source_id.endswith("a.js:use:Function") and edge.target_id.endswith("a.js:Result.getLength:Method")
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
    )


def test_a_class_instance_still_narrows_with_an_unrelated_installation(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "a.js": """
const unrelated = {};
unrelated.on = () => 1;
class Item { inc() {} }
class Counter { inc() {} }
function use(choose) {
    const value = choose ? new Counter() : new Item();
    if (!(value instanceof Item)) value.inc();
}
"""
        },
    )
    assert {
        (edge.target_id.split(":")[1], edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id.endswith("a.js:use:Function") and edge.target_id.endswith(".inc:Method")
    } == {("Counter.inc", 0.8)}


def test_instance_local_installation_does_not_change_the_class_or_other_instances(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "a.js": """
class Box {}
function use() {
    const one = new Box();
    one.run = () => 1;
    const two = new Box();
    one.run();
    two.run();
}
"""
        },
    )
    assert [
        line
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id.endswith("a.js:use:Function") and edge.target_id.endswith("a.js:use.one.run:Function")
        for line, _, confidence in sure_places(edge.confidence, places_of(edge.metadata))
        if confidence > MAY_RUN
    ] == [7]


PROTOTYPE_SOURCES = {
    "shop.js": """class Shop { total() { return 'body'; } }
const before = new Shop().total();
Shop.prototype.total = function () { return 'first'; };
const between = new Shop().total();
Shop.prototype.total = function () { return 'last'; };
function local() { return new Shop().total(); }
class Child extends Shop { total() { return 'child'; } }
function child() { return new Child().total(); }
Shop.values = { before, between, local, child };
module.exports = Shop;
""",
    "conditional.js": """class Shop { total() { return 'body'; } }
if (process.env.CHANGE_TOTAL === 'yes') Shop.prototype.total = function () { return 'conditional'; };
module.exports = Shop;
""",
    "use.js": """const Shop = require('./shop');
const Conditional = require('./conditional');
function imported() { return new Shop().total(); }
function conditional() { return new Conditional().total(); }
function handed() { const chosen = new Shop().total; return chosen(); }
module.exports = { imported, conditional, handed };
""",
}


def test_prototype_write_overrides_an_own_method_at_the_call_site(tmp_path):
    graph = build_graph(tmp_path, PROTOTYPE_SOURCES)
    actual = {}
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        file = edge.source_id.split(":")[0].rsplit("/", 1)[-1]
        for line, _, confidence in sure_places(edge.confidence, places_of(edge.metadata)):
            name = edge.target_id.split(":")[1]
            if name.endswith(".total") or ".prototype.total#" in name:
                actual.setdefault((file, line), set()).add((name, confidence))
    assert actual == {
        ("shop.js", 2): {("Shop.total", 0.8)},
        ("shop.js", 4): {("Shop.prototype.total", 0.8)},
        ("shop.js", 6): {("Shop.prototype.total#2", 0.8)},
        ("shop.js", 8): {("Child.total", 0.8)},
        ("use.js", 3): {("Shop.prototype.total#2", 0.8)},
        ("use.js", 4): {("Shop.total", 0.8), ("Shop.prototype.total", MAY_RUN)},
        ("use.js", 5): {("Shop.prototype.total#2", 0.8)},
    }


@pytest.mark.parametrize("ending", ["ts", "js"])
def test_a_receiver_can_declare_methods_named_call_and_apply(tmp_path, ending):
    graph = build_graph(
        tmp_path,
        {
            f"a.{ending}": """
class Middleware {
    call() { return this; }
    apply() { return this; }
    ready() {}
}
function use() {
    const consumer = new Middleware();
    consumer.apply().call().ready();
}
"""
        },
    )
    assert {
        edge.target_id.split(":")[1]
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id.endswith(":use:Function") and edge.confidence > MAY_RUN
    } >= {"Middleware.apply", "Middleware.call", "Middleware.ready"}


@pytest.mark.parametrize(
    "source",
    [
        "function H() {}\n\n\nmodule.exports = H;",
        "function H() {}\n\n\nexports.H = H;",
        "const H = () => 1;\n\n\nmodule.exports = H;",
    ],
)
def test_exporting_a_named_function_does_not_reference_its_declaration(tmp_path, source):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"function-exports"}',
            "lib.js": source,
            "use.js": "const lib = require('./lib');",
        },
    )
    assert {
        line
        for edge in graph.get_edges(edge_type=EdgeType.REFERENCES)
        if edge.target_id == "lib.js:H:Function" and edge.source_id.startswith("lib.js:")
        for line, _, _ in sure_places(edge.confidence, places_of(edge.metadata))
    } == {4}


def test_a_reassigned_function_keeps_the_reference_to_its_first_body(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "package.json": '{"name":"mutable-function-reference"}',
            "lib.js": """function use(flag) {
    let cleanup = () => {};
    if (flag) cleanup = () => 1;
    cleanup();
}
module.exports = { use };""",
        },
    )
    references = graph.get_edges(edge_type=EdgeType.REFERENCES, source_id="lib.js:use:Function")
    assert {
        (edge.target_id, line, confidence)
        for edge in references
        for line, _, confidence in sure_places(edge.confidence, places_of(edge.metadata))
    } >= {("lib.js:use.cleanup#1:Function", 2, 1.0)}
