"""Java call chains through generic types. A call on a `List<Cart>`, a `Map<String, List<Cart>>` or an `Optional<Cart>`
is not linked (the JDK is not in the graph), but its value is typed from the receiver's type arguments, so the next
call in the chain is (`carts.get(0).total()` reaches `Cart.total`). A repository's own generic type works the same
way: `get()` returning `T` on a `Box<Cart>` is a Cart."""

from __future__ import annotations

import subprocess
import textwrap

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph_diff import load_graph
from code_intel.tests.test_java_plugin import _calls, needs_grammar
from pipeline.languages.java_jdk import generic_return, type_arguments

SHOP = "src/main/java/com/example/shop"
FILES = {
    f"{SHOP}/Cart.java": """
        package com.example.shop;

        public class Cart {
            public int total() {
                return 0;
            }
        }
        """,
    f"{SHOP}/Receipt.java": """
        package com.example.shop;

        public class Receipt {
            public int total() {
                return 1;
            }
        }
        """,
    f"{SHOP}/Box.java": """
        package com.example.shop;

        import com.example.shop.tags.Label;
        import java.util.List;

        public class Box<T> {
            private T item;

            public Label label() {
                return null;
            }

            public T get() {
                return item;
            }

            public List<T> all() {
                return null;
            }

            public <R> R convert() {
                return null;
            }
        }
        """,
    f"{SHOP}/tags/Label.java": """
        package com.example.shop.tags;

        public class Label {
            public String text() {
                return "";
            }
        }
        """,
    f"{SHOP}/Pair.java": """
        package com.example.shop;

        public class Pair<L, R> {
            public L getLeft() {
                return null;
            }

            public R getRight() {
                return null;
            }
        }
        """,
    f"{SHOP}/CartBox.java": """
        package com.example.shop;

        public class CartBox extends Box<Cart> {
        }
        """,
    f"{SHOP}/Shelf.java": """
        package com.example.shop;

        import java.util.*;

        public class Shelf {
            private final List<Cart> carts = new ArrayList<>();
            private final List<Receipt> receipts = new ArrayList<>();
            private final Map<String, List<Cart>> byOwner = new HashMap<>();
            private final Optional<Cart> current = Optional.empty();

            int fromField() {
                return carts.get(0).total();
            }

            int fromOtherList() {
                return receipts.get(0).total();
            }

            int fromNested(String owner) {
                return byOwner.get(owner).get(0).total();
            }

            int fromLocal() {
                Deque<Cart> queue = new ArrayDeque<>();
                return queue.pop().total();
            }

            int fromAlias() {
                ArrayDeque<Cart> stack = new ArrayDeque<>();
                return stack.peekFirst().total();
            }

            int fromOptional() {
                return current.orElseThrow().total();
            }

            int fromEntry() {
                for (Map.Entry<String, Cart> entry : index().entrySet()) {
                    return entry.getValue().total();
                }
                return 0;
            }

            int fromRepositoryReturn() {
                return index().values().iterator().next().total();
            }

            int fromLowerBound(List<? super Cart> sink) {
                return sink.get(0).hashCode();
            }

            int fromRaw(List raw) {
                return raw.get(0).hashCode();
            }

            int fromBox(Box<Cart> box) {
                return box.get().total();
            }

            int fromPair(Pair<Cart, Receipt> pair) {
                return pair.getRight().total();
            }

            int fromBoxList(Box<Cart> box) {
                return box.all().get(0).total();
            }

            String fromBoxLabel(Box<Cart> box) {
                return box.label().text();
            }

            int fromSubclass(CartBox box) {
                return box.get().total();
            }

            int fromOwnTypeVariable(Box<Cart> box) {
                return box.<Cart>convert().total();
            }

            Map<String, Cart> index() {
                return new HashMap<>();
            }
        }
        """,
}
Q = "com.example.shop:"


@pytest.fixture(scope="module")
def calls(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = tmp_path_factory.mktemp("java_generics")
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
    "caller",
    ["fromField", "fromNested", "fromLocal", "fromAlias", "fromOptional", "fromEntry", "fromRepositoryReturn"],
)
def test_a_chain_through_a_generic_jdk_type_reaches_the_element_types_method(calls: dict, caller: str) -> None:
    assert (f"{Q}Shelf.{caller}", f"{Q}Cart.total") in calls


@needs_grammar
def test_the_type_argument_decides_between_same_named_methods(calls: dict) -> None:
    assert (f"{Q}Shelf.fromOtherList", f"{Q}Receipt.total") in calls
    assert (f"{Q}Shelf.fromOtherList", f"{Q}Cart.total") not in calls
    assert (f"{Q}Shelf.fromPair", f"{Q}Receipt.total") in calls  # Pair<Cart, Receipt>.getRight() is the second
    assert (f"{Q}Shelf.fromPair", f"{Q}Cart.total") not in calls


@needs_grammar
@pytest.mark.parametrize("caller", ["fromBox", "fromBoxList"])
def test_a_repository_generic_types_variable_is_its_receivers_type_argument(calls: dict, caller: str) -> None:
    """`T get()` on a `Box<Cart>` is a Cart; `List<T> all()` is a `List<Cart>`, which the JDK table then reads."""
    assert (f"{Q}Shelf.{caller}", f"{Q}Cart.total") in calls


@needs_grammar
def test_a_return_with_no_type_variable_resolves_where_the_method_was_written(calls: dict) -> None:
    """`Label` is imported by Box.java, not by the caller's file."""
    assert (f"{Q}Shelf.fromBoxLabel", "com.example.shop.tags:Label.text") in calls


@needs_grammar
def test_a_subclass_that_fixes_the_argument_and_a_methods_own_variable_type_nothing(calls: dict) -> None:
    assert (f"{Q}Shelf.fromSubclass", f"{Q}Cart.total") not in calls
    assert (f"{Q}Shelf.fromOwnTypeVariable", f"{Q}Cart.total") not in calls


@needs_grammar
def test_a_lower_bound_or_a_raw_type_types_nothing(calls: dict) -> None:
    assert not [pair for pair in calls if pair[0] in (f"{Q}Shelf.fromLowerBound", f"{Q}Shelf.fromRaw")]


@pytest.mark.parametrize(
    ("receiver", "method", "arity", "value"),
    [
        ("List<Cart>", "get", 1, "Cart"),
        ("java.util.Map<String, List<Cart>>", "get", 1, "List<Cart>"),
        ("Map<String, Cart>", "entrySet", 0, "Set<Entry<String,Cart>>"),
        ("Map.Entry<String, Cart>", "getValue", 0, "Cart"),
        ("ArrayList<Cart>", "get", 1, "Cart"),  # a subtype, through JDK_SUPERS
        ("ArrayDeque<Cart>", "pop", 0, "Cart"),  # one JDK_SUPERS does not list
        ("Optional<? extends Cart>", "get", 0, "Cart"),
        ("List<? super Cart>", "get", 1, None),
        ("List", "get", 1, None),
        ("Map<String, Cart>", "remove", 2, None),  # remove(key, value) is a boolean
        ("@Nullable Optional<Cart>", "orElse", 1, "Cart"),
    ],
)
def test_generic_return(receiver: str, method: str, arity: int, value: str | None) -> None:
    assert generic_return(receiver, method, arity) == value


def test_type_arguments_split_at_the_top_level_only() -> None:
    assert type_arguments("Map<String, Map<Integer, List<Cart>>>") == ("Map", ["String", "Map<Integer, List<Cart>>"])
    assert type_arguments("List<Cart>[]") == ("List", [])
