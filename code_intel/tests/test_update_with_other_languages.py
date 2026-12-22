"""An update parses changed files only, so with other languages than the last build it has to build everything again."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.test_skills_sites_languages import committed_repo

FILES = {
    "shop/price.py": "def total(n):\n    return n\n",
    "go.mod": "module example.com/shop\n\ngo 1.21\n",
    "x.go": "package shop\n\nfunc Weigh() int { return 1 }\n",
}


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    """A repository in two languages, built without one of them."""
    committed_repo(tmp_path / "shop", FILES)
    _run(tmp_path / "shop", "build", "--no-language", "go")
    return tmp_path / "shop"


def _run(repo: Path, *args: str) -> str:
    run = CliRunner().invoke(cli, [*args, "--repo", str(repo), "--db", str(repo.parent / "graph" / "graph.db")], catch_exceptions=False)
    assert run.exit_code == 0, run.output
    return run.output


def _has_go(repo: Path) -> bool:
    return "x.go" in _run(repo, "where", "Weigh", "--json")


def test_an_update_builds_again_when_a_language_is_switched_on_or_off(shop: Path) -> None:
    found = [_has_go(shop)]
    for flags in ([], ["--no-language", "go"]):
        _run(shop, "build", "--incremental", *flags)
        found.append(_has_go(shop))
    assert found == [False, True, False]


def test_an_update_builds_again_when_the_last_build_did_not_say_which_languages_it_had(shop: Path) -> None:
    manifest = next((shop.parent / "graph").rglob("manifest.json"))
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "languages_off": None}))
    _run(shop, "build", "--incremental")
    assert _has_go(shop)
