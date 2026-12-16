"""A tiny shop-domain repo with a real on-disk layout and a matching index, for search and MCP tests.

``build_shop_repo(tmp_path)`` writes the source files, derives Function/Method/Class/Constant/File nodes and CALLS
edges from them with ``ast`` (so line spans always match the files), and writes ``.code-intel/`` with
``graph.pickle`` and the search artifacts exactly as ``code-intel build`` lays them out.
"""

from __future__ import annotations

import ast
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable
from search.build import write_search_indexes
from search.text_repr import generate_text_representations

SHOP_FILES: dict[str, str] = {
    "shop/orders.py": '''"""Order placement and lookup."""


class OrderService:
    """Places and cancels customer orders."""

    def place(self, cart, customer_id):
        """Turn a cart into an order."""
        if not cart.items:
            raise ValueError("cannot place an order for an empty cart")
        return {"customer": customer_id, "items": list(cart.items)}

    def cancel(self, order_id):
        """Cancel an order that has not shipped."""
        return {"cancelled": order_id}


def find_order(order_id, store):
    """Look up an order by id."""
    order = store.get(order_id)
    if order is None:
        raise KeyError("order not found in the order store")
    return order
''',
    "shop/cart.py": '''"""Shopping cart."""


class Cart:
    """Items a customer intends to buy."""

    def __init__(self):
        self.items = []

    def add_item(self, product_id, qty=1):
        """Add a product to the cart."""
        if qty <= 0:
            raise ValueError("quantity must be a positive number of units")
        self.items.append((product_id, qty))


def apply_discount(total, code):
    """Apply a discount code to an order total."""
    if code == "WELCOME10":
        return total * 0.9
    return total
''',
    "shop/checkout.py": '''"""Checkout flow."""

from shop.cart import apply_discount
from shop.orders import OrderService


def checkout(cart, customer_id, code=None):
    """Run the checkout flow: discount, then place the order."""
    service = OrderService()
    order = service.place(cart, customer_id)
    order["total"] = apply_discount(cart_total(cart), code)
    return order


def cart_total(cart):
    """Sum of item quantities in the cart."""
    return sum(qty for _, qty in cart.items)
''',
    "shop/flags.py": '''"""Feature switches."""

DARK_MODE_FLAG = "dark-mode"


def is_dark_mode(flags):
    """True when the dark-mode widget theme is enabled."""
    return bool(flags.get(DARK_MODE_FLAG, False))
''',
    "tests/test_checkout.py": '''from shop.cart import Cart
from shop.checkout import checkout


def test_checkout_places_order():
    cart = Cart()
    cart.add_item("p-1")
    assert checkout(cart, "c-1")["customer"] == "c-1"
''',
}


def _module(path: str) -> str:
    return path[:-3].replace("/", ".")


def _nodes_for_file(path: str, source: str) -> list[Node]:
    is_test = path.startswith("tests/")
    nodes = [Node(id=f"{path}:{path}:File", name=Path(path).name, kind=NodeKind.FILE, file_path=path)]
    if not path.endswith(".py"):
        return nodes  # docs and data files are File nodes only
    tree = ast.parse(source)
    for top in tree.body:
        if isinstance(top, ast.FunctionDef):
            nodes.append(_def_node(path, top, top.name, NodeKind.FUNCTION, is_test))
        elif isinstance(top, ast.ClassDef):
            nodes.append(_def_node(path, top, top.name, NodeKind.CLASS, is_test))
            for item in top.body:
                if isinstance(item, ast.FunctionDef):
                    nodes.append(_def_node(path, item, f"{top.name}.{item.name}", NodeKind.METHOD, is_test))
        elif isinstance(top, ast.Assign) and isinstance(top.targets[0], ast.Name) and top.targets[0].id.isupper():
            name = top.targets[0].id
            nodes.append(
                Node(
                    id=f"{path}:{name}:Constant", name=name, kind=NodeKind.CONSTANT, file_path=path,
                    start_line=top.lineno, end_line=top.end_lineno, qualified_name=f"{_module(path)}:{name}", is_test=is_test,
                )
            )
    return nodes


def _def_node(path: str, fn: ast.FunctionDef | ast.ClassDef, key: str, kind: NodeKind, is_test: bool) -> Node:
    params = None
    if isinstance(fn, ast.FunctionDef):
        params = "(" + ", ".join(a.arg for a in fn.args.args) + ")"
    return Node(
        id=f"{path}:{key}:{kind.value}",
        name=key.rsplit(".", 1)[-1],
        kind=kind,
        file_path=path,
        start_line=fn.lineno,
        end_line=fn.end_lineno,
        docstring=ast.get_docstring(fn),
        qualified_name=f"{_module(path)}:{key}",
        parameters=params,
        is_test=is_test,
    )


def _call_edges(path: str, source: str, by_tail: dict[str, list[str]]) -> list[Edge]:
    edges: list[Edge] = []
    if not path.endswith(".py"):
        return edges
    tree = ast.parse(source)
    for top in tree.body:
        scopes: list[tuple[str, ast.AST]] = []
        if isinstance(top, ast.FunctionDef):
            scopes.append((f"{path}:{top.name}:Function", top))
        elif isinstance(top, ast.ClassDef):
            scopes.extend((f"{path}:{top.name}.{m.name}:Method", m) for m in top.body if isinstance(m, ast.FunctionDef))
        for caller_id, fn in scopes:
            for call in (c for c in ast.walk(fn) if isinstance(c, ast.Call)):
                f = call.func
                name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
                targets = by_tail.get(name or "", [])
                if len(targets) == 1:
                    edges.append(Edge(source_id=caller_id, target_id=targets[0], type=EdgeType.CALLS, confidence=0.9))
    return edges


def build_shop_repo(root: Path, extra_files: dict[str, str] | None = None) -> tuple[Path, Path, KnowledgeGraph]:
    """Write the shop repo under ``root`` and index it. Returns (repo_root, index_dir, graph)."""
    files = dict(SHOP_FILES, **(extra_files or {}))
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    graph = KnowledgeGraph()
    for rel, text in files.items():
        for node in _nodes_for_file(rel, text):
            graph.add_node(node)
    by_tail: dict[str, list[str]] = {}
    for n in graph.iter_nodes():
        if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS):
            by_tail.setdefault(n.name, []).append(n.id)
    for rel, text in files.items():
        for edge in _call_edges(rel, text, by_tail):
            graph.add_edge(edge)

    index_dir = root / ".code-intel"
    index_dir.mkdir(exist_ok=True)
    KnowledgeGraph.serialize(graph, SymbolTable(), index_dir / "graph.pickle")
    write_search_indexes(graph, index_dir, generate_text_representations(graph), source_roots={"": root})
    return root, index_dir, graph
