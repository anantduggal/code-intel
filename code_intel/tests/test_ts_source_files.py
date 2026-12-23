"""Which tracked TS/JS files are read: all of them, except files of types and minified ones."""

import json
import subprocess
from pathlib import Path

from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.ts_file_walker import source_files

_CODE = "export function run() {\n  return 1;\n}\n"


def _repo(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return root


def _left_out(root: Path, files: dict[str, str]) -> dict[str, str]:
    return source_files(_repo(root, files), sorted(files)).left_out


def test_a_folder_or_file_name_leaves_nothing_out(tmp_path: Path) -> None:
    files = {
        "app.ts": 'import { act } from "./build/step"\nimport { rate } from "./price.stories"\nexport function main() { return act() + rate() }\n',
        "build/step.ts": "export function act() { return 1 }\n",
        "price.stories.ts": "export function rate() { return 2 }\n",
        "dist/kept.js": _CODE,
        "lib/tool.min.js": _CODE,
    }
    assert _left_out(tmp_path / "a", files) == {}
    calls = {
        (e.source_id.split(":")[1], e.target_id.split(":")[0])
        for e in build_graph(tmp_path / "b", files).iter_edges()
        if e.type == EdgeType.CALLS
    }
    assert calls == {("main", "build/step.ts"), ("main", "price.stories.ts")}


def test_a_package_outside_the_workspace_list_and_beside_its_source_folder_is_read(tmp_path: Path) -> None:
    files = {
        "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
        "packages/app/package.json": '{"name": "app"}',
        "packages/app/tsconfig.json": json.dumps({"include": ["src"], "compilerOptions": {"paths": {"@/*": ["src/*"]}}}),
        "packages/app/src/a.ts": _CODE,
        "packages/app/bin/cli.ts": _CODE,
        "tools/release/index.ts": _CODE,
    }
    assert set(source_files(_repo(tmp_path, files), sorted(files)).kept) == {f for f in files if f.endswith(".ts")}


def test_javascript_that_a_tool_may_have_written_is_read(tmp_path: Path) -> None:
    files = {
        "tsconfig.json": '{"compilerOptions": {"rootDir": "src", "outDir": "out", "declarationDir": "types", "jsx": "preserve"}}',
        "src/card.tsx": _CODE,
        "out/card.js": _CODE,
        "types/read.js": _CODE,
        "grid.d.js": _CODE,
        "mapped.js": _CODE + "//# sourceMappingURL=mapped.js.map\n",
        ".gitattributes": "client.js linguist-generated\n",
        "client.js": _CODE,
    }
    called = ["out/card.js", "types/read.js", "grid.d.js", "mapped.js", "client.js"]
    imports = "".join(f'import {{ run as run{i} }} from "./{name}"\n' for i, name in enumerate(called))
    files["app.js"] = imports + "export function main() { " + "; ".join(f"run{i}()" for i in range(len(called))) + " }\n"
    assert _left_out(tmp_path / "a", files) == {}
    calls = {e.target_id.split(":")[0] for e in build_graph(tmp_path / "b", files).iter_edges() if e.type == EdgeType.CALLS}
    assert calls == set(called)


_MINIFIED = "function a(b){return b}" * 20 + "\n"


def test_files_that_are_left_out(tmp_path: Path) -> None:
    files = {
        "b.d.ts": "export declare function run(): number\n",
        "c.d.mts": "export declare function run(): number\n",
        "d.d.css.ts": "declare const css: object\nexport default css\n",
        "node_modules/x/index.js": _CODE,
        "vendor.js": _MINIFIED,
    }
    assert _left_out(tmp_path, files) == {
        "b.d.ts": "with types only (.d.ts)",
        "c.d.mts": "with types only (.d.ts)",
        "d.d.css.ts": "with types only (.d.ts)",
        "node_modules/x/index.js": "in node_modules",
        "vendor.js": "minified",
    }


def test_the_build_says_what_it_left_out(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path / "repo",
        {"a.ts": _CODE, "a.d.ts": "export {}\n", "b.d.ts": "export {}\n", "c.js": _MINIFIED},
    )
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(tmp_path / "out" / "graph.db")])
    assert "Left out 3 TypeScript/JavaScript file(s): 2 with types only (.d.ts), 1 minified" in result.output
