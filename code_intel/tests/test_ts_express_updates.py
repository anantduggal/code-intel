"""Compare every published route update with an independent build, notes included."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from code_intel.tests.differential import Repo, build, load
from code_intel.tests.test_frameworks_ts import _routes as _handlers
from code_intel.tests.test_frameworks_ts import _same_store
from code_intel.tests.test_ts_chained_apps import _routes
from pipeline import file_state
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.ts_express import ExpressPlugin
from pipeline.frameworks.ts_route_inputs import Inputs, Reader


def _updates(tmp_path: Path, files: dict[str, str], edits: list[tuple[str, str | None, set[str]]]) -> list[set[str]]:
    repo = Repo(tmp_path / "repo")
    db = tmp_path / "incremental" / "graph.db"
    for name, text in files.items():
        repo.write(name, text)
    for n in range(10):
        repo.write(f"item{n}.ts", f"export const item{n} = {n};\n")
    repo.commit("before")
    reads = []
    with patch.object(file_state, "CLOCK_TICK_NS", 0):
        build(repo.path, db, incremental=False)
        for n, (path, source, routes) in enumerate(edits):
            if source is None:
                (repo.path / path).unlink()
            else:
                repo.write(path, source)
            repo.commit(f"edit {n}")
            with patch.object(ExpressPlugin, "_scan", autospec=True, side_effect=ExpressPlugin._scan) as scan:
                assert "Incremental build complete" in build(repo.path, db, incremental=True)
                reads.append({call.args[2] for call in scan.call_args_list})
            fresh = tmp_path / f"fresh{n}" / "graph.db"
            build(repo.path, fresh, incremental=False)
            _same_store(db, fresh)
            assert _routes(load(db)) == routes
    return reads


def test_shared_prefix_and_new_writer(tmp_path: Path) -> None:
    files = {"options/index.ts": 'export const opts = {prefix:"/old"};\n', "barrel.ts": 'export {opts} from "./options";\n'}
    for name in ("a", "b"):
        files[name + ".ts"] = (
            f'import Fastify from "fastify";\nimport {{opts}} from "./barrel";\nimport {{shop}} from "./shop{name}";\nconst app=Fastify();\napp.register(shop, opts);\n'
        )
        files["shop" + name + ".ts"] = (
            f'import type {{FastifyInstance}} from "fastify";\nexport function shop(app:FastifyInstance) {{ app.get("/{name}",list); }}\nfunction list() {{}}\n'
        )
    old = {"GET /old/a", "GET /old/b"}
    edits = [
        ("item0.ts", "export const item0=42;", old),
        ("writer.ts", 'import {opts} from "./barrel";\nopts.prefix="/written";\n', {"GET /a?", "GET /b?"}),
        ("writer.ts", None, old),
        ("writer.test.ts", 'import {opts} from "./barrel";\nopts.prefix="/test";\n', old),
        ("writer.test.ts", None, old),
        ("options/index.ts", 'export const opts = {prefix:"/moved"};\n', {"GET /moved/a", "GET /moved/b"}),
        ("options/index.ts", files["options/index.ts"], old),
        ("options.ts", 'export const opts={prefix:"/new"};\n', {"GET /new/a", "GET /new/b"}),
        ("options.ts", None, old),
    ]
    assert _updates(tmp_path, files, edits) == [set(), *[{"a.ts", "b.ts"}] * 8]


def test_install_cycle_loses_its_last_seed(tmp_path: Path) -> None:
    app = 'import express from "express";\nimport {mount} from "./first";\nconst app=express();\nmount(app);\n'
    files = {
        "app.ts": app,
        "first.ts": 'import {next} from "./second";\nexport function mount(on) {next(on);}\n',
        "second.ts": 'import {mount} from "./first";\nexport function next(on) {on.get("/x", guard, list); mount(on);}\nfunction guard() {}\nfunction list() {}\n',
        "client.ts": 'fetch("/x");\n',
    }
    edits = [("item1.ts", "export const k=3;", {"GET /x"}), ("app.ts", app.replace("mount(app);", ""), set()), ("app.ts", app, {"GET /x"})]
    assert _updates(tmp_path, files, edits) == [set(), {"app.ts"}, {"app.ts", "first.ts", "second.ts"}]


def test_parent_and_imported_handler(tmp_path: Path) -> None:
    app = 'import { Hono } from "hono";\nimport child from "./child";\nconst app = new Hono();\napp.route("/v1",child);\n'
    files = {
        "app.ts": app,
        "child.ts": 'import { Hono } from "hono";\nimport {list} from "./handler";\nconst child = new Hono();\nchild.get("/",list);\nexport default child;\n',
        "handler.ts": 'export {list} from "./one";\n',
        "one.ts": "export function list() {}\n",
        "two.ts": "export function list() {}\n",
    }
    reads = _updates(
        tmp_path, files, [("app.ts", app.replace("/v1", "/v2"), {"GET /v2"}), ("handler.ts", 'export {list} from "./two";\n', {"GET /v2"})]
    )
    assert reads == [{"app.ts"}, set()]


def test_corrupt_or_obsolete_variant_is_replaced(tmp_path: Path) -> None:
    app = 'import express from "express";\nconst app=express();\napp.get("/x",list);\nfunction list() {}\n'
    original = FrameworkCtx.replace_notes
    damaged = iter(["truncate", "span", "obsolete", None])

    def alter(ctx: FrameworkCtx, path: str, reader: str):
        old, current = original(ctx, path, reader)
        if path == "app.ts" and old and (kind := next(damaged, None)):
            key, record = next(iter(old.items()))
            if kind == "truncate":
                record = record[:-10]
            elif kind == "obsolete":
                record = "old:" + record
            else:
                _, payload = record.split(":", 1)
                queries, result = json.loads(payload)
                result[3][0][1][0][2][1] += 1
                payload = json.dumps([queries, result])
                record = Inputs(ctx).stamp(path, key, payload, list(map(tuple, queries))) + ":" + payload
            return {key: record}, current
        return old, current

    with patch.object(FrameworkCtx, "replace_notes", alter):
        reads = _updates(tmp_path, {"app.ts": app}, [("item1.ts", f"export const k={i};", {"GET /x"}) for i in range(4)])
    assert reads == [{"app.ts"}] * 3 + [set()]


def test_settings_change_import_target_without_editing_reader(tmp_path: Path) -> None:
    settings = '{"compilerOptions":{"paths":{"@opts":["./old"]}}}\n'
    old = 'export const path="/old";\n'
    files = {
        "app.ts": 'import express from "express";\nimport {path} from "@opts";\nconst app=express();\napp.get(path, list);\nfunction list() {}\n',
        "old.ts": old,
        "new.ts": old.replace("old", "new"),
        "tsconfig.json": settings,
    }
    assert _updates(tmp_path, files, [("tsconfig.json", settings.replace("old", "new"), {"GET /new"})]) == [{"app.ts"}]


def test_factory_package_changes(tmp_path: Path) -> None:
    files = {
        "app.ts": 'import express from "./factory";\nimport {Router} from "express";\nconst app=express();\napp.get("/x", list);\nfunction list() {}\n',
        "factory/index.ts": "export default function express() {}\n",
        "factory/package.json": '{"name":"local"}\n',
    }
    assert _updates(
        tmp_path,
        files,
        [("factory/package.json", '{"name":"express"}\n', {"GET /x"}), ("factory/package.json", '{"name":"other"}\n', set())],
    ) == [{"app.ts"}, {"app.ts"}]


def test_guard_lookup_changes_without_source_edit(tmp_path: Path) -> None:
    app = (
        'import express from "express";\nconst app = express();\nconst child = express.Router();\n'
        'function guard() {}\nfunction list() {}\napp.use(guard, child);\nchild.get("/x", list);\n'
    )
    original = FrameworkCtx.symbol

    def lookup(ctx, path, local, kinds=None):
        if local == "guard" and ctx.source("item1.ts") == b"export const removed = true;":
            return None
        return original(ctx, path, local, kinds)

    untracked = []

    def guarded(reader: Reader, name: str):
        if name == "graph":
            untracked.append(name)
            raise AssertionError("private route scanner read the graph directly")
        return object.__getattribute__(reader, name)

    with patch.object(FrameworkCtx, "symbol", lookup), patch.object(Reader, "__getattribute__", guarded):
        reads = _updates(
            tmp_path,
            {"app.ts": app},
            [
                ("item1.ts", "export const removed = true;", {"GET /x?"}),
                ("item1.ts", "export const removed = false;", {"GET /x"}),
            ],
        )
    assert reads == [{"app.ts"}, {"app.ts"}]
    assert not untracked


@pytest.mark.parametrize(("edited", "other"), [("a.ts", "b.ts"), ("b.ts", "a.ts")])
def test_equal_files_keep_their_own_route_handlers(tmp_path: Path, edited: str, other: str) -> None:
    # Identical files share a syntax tree. Changing a name at the same byte span must not redirect the other file's saved handler.
    source = (
        'import express from "express";\nconst app = express();\napp.get("/x", one);\n'
        "export function one() { return 1; }\nexport function two() { return 2; }\n"
    )
    files = {edited: source, other: source, "package.json": '{"dependencies":{"express":"5"}}'}
    changed = source.replace('"/x", one', '"/x", two')
    assert _updates(tmp_path, files, [(edited, changed, {"GET /x"})]) == [{edited}]
    handlers = _handlers(load(tmp_path / "incremental" / "graph.db"))
    assert handlers["GET", "/x"] == {f"{edited}:two:Function", f"{other}:one:Function"}
