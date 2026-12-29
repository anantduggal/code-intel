"""Kotlin plug-in (L1 symbols): a construct matrix on a synthetic shop project, the build rules, `check`, dead code
staying quiet while calls are untraced, and the build without the grammar."""

from __future__ import annotations

import importlib.util
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph_diff import load_graph
from code_intel.models import Node
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from pipeline.languages import kotlin
from pipeline.languages.kotlin import KotlinPlugin

needs_grammar = pytest.mark.skipif(importlib.util.find_spec("tree_sitter_kotlin") is None, reason="tree-sitter-kotlin not installed")

MAIN = "src/main/kotlin/shop"
CART = f"{MAIN}/cart/Cart.kt"
CATALOG = f"{MAIN}/catalog/Catalog.kt"
FILES = {
    CART: """
        package shop.cart

        import shop.catalog.Item

        /**
         * A cart of items.
         */
        @Suppress("unused")
        data class Cart(val id: Int, private val items: MutableList<Item> = mutableListOf()) {
            constructor(name: String) : this(name.length)

            val size: Int get() = items.size
            var note = ""

            fun add(item: Item) {
                items.add(item)
            }

            fun add(item: Item, quantity: Int) {
                repeat(quantity) { add(item) }
            }

            inner class Line(val item: Item)

            companion object {
                const val LIMIT = 50
                val EMPTY = Cart(0)
                fun empty(): Cart = EMPTY
            }
        }
        """,
    CATALOG: """
        package shop.catalog

        sealed interface Item {
            val price: Long
        }

        enum class Size(val code: Int) {
            SMALL(1),
            LARGE(2) {
                override fun label() = "L"
            };

            open fun label() = name
        }

        annotation class Featured(val rank: Int)

        object Catalog {
            private val items = mutableListOf<Item>()

            internal fun register(item: Item) {
                items.add(item)
            }
        }

        typealias Items = List<Item>

        const val CURRENCY = "EUR"
        val DEFAULT_SIZE = Size.SMALL
        var lastLookup = 0L
        val Item.cents: Long get() = price * 100

        fun Item.describe(): String = "item"

        fun lookup(code: Int): Size? {
            fun matches(s: Size) = s.code == code
            val listener = object : Runnable {
                override fun run() {}
            }
            return Size.values().firstOrNull { matches(it) }
        }
        """,
    "src/test/kotlin/shop/cart/CartTest.kt": """
        package shop.cart

        import org.junit.jupiter.api.Test

        class CartTest {
            @Test
            fun addsItems() {}
        }
        """,
    f"{MAIN}/Generated.kt": """
        // Generated code. DO NOT EDIT.
        package shop

        fun generated() {}
        """,
}


# shapes tree-sitter-kotlin 1.1.0 misreads without a syntax error
MISREAD = {
    f"{MAIN}/Api.kt": """
        package shop

        @Target(AnnotationTarget.CLASS)
        @Retention(AnnotationRetention.BINARY)
        annotation class Audited

        annotation class Plain

        object `-Legacy` {
            fun size(): Int = 0
        }
        """,
    f"{MAIN}/Wrapped.kt": """
        package shop

        class Wrapped(private val inner: Store) : Store by inner {
            fun extra() {}
        }
        """,
    # the grammar fails on these: masked before parsing
    f"{MAIN}/Ledger.kt": """
        package shop

        class Ledger
        @PublishedApi internal constructor(val id: Int) {
            fun balance(): Int = 0
        }
        """,
    f"{MAIN}/Till.kt": """
        package shop

        class Till
        @PublishedApi internal constructor(val id: Int) {
            fun open(): Int {
                val copy = id
                get(copy)
                return copy
            }
        }
        """,
    f"{MAIN}/Meter.kt": """
        package shop

        class Meter {
            val size
                @JvmName("size")
                get() = 1

            fun read(): Int = 0
        }
        """,
}


def _repo(root: Path, files: dict[str, str] = FILES) -> Path:
    repo = root / "shop"
    for rel, src in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src).lstrip("\n"))
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*g, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory):
    if importlib.util.find_spec("tree_sitter_kotlin") is None:
        pytest.skip("tree-sitter-kotlin not installed")
    root = tmp_path_factory.mktemp("kotlin")
    db = root / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(_repo(root)), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return db, load_graph(db.parent)


