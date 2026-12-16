"""Precise mode (code_intel/scip): a SCIP index's call edges laid over the tree-sitter graph, site by site.

The indexes here are written by hand, at the exact positions a SCIP indexer would report, so no indexer is needed.
"""

from __future__ import annotations

import logging
import textwrap
from pathlib import Path

from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.models import Edge, Node
from code_intel.scip.decode import DEFINITION, Document, Occurrence, ScipIndex
from code_intel.scip.overlay import apply_scip_overlay
from pipeline.build import POST_CALLS
from pipeline.invariants import CALL_RESOLUTION_TIERS

SOURCES = {
    "shop/__init__.py": "",
    "shop/cart.py": textwrap.dedent("""\
        class Cart:
            def total(self):
                return 0

            @property
            def size(self):
                return count()

            @size.setter
            def size(self, n):
                pass


        class Invoice:
            def total(self):
                return 1


        def count():
            return 0


        class Basket:
            @overload
            def add(self, item: int) -> None: ...

            def add(self, item):
                return count()
    """),
    "shop/checkout.py": textwrap.dedent("""\
        from shop.cart import Cart


        def audit(f):
            return f


        @audit
        def checkout(cart):
            return cart.total()


        def receipt():
            cart = Cart()
            return cart.total()
    """),
    "shop/pricing.py": "def price():\n    return 2\n",
    "shop/tools.py": "def price():\n    return 3\n",
    "shop/refunds.py": textwrap.dedent("""\
        from shop.tools import price


        def price():
            return 4


        def quote():
            return price()
    """),
}
P = "scip-python python shop 0 "
SYM = {
    "Cart": P + "shop.cart/Cart#",
    "Cart.total": P + "shop.cart/Cart#total().",
    "Cart.size": P + "shop.cart/Cart#size().",
    "Invoice": P + "shop.cart/Invoice#",
    "Invoice.total": P + "shop.cart/Invoice#total().",
    "count": P + "shop.cart/count().",
    "Basket": P + "shop.cart/Basket#",
    "Basket.add": P + "shop.cart/Basket#add().",
    "audit": P + "shop.checkout/audit().",
    "checkout": P + "shop.checkout/checkout().",
    "receipt": P + "shop.checkout/receipt().",
    "tools.price": P + "shop.tools/price().",
    "quote": P + "shop.refunds/quote().",
}
CO, RF = "shop/checkout.py", "shop/refunds.py"
FILE, AUDIT, CHECKOUT, RECEIPT = f"{CO}:checkout.py:File", f"{CO}:audit:Function", f"{CO}:checkout:Function", f"{CO}:receipt:Function"
CART, CART_TOTAL, INVOICE_TOTAL = "shop/cart.py:Cart:Class", "shop/cart.py:Cart.total:Method", "shop/cart.py:Invoice.total:Method"
CART_SIZE, COUNT = "shop/cart.py:Cart.size:Method", "shop/cart.py:count:Function"
BASKET, BASKET_ADD = "shop/cart.py:Basket:Class", "shop/cart.py:Basket.add:Method"
QUOTE, LOCAL_PRICE, TOOLS_PRICE = f"{RF}:quote:Function", f"{RF}:price:Function", "shop/tools.py:price:Function"


def _occ(path: str, line: int, word: str, symbol: str, *, role: int = 0, end: int | None = None, start: int | None = None) -> Occurrence:
    """One occurrence of ``word`` on ``line`` (0-based). A definition with ``end`` gets an enclosing range from
    ``start`` (its first decorator, as scip-python reports it; default its own line) to ``end``."""
    lines = SOURCES[path].splitlines()
    text = lines[line]
    col = text.index(word)
    enclosing = (line if start is None else start, 0, end, len(lines[end])) if end is not None else None
    return Occurrence(line, col, line, col + len(word), symbol, role, enclosing)


