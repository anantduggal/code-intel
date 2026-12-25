"""Which file an import means, read from the project's own configuration."""

import json
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.graph_fixture import build_graph
from pipeline.ts_modules import _NODE, ModuleResolver, relative_import
from pipeline.ts_parser import _extract_ts_symbols, _Surroundings, parse_file


def _resolver(root: Path, files: Mapping[str, object]) -> ModuleResolver:
    """Files with text or JSON; a name alone (None) is an empty source file."""
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content if isinstance(content, str) else json.dumps(content) if content is not None else "")
    return ModuleResolver(root, [f for f in files if not f.endswith((".json", ".yaml", ".d.ts"))])


def _answers(modules: ModuleResolver, importing: str, specifiers: list[str]) -> list[str | None]:
    return [found.path if (found := modules.resolve(s, importing)) is not None else None for s in specifiers]


def test_relative_imports(tmp_path: Path) -> None:
    files = ["a/x.ts", "a/x.js", "a/view.tsx", "a/dir/index.ts", "a/only.mjs", "index.ts", "a/data.v1.ts"]
    modules = _resolver(tmp_path, dict.fromkeys([*files, "a/use.ts"]))
    asked = ["./x", "./x.js", "./view.js", "./dir", "./dir/", "./only.mjs", "..", "../", "..//a/x", "./data.v1", "./none", "../../x"]
    assert _answers(modules, "a/use.ts", asked) == [
        "a/x.ts", "a/x.ts", "a/view.tsx", "a/dir/index.ts", "a/dir/index.ts", "a/only.mjs", "index.ts", "index.ts", "a/x.ts", "a/data.v1.ts",
        None, None,
    ]  # fmt: skip


def test_an_import_of_a_folder_is_not_one_of_the_file_beside_it(tmp_path: Path) -> None:
    files = ["a.ts", "a/index.ts", "a/b.ts", "a/b/index.ts", "a/b/use.ts", "index.ts"]
    modules = _resolver(tmp_path, dict.fromkeys(files))
    asked = {"..": "a/index.ts", "../": "a/index.ts", "../.": "a/index.ts", ".": "a/b/index.ts", "../b": "a/b.ts", "../b/": "a/b/index.ts",
             "../../a": "a.ts", "../../a/": "a/index.ts", "../..": "index.ts", "../../": "index.ts", "../../../a": None}  # fmt: skip
    assert dict(zip(asked, _answers(modules, "a/b/use.ts", list(asked)), strict=True)) == asked
    assert {s: relative_import(s, "a/b/use.ts", set(files)) for s in asked} == asked


def test_a_configuration_that_is_empty_marked_or_not_text(tmp_path: Path) -> None:
    alias = {"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./lib/*"]}}}
    configs = {
        "none": json.dumps({"extends": "../base.json", "compilerOptions": None}).encode(),
        "marked": b"\xef\xbb\xbf" + json.dumps({"extends": "../base.json"}).encode(),
        "latin": b'{"extends": "../base.json" /* caf\xe9 */}',
        "numbers": b'{"compilerOptions": {"baseUrl": 1, "paths": []}}',
    }
    modules = _resolver(tmp_path, {"base.json": alias, "lib/one.ts": None, **{f"{name}/use.ts": None for name in configs}})
    for name, content in configs.items():
        (tmp_path / name / "tsconfig.json").write_bytes(content)
    found = {name: _answers(modules, f"{name}/use.ts", ["@/one"])[0] for name in configs}
    assert found == {"none": "lib/one.ts", "marked": "lib/one.ts", "latin": "lib/one.ts", "numbers": None}


@pytest.mark.parametrize("target", ["./*", "*", "../app/*"])
def test_the_alias_of_the_nearest_tsconfig(tmp_path: Path, target: str) -> None:
    files = {
        "tsconfig.json": {"compilerOptions": {"paths": {"@/*": ["./wrong/*"]}}},
        "app/tsconfig.json": {
            "compilerOptions": {"paths": {"@/*": [target], "@/lib/*": ["./other/*", "./lib/*"], "one": ["./lib/one.ts"]}}
        },
        "app/lib/one.ts": None,
        "app/other/two.ts": None,
        "app/lib/two.ts": None,
        "app/page/deep/use.ts": None,
        "wrong/lib/one.ts": None,
        "wrong/page/deep/use.ts": None,
    }
    modules = _resolver(tmp_path, files)
    asked = ["@/lib/one", "@/lib/two", "one", "@/page/deep/use", "@/none"]
    assert _answers(modules, "app/page/deep/use.ts", asked) == [
        "app/lib/one.ts",
        "app/other/two.ts",
        "app/lib/one.ts",
        "app/page/deep/use.ts",
        None,
    ]


