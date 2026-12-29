"""Recursive sites are reported without contributing additional callers."""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import TextContent

from code_intel.cli import cli
from code_intel.explorer.app import create_mcp_server
from code_intel.tests.conftest import GitRepo
from code_intel.tests.graph_fixture import build_graph, call_pairs
from code_intel.tests.test_a_field_can_hold_a_function import build


@pytest.mark.parametrize(
    ("path", "prefix", "func", "outside"),
    [
        ("tree.py", "", "def {name}(n):\n    return {name}(n - 1) if n else 0\n", "def outside():\n    return used(3)\n"),
        ("tree.js", "", "function {name}(n) {{\n    return n ? {name}(n - 1) : 0\n}}\n", "function outside() {{ return used(3) }}\n"),
        (
            "tree.ts",
            "",
            "const {name} = (n: number): number => {{\n    return n ? {name}(n - 1) : 0\n}}\n",
            "function outside() {{ return used(3) }}\n",
        ),
        (
            "tree.go",
            "package tree\n",
            "func {name}(n int) int {{\n    if n > 0 {{ return {name}(n - 1) }}; return 0\n}}\n",
            "func outside() int {{ return used(3) }}\n",
        ),
        (
            "src/lib.rs",
            "",
            "fn {name}(n: u32) -> u32 {{\n    if n > 0 {{ return {name}(n - 1); }} 0\n}}\n",
            "fn outside() -> u32 {{ used(3) }}\n",
        ),
    ],
)
def test_recursion_in_callers_and_impact(tmp_path: Path, path: str, prefix: str, func: str, outside: str) -> None:
    code = prefix + func.format(name="lone") + "\n" + func.format(name="used") + "\n" + outside.format()
    files = {path: code}
    if path.endswith(".go"):
        files["go.mod"] = "module example.com/tree\n\ngo 1.23\n"
    elif path.endswith(".rs"):
        files["Cargo.toml"] = '[package]\nname = "tree"\nversion = "0.1.0"\nedition = "2021"\n'
    build(tmp_path, files)
    database = tmp_path / "graph.db"
    server = create_mcp_server(database, repo_path=tmp_path)
    for name, count in (("lone", 0), ("used", 1)):
        line = next(i for i, text in enumerate(code.splitlines(), 1) if f"{name}(n - 1)" in text)
        for tool in ("callers", "impact"):
            args = [tool, name, "--db", str(database), "--repo", str(tmp_path)]
            result = CliRunner().invoke(cli, [*args, "--json"])
            assert result.exit_code == 0, result.output
            answer = json.loads(result.output)
            ordinary = answer["count"] if tool == "callers" else sum(answer["counts"].values())
            assert ordinary == count
            assert [s[0] for s in answer.get("calls_itself", [])] == [line], answer
            if name == "lone":
                assert answer["symbol"]["dead_status"] == "dead"
            text_result = CliRunner().invoke(cli, args)
            assert text_result.exit_code == 0, text_result.output
            label = "callers" if tool == "callers" else "dependents"
            assert f"{count} {label}" in text_result.output
            assert any("calls itself" in row.lower() and f"{path}:{line}" in row for row in text_result.output.splitlines())
            response = asyncio.run(server.call_tool(tool, {"symbol": name}))
            blocks = response[0] if isinstance(response, tuple) else response
            text = "\n".join(block.text for block in blocks if isinstance(block, TextContent))
            assert any("calls itself" in row.lower() and f"{path}:{line}" in row for row in text.splitlines()), text
            if tool == "callers":
                assert text.splitlines()[0].endswith(f": {count}"), text
            else:
                summary = "affects 1 symbol" if count else "0 callers found"
                assert summary in text, text
            caller_label = "outside [" if tool == "callers" else "`outside`"
            assert (caller_label in text) == bool(count), text
        response = asyncio.run(server.call_tool("context", {"symbol": name, "include": ["callers", "callees"]}))
        blocks = response[0] if isinstance(response, tuple) else response
        text = "\n".join(block.text for block in blocks if isinstance(block, TextContent))
        assert any("Calls itself" in row and f"{path}:{line}" in row for row in text.splitlines()), text


def test_typescript_resolves_qualified_and_shadowed_recursion(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "tree.ts": """class Tree {
    static size(n: number): number {
        return n ? Tree.size(n - 1) : 0;
    }
    scan(n: number): number {
        return n ? this.scan(n - 1) : 0;
    }
}
function outer() {
    function inner(n: number): number {
        return n ? inner(n - 1) : 0;
    }
    return inner(3);
}
function useTree(n: number): number {
    return n ? useTree(n - 1) : 0;
}
function parameter(parameter: () => number) {
    return parameter();
}
function local(other: () => number) {
    const local = other;
    return local();
}
""",
        },
    )
    links = set(call_pairs(graph))
    for name in ("Tree.size:Method", "Tree.scan:Method", "outer.inner:Function", "useTree:Hook"):
        symbol = f"tree.ts:{name}"
        assert (symbol, symbol) in links
    for name in ("parameter", "local"):
        symbol = f"tree.ts:{name}:Function"
        assert (symbol, symbol) not in links


