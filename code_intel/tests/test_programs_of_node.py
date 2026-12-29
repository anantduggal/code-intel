"""A command of a JavaScript or TypeScript project, as ``bin/www`` is, of which only the first line says what runs it, belongs to the graph."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli as commands
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import build_graph, call_pairs
from code_intel.tests.test_asked_by_text import SERVER as ORDERS
from code_intel.tests.test_asked_by_text import SOCKET, _asking
from code_intel.tests.test_review_refresh import _clean, _shape
from pipeline.invariants import strict_violations

APP = "const cost = () => 1;\nfunction listen(port) {\n  return port + cost();\n}\nmodule.exports = { listen, cost };\n"
WWW = """#!/usr/bin/env node
const { listen } = require('../app');

function start(port) {
  return listen(port);
}

start(process.env.PORT);
module.exports = { start };
"""
PLAIN = '{"name": "shop", "version": "1.0.0"}\n'


def _files(graph: KnowledgeGraph) -> set[str]:
    return {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE}


def _said(graph: KnowledgeGraph, path: str) -> list[str]:
    """All that a graph says, without the path of the program, which the id of a community is made from, and that its first line names its
    language."""
    rows = [
        (n.id, n.kind, n.start_line, n.end_line, n.is_test, _without(n.metadata)) for n in graph.iter_nodes() if n.kind != NodeKind.FOLDER
    ]
    links = [(e.source_id, e.target_id, e.type, e.metadata) for e in graph.iter_edges() if e.type != EdgeType.CONTAINS]
    texts = [json.dumps(row, sort_keys=True, default=str) for row in (*rows, *links)]
    texts = [re.sub(r"community:\w+", "community", text) for text in texts]
    return sorted(text.replace(path, "PROGRAM").replace("bin/www", "PROGRAM").replace(path.rpartition("/")[2], "NAME") for text in texts)


def _without(metadata: dict | None) -> dict:
    result = {key: value for key, value in (metadata or {}).items() if key != "language"}
    notes = result.get("framework_notes", {})
    reader = "pipeline.frameworks.ts_route_inputs"
    if reader in notes:
        # Path substitution cannot reach paths inside a digest. Keep the complete payload for comparison.
        variants = {}
        for key, record in notes[reader].items():
            variants[key], count = re.subn(r"^[0-9a-f]{64}:", "STAMP:", record)
            assert count == 1
        result["framework_notes"] = {**notes, reader: variants}
    return result


@pytest.mark.parametrize("path", ["bin/www", "bin/www.js"])
@pytest.mark.parametrize(
    ("name", "gives", "told"),
    [("bill", "", True), ("invoice", "", True), ("bill", "const rate = String;", False), ("invoice", "const rate = String;", False)],
)
def test_a_program_that_may_still_use_what_is_gone(tmp_path: Path, path: str, name: str, gives: str, told: bool) -> None:
    """Its own function is renamed in the same change, or has something else by the name."""
    from code_intel.review.engine import review

    program = "#!/usr/bin/env node\nconst { rate } = require('../shop');\nfunction bill(x) {\n  const total = x + 1;\n  console.log(total);\n  return rate(total);\n}\nbill(1);\n"
    shop = "function rate(x) { return x * 2; }\nfunction other(x) { return x; }\nmodule.exports = { rate, other };\n"
    repo = Repo(tmp_path / "repo")
    for file, text in {"shop.js": shop, path: program, "package.json": PLAIN}.items():
        repo.write(file, text)
    before = repo.commit("before")
    repo.write("shop.js", shop.replace("function rate(x) { return x * 2; }\n", "").replace("rate, ", ""))
    after = program.replace("bill", name).replace("  console.log(total);", f"  {gives}") if gives else program.replace("bill", name)
    repo.write(path, after.replace("const { rate } = require('../shop');", "") if gives else after)
    found = [f for f in review(repo.path, base=before, head=repo.commit("after")).findings if f.rule == "removed-still-referenced"]
    assert ((path, 6) in {(e.path, e.line) for f in found for e in f.evidence}) == told


def test_a_program_calls_and_is_called(tmp_path: Path) -> None:
    test = "const www = require('../bin/www');\ntest('it starts', () => { www.start(1); });\n"
    others = {"bin/stop": "#!/bin/sh\necho listen\n", "bin/data": "\0\1\2", "LICENSE": "MIT\n"}
    graph = build_graph(tmp_path, {"app.js": APP, "bin/www": WWW, "test/www.test.js": test, "package.json": PLAIN, **others})
    assert ("bin/www:start:Function", "app.js:listen:Function") in call_pairs(graph)
    assert ("test/www.test.js:www.test.js:File", "bin/www:www:File") in {
        (e.source_id, e.target_id) for e in graph.iter_edges() if e.type == EdgeType.IMPORTS
    }
    assert any(target == "bin/www:start:Function" for _, target in call_pairs(graph))
    assert {"app.js", "bin/www", "test/www.test.js"} <= _files(graph) and not {"bin/stop", "bin/data", "LICENSE"} & _files(graph)


MODULE = "#!/usr/bin/env node\nimport { listen } from '../app.js';\n\nexport function start(port) {\n  return listen(port);\n}\n"
CAST = "#!/usr/bin/env -S npx tsx\nimport { listen } from '../app';\n\nexport function start(port: unknown): number {\n  return listen(<number>port);\n}\n"
APP_TS = "export const cost = (): number => 1;\nexport function listen(port: number): number {\n  return port + cost();\n}\n"


@pytest.mark.parametrize(
    ("text", "ending", "app", "package"),
    [
        (WWW, ".js", {"app.js": APP}, PLAIN),
        (MODULE, ".js", {"app.js": APP_TS.replace(": number", "")}, PLAIN.replace("}", ', "type": "module"}')),
        (CAST, ".ts", {"app.ts": APP_TS}, PLAIN),
        (CAST.replace("-S npx tsx", "-S deno run"), ".ts", {"app.ts": APP_TS}, PLAIN),
        (CAST.replace("-S npx tsx", "bun"), ".ts", {"app.ts": APP_TS}, PLAIN),
        (CAST.replace("-S npx tsx", "ts-node"), ".ts", {"app.ts": APP_TS}, PLAIN),
        (MODULE.replace("env node", "env zx"), ".mjs", {"app.js": APP_TS.replace(": number", "")}, PLAIN),
    ],
    ids=["node", "a module", "tsx", "deno", "bun", "ts-node", "zx"],
)
def test_the_graph_is_that_of_the_same_file_with_an_ending(
    tmp_path: Path, text: str, ending: str, app: dict[str, str], package: str
) -> None:
    said = []
    for path in ("bin/www", f"bin/www{ending}"):
        graph = build_graph(tmp_path / path.replace("/", "-"), {**app, path: text, "package.json": package})
        assert any(pair[0] == f"{path}:start:Function" for pair in call_pairs(graph))
        said.append(_said(graph, path))
    assert said[0] == said[1]


SERVER = """#!/usr/bin/env tsx
import express from 'express';
import { listen } from '../app';