def _index(prefix: str = "", *, ranges: bool = True) -> ScipIndex:
    """What scip-python reports for SOURCES, plus `cart` typed as Cart in checkout. ``ranges=False``: an indexer that
    records no enclosing ranges."""

    def d(path: str, line: int, word: str, symbol: str, end: int, start: int | None = None) -> Occurrence:
        return _occ(path, line, word, symbol, role=DEFINITION, end=end if ranges else None, start=start)

    cart = Document(
        prefix + "shop/cart.py",
        "python",
        [
            d("shop/cart.py", 0, "Cart", SYM["Cart"], 10),
            d("shop/cart.py", 1, "total", SYM["Cart.total"], 2),
            d("shop/cart.py", 5, "size", SYM["Cart.size"], 6, start=4),  # the getter
            _occ("shop/cart.py", 6, "count", SYM["count"]),  # count() in the getter: the graph's Cart.size spans the setter
            _occ("shop/cart.py", 8, "size", SYM["Cart.size"]),  # @size.setter: the callable is size.setter, not size
            d("shop/cart.py", 9, "size", SYM["Cart.size"], 10, start=8),  # the setter
            d("shop/cart.py", 13, "Invoice", SYM["Invoice"], 15),
            d("shop/cart.py", 14, "total", SYM["Invoice.total"], 15),
            d("shop/cart.py", 18, "count", SYM["count"], 19),
            d("shop/cart.py", 22, "Basket", SYM["Basket"], 27),
            d("shop/cart.py", 24, "add", SYM["Basket.add"], 24, start=23),  # only the @overload stub is a definition
            _occ("shop/cart.py", 26, "add", SYM["Basket.add"]),  # the real `def add(`, recorded as a reference
            _occ("shop/cart.py", 27, "count", SYM["count"]),  # belongs to the real add, which only the graph spans
        ],
    )
    checkout = Document(
        prefix + CO,
        "python",
        [
            _occ(CO, 0, "Cart", SYM["Cart"]),
            d(CO, 3, "audit", SYM["audit"], 4),
            _occ(CO, 7, "audit", SYM["audit"]),  # @audit
            d(CO, 8, "checkout", SYM["checkout"], 9, start=7),
            _occ(CO, 9, "total", SYM["Cart.total"]),  # cart.total(): the plug-in cannot type an unannotated parameter
            d(CO, 12, "receipt", SYM["receipt"], 14),
            _occ(CO, 13, "Cart", SYM["Cart"]),
            _occ(CO, 14, "total", SYM["Cart.total"]),
        ],
    )
    tools = Document(prefix + "shop/tools.py", "python", [d("shop/tools.py", 0, "price", SYM["tools.price"], 1)])
    # scip-python follows the import's binding of `price`, not the `def` that shadows it, and records that `def` line
    # as a reference to the import
    refunds = Document(
        prefix + RF,
        "python",
        [
            _occ(RF, 0, "price", SYM["tools.price"]),
            _occ(RF, 3, "price", SYM["tools.price"]),
            d(RF, 7, "quote", SYM["quote"], 8),
            _occ(RF, 8, "price", SYM["tools.price"]),
        ],
    )
    return ScipIndex("scip-test", "1", "", [cart, checkout, tools, refunds])  # no document for shop/pricing.py


def _shop(git_repo):
    from pipeline.call_tracer import trace_calls
    from pipeline.file_walker import DEFAULT_EXTENSIONS, walk_repo
    from pipeline.import_resolver import resolve_imports
    from pipeline.parser import parse_repo

    repo = git_repo("shop")
    for rel, text in SOURCES.items():
        repo.write(rel, text)
    repo.commit("shop")
    logging.disable(logging.WARNING)
    try:
        g = walk_repo(repo.path, extensions=frozenset(DEFAULT_EXTENSIONS))
        g, symtab = parse_repo(g, repo.path)
        g = resolve_imports(g, symtab, repo.path)
        g = trace_calls(g, symtab, repo.path)
    finally:
        logging.disable(logging.NOTSET)
    return repo, g


def _calls(g) -> dict[tuple[str, str], Edge]:
    return {(e.source_id, e.target_id): e for e in g.get_edges(edge_type=EdgeType.CALLS)}


