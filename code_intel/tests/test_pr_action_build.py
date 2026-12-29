"""The Action's "Build the graph" step builds on the cached base graph, and reports the mode the build really ran.

The step's shell script is run as written in action.yml, with the two inputs it reads filled in, so the step itself is
tested, not a copy of it. Before this test, the step looked for graph-dir/manifest.json. A build publishes its files
under graphs/<rev>/ behind CURRENT, so that file never existed and every pull request paid a full build.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from code_intel.db import GraphStore
from code_intel.freshness.revisions import resolve_graph
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.hermetic_git import GIT_SETTINGS

ROOT = Path(__file__).resolve().parents[2]
ACTION = ROOT / ".github" / "actions" / "code-intel-pr" / "action.yml"
INPUTS = {"${{ inputs.graph-dir }}": ".code-intel", "${{ inputs.build-args }}": ""}
_GIT = {
    "GIT_AUTHOR_NAME": "Dana Shop",
    "GIT_AUTHOR_EMAIL": "dana@example.com",
    "GIT_COMMITTER_NAME": "Dana Shop",
    "GIT_COMMITTER_EMAIL": "dana@example.com",
    "GIT_CONFIG_GLOBAL": GIT_SETTINGS,
    "GIT_CONFIG_NOSYSTEM": "1",
}
# Five modules, so changing one stays under the share of changed files at which an incremental build falls back.
SHOP = {
    ".gitignore": ".code-intel/\n",
    "shop/__init__.py": '"""A tiny shop."""\n',
    "shop/cart.py": "def total(items):\n    return sum(items)\n",
    "shop/tax.py": "from shop.cart import total\n\n\ndef tax(items):\n    return total(items) // 10\n",
    "shop/orders.py": "from shop.tax import tax\n\n\ndef place(items):\n    return tax(items)\n",
    "shop/refunds.py": "from shop.cart import total\n\n\ndef refund(items):\n    return -total(items)\n",
}


def _script() -> str:
    (step,) = [s for s in yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"] if s.get("id") == "build"]
    script = step["run"]
    for expression, value in INPUTS.items():
        script = script.replace(expression, value)
    assert "${{" not in script, "the build step reads an input this test does not fill in"
    return script


def _bin(tmp: Path) -> Path:
    """`code-intel` and `python`, both this interpreter (the Action installs code-intel into setup-python's)."""
    b = tmp / "bin"
    b.mkdir()
    (b / "code-intel").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m code_intel.cli "$@"\n')
    (b / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for f in b.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return b


def _commit(repo: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env={**os.environ, **_GIT})
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=repo, check=True, env={**os.environ, **_GIT})


def _run_build_step(repo: Path, bindir: Path, output: Path) -> dict[str, str]:
    """Run the step in *repo* as GitHub does (bash -eo pipefail); what it wrote to $GITHUB_OUTPUT."""
    env = {**os.environ, **_GIT, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "GITHUB_OUTPUT": str(output)}
    res = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _script()],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert res.returncode == 0, res.stderr[-2000:]
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


def _carried() -> list[str]:
    """What the action saves on the default branch, and restores for a pull request: GitHub finds it again by the same paths alone."""
    steps = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]
    restore, save = (
        [s["with"]["path"] for s in steps if s.get("uses", "").startswith(f"actions/cache/{what}@")] for what in ("restore", "save")
    )
    assert restore == save and len(save) == 1
    return save[0].replace("${{ inputs.graph-dir }}", INPUTS["${{ inputs.graph-dir }}"]).split()


@pytest.mark.parametrize(
    ("carried", "shared"),
    [(True, False), (False, False), (False, True)],
    ids=["the graph of the default branch", "a graph that the pull request brings", "a build in a shared runner cache"],
)
def test_a_pull_request_is_built_on_the_graph_of_the_default_branch_alone(tmp_path: Path, carried: bool, shared: bool) -> None:
    repo = write_repo(tmp_path / "shop", SHOP)
    _commit(repo, "shop")
    bindir = _bin(tmp_path)
    assert _run_build_step(repo, bindir, tmp_path / "out1")["mode"] == "full"
    if shared:
        # A runner can share its user's cache with an ordinary build in another checkout.
        subprocess.run(
            [bindir / "code-intel", "build", "--repo", ".", "--db", ".code-intel/graph.db"],
            cwd=repo,
            env={**os.environ, **_GIT},
            check=True,
            timeout=300,
        )
    if not carried:
        subprocess.run(["git", "add", "-f", ".code-intel"], cwd=repo, check=True, env={**os.environ, **_GIT})
    (repo / "shop" / "cart.py").write_text("def total(items):\n    return sum(items) + 0\n", encoding="utf-8")
    _commit(repo, "cart: total")
    runner = tmp_path / "runner"
    subprocess.run(["git", "clone", "-q", str(repo), str(runner)], check=True, env={**os.environ, **_GIT})
    if carried:
        for path in _carried():
            shutil.copytree(repo / path, runner / path)
    assert _run_build_step(runner, bindir, tmp_path / "out2")["mode"] == ("incremental" if carried else "full")