@pytest.mark.parametrize(
    ("path", "source", "manifest", "configuration"),
    [
        ("tree.go", "package tree\nfunc walk() {\n    walk()\n}\n", "go.mod", "module example.com/tree\n\ngo 1.23\n"),
        ("src/lib.rs", "fn walk() {\n    walk();\n}\n", "Cargo.toml", '[package]\nname = "tree"\nversion = "0.1.0"\nedition = "2021"\n'),
    ],
)
def test_recursive_sites_keep_graph_evidence_after_build_and_update(
    tmp_path: Path, git_repo: Callable[[str | GitRepo], GitRepo], path: str, source: str, manifest: str, configuration: str
) -> None:
    repo = git_repo("tree")
    repo.write(manifest, configuration)
    repo.write(path, source)
    repo.commit("first call")
    args = ["--repo", str(repo.path), "--db", str(tmp_path / "out" / "graph.db")]
    runner = CliRunner()
    observations = []
    call_line = source.count("\n", 0, source.index("    walk")) + 1
    for flags, line in (([], call_line), (["--incremental", "--verbose"], call_line + 1)):
        if flags:
            repo.write(path, source.replace("    walk", "    // shift the call\n    walk"))
            repo.commit("move call down one line")
        result = runner.invoke(cli, ["build", *args, *flags])
        assert result.exit_code == 0, result.output
        if flags:
            assert "Incremental build complete" in result.output
        sites = runner.invoke(cli, ["sites", "walk", *args, "--json"])
        callers = runner.invoke(cli, ["callers", "walk", *args, "--json"])
        assert sites.exit_code == callers.exit_code == 0, (sites.output, callers.output)
        text = runner.invoke(cli, ["sites", "walk", *args])
        assert text.exit_code == 0, text.output
        observations.append((line, json.loads(sites.output), json.loads(callers.output), text.output))
    for line, sites, callers, text in observations:
        assert "CALLS ITSELF (graph-confirmed)" in text and f"{path}:{line}" in text, text
        assert any(
            hit["path"] == path
            and hit["line"] == line
            and hit["cls"] == "calls-itself"
            and hit["resolved_to"] == sites["target"]["id"]
            and not hit["uncertain"]
            for hit in sites["hits"]
        ), sites["hits"]
        assert sites["callers"] == []
        assert callers["count"] == 0
        assert [place[0] for place in callers["calls_itself"]] == [line]


def test_sites_uses_the_exact_recursive_column_on_a_line_with_a_nested_def(tmp_path: Path) -> None:
    path = "tree.js"
    build(tmp_path, {path: "function walk(n) { function nested() {} return n ? walk(n - 1) : 0 }\n"})
    result = CliRunner().invoke(cli, ["sites", "walk", "--repo", str(tmp_path), "--db", str(tmp_path / "graph.db"), "--json"])
    assert result.exit_code == 0, result.output
    sites = json.loads(result.output)
    assert [(hit["line"], hit["enclosing"]) for hit in sites["hits"] if hit["cls"] == "calls-itself"] == [(1, "walk")]
    assert sites["callers"] == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("function walk(n) { const walk = (x) => x; return walk(n) }\n", None),
        ("function walk(n) {\n const walk = (x) => x;\n return walk(n)\n}\n", "walk.walk"),
        ("function walk(walk) { return walk(1) }\n", None),
        ("function walk(n) { return n ? walk(n - 1) : 0 }\n", "walk"),
        ("function walk(n) { return n ? walk(n - 1) : 0 }\nwalk = walk;\n", "walk"),
        ("function walk(n) { return n ? walk(n - 1) : 0 }\nconst saved = walk;\nfunction other(n) { return 42 }\nwalk = other;\n", None),
        ("function walk(n) { return n ? walk(n - 1) : 0 }\nfunction change() { let walk; walk = () => 42 }\n", "walk"),
        ("const walk = function recurse(n) { return n ? recurse(n - 1) : 0 }\n", "walk"),
        ("function walk(n) { const again = walk; return n ? again(n - 1) : 0 }\n", "walk"),
    ],
)
def test_a_self_call_uses_the_lexical_binding(tmp_path: Path, source: str, expected: str | None) -> None:
    graph = build_graph(tmp_path, {"tree.js": source})
    links = {target for caller, target in call_pairs(graph) if caller == "tree.js:walk:Function"}
    assert links == ({f"tree.js:{expected}:Function"} if expected else set())


def test_rebinding_the_outer_name_preserves_a_function_expressions_inner_name(tmp_path: Path) -> None:
    source = "let walk = function recurse(n) { return n ? recurse(n - 1) : 0 }\nwalk = 42;\n"
    graph = build_graph(tmp_path, {"tree.js": source})
    assert ("tree.js:walk#1:Function", "tree.js:walk#1:Function") in call_pairs(graph)