def test_paths_start_at_the_file_that_declares_them_or_at_the_base_url(tmp_path: Path) -> None:
    files = {
        "tsconfig.base.json": {"compilerOptions": {"paths": {"#shared/*": ["shared/*"]}}},
        "app/tsconfig.json": {"extends": "../tsconfig.base.json"},
        "site/tsconfig.json": {"compilerOptions": {"baseUrl": "src", "paths": {"~/*": ["*"]}}},
        "shared/a.ts": None,
        "app/shared/a.ts": None,
        "site/src/lib/b.ts": None,
        "both/tsconfig.json": {"files": [], "references": [{"path": "./tsconfig.app.json"}]},
        "both/tsconfig.app.json": '{ // the app\n "compilerOptions": {"paths": {"@/*": ["./src/*"]}} }',
        "both/src/c.ts": None,
    }
    modules = _resolver(tmp_path, files)
    assert _answers(modules, "app/use.ts", ["#shared/a"]) == ["shared/a.ts"]
    assert _answers(modules, "site/src/use.ts", ["~/lib/b", "lib/b"]) == ["site/src/lib/b.ts", "site/src/lib/b.ts"]
    assert _answers(modules, "both/src/use.ts", ["@/c"]) == ["both/src/c.ts"]


_WORKSPACES = {
    "pnpm": {"pnpm-workspace.yaml": "packages:\n  - packages/*\n  - '!packages/old'\n", "package.json": {"name": "root"}},
    "npm": {"package.json": {"name": "root", "workspaces": ["packages/*", "!packages/old"]}},
    "yarn": {"package.json": {"name": "root", "workspaces": {"packages": ["./packages/*", "!./packages/old"]}}},
}


@pytest.mark.parametrize("kind", _WORKSPACES)
def test_a_package_of_the_workspace(tmp_path: Path, kind: str) -> None:
    files = {
        **_WORKSPACES[kind],
        "packages/tools/package.json": {"name": "@shop/tools", "version": "2.1.0"},
        "packages/tools/lib/index.ts": None,
        "packages/tools/lib/x.ts": None,
        "packages/tools/src/x.ts": None,
        "packages/old/package.json": {"name": "@shop/old"},
        "packages/old/index.ts": None,
        "packages/app/package.json": {"name": "app", "dependencies": {"@shop/tools": "workspace:*"}},
        "packages/app/use.ts": None,
        "packages/pinned/use.ts": None,
        "packages/pinned/package.json": {"name": "pinned", "dependencies": {"@shop/tools": "^1.0.0"}},
        "packages/ranged/use.ts": None,
        "packages/ranged/package.json": {"name": "ranged", "dependencies": {"@shop/tools": "^2.0.0"}},
        "beside/package.json": {"name": "beside", "dependencies": {"@shop/tools": "2.1.0"}},
        "fixture/package.json": {"name": "fixture", "dependencies": {"left": "1"}},
    }
    modules = _resolver(tmp_path, files)
    # a folder called lib is source when it holds source, whatever the package is called
    assert _answers(modules, "packages/app/use.ts", ["@shop/tools/lib/x", "@shop/old", "left", "@shop/toolset"]) == [
        "packages/tools/lib/x.ts", None, None, None,
    ]  # fmt: skip
    assert _answers(modules, "packages/pinned/use.ts", ["@shop/tools/lib/x"]) == [None]  # another version, from the registry
    assert _answers(modules, "packages/ranged/use.ts", ["@shop/tools/lib/x"]) == ["packages/tools/lib/x.ts"]
    assert _answers(modules, "beside/use.ts", ["@shop/tools/lib/x"]) == [None]  # no member, so from the registry
    assert _answers(modules, "fixture/use.ts", ["@shop/tools/lib/x", "@shop/old"]) == ["packages/tools/lib/x.ts", None]


def test_a_workspace_that_is_a_member_of_another(tmp_path: Path) -> None:
    def package(name: str, *wanted: str, **more: object) -> dict[str, object]:
        return {"name": name, "main": "index.ts", "dependencies": dict.fromkeys(wanted, "workspace:^"), **more}

    folders = {
        "": package("root", workspaces=["packages/*"]),
        "packages/files": package("files", "helper"),
        "packages/checks": package("checks", workspaces=["parts/*"]),
        "packages/checks/parts/core": package("core", "files", "helper", "other", "apart"),
        "packages/checks/parts/helper": package("helper"),
        "packages/checks/parts/app": {"dependencies": {"files": "workspace:^"}},  # a package without a name
        "packages/checks/other": package("other"),  # in no pattern
        "apart": package("apart", workspaces=["parts/*"]),  # no member of the root's workspace
        "apart/parts/own": package("own", "files", "apart"),
    }
    modules = _resolver(
        tmp_path, {f"{f}/{n}".lstrip("/"): c for f, p in folders.items() for n, c in (("package.json", p), ("index.ts", None))}
    )
    asked = ["files", "helper", "other", "apart"]
    assert _answers(modules, "packages/checks/parts/core/index.ts", asked) == [
        "packages/files/index.ts",
        "packages/checks/parts/helper/index.ts",
        None,
        None,
    ]
    assert _answers(modules, "packages/checks/parts/app/index.ts", ["files"]) == ["packages/files/index.ts"]
    assert _answers(modules, "packages/files/index.ts", ["helper"]) == ["packages/checks/parts/helper/index.ts"]
    assert _answers(modules, "apart/parts/own/index.ts", asked) == [None, None, None, "apart/index.ts"]