def test_a_later_build_runs_incrementally_on_the_cached_graph(tmp_path: Path) -> None:
    repo = write_repo(tmp_path / "shop", SHOP)
    _commit(repo, "shop")
    bindir = _bin(tmp_path)

    first = _run_build_step(repo, bindir, tmp_path / "out1")
    assert first["mode"] == "full"  # nothing cached yet
    assert first["seconds"].isdigit()

    (repo / "shop" / "cart.py").write_text("def total(items):\n    return sum(items) + 0\n", encoding="utf-8")
    _commit(repo, "cart: total")
    assert _run_build_step(repo, bindir, tmp_path / "out2")["mode"] == "incremental"

    # Nothing changed since: the build says so instead of claiming a build it did not run.
    assert _run_build_step(repo, bindir, tmp_path / "out3")["mode"] == "current"


@pytest.mark.parametrize("older", [True, False], ids=["older-fork", "same-program"])
def test_restore_prefers_the_fork_when_main_has_moved(tmp_path: Path, monkeypatch, older: bool) -> None:
    steps = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]
    checkout = next(s for s in steps if s.get("name", "").startswith("Check out the pull request head"))
    restore = next(s["with"] for s in steps if s.get("id") == "cache")
    (save,) = [s for s in steps if s.get("uses", "").startswith("actions/cache/save@")]
    assert save["if"] == "github.event_name == 'push' && github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    bindir = _bin(tmp_path)
    repo = write_repo(tmp_path / "shop", SHOP)
    env = {**os.environ, **_GIT}

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True, timeout=30).strip()

    settings = next(s["run"] for s in steps if s.get("id") == "settings")
    saved = {}

    def prefix_for(args: str = "") -> str:
        script = settings.replace("${{ inputs.graph-dir }}", ".code-intel").replace("${{ inputs.build-args }}", args)
        output = tmp_path / "settings"
        output.write_text("")
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=repo,
            check=True,
            env={**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "GITHUB_OUTPUT": str(output), "RUNNER_OS": "Linux"},
            timeout=30,
        )
        return dict(line.split("=", 1) for line in output.read_text().splitlines())["prefix"]

    def archive(name: str) -> str:
        _commit(repo, name)
        sha = git("rev-parse", "HEAD")
        saved[sha] = save["with"]["key"].replace("${{ steps.settings.outputs.prefix }}", prefix_for()).replace("${{ github.sha }}", sha)
        _run_build_step(repo, bindir, tmp_path / name)
        for path in _carried():
            shutil.move(repo / path, tmp_path / sha / path)
        return sha

    if older:
        # Leave enough unchanged files for a refresh from the tip as well as from the fork.
        for n in range(10):
            (repo / f"m{n}.py").write_text(f"def f{n}(): return {n}\n")
        old = tmp_path / "old"
        marker = next((ROOT / "pipeline/graph_changes").glob("*.txt"))
        shutil.copytree(ROOT / "pipeline", old / "pipeline", ignore=shutil.ignore_patterns(marker.name, "__pycache__"))
        with monkeypatch.context() as patch:
            patch.setenv("PYTHONPATH", str(old), prepend=os.pathsep)
            fork = archive("fork")
    else:
        fork = archive("fork")
    cart = repo / "shop/cart.py"
    main = repo / "shop/refunds.py"
    main.write_text("def target_only(): pass\n")
    tip = archive("tip")
    main.write_text("def newest_only(): pass\n")
    newest = archive("newest")
    git("checkout", "-q", "--detach", fork)
    cart.write_text("def total(items): return sum(items) + 1\n")
    _commit(repo, "head")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "--detach", tip)
    legacy = "code-intel-graph-Linux-"
    prefix = prefix_for()
    assert prefix != prefix_for("--exclude 'vendor/'")
    assert prefix.startswith("code-intel-build-Linux-")
    assert saved[tip] == prefix + tip
    assert (saved[fork] == prefix + fork) is not older

    def restore_keys(base: str) -> list[str]:
        script = (
            checkout["run"]
            .replace("${{ github.event.pull_request.head.sha }}", head)
            .replace("${{ github.event.pull_request.base.sha }}", base)
        )
        output = tmp_path / f"checkout-{base}"
        output.touch()
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=repo,
            check=True,
            env={**env, "GITHUB_OUTPUT": str(output), "RUNNER_OS": "Linux"},
            timeout=30,
        )
        assert git("rev-parse", "HEAD") == head
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())

        def expand(value: str) -> str:
            value = value.replace("${{ runner.os }}", "Linux")
            value = value.replace("${{ github.event.pull_request.base.sha || github.sha }}", base)
            value = value.replace(
                "${{ steps.checkout.outputs.fork || github.event.pull_request.base.sha || github.sha }}", outputs.get("fork", base)
            )
            return value.replace("${{ steps.settings.outputs.prefix }}", prefix)

        return [expand(restore["key"]), *expand(restore["restore-keys"]).split()]

    keys = restore_keys(tip)
    assert keys == [prefix + fork, prefix + tip, prefix, legacy + tip, legacy]

    assert checkout["id"] == "checkout"
    assert restore_keys(fork) == [prefix + fork, prefix + fork, prefix, legacy + fork, legacy]
    # Both commits exist but have no visible common ancestor, as in a shallow checkout.
    unrelated = git("commit-tree", "HEAD^{tree}", "-m", "unrelated")
    assert restore_keys(unrelated) == [prefix + unrelated, prefix + unrelated, prefix, legacy + unrelated, legacy]

    def rows(root: Path) -> tuple[list[str], list[str]]:
        with GraphStore(resolve_graph(root / ".code-intel/graph.db")) as store:
            store.init_db(read_only=True)
            graph = store.read()
            return sorted(map(str, graph.nodes())), sorted(map(str, graph.get_edges()))

    def report(root: Path) -> dict[str, object]:
        raw = subprocess.check_output(
            [bindir / "code-intel", "pr", "--base", tip, "--head", head, "--json"],
            cwd=root,
            env={**env, "XDG_CACHE_HOME": str(root / ".git/cache")},
            text=True,
            timeout=120,
        )

        body = json.loads(raw)
        assert "error" not in body["checks"]
        del body["elapsed_ms"], body["checks"]["seconds"]
        return body

    assert _run_build_step(repo, bindir, tmp_path / "fresh")["mode"] == "full"
    expected = rows(repo), report(repo)
    # In the smaller same-program fixture reverting main as well crosses the full-build threshold.
    for case, available, selected in (
        ("hit", [newest, tip, fork], tip if older else fork),
        ("legacy", [tip], tip),
        ("mixed", [tip, newest], newest),
        ("miss", [newest, tip], tip),
        ("prefix", [newest], newest),
        ("refused", [tip], tip) if older else ("refused", [fork], fork),
        ("empty", [], None),
    ):
        runner = tmp_path / case
        git("clone", "-q", str(repo), str(runner))
        archives = {sha: saved[sha] for sha in available}
        if case in ("legacy", "mixed"):
            archives[tip] = legacy + tip
        match = next((sha for key in keys for sha, name in archives.items() if name.startswith(key)), None)
        assert match == selected
        if match:
            for path in _carried():
                if case != "refused" or path != ".git/code-intel":
                    shutil.copytree(tmp_path / match / path, runner / path)
            assert rows(runner) == rows(tmp_path / match)
            assert ("target_only" in str(rows(runner))) == (match == tip)
            changed = git("diff", "--name-only", match, head).splitlines()
            assert changed == (["shop/cart.py"] if match == fork else ["shop/cart.py", "shop/refunds.py"])
        mode = _run_build_step(runner, bindir, tmp_path / f"{case}.out")["mode"]
        can_update = case != "refused" and (match == fork or (older and match is not None))
        assert mode == ("incremental" if can_update else "full"), case
        assert rows(runner) == expected[0], case
        assert report(runner) == expected[1], case


