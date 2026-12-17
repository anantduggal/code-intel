"""A lambda's parameters typed from the call it is passed to. `carts.forEach(c -> c.total())` on a `List<Cart>` gives `c`
a Cart, so `c.total()` reaches `Cart.total`; `Map.forEach` gives the key and the value, and a stream's methods its
element. Where that is not known (`? super`, a lambda that is not a call's argument, one name in two lambdas of one
method), the parameter stays untyped and its calls link nothing, as before."""

from __future__ import annotations

import subprocess
import textwrap

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph_diff import load_graph
from code_intel.tests.test_java_plugin import _calls, needs_grammar
from pipeline.languages.java_jdk import lambda_param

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
    f"{SHOP}/Base.java": """
        package com.example.shop;

        public class Base {
            public int base() {
                return 2;
            }
        }
        """,
    f"{SHOP}/Line.java": """
        package com.example.shop;

        public class Line<T> extends Base {
            public int price() {
                return 3;
            }
        }
        """,
    f"{SHOP}/Till.java": """
        package com.example.shop;

        import java.util.List;
        import java.util.Map;
        import java.util.function.Consumer;

        public class Till {
            private List<Cart> carts;
            private List<Receipt> receipts;
            private Map<String, Cart> byOwner;
            private List<Line<?>> lines;
            private List<? super Cart> sink;

            void each() {
                carts.forEach(c -> c.total());
            }

            void entries() {
                byOwner.forEach((owner, cart) -> cart.total());
            }

            int stream() {
                return carts.stream().filter(c -> c.total() > 0).findFirst().get().total();
            }

            void wildcardElement() {
                lines.forEach(l -> l.price());
            }

            void inherited() {
                lines.forEach(l -> l.base());
            }

            void sameName() {
                carts.forEach(x -> x.total());
                receipts.forEach(x -> x.total());
            }

            void lowerBound() {
                sink.forEach(s -> s.toString());
            }

            void notAnArgument() {
                Consumer<Cart> k = c -> c.total();
            }
        }
        """,
}
Q = "com.example.shop:"


@pytest.fixture(scope="module")
def calls(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = tmp_path_factory.mktemp("java_lambda_params")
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
    ("caller", "callee"),
    [
        ("each", "Cart.total"),
        ("entries", "Cart.total"),
        ("stream", "Cart.total"),
        ("wildcardElement", "Line.price"),
        ("inherited", "Base.base"),
    ],
)
def test_a_lambda_parameter_takes_the_type_the_call_gives_it(calls: dict, caller: str, callee: str) -> None:
    assert (f"{Q}Till.{caller}", f"{Q}{callee}") in calls


@needs_grammar
@pytest.mark.parametrize("caller", ["sameName", "notAnArgument"])
def test_an_untyped_lambda_parameter_links_nothing(calls: dict, caller: str) -> None:
    assert not any(src == f"{Q}Till.{caller}" for src, _dst in calls)


@pytest.mark.parametrize(
    ("receiver", "method", "arg", "param", "expected"),
    [
        ("List<Cart>", "forEach", 0, 0, "Cart"),
        ("ArrayList<Cart>", "forEach", 0, 0, "Cart"),
        ("Map<String, Cart>", "forEach", 0, 1, "Cart"),
        ("Map<String, Cart>", "computeIfAbsent", 1, 0, "String"),
        ("Stream<Cart>", "sorted", 0, 1, "Cart"),
        ("List<? extends Cart>", "forEach", 0, 0, "Cart"),
        ("List<? super Cart>", "forEach", 0, 0, None),
        ("List<Cart>", "size", 0, 0, None),
    ],
)
def test_lambda_param(receiver: str, method: str, arg: int, param: int, expected: str | None) -> None:
    assert lambda_param(receiver, method, arg, param) == expected