def test_a_dependency_by_path_and_a_package_that_imports_itself(tmp_path: Path) -> None:
    files = {
        "package.json": {"name": "shop", "exports": {".": "./src/index.ts", "./cart": "./src/cart.ts"}, "imports": {"#db": "./src/db.ts"}},
        "src/index.ts": None,
        "src/cart.ts": None,
        "src/db.ts": None,
        "example/package.json": {"dependencies": {"shop": "file:.."}},
    }
    modules = _resolver(tmp_path, files)
    for importing in ("src/cart.ts", "example/use.ts"):
        assert _answers(modules, importing, ["shop", "shop/cart", "shop/db"]) == ["src/index.ts", "src/cart.ts", None]
    assert _answers(modules, "src/cart.ts", ["#db"]) == ["src/db.ts"]


_SRC = {"p/tsconfig.json": {"include": ["src"]}}
_BUILT = {
    "folders named": (
        {"exports": {".": "./out/main.js", "./a": {"types": "./out/deep/a.d.ts", "import": "./out/deep/a.js"}}},
        {
            "p/tsconfig.build.json": {"compilerOptions": {"rootDir": "code/src", "outDir": "out"}},
            "p/code/src/main.ts": None,
            "p/code/src/deep/a.ts": None,
        },
        ["p/code/src/main.ts", "p/code/src/deep/a.ts"],
        False,
    ),
    "root worked out": (
        {"main": "./lib/index.js", "exports": {".": "./lib/index.js", "./a": "./lib/a/index.js"}},
        {
            "p/tsconfig.json": {"include": ["code"], "compilerOptions": {"outDir": "lib"}},
            "p/code/index.ts": None,
            "p/code/a/index.ts": None,
            "p/x/index.ts": None,
        },
        ["p/code/index.ts", "p/code/a/index.ts"],
        False,
    ),
    "layout since TypeScript 6": (
        {"exports": {".": "./lib/code/index.js", "./a": "./lib/code/a/index.js"}},
        {
            "p/tsconfig.json": {"include": ["code"], "compilerOptions": {"outDir": "lib"}},
            "p/code/index.ts": None,
            "p/code/a/index.ts": None,
        },
        ["p/code/index.ts", "p/code/a/index.ts"],
        False,
    ),
    "bundled": (
        {"exports": {".": "./dist/index.js", "./a": "./dist/a/index.js"}},
        {**_SRC, "p/src/index.ts": None, "p/src/a/index.ts": None, "p/scripts/index.ts": None},
        ["p/src/index.ts", "p/src/a/index.ts"],
        False,
    ),
    "formats": (
        {
            "exports": {
                ".": {"import": "./dist/esm/index.mjs", "require": "./dist/cjs/index.cjs"},
                "./*": {"import": "./dist/esm/*.mjs", "require": "./dist/cjs/*.cjs"},
            }
        },
        {**_SRC, "p/src/index.ts": None, "p/src/a.ts": None},
        ["p/src/index.ts", "p/src/a.ts"],
        False,
    ),
    "an entry nobody has": (
        {"exports": {".": "./dist/index.js", "./a": "./dist/a/index.js"}},
        {**_SRC, "p/src/index.ts": None},
        ["p/src/index.ts", None],
        False,
    ),
    "nothing says where the source is": (
        {"exports": {".": "./dist/index.js", "./a": "./dist/a.js"}},
        {"p/src/a.ts": None, "p/test/a.ts": None, "p/src/index.ts": None},
        ["p/src/index.ts", None],
        True,
    ),
    "source named": (
        {"source": "./code/start.ts", "main": "./dist/index.js"},
        {"p/code/start.ts": None, "p/src/index.ts": None},
        ["p/code/start.ts", None],
        False,
    ),
}


@pytest.mark.parametrize("case", _BUILT)
def test_an_entry_that_is_compiled_stands_for_its_source(tmp_path: Path, case: str) -> None:
    package, sources, expected, guess = _BUILT[case]
    files = {
        "package.json": {"workspaces": ["p", "app"], "name": "root"},
        "p/package.json": {"name": "p", **package},
        **sources,
        "app/package.json": {"name": "app", "dependencies": {"p": "*"}},
        "app/use.ts": None,
    }
    modules = _resolver(tmp_path, files)
    assert _answers(modules, "app/use.ts", ["p", "p/a"]) == expected
    entry = modules.resolve("p", "app/use.ts")
    assert entry is not None and entry.guess is guess
    own = modules.resolve("p", "p/src/other.ts")
    assert own is None or not own.guess