@pytest.mark.parametrize("probe", ["exit 2", "echo 0123456789abcdef0123456789abcdef; exit 1", "exit 0", "echo one; echo two; exit 0"])
def test_old_or_broken_key_command_still_reports(tmp_path, probe):
    steps = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]
    settings = next(s["run"] for s in steps if s.get("id") == "settings")
    for expression, value in INPUTS.items():
        settings = settings.replace(expression, value)
    repo = write_repo(tmp_path / "shop", SHOP)
    _commit(repo, "base")
    bindir = _bin(tmp_path)
    # An installed package with the normal build and pr commands but no matching private API.
    cli = bindir / "code-intel"
    cli.write_text(cli.read_text().replace("exec ", f'case " $* " in *" --cache-key "*) {probe};; esac\nexec '))
    python = bindir / "python"
    python.write_text(python.read_text().replace("exec ", 'if [ "$2" = "-" ]; then exit 1; fi\nexec '))
    output = tmp_path / "key"
    env = {**os.environ, **_GIT, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "GITHUB_OUTPUT": str(output), "RUNNER_OS": "Linux"}
    log = subprocess.check_output(["bash", "-eo", "pipefail", "-c", settings], cwd=repo, env=env, text=True, timeout=30)
    assert len(log.splitlines()) == 1 and "commit-only" in log
    assert output.read_text().splitlines() == ["prefix=code-intel-graph-Linux-"]
    for step in steps:
        if step.get("id") == "cache" or step.get("uses", "").startswith("actions/cache/save@"):
            assert step["with"]["key"].startswith("${{ steps.settings.outputs.prefix }}")
    assert not (repo / ".code-intel").exists()
    _run_build_step(repo, bindir, tmp_path / "first")
    (repo / "shop/cart.py").write_text("def total(items): return sum(items) + 1\n")
    _commit(repo, "head")
    assert _run_build_step(repo, bindir, tmp_path / "second")["mode"] == "incremental"
    raw = subprocess.check_output([cli, "pr", "--base", "HEAD^", "--head", "HEAD", "--json"], cwd=repo, env=env, timeout=120)
    assert "error" not in json.loads(raw)["checks"]