@needs_grammar
def test_update_reads_changed_and_previously_unreadable_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Repo(tmp_path / "shop")
    db = tmp_path / "update" / "graph.db"
    repo.write(CART, textwrap.dedent(FILES[CART]))
    repo.write("Lost.kt", "package shop.cart\nclass Lost\n")
    repo.write("Empty.kt", "package shop.cart\n")
    repo.write("Generated.kt", "// DO NOT EDIT\nclass Generated\n")
    repo.write("Old.kt", "package shop.cart\nclass Old\n")
    repo.write("Item.kt", "package shop.cart\nclass Item\n")
    repo.write("Price.java", "package shop.cart; class Price {}")
    repo.commit("shop")
    reads: list[str] = []
    original = kotlin.read_source
    fail = True

    def read(path: Path) -> bytes:
        reads.append(path.name)
        if path.name == "Lost.kt" and fail:
            raise OSError
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(kotlin, "read_source", read)
        build(repo.path, db, incremental=False)
        assert not any(n.name == "Lost" for n in load(db).iter_nodes())
        (repo.path / "Old.kt").rename(repo.path / "New.kt")
        repo.write("Item.kt", "package shop.cart\nclass Goods\n")
        repo.write("More.kt", "package shop.cart\nfun Cart.total() = 1\n")
        repo.commit("rename, add and edit")
        reads.clear()
        fail = False
        assert "Incremental build complete" in build(repo.path, db, incremental=True)
        assert sorted(reads) == ["Empty.kt", "Generated.kt", "Item.kt", "Lost.kt", "More.kt", "New.kt"]
        assert any(n.name == "Lost" for n in load(db).iter_nodes())
        after_edit = tmp_path / "after_edit" / "graph.db"
        build(repo.path, after_edit, incremental=False)
        assert not stored_db_diff(db, after_edit)
        repo.write("Price.java", "package shop.cart; class Price { int value; }")
        repo.commit("Java alone")
        reads.clear()
        assert "Incremental build complete" in build(repo.path, db, incremental=True)
        assert sorted(reads) == ["Empty.kt", "Generated.kt"]
    fresh = tmp_path / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(db, fresh)


def _meta(node: Node) -> dict[str, Any]:
    return node.metadata or {}


def _kotlin(g) -> dict[str, Node]:
    return {n.id: n for n in g.iter_nodes() if (n.metadata or {}).get("language") == "kotlin"}


@needs_grammar
def test_a_class_spans_its_annotations_and_carries_its_kdoc(built) -> None:
    _db, g = built
    cart = _kotlin(g)[f"{CART}:Cart:Class"]
    assert cart.qualified_name == "shop.cart:Cart"
    assert (cart.start_line, cart.end_line, _meta(cart)["name_line"]) == (8, 30, 9)
    assert cart.docstring == "A cart of items."
    assert cart.decorators == ['@Suppress("unused")']
    assert _meta(cart)["modifiers"] == ["data"]


@needs_grammar
def test_type_kinds_objects_and_companions(built) -> None:
    _db, g = built
    nodes = _kotlin(g)
    assert _meta(nodes[f"{CART}:Cart.Line:Class"])["modifiers"] == ["inner"]
    assert _meta(nodes[f"{CART}:Cart.Companion:Class"])["companion"] is True  # a companion without a name
    assert _meta(nodes[f"{CATALOG}:Catalog:Class"])["object"] is True
    assert _meta(nodes[f"{CATALOG}:Item:Interface"])["modifiers"] == ["sealed"]
    assert nodes[f"{CATALOG}:Size:Enum"].kind == NodeKind.ENUM
    assert _meta(nodes[f"{CATALOG}:Featured:Interface"])["annotation_type"] is True


@needs_grammar
def test_constructors_are_methods_named_after_their_class(built) -> None:
    """The primary constructor where the header declares one, and each `constructor(..)`: overloads by erased types."""
    _db, g = built
    nodes = _kotlin(g)
    primary = nodes[f"{CART}:Cart.Cart(Int,MutableList):Method"]
    assert _meta(primary)["constructor"] is True and _meta(primary)["primary"] is True
    assert _meta(nodes[f"{CART}:Cart.Cart(String):Method"])["constructor"] is True
    assert f"{CATALOG}:Size.Size:Method" in nodes and f"{CATALOG}:Catalog.Catalog:Method" not in nodes  # objects: none


@needs_grammar
def test_functions_methods_and_extensions(built) -> None:
    _db, g = built
    nodes = _kotlin(g)
    assert {
        f"{CART}:Cart.add(Item):Method",
        f"{CART}:Cart.add(Item,Int):Method",
        f"{CART}:Cart.Companion.empty:Method",
        f"{CATALOG}:Size.label:Method",
        f"{CATALOG}:lookup:Function",
    } <= set(nodes)
    describe = nodes[f"{CATALOG}:Item.describe:Function"]  # an extension names its receiver, as the compiler does
    assert describe.qualified_name == "shop.catalog:Item.describe" and _meta(describe)["receiver"] == "Item"
    register = nodes[f"{CATALOG}:Catalog.register:Method"]
    assert (_meta(register)["visibility"], _meta(register)["exported"]) == ("internal", False)


@needs_grammar
def test_constants_are_what_compiles_to_a_static_final_field(built) -> None:
    _db, g = built
    constants = {n.id.split(":")[1] for n in _kotlin(g).values() if n.kind == NodeKind.CONSTANT}
    assert constants == {
        "Cart.Companion.LIMIT",
        "Cart.Companion.EMPTY",
        "Size.SMALL",
        "Size.LARGE",
        "Catalog.items",
        "CURRENCY",
        "DEFAULT_SIZE",
    }  # not: class properties, vars, extension properties