_OUTPUT = {
    "the tsconfig says where it is built from": (
        {"p/tsconfig.json": {"include": ["src"], "compilerOptions": {"rootDir": "src", "outDir": "dist"}}},
        {"main": "dist/index.js"},
        False,
    ),
    "a bundler writes it": ({"p/tsconfig.json": {"include": ["src"]}}, {"exports": {".": {"default": "./dist/index.js"}}}, False),
    "nothing says it": ({}, {"main": "dist/index.js"}, True),
}


@pytest.mark.parametrize("case", _OUTPUT)
def test_a_path_to_the_build_stands_for_the_source(tmp_path: Path, case: str) -> None:
    """Tests that run against the build import it by its path, and nobody commits the build."""
    config, package, guess = _OUTPUT[case]
    sources = {"p/src/index.ts": None, "p/src/util/query.ts": None, "p/test/node/use.test.ts": None}
    modules = _resolver(tmp_path, {**config, "p/package.json": {"name": "p", **package}, **sources})
    asked = ["../../dist/index.js", "../../dist", "../..", "../../dist/util/query.js", "../../dist/none.js", "../../made/index.js"]
    folder = "p/src/index.ts" if "main" in package else None  # Node reads no ``exports`` for a path
    expected = ["p/src/index.ts", "p/src/index.ts", folder, "p/src/util/query.ts", None, None]
    assert _answers(modules, "p/test/node/use.test.ts", asked) == expected
    entry = modules.resolve("../../dist/index.js", "p/test/node/use.test.ts")
    assert entry is not None and entry.guess is guess


def test_a_test_that_runs_against_the_build_calls_the_source(tmp_path: Path) -> None:
    files = {
        "package.json": '{"name": "p", "main": "dist/index.js"}',
        "tsconfig.json": '{"include": ["src"], "compilerOptions": {"rootDir": "src", "outDir": "dist"}}',
        "src/index.ts": 'export * from "./builder.js"\n',
        "src/builder.ts": "export class Builder { where() { return this } }\n",
        "test/builder.test.ts": 'import { Builder } from "../dist/index.js"\nexport function check() { new Builder().where() }\n',
    }
    g = build_graph(tmp_path, files)
    links = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in g.iter_edges() if e.type == EdgeType.CALLS}
    assert links == {("check", "Builder"), ("check", "Builder.where")}


def test_a_guessed_entry_gives_possible_links_only(tmp_path: Path) -> None:
    files = {
        "package.json": '{"workspaces": ["p", "app"]}',
        "p/package.json": '{"name": "p", "main": "./dist/index.js"}',
        "p/src/index.ts": 'import { helper } from "./helper"\nexport function run() { return helper() }\n',
        "p/src/helper.ts": "export function helper() { return 1 }\n",
        "app/package.json": '{"name": "app", "dependencies": {"p": "*"}}',
        "app/use.ts": 'import { run } from "p"\nexport function main() { return run() }\n',
    }
    for told, sure in (({}, False), ({"p/tsconfig.json": '{"include": ["src"]}'}, True)):
        g = build_graph(tmp_path / str(sure), {**files, **told})
        links = {(e.source_id.split(":")[1], e.target_id.split(":")[1]): e.confidence for e in g.iter_edges() if e.type == EdgeType.CALLS}
        assert links == {("run", "helper"): 1.0, ("main", "run"): 1.0 if sure else 0.5}


def test_what_a_guessed_entry_holds_is_only_possibly_used(tmp_path: Path) -> None:
    """``made`` depends on ``run`` as surely as the file calls it, and a constant is no surer than a function."""
    files = {
        "package.json": '{"workspaces": ["p", "app"]}',
        "p/package.json": '{"name": "p", "main": "./dist/index.js"}',
        "p/src/index.ts": "export const LIMIT = 3\nexport function run() { return LIMIT }\n",
        "app/package.json": '{"name": "app", "dependencies": {"p": "*"}}',
        "app/use.ts": 'import { LIMIT, run } from "p"\nexport const made = run()\nexport function main() { return LIMIT }\n',
    }
    for told, sure in (({}, False), ({"p/tsconfig.json": '{"include": ["src"]}'}, True)):
        g = build_graph(tmp_path / str(sure), {**files, **told})
        links = {
            (e.source_id.split(":")[1], e.target_id.split(":")[1]): e.confidence
            for e in g.iter_edges()
            if e.type in (EdgeType.CALLS, EdgeType.REFERENCES)
        }
        through = 1.0 if sure else 0.5
        assert links == {("run", "LIMIT"): 1.0, ("use.ts", "run"): through, ("made", "run"): through, ("main", "LIMIT"): through}


