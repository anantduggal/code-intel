from __future__ import annotations

import pytest

from code_intel.review import graph_tools, start
from code_intel.review.engine import review


@pytest.mark.parametrize(
    ("way", "ignored"),
    [
        ("committed head", True),
        ("folder rule", True),
        ("staged rules", True),
        ("unstaged rules", True),
        ("negated rule", False),
        ("removed rule", False),
        ("local excludes", False),
    ],
)
def test_a_deleted_module_uses_only_the_reviewed_heads_ignore_rules(git_repo, way, ignored):
    repo = git_repo("ignored-review")
    path = "shop/gen/api.py"
    repo.write(".gitignore", ".code-intel/\n")
    repo.write("shop/__init__.py", "")
    repo.write("shop/gen/__init__.py", "")
    repo.write(path, "def load(value):\n    return value\n")
    repo.write("shop/pay.py", "from shop.gen.api import load\n\ndef pay(value):\n    return load(value)\n")
    if way in ("negated rule", "removed rule"):
        repo.write(".gitignore", f"/{path}\n")
        repo.git("add", "-f", path)
    repo.commit("tracked source and its importer")
    repo.git("rm", path)

    if way == "folder rule":
        repo.write("shop/.gitignore", "gen/\n")
    elif way == "negated rule":
        repo.write(".gitignore", f"/{path}\n!/{path}\n")
    elif way == "removed rule":
        repo.write(".gitignore", ".code-intel/\n")
    elif way == "local excludes":
        (repo.path / ".git" / "info" / "exclude").write_text(f"/{path}\n")
        global_rules = repo.path.parent / "global-ignore"
        global_rules.write_text(f"/{path}\n")
        repo.git("config", "core.excludesFile", str(global_rules))
    else:
        repo.write(".gitignore", f"/{path}\n")

    if way == "staged rules":
        repo.git("add", ".gitignore")
    if way in ("staged rules", "unstaged rules"):
        report = review(repo.path, "HEAD")
    else:
        repo.commit("remove the module")
        if way == "committed head":
            repo.write(".gitignore", "")
        report = review(repo.path, "HEAD~1..HEAD")

    errors = [finding for finding in report.findings if finding.rule == "removed-still-referenced" and finding.severity == "error"]
    assert bool(errors) is not ignored
    if ignored:
        assert any("Unclear use" in note and "shop/pay.py:4" in note for note in report.notes)
        assert report.context is not None
        reply = start.altered(report.context, start.front(report.context))
        assert f"`{path}` left Git and is ignored" in reply and "shop/pay.py:4" in reply


@pytest.mark.parametrize("rust", [False, True], ids=["typescript", "rust"])
def test_an_ignored_constant_is_told_to_the_agent_as_unclear(git_repo, rust):
    repo = git_repo("ignored-constant")
    if rust:
        source, caller = "src/core.rs", "src/pay.rs"
        repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n')
        repo.write("src/lib.rs", "pub mod core;\npub mod pay;\n")
        repo.write(source, "pub const LIMIT: i64 = 5;\n")
        repo.write(caller, "use crate::core::LIMIT;\n\npub fn pay(x: i64) -> i64 {\n    x + LIMIT\n}\n")
    else:
        source, caller = "core.ts", "pay.ts"
        repo.write(source, "export const LIMIT = 5;\n")
        repo.write(caller, 'import { LIMIT } from "./core";\n\nexport function pay(x: number) {\n  return x + LIMIT;\n}\n')
    repo.commit("source and its caller")
    repo.git("rm", source)
    repo.write(".gitignore", f"/{source}\n")
    repo.commit("ignore the source")

    report = review(repo.path, "HEAD~1..HEAD")
    assert not [f for f in report.findings if f.rule == "removed-still-referenced" and f.path == source and f.severity == "error"]
    assert report.context is not None
    note = start.altered(report.context, start.front(report.context))
    assert f"`{source}` left Git and is ignored" in note and f"{caller}:4" in note
    callers = graph_tools.answer(report, repo.path, "callers", {"symbol": "LIMIT"})
    assert "still use `LIMIT`" not in callers