def test_the_index_wins_where_it_resolves_a_site(git_repo) -> None:
    repo, g = _shop(git_repo)
    assert (CHECKOUT, CART_TOTAL) not in _calls(g)  # the plug-in alone cannot type `cart`
    # a wrong plug-in edge at that site: `total` linked to Invoice.total
    g.add_edge(Edge(CHECKOUT, INVOICE_TOTAL, EdgeType.CALLS, 0.8, {"call_line": 10, "resolution_tier": "receiver_method"}))
    before = _calls(g)

    stats = apply_scip_overlay(g, _index(), repo.path)
    after = _calls(g)

    added = after[(CHECKOUT, CART_TOTAL)]  # what the plug-in missed
    assert added.metadata["resolution_tier"] == "scip" and added.confidence == 1.0 and added.metadata["call_line"] == 10
    assert (CHECKOUT, INVOICE_TOTAL) not in after  # what it got wrong at that site
    confirmed = after[(RECEIPT, CART_TOTAL)]  # what it got right (cart = Cart(); cart.total()): now proven, old tier kept
    assert (RECEIPT, CART_TOTAL) in before and confirmed is before[(RECEIPT, CART_TOTAL)]
    assert confirmed.metadata["resolution_tier"] == "scip"
    assert confirmed.metadata["tree_sitter_tier"] == "receiver_method" and confirmed.confidence == 1.0
    assert after[(RECEIPT, CART)].metadata["resolution_tier"] == "scip"  # Cart() -> the class, the graph's convention
    assert after[(FILE, AUDIT)].metadata["resolution_tier"] == "scip"  # a decorator runs in the enclosing scope
    assert (CHECKOUT, AUDIT) not in after
    assert not any(t == CART_SIZE for _s, t in after)  # `@size.setter` is not a call to size
    # count() in the getter belongs to the graph's one Cart.size node, though that node spans the setter
    assert after[(CART_SIZE, COUNT)].metadata["resolution_tier"] == "scip" and (CART, COUNT) not in after
    # count() in the real add, after an @overload stub the index records as add's only definition
    assert after[(BASKET_ADD, COUNT)].metadata["resolution_tier"] == "scip" and (BASKET, COUNT) not in after
    assert (stats.added, stats.replaced, stats.kept) == (1, 1, 1) and stats.confirmed == 5 and stats.call_sites == 7
    assert all(e.metadata.get("resolution_tier") in CALL_RESOLUTION_TIERS for e in after.values())


def test_a_name_the_file_binds_keeps_the_plugin_edge(git_repo) -> None:
    """`from shop.tools import price` then `def price()`: Python calls the local def, scip-python the import."""
    repo, g = _shop(git_repo)
    assert _calls(g)[(QUOTE, LOCAL_PRICE)].metadata["resolution_tier"] == "same_file"
    stats = apply_scip_overlay(g, _index(), repo.path)
    after = _calls(g)
    assert after[(QUOTE, LOCAL_PRICE)].metadata["resolution_tier"] == "same_file" and (QUOTE, TOOLS_PRICE) not in after
    assert (LOCAL_PRICE, TOOLS_PRICE) not in after  # the `def price():` line is not a call
    assert stats.kept == 1