const app = express();
export class Shop {
  open = false;
  start(port: number) { this.open = true; return listen(<number>port); }
}
export const handler = (req: unknown, res: { send(n: number): void }) => { res.send(new Shop().start(1)); };
app.get('/orders', handler);
"""


def test_a_server_has_its_routes_classes_and_what_it_hands_over(tmp_path: Path) -> None:
    said = []
    user = "import { handler } from '../bin/www';\nimport { run } from 'elsewhere';\nrun(handler);\n"
    package = '{"name": "shop", "dependencies": {"express": "4", "elsewhere": "1"}}'
    for path in ("bin/www", "bin/www.ts"):
        files = {"app.ts": APP_TS, path: SERVER, "src/user.js": user, "package.json": package}
        graph = build_graph(tmp_path / path.replace("/", "-"), files)
        assert any(n.kind == NodeKind.ENDPOINT for n in graph.iter_nodes())
        said.append(_said(graph, path))
    assert said[0] == said[1]


def test_a_command_that_the_package_names_is_alive(tmp_path: Path) -> None:
    said = []
    for path in ("bin/www", "bin/www.js"):
        package = json.dumps({"name": "shop", "bin": {"shop": f"./{path}"}})
        more = WWW + "\nfunction nobody() {\n  return 2;\n}\n"
        graph = build_graph(tmp_path / path.replace("/", "-"), {"app.js": APP, path: more, "package.json": package})
        said.append({n.name: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes() if n.kind == NodeKind.FUNCTION})
    assert said[0] == said[1] and said[0]["start"] == "alive" and said[0]["nobody"] != "alive"


SETUP = "#!/usr/bin/env node\nexport function setup() {\n  return 1;\n}\n"


@pytest.mark.parametrize(
    ("fields", "why"),  # why its export is possibly dead only: a setting may load it, or all that is known is that no import names the file
    [
        ({"jest": {"globalSetup": "./tools/setup"}}, "perhaps_loaded"),
        ({"scripts": {"test": "mocha --require ./tools/setup"}}, "perhaps_loaded"),
        ({"scripts": {"start": "node ./tools/setup"}}, "file_not_imported"),  # to run a module uses none of its exports
        ({"scripts": {"start": "cd tools && node ./setup"}}, "file_not_imported"),
        ({"scripts": {"start": "node ./tools/setup --with tools/setup"}}, "perhaps_loaded"),
    ],
)
def test_a_configuration_says_of_a_program_what_it_says_of_a_file_with_an_ending(tmp_path: Path, fields: dict, why: str) -> None:
    said = []
    for ending in ("", ".js"):
        package = json.dumps({"name": "shop", "type": "module", "main": "main.js", **fields}).replace("setup", f"setup{ending}")
        graph = build_graph(
            tmp_path / f"with{ending}", {"main.js": "console.log(1);\n", f"tools/setup{ending}": SETUP, "package.json": package}
        )
        (setup,) = (n for n in graph.iter_nodes() if n.name == "setup" and n.kind == NodeKind.FUNCTION)
        said.append(
            {key: str(value).replace("setup.js", "setup") for key, value in (setup.metadata or {}).items() if key.startswith("dead_")}
        )
    assert said[0] == said[1] and (said[0]["dead_status"], said[0]["dead_detail"]) == ("suspected", why)


@pytest.mark.parametrize("language", ["javascript", "typescript"])
def test_dead_code_of_one_language_has_a_program(tmp_path: Path, language: str) -> None:
    from code_intel.db import GraphStore
    from code_intel.freshness.revisions import resolve_graph
    from code_intel.mcp.tools.dead_code import format_dead_code

    repo, db = Repo(tmp_path / "repo"), tmp_path / "out/graph.db"
    for path, text in {"app.js": APP, "bin/www": WWW + "\nfunction nobody() {\n  return 2;\n}\n", "package.json": PLAIN}.items():
        repo.write(path, text)
    repo.commit("one")
    build(repo.path, db, incremental=False)
    with GraphStore(resolve_graph(db)) as store:
        store.init_db(read_only=True)
        assert "nobody" in str(format_dead_code(store, None, "", language=language))
        assert "nobody" not in str(format_dead_code(store, None, "", language="python"))


@pytest.mark.parametrize(
    ("command", "asked", "app", "www", "says"),
    [
        (
            "callers",
            "Till.open:Method",
            "export interface Shop { open(): number }\nexport function run(shop: Shop) {\n  return shop.open();\n}\n",
            "import { run } from '../app';\n\nclass Till {\n  open() { return 1; }\n}\n\nrun(new Till());\n",
            "run",
        ),
        (
            "impact",
            "Till:Class",
            "export function logged(of: unknown) {\n  return of as never;\n}\n",
            "import { logged } from '../app';\n\n@logged\nexport class Till {\n  open() { return 1; }\n}\n",
            "`Till`: PROGRAM: 4",
        ),
    ],
    ids=["a method that only fits by its shape", "a class that a decorator gets"],
)
def test_an_answer_says_of_a_program_what_it_says_of_a_file_with_an_ending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, asked: str, app: str, www: str, says: str
) -> None:
    said = []
    for path in ("bin/www", "bin/www.ts"):
        repo = Repo(tmp_path / path.replace("/", "-"))
        for name, text in {
            ".gitignore": ".code-intel/\n",
            "app.ts": app,
            path: f"#!/usr/bin/env tsx\n{www}",
            "package.json": PLAIN,
        }.items():
            repo.write(name, text)
        repo.commit("one")
        monkeypatch.chdir(repo.path)
        build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
        answer = CliRunner().invoke(commands, [command, f"{path}:{asked}"], catch_exceptions=False)
        said.append(answer.output.replace(path, "PROGRAM"))
    assert said[0] == said[1] and says in said[0]


@pytest.mark.parametrize("asked", ["block.ts:Block.render:Method", "price.ts:price:Function", "PROGRAM:outer.hidden:Function"])
def test_a_search_settles_a_line_of_a_program_as_one_of_a_file_with_an_ending(tmp_path: Path, asked: str) -> None:
    others = {
        "block.ts": "export class Block {\n  render() {\n    return 1;\n  }\n}\n",
        "price.ts": "export function price() {\n  return 1;\n}\nexport const other = 2;\n",
        "own.ts": "export const hidden = 1;\n",
        "package.json": PLAIN,
    }
    www = """#!/usr/bin/env tsx