@needs_grammar
def test_nothing_local_is_a_symbol(built) -> None:
    """A local function, an object expression's method, an enum entry's body and a type alias have no node."""
    _db, g = built
    names = {n.name for n in _kotlin(g).values()}
    assert not names & {"matches", "run", "Items", "listener", "cents", "note", "size"}
    assert [n.id for n in _kotlin(g).values() if n.name == "label"] == [f"{CATALOG}:Size.label:Method"]


@needs_grammar
def test_defines_tree(built) -> None:
    _db, g = built
    defines = {
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in g.iter_edges()
        if e.type == EdgeType.DEFINES and e.target_id.startswith(CART)
    }
    assert {
        ("Cart.kt", "Cart"),
        ("Cart", "Cart.Companion"),
        ("Cart.Companion", "Cart.Companion.empty"),
        ("Cart", "Cart.add(Item)"),
    } <= defines


@needs_grammar
def test_tests_and_generated_files(built) -> None:
    _db, g = built
    nodes = _kotlin(g)
    assert nodes["src/test/kotlin/shop/cart/CartTest.kt:CartTest.addsItems:Method"].is_test
    assert not nodes[f"{CART}:Cart:Class"].is_test
    assert not any(n.file_path.endswith("Generated.kt") for n in nodes.values())


@needs_grammar
def test_dead_code_leaves_kotlin_alone_until_calls_are_traced(built) -> None:
    _db, g = built
    nodes = _kotlin(g).values()
    assert nodes and all(_meta(n)["calls_traced"] is False and _meta(n)["dead_code_roots"] is False for n in nodes)
    assert not any("dead_status" in _meta(n) for n in nodes)


@needs_grammar
def test_check_passes(built) -> None:
    db, _g = built
    res = CliRunner().invoke(cli, ["check", "--db", str(db)])
    assert res.exit_code == 0, res.output


def test_build_without_the_grammar_skips_kotlin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "tree_sitter_kotlin" else real(name, *a))
    assert not KotlinPlugin().available()
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(_repo(tmp_path)), "--db", str(db), "--verbose"])
    assert res.exit_code == 0, res.output
    assert "Language kotlin skipped: its grammar is not installed" in res.output
    assert not any(n.file_path.endswith(".kt") for n in load_graph(db.parent).iter_nodes())


@needs_grammar
def test_shapes_the_grammar_misreads_are_still_symbols(tmp_path: Path) -> None:
    """The grammar reads an annotation class with annotations before it as an expression (the next bare
    `annotation class` too), and a delegating class's body as a lambda passed to its delegate. A name in backticks
    is the compiler's name without them."""
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(_repo(tmp_path, MISREAD)), "--db", str(db)])
    assert res.exit_code == 0, res.output
    nodes = _kotlin(load_graph(db.parent))
    api, wrapped = f"{MAIN}/Api.kt", f"{MAIN}/Wrapped.kt"
    assert _meta(nodes[f"{api}:Audited:Interface"])["annotation_type"] is True
    assert _meta(nodes[f"{api}:Plain:Interface"])["annotation_type"] is True
    assert {f"{api}:-Legacy:Class", f"{api}:-Legacy.size:Method", f"{wrapped}:Wrapped.extra:Method"} <= set(nodes)


@needs_grammar
def test_layouts_the_grammar_fails_on_are_masked_and_keep_their_lines(tmp_path: Path) -> None:
    """A primary constructor alone on the line after its class name with two words before it, and an annotation
    alone on the line before an untyped property's getter, fail to parse. Their extra words are blanked to spaces,
    so every line stays where it was, and the constructor keeps its visibility."""
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(_repo(tmp_path, MISREAD)), "--db", str(db)])
    assert res.exit_code == 0, res.output
    nodes = _kotlin(load_graph(db.parent))
    ledger, meter = f"{MAIN}/Ledger.kt", f"{MAIN}/Meter.kt"
    assert (nodes[f"{ledger}:Ledger.balance:Method"].start_line, nodes[f"{meter}:Meter.read:Method"].start_line) == (5, 8)
    assert _meta(nodes[f"{ledger}:Ledger.Ledger:Method"])["visibility"] == "internal"


@needs_grammar
def test_a_file_masking_does_not_make_parse_is_read_as_written(tmp_path: Path) -> None:
    """Till.kt has the split constructor and a second trap the masks do not cover (a `get(..)` call after a local
    `val`). Masked, it still fails and loses even its class; read as written, the class stays."""
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(_repo(tmp_path, MISREAD)), "--db", str(db)])
    assert res.exit_code == 0, res.output
    assert f"{MAIN}/Till.kt:Till:Class" in _kotlin(load_graph(db.parent))