def test_in_java_the_index_settles_overloads(tmp_path: Path) -> None:
    """scip-java is javac: where the plug-in picked another overload, even through the file's own scope, the index's
    choice replaces it. The kept rule is for names that Python can bind twice. The graph is written by hand, so no
    Java grammar is needed."""
    src = "class Orders {\n    void add(int n) { }\n    void add(long n) { }\n    void run() {\n        add(1);\n    }\n}\n"
    (tmp_path / "Orders.java").write_text(src)
    path = "Orders.java"
    g = KnowledgeGraph()
    file, cls, add_int, add_long, run = (
        Node(f"{path}:{path}:File", path, NodeKind.FILE, path),
        Node(f"{path}:Orders:Class", "Orders", NodeKind.CLASS, path, 1, 7),
        Node(f"{path}:Orders.add(int):Method", "add", NodeKind.METHOD, path, 2, 2),
        Node(f"{path}:Orders.add(long):Method", "add", NodeKind.METHOD, path, 3, 3),
        Node(f"{path}:Orders.run():Method", "run", NodeKind.METHOD, path, 4, 6),
    )
    for n in (file, cls, add_int, add_long, run):
        g.add_node(n)
    g.add_edge(Edge(run.id, add_long.id, EdgeType.CALLS, 1.0, {"call_line": 5, "resolution_tier": "same_file"}))
    lines = src.splitlines()

    def occ(line: int, word: str, symbol: str, end: int | None = None) -> Occurrence:
        col = lines[line].index(word)
        enclosing = (line, 0, end, len(lines[end])) if end is not None else None
        return Occurrence(
            line, col, line, col + len(word), "semanticdb maven . . " + symbol, DEFINITION if end is not None else 0, enclosing
        )

    doc = Document(
        path,
        "java",
        [
            occ(0, "Orders", "Orders#", 6),
            occ(1, "add", "Orders#add().", 1),
            occ(2, "add", "Orders#add(+1).", 2),
            occ(3, "run", "Orders#run().", 5),
            occ(4, "add", "Orders#add()."),
        ],
    )
    stats = apply_scip_overlay(g, ScipIndex("scip-java", "0", "", [doc]), tmp_path)
    after = _calls(g)
    assert after[(run.id, add_int.id)].metadata["resolution_tier"] == "scip" and (run.id, add_long.id) not in after
    assert (stats.replaced, stats.kept) == (1, 0)


def test_without_enclosing_ranges_callers_come_from_the_graph(git_repo) -> None:
    repo, g = _shop(git_repo)
    stats = apply_scip_overlay(g, _index(ranges=False), repo.path)
    after = _calls(g)
    assert after[(CHECKOUT, CART_TOTAL)].metadata["resolution_tier"] == "scip"
    assert after[(FILE, AUDIT)].metadata["resolution_tier"] == "scip"
    assert stats.added >= 1 and stats.replaced == 0


def test_edges_the_index_does_not_cover_stay(git_repo) -> None:
    repo, g = _shop(git_repo)
    stats = apply_scip_overlay(g, _index(), repo.path)
    assert stats.uncovered == ["shop/__init__.py", "shop/pricing.py"]
    assert stats.files_expected == 6 and round(stats.coverage, 2) == 0.67
    assert "covers 4/6 files (67%)" in stats.summary() and "shop/pricing.py" in stats.summary()


def test_an_index_built_elsewhere_changes_nothing_and_says_so(git_repo) -> None:
    repo, g = _shop(git_repo)
    before = {(k, e.metadata.get("resolution_tier")) for k, e in _calls(g).items()}
    stats = apply_scip_overlay(g, _index(prefix="src/"), repo.path)  # indexed one folder up
    assert stats.documents == 4 and stats.documents_in_graph == 0
    assert {(k, e.metadata.get("resolution_tier")) for k, e in _calls(g).items()} == before
    assert "was the index built at the repository root?" in stats.summary()


def test_a_file_changed_since_indexing_keeps_its_plugin_edges(git_repo) -> None:
    """An index of an older commit: its positions would attach calls to the wrong callers, so that document is skipped."""
    repo, g = _shop(git_repo)
    (repo.path / CO).write_text("import logging\n\n" + SOURCES[CO])  # every line moved down by two
    before = {(k, e.metadata.get("resolution_tier")) for k, e in _calls(g).items() if k[0].startswith(CO)}
    stats = apply_scip_overlay(g, _index(), repo.path)
    assert stats.stale == [CO] and stats.covered == 3
    assert {(k, e.metadata.get("resolution_tier")) for k, e in _calls(g).items() if k[0].startswith(CO)} == before
    assert "Skipped 1 changed since indexing (re-index to use them), e.g. shop/checkout.py" in stats.summary()


