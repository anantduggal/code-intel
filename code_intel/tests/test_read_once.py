"""A build reads each source file once, whatever the language and however many stages need it."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pytest

import pipeline.parse_cache as pc
import pipeline.source
from code_intel.tests.differential import Repo, build
from pipeline.source import read_source

SHOP = {
    "shop/__init__.py": "",
    "shop/cart.py": "from shop.till import charge\n\n\nclass Cart:\n    def pay(self) -> int:\n        return charge(1)\n",
    "shop/till.py": "def charge(n: int) -> int:\n    return n\n",
    "go.mod": "module shop\n\ngo 1.22\n",
    "main.go": 'package main\n\nimport "shop/till"\n\nfunc main() { till.Charge(1) }\n',
    "till/till.go": "package till\n\nfunc Charge(n int) int { return n }\n",
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/main.rs": "mod till;\n\nfn main() { till::charge(1); }\n",
    "src/till.rs": "pub fn charge(n: i32) -> i32 { n }\n",
    "package.json": '{"name": "shop"}\n',
    "web/cart.ts": 'import { charge } from "./till"\n\nexport function pay(): number { return charge(1) }\n',
    "web/till.ts": "export function charge(n: number): number { return n }\n",
    "java/Till.java": "class Till { static int charge(int n) { return n; } int pay() { return charge(1); } }\n",
}
SOURCES = {name for name in SHOP if name.endswith((".py", ".go", ".rs", ".ts", ".java"))}
# These ask whether a file changed during the build, or count its lines before a stage reads it. For the note of the next question that is
# asked of a file that is younger than the coarsest clock, as each one here.
READ_THE_DISK = {"pipeline.file_state", "pipeline.fingerprint", "pipeline.file_walker", "code_intel.freshness.seen"}


def test_a_build_reads_each_source_file_once(tmp_path: Path, monkeypatch) -> None:
    repo = Repo(tmp_path / "repo")
    for name, text in SHOP.items():
        repo.write(name, text)
    repo.commit("shop")
    reads: Counter[tuple[str, str]] = Counter()

    def counted(read):
        def wrapper(self: Path, *args, **kwargs):
            reader = sys._getframe(1).f_globals["__name__"]
            inside = reader.startswith("pathlib")  # `read_bytes` opens the file through `open` on some Pythons
            if not inside and self.is_relative_to(repo.path) and (name := self.relative_to(repo.path).as_posix()) in SOURCES:
                reads[name, reader] += 1
            return read(self, *args, **kwargs)

        return wrapper

    for method in ("read_bytes", "read_text", "open"):
        monkeypatch.setattr(Path, method, counted(getattr(Path, method)))
    build(repo.path, tmp_path / "graph.db", incremental=False)
    by_stages = {key: n for key, n in reads.items() if key[1] not in READ_THE_DISK}
    assert by_stages == {(name, "pipeline.source"): 1 for name in SOURCES}


def test_two_builds_of_one_session_each_read_the_file(tmp_path: Path) -> None:
    file = tmp_path / "a.go"
    seen = []

    @pc.with_parse_session
    def one_build() -> None:
        first = read_source(file)
        file.write_bytes(first + b"// edited\n")
        seen.append((first, read_source(file)))
        pc.release_build_trees()

    file.write_bytes(b"package a\n")
    with pc.parse_session():
        one_build()
        one_build()
    assert seen == [(b"package a\n",) * 2, (b"package a\n// edited\n",) * 2]
    assert read_source(file) == b"package a\n// edited\n// edited\n"  # outside a build: the disk


def test_the_texts_go_when_the_build_fails() -> None:
    @pc.with_parse_session
    def boom() -> None:
        raise RuntimeError("build failed")

    with pytest.raises(RuntimeError):
        boom()
    assert pipeline.source._texts is None
