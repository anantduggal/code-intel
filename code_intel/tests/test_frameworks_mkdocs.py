"""MkDocs calls the ``on_...`` functions of the files that a site's ``hooks:`` lists; no code names them."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo
from code_intel.tests.graph_fixture import build_python_graph

HOOKS = (
    "def on_config(config):\n    return _titled(config)\n\n\n"
    "def on_page_markdown(markdown, **kwargs):\n    return markdown\n\n\n"
    "def _titled(config):\n    return config\n\n\n"
    "def left_over(config):\n    return config\n\n\n"
    "class Old:\n    def on_files(self, files):\n        return files\n"
)
EVENTS = {"on_config", "on_page_markdown", "_titled"}
UNUSED = {"left_over", "Old", "Old.on_files"}
SITE = "site_name: Shop\nhooks:\n  - tools/hooks.py\n"


def _dead(graph: KnowledgeGraph) -> set[str]:
    dead = [n for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") == "dead"]
    return {n.id.split(":")[1] for n in dead if n.kind.value in ("Function", "Method", "Class")}


@pytest.mark.parametrize(
    "settings",
    [
        {"mkdocs.yml": SITE},
        {"mkdocs.yaml": SITE},
        {"docs/mkdocs.yml": "site_name: Shop\nhooks: [../tools/hooks.py]\n"},
        {"docs/public-site.yml": "site_name: Shop\nhooks:\n- ../tools/hooks.py\n"},
        {"mkdocs.yml": "INHERIT: docs/base.yml\nsite_name: Shop\n", "docs/base.yml": "hooks: [tools/hooks.py]\n"},
        {"mkdocs.yml": "INHERIT: docs/base.yml\nhooks: [tools/hooks.py]\n", "docs/base.yml": "INHERIT: ../mkdocs.yml\nsite_name: Shop\n"},
        {"mkdocs.yml": SITE + "site_url: !ENV [URL, '']\nfence: !!python/name:shop.fence\nplugins: !ENV {a: 1}\n"},
    ],
    ids=["mkdocs.yml", "mkdocs.yaml", "folder", "other name", "inherits hooks", "inherits the name", "tags"],
)
def test_the_events_of_a_hook_file_are_in_use(tmp_path: Path, settings: dict[str, str]) -> None:
    assert _dead(build_python_graph(tmp_path, {"tools/hooks.py": HOOKS, **settings})) == UNUSED


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"mkdocs.yml": "site_name: Shop\n"},
        {"mkdocs.yml": "site_name: Shop\nhooks: [tools/others.py]\n"},
        {"mkdocs.yml": "site_name: Shop\nhooks: tools/hooks.py\n"},
        {"mkdocs.yml": "site_name: Shop\nhooks: [tools/hooks.py\n"},
        {"mkdocs.yml": "INHERIT: docs/base.yml\nhooks: []\n", "docs/base.yml": SITE},
        {".github/workflows/ci.yml": "name: ci\nhooks: [../../tools/hooks.py]\n"},
    ],
    ids=["no settings", "no hooks", "another file", "no list", "not YAML", "inherited and set again", "no site"],
)
def test_without_its_line_a_hook_file_is_as_unused_as_any(tmp_path: Path, settings: dict[str, str]) -> None:
    assert _dead(build_python_graph(tmp_path, {"tools/hooks.py": HOOKS, **settings})) == EVENTS | UNUSED


def test_an_event_that_the_hook_file_imports_is_in_use(tmp_path: Path) -> None:
    parts = "def on_nav(nav, **kwargs): ...\ndef other(): ...\n"
    files = {"mkdocs.yml": SITE, "tools/hooks.py": "from site_parts import on_nav\n", "site_parts.py": parts}
    assert _dead(build_python_graph(tmp_path, files)) == {"other"}


def test_an_event_with_another_name_at_home_is_in_use(tmp_path: Path) -> None:
    files = {
        "mkdocs.yml": SITE,
        "tools/hooks.py": "from site_parts import menu as on_nav\n",
        "site_parts.py": "def menu(nav, **kwargs): ...\n",
    }
    assert _dead(build_python_graph(tmp_path, files)) == set()


def test_the_verdict_names_the_settings(tmp_path: Path) -> None:
    node = build_python_graph(tmp_path, {"mkdocs.yml": SITE, "tools/hooks.py": HOOKS}).get_node("tools/hooks.py:on_config:Function")
    assert node is not None
    assert (node.metadata or {})["alive_reason"] == "alive_framework: mkdocs: on_config of a hook file that mkdocs.yml names"


def test_an_update_sees_the_line_come_and_go(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"

    def built(*mode: str) -> set[str]:
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode])
        assert result.exit_code == 0, result.output
        assert ("Incremental build complete" in result.output) == bool(mode), result.output
        return _dead(KnowledgeGraph.deserialize(graph_dir(db) / "graph.pickle")[0])

    repo.write("tools/hooks.py", HOOKS)
    repo.write("README.md", "# Shop\n")
    repo.commit("base")
    assert built() == EVENTS | UNUSED
    for settings, dead in ((SITE, UNUSED), ("site_name: Shop\n", EVENTS | UNUSED)):
        repo.write("mkdocs.yml", settings)
        repo.commit("settings")
        assert built("--incremental") == dead