import {
  render,
} from 'kit';
import { other } from '../price';

export function outer(n: number) {
  function hidden(m: number): number {
    return m ? hidden(m - 1) : other;
  }
  render();
  return hidden(n);
}
"""
    left = []
    for path in ("bin/www", "bin/www.ts"):
        root = tmp_path / path.replace("/", "-")
        repo = Repo(root)
        for name, text in {**others, path: www}.items():
            repo.write(name, text)
        repo.commit("one")
        build(root, tmp_path / f"{root.name}.db", incremental=False)
        command = ["sites", asked.replace("PROGRAM", path), "--db", str(tmp_path / f"{root.name}.db"), "--repo", str(root), "--json"]
        found = CliRunner().invoke(commands, command, catch_exceptions=False)
        assert found.exit_code == 0, found.output
        left.append([(hit["path"].replace(path, "PROGRAM"), hit["line"], hit["cls"]) for hit in json.loads(found.stdout)["hits"]])
    assert left[0] == left[1] and left[0]


def test_an_update_sees_an_edit_of_a_program(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out/graph.db"
    others = {f"lib/part{n}.js": f"exports.part{n} = () => {n};\n" for n in range(9)}
    others["lib/again.js"] = (
        "const www = require('../bin/www');\nexports.again = (port) => www.start(port);\n"  # not read again for a new body
    )
    for path, text in {"app.js": APP, "bin/www": WWW, "package.json": PLAIN, **others}.items():
        repo.write(path, text)
    repo.commit("one")
    build(repo.path, db, incremental=False)
    texts = {
        "only a body": WWW.replace("return listen(port);", "port += 1;\n  return listen(port);"),
        "one call more": WWW.replace("listen(port)", "listen(pack(port))") + "\nfunction pack(port) {\n  return port;\n}\n",
        "a shell script": WWW.replace("env node", "env sh"),
        "and back": WWW,
        "with types": WWW.replace("env node", "env tsx").replace("start(port)", "start(port: number)", 1),
        "a Python program": "#!/usr/bin/env python3\ndef start():\n    return 1\n",
        "no first line": WWW.split("\n", 1)[1],
    }
    for name, text in texts.items():
        repo.write("bin/www", text)
        build(repo.path, db, incremental=True)
        full = tmp_path / "full/graph.db"
        build(repo.path, full, incremental=False)
        assert strict_violations(load(db), load(full)) == [], name
        assert stored_db_diff(db, full) == "", name
        assert ("bin/www" in _files(load(db))) == (name not in ("a shell script", "no first line")), name


def test_a_question_sees_an_edit_of_a_program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = Repo(tmp_path / "repo")
    for path, text in {".gitignore": ".code-intel/\n", "app.js": APP, "bin/www": WWW, "package.json": PLAIN}.items():
        repo.write(path, text)
    repo.commit("one")
    monkeypatch.chdir(repo.path)
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)

    def callers() -> set[str]:
        asked = CliRunner().invoke(commands, ["callers", "listen", "--json"], catch_exceptions=False)
        assert asked.exit_code == 0, asked.output
        return {row["name"] for row in json.loads(asked.stdout)["callers"]}

    assert callers() == {"start"}
    repo.write("bin/www", WWW.replace("start", "begin"))
    assert callers() == {"begin"}


@pytest.mark.parametrize(("base", "head"), [("node", "node"), ("node", "sh"), ("sh", "node"), ("node", "tsx")])
def test_a_review_goes_by_the_first_line_of_each_side(git_repo, base: str, head: str) -> None:
    repo = git_repo()
    repo.write("app.js", APP)
    repo.write("package.json", PLAIN)
    repo.write("bin/www", WWW.replace("env node", f"env {base}"))
    before = repo.commit("before")
    repo.write("bin/www", WWW.replace("env node", f"env {head}").replace("listen(port);", "listen(port) + listen(1);"))
    after = repo.commit("after")
    with SnapshotBuilder(repo.path) as builder:
        sides = builder.pair(before, after)[:2]
    for side, commit, runs in zip(sides, (before, after), (base, head), strict=True):
        assert _shape(side.graph) == _clean(repo, commit)
        assert ("bin/www" in _files(side.graph)) == (runs != "sh")


def test_a_review_names_a_program_where_it_names_a_file_with_an_ending(git_repo) -> None:
    """Of many users a review shows the first ones, after an edit and in a whole build."""
    uses = WWW + "const all = [1].map(listen);\nclass Own extends Shop { price() { return RATE; } }\n"
    uses = uses.replace("{ listen }", "{ listen, RATE, Shop }")
    said = []
    for path in ("bin/www", "bin/www.js"):
        repo = git_repo(path.replace("/", "+"))
        repo.write("package.json", PLAIN)
        repo.write("app.js", APP.replace("{ listen,", "{ RATE, Shop, listen,") + "const RATE = 3;\nclass Shop {}\n")
        for user in ("admin/start.js", path, "web/start.js"):
            repo.write(user, uses.replace("'../app'", "'../app.js'"))
        repo.write("tool.py", "def tool():\n    return 1\n")
        first = repo.commit("first")
        repo.write(path, uses.replace("'../app'", "'../app.js'").replace("return listen(port);", "return listen(port + 1);"))
        second = repo.commit("second")
        with SnapshotBuilder(repo.path) as builder:
            updated, whole = builder.at(second, seed=builder.at(first)).graph, builder.at(second).graph
        links = [
            [(e.source_id, e.target_id, e.type) for e in graph.iter_edges() if e.type != EdgeType.CONTAINS] for graph in (updated, whole)
        ]
        assert links[0] == links[1]
        said.append([str(link).replace("bin/www.js:www.js:", "bin/www:www:").replace("bin/www.js", "bin/www") for link in links[0]])
        users = [
            source.partition(":")[0] for source, target, type_ in links[0] if target == "app.js:listen:Function" and type_ == EdgeType.CALLS
        ]
        assert users == ["admin/start.js", path, "web/start.js"]
    assert said[0] == said[1]


def test_a_review_tells_what_a_program_still_calls(git_repo) -> None:
    from code_intel.review.engine import review  # the whole engine: only this test needs it

    said = []
    for path in ("bin/www", "bin/www.js"):
        repo = git_repo(path.replace("/", "+"))
        repo.write("package.json", PLAIN)
        repo.write("app.js", APP)
        repo.write(path, WWW)
        before = repo.commit("before")
        repo.write("app.js", "const cost = () => 1;\nmodule.exports = { cost };\n")
        after = repo.commit("after")
        found = review(repo.path, base=before, head=after).findings
        said.append(
            sorted(str((f.rule, f.severity, f.title, [(e.path, e.line) for e in f.evidence])).replace(path, "PROGRAM") for f in found)
        )
    assert said[0] == said[1] and any("PROGRAM" in row for row in said[0])


def test_a_review_knows_a_comment_in_a_program(git_repo) -> None:
    from code_intel.review.own_code import quiet_lines

    text = WWW.replace("function start", "// it listens\nfunction start").encode()
    assert quiet_lines("bin/www", text) == quiet_lines("bin/www.js", text) >= {4}
    assert quiet_lines("bin/stop", b"#!/bin/sh\n# text\n") == set()


def test_a_search_knows_a_comment_in_a_program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from code_intel.db import GraphStore
    from code_intel.freshness.revisions import resolve_graph
    from code_intel.skills.sites import find_sites

    said = []
    for path in ("bin/www", "bin/www.js"):
        repo, db = Repo(tmp_path / path.replace("/", "-")), tmp_path / f"{path[4:]}-out/graph.db"
        text = WWW.replace("  return listen(port);", "  const $listen = 1; // then listen(port) is asked\n  return listen(port);")
        for name, content in {"app.js": APP, path: text, "package.json": PLAIN}.items():
            repo.write(name, content)
        repo.commit("one")
        build(repo.path, db, incremental=False)
        with GraphStore(resolve_graph(db)) as store:
            store.init_db(read_only=True)
            said.append(
                json.dumps(find_sites(store, "app.js:listen:Function", repo.path).as_dict(), sort_keys=True).replace(path, "PROGRAM")
            )
    assert said[0] == said[1] and "PROGRAM" in said[0]


@pytest.mark.parametrize(
    ("ending", "text"),
    [
        (".js", "#!/usr/bin/env node\nconst url = (id) => BASE + '/orders/' + id;\nconst n = 1; // asks /api/orders/5\n"),
        (".py", "#!/usr/bin/env python3\nurl = BASE + '/orders/' + str(5)\nn = 1  # asks /api/orders/5\n"),
    ],
)
def test_a_program_asks_for_a_route_where_a_file_with_an_ending_does(tmp_path: Path, ending: str, text: str) -> None:
    """In its code, and not in a comment behind it."""
    for path in ("bin/ask", f"bin/ask{ending}"):
        assert _asking(tmp_path / path.replace("/", "+"), {"src/server.ts": ORDERS, path: text}) == {(path, 2)}


@pytest.mark.parametrize(
    ("ending", "text"),
    [
        (".js", "#!/usr/bin/env node\nconsole.log('all done');\nemit('done');\n"),
        (".py", "#!/usr/bin/env python3\nprint('all done')\nemit('done')\n"),
    ],
)
def test_a_text_with_more_words_in_a_program_is_no_event(tmp_path: Path, ending: str, text: str) -> None:
    """In code the whole text between the quotes counts. In settings, ``- event: done``, each word can be one."""
    for path in ("bin/end", f"bin/end{ending}"):
        assert _asking(tmp_path / path.replace("/", "+"), {"src/server.ts": SOCKET, path: text}) == {(path, 3)}


def test_a_program_in_node_modules_and_a_link_to_one_are_left_out(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in {"app.js": APP, "src/www.js": WWW, "node_modules/x/bin/x": WWW}.items():
        repo.write(path, text)
    (repo.path / "bin").mkdir()
    (repo.path / "bin/www").symlink_to("../src/www.js")
    subprocess.run(["git", "add", "-Af"], cwd=repo.path, check=True)
    build(repo.path, tmp_path / "out/graph.db", incremental=False)
    assert _files(load(tmp_path / "out/graph.db")) == {"app.js", "src/www.js"}


def _links(graph: KnowledgeGraph, kind: EdgeType) -> set[tuple[str, str, float]]:
    return {(e.source_id, e.target_id, e.confidence) for e in graph.iter_edges() if e.type == kind}


def test_a_command_beside_the_sources_leaves_what_the_settings_say_of_a_build(tmp_path: Path) -> None:
    """TypeScript compiles no file without an ending, so the sources of the package are ``src`` alone and ``dist`` repeats it."""
    core = {
        "packages/core/package.json": '{"name": "@shop/core", "main": "dist/index.js"}\n',
        "packages/core/tsconfig.json": '{"compilerOptions": {"outDir": "dist", "module": "commonjs"}}\n',
        "packages/core/src/index.ts": "export function build(): number {\n  return 1;\n}\n",
        "packages/core/src/cli.ts": "export function run(argv: string[]): number {\n  return argv.length;\n}\n",
    }
    others = {
        "package.json": '{"name": "shop", "private": true, "workspaces": ["packages/*"]}\n',
        "packages/web/package.json": '{"name": "@shop/web", "dependencies": {"@shop/core": "*"}}\n',
        "packages/web/src/use.ts": "import { build } from '@shop/core';\nexport function use(): number {\n  return build();\n}\n",
    }
    command = {"packages/core/bin/shop": "#!/usr/bin/env node\nconst { run } = require('../dist/cli');\nrun(process.argv);\n"}
    graph = build_graph(tmp_path, {**core, **others, **command})
    use = ("packages/web/src/use.ts:use:Function", "packages/core/src/index.ts:build:Function", 1.0)
    run = ("packages/core/bin/shop:shop:File", "packages/core/src/cli.ts:run:Function", 1.0)
    assert {use, run} <= _links(graph, EdgeType.CALLS)


SHIM_SOURCE = "export function parse(argv: string[]): string[] {\n  return argv;\n}\nexport function main(argv: string[]): number {\n  return argv.length;\n}\n"


@pytest.mark.parametrize("built", ["../dist/bin/shop.js", "./shop.js"])
def test_a_typescript_import_means_the_source_and_not_the_command_beside_it(tmp_path: Path, built: str) -> None:
    files = {
        "package.json": '{"name": "shop", "bin": {"shop": "bin/shop"}}\n',
        "tsconfig.json": '{"compilerOptions": {"module": "commonjs", "outDir": "dist", "rootDir": "."}}\n',
        "bin/shop.ts": SHIM_SOURCE,
        "bin/shop": f"#!/usr/bin/env node\nconst {{ main }} = require('{built}');\nmain(process.argv);\n",
        "lib/again.ts": "import { parse, main } from '../bin/shop';\nexport function again(): number {\n  return main(parse([]));\n}\n",
        "lib/plain.js": "const shop = require('../bin/shop');\nexports.shop = shop;\n",
    }
    graph = build_graph(tmp_path, files)
    calls = {(source, target) for source, target, sure in _links(graph, EdgeType.CALLS) if sure == 1.0}
    again = "lib/again.ts:again:Function"
    assert {(again, "bin/shop.ts:parse:Function"), (again, "bin/shop.ts:main:Function")} <= calls
    assert ("bin/shop:shop:File", "bin/shop.ts:main:Function") in calls
    imports = {(source.partition(":")[0], target.partition(":")[0]) for source, target, _ in _links(graph, EdgeType.IMPORTS)}
    assert imports == {
        ("lib/again.ts", "bin/shop.ts"),
        ("bin/shop", "bin/shop.ts"),
        ("lib/plain.js", "bin/shop"),
    }  # Node takes the whole name


def test_a_review_follows_a_typescript_import_past_the_command_beside_its_source(git_repo) -> None:
    from code_intel.review.engine import review

    repo = git_repo()
    again = "import { parse } from '../bin/shop';\nexport function again(): number {\n  return parse([]).length;\n}\n"
    shim = "#!/usr/bin/env node\nrequire('./shop.js').main(process.argv);\n"
    for name, text in {"package.json": PLAIN, "bin/shop.ts": SHIM_SOURCE, "bin/shop": shim, "lib/again.ts": again}.items():
        repo.write(name, text)
    before = repo.commit("before")
    repo.write("bin/shop.ts", SHIM_SOURCE[SHIM_SOURCE.index("export function main") :])
    found = review(repo.path, base=before, head=repo.commit("after"))
    assert [f.rule for f in found.findings if any(e.path == "lib/again.ts" for e in f.evidence)] == ["removed-still-referenced"]


@pytest.mark.parametrize("gone", ["what the program calls", "what the program defines", "what the program passes on"])
def test_the_report_of_a_change_counts_a_program_as_a_file_with_an_ending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    said = []
    for path in ("bin/shop", "bin/shop.ts"):
        repo = Repo(tmp_path / path.replace("/", "-"))
        job = "export class Job {\n  size = 1;\n}\n"
        more = "export { other } from '../src/main';\n"
        shop = f"#!/usr/bin/env tsx\nimport {{ main }} from '../src/main';\n{more}\n{job}\nexport function run() {{\n  return main();\n}}\n"
        texts = {
            ".gitignore": ".code-intel/\n",
            "package.json": PLAIN,
            "src/main.ts": "export function main() {\n  return 1;\n}\nexport const other = 1;\n",
            "src/use.js": "import { Job, other } from '../bin/shop';\n\nexport function twice() {\n  return new Job().size * 2;\n}\n\n"
            "export function more() {\n  return other + 1;\n}\n",
            path: shop,
        }
        for name, text in texts.items():
            repo.write(name, text)
        repo.commit("one")
        if gone == "what the program calls":
            repo.write("src/main.ts", "export const other = 1;\n")
        else:
            repo.write(path, shop.replace(job if gone == "what the program defines" else more, ""))
        repo.commit("two")
        monkeypatch.chdir(repo.path)
        build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
        report = CliRunner().invoke(commands, ["diff-impact", "HEAD~1..HEAD"], catch_exceptions=False)
        gate = CliRunner().invoke(commands, ["prepush", "--base", "HEAD~1", "--fail-on", "will-break-outside"], catch_exceptions=False)
        said.append((re.sub(r"[\s─━]+", " ", report.output.replace(path, "PROGRAM")), gate.exit_code))  # a table is as wide as its paths
    assert said[0] == said[1] and said[0][1] == 1
    who = {"what the program calls": "run", "what the program defines": "twice", "what the program passes on": "more"}
    assert f"{who[gone]} " in said[0][0]


def test_a_review_tells_who_took_a_name_that_a_program_passed_on(git_repo) -> None:
    from code_intel.review.engine import review

    said = []
    for path in ("bin/shop", "bin/shop.ts"):
        repo = git_repo(path.replace("/", "+"))
        passes = "export { price } from '../src/price';\n"
        shop = f"#!/usr/bin/env tsx\n{passes}export const other = 1;\n"
        use = "import { price } from '../bin/shop';\nexport function twice() {\n  return price() * 2;\n}\n"
        texts = {
            "package.json": PLAIN,
            "src/price.ts": "export function price(): number {\n  return 1;\n}\n",
            "src/use.js": use,
            path: shop,
        }
        for name, text in texts.items():
            repo.write(name, text)
        before = repo.commit("before")
        repo.write(path, shop.replace(passes, ""))
        found = review(repo.path, base=before, head=repo.commit("after")).findings
        said.append([(f.rule, f.severity, [(e.path.replace(path, "PROGRAM"), e.line) for e in f.evidence]) for f in found])
    assert said[0] == said[1] and any(("src/use.js", 3) in places for _, _, places in said[0])


@pytest.mark.parametrize("more", ["", "function parse() {\n  return 1;\n}\nparse();\n"], ids=["a shim", "one with a function of that name"])
def test_a_source_that_goes_is_missed_although_the_command_beside_it_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, more: str
) -> None:
    from code_intel.review.engine import review

    repo = Repo(tmp_path / "repo")
    texts = {
        ".gitignore": ".code-intel/\n",
        "package.json": PLAIN,
        "bin/shop.ts": SHIM_SOURCE,
        "bin/shop": f"#!/usr/bin/env node\n{more}require('../dist/bin/shop.js');\n",
        "lib/again.ts": "import { parse } from '../bin/shop';\nexport function again(): number {\n  return parse([]).length;\n}\n",
    }
    for name, text in texts.items():
        repo.write(name, text)
    repo.commit("one")
    (repo.path / "bin/shop.ts").unlink()
    repo.commit("two")
    monkeypatch.chdir(repo.path)
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
    for wrong in ("removed-referenced", "will-break-outside", "error"):
        gate = CliRunner().invoke(commands, ["prepush", "--base", "HEAD~1", "--fail-on", wrong], catch_exceptions=False)
        assert gate.exit_code == 1, (wrong, gate.output)
    found = review(repo.path, base="HEAD~1", head="HEAD").findings
    assert any(e.path == "lib/again.ts" for f in found if f.severity == "error" for e in f.evidence)


def test_a_command_in_the_folder_of_a_build_leaves_the_entry_of_the_package_its_source(tmp_path: Path) -> None:
    files = {
        "package.json": '{"name": "shop", "private": true, "workspaces": ["packages/*"]}\n',
        "packages/core/package.json": '{"name": "@shop/core", "main": "bin/index.js"}\n',
        "packages/core/src/index.ts": "export function build(): number {\n  return 1;\n}\n",
        "packages/web/package.json": '{"name": "@shop/web", "dependencies": {"@shop/core": "*"}}\n',
        "packages/web/src/use.ts": "import { build } from '@shop/core';\nexport function use(): number {\n  return build();\n}\n",
    }
    command = {"packages/core/bin/shop": "#!/usr/bin/env node\nconsole.log(1);\n"}
    without, beside = (
        _links(build_graph(tmp_path / name, texts), EdgeType.IMPORTS)
        for name, texts in (("without", files), ("beside", {**files, **command}))
    )
    assert without == beside and any(target.startswith("packages/core/src/index.ts:") for _, target, _ in without)


def test_a_review_of_a_deleted_program_says_what_the_checks_cover(git_repo) -> None:
    from code_intel.review.engine import review

    repo = git_repo()
    for name, text in {"package.json": PLAIN, "app.py": "x = 1\n", "bin/www": WWW}.items():
        repo.write(name, text)
    before = repo.commit("before")
    repo.remove("bin/www")
    notes = review(repo.path, base=before, head=repo.commit("after")).notes
    assert any("signature checks cover Python and Go" in note for note in notes)


def test_a_bundle_without_an_ending_is_left_out(tmp_path: Path) -> None:
    bundle = "#!/usr/bin/env node\n" + ";".join(f"function a{n}(b){{return b+{n}}}" for n in range(60)) + "\n"
    assert _files(build_graph(tmp_path, {"app.js": APP, "bin/bundle": bundle, "bin/www": WWW})) == {"app.js", "bin/www"}


def test_the_only_program_of_node_in_a_python_project_is_in_the_graph(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path, {"shop.py": "def price():\n    return 1\n", "bin/www": WWW.replace("const { listen } = require('../app');", "")}
    )
    assert _files(graph) == {"shop.py", "bin/www"}


def test_a_program_of_zx_imports_as_a_module(tmp_path: Path) -> None:
    """The package gives each way of loading a file of its own."""
    package = {"name": "@shop/kit", "exports": {"import": "./one.js", "require": "./two.js"}}
    files = {
        "package.json": '{"name": "shop", "private": true, "workspaces": ["packages/*"]}\n',
        "packages/kit/package.json": json.dumps(package),
        "packages/kit/one.js": "export function price() {\n  return 1;\n}\n",
        "packages/kit/two.js": "exports.price = () => 2;\n",
        "packages/run/package.json": '{"name": "@shop/run", "dependencies": {"@shop/kit": "*"}}\n',
        "packages/run/bin/go": "#!/usr/bin/env zx\nimport { price } from '@shop/kit';\n\nprice();\n",
    }
    calls = _links(build_graph(tmp_path, files), EdgeType.CALLS)
    assert ("packages/run/bin/go:go:File", "packages/kit/one.js:price:Function", 1.0) in calls


def test_the_review_and_the_graph_find_the_same_file(tmp_path: Path) -> None:
    from pipeline.ts_modules import ModuleResolver, relative_import

    files = {"src/shop.js", "src/shop.ts", "bin/go", "bin/go.js", "bin/only"}
    resolver = ModuleResolver(tmp_path, files)
    for importing in ("lib/a.js", "lib/a.ts", "lib/a.mjs", "lib/a.vue"):
        for specifier in ("../src/shop.js", "../src/shop", "../bin/go", "../bin/go.js", "../bin/only", "../bin/", "../bin/none"):
            found = resolver.resolve(specifier, importing)
            assert (found.path if found is not None else None) == relative_import(specifier, importing, files), (importing, specifier)
    assert relative_import("../bin/go", "lib/a.js", files) == "bin/go" and relative_import("../bin/go", "lib/a.ts", files) == "bin/go.js"
