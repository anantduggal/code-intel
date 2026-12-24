"""CLI touches: errors name the next step, `--json` prints machine-readable output with progress on stderr."""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import click
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import resolve_graph
from code_intel.tests.graph_fixture import write_repo

SHOP = {
    "shop/__init__.py": '"""A tiny shop."""\n',
    "shop/cart.py": "def total(items):\n    return sum(items)\n\n\ndef checkout(items):\n    return total(items)\n",
}


def _repo(tmp_path: Path) -> Path:
    repo = write_repo(tmp_path / "shop", SHOP)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Dana Shop",
        "GIT_AUTHOR_EMAIL": "dana@example.com",
        "GIT_COMMITTER_NAME": "Dana Shop",
        "GIT_COMMITTER_EMAIL": "dana@example.com",
    }
    subprocess.run(["git", "commit", "-q", "-m", "shop"], cwd=repo, check=True, env=env)
    return repo


def _runner() -> CliRunner:
    """A runner that keeps stderr apart from stdout, on every click the project allows (click>=8.0).

    click < 8.2 mixes them unless given ``mix_stderr=False``; 8.2 keeps them apart and dropped the parameter. The
    parameter is looked up rather than named in the call, so the type checker accepts either version.
    """
    opts: dict[str, Any] = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    return CliRunner(**opts)