@pytest.mark.parametrize("first", ["by_name", "by_path"])
def test_an_import_is_a_guess_only_where_it_goes_through_the_entry(tmp_path: Path, first: str) -> None:
    """The same function by the package's name, by the path of its file, and through a file that has it by the name."""
    imports = {"by_name": '"p"', "by_path": '"../p/src/index"', "passed_on": '"./by_name"'}
    order = sorted(imports, key=lambda name: name != first)
    both = ['import { run } from "p"', 'import { help } from "../p/src/index"']  # the second says nothing about the first
    files = {
        "package.json": '{"workspaces": ["p", "app"]}',
        "p/package.json": '{"name": "p", "main": "./dist/index.js"}',
        "p/src/index.ts": "export function run() { return 1 }\nexport function help() { return 1 }\n",
        "app/package.json": '{"name": "app", "dependencies": {"p": "*"}}',
        "app/both.ts": "\n".join([*(both if first == "by_name" else both[::-1]), "export function both() { return run() }\n"]),
        **{
            f"app/{n}{name}.ts": f"import {{ run }} from {imports[name]}\nexport {{ run }}\nexport function {name}() {{ return run() }}\n"
            for n, name in enumerate(order)
        },
    }
    files = {path: text.replace("./by_name", f"./{order.index('by_name')}by_name") for path, text in files.items()}
    edges = list(build_graph(tmp_path, files).iter_edges())
    calls = {e.source_id.split(":")[1]: e.confidence for e in edges if e.type == EdgeType.CALLS}
    assert calls == {"by_name": 0.5, "by_path": 1.0, "passed_on": 0.5, "both": 0.5}
    entry = {
        e.source_id.split(":")[1]: e.confidence
        for e in edges
        if e.type == EdgeType.IMPORTS and e.target_id == "p/src/index.ts:index.ts:File"
    }
    assert entry == {f"{order.index('by_name')}by_name.ts": 0.5, f"{order.index('by_path')}by_path.ts": 0.95, "both.ts": 0.95}


_QUOTA = "export function used() { return 1 }\n"


@pytest.mark.parametrize(
    ("alias", "specifier"), [('"@/*": ["./*"]', "@/lib/quota"), ('"~/*": ["./*"]', "~/lib/quota"), ('"$lib/*": ["./lib/*"]', "$lib/quota")]
)
def test_a_call_through_an_alias_of_any_spelling_is_linked(tmp_path: Path, alias: str, specifier: str) -> None:
    files = {
        "tsconfig.json": '{"compilerOptions": {"paths": {' + alias + "}}}",
        "lib/quota.ts": _QUOTA,
        "app/api/route.ts": f'import {{ used }} from "{specifier}"\nexport function POST() {{ return used() }}\n',
    }
    g = build_graph(tmp_path, files)
    assert [e.source_id for e in g.iter_edges() if e.type == EdgeType.CALLS and e.confidence == 1.0] == ["app/api/route.ts:POST:Function"]


def _uses(specifier: str) -> str:
    return f'import {{ used }} from "{specifier}"\nexport function sell() {{ return used() }}\n'


def _paths(alias: str, target: str) -> str:
    return json.dumps({"compilerOptions": {"paths": {alias: [target]}}})


_WORKSPACE = {
    "package.json": '{"name": "shop", "workspaces": ["packages/*"]}',
    "packages/till/package.json": '{"name": "till", "dependencies": {"quota": "*"}}',
    "packages/quota/package.json": '{"name": "quota", "version": "1.0.0", "main": "quota.ts"}',
    "packages/quota/quota.ts": _QUOTA,
}
_PROJECTS = {
    "a relative path": {"src/use.ts": _uses("./lib/quota"), "src/lib/quota.ts": _QUOTA},
    "an alias of src": {"tsconfig.json": _paths("@/*", "src/*"), "src/use.ts": _uses("@/lib/quota"), "src/lib/quota.ts": _QUOTA},
    "create-next-app with src": {"tsconfig.json": _paths("@/*", "./src/*"), "src/use.ts": _uses("@/lib/quota"), "src/lib/quota.ts": _QUOTA},
    "create-next-app": {"tsconfig.json": _paths("@/*", "./*"), "app/use.ts": _uses("@/lib/quota"), "lib/quota.ts": _QUOTA},
    "another alias": {"tsconfig.json": _paths("~/*", "./src/*"), "src/use.ts": _uses("~/lib/quota"), "src/lib/quota.ts": _QUOTA},
    "baseUrl": {"tsconfig.json": '{"compilerOptions": {"baseUrl": "src"}}', "src/use.ts": _uses("lib/quota"), "src/lib/quota.ts": _QUOTA},
    "npm or yarn workspaces": {**_WORKSPACE, "packages/till/use.ts": _uses("quota")},
}


@pytest.mark.parametrize("files", _PROJECTS.values(), ids=_PROJECTS)
def test_the_usual_ways_to_import_link_the_file_and_the_call(tmp_path: Path, files: dict[str, str]) -> None:
    edges = build_graph(tmp_path, files).iter_edges()
    found = {e.type: e.confidence >= 0.7 for e in edges if "use.ts:" in e.source_id and "quota.ts:" in e.target_id}
    assert found.get(EdgeType.CALLS) and found.get(EdgeType.IMPORTS), found


