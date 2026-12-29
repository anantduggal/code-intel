"""Tree ownership between repository and framework stages."""

import gc
import sys
from pathlib import Path

import pytest
from tree_sitter import Parser

from code_intel import cli, workspace_build
from code_intel.tests.test_workspace_build import _build, _git_repo
from pipeline import parse_cache
from pipeline.frameworks import stage
from pipeline.languages.ts_calls import TsCallTracer
from pipeline.ts_parser import TS_LANGUAGE, TSX_LANGUAGE

_FILES = {
    "routes.ts": """import express from 'express';
import { auth } from './auth';
const app = express();
app.get('/items', auth, (req, res) => res.send('ok'));
""",
    "auth.ts": "export function auth(req, res, next) { next() }",
}


def test_workspace_releases_trees_between_repositories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = ("express", "second", "third")
    for name in names:
        _git_repo(tmp_path / name, {k: text + f"\n// {name}" for k, text in _FILES.items()})
    (tmp_path / ".code-intel.toml").write_text("".join(f'[[repos]]\nname="{n}"\npath="{n}"\n' for n in names))
    trees = []
    boundaries = []
    parse = Parser.parse
    run = TsCallTracer.run
    whole = workspace_build._whole_graph_stages

    def record(parser, source, *args, **kwargs):
        tree = parse(parser, source, *args, **kwargs)
        if parser.language in (TS_LANGUAGE, TSX_LANGUAGE):
            trees.append((tree, source))
        return tree

    def traced(self, *args, **kwargs):
        name = names[len(boundaries)].encode()
        boundaries.append(sum(sys.getrefcount(item[0]) > 2 for item in trees if name not in item[1]))
        return run(self, *args, **kwargs)

    def merged(*args, **kwargs):
        boundaries.append(sum(sys.getrefcount(item[0]) > 2 for item in trees))
        return whole(*args, **kwargs)

    monkeypatch.setattr(Parser, "parse", record)
    monkeypatch.setattr(TsCallTracer, "run", traced)
    monkeypatch.setattr(workspace_build, "_whole_graph_stages", merged)
    enabled = gc.isenabled()
    gc.disable()
    try:
        _build("--repo", str(tmp_path), "--db", str(tmp_path / "db/graph.db"))
    finally:
        if enabled:
            gc.enable()
    assert trees and boundaries == [0, 0, 0, 0]


def test_single_build_releases_route_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "api"
    _git_repo(repo, _FILES)
    detect = cli.detect_entry_points
    remaining = []

    def checked(graph, *args, **kwargs):
        result = detect(graph, *args, **kwargs)
        session = parse_cache._session
        assert session is not None
        cache = stage._BUILD_FILES[id(graph)][1]
        remaining.append(
            (sum(lang in (TS_LANGUAGE, TSX_LANGUAGE) for _, lang in session.trees), sum(lang == "typescript" for _, lang in cache.trees))
        )
        return result

    monkeypatch.setattr(cli, "detect_entry_points", checked)
    _build("--repo", str(repo), "--db", str(tmp_path / "db/graph.db"))
    assert remaining == [(0, 0)]
