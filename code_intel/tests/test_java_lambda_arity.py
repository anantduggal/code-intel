"""Java overloads that differ only in a functional parameter. A lambda passes to a JDK functional interface only with as
many parameters as its one abstract method takes, so `setAll(a, i -> i)` is `setAll(T[], IntFunction)` and
`setAll(a, () -> 0)` is `setAll(T[], Supplier)`. A method reference other than `Type[]::new` says no arity, and a
repository's own functional interface is not in the JDK table: those stay ties, and ties link nothing."""

from __future__ import annotations

import subprocess
import textwrap

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph_diff import load_graph
from code_intel.tests.test_java_plugin import _calls, needs_grammar
from pipeline.languages.java_jdk import FUNCTIONAL_ARITY

SHOP = "src/main/java/com/example/shop"
FILES = {
    f"{SHOP}/Fill.java": """
        package com.example.shop;

        import java.util.function.Consumer;
        import java.util.function.Function;
        import java.util.function.IntFunction;
        import java.util.function.Supplier;

        public class Fill {
            public static <T> T[] setAll(T[] array, IntFunction<? extends T> generator) {
                return array;
            }

            public static <T> T[] setAll(T[] array, Supplier<? extends T> generator) {
                return array;
            }

            public static <T> T copy(T source, Function<Integer, T> allocator) {
                return source;
            }

            public static <T> T copy(T source, Supplier<T> allocator) {
                return source;
            }

            public static void run(Runnable task) {
            }

            public static void run(Consumer<String> task) {
            }

            public static <T> void make(Maker<T> maker) {
            }

            public static <T> void make(Supplier<T> maker) {
            }
        }
        """,
    f"{SHOP}/Maker.java": """
        package com.example.shop;

        public interface Maker<T> {
            T make();
        }
        """,
    f"{SHOP}/Uses.java": """
        package com.example.shop;

        public class Uses {
            Integer[] byIndex(Integer[] a) {
                return Fill.setAll(a, i -> i);
            }

            Integer[] bySupplier(Integer[] a) {
                return Fill.setAll(a, () -> 0);
            }

            int[] byArrayConstructor(int[] a) {
                return Fill.copy(a, int[]::new);
            }

            int[] byTypedLambda(int[] a) {
                return Fill.copy(a, (Integer n) -> new int[n]);
            }

            void byNothing() {
                Fill.run(() -> { });
            }

            void byOne() {
                Fill.run(s -> { });
            }

            void byMethodReference() {
                Fill.run(String::length);
            }

            void byOwnInterface() {
                Fill.make(() -> 1);
            }
        }
        """,
}
Q = "com.example.shop:"


@pytest.fixture(scope="module")
def calls(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = tmp_path_factory.mktemp("java_lambda_arity")
    repo = root / "shop"
    for rel, src in FILES.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src).lstrip())
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    db = root / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return _calls(load_graph(db.parent))


@needs_grammar
@pytest.mark.parametrize(
    ("caller", "callee", "other"),
    [
        ("byIndex", "setAll(T[],IntFunction)", "setAll(T[],Supplier)"),
        ("bySupplier", "setAll(T[],Supplier)", "setAll(T[],IntFunction)"),
        ("byArrayConstructor", "copy(T,Function)", "copy(T,Supplier)"),
        ("byTypedLambda", "copy(T,Function)", "copy(T,Supplier)"),
        ("byNothing", "run(Runnable)", "run(Consumer)"),
        ("byOne", "run(Consumer)", "run(Runnable)"),
    ],
)
def test_a_lambdas_parameter_count_picks_the_overload(calls: dict, caller: str, callee: str, other: str) -> None:
    assert (f"{Q}Uses.{caller}", f"{Q}Fill.{callee}") in calls
    assert (f"{Q}Uses.{caller}", f"{Q}Fill.{other}") not in calls


@needs_grammar
@pytest.mark.parametrize("caller", ["byMethodReference", "byOwnInterface"])
def test_no_arity_or_a_repository_interface_stays_a_tie(calls: dict, caller: str) -> None:
    assert not any(src == f"{Q}Uses.{caller}" and dst.startswith(f"{Q}Fill.") for src, dst in calls)


def test_the_jdk_table_counts_the_one_abstract_methods_parameters() -> None:
    assert (FUNCTIONAL_ARITY["Supplier"], FUNCTIONAL_ARITY["IntFunction"], FUNCTIONAL_ARITY["BiFunction"]) == (0, 1, 2)
    assert FUNCTIONAL_ARITY["Comparator"] == 2 and FUNCTIONAL_ARITY["Runnable"] == 0