_TWO_WAYS = {
    "package.json": {"name": "metrics", "type": "module", "exports": {".": {"require": "./sync.cjs", "import": "./async.js"}}},
    "sync.cjs": 'function count() { return "sync" }\nmodule.exports = { count }\n',
    "async.js": 'export function count() { return "async" }\n',
}


def test_how_a_module_is_loaded_decides_which_entry_of_a_package_it_gets(tmp_path: Path) -> None:
    files = {
        **{name: text if isinstance(text, str) else json.dumps(text) for name, text in _TWO_WAYS.items()},
        "view.js": 'import { count } from "metrics"\nexport function view() { return count() }\n',
        "load.cjs": 'const { count } = require("metrics")\nfunction load() { return count() }\nmodule.exports = { load }\n',
        "late.cjs": 'async function late() { const m = await import("metrics"); return m.count() }\nmodule.exports = { late }\n',
    }
    g = build_graph(tmp_path, files)
    calls = {(e.source_id.split(":")[1], e.target_id.split(":")[0]) for e in g.iter_edges() if e.type == EdgeType.CALLS}
    assert calls == {("view", "async.js"), ("load", "sync.cjs"), ("late", "async.js")}
    imports = {(e.source_id.split(":")[0], e.target_id.split(":")[0]) for e in g.iter_edges() if e.type == EdgeType.IMPORTS}
    assert imports == {("view.js", "async.js"), ("load.cjs", "sync.cjs"), ("late.cjs", "async.js")}


@pytest.mark.parametrize(
    ("importing", "tsconfig", "expected"),
    [  # node16 and nodenext were checked with tsc 6.0.3
        ("app/use.ts", {"module": "nodenext"}, "p/sync.ts"),
        ("app/use.mts", {"module": "nodenext"}, "p/async.ts"),
        ("app/use.cts", {"moduleResolution": "bundler"}, "p/sync.ts"),
        ("app/use.ts", {"module": "esnext", "moduleResolution": "bundler"}, "p/async.ts"),
        ("app/use.ts", {}, None),  # nothing says how it is loaded, and the two differ
        ("app/use.ts", {"moduleResolution": "bundler", "customConditions": ["shop"]}, "p/own.ts"),
    ],
)
def test_how_an_import_statement_loads(tmp_path: Path, importing: str, tsconfig: dict, expected: str | None) -> None:
    ways = {"browser": "./browser.ts", "shop": "./own.ts", "require": "./sync.ts", "import": "./async.ts"}
    files = {
        "package.json": {"workspaces": ["p", "app"]},
        "p/package.json": {"name": "p", "exports": {".": ways, "./same": {"require": "./same.ts", "import": "./same.ts"}}},
        **{f"p/{name}.ts": None for name in ("browser", "own", "sync", "async", "same")},
        "app/package.json": {"name": "app", "dependencies": {"p": "workspace:*"}},
        "app/tsconfig.json": {"compilerOptions": tsconfig},
        importing: None,
    }
    assert _answers(_resolver(tmp_path, files), importing, ["p", "p/same"]) == [expected, "p/same.ts"]


@pytest.mark.parametrize("condition", ["node", "module-sync"])
@pytest.mark.parametrize(
    ("tsconfig", "special"),
    [  # checked with tsc 6.0.3, but for the last: there Node and a bundler differ
        ({"module": "esnext", "moduleResolution": "bundler"}, ()),
        ({"module": "esnext", "moduleResolution": "bundler", "customConditions": ["node", "module-sync"]}, ("node", "module-sync")),
        ({"module": "nodenext"}, ("node",)),
        ({}, None),
    ],
    ids=["bundler", "bundler with the condition", "node", "not said"],
)
def test_a_condition_holds_only_where_the_project_sets_it(
    tmp_path: Path, tsconfig: dict, special: tuple[str, ...] | None, condition: str
) -> None:
    entry = {condition: "./special.ts", "default": "./normal.ts"}
    files = {
        "tsconfig.json": {"compilerOptions": tsconfig},
        "package.json": {"name": "library", "type": "module", "exports": {".": entry}, "imports": {"#own": entry}},
        **dict.fromkeys(("special.ts", "normal.ts", "view.ts")),
    }
    expected = None if special is None else "special.ts" if condition in special else "normal.ts"
    assert _answers(_resolver(tmp_path, files), "view.ts", ["library", "#own"]) == [expected, expected]


def test_the_nearest_package_file_says_what_its_own_names_mean(tmp_path: Path) -> None:
    files = {
        "package.json": {"name": "shop", "imports": {"#util": "./other.js"}},
        "other.js": None,
        "map/package.json": {"type": "module", "imports": {"#util": "./util.js"}},
        "map/util.js": None,
        "map/deep/entry.js": None,
    }
    assert _answers(_resolver(tmp_path, files), "map/deep/entry.js", ["#util"]) == ["map/util.js"]


class _Counted(set[str]):
    """Folders that count how many of them somebody goes through."""

    seen = 0

    def __iter__(self) -> Iterator[str]:
        for folder in super().__iter__():
            self.seen += 1
            yield folder


