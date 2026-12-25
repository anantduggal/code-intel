"""An update parses changed files only, so with other languages than the last build it has to build everything again."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.made_here import MadeHere, digests_of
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
    MadeHere(shop).note_build(manifest.parent.name, digests_of(manifest.parent))  # else it is refused before its languages are looked at
    assert "The stored build had other languages, or did not record them" in _run(shop, "build", "--incremental", "--verbose")
    assert _has_go(shop)


def test_an_update_builds_again_when_other_type_checkers_are_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A checker that is installed later, or in another version, says something of files that did not change."""
    repo = tmp_path / "shop"
    committed_repo(repo, {"shop/price.py": FILES["shop/price.py"]})
    said = []
    for asked in ([], ["python 1"], ["python 1"], ["python 2"], []):
        monkeypatch.setattr("pipeline.checker.asked", lambda asked=asked: asked)
        said.append("Graph is current" in _run(repo, "build", "--incremental"))
    assert said == [False, False, True, False, False]
