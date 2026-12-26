"""The human CLI (impact, callers, where, dead, diff-impact), the name resolver and the hunk-level diff report."""

from __future__ import annotations

import io
import json

import pytest
from click.testing import CliRunner
from rich.console import Console

from code_intel.advanced.why import _read_lines, _Repo
from code_intel.cli import cli
from code_intel.cli_graph import render
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.pr.diff import parse_unified_diff, read_diff
from code_intel.tests.review_fixture import build_head_db, git, load_graph_db, make_shop_pr_repo


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    root = make_shop_pr_repo(tmp_path_factory.mktemp("shop") / "repo")
    db = build_head_db(root, tmp_path_factory.mktemp("shopdb"))
    return root, db


@pytest.fixture(scope="module")
def adapter(shop):
    from code_intel.db import GraphStore

    a = GraphStore(shop[1])
    a.init_db(read_only=True)
    return a


def run(shop, *args: str):
    root, db = shop
    return CliRunner().invoke(cli, [*args, "--db", str(db), "--repo", str(root)], catch_exceptions=False)


def run_json(shop, *args: str):
    res = run(shop, *args, "--json")
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


# -- diff parsing ------------------------------------------------------------------------------------------


DIFF = """diff --git a/shop/cart.py b/shop/cart.py
index 1..2 100644
--- a/shop/cart.py
+++ b/shop/cart.py
@@ -6 +6 @@ def price_of(product):
-    return product["price"]
+    return round(product["price"], 2)
@@ -14,0 +15,4 @@ def format_price(value):
+
+
+def legacy_discount(product):
+    return 0
@@ -20,2 +23,0 @@
--- removed sql comment looks like a header
-x = 1
diff --git a/shop/new.py b/shop/new.py
new file mode 100644
--- /dev/null
+++ b/shop/new.py
@@ -0,0 +1,2 @@
+def fresh():
+    return 1
diff --git a/shop/old.py b/shop/old.py
deleted file mode 100644
--- a/shop/old.py
+++ /dev/null
@@ -1 +0,0 @@
-def gone(): pass
"""


def test_parse_unified_diff_ranges_and_status():
    files = {f.path or f.old_path: f for f in parse_unified_diff(DIFF)}
    cart = files["shop/cart.py"]
    assert cart.status == "modified"
    assert cart.ranges == [(6, 6), (15, 18)]
    assert cart.deletions == [23]  # the line the pure deletion follows
    assert cart.old_ranges == [(6, 6), (20, 21)]
    assert cart.path == "shop/cart.py"  # a removed "-- ..." line inside a hunk is not a file header
    assert files["shop/new.py"].status == "added" and files["shop/new.py"].ranges == [(1, 2)]
    assert files["shop/old.py"].status == "deleted" and files["shop/old.py"].path == ""


def test_only_git_line_feeds_can_start_a_hunk():
    text = (
        "diff --git a/lines.txt b/lines.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/lines.txt\n"
        "@@ -0,0 +1 @@\n"
        "+ordinary text\rcontinued\u2028@@ -700 +800 @@\n"
    )
    (file,) = parse_unified_diff(text)
    assert (file.path, file.ranges, file.old_ranges) == ("lines.txt", [(1, 1)], [])


