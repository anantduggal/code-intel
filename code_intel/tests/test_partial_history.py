"""History in a checkout whose remote has the old file contents."""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from pathlib import Path

import pytest

from code_intel.advanced.changes import changes
from code_intel.advanced.history import History
from code_intel.advanced.why import format_why, why
from code_intel.review import children
from code_intel.tests.conftest import GitRepo
from code_intel.tests.hermetic_git import own_settings
from code_intel.tests.test_advanced_changes import _graph


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    repo = GitRepo(tmp_path_factory.mktemp("history") / "shop")
    repo.git("config", "uploadpack.allowFilter", "true")
    repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
    for n in range(10):
        if n == 5:
            repo.move("old.py", "prices.py")
        path = "prices.py" if n >= 5 else "old.py"
        text = f"def total(items):\n    # Include the delivery charge in the total.\n    return sum(items) + {n}\n"
        repo.write(path, text)
        repo.commit(f"Set the delivery charge to {n}")
    graph, _ = _graph(repo, {"prices.py": text})
    return repo, graph


def _partial(repo: GitRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    clone, asked, pack = tmp_path / "clone", tmp_path / "asked", tmp_path / "pack"
    repo.git("clone", "-q", "--filter=blob:none", repo.path.as_uri(), str(clone))
    pack.write_text(f'#!/bin/sh\necho "$GIT_TERMINAL_PROMPT" >> {shlex.quote(str(asked))}\nexec git upload-pack "$@"\n')
    pack.chmod(0o755)
    alias = (tmp_path / "only-in-global-config").as_uri()
    settings = tmp_path / "gitconfig"
    settings.write_text(own_settings(f'[url "{repo.path.as_uri()}"]\n    insteadOf = {alias}\n'))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    subprocess.run(["git", "remote", "set-url", "origin", alias], cwd=clone, check=True)
    subprocess.run(["git", "config", "remote.origin.uploadpack", shlex.quote(str(pack))], cwd=clone, check=True)
    return clone, asked


@pytest.mark.parametrize("command", ["why", "changes"])
@pytest.mark.parametrize("knows_no_lazy_fetch", [True, False])
def test_a_cold_then_warm_clone_gives_the_full_history_across_an_edited_rename(shop, tmp_path, monkeypatch, command, knows_no_lazy_fetch):
    repo, graph = shop
    clone, asked = _partial(repo, tmp_path, monkeypatch)
    if not knows_no_lazy_fetch:
        monkeypatch.setattr("code_intel.advanced.history.NO_NET", {})

    def answer(root):
        if command == "changes":
            return changes(graph, "total", "HEAD~9", repo=root, max_commits=12).as_dict()
        result = why(graph, "total", {"": root}).as_dict()
        result.pop("elapsed_ms")
        return result

    expected = answer(repo.path)
    assert len(expected["commits"]) >= 9 and not asked.exists()
    assert answer(clone) == expected
    calls = asked.read_text().splitlines()
    assert 1 <= len(calls) <= 3 and set(calls) == {"0"}  # one per name and one to identify a rename
    assert answer(clone) == expected
    assert asked.read_text().splitlines() == calls


@pytest.mark.parametrize("merge", [False, True])
@pytest.mark.parametrize("command", ["log", "blame"])
def test_rename_candidates_arrive_together_without_their_older_versions(tmp_path, monkeypatch, merge, command):
    repo = GitRepo(tmp_path / "shop")
    repo.git("config", "uploadpack.allowFilter", "true")
    repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
    for fee in range(3):
        for i in range(12):
            repo.write(f"unused/{i}.py", f"charge = {i} + {fee}\n")
        repo.write("old.py", f"def total(items):\n    # Include the delivery charge in the total.\n    return sum(items) + {fee}\n")
        repo.commit(f"Set fee to {fee}")
    if merge:
        repo.git("switch", "-qc", "shipping")
        repo.write("shipping.py", "distance = 1\n")
        repo.commit("Add shipping")
        repo.git("switch", "-q", "main")
        repo.git("merge", "--no-ff", "--no-commit", "shipping")
    repo.git("rm", "-qr", "unused")
    repo.move("old.py", "prices.py")
    for fee in (3, 4):
        repo.write("prices.py", f"def total(items):\n    # Include the delivery charge in the total.\n    return sum(items) + {fee}\n")
        repo.commit(f"Set fee to {fee}")
    clone, asked = _partial(repo, tmp_path, monkeypatch)
    args = ("log", "-L1,3:prices.py", "-s", "--format=%s") if command == "log" else ("blame", "--porcelain", "-L1,3", "--", "prices.py")
    expected = repo.git(*args)
    assert "Set fee to 0" in expected
    assert History(clone, "prices.py", 10).text(*args, timeout=10).strip() == expected
    assert len(asked.read_text().splitlines()) <= 3  # current name, rename candidates, previous name
    missing = repo.git("-C", str(clone), "rev-list", "--objects", "--missing=print", "HEAD")
    assert sum(row.startswith("?") for row in missing.splitlines()) >= 24  # two older versions of each unused file


def test_a_recent_rename_does_not_read_the_whole_log(tmp_path, monkeypatch):
    repo = GitRepo(tmp_path / "shop")
    repo.git("config", "uploadpack.allowFilter", "true")
    repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
    commits = (
        f"commit refs/heads/main\ncommitter A <a@example.invalid> {1700000000 + i} +0000\ndata 1\nx\nM 100644 inline file\ndata 4\n{i:04}\n"
        for i in range(2000)
    )
    subprocess.run(["git", "fast-import", "--quiet"], cwd=repo.path, input="".join(commits).encode(), check=True)
    repo.git("checkout", "HEAD", "--", "file")
    repo.write("old.py", "def total(items):\n    # Delivery charge included.\n    return sum(items) + 1\n")
    repo.commit("Prices")
    repo.move("old.py", "prices.py")
    repo.write("prices.py", "def total(items):\n    # Delivery charge included.\n    return sum(items) + 2\n")
    repo.commit("Move and edit")
    clone, _ = _partial(repo, tmp_path, monkeypatch)
    args = ("log", "-L1,3:prices.py", "-s", "--format=%s")
    expected = repo.git(*args)
    read, headers = os.read, 0

    def count(fd, size):
        nonlocal headers
        chunk = read(fd, size)
        headers += chunk.count(b":100644 ")
        return chunk

    monkeypatch.setattr(os, "read", count)
    assert History(clone, "prices.py", 10).text(*args, timeout=10).strip() == expected == "Move and edit\nPrices"
    assert 0 < headers < 1000  # even with pipe read-ahead, less than half the older changes


def test_unavailable_older_history_keeps_local_blame_and_code_notes(tmp_path, monkeypatch):
    repo = GitRepo(tmp_path / "shop")
    repo.git("config", "uploadpack.allowFilter", "true")
    for n in range(3):
        repo.write("prices.py", f"def total(items):\n    return sum(items) + {n}\n")
        repo.commit(f"Charge {n}")
    text = "def total(basket, *, tax=0):\n    # Tax first because the shop pays it.\n    value = tax\n    for each in basket:\n        value += each\n    return value\n"
    repo.write("prices.py", text)
    owner = repo.commit("Count the tax first")
    graph, _ = _graph(repo, {"prices.py": text})
    clone, _ = _partial(repo, tmp_path, monkeypatch)
    repo.git("-C", str(clone), "blame", "prices.py")
    (tmp_path / "pack").write_text("#!/bin/sh\nexit 1\n")
    result = why(graph, "total", {"": clone})
    assert result.note == "Git could not fetch the missing file history from the remote."
    assert result.mode == "blame"
    assert [(c.sha, c.lines_today) for c in result.commits] == [(owner, 6)]
    rendered = format_why(result)
    assert "Tax first because the shop pays it" in rendered
    assert rendered.count(result.note) == 1 and result.note + "." not in rendered


def test_changes_gets_the_callers_diff_together_without_downloading_their_histories(tmp_path, monkeypatch):
    repo = GitRepo(tmp_path / "shop")
    repo.git("config", "uploadpack.allowFilter", "true")
    repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
    for n in range(4):
        files = {"prices.py": f"def total(items):\n    return sum(items) + {n}\n"}
        for name in ("cash", "credit", "debit", "voucher"):
            files[f"{name}.py"] = f"from prices import total\n\ndef {name}(items):\n    return total(items) + {n}\n"
        for path, text in files.items():
            repo.write(path, text)
        repo.commit(f"Change fees to {n}")
        if n == 0:
            # The window starts on a commit that did not itself touch any of these paths.
            repo.write("shipping.py", "fee = 1\n")
            repo.commit("Set up shipping")
    graph, _ = _graph(repo, files)
    clone, asked = _partial(repo, tmp_path, monkeypatch)
    expected = changes(graph, "total", "HEAD~3", repo=repo.path)
    assert len(expected.around) == 4
    assert changes(graph, "total", "HEAD~3", repo=clone).as_dict() == expected.as_dict()
    assert len(asked.read_text().splitlines()) <= 2  # one diff plus one history
    missing = subprocess.check_output(["git", "rev-list", "--objects", "--missing=print", "HEAD"], cwd=clone)
    assert sum(row.startswith(b"?") for row in missing.splitlines()) == 8  # two intermediate versions of each caller


@pytest.mark.parametrize("command", ["why", "changes"])
@pytest.mark.parametrize("silent", [False, True])
def test_the_remote_is_asked_once_and_stops_with_the_question(shop, tmp_path, monkeypatch, command, silent):
    repo, graph = shop
    clone, asked = _partial(repo, tmp_path, monkeypatch)
    action = "exec sleep 30" if silent else "exit 1"
    (tmp_path / "pack").write_text(f"#!/bin/sh\necho $$ >> {shlex.quote(str(asked))}\n{action}\n")
    run = children.run_git

    def short_fetch(argv, **kw):
        assert 0 < kw["timeout"] <= (10 if command == "why" else 60)
        return run(argv, **{**kw, "timeout": min(2, kw["timeout"])})

    monkeypatch.setattr(children, "run_git", short_fetch)
    if command == "why":
        answer = why(graph, "total", {"": clone}).note
    else:
        answer = changes(graph, "total", "HEAD~9", repo=clone).error
    expected = (
        "The remote did not send the missing file history in time."
        if silent
        else "Git could not fetch the missing file history from the remote."
    )
    assert answer == expected
    (pid,) = asked.read_text().splitlines()
    # The transport can be a zombie until its new parent reaps it.
    until = time.monotonic() + 3
    while True:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < until, "git left its transport running"
        time.sleep(0.01)
