"""The one rule for "use it directly": only a direct use of what changed, and only a sure one. Callers further away are
likely affected; every row stays."""

from __future__ import annotations

import json
import subprocess

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.cli_graph.queries import impact_data
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.hubs import load_hubs, save_hubs
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import _batch_bfs, format_impact
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.models import Edge, Node
from code_intel.pr.markdown import render_markdown
from code_intel.tests.test_pr_report import _report

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]

PYTHON = """class Cart:
    def __init__(self, items):
        self.items = items

    def add(self, item):
        self.items.append(item)

    def fill(self):
        self.add(1)


class Basket(Cart):
    pass


class Crate(Cart):
    def __init__(self, items):
        super().__init__(items)


def put(cart: Cart):
    cart.add(2)


def shop(cart: Cart):
    put(cart)


def new_cart():
    return Cart([])


def new_basket():
    return Basket([])


def new_crate():
    return Crate([])


def open_shop():
    return new_cart()
"""
TYPESCRIPT = """export class Cart {
  add(item: number): void {}
  fill(): void { this.add(1); }
}
export function put(cart: Cart): void { cart.add(2); }
export function shop(cart: Cart): void { put(cart); }
"""
GO = """package shop

type Cart struct{ Items []int }

func (c *Cart) Add(item int) {}

func (c *Cart) Fill() { c.Add(1) }

func Put(c *Cart) { c.Add(2) }

func Shop(c *Cart) { Put(c) }
"""
RUST = """pub trait Holder {
    fn add(&self, item: i32);
    fn fill(&self) { self.add(1) }
}

pub struct Cart;

impl Holder for Cart {
    fn add(&self, item: i32) {}
}

pub fn put(holder: &dyn Holder) { holder.add(2) }

pub fn shop(holder: &dyn Holder) { put(holder) }
"""
LANGUAGES = {
    "python": ({"shop.py": PYTHON}, None, "shop.py:Cart.add:Method", {"fill", "put"}, {"shop"}),
    "typescript": (
        {"shop.ts": TYPESCRIPT, "package.json": '{"name": "shop"}'},
        "tree_sitter_typescript",
        "shop.ts:Cart.add:Method",
        {"fill", "put"},
        {"shop"},
    ),
    "go": (
        {"shop.go": GO, "go.mod": "module shop\n\ngo 1.22\n"},
        "tree_sitter_go",
        "shop.go:Cart.Add:Method",
        {"Fill", "Put"},
        {"Shop"},
    ),
    # the changed method is the trait's: its implementation breaks with it
    "rust": (
        {"src/lib.rs": RUST, "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n'},
        "tree_sitter_rust",
        "src/lib.rs:Holder.add:Method",
        {"add", "fill", "put"},
        {"shop"},
    ),
}


def _built(tmp_path, files: dict[str, str]) -> GraphStore:
    repo = tmp_path / "repo"
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
        subprocess.run([*GIT, *args], cwd=repo, check=True)
    db = tmp_path / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    adapter = GraphStore(db)
    adapter.init_db(read_only=True)
    return adapter


def _graph(tmp_path, edges: list[tuple[str, str, float]]) -> tuple[GraphStore, KnowledgeGraph]:
    """Functions named by one word each, and who calls whom."""
    graph = KnowledgeGraph()
    for name in sorted({n for a, b, _ in edges for n in (a, b)}):
        graph.add_node(Node(f"a.py:{name}:Function", name, NodeKind.FUNCTION, "a.py", start_line=1))
    for caller, target, confidence in edges:
        graph.add_edge(Edge(f"a.py:{caller}:Function", f"a.py:{target}:Function", EdgeType.CALLS, confidence))
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter, graph


def _names(tiers, tier: str) -> set[str]:
    return {s["name"] for s in tiers[tier]}


@pytest.mark.parametrize(("files", "grammar", "changed", "direct", "further"), LANGUAGES.values(), ids=LANGUAGES)
def test_only_a_sure_direct_use_is_in_the_first_tier(tmp_path, files, grammar, changed, direct, further):
    if grammar:
        pytest.importorskip(grammar)
    tiers = _batch_bfs(_built(tmp_path, files), changed, 3)
    assert _names(tiers, "USE IT DIRECTLY") == direct
    assert _names(tiers, "LIKELY AFFECTED") == further


def test_code_that_builds_the_object_uses_its_init_directly(tmp_path):
    tiers = _batch_bfs(_built(tmp_path, {"shop.py": PYTHON}), "shop.py:Cart.__init__:Method", 3)
    assert _names(tiers, "USE IT DIRECTLY") == {"Cart", "Basket", "__init__", "new_cart", "new_basket"}
    assert {s["depth"] for s in tiers["USE IT DIRECTLY"]} == {1}
    assert {"new_crate", "open_shop"} <= _names(tiers, "LIKELY AFFECTED")


@pytest.mark.parametrize("tier", ["constructor_init", "same_file"])
def test_a_constructor_is_known_by_its_edge_whatever_its_name(tmp_path, tier):
    """``new Box(1)`` runs ``Box.constructor``; a method that a class body merely calls is no constructor of the class. The
    database, the served graph and the saved shortcuts answer alike."""
    graph = KnowledgeGraph()
    names = [("Box.constructor", NodeKind.METHOD), ("Box", NodeKind.CLASS), ("make", NodeKind.FUNCTION), ("fill", NodeKind.FUNCTION)]
    ids = {name: f"box.ts:{name}:{kind}" for name, kind in names}
    for name, kind in names:
        graph.add_node(Node(id=ids[name], name=name.rsplit(".")[-1], kind=kind, file_path="box.ts", start_line=1))
    for source, target, how in (("Box", "Box.constructor", tier), ("make", "Box", "same_file"), ("fill", "Box.constructor", "same_file")):
        graph.add_edge(
            Edge(source_id=ids[source], target_id=ids[target], type=EdgeType.CALLS, confidence=1.0, metadata={"resolution_tier": how})
        )
    adapter = GraphStore(tmp_path / "g.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    save_hubs(graph, tmp_path)
    answers = [_batch_bfs(reader, ids["Box.constructor"], 3) for reader in (adapter, ServingGraph(adapter))]
    answers.append(load_hubs(tmp_path)[0][ids["Box.constructor"]])
    direct = {"Box", "fill", "make"} if tier == "constructor_init" else {"Box", "fill"}
    assert [_names(tiers, "USE IT DIRECTLY") for tiers in answers] == [direct] * 3


def test_the_answer_still_says_that_the_search_stopped(tmp_path):
    """``more`` builds a ``Cart``, a direct use of ``Cart.__init__``, for the class is no step of its own. So its caller ``app`` is two steps away."""
    source = "class Cart:\n    def __init__(self): ...\n\n\ndef more():\n    return Cart()\n\n\ndef app():\n    more()\n"
    adapter = _built(tmp_path, {"cart.py": source})
    init = "cart.py:Cart.__init__:Method"
    near, far = (format_impact_answer(init, adapter, steps) for steps in (1, 2))
    assert "`app`" not in near and "farther away than 1 step" in near
    assert "`app`" in far and "farther away" not in far


@pytest.mark.parametrize("hops", [1, 2])
def test_a_method_of_the_changed_class_is_no_caller_further_away(tmp_path, hops):
    source = "class Cart:\n    def total(self): ...\n\n    def copy(self):\n        return clone(self)\n"
    source += "\n\ndef clone(cart: Cart):\n    cart.total()\n    return Cart()\n"
    adapter = _built(tmp_path, {"cart.py": source})
    assert "farther away" not in format_impact_answer("cart.py:Cart:Class", adapter, hops)


def test_a_sure_path_through_others_does_not_make_an_unsure_direct_call_break(tmp_path):
    db, _ = _graph(tmp_path, [("guess", "seed", 0.5), ("sure", "seed", 1.0), ("guess", "sure", 1.0)])
    tiers = _batch_bfs(db, "a.py:seed:Function", 3)
    assert _names(tiers, "USE IT DIRECTLY") == {"sure"}
    (guess,) = tiers["LIKELY AFFECTED"]
    assert (guess["name"], guess["depth"], guess["path_confidence"]) == ("guess", 1, 1.0)


def test_shortcuts_saved_under_the_old_rule_are_not_used(tmp_path):
    _, graph = _graph(tmp_path, [("one", "seed", 1.0), ("two", "seed", 1.0), ("far", "one", 1.0)])
    save_hubs(graph, tmp_path)
    assert "a.py:seed:Function" in load_hubs(tmp_path)[0]
    saved = tmp_path / "hot_graph.json"
    saved.write_text(json.dumps({**json.loads(saved.read_text()), "version": 1}))
    assert load_hubs(tmp_path) == ({}, None)


@pytest.fixture
def many(tmp_path) -> GraphStore:
    """Two direct callers; 30 sure callers of those; 5 unsure direct ones."""
    return _graph(
        tmp_path,
        [
            ("near1", "seed", 1.0),
            ("near2", "seed", 1.0),
            *((f"far{i:02}", "near1", 1.0) for i in range(30)),
            *((f"guess{i}", "seed", 0.5) for i in range(5)),
        ],
    )[0]


def test_a_shorter_first_list_hides_no_more_rows(many):
    reply = format_impact("a.py:seed:Function", many, 3, "", include=["all"])
    assert "## USE IT DIRECTLY (2)" in reply and "## LIKELY AFFECTED (35)" in reply
    assert reply.count("- far") == 30  # 18 of them had room in the first tier
    assert "...and" not in reply


def test_the_short_answer_lists_the_sure_ones_first(many):
    rows = [line for line in format_impact_answer("a.py:seed:Function", many, include=["all"]).splitlines() if line.startswith("- `")]
    assert [r.split("`")[1][:4] for r in rows] == ["near"] * 2 + ["far0"] * 10 + ["far1"] * 10 + ["far2"] * 10 + ["gues"] * 5
    assert rows[0].endswith("-- calls it directly") and "likely affected (2 hops via `near1` [a.py:1])" in rows[2]


def test_the_terminal_and_the_tool_agree(many):
    tiers = _batch_bfs(many, "a.py:seed:Function", 3)
    assert impact_data(many, "a.py:seed:Function")["counts"] == {
        "will_break": 0,
        "may_not_fit": 0,
        "uses_it": len(tiers["USE IT DIRECTLY"]),
        "likely_affected": len(tiers["LIKELY AFFECTED"]),
        "may_need_testing": 0,
    }


def test_the_report_and_the_comment_use_the_rule(tmp_path):
    head = PYTHON.replace("self.items.append(item)", "self.items.insert(0, item)")
    report = _report(tmp_path, {"shop.py": PYTHON}, {"shop.py": head})
    assert {r["name"] for r in report["tiers"]["uses_it"]} == {"fill", "put"}
    assert {r["name"] for r in report["tiers"]["likely_affected"]} == {"shop"}
    assert "🔴 0 will break · 🟠 0 may not fit · ⚪ 2 use it directly · 🟡 1 likely affected" in render_markdown(report)