def test_build_json_is_parseable_and_progress_goes_to_stderr(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    db = repo / ".code-intel" / "graph.db"
    res = _runner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--json", "--verbose"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["mode"] == "full" and data["nodes"] > 0 and data["edges"] > 0
    assert data["revision"] and data["db"] == str(db)
    assert "Build complete" in res.stderr and "Build complete" not in res.stdout


def test_build_outside_a_git_repo_says_what_to_do(tmp_path: Path) -> None:
    res = _runner().invoke(cli, ["build", "--repo", str(tmp_path)])
    assert res.exit_code == 1
    assert "is not a git repository" in res.stderr
    assert "Next:" in res.stderr and "--repo" in res.stderr


def test_unknown_language_points_at_the_languages_command(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    res = _runner().invoke(cli, ["build", "--repo", str(repo), "--db", str(repo / ".ci" / "graph.db"), "--no-language", "cobol"])
    assert res.exit_code == 1
    assert "unknown language(s) cobol" in res.stderr and "code-intel languages" in res.stderr


def test_check_json_and_missing_graph(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    db = repo / ".code-intel" / "graph.db"
    assert _runner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    res = _runner().invoke(cli, ["check", "--db", str(db), "--json"])
    data = json.loads(res.stdout)
    assert res.exit_code == (0 if data["ok"] else 1) and data["nodes"] > 0
    missing = _runner().invoke(cli, ["check", "--db", str(tmp_path / "none" / "graph.db")])
    assert missing.exit_code == 2 and "Next: build the graph first: code-intel build" in missing.stderr


def test_serve_without_a_graph_names_the_build_command(tmp_path: Path) -> None:
    res = _runner().invoke(cli, ["serve", "--db", str(tmp_path / "nowhere" / "graph.db")])
    assert res.exit_code == 1
    assert "no graph at" in res.stderr and "code-intel build --repo <repo> --db" in res.stderr


def _commands(cmd: click.Command = cli, name: str = "code-intel") -> Iterator[tuple[str, click.Command]]:
    """``cmd`` and every visible command under it, by full name (``code-intel models list``)."""
    yield name, cmd
    if isinstance(cmd, click.Group):
        for sub_name, sub in sorted(cmd.commands.items()):
            if not sub.hidden:
                yield from _commands(sub, f"{name} {sub_name}")


def test_every_command_has_a_user_facing_summary() -> None:
    for name, cmd in _commands():
        first = (cmd.help or "").strip().splitlines()[0] if cmd.help else ""
        assert first, f"`{name}` has no help text"
        assert not re.search(r"\bPhase \d|placeholder", first), f"`{name}` help is internal: {first!r}"


def test_every_option_says_what_it_does() -> None:
    """`--help` and the CLI reference page (generated from these texts) show an option without one as a bare flag."""
    bare = [
        f"{name} {'/'.join(o.opts)}"
        for name, cmd in _commands()
        for o in cmd.params
        if isinstance(o, click.Option) and not o.hidden and not o.help
    ]
    assert not bare, "options with no help text: " + ", ".join(bare)


def test_the_command_walk_reaches_subcommands() -> None:
    names = [name for name, _ in _commands()]
    assert {"code-intel", "code-intel models", "code-intel models list"} <= set(names), names


#: The commands that print no JSON, each with the reason. Every other command takes `--json` or `--format json`.
NO_JSON = {
    "code-intel serve": "a long-running MCP server on stdio",
    "code-intel explore": "a long-running web server for the explorer",
    "code-intel pack": "a token-budgeted text map that an agent reads as it is",
    "code-intel rules": "a text that an agent reads as it is",
    "code-intel skill": "a procedure that an agent reads as it is",
    "code-intel models pull": "a download: the exit code says whether it worked, and `models list --json` shows the result",
    "code-intel setup": "not yet: with --review, a second writer prints its own changes before setup's",
    "code-intel synthesize": "writes feature pages with a model: the pages are its output",
    "code-intel backfill-features": "rebuilds the feature index from the pages on disk: the index files are its output",
}


def _prints_json(cmd: click.Command) -> bool:
    """True when ``cmd`` takes ``--json``, or a ``--format`` with ``json`` among its choices."""
    return any(
        "--json" in o.opts or ("--format" in o.opts and isinstance(o.type, click.Choice) and "json" in o.type.choices)
        for o in cmd.params
        if isinstance(o, click.Option)
    )


def test_every_command_prints_json_or_is_listed_with_its_reason() -> None:
    leaves = {name: cmd for name, cmd in _commands() if not isinstance(cmd, click.Group)}
    unlisted = sorted(name for name, cmd in leaves.items() if not _prints_json(cmd) and name not in NO_JSON)
    assert not unlisted, f"add --json to these commands, or list them in NO_JSON with the reason: {unlisted}"
    stale = sorted(name for name in NO_JSON if name not in leaves or _prints_json(leaves[name]))
    assert not stale, f"these commands print JSON now or are gone; take them out of NO_JSON: {stale}"


def test_incremental_build_json_says_incremental(tmp_path: Path) -> None:
    files = {f"shop/m{i}.py": f"def f{i}(x):\n    return x + {i}\n" for i in range(12)}  # small changes stay incremental
    repo = write_repo(tmp_path / "shop", files)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Dana Shop",
        "GIT_AUTHOR_EMAIL": "dana@example.com",
        "GIT_COMMITTER_NAME": "Dana Shop",
        "GIT_COMMITTER_EMAIL": "dana@example.com",
    }
    subprocess.run(["git", "commit", "-qm", "shop"], cwd=repo, check=True, env=env)
    db = repo / ".code-intel" / "graph.db"
    assert _runner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    (repo / "shop" / "m3.py").write_text("def f3(x):\n    return x + 33\n")
    subprocess.run(["git", "commit", "-qam", "tweak"], cwd=repo, check=True, env=env)
    res = _runner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--incremental", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["mode"] == "incremental" and data["db"] == str(db)
    assert data["nodes"] > 0 and data["edges"] > 0
    again = _runner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--incremental", "--json"])
    assert again.exit_code == 0, again.output
    same = json.loads(again.stdout)  # nothing changed: the published revision is reported, not rebuilt
    assert same["mode"] == "current" and same["revision"] == data["revision"] and same["nodes"] == data["nodes"]


def _build_shown(repo: Path) -> str:
    result = _runner().invoke(cli, ["build", "--repo", str(repo), "--db", str(repo / ".code-intel" / "graph.db")])
    assert result.exit_code == 0, result.output
    return result.output + (result.stderr_bytes or b"").decode()  # the note is on stderr; older click splits it out


def test_a_build_with_no_semantic_index_names_the_local_step_that_turns_it_on(tmp_path, monkeypatch):
    """One line with the next step (the local model: no API key), not a warning with an exception in it."""
    import code_intel.cli as cli_module

    monkeypatch.delenv("GCP_CREDENTIALS_JSON", raising=False)  # no Gemini credentials
    monkeypatch.delenv("GOOGLE_CREDENTIALS_JSON", raising=False)
    monkeypatch.setattr(cli_module, "load_local_embedder", lambda: None)
    monkeypatch.delenv("CODE_INTEL_EMBED_MODEL", raising=False)
    shown = _build_shown(_repo(tmp_path))
    assert "Semantic search is off" in shown and "code-intel models pull" in shown
    assert "Warning" not in shown and "skipped (" not in shown


def test_a_build_with_a_local_model_says_nothing_about_semantic_search(tmp_path, monkeypatch):
    """The note must not claim semantic search is off right after the local model embedded the code."""
    import numpy as np

    import code_intel.cli as cli_module
    from search.local_embed import DEFAULT_MODEL, MODELS, LocalEmbedder, read_manifest

    spec = MODELS[DEFAULT_MODEL]

    class FakeModel:
        def embed(self, texts, batch_size=32):
            return (np.ones(spec.dim, dtype=np.float32) for _ in texts)

    monkeypatch.delenv("GCP_CREDENTIALS_JSON", raising=False)  # no Gemini credentials
    monkeypatch.delenv("GOOGLE_CREDENTIALS_JSON", raising=False)
    monkeypatch.setattr(cli_module, "load_local_embedder", lambda: LocalEmbedder(spec, FakeModel()))
    repo = _repo(tmp_path)
    shown = _build_shown(repo)
    assert "Semantic search is off" not in shown
    manifest = read_manifest(resolve_graph(repo / ".code-intel" / "graph.db").parent)  # the published revision
    assert manifest is not None and manifest["model"] == DEFAULT_MODEL and manifest["records"] > 0


def test_the_semantic_search_note_follows_what_is_missing(monkeypatch):
    import importlib.util

    from code_intel.cli import _semantic_search_off_note
    from code_intel.extras import LOCAL_SEARCH, how_to_add

    monkeypatch.setenv("CODE_INTEL_EMBED_MODEL", "off")
    assert _semantic_search_off_note() == ""  # the user turned it off: no nagging
    monkeypatch.setenv("CODE_INTEL_EMBED_MODEL", "no/such-model")
    assert "Next: code-intel models list" in _semantic_search_off_note()
    monkeypatch.delenv("CODE_INTEL_EMBED_MODEL")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert f"Next: {how_to_add(LOCAL_SEARCH)} && code-intel models pull" in _semantic_search_off_note()
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    assert _semantic_search_off_note().endswith("Next: code-intel models pull")
