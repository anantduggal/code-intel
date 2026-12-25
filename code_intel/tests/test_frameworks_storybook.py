"""Story files: what Storybook loads is in use, and which files those are is read from the project's settings."""

from pathlib import Path

import pytest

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
