"""Java updates resolve saved call sites and imports against the new project."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.differential import Repo, build, stored_db_diff
from pipeline.languages.base import RepoCtx
from pipeline.languages.java import JavaPlugin
from pipeline.symbol_table import SymbolTable

pytest.importorskip("tree_sitter_java")


def parsed_file(root: Path, before: KnowledgeGraph | None = None) -> KnowledgeGraph:
    graph = KnowledgeGraph()
    graph.add_node(Node("A.java:A.java:File", "A.java", NodeKind.FILE, "A.java"))
    plugin = JavaPlugin()
    ctx = RepoCtx("shop", root, before=before)
    symbols = SymbolTable()
    plugin.parse(graph, symbols, ctx)
    plugin.trace_calls(graph, symbols, ctx)
    return graph


def test_damaged_or_absent_record_is_rebuilt(tmp_path: Path) -> None:
    (tmp_path / "A.java").write_text("class A { void f() { g(); } void g() {} }")
    expected = parsed_file(tmp_path)
    for missing in (True, False):
        old = parsed_file(tmp_path)
        records = old.kept["java"]["syntax"]
        if missing:
            records.clear()
        else:
            records["A.java"] = records["A.java"][:-1]
        result = parsed_file(tmp_path, old)
        assert result.kept == expected.kept
        assert list(result.iter_nodes()) == list(expected.iter_nodes())
        assert list(result.iter_edges()) == list(expected.iter_edges())


def test_java_record_is_independent_of_hash_seed(tmp_path: Path) -> None:
    (tmp_path / "A.java").write_text("class A<T, U> { <S, R> T f(T t) { return f(t); } }")
    script = """from pathlib import Path
import sys
from code_intel.tests.test_java_update import parsed_file
sys.stdout.buffer.write(parsed_file(Path(sys.argv[1])).kept['java']['syntax']['A.java'])
"""
    a, b = [
        subprocess.check_output(
            [sys.executable, "-P", "-c", script, str(tmp_path)],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": os.pathsep.join(sys.path)},
            timeout=30,
        )
        for seed in ("1", "2")
    ]
    assert a and a == b


def test_unchanged_caller_sees_new_overload_and_wildcard_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Repo(tmp_path / "shop")
    db = tmp_path / "update" / "graph.db"
    caller = """package shop;
import goods.*;
class Cart<T extends Number> {
    static class Line { int value() { return Price.of(1); } }
    java.util.function.Supplier<Goods> make = Goods::new;
    T pass(T t) { return t; }
}
"""
    repo.write("Cart.java", caller)
    repo.write("Price.java", "package goods; public class Price { public static int of(long n) { return 0; } }")
    repo.write("Other.kt", "package shop\nclass Other\n")
    repo.write("Auto.java", "// DO NOT EDIT\nclass Auto {}")
    repo.commit("shop")
    build(repo.path, db, incremental=False)
    parsed: list[bytes] = []
    extract = JavaPlugin.extract

    def observe(self: JavaPlugin, source: bytes):
        parsed.append(source)
        return extract(self, source)

    monkeypatch.setattr(JavaPlugin, "extract", observe)
    repo.write(
        "Price.java",
        "package goods; public class Price { public static int of(long n) { return 0; } public static int of(int n) { return 1; } }",
    )
    repo.write("Goods.java", "package goods; public class Goods { public Goods() {} }")
    repo.commit("add a match and an overload")
    assert "Incremental build complete" in build(repo.path, db, incremental=True)
    assert caller.encode() not in parsed
    fresh = tmp_path / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    assert caller.encode() in parsed
    assert not stored_db_diff(db, fresh)
    (repo.path / "Goods.java").unlink()
    (repo.path / "new").mkdir()
    (repo.path / "Price.java").rename(repo.path / "new" / "Price.java")
    repo.commit("remove a match and move the overload")
    parsed.clear()
    assert "Incremental build complete" in build(repo.path, db, incremental=True)
    assert caller.encode() not in parsed
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(db, fresh)