def test_the_source_of_an_entry_is_not_looked_for_in_all_folders_of_the_project(tmp_path: Path) -> None:
    """300 packages, and none says from where its ``dist`` is built. A package may have hundreds of entries, and each is asked for by itself."""
    files: dict[str, object] = {
        "package.json": {"workspaces": ["packages/*", "app"], "name": "root"},
        "app/package.json": {"name": "app", "dependencies": {f"p{n}": "*" for n in range(300)}},
        "app/use.ts": None,
    }
    for n in range(300):
        files[f"packages/p{n}/package.json"] = {"name": f"p{n}", "main": "./dist/index.js"}
        files[f"packages/p{n}/code/index.ts"] = files[f"packages/p{n}/code/deep/other.ts"] = None
    modules = _resolver(tmp_path, files)
    assert _answers(modules, "app/use.ts", ["p0"]) == ["packages/p0/code/index.ts"]  # reads the workspace, once for all
    modules.folders = counted = _Counted(modules.folders)
    assert _answers(modules, "app/use.ts", ["p7", "p250"]) == ["packages/p7/code/index.ts", "packages/p250/code/index.ts"]
    assert counted.seen == 0


@pytest.mark.parametrize("covers", [{}, {"baseUrl": "."}, {"paths": {"*": ["./types/*"]}}], ids=["nothing", "baseUrl", "alias"])
def test_a_name_without_a_file_is_a_package_only_where_it_can_be_nothing_else(tmp_path: Path, covers: dict) -> None:
    files = {
        "tsconfig.json": {"compilerOptions": {"paths": {"made/*": ["./out/*"]}, **covers}},
        "package.json": {"name": "shop", "workspaces": ["own"], "dependencies": {"axios": "^1.0.0", "@scope/kit": "^1.0.0"}},
        "own/package.json": {"name": "own", "main": "./missing.js"},
        "own/other.ts": None,
        "use.ts": None,
    }
    modules = _resolver(tmp_path, files)
    sure = ["axios", "axios/lib/core", "@scope/kit", "node:fs/promises", "http"]
    found = {name for name in [*sure, "generated/client", "path/made", "own", "./gone", "~/far"] if modules.is_package(name, "use.ts")}
    # where the tsconfig covers them, these two may be files that are not written yet
    assert found == {*sure} | (set() if covers else {"generated/client", "path/made"})
    assert covers or not modules.is_package("made/here", "use.ts")


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_every_module_of_node_that_needs_no_prefix_is_known() -> None:
    asked = ["node", "-p", "require('module').builtinModules.join(' ')"]
    installed = subprocess.run(asked, capture_output=True, text=True, check=True, timeout=60).stdout.split()
    assert installed and not {name for name in installed if not name.startswith(("_", "node:"))} - _NODE


