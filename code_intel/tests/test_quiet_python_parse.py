"""User Python is parsed without writing its compile warnings to command output."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from code_intel.constants import NodeKind
from code_intel.tests.differential import load
from pipeline import source as source_io


def test_commands_keep_project_syntax_warnings_off_stderr(git_repo, tmp_path: Path) -> None:
    repo = git_repo("shop")
    source = 'def pattern():\n    return "\\*"\n\ndef use():\n    return pattern()\n'
    repo.write("pyproject.toml", '[project]\nname="shop"\nversion="0.1.0"\n')
    repo.write("shop.py", source)
    repo.write("project/settings.py", 'ROOT_URLCONF = "project.urls"\n')
    repo.write(
        "project/urls.py",
        'from django.urls import path\nfrom shop import use\nurlpatterns = [path("shop/\\*", use)]\n',
    )
    repo.commit("initial")
    repo.write("shop.py", source.replace("return pattern()", "return pattern().strip()"))
    repo.commit("change the caller")
    db = tmp_path / "state" / "graph.db"
    results = {}
    for command, extra in (
        ("build", ["--db", str(db)]),
        ("diff-impact", ["HEAD~1..HEAD", "--db", str(db), "--json"]),
        ("review", ["HEAD~1..HEAD", "--no-model", "--no-cache", "--format", "json"]),
    ):
        result = subprocess.run(
            [
                sys.executable,
                "-P",
                "-W",
                "always:invalid escape sequence",
                "-m",
                "code_intel.cli",
                command,
                "--repo",
                str(repo.path),
                *extra,
            ],
            env={
                **os.environ,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "CODE_INTEL_EMBED_MODEL": "off",
            },
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        results[command] = result
    assert any(node.kind == NodeKind.ENDPOINT and "shop/\\*" in node.id for node in load(db).iter_nodes())
    assert "shop.py:use:Function" in results["diff-impact"].stdout
    assert isinstance(json.loads(results["review"].stdout), dict)
    assert {command: result.stderr for command, result in results.items() if result.stderr} == {}


def test_concurrent_project_parses_restore_warning_filters(monkeypatch) -> None:
    first_inside, second_ready, second_inside, first_done = Event(), Event(), Event(), Event()

    def parse(text: bytes | str, filename: str, mode: str) -> ast.AST:
        if text == "first":
            first_inside.set()
            assert second_ready.wait(10)
            # With unlocked filters, let the second parse enter before the first one restores the filters.
            second_inside.wait(1)
        else:
            second_inside.set()
            assert first_done.wait(10)
        return ast.parse(text, filename=filename, mode=mode)

    def first() -> None:
        try:
            source_io.parse_python("first")
        finally:
            first_done.set()

    def second() -> None:
        second_ready.set()
        source_io.parse_python("second")

    monkeypatch.setattr(source_io, "ast", SimpleNamespace(parse=parse))
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(first)
            assert first_inside.wait(10)
            b = pool.submit(second)
            a.result(timeout=10)
            b.result(timeout=10)
        warnings.warn("ordinary warning after parsing", RuntimeWarning, stacklevel=1)

    assert any(str(item.message) == "ordinary warning after parsing" for item in seen)


def _already_a_node(call: ast.Call, parents: dict[ast.AST, ast.AST], ast_names: set[str]) -> bool:
    """An AST-typed parameter can be evaluated without parsing text."""
    if not call.args or not isinstance(arg := call.args[0], ast.Name):
        return False
    at = parents.get(call)
    while at is not None and not isinstance(at, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        at = parents.get(at)
    if at is None:
        return False
    parameters = at.args
    for param in (*parameters.posonlyargs, *parameters.args, *parameters.kwonlyargs):
        annotation = param.annotation
        if param.arg == arg.id and isinstance(annotation, ast.Attribute) and isinstance(annotation.value, ast.Name):
            kind = getattr(ast, annotation.attr, None) if annotation.value.id in ast_names else None
            return isinstance(kind, type) and issubclass(kind, ast.AST)
    return False


def test_runtime_python_text_is_parsed_only_in_the_shared_helper() -> None:
    root = Path(__file__).resolve().parents[2]
    tracked = (
        subprocess.check_output(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--",
                ":(glob)code_intel/**/*.py",
                ":(glob)pipeline/**/*.py",
                ":(glob)search/**/*.py",
                ":(exclude)code_intel/tests",
            ],
            timeout=10,
        )
        .decode()
        .split("\0")
    )
    bad = []
    for filename in filter(None, tracked):
        tree = ast.parse((root / filename).read_bytes(), filename=filename)
        nodes = list(ast.walk(tree))
        ast_names = {
            alias.asname or alias.name for node in nodes if isinstance(node, ast.Import) for alias in node.names if alias.name == "ast"
        }
        direct_imports = {
            alias.asname or alias.name: alias.name
            for node in nodes
            if isinstance(node, ast.ImportFrom) and node.module == "ast"
            for alias in node.names
        }
        helpers = {"parse_python": "parse", "python_literal": "literal_eval"}
        allowed = {
            inside: helpers[node.name]
            for node in tree.body
            if filename == "pipeline/source.py" and isinstance(node, ast.FunctionDef) and node.name in helpers
            for inside in ast.walk(node)
        }
        parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
        for call in (node for node in nodes if isinstance(node, ast.Call)):
            target = call.func
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id in ast_names:
                method = target.attr
            else:
                method = direct_imports.get(target.id) if isinstance(target, ast.Name) else None
            if method not in ("parse", "literal_eval") or allowed.get(call) == method:
                continue
            if method == "literal_eval" and _already_a_node(call, parents, ast_names):
                continue
            bad.append(f"{filename}:{call.lineno} ({method})")
    assert not bad, f"Use pipeline.source for these parse calls: {', '.join(bad)}"
