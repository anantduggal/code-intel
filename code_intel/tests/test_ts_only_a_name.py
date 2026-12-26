"""A constant that a file gives out in another statement is a symbol, and a name for what it holds: who uses it has a link to both (``IS_A_NAME``)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.advanced.resolve import resolve as by_kind
from code_intel.advanced.tests_for import dependents
from code_intel.advanced.trace import _expand
from code_intel.cli import cli
from code_intel.cli_graph.resolve import resolve as by_graph
from code_intel.db import GraphStore
from code_intel.mcp.resolve import resolve_symbol
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import _batch_bfs, who_reaches
from code_intel.pr.report import build_report
from code_intel.tests.graph_fixture import build_graph, write_repo
from code_intel.tests.review_fixture import git
from search.symbols import SymbolIndex

USES = """import { Shop } from './shop'

export class Mine extends Shop {}
export function make() { return new Shop() }
export function is(it: any) { return it instanceof Shop }
"""


def _links(tmp_path: Path, files: dict[str, str], user: str) -> set[tuple[str, str, str]]:
    found = build_graph(tmp_path, files).iter_edges()
    ends = [(e.source_id, e.type.value, e.target_id) for e in found if e.source_id.startswith(user) and e.target_id.startswith("src/")]
    return {(a.split(":")[1], kind, b.split(":")[1]) for a, kind, b in ends}


@pytest.mark.parametrize("value", ["Shop as typeof Shop", "all.Shop", "quick ? Shop : Shop", "Shop"])
def test_who_uses_a_name_of_a_class_is_linked_to_the_class(tmp_path: Path, value: str) -> None:
    shop = f"class Shop {{}}\nconst all = {{ Shop }}\ndeclare const quick: boolean\nconst Named = {value}\n\nexport {{ Named as Shop }}\n"
    found = _links(tmp_path, {"src/shop.ts": shop, "src/use.ts": USES}, "src/use.ts")
    assert {("make", kind) for user, kind, to in found if user == "make" and to == "Shop"}
    assert ("Mine", "EXTENDS", "Shop") in found and ("is", "REFERENCES", "Shop") in found
    assert {user for user, _, to in found if to == "Named"} == {"Mine", "make", "is"}


def test_a_cast_to_what_makes_it_leads_to_the_class_and_to_the_interface_of_that_name(tmp_path: Path) -> None:
    """As the ``ai`` package writes its agent: the interface and the constant are one name, and it is given out under that of the class."""
    named = "interface Named extends Shop {}\nconst Named = Shop as { new (): Shop }\n\nexport { Named as Shop }\n"
    found = build_graph(tmp_path, {"src/shop.ts": "class Shop {}\n" + named, "src/use.ts": USES}).iter_edges()
    ends = {(e.source_id.split(":", 1)[-1], e.type.value, e.target_id.split(":", 1)[-1]) for e in found}
    assert ("Mine:Class", "EXTENDS", "Named:Interface") in ends and ("Named:Interface", "EXTENDS", "Shop:Class") in ends
    assert {to for user, _, to in ends if user == "make:Function" and to.startswith(("Shop:", "Named:"))} == {
        "Named:Constant",
        "Shop:Class",
    }


@pytest.mark.parametrize("kind", ["interface Shop { id: number }", "type Shop = { id: number }"])
def test_a_constant_takes_nothing_from_a_type_of_its_name(tmp_path: Path, kind: str) -> None:
    """``const Shop: Shop``: who calls it breaks when the type changes, and has a link to both."""
    use = "import { Shop } from './shop'\n\nexport class Does implements Shop { id = 1 }\nexport interface More extends Shop { tax: number }\n"
    use += "export function calls() { return Shop(1) }\nexport function shows() { return <Shop /> }\n"
    shop = f"import {{ make }} from 'pkg'\n\n{kind}\nconst Shop: Shop = make({{ id: 1 }})\n\nexport {{ Shop }}\n"
    found = build_graph(tmp_path, {"src/shop.ts": shop, "src/use.tsx": use}).iter_edges()
    to = {(e.source_id.split(":")[1], e.type.value, e.target_id.rpartition(":")[2]) for e in found if ":Shop:" in e.target_id}
    named = kind.split()[0].replace("type", "TypeAlias").replace("interface", "Interface")
    users = {("calls", "CALLS"), ("shows", "RENDERS")}
    assert {("Does", "IMPLEMENTS", named), ("More", "EXTENDS", named)} <= to
    assert {(*user, one) for user in users for one in (named, "Constant")} <= to


def test_who_calls_a_constant_with_a_type_of_its_name_is_as_sure_of_what_it_holds(tmp_path: Path) -> None:
    shop = "interface Shop { id: number }\nfunction maker(x: any) { return x }\nconst Shop = maker as any\n\nexport { Shop }\n"
    use = "import { Shop } from './shop'\n\nexport function calls() { return Shop(1) }\n"
    found = build_graph(tmp_path, {"src/shop.ts": shop, "src/use.ts": use}).iter_edges()
    to = {(e.target_id.split(":", 1)[1], e.type.value, e.confidence) for e in found if e.source_id == "src/use.ts:calls:Function"}
    assert to >= {("maker:Function", "REFERENCES", 1.0), ("Shop:Interface", "CALLS", 1.0), ("Shop:Constant", "CALLS", 1.0)}


def test_a_constant_exported_where_it_is_made_keeps_its_links(tmp_path: Path) -> None:
    """It was a symbol before. Who changes the type is told the whole file that imports the name: ``calls`` has no link to the type itself."""
    shop = "import { make } from 'pkg'\n\nexport interface Shop {\n  open(x: number): any\n  (x: number): any\n}\nexport const Shop: Shop = make(1)\n"
    use = "import { Shop } from './shop'\n\nexport function opens() {\n  return Shop.open(1)\n}\nexport function calls() {\n  return Shop(1)\n}\n"
    build_graph(tmp_path, {"src/shop.ts": shop, "src/use.ts": use})
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        rows, _ = who_reaches("src/shop.ts:Shop:Interface", adapter)
    assert "src/use.ts:use.ts:File" in {row["id"] for row in rows}


def test_who_uses_a_name_is_told_once_and_as_near_as_without_it(tmp_path: Path) -> None:
    """``diff-impact`` and ``pr`` go three steps: the test on the last one is named, and nobody has two rows."""
    plugin = "import wrap from 'fastify-plugin'\n\nfunction connect(app: any) {\n  return app.db(1)\n}\n\nconst plugin: any = wrap(async (app: any) => {\n  await connect(app)\n})\n\nexport default plugin\n"
    files = {
        "src/plugin.ts": plugin,
        "src/use1.ts": "import plugin from './plugin'\n\nexport function use1(app: any) { return app.on(plugin) }\n",
    }
    for n, name in ((2, "use2"), (3, "use3.test")):
        files[f"src/{name}.ts"] = (
            f"import {{ use{n - 1} }} from './use{n - 1}'\n\nexport function use{n}(app: any) {{ return use{n - 1}(app) }}\n"
        )
    repo = write_repo(tmp_path / "repo", files)
    git(repo, "commit", "-q", "-m", "one")
    build_graph(tmp_path, {"src/plugin.ts": plugin.replace("app.db(1)", "app.db(2)")})
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        report = build_report(adapter, str(repo), "HEAD~1", depth=3)
    told = [(row["name"], row["depth"]) for rows in report["tiers"].values() for row in rows if row["kind"] != "File"]
    assert sorted(told) == [("plugin", 1), ("use1", 1), ("use2", 2), ("use3", 3)]


@pytest.mark.parametrize(
    ("bar", "page"),
    [("export function Bar() { return 1 }\n", 1), ("function Inner() { return 1 }\nconst Bar = wrap(Inner)\n\nexport { Bar }\n", 2)],
    ids=["a function", "a name itself"],
)
def test_who_is_linked_to_the_name_alone_is_found_by_way_of_it(tmp_path: Path, bar: str, page: int) -> None:
    """A file that only gives the constant on, and who uses a name of a name: ``impact`` has them, and so has the choice of the tests."""
    files = {
        "src/bar.ts": f"import {{ wrap }} from 'pkg'\n\n{bar}",
        "src/head.ts": "import * as all from './bar'\n\nconst Head = all.Bar\n\nexport { Head }\n",
        "src/index.ts": "export { Head } from './head'\n",
        "src/page.ts": "import { Head } from './index'\n\nexport function page() { return Head() }\n",
    }
    build_graph(tmp_path, files)
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        ((start,),) = adapter.query("SELECT id FROM CodeNode WHERE name = 'Bar'")
        for store in (adapter, ServingGraph(adapter)):
            told = {row["name"]: row["depth"] for rows in _batch_bfs(store, start).values() for row in rows}
            assert told == {"Head": 1, "page": page, "index.ts": 2}
        assert dependents(adapter, {start}, 3)["src/page.ts:page:Function"][0] == page


def test_a_file_that_runs_something_itself_is_found_by_that_and_not_by_its_import(tmp_path: Path) -> None:
    """``app.js`` imports the constant and calls ``far``: the import is nearer, and says nothing of what the file does."""
    app = "import { shop } from './lib'\n\nfunction go() { return shop(1) }\nfunction far() { return go() }\nfar()\n"
    lib = "import { wrap } from 'pkg'\n\nfunction inner(x) { return x }\nconst shop = wrap(inner)\n\nexport { shop }\n"
    build_graph(tmp_path, {"src/lib.js": lib, "src/app.js": app})
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        for store in (adapter, ServingGraph(adapter)):
            rows = {row["name"]: (row["depth"], row["via"]) for row in who_reaches("src/lib.js:inner:Function", store)[0]}
            assert rows["app.js"] == (3, "CALLS") and rows["far"][0] == 2


def test_module_exports_makes_no_symbol_of_a_constant(tmp_path: Path) -> None:
    """Who requires the file calls it ``User``, and has no link to ``UserModel``: with a symbol the answer was that nobody uses it."""
    model = "const mongoose = require('mongoose')\nconst UserModel = mongoose.model('User')\nmodule.exports = UserModel\n"
    use = "const User = require('./user')\nfunction list() { return User.find({}) }\nmodule.exports = { list }\n"
    found = build_graph(tmp_path, {"src/user.js": model, "src/use.js": use})
    assert [n.id for n in found.iter_nodes() if n.name == "UserModel"] == []


def test_a_constant_that_is_given_out_where_it_is_made_keeps_its_users(tmp_path: Path) -> None:
    files = {
        "src/log.ts": "export function make() { return { say() {} } }\nexport const log = make()\n",
        "src/use.ts": "import { log } from './log'\n\nexport function go() { return [log] }\n",
    }
    assert {to for user, _, to in _links(tmp_path, files, "src/use.ts") if user == "go"} == {"log"}


def test_a_name_takes_no_room_in_a_flow(tmp_path: Path) -> None:
    """A flow follows eight calls of a function at most. ``log`` is one of nine here."""
    steps = "\n".join(f"export function step{n}() {{ return {n} }}" for n in range(8))
    route = f"import debug from 'debug'\nimport {{ {', '.join(f'step{n}' for n in range(8))} }} from '../../../lib/steps'\n\nconst log = debug('shop')\n\n"
    route += (
        "export async function GET() {\n  log('go')\n" + "".join(f"  step{n}()\n" for n in range(8)) + "  return Response.json({})\n}\n"
    )
    package = '{"name": "shop", "dependencies": {"next": "14", "debug": "4"}}'
    found = build_graph(
        tmp_path, {"package.json": package, "src/lib/steps.ts": steps + "\n", "src/app/api/cart/route.ts": route}
    ).iter_edges()
    in_flow = {e.source_id.split(":")[1] for e in found if e.type.value == "STEP_IN_PROCESS"}
    assert in_flow == {"GET", *(f"step{n}" for n in range(8))}


@pytest.mark.parametrize("value", ["process.env.X ? inner : other", "globalThis.X ?? inner", "globalThis.X || inner"])
def test_one_of_several_is_no_surer_by_way_of_the_name(tmp_path: Path, value: str) -> None:
    """Who calls the constant may run ``inner``: ``diff-impact`` says so and no more, also of who stands behind it. The constant itself names it."""
    shop = "import { other } from './other'\n\nfunction inner(a) { return 1 }\n"
    shop += f"const outer = {value}\n\nexport {{ outer }}\n"
    files = {
        "src/other.js": "export function other(a) { return 2 }\n",
        "src/shop.js": shop,
        "src/use.js": "import { outer } from './shop'\n\nexport function calls() { return outer(1) }\nexport function far() { return calls() }\n",
    }
    repo = write_repo(tmp_path / "repo", files)
    git(repo, "commit", "-q", "-m", "one")
    build_graph(tmp_path, {"src/shop.js": shop.replace("inner(a)", "inner(a, b)")})
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        found = _batch_bfs(ServingGraph(adapter), "src/shop.js:inner:Function")
        tiers = build_report(adapter, str(repo), "HEAD~1", depth=3)["tiers"]
    served = {row["name"]: row["path_confidence"] for rows in found.values() for row in rows}
    told = {row["name"]: (tier, row["depth"], row["confidence"]) for tier, rows in tiers.items() for row in rows if row["kind"] != "File"}
    assert told["outer"] == ("may_not_fit", 1, 1.0)
    assert (told["calls"][1:], told["far"][1:]) == ((1, 0.6), (2, 0.6)) and (served["calls"], served["far"]) == (0.6, 0.6)


@pytest.mark.parametrize("value", ['lookup("is_a_name")', "is_a_name", """lookup('"is_a_name": true')"""])
def test_a_constant_with_the_word_of_the_mark_in_its_value_is_no_name(tmp_path: Path, value: str) -> None:
    """The value of a constant is stored beside the mark. Who reads one that is given out where it is made is found by way of it."""
    shop = "export function lookup(word: string) { return word }\nexport const is_a_name = lookup('a')\n"
    build_graph(tmp_path, {"shop.ts": f"{shop}export const run = {value}\nexport function use() {{ return run }}\n"})
    start = "shop.ts:is_a_name:Constant" if value == "is_a_name" else "shop.ts:lookup:Function"
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        for store in (adapter, ServingGraph(adapter)):
            assert {"run", "use"} <= {row["name"] for rows in _batch_bfs(store, start).values() for row in rows}
        ways = _expand(adapter, {start}, False, ("CALLS", "REFERENCES", "READS"), {})
        assert {source.split(":")[1]: info.from_a_name for source, _, info in ways}["run"] is False


@pytest.mark.parametrize("made", ["export const Add = Object.freeze({", "export class Add { static made = ({"])
def test_who_uses_the_constant_of_a_type_depends_on_what_the_type_extends(tmp_path: Path, made: str) -> None:
    """As kysely writes its nodes: the interface and the constant, or the class, are one name, and most code uses only that one."""
    end = "}) }" if "class" in made else "})"
    files = {
        "src/node.ts": "export interface Node { id: string }\n",
        "src/add.ts": "import type { Node } from './node'\n\nexport interface Add extends Node { column: string }\n"
        f"{made} create(column: string): Add {{ return {{ id: 'a', column }} }} {end}\n",
        "src/use.ts": "import { Add } from './add'\n\nexport function build() { return Add }\n",
    }
    build_graph(tmp_path, files)
    with GraphStore(tmp_path / "out" / "graph.db") as store:
        store.init_db(read_only=True)
        rows = {row["id"]: row for found in _batch_bfs(ServingGraph(store), "src/node.ts:Node:Interface").values() for row in found}
    assert rows["src/use.ts:build:Function"]["depth"] == 2 and rows["src/use.ts:build:Function"]["path_confidence"] == 1.0


@pytest.mark.parametrize(
    "value",
    ["lazy(() => import('./bar'))", "lazy(load)", "all.bar"],
    ids=["a loader", "a loader by name", "a member of what a file gives out"],
)
@pytest.mark.parametrize("given_out", ["", "\nexport { Bar }\n"])
def test_a_constant_hides_no_line_of_what_it_may_hold(tmp_path: Path, value: str, given_out: str) -> None:
    """``Bar`` is a constant here and a component in the other file. Nobody follows what ``lazy`` loads, so ``callers`` of the component leaves
    the tag to be read; and where a member is followed there is a link."""
    files = {
        "src/bar.tsx": "export default function Bar() {\n  return <b />\n}\n",
        "src/load.ts": "export const load = () => import('./bar')\n",
        "src/all.ts": "import Bar from './bar'\n\nexport const bar = Bar\n",
        "src/head.tsx": "import { lazy } from 'react'\nimport { load } from './load'\nimport * as all from './all'\n\n"
        f"const Bar = {value}\n\nexport function Head() {{\n  return <Bar />\n}}\n{given_out}",
    }
    said = _callers(tmp_path, "src/bar.tsx:Bar:Component", files)
    assert "src/head.tsx:8 in Head | return <Bar />" in said or "Head" in said.split("no link says")[0]


_LAZY = "import { lazy } from 'react'\n"
_BAR = "export function Bar() {\n  return <b />\n}\nexport default Bar\n"
_PAGE = "import { Bar } from './head'\nexport function Page() {\n  return <Bar />\n}\n"


@pytest.mark.parametrize(
    ("asked", "files"),
    [
        (  # what is loaded is a constant itself
            "src/bar.tsx:Bar:Constant",
            {
                "src/bar.tsx": "import { observer } from 'mobx-react'\nfunction Inner() {\n  return <b />\n}\nexport const Bar = observer(Inner)\n",
                "src/head.tsx": f"{_LAZY}const Bar = lazy(() => import('./bar').then((m) => ({{ default: m.Bar }})))\nexport const head = <Bar />\n",
            },
        ),
        (
            "src/bar.tsx:Bar:Component",
            {
                "src/bar.tsx": _BAR,
                "src/head.tsx": f"{_LAZY}const Bar = lazy(() => import('./bar'))\nexport {{ Bar }}\nexport const head = <Bar />\n",
                "src/page.tsx": _PAGE,
            },
        ),
    ],
)
def test_every_line_with_a_constant_that_may_hold_it_is_left_to_be_read(tmp_path: Path, asked: str, files: dict[str, str]) -> None:
    """The line that loads it, too, and where another file takes the constant: none is said to be another thing."""
    said = _callers(tmp_path, asked, files)
    left = said.partition("no link says what is meant there:")[2].partition("Every line")[0]
    names = [
        f"{path}:{n}"
        for path, text in files.items()
        if path != "src/bar.tsx"
        for n, line in enumerate(text.splitlines(), 1)
        if "Bar" in line
    ]
    assert [name for name in names if f"- {name} " not in left] == [] and "Not it" not in said, said


def test_a_line_that_imports_what_a_constant_holds_is_an_import_of_it(tmp_path: Path) -> None:
    """The links of the file lead to the component and to the constant, which is a name for it."""
    head = "import * as all from './bar'\nconst Bar = all.Bar\nexport { Bar }\nexport function Head() {\n  return <Bar />\n}\n"
    said = _callers(tmp_path, "src/bar.tsx:Bar:Component", {"src/bar.tsx": _BAR, "src/head.tsx": head, "src/page.tsx": _PAGE})
    assert "- src/page.tsx:1 |" in said.partition("import it:")[2] and "src/page.tsx:1" not in said.partition("no link says")[2], said


def _callers(tmp_path: Path, asked: str, files: dict[str, str]) -> str:
    build_graph(tmp_path, {"package.json": '{"name": "a", "dependencies": {"react": "18", "mobx-react": "9"}}', **files})
    where = ["--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out" / "graph.db")]
    said = CliRunner().invoke(cli, ["callers", asked, *where], env={"COLUMNS": "150"})
    assert said.exit_code == 0, said.output
    return said.output


@pytest.mark.parametrize(
    ("path", "made", "kind"),
    [
        ("src/shop/bar.tsx", "function Inner() { return <b /> }\nexport const Bar = connect()(Inner)\n", "Constant"),
        ("src/shop/bar.test.tsx", "function Bar() { return <b /> }\ntest('a', () => { Bar() })\n", "Component"),
    ],
    ids=["a constant", "one of a test"],
)
def test_a_plain_name_leads_to_what_is_not_only_a_name(tmp_path: Path, path: str, made: str, kind: str) -> None:
    """Whoever asks for ``Bar`` means the one that is made, wherever that stands, and not a constant that loads something of the name."""
    late = f"{_LAZY}const Bar = lazy(() => import('./far'))\nexport const head = () => <Bar />\n"
    graph = build_graph(tmp_path, {path: f"import {{ connect }} from 'react-redux'\n\n{made}", "a.tsx": late})
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        by_tool = resolve_symbol("Bar", ServingGraph(adapter), SymbolIndex.from_graph(graph)).node_id
        found = by_graph(adapter, "Bar").node_id, by_kind(adapter, "Bar").candidates[0].id, by_tool
        assert found == (f"{path}:Bar:{kind}",) * 3
        assert by_graph(adapter, "a.tsx:Bar").node_id == "a.tsx:Bar:Constant"


def test_a_name_in_other_letters_leads_where_it_led_without_the_constant(tmp_path: Path) -> None:
    files = {
        "src/bar.tsx": "export function Bar() { return <b /> }\n",
        "src/kit.ts": "import { tv } from 'pkg'\nconst bar = tv({})\nexport { bar }\n",
    }
    build_graph(tmp_path, files)
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        for name, found in (("bar", "src/bar.tsx:Bar:Component"), ("kit.ts:bar", "src/kit.ts:bar:Constant")):
            assert by_graph(adapter, name).node_id == found and by_kind(adapter, name).candidates[0].id == found


def test_a_constant_that_no_file_gives_out_is_not_what_an_import_means(tmp_path: Path) -> None:
    """A file of CommonJS lists no exports, so ``export *`` asked each of its symbols: two files had a ``log`` then, and none was taken."""
    files = {
        "src/a.js": "const debug = require('debug')\nconst log = debug('a')\nlog('start')\nmodule.exports = { other: 1 }\n",
        "src/b.js": "export function log(x) { return x }\n",
        "src/index.js": "export * from './a'\nexport * from './b'\n",
        "src/use.js": "import { log } from './index'\n\nexport function go() { return log(1) }\n",
    }
    assert ("go", "CALLS", "log") in _links(tmp_path, files, "src/use.js:go")


def test_a_type_keeps_its_fields_beside_a_validator_of_its_name(tmp_path: Path) -> None:
    user = "import { z } from 'zod'\n\nconst User = z.object({ id: z.string() })\ninterface User {\n  id: number\n}\nexport { User }\n"
    field = build_graph(tmp_path, {"src/user.ts": user}).get_node("src/user.ts:User.id:Field")
    assert field is not None and (field.start_line, (field.metadata or {})["type"]) == (5, "number")


def test_a_changed_field_names_who_calls_the_constant_that_holds_it(tmp_path: Path) -> None:
    """``const open = shop.open`` is a name for the field, whatever is known of ``shop``: a call of it is one of the other places of its name."""
    shop = "export interface Shop {\n  open: any\n}\n"
    use = "declare const shop: any\nconst open = shop.open\nexport function calls() {\n  return open(1)\n}\nexport { open }\n"
    repo = write_repo(tmp_path / "repo", {"src/shop.ts": shop, "src/use.ts": use})
    git(repo, "commit", "-q", "-m", "one")
    build_graph(tmp_path, {"src/shop.ts": shop.replace("any", "string")})
    with GraphStore(tmp_path / "out" / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        (changed,) = build_report(adapter, str(repo), "HEAD~1")["fields"]
    assert 4 in changed["named_at"][0]["lines"], changed