def test_a_function_that_a_call_gets_is_a_symbol_named_by_that_call(tmp_path: Path) -> None:
    files = {
        "app.ts": """import { load, save } from "./store"
app.get("/x", (c) => load(c))
app.post("/x", auth, async (c) => { [1].map((n) => save(n)) })
app.route("/y").get((c) => load(c))
rows.map((row) => plain(row)).sort((a, b) => plain(a))
export async function routes(app: any) { app.get("/x", async (c: any) => load(c)); save(1) }
export function wrapped(app: any) { app.put("/w", checked(async (c: any) => load(c))); log("rows", rows.map((row) => save(row))) }
export class Server { start(app: any) { app.on("done", function () { save(2) }) } }
export function plain(list: number[]) { return list.reduce((a, x) => { save(x); return a }, 0) }
export function texts(s: string) { fetch("/x").then((r) => load(r)); return s.split(",").map((x) => load(x)) }
export function verbs(app: any) { app.route("/v").get((c: any) => load(c)).post((c: any) => save(c)) }
export function deep(app: any) { app.group("/g", (g: any) => { g.get("/h", (c: any) => load(c)) }) }
""",
        "Bell.vue": """<script setup lang="ts">
import { load, save } from "./store"
onMounted(() => load(1))
socket.on("ring", () => save(1))
</script>
""",
        "chain.ts": """import { load, save } from "./store"
export const app = new Hono().get("/a", (c) => load(c)).post("/b", (c) => save(c))
export const user = cache((id) => load(id))
""",
        "store.ts": "export function save(x: unknown) { return x }\nexport function load(x: unknown) { return x }\n",
        "store.test.ts": 'import { save } from "./store"\nit("adds two", () => { save(1) })\n',
    }
    graph = build_graph(tmp_path, files)
    handed = {n.id.removesuffix(":Function"): n for n in graph.iter_nodes() if (n.metadata or {}).get("handed") is not None}
    assert {name: n.name for name, n in handed.items()} == {
        "app.ts:app.get#1": 'app.get("/x")', "app.ts:app.post#1": 'app.post("/x")', "app.ts:app.route.get#1": 'app.route("/y").get()',
        "app.ts:routes.app.get#1": 'app.get("/x")', "app.ts:Server.start.app.on#1": 'app.on("done")',
        "app.ts:verbs.app.route.get#1": 'app.route("/v").get()', "app.ts:verbs.app.route.post#1": 'app.route("/v").post()',
        "Bell.vue:socket.on#1": 'socket.on("ring")', "app.ts:wrapped.app.put#1": 'app.put("/w")', "app.ts:deep.app.group#1": 'app.group("/g")', "app.ts:deep.g.get#1": 'g.get("/h")',
        "chain.ts:app.get#1": 'get("/a")', "chain.ts:app.post#1": 'post("/b")',
    }  # fmt: skip
    links = {(str(e.type), *(i.split(":")[0][0] + ":" + i.split(":")[1] for i in (e.source_id, e.target_id))) for e in graph.iter_edges()}
    assert {link[1:] for link in links if link[0] == "CALLS"} == {
        ("a:app.get#1", "s:load"), ("a:app.post#1", "s:save"), ("a:app.route.get#1", "s:load"), ("a:routes.app.get#1", "s:load"),
        ("a:texts", "s:load"), ("a:verbs.app.route.get#1", "s:load"), ("a:verbs.app.route.post#1", "s:save"), ("B:Bell", "s:load"),
        ("B:socket.on#1", "s:save"), ("a:wrapped.app.put#1", "s:load"), ("a:wrapped", "s:save"), ("a:routes", "s:save"), ("a:app.ts", "a:plain"), ("a:Server.start.app.on#1", "s:save"), ("a:plain", "s:save"), ("a:deep.g.get#1", "s:load"),
        ("c:app.get#1", "s:load"), ("c:app.post#1", "s:save"), ("c:user", "s:load"), ("s:store.test.ts", "s:save"),
    }  # fmt: skip
    # who hands one on depends on it, so ``load`` leads to ``routes`` and to ``app``, too
    assert {link[1:] for link in links if link[0] == "REFERENCES"} == {
        ("a:verbs", "a:verbs.app.route.get#1"), ("a:verbs", "a:verbs.app.route.post#1"), ("B:Bell", "B:socket.on#1"),
        ("a:routes", "a:routes.app.get#1"), ("a:wrapped", "a:wrapped.app.put#1"), ("a:Server.start", "a:Server.start.app.on#1"), ("a:deep", "a:deep.app.group#1"),
        ("a:deep.app.group#1", "a:deep.g.get#1"), ("c:app", "c:app.get#1"), ("c:app", "c:app.post#1"), ("c:app", "s:load"), ("c:app", "s:save"),
    }  # fmt: skip


def test_a_function_with_a_name_keeps_its_id_beside_a_call_of_that_name(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {"a.ts": "tell('a', () => 1)\nrun(() => { function tell() { return 2 } })\n"})
    found = {n.id: n.start_line for n in graph.iter_nodes() if n.kind == NodeKind.FUNCTION}
    assert found == {"a.ts:tell#1:Function": 2, "a.ts:tell#2:Function": 1}


@pytest.mark.parametrize("name", ["use.ts", "use.js"])
@pytest.mark.parametrize(
    "written",
    [
        "Array.from(new Set(map(rows, (r) => load(r))))",
        "wait(new Loader(retry(() => load(rows))))",
        "new A(new B(wrap((x) => load(x))))",
        "on('mail', new Loader(wrap((x) => load(x))))",
        "log('rows', new Set(map(rows, (r) => load(r))))",
    ],
)
def test_a_class_that_is_made_wraps_no_function_for_the_call_around_it(tmp_path: Path, written: str, name: str) -> None:
    """No text of the call that gets the function says what it is for, so what it does belongs to the function around. The build ended here."""
    files = {
        name: f'import {{ load }} from "./store"\nexport function use(rows) {{ return {written} }}\n',
        "store.js": "export function load(x) { return x }\n",
    }
    graph = build_graph(tmp_path, files)
    assert [n.name for n in graph.iter_nodes() if n.file_path.endswith(name) and n.kind == NodeKind.FUNCTION] == ["use"]
    calls = [(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.iter_edges() if e.type == EdgeType.CALLS]
    assert calls == [("use", "load")]


def test_a_long_chain_of_routes_is_looked_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """1,000 routes on one ``app`` are a tree of 2,000 levels: 40 seconds when each went up through all of them."""
    looked: list[int] = []
    further = _Surroundings._one_further_in
    monkeypatch.setattr(_Surroundings, "_one_further_in", lambda self, node, place: looked.append(node.id) or further(self, node, place))
    code = "app" + "".join(f"\n  .get('/a{i}', (c) => load(c))" for i in range(200)) + "\n"
    parsed = parse_file("a.ts", code.encode())
    nodes, _ = _extract_ts_symbols(parsed.tree, parsed.source, "a.ts")
    assert [n.name for n in nodes] == [f"app.get('/a{i}')" for i in range(200)]
    assert len(looked) == len(set(looked)) < 200 * 6
