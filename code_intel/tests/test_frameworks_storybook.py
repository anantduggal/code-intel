"""Story files: what Storybook loads is in use, and which files those are is read from the project's settings."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.graph_fixture import build_graph
from pipeline.frameworks.ts_storybook import Glob

_STORY = "export default { title: 'x' }\nexport const Primary = { args: {} }\n"
_MAINS = {
    "typed constant": 'const config: StorybookConfig = { stories: ["../src/**/*.look.@(ts|tsx)"] }\nexport default config\n',
    "satisfies": 'export default { stories: ["../src/**/*.look.{ts,tsx}"] } satisfies StorybookConfig\n',
    "call": 'export default defineMain({ stories: [{ directory: "../src", files: "**/*.look.*" }] })\n',
    "commonjs": 'module.exports = { stories: ["../src/ui/*.look.tsx"] }\n',
    "named export": 'export const stories = ["../src/ui/*.look.tsx"]\n',
}


def _unused(root: Path, files: dict[str, str]) -> set[str]:
    """What is not in use for sure: an export of a file that no code imports is suspected, not dead."""
    nodes = build_graph(root, files).iter_nodes()
    return {n.id for n in nodes if (n.metadata or {}).get("dead_status") != "alive" and n.kind.value == "Constant"}


@pytest.mark.parametrize("main", _MAINS.values(), ids=_MAINS)
def test_the_stories_the_settings_name_are_in_use(tmp_path: Path, main: str) -> None:
    files = {".storybook/main.ts": main, "src/ui/button.look.tsx": _STORY, "src/ui/other.stories.tsx": _STORY}
    assert _unused(tmp_path, files) == {"src/ui/other.stories.tsx:Primary:Constant"}


def test_settings_that_are_computed_keep_the_default_story_files(tmp_path: Path) -> None:
    files = {"ui/.storybook/main.ts": "export default { stories: find() }\n", "ui/a.stories.tsx": _STORY, "app/b.stories.tsx": _STORY}
    assert "ui/a.stories.tsx:Primary:Constant" not in (unused := _unused(tmp_path, files))
    assert "app/b.stories.tsx:Primary:Constant" in unused


@pytest.mark.parametrize(
    ("glob", "yes", "no"),
    [
        ("src/**/*.stories.@(js|tsx)", ["src/a.stories.tsx", "src/x/y/a.stories.js"], ["src/a.stories.ts", "lib/a.stories.js"]),
        ("**/*.@(mdx|stories.@(ts|tsx))", ["a.mdx", "x/a.stories.ts"], ["a.ts"]),
        ("src/[ab]?.{ts,js}x", ["src/a1.tsx", "src/b2.jsx"], ["src/c1.tsx", "src/a1.ts"]),
        ("src/[!a]*.ts?(x)", ["src/b.ts", "src/b.tsx"], ["src/a.ts"]),
        ("+(a|b).ts", ["a.ts", "abba.ts"], [".ts", "c.ts"]),
        ("*(a|b).ts", ["a.ts", "abba.ts", ".ts"], ["c.ts", "ac.ts"]),
        ("!(a).ts", ["b.ts"], ["b.js"]),
        ("src/**", ["src/a.ts", "src/x/y.ts"], ["lib/a.ts"]),
        ("[z-a].ts", [], ["a.ts", "z.ts"]),
        ("[!].ts", ["[!].ts"], ["a.ts"]),
        ("@(a|b", ["a", "b"], ["c"]),
    ],
)
def test_globs(glob: str, yes: list[str], no: list[str]) -> None:
    assert [p for p in yes + no if Glob(glob).matches(p)] == yes


def test_a_group_that_repeats_a_group_takes_no_longer() -> None:
    assert not Glob("*(*(*(a)))b").matches("a" * 5000)


def test_a_glob_that_matches_nothing_leaves_the_others(tmp_path: Path) -> None:
    files = {".storybook/main.ts": 'export default { stories: ["../[z-a].tsx", "../ui/*.look.tsx"] }\n', "ui/a.look.tsx": _STORY}
    assert _unused(tmp_path, files) == set()


@pytest.mark.parametrize("command", ["callers", "impact"])
def test_the_cli_names_who_uses_exported_object_members(tmp_path: Path, command: str) -> None:
    files = {
        ".storybook/main.ts": 'export default {\n  stories: ["../src/*.stories.ts"],\n}\n',
        "src/button.stories.ts": "const meta = { beforeEach() {} };\nexport default meta;\nexport const Story = { play() {} };",
        "src/other.stories.ts": "export default { beforeEach() {} };",
        "src/index.ts": "const api = { getItems() {} };\nexport { api };\nexport default { fetchPage() {} };",
    }
    graph = build_graph(tmp_path, files)
    assert any(
        edge.source_id == "src/index.ts:api:Constant"
        and edge.target_id == "src/index.ts:api.getItems:Function"
        and edge.type.value == "DEFINES"
        for edge in graph.iter_edges()
    )
    for symbol, path, expect in [
        ("Story.play", "src/button.stories.ts", "Storybook loads this story via .storybook/main.ts:2"),
        ("meta.beforeEach", "src/button.stories.ts", "Storybook loads this story via .storybook/main.ts:2"),
        ("default.beforeEach", "src/other.stories.ts", "Storybook loads this story via .storybook/main.ts:2"),
        ("api.getItems", "src/index.ts", "Available to importers through the object exported at src/index.ts:2"),
        ("default.fetchPage", "src/index.ts", "Available to importers through the object exported at src/index.ts:3"),
    ]:
        result = CliRunner().invoke(
            cli,
            [command, f"{path}:{symbol}", "--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out" / "graph.db")],
            catch_exceptions=False,
        )
        assert result.exit_code == 0 and expect in result.output, result.output
        if command == "callers":
            assert "No callers in this project" in result.output


@pytest.mark.parametrize("command", ["callers", "impact"])
def test_a_computed_empty_story_selection_is_only_a_possible_entry(tmp_path: Path, command: str) -> None:
    files = {
        ".storybook/main.ts": "function selectedStories() { return [] }\nexport default { stories: selectedStories() }",
        "story.stories.ts": "export const Story = { play() {} };",
    }
    build_graph(tmp_path, files)
    args = [command, "story.stories.ts:Story.play", "--db", str(tmp_path / "out" / "graph.db")]
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0
    assert "Storybook may load this story" in result.output and ".storybook/main.ts:2" in result.output, result.output
    assert "Storybook loads this story" not in result.output


@pytest.mark.parametrize("type_export", ["export type { Cart, api }", "export { type Cart, type api }"])
def test_a_type_export_does_not_export_an_object_value(tmp_path: Path, type_export: str) -> None:
    graph = build_graph(tmp_path, {"cart.ts": f"class Cart {{}};\nconst api = {{ run() {{}} }};\n{type_export}"})

    def metadata(node_id: str):
        node = graph.get_node(node_id)
        assert node is not None and node.metadata is not None
        return node.metadata

    cart = metadata("cart.ts:Cart:Class")
    assert cart["exported"] and cart["dead_status"] == "suspected"
    assert "object_export_line" not in metadata("cart.ts:api.run:Function")
    assert graph.get_node("cart.ts:api:Constant") is None
