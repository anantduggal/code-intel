"""eval/dogfood.py (the CI `dogfood` job) on a tiny shop repo: build, check, incremental vs full, dead-code report."""

from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path

import pytest

pytestmark = pytest.mark.measuring

ROOT = Path(__file__).resolve().parents[2]


def _dogfood():
    spec = importlib.util.spec_from_file_location("dogfood", ROOT / "eval" / "dogfood.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dogfood"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_reports_build_check_incremental_and_dead_code(git_repo, tmp_path: Path) -> None:
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n\n\ndef unused_helper():\n    return 0\n")
    repo.write("shop/checkout.py", "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items)\n")
    for name in ("products", "pricing", "widget", "notify"):  # enough files that one change stays under the 30 % full-rebuild bar
        repo.write(f"shop/{name}.py", f"def {name}_name():\n    return {name!r}\n")
    repo.commit("initial shop")
    repo.write("shop/orders.py", "from shop.checkout import checkout\n\n\ndef place(items):\n    return checkout(items)\n")
    repo.commit("add orders")

    report = tmp_path / "report.md"
    rc = _dogfood().main(["--repo", str(repo.path), "--base", "HEAD~1", "--summary", str(report), "--strict-incremental"])
    text = report.read_text()
    assert rc == 0, text
    assert "`code-intel check`: PASS" in text
    assert "(incremental path); Layer 1 vs full: IDENTICAL" in text
    assert "### Dead code" in text and "### Graph" in text
    assert repo.git("worktree", "list").count("\n") == 0, "the base worktree is removed afterwards"


def test_a_failed_build_is_reported_where_the_base_is_missing_too(git_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = git_repo("shop")
    repo.write("cart.py", "")
    repo.commit("initial shop")
    dogfood = _dogfood()
    monkeypatch.setattr(dogfood, "_build", lambda *_, **__: (3, "no room", 0.0))
    report = tmp_path / "report.md"
    assert dogfood.main(["--repo", str(repo.path), "--base", "no-such-branch", "--summary", str(report)]) == 1
    assert "**Full build failed** (exit 3)" in report.read_text() and "no room" in report.read_text()


def test_the_base_is_built_while_the_other_build_sets_gits_variables(git_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = git_repo("shop")
    repo.write("cart.py", "")
    repo.commit("initial shop")
    dogfood = _dogfood()
    half_set, over = threading.Event(), threading.Event()
    base_build, ended = dogfood._build_base, []
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)

    def full(*_, **__):
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")  # and not yet its GIT_CONFIG_KEY_0
        half_set.set()
        over.wait(60)
        monkeypatch.delenv("GIT_CONFIG_COUNT")
        return 3, "", 0.0

    def base(*args):
        half_set.wait(60)
        try:
            ended.append(base_build(*args)[0])
        finally:
            over.set()

    monkeypatch.setattr(dogfood, "_build", full)
    monkeypatch.setattr(dogfood, "_build_base", base)
    dogfood.main(["--repo", str(repo.path), "--base", "HEAD", "--summary", str(tmp_path / "report.md")])
    assert ended == [0]