# -- the command: `code-intel build --scip INDEX` ------------------------------------------------------------------


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _len(num: int, payload: bytes) -> bytes:
    return _varint(num << 3 | 2) + _varint(len(payload)) + payload


def _encode(index: ScipIndex) -> bytes:
    """A SCIP protobuf: Index{metadata{tool_info{name, version}}, documents{relative_path, occurrences{range, symbol,
    roles, enclosing_range}, language}}."""
    out = _len(1, _len(2, _len(1, index.tool.encode()) + _len(2, index.version.encode())))
    for d in index.documents:
        doc = _len(1, d.path.encode()) + _len(4, d.language.encode())
        for o in d.occurrences:
            occ = _len(1, b"".join(_varint(v) for v in (o.line, o.col, o.end_col))) + _len(2, o.symbol.encode())
            if o.roles:
                occ += _varint(3 << 3) + _varint(o.roles)
            if o.enclosing:
                occ += _len(7, b"".join(_varint(v) for v in o.enclosing))
            doc += _len(2, occ)
        out += _len(2, doc)
    return out


def test_build_with_scip(git_repo, tmp_path: Path) -> None:
    repo = git_repo("shop")
    for rel, text in SOURCES.items():
        repo.write(rel, text)
    repo.commit("shop")
    index = tmp_path / "index.scip"
    index.write_bytes(_encode(_index()))
    db = tmp_path / "out" / "graph.db"

    res = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--scip", str(index)])

    assert res.exit_code == 0, res.output
    assert "Precise mode (scip-test 1, index.scip): 7 call sites, 5 edges confirmed, 1 added, 0 replaced, 1 kept" in res.output
    graph = load_graph(db.parent)
    tiers = {(e.source_id, e.target_id): (e.metadata or {}).get("resolution_tier") for e in graph.iter_edges() if e.type == EdgeType.CALLS}
    assert tiers[(CHECKOUT, CART_TOTAL)] == "scip"
    assert POST_CALLS.get() == ()  # set for that build only


def test_build_with_scip_needs_a_full_build(git_repo, tmp_path: Path) -> None:
    index = tmp_path / "index.scip"
    index.write_bytes(_encode(_index()))
    repo = git_repo("shop")
    repo.write("shop/cart.py", SOURCES["shop/cart.py"])
    repo.commit("shop")
    res = CliRunner().invoke(
        cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "graph.db"), "--scip", str(index), "--incremental"]
    )
    assert res.exit_code == 2 and "--scip needs a full build" in res.output


def test_an_incremental_build_keeps_the_precise_edges_of_unchanged_files(git_repo, tmp_path: Path) -> None:
    """The index is a snapshot: a file changed since is re-traced by its plug-in alone, the others keep their edges."""
    repo = git_repo("shop")
    for rel, text in SOURCES.items():
        repo.write(rel, text)
    repo.commit("shop")
    index = tmp_path / "index.scip"
    index.write_bytes(_encode(_index()))
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--scip", str(index)]).exit_code == 0

    def tiers() -> dict[tuple[str, str], str | None]:
        return {
            (e.source_id, e.target_id): e.metadata.get("resolution_tier")
            for e in load_graph(db.parent).iter_edges()
            if e.type == EdgeType.CALLS
        }

    precise = tiers()
    repo.write("shop/pricing.py", "def price():\n    return 3\n")
    repo.commit("pricing")
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--incremental"]).exit_code == 0
    assert tiers() == precise and precise[(CHECKOUT, CART_TOTAL)] == "scip"

    repo.write(CO, SOURCES[CO] + "\n\ndef refund():\n    return receipt()\n")
    repo.commit("refund")
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--incremental"]).exit_code == 0
    after = tiers()
    assert (CHECKOUT, CART_TOTAL) not in after  # only the index knew `cart`'s type
    assert after[(RECEIPT, CART_TOTAL)] == "receiver_method"


def test_registering_twice_adds_the_option_once() -> None:
    from code_intel.scip.cli import register

    register(cli)
    assert [p.name for p in cli.commands["build"].params].count("scip_indexes") == 1