def test_diff_reports_read_text_hunks_with_non_utf8_bytes(tmp_path):
    root = make_shop_pr_repo(tmp_path / "repo")
    db = build_head_db(root, tmp_path)
    (root / "latin.txt").write_bytes(b"caf\xe9\n")
    (root / "paper.pdf").write_bytes(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n")
    (root / "lines.txt").write_bytes("ordinary text\rcontinued\u2028@@ -700 +800 @@\n".encode())
    git(root, "add", "--", "latin.txt", "paper.pdf", "lines.txt")
    git(root, "commit", "-qm", "add example documents")

    files = {f.path: f for f in read_diff(str(root), "HEAD~2..HEAD")}
    assert {name: files[name].ranges for name in ("latin.txt", "paper.pdf", "lines.txt")} == {
        "latin.txt": [(1, 1)],
        "paper.pdf": [(1, 6)],
        "lines.txt": [(1, 1)],
    }
    assert all(not files[name].old_ranges for name in ("latin.txt", "paper.pdf", "lines.txt"))
    assert _read_lines(_Repo(root), None, "lines.txt") == ["ordinary text␍continued\u2028@@ -700 +800 @@"]
    for command in (
        ("diff-impact", "HEAD~2..HEAD"),
        ("pr", "--base", "HEAD~2", "--head", "HEAD", "--no-checks"),
        ("prepush", "--base", "HEAD~2", "--committed", "--no-checks"),
    ):
        report = run_json((root, db), *command)
        assert {file["path"]: (file["added"], file["removed"]) for file in report["files"]} == {
            path: (file.added_lines, file.removed_lines) for path, file in files.items()
        }
        assert "cart_total" in {row["name"] for row in report["outside_callers"]}


# -- resolver ----------------------------------------------------------------------------------------------


def test_resolve_forms(adapter):
    from code_intel.cli_graph.resolve import resolve

    assert resolve(adapter, "price_of").node_id == "shop/cart.py:price_of:Function"
    assert resolve(adapter, "shop/cart.py:10").node_id == "shop/cart.py:cart_total:Function"
    assert resolve(adapter, "cart.py:5").node_id == "shop/cart.py:price_of:Function"
    assert resolve(adapter, "shop/cart.py:price_of:Function").how == "id"
    assert resolve(adapter, "shop.cart.price_of").node_id == "shop/cart.py:price_of:Function"
    assert resolve(adapter, "PRICE_OF").how == "name-ci"
    assert resolve(adapter, "shop/checkout.py").node_id.endswith(":File")
    amb = resolve(adapter, "format_price")
    assert amb.node_id is None and len(amb.candidates) == 2
    assert resolve(adapter, "format_price", pick=2).node_id in {c["id"] for c in amb.candidates}
    assert resolve(adapter, "no_such_thing").node_id is None


RUNS = ["app/one.py:run:Function", "app/two.py:run:Function"]


@pytest.fixture(scope="module")
def many_runs(tmp_path_factory):
    """160 tests named run, then the two functions of that name that are no tests, last in the database."""
    g = KnowledgeGraph()
    places = [(f"tests/test_{i:03}.py", True) for i in range(160)] + [("app/one.py", False), ("app/two.py", False)]
    for path, is_test in places:
        g.add_node(Node(id=f"{path}:run:Function", name="run", kind=NodeKind.FUNCTION, file_path=path, start_line=1, end_line=2, is_test=is_test,
                        qualified_name=f"{path[:-3].replace('/', '.')}:run"))  # fmt: skip
    g.add_node(Node(id="app/zero.py:runner:Function", name="runner", kind=NodeKind.FUNCTION, file_path="app/zero.py", start_line=5, end_line=6))
    g.add_edge(Edge(source_id="app/zero.py:runner:Function", target_id=RUNS[0], type=EdgeType.CALLS, confidence=1.0))
    db = tmp_path_factory.mktemp("runs") / "graph.db"
    load_graph_db(g, db)
    return db.parent, db


def test_the_best_of_many_definitions_is_chosen_from_all_of_them(many_runs):
    from code_intel.cli_graph.resolve import resolve
    from code_intel.db import GraphStore
    from code_intel.mcp.resolve import resolve_symbol
    from code_intel.mcp.serving import ServingGraph

    with GraphStore(many_runs[1]) as adapter:
        adapter.init_db(read_only=True)
        for name in ("run", "RUN"):
            found = resolve(adapter, name)
            assert [c["id"] for c in found.candidates[:2]] == RUNS and "names 162 symbols" in found.message
            assert resolve(adapter, name, pick=2).node_id == RUNS[1]
        assert resolve(adapter, "one.run").node_id == RUNS[0]
        for graph in (adapter, ServingGraph(adapter)):  # the server without a search index
            assert "names 162 symbols" in resolve_symbol("run", graph, None).message


def test_a_name_that_two_classes_have_is_not_clear_however_many_methods_share_it(tmp_path):
    from code_intel.cli_graph.resolve import resolve
    from code_intel.db import GraphStore

    g = KnowledgeGraph()
    first, second = "app/one.py:Job:Class", "app/two.py:Job:Class"
    methods = [f"app/m{i:02}.py:Owner.Job:Method" for i in range(60)]
    for node_id in (first, *methods, second):
        path, _, kind = node_id.split(":")
        g.add_node(Node(id=node_id, name="Job", kind=NodeKind(kind), file_path=path, start_line=1, end_line=2))
    load_graph_db(g, tmp_path / "graph.db")
    with GraphStore(tmp_path / "graph.db") as adapter:
        adapter.init_db(read_only=True)
        found = resolve(adapter, "Job")
    assert found.node_id is None and [c["id"] for c in found.candidates[:2]] == [first, second]


@pytest.mark.parametrize(("name", "total"), [("run", 162), ("RUN", 162), ("ru", 163)])
def test_where_shows_the_best_of_all_matches_and_counts_them_all(many_runs, name, total):
    data = run_json(many_runs, "where", name, "--limit", "2")
    assert [(d["id"], d["callers"]) for d in data["definitions"]] == [(RUNS[0], 1), (RUNS[1], 0)]
    assert data["total"] == total
    assert f"{data['total']} definition(s)" in run(many_runs, "where", name).output


# -- commands ----------------------------------------------------------------------------------------------


def test_impact_lists_dependents_tests_and_tables(shop):
    data = run_json(shop, "impact", "price_of")
    names = {r["name"] for tier in data["tiers"].values() for r in tier}
    assert {"cart_total", "checkout"} <= names
    assert "tests/test_cart.py" in data["tests"]
    text = run(shop, "impact", "price_of").output
    assert "Impact of Function" in text and "cart_total" in text and "USE IT DIRECTLY" in text


def test_callers_are_who_calls_it_and_the_rest_only_refer_to_it(tmp_path):
    make, api, file = "shop/api.py:make:Function", "shop/api.py:api:Constant", "shop/api.py:api.py:File"
    call, store, both, sub = (f"shop/use.py:{n}:Function" for n in ("call", "store", "both", "sub"))
    graph = KnowledgeGraph()
    for nid in (make, api, file, call, store, both, sub):
        path, name, kind = nid.split(":")
        graph.add_node(Node(id=nid, name=name, kind=NodeKind(kind), file_path=path, start_line=1, end_line=2))
    for source, how, metadata in (
        (file, EdgeType.CALLS, {}), (call, EdgeType.CALLS, {}), (both, EdgeType.CALLS, {}),
        (both, EdgeType.REFERENCES, {}), (store, EdgeType.REFERENCES, {}), (api, EdgeType.REFERENCES, {"built_by": True}),
        (sub, EdgeType.USES_TYPE, {}),
    ):  # fmt: skip
        graph.add_edge(Edge(source_id=source, target_id=make, type=how, confidence=1.0, metadata=metadata))
    db = str(load_graph_db(graph, tmp_path / "graph.db"))
    data = json.loads(CliRunner().invoke(cli, ["callers", "make", "--db", db, "--json"]).stdout)
    assert ({c["id"] for c in data["callers"]}, data["count"]) == ({file, call, both}, 3)
    assert {c["id"] for c in data["references"]} == {store, api, sub}
    text = CliRunner().invoke(cli, ["callers", "make", "--db", db]).stdout
    calling, referring = text.split("3 refer to it in other ways")
    assert "3 callers" in calling and "store" not in calling
    assert "store" in referring and "both" not in referring


def test_each_table_of_a_class_s_dependents_says_what_its_last_column_is(tmp_path):
    cart, check, run_it, saver = "a.py:Cart:Class", "a.py:Cart.check:Method", "b.py:run_it:Function", "b.py:saver:Function"
    graph = KnowledgeGraph()
    for nid in (cart, check, run_it, saver):
        path, name, kind = nid.split(":")
        graph.add_node(Node(id=nid, name=name.rpartition(".")[2], kind=NodeKind(kind), file_path=path, start_line=1, end_line=2))
    for source, target, how in (
        (cart, check, EdgeType.DEFINES), (run_it, check, EdgeType.CALLS), (saver, check, EdgeType.REFERENCES),
    ):  # fmt: skip
        graph.add_edge(Edge(source_id=source, target_id=target, type=how, confidence=1.0))
    db = str(load_graph_db(graph, tmp_path / "graph.db"))
    calling, referring = CliRunner().invoke(cli, ["callers", "Cart", "--db", db]).stdout.split("1 refer to it in other ways")
    assert "calls" in calling and "refers to" not in calling
    assert "refers to" in referring and "calls" not in referring


def test_callers_and_where(shop):
    data = run_json(shop, "callers", "cart_total")
    assert {c["name"] for c in data["callers"]} >= {"checkout", "test_cart_total_empty"}
    tests_last = [c["is_test"] for c in data["callers"]]
    assert tests_last == sorted(tests_last)
    where = run_json(shop, "where", "format_price")
    assert where["total"] == 2 and {d["file_path"] for d in where["definitions"]} == {"shop/cart.py", "shop/reports.py"}
    assert "2 definition(s)" in run(shop, "where", "format_price").output


def test_ambiguous_name_lists_candidates_and_exits_2(shop):
    res = run(shop, "impact", "format_price")
    assert res.exit_code == 2
    assert "names 2 symbols" in res.output and "shop/reports.py" in res.output
    assert run(shop, "impact", "format_price", "--pick", "1").exit_code == 0
    assert run(shop, "callers", "nope_nothing").exit_code == 1


def test_dead_lists_the_unreferenced_function(shop):
    data = run_json(shop, "dead", "shop/")
    assert "legacy_discount" in {d["name"] for d in data["confirmed"]}
    assert all(d["file_path"].startswith("shop") for d in data["confirmed"] + data["possibly"])
    assert "Confirmed dead" in run(shop, "dead").output


def test_dead_accepts_the_import_kind(shop):
    res = run(shop, "dead", "--kind", "import")
    assert res.exit_code == 0, res.output


def test_diff_impact_report(shop):
    r = run_json(shop, "diff-impact", "HEAD~1..HEAD")
    changed = {c["name"]: c for c in r["changed"]}
    assert set(changed) == {"price_of", "legacy_discount"}  # not every symbol in the file
    assert changed["legacy_discount"]["change"] == "added"
    assert "cart_total" in {c["name"] for c in r["outside_callers"]}  # a caller the diff did not touch
    assert r["tests"] == ["tests/test_cart.py"]
    assert [d["name"] for d in r["dead_code"]] == ["legacy_discount"] and r["dead_code"][0]["new"]
    text = run(shop, "diff-impact", "HEAD~1..HEAD").output
    assert "Callers outside the diff" in text and "Tests to run" in text and "python -m pytest tests/test_cart.py" in text


def test_diff_impact_bad_ref_is_a_clean_error(shop):
    res = run(shop, "diff-impact", "no-such-ref..HEAD")
    assert res.exit_code == 1 and "Error" in res.output


def test_missing_graph_is_a_clean_error(tmp_path):
    res = CliRunner().invoke(cli, ["where", "x", "--db", str(tmp_path / "none.db")])
    assert res.exit_code == 1 and "code-intel build" in res.output


def test_a_fully_dotted_method_path_resolves(tmp_path):
    """`pkg.mod.Class.method` is stored as `pkg.mod:Class.method`; the split point is found, the package may be left out."""
    from code_intel.cli_graph.resolve import resolve
    from code_intel.db import GraphStore
    from code_intel.tests.graph_fixture import build_python_graph, write_repo

    files = {"src/shop/__init__.py": "", "src/shop/cart.py": "class Cart:\n    def add_item(self, x):\n        return x\n"}
    root = write_repo(tmp_path / "repo", files)
    a = GraphStore(tmp_path / "g.db")
    a.init_db()
    a.bulk_load(build_python_graph(root, files))
    want = "src/shop/cart.py:Cart.add_item:Method"
    for typed in ("Cart.add_item", "src.shop.cart.Cart.add_item", "shop.cart.Cart.add_item"):
        assert resolve(a, typed).node_id == want, typed
    assert resolve(a, "src.shop.cart.Cart").node_id == "src/shop/cart.py:Cart:Class"


@pytest.mark.parametrize("rich", [True, False], ids=["with rich", "without rich"])
def test_a_path_with_brackets_is_printed_as_it_is(rich: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A folder named ``[slug]`` is a route in several web frameworks; ``[bold]`` would even be a style."""
    monkeypatch.setattr(render, "_HAS_RICH", rich)
    page, user = "app/[slug]/page.ts", "app/[bold]/use.ts"
    symbol = {"id": f"{page}:page:Function", "name": "page", "kind": "Function", "file_path": page, "start_line": 3}
    row = {**symbol, "id": f"{user}:use:Function", "name": "use", "file_path": user, "confidence": 1.0, "via": "CALLS", "target": "page"}
    render.render_callers(render.Out(), {"symbol": symbol, "callers": [row], "count": 1, "may_call": 0, "references": [], "own_uses": []}, 20)
    render.Out().table("Uses of [slug]", ["where"], [[user]])
    counts = {"changed": 1, "files": 1, "affected": 1, "will_break": 1, "may_not_fit": 0, "uses_it": 0, "likely_affected": 0, "may_need_testing": 0, "outside_callers": 0}
    changed = {**symbol, "change": "modified", "lines_changed": 2, "callers": 1}
    report = {"counts": counts, "spec": page, "changed": [changed], "outside_callers": [], "dead_code": [], "hubs": [], "tests": [user],
              "test_commands": {"run": [f"npm test -- {user}"], "notes": {}, "by_hand": [], "left_out": 0},
              "tiers": {"will_break": [], "may_not_fit": [], "uses_it": [], "likely_affected": [], "may_need_testing": []}}
    render.render_report(render.Out(), report, 20)
    out = capsys.readouterr().out
    assert "Uses of [slug]" in out and out.count(page) == 3 and out.count(user) == 4, out
    assert f"Tests to run: {user}" in out, out


def test_on_a_terminal_a_title_is_bold_and_a_node_id_is_no_emoji() -> None:
    out, shown = render.Out(), io.StringIO()
    out.console = Console(file=shown, force_terminal=True, color_system="standard", width=100)
    out.table("2 callers", ["where"], [["shop/use.py"]])
    out.line("code-intel sites shop/locks.py:key:Function --tests")
    assert "\x1b[1m2 callers" in shown.getvalue() and "shop/locks.py:key:Function" in shown.getvalue()
