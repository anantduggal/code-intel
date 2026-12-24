"""Invoke the evaluation provider explicitly, independently of the production Java rules."""

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.test_java_plugin import needs_grammar
from eval.dead.polyglot.java_roots import apply_roots
from pipeline.dead_code import detect_dead_code
from pipeline.languages.base import RepoCtx
from pipeline.languages.java import JavaPlugin
from pipeline.symbol_table import SymbolTable

pytestmark = needs_grammar  # not `measuring`: no other test reads some of these forms with the product's own Java parser
STORE = """package shop;
import java.util.function.*;
class Store {
    static void main(String[] args) {
        Runnable callback = Store::onEvent;
        Consumer<Integer> choice = Store::price;
        Runnable nested = Store:: /* selected */ fallback;
    }
    static void onEvent() {}
    static void price(int amount) {}
    static void price(String currency) {}
    static void fallback() {}
    @org.junit.jupiter.api.Test void check() {}
    @Bean Object load() { return new Object(); }
    private void refresh() {}
    void lookup() throws Exception { Store.class.getDeclaredMethod("refresh"); }
    public static Store provider() { return new Store(); }
    // Store::unused and Store.class.getMethod("spare") are only documentation.
    private void unused() {}
    void spare() {}
}
class Basket {
    static void onEvent() {}
    static void price(int amount) {}
}
"""


def _parse(root: Path, files: dict[str, str], mount: str = "") -> tuple[KnowledgeGraph, JavaPlugin]:
    graph = KnowledgeGraph()
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        graph.add_node(Node(f"{mount}{name}:{path.name}:File", path.name, NodeKind.FILE, mount + name))
    plugin = JavaPlugin()
    symbols = SymbolTable()
    ctx = RepoCtx("shop", root, mount)
    plugin.parse(graph, symbols, ctx)
    plugin.trace_calls(graph, symbols, ctx)
    return graph, plugin


def _facts(graph: KnowledgeGraph, local: str) -> dict:
    node = graph.get_node(f"shop/Store.java:{local}:Method")
    assert node is not None, local
    return node.metadata or {}


@pytest.fixture
def store(tmp_path: Path) -> KnowledgeGraph:
    files = {"shop/Store.java": STORE, "META-INF/services/shop.Plugin": "shop.Store # implementation\n"}
    graph, plugin = _parse(tmp_path, files)
    apply_roots(graph, tmp_path, files, index=plugin._index)
    detect_dead_code(graph, tmp_path)
    return graph


def test_framework_and_runtime_hooks_survive(store: KnowledgeGraph) -> None:
    for name in ("main", "check", "load", "refresh", "provider"):
        assert _facts(store, f"Store.{name}")["dead_status"] == "alive"
    assert "ServiceLoader" in _facts(store, "Store.provider")["dead_code_root"]


def test_method_reference_only_keeps_the_selected_class(store: KnowledgeGraph) -> None:
    assert _facts(store, "Store.onEvent")["dead_status"] == "alive"
    assert _facts(store, "Basket.onEvent")["dead_status"] == "dead"


def test_tied_overloads_are_unsafe_to_delete_without_inventing_a_call(store: KnowledgeGraph) -> None:
    for signature in ("price(int)", "price(String)"):
        assert _facts(store, f"Store.{signature}")["dead_status"] == "alive"
    assert not any(".price(" in edge.target_id for edge in store.get_edges(edge_type=EdgeType.CALLS))
    assert _facts(store, "Basket.price")["dead_status"] == "dead"


def test_comments_cannot_make_an_unused_method_live(store: KnowledgeGraph) -> None:
    assert _facts(store, "Store.unused")["dead_status"] == "dead"
    assert _facts(store, "Store.spare")["dead_status"] == "dead"


def test_comment_between_tokens_does_not_hide_a_real_method_reference(store: KnowledgeGraph) -> None:
    assert _facts(store, "Store.fallback")["dead_status"] == "alive"


def test_a_root_mount_does_not_enable_method_grading_in_another_repo(tmp_path: Path) -> None:
    files = {"shop/Store.java": STORE}
    graph, plugin = _parse(tmp_path, files)
    other, _ = _parse(tmp_path / "other", files, "other/")
    for node in other.iter_nodes():
        graph.add_node(node)
    outsider = graph.get_node("other/shop/Store.java:Store.onEvent:Method")
    assert outsider is not None
    before = dict(outsider.metadata or {})
    apply_roots(graph, tmp_path, files, index=plugin._index)
    assert outsider.metadata == before


def test_refreshing_after_a_lookup_is_removed_drops_the_old_root(tmp_path: Path) -> None:
    files = {"shop/Store.java": STORE}
    graph, plugin = _parse(tmp_path, files)
    apply_roots(graph, tmp_path, files, index=plugin._index)
    assert "dead_code_root" in _facts(graph, "Store.refresh")
    (tmp_path / "shop/Store.java").write_text(STORE.replace('Store.class.getDeclaredMethod("refresh");', ""))
    apply_roots(graph, tmp_path, files, index=plugin._index)
    assert "dead_code_root" not in _facts(graph, "Store.refresh")


def test_literal_method_handles_use_the_name_argument_in_a_mounted_module(tmp_path: Path) -> None:
    files = {
        "shop/Store.java": """package shop;
        class Store {
            private static void close() {}
            private void open() {}
            void lookup(java.lang.invoke.MethodHandles.Lookup lookup) throws Exception {
                lookup.findStatic(Store.class, /* name */ "close", java.lang.invoke.MethodType.methodType(void.class));
                // lookup.findVirtual(Store.class, "open", type)
            }
        }"""
    }
    graph, plugin = _parse(tmp_path, files, "service/")
    apply_roots(graph, tmp_path, files, index=plugin._index, mount="service/")
    methods = {node.name: node.metadata or {} for node in graph.iter_nodes() if node.kind == NodeKind.METHOD}
    assert "alive_reference" in methods["close"]["dead_code_root"]
    assert "dead_code_root" not in methods["open"]


def test_unknown_receiver_remains_conservative_within_the_module(tmp_path: Path) -> None:
    files = {
        "shop/Store.java": """package shop;
        class Store {
            void load() { Runnable callback = third.party.Service.make()::refresh; }
            void refresh() {}
        }"""
    }
    graph, plugin = _parse(tmp_path, files)
    apply_roots(graph, tmp_path, files, index=plugin._index)
    assert "alive_reference" in _facts(graph, "Store.refresh")["dead_code_root"]


def test_eval_command_lists_no_candidate_in_an_ignored_file_and_gives_name_lines(git_repo, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    from eval.dead.polyglot.java_methods import main

    repo = git_repo("shop")
    repo.write(
        "src/Checkout.java",
        """class Checkout {
    private void
        spare() {}
    void spare(int count) {}
    public static void main(String[] args) { run(); }
    private static void run() {}
}
""",
    )
    repo.git("add", "src/Checkout.java")
    repo.write(".gitignore", "Local.java\n")
    repo.write("src/Local.java", "class Local { private void ignored() {} }")
    main(["--repo", str(repo.path)])
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"file": "src/Checkout.java", "line": 3, "name": "spare"},
        {"file": "src/Checkout.java", "line": 4, "name": "spare"},
    ]
