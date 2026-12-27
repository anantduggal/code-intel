"""Legacy Python source uses the same graph and review positions as its UTF-8 twin."""

from dataclasses import asdict

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.freshness.unreadable import syntax_error
from code_intel.review import flows
from code_intel.review.engine import review
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.review.sources import WORKTREE, read_blob, read_listed
from code_intel.review.ways.breaking import _broken

ENCODINGS = (
    ("latin-1", "grün", "Größe"),
    ("cp1252", "grün", "€ „Größe“"),
    ("koi8-r", "цвет", "Размер"),
    ("gbk", "颜色", "大小"),
    ("euc-jp", "色名", "大きさ"),
    ("shift_jis", "色名", "大表"),
)

MODULE = '''# -*- coding: {encoding} -*-
"""{text} text."""
from dep import helper


class Box{name}:
    """Holds {text}."""

    def size{name}(self, x):
        """Says {text}."""
        return "{text}", helper(x)


def outer(x):
    y = {name}(x); return "{text}" + str(helper(y))


def {name}(a):
    return helper(a), "{long}"
'''


def _rows(graph, filename):
    nodes = {node.id: asdict(node) for node in graph.iter_nodes()}
    for node in nodes.values():
        if node["kind"] == NodeKind.FILE and node["file_path"] == filename:
            del node["size_bytes"]
    return nodes, {(edge.source_id, edge.target_id, edge.type): asdict(edge) for edge in graph.iter_edges()}


def _observations(repo, encoding, name, text, filename="old.py"):
    path = repo.path / filename
    module = MODULE.format(encoding=encoding, name=name, text=text, long=text * 10)
    if filename != "old.py":
        module = "#!/usr/bin/env python3\n" + module
    raw = module.encode(encoding)
    path.write_bytes(raw)
    compile(raw, path.name, "exec")
    repo.write("dep.py", "def helper(x):\n    return x\n")
    if filename == "old.py":
        repo.write(
            "use.py",
            f"from old import {name}, Box{name}\n\n\ndef elsewhere():\n    return {name}(2), Box{name}().size{name}(3)\n",
        )
    base = repo.commit("base")
    head_bytes = module.replace(f"{text} text.", f"{text} updated.").encode(encoding)
    path.write_bytes(head_bytes)
    repo.write("dep.py", "def replacement(x):\n    return x\n")
    head = repo.commit("head")

    log = []
    with SnapshotBuilder(repo.path, log=log.append) as builder:
        before = builder.at(base)
        after = builder.at(head, seed=before)
        assert any(line.startswith("Review graph refreshed from") for line in log), log
        built, updated = _rows(before.graph, filename), _rows(after.graph, filename)
        lines = before.lines(filename), after.lines(filename)
    assert path.read_bytes() == head_bytes

    report = review(repo.path, base=base, head=head)
    places = {
        (finding.symbol, tuple((place.path, place.line) for place in finding.places))
        for finding in report.findings
        if finding.rule == "removed-still-referenced"
    }
    assert any(path == filename for _, sites in places for path, _ in sites)
    return built, updated, lines, places


@pytest.mark.parametrize("encoding,name,text", ENCODINGS, ids=[codec for codec, _, _ in ENCODINGS])
@pytest.mark.parametrize("unicode_names", (True, False), ids=("name", "text"))
def test_encoding_twins_have_the_same_graph_and_review_places(git_repo, encoding, name, text, unicode_names):
    name = name if unicode_names else "green"
    twin = _observations(git_repo("twin"), "utf-8", name, text)
    legacy = _observations(git_repo("legacy"), encoding, name, text)
    assert legacy == twin


def test_python_script_without_extension_has_the_same_graph_as_utf8(git_repo):
    twin = _observations(git_repo("twin"), "utf-8", "grün", "Größe", "run-command")
    legacy = _observations(git_repo("legacy"), "latin-1", "grün", "Größe", "run-command")
    assert legacy == twin


def test_open_encoded_edit_can_be_reviewed_updated_and_explained(git_repo, tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_EMBED_MODEL", "off")
    repo = git_repo("open-edits")
    path = repo.path / "old.py"
    source = MODULE.format(encoding="latin-1", name="grün", text="Größe", long="Größe" * 10)
    before = source.encode("latin-1")
    path.write_bytes(before)
    repo.write("dep.py", "def helper(x):\n    return x\n")
    repo.write("use.py", "from old import grün, Boxgrün\n\n\ndef elsewhere():\n    return grün(2), Boxgrün().sizegrün(3)\n")
    repo.write("settings.py", "MODE = 'test'\n")
    base = repo.commit("base")
    db = tmp_path / "graph" / "graph.db"
    runner = CliRunner()
    options = ["--repo", str(repo.path), "--db", str(db)]
    built = runner.invoke(cli, ["build", *options], catch_exceptions=False)
    assert built.exit_code == 0, built.output

    explained = runner.invoke(cli, ["explain", "grün", *options], catch_exceptions=False)
    assert explained.exit_code == 0 and "Größe" in explained.output, explained.output

    after = source.replace("def grün(a):", "def grün(a, more):").encode("latin-1")
    path.write_bytes(after)
    files = {"old.py"}
    assert read_blob(repo.path, base, "old.py", raw=True) == before
    assert read_listed(repo.path, "old.py", files, raw=True) == after
    assert syntax_error(path) is None
    with flows.graphs(repo.path, base, WORKTREE) as (report, _):
        assert report.context is not None
        assert 'grün(x); return "Größe"' in report.context.head.line("old.py", 15)
        assert {(one.path, one.line) for one in _broken(report.context)} == {("old.py", 15), ("use.py", 5)}

    updated = runner.invoke(cli, ["build", *options, "--incremental", "--verbose"], catch_exceptions=False)
    assert updated.exit_code == 0, updated.output
    assert "Incremental build complete" in updated.output and "falling back to full build" not in updated.output

    callers = runner.invoke(cli, ["callers", "helper", *options], catch_exceptions=False)
    assert callers.exit_code == 0 and "old.py" in callers.output, callers.output
    explained_again = runner.invoke(cli, ["explain", "grün", *options], catch_exceptions=False)
    assert explained_again.exit_code == 0 and "def grün(a, more)" in explained_again.output, explained_again.output
