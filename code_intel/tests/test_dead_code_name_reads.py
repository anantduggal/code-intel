"""A symbol with no callers is kept ALIVE when its name is read in live code outside its own definition: as a
value, an attribute, a getattr string or an ``__all__`` entry. A read inside a dead function body does not count. The read is recorded as
``dead_gap`` (a call-graph gap to report), not shown as "possibly dead": on click 8.1.8 nearly all of the 51 symbols
that tier listed were alive (ADR 0007: that tier needs precision >= 0.60)."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, dead_status
from pipeline.references import read_names_in_source

ORDERS = (
    "def apply_discount(order):\n"
    "    return order\n"
    "\n\n"
    "def unused_helper():\n"
    "    return unused_helper()\n"
    "\n\n"
    "def only_called_by_suspect():\n"
    "    return 1\n"
    "\n\n"
    "def dispatched():\n"
    "    return only_called_by_suspect()\n"
    "\n\n"
    "class Receipt:\n"
    "    def render(self):\n"
    "        return ''\n"
)


def _meta(graph, node_id: str) -> dict:
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node.metadata or {}


def _status(graph, node_id: str) -> tuple[str | None, str | None]:
    meta = graph.get_node(node_id).metadata or {}
    return meta.get("dead_status"), meta.get("dead_reason")


def test_value_read_keeps_the_symbol_alive_with_the_read_as_a_gap(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS,
            "shop/registry.py": "from shop import orders\n\nHANDLERS = {'discount': orders.apply_discount}\n",
        },
    )
    status, _ = _status(graph, "shop/orders.py:apply_discount:Function")
    meta = _meta(graph, "shop/orders.py:apply_discount:Function")
    assert status == "alive"
    assert "shop/registry.py:3" in meta["dead_gap"] and "shop/registry.py:3" in meta["alive_reason"]


def test_a_name_read_only_inside_its_own_definition_stays_dead(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/orders.py": ORDERS})
    assert _status(graph, "shop/orders.py:unused_helper:Function")[0] == "dead"


def test_getattr_string_and_all_entries_are_reads(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS + "\n\n__all__ = ['Receipt']\n",
            # module-level, so the read is live code (a getattr inside an uncalled function would itself be dead)
            "shop/view.py": "from shop.orders import Receipt\n\nRENDER = getattr(Receipt(), 'render')\n",
        },
    )
    assert _status(graph, "shop/orders.py:Receipt.render:Method")[0] == "alive"
    assert _status(graph, "shop/orders.py:Receipt:Class")[0] != "dead"


def test_callees_of_a_possibly_alive_symbol_are_not_confirmed_dead(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/orders.py": ORDERS,
            "shop/registry.py": "from shop.orders import dispatched\n\nHANDLERS = [dispatched]\n",
        },
    )
    assert _status(graph, "shop/orders.py:dispatched:Function")[0] in ("suspected", "alive")
    assert _status(graph, "shop/orders.py:only_called_by_suspect:Function")[0] != "dead"


def test_a_read_from_dead_code_keeps_nothing_alive(tmp_path: Path) -> None:
    # an unused module: its helper is only read by a sibling that nobody uses (planted unused_module shape, which
    # the read-anywhere rule missed 6/6 on every fixture)
    legacy = (
        "def _format_line(item):\n"
        "    return str(item)\n"
        "\n\n"
        "def render_legacy(items):\n"
        "    fmt = _format_line\n"
        "    return [fmt(i) for i in items]\n"
    )
    graph = build_python_graph(tmp_path, {"shop/legacy.py": legacy})
    assert _status(graph, "shop/legacy.py:render_legacy:Function")[0] == "dead"
    assert _status(graph, "shop/legacy.py:_format_line:Function")[0] == "dead"
    # the evidence says why the read did not count, instead of claiming there was none
    evidence = _meta(graph, "shop/legacy.py:_format_line:Function")["dead_evidence"]
    assert "read only inside dead code (render_legacy at shop/legacy.py:6)" in evidence

    # once the reader is alive (here: its own name is read from live module-level code) the read counts again
    graph = build_python_graph(
        tmp_path / "live",
        {"shop/legacy.py": legacy, "shop/registry.py": "from shop import legacy\n\nRENDERERS = [legacy.render_legacy]\n"},
    )
    assert _status(graph, "shop/legacy.py:render_legacy:Function")[0] == "alive"
    assert _status(graph, "shop/legacy.py:_format_line:Function")[0] != "dead"


def test_a_read_from_a_method_of_a_dead_class_keeps_nothing_alive(tmp_path: Path) -> None:
    # a maintainer-removed chain (click 8.x OptionGroup): the override is called by its base on `self`, so it looks
    # alive, but nothing creates the subclass
    widgets = (
        "def _share_labels(owner):\n"
        "    return owner\n"
        "\n\n"
        "class Panel:\n"
        "    def __init__(self):\n"
        "        self._setup()\n"
        "\n"
        "    def _setup(self):\n"
        "        return None\n"
        "\n\n"
        "class LegacyPanel(Panel):\n"
        "    def __init__(self, owner):\n"
        "        self.owner = owner\n"
        "        super().__init__()\n"
        "\n"
        "    def _setup(self):\n"
        "        return _share_labels(self.owner)\n"
        "\n\n"
        "PANEL = Panel()\n"
    )
    graph = build_python_graph(tmp_path, {"shop/widgets.py": widgets})
    assert _status(graph, "shop/widgets.py:LegacyPanel:Class")[0] == "dead"
    assert _status(graph, "shop/widgets.py:_share_labels:Function")[0] == "dead"
    evidence = _meta(graph, "shop/widgets.py:LegacyPanel._setup:Method")["dead_evidence"]
    assert "its class LegacyPanel is dead" in evidence


def test_a_read_list_at_the_cap_is_never_discounted(tmp_path: Path) -> None:
    # the parser keeps 8 lines per (file, name); the 9th read here is in live code and must still keep the helper
    dead_reader = "def _old_report(rows):\n" + "".join(f"    _fmt(rows[{i}])\n" for i in range(8)) + "    return rows\n"
    source = "def _fmt(row):\n    return str(row)\n\n\n" + dead_reader + "\n\nVALUE = _fmt\n"
    graph = build_python_graph(tmp_path, {"shop/report.py": source})
    assert _status(graph, "shop/report.py:_old_report:Function")[0] == "dead"
    assert _status(graph, "shop/report.py:_fmt:Function")[0] == "alive"


def test_definitions_stores_params_and_keywords_are_not_reads() -> None:
    src = (
        "from shop.tax import rate as tax_rate, region\n"
        "import shop.legacy\n"
        "\n\n"
        "def total(order, discount=DEFAULT):\n"
        "    order.paid = True\n"
        "    subtotal = compute(order, scale=2)\n"
        "    for line_item in order.lines:\n"
        "        pass\n"
        "    return subtotal\n"
    )
    names = {name for name, _line in read_names_in_source(src.encode())}
    assert {"DEFAULT", "compute", "order", "lines", "subtotal", "rate"} <= names
    assert not {"total", "discount", "paid", "scale", "line_item", "tax_rate", "region", "legacy"} & names


def test_a_read_inside_an_f_string_counts() -> None:
    src = b'LIMIT = 5\n\ndef show(order):\n    return f"{order.total:>{WIDTH}} of {_MAX_ITEMS} {fmt(order)!r}"\n'
    names = {name for name, _line in read_names_in_source(src)}
    assert {"WIDTH", "_MAX_ITEMS", "fmt", "order", "total"} <= names
    assert "LIMIT" not in names


def test_a_private_constant_is_a_dead_code_candidate(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/limits.py": (
                "_MAX_ITEMS = 50\n"
                "_UNUSED_LIMIT = 9\n"
                "\n\n"
                "def banner(count):\n"
                "    return f\"{count} of {_MAX_ITEMS}\"\n"
            ),
            "shop/app.py": "from shop.limits import banner\n\n\nif __name__ == '__main__':\n    banner(1)\n",
        },
    )
    assert dead_status(graph, "shop/limits.py:_UNUSED_LIMIT:Constant") == "dead"
    assert dead_status(graph, "shop/limits.py:_MAX_ITEMS:Constant") != "dead"
