"""A new process can reuse Go standard declarations without changing the graph."""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from code_intel.freshness import copies
from code_intel.tests.test_go_update import write
from pipeline.languages import go
from pipeline.languages.base import RepoCtx
from pipeline.languages.go_std_cache import StandardLibrary

pytest.importorskip("tree_sitter_go")

_READ = """
import hashlib, importlib.metadata, sys
from pathlib import Path
from unittest.mock import patch
from code_intel.tests import test_go_update as project
from code_intel.repo_config import RepoConfig, RepoSpec
from pipeline.languages import go
from pipeline.scan import ScanContext

root, other = map(Path, sys.argv[1:3])
scan = ScanContext(config=RepoConfig((RepoSpec("shop", root), RepoSpec("other", other))))
ctx = project.RepoCtx("shop", root, scan=scan)
parsed = go.GoPlugin._parsed
version = importlib.metadata.version
def read(self, items, *args):
    if self is go._std():
        print(items[0].ipath)
    return parsed(self, items, *args)

def installed(name):
    return version(name) + (sys.argv[3] if name == "tree-sitter-go" else "")

with patch.object(project, "RepoCtx", return_value=ctx), patch.object(go.GoPlugin, "_parsed", read), patch.object(importlib.metadata, "version", installed):
    graph, _plugin = project.built(root)
print(hashlib.sha256(repr((graph.kept, list(graph.iter_nodes()), list(graph.iter_edges()))).encode()).hexdigest())
"""


def _build(root: Path, cache: Path, other: Path, version: str = "") -> tuple[list[str], str]:
    result = subprocess.run(
        [sys.executable, "-P", "-c", _READ, str(root), str(other), version],
        env={**os.environ, "XDG_CACHE_HOME": str(cache), "PYTHONHASHSEED": "1", "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert not result.stderr
    *parsed, graph = result.stdout.splitlines()
    return parsed, graph


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    root = tmp_path / "shop"
    write(
        root,
        {
            "go.mod": "module shop\n",
            "a.go": 'package shop\nimport "sync"\ntype T struct{}\nfunc (T) Run() {}\nfunc f(t T) { sync.OnceValue(func() T { return t })().Run() }\n',
        },
    )
    return root


def test_a_second_process_reuses_only_intact_matching_declarations(shop: Path, tmp_path: Path) -> None:
    cache, other = tmp_path / "cache", tmp_path / "other"
    parsed, graph = _build(shop, cache, other)
    assert "sync" in parsed
    assert _build(shop, cache, other) == ([], graph)
    for record in (cache / "code-intel" / "go-std").rglob("*"):
        if record.is_file():
            record.write_bytes(record.read_bytes()[:-1])
    assert _build(shop, cache, other) == (parsed, graph)
    assert _build(shop, cache, other) == ([], graph)
    assert _build(shop, cache, other, ".changed") == (parsed, graph)
    blocked = tmp_path / "not-a-directory"
    blocked.touch()
    assert _build(shop, blocked, other) == (parsed, graph)


@pytest.mark.parametrize("secondary", [False, True])
def test_cache_root_above_a_checkout_never_writes_inside_it(shop: Path, tmp_path: Path, secondary: bool) -> None:
    cache = tmp_path / "cache"
    checkout = cache / "code-intel" / "go-std"
    checkout.mkdir(parents=True, mode=0o700)
    if secondary:
        root, other = shop, checkout
    else:
        root, other = checkout, shop
        for file in shop.iterdir():
            (root / file.name).write_bytes(file.read_bytes())
    before = set(checkout.rglob("*"))
    parsed, _ = _build(root, cache, other)
    assert "sync" in parsed and set(checkout.rglob("*")) == before


@pytest.mark.parametrize("home_is_input", [False, True])
def test_a_home_kept_in_git_can_cache_builds_unless_it_is_an_input(
    shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_is_input: bool
) -> None:
    home = shop if home_is_input else tmp_path
    (home / ".git").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    cache = home / ".cache"
    notes = copies._private(shop)
    other = tmp_path / "other"
    parsed, graph = _build(shop, cache, other)
    assert "sync" in parsed
    again, same = _build(shop, cache, other)
    assert same == graph
    if home_is_input:
        assert notes is None and again == parsed and not cache.exists()
    else:
        assert (notes, again) == (cache / "code-intel" / "builds", [])


@pytest.mark.parametrize(("home", "temporary"), [(True, False), (False, True), (False, False)])
def test_a_missing_temporary_folder_or_home(
    shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: bool, temporary: bool
) -> None:
    def no_home() -> Path:
        raise RuntimeError("No home")

    def no_temp() -> str:
        raise FileNotFoundError("No usable temporary directory")

    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", (lambda: tmp_path) if home else no_home)
    monkeypatch.setattr("tempfile.gettempdir", (lambda: str(tmp_path)) if temporary else no_temp)
    own, temp = tmp_path / ".cache" / "code-intel", tmp_path / f"code-intel-{os.getuid()}"
    notes = copies._private(shop)
    assert notes == (own / "builds" if home else temp / "builds" if temporary else None)
    for parse in (True, not home):
        reader = go.GoPlugin()
        with patch.object(go, "_std", return_value=reader), patch.object(reader, "_parsed", wraps=reader._parsed) as parsed:
            assert go._std_package("sync", StandardLibrary(RepoCtx("shop", shop))) is not None
            assert parsed.called is parse
    assert not (temp / "go-std").exists()


def test_overlapping_reads_see_all_files_of_a_standard_package(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = go.GoPlugin()
    monkeypatch.setattr(go, "_std", lambda: reader)
    take_in = reader._take_in
    first_file, asking, answered = Event(), Event(), Event()

    def pause(part: go.FileRead) -> None:
        take_in(part)
        if part.file.package.import_path == "syscall" and not first_file.is_set():
            first_file.set()
            assert asking.wait(10)
            # Give a premature return time to observe the incomplete tables.
            answered.wait(0.5)

    def second() -> set[str]:
        asking.set()
        package = go._std_package("syscall", None)
        assert package is not None
        missing = set(package.files).difference(reader._files)
        answered.set()
        return missing

    monkeypatch.setattr(reader, "_take_in", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(go._std_package, "syscall", None)
        assert first_file.wait(10)
        other = pool.submit(second)
        first.result(timeout=10)
        assert not other.result(timeout=10)
