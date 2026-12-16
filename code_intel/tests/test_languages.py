"""Language plug-in registry, the phase-by-phase build loop and the `languages` command."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

import pipeline.languages as languages
from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph_diff import load_graph
from code_intel.models import Edge, Node
from pipeline.build import RepoPlan, build_languages, legacy_plans, select_plugins
from pipeline.languages import BaseLanguagePlugin, RepoCtx, all_extensions, discover, load_plugins
from pipeline.symbol_table import SymbolTable


class CartLangPlugin(BaseLanguagePlugin):
    """A toy out-of-tree language: every `.cart` file defines one function named after the file."""

    id = "cartlang"
    display_name = "Cart"
    extensions = frozenset({".cart"})
    maturity = "L1"
    calls: list[str] = []

    def parse(self, graph, symtab, ctx):
        CartLangPlugin.calls.append(f"parse:{ctx.name}")
        for node in list(graph.iter_nodes()):
            if node.kind == NodeKind.FILE and node.file_path.endswith(".cart"):
                name = Path(node.file_path).stem
                fn = Node(id=f"{node.file_path}:{name}:Function", name=name, kind=NodeKind.FUNCTION,
                          file_path=node.file_path, qualified_name=f"{node.file_path}:{name}")
                graph.add_node(fn)
                graph.add_edge(Edge(source_id=node.id, target_id=fn.id, type=EdgeType.DEFINES))
                symtab.add(fn)
        return graph

    def resolve_imports(self, graph, symtab, ctx):
        CartLangPlugin.calls.append(f"imports:{ctx.name}")
        return graph

    def trace_calls(self, graph, symtab, ctx):
        CartLangPlugin.calls.append(f"calls:{ctx.name}")
        return graph


class _EP:
    def __init__(self, name: str, target: object, dist: str = "cartlang-plugin") -> None:
        self.name = name
        self._target = target
        self.dist = type("D", (), {"name": dist})()

    def load(self) -> object:
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


@pytest.fixture
def fake_entry_points(monkeypatch: pytest.MonkeyPatch):
    def install(*eps: _EP) -> None:
        monkeypatch.setattr(languages.metadata, "entry_points", lambda group: list(eps) if group == languages.ENTRY_POINT_GROUP else [])

    return install


def test_builtins_registered() -> None:
    ids = [p.id for p in load_plugins()]
    assert ids[:2] == ["python", "typescript"]
    assert {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"} <= all_extensions()
    ts = languages.get_plugin("typescript")
    assert ts.owns("src/cart.ts") and not ts.owns("src/cart.d.ts") and not ts.owns("src/cart.test.js")


def test_entry_point_plugin_loaded_and_bad_ones_reported(fake_entry_points) -> None:
    fake_entry_points(
        _EP("cartlang", CartLangPlugin),
        _EP("broken", ImportError("no module named cartlang_grammar")),
        _EP("dupe", type("Dupe", (BaseLanguagePlugin,), {"id": "python"})),
        _EP("notaplugin", object()),
    )
    infos = {i.id: i for i in discover()}
    assert infos["cartlang"].plugin is not None and infos["cartlang"].source == "entry point cartlang (cartlang-plugin)"
    assert infos["broken"].plugin is None and "ImportError" in infos["broken"].error
    assert infos["notaplugin"].plugin is None and "missing" in infos["notaplugin"].error
    assert [p.id for p in load_plugins()] == ["python", "typescript", "cartlang"]
    assert ".cart" in all_extensions()


def test_select_plugins_rules() -> None:
    plugins = load_plugins()
    assert [p.id for p in select_plugins(plugins, ["python", "typescript"], set())] == ["python", "typescript"]
    assert [p.id for p in select_plugins(plugins, ["python"], {"python"})] == []
    with pytest.raises(ValueError, match="unknown language"):
        select_plugins(plugins, ["cobol"], set())

    class Missing(BaseLanguagePlugin):
        id = "missing"
        grammar_module = "tree_sitter_does_not_exist_anywhere"

    logged: list[str] = []
    assert select_plugins([Missing()], ["missing"], set(), logged.append) == []
    assert "grammar is not installed" in logged[0]


def test_phases_run_language_by_language_across_repos(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    CartLangPlugin.calls = []
    plugin = CartLangPlugin()
    plans = [
        RepoPlan(RepoCtx(name="a", root=tmp_path / "a"), [plugin], full_walk=False),
        RepoPlan(RepoCtx(name="b", root=tmp_path / "b"), [plugin], full_walk=False),
    ]
    result = build_languages(plans)
    assert CartLangPlugin.calls == ["parse:a", "parse:b", "imports:a", "imports:b", "calls:a", "calls:b"]
    assert [r[2] for r in result.ran] == ["parse", "parse", "resolve_imports", "resolve_imports", "trace_calls", "trace_calls"]


def test_out_of_tree_plugin_builds_its_files(tmp_path: Path, fake_entry_points, monkeypatch: pytest.MonkeyPatch) -> None:
    import pipeline.build as build_mod

    fake_entry_points(_EP("cartlang", CartLangPlugin))
    repo = tmp_path / "shop"
    (repo / "orders").mkdir(parents=True)
    (repo / "orders" / "checkout.cart").write_text("checkout\n")
    (repo / "orders" / "models.py").write_text("def total():\n    return 1\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    "commit", "-q", "-m", "i"], cwd=repo, check=True)
    real = build_mod.legacy_plans

    def with_cartlang(repo_path, frontend_root, plugins, **kw):
        plans = real(repo_path, frontend_root, plugins, **kw)
        plans[0].plugins.extend(p for p in plugins if p.id == "cartlang" and p.id not in kw["disabled"])
        return plans

    monkeypatch.setattr(build_mod, "legacy_plans", with_cartlang)
    db = tmp_path / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert res.exit_code == 0, res.output
    ids = {n.id for n in load_graph(db.parent).iter_nodes()}
    assert "orders/checkout.cart:checkout:Function" in ids and "orders/models.py:total:Function" in ids

    db2 = tmp_path / "out2" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db2), "--no-language", "cartlang", "--no-language", "python"])
    assert res.exit_code == 0, res.output
    kinds = {n.kind for n in load_graph(db2.parent).iter_nodes()}
    assert NodeKind.FUNCTION not in kinds and NodeKind.FILE in kinds


def test_unknown_language_is_an_error(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(tmp_path / "o" / "graph.db"), "--no-language", "cobol"])
    assert res.exit_code == 1 and "unknown language(s) cobol" in res.output


def test_config_languages_enabled_switches_off_the_rest(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    (repo / "shop").mkdir(parents=True)
    (repo / "shop" / "cart.py").write_text("def add():\n    return 1\n")
    (repo / ".code-intel.toml").write_text('[languages]\nenabled = ["typescript"]\n')
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    "commit", "-q", "-m", "i"], cwd=repo, check=True)
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert res.exit_code == 0, res.output
    assert not any(n.kind == NodeKind.FUNCTION for n in load_graph(db.parent).iter_nodes())


def test_languages_command(fake_entry_points) -> None:
    fake_entry_points(_EP("cartlang", CartLangPlugin), _EP("broken", ImportError("nope")))
    res = CliRunner().invoke(cli, ["languages", "--json"])
    assert res.exit_code == 0, res.output
    rows = {r["id"]: r for r in json.loads(res.output)}
    assert rows["python"]["available"] and rows["python"]["maturity"] == "L4" and rows["python"]["source"] == "builtin"
    assert ".mjs" in rows["typescript"]["extensions"]
    assert rows["cartlang"]["extensions"] == [".cart"]
    assert not rows["broken"]["available"] and "nope" in rows["broken"]["error"]
    text = CliRunner().invoke(cli, ["languages"]).output
    assert text.splitlines()[0].startswith("python")


def test_legacy_plans_layout(tmp_path: Path) -> None:
    plugins = load_plugins()
    fe = tmp_path / "web"
    fe.mkdir()
    plans = legacy_plans(tmp_path, fe, plugins, disabled=set())
    assert [(p.ctx.name, p.ctx.mount, p.full_walk, [x.id for x in p.plugins]) for p in plans] == [
        ("root", "", True, ["python"]),
        ("frontend", "frontend/", False, ["typescript"]),
    ]
    assert len(legacy_plans(tmp_path, fe, plugins, disabled={"typescript"})) == 1
    assert len(legacy_plans(tmp_path, tmp_path / "absent", plugins, disabled=set())) == 1


def test_symbol_table_merge_keeps_the_first_table_exactly() -> None:
    a = Node(id="x.py:f:Function", name="f", kind=NodeKind.FUNCTION, file_path="x.py", qualified_name="x:f")
    a2 = Node(id="x.py:f:Function#2", name="f", kind=NodeKind.FUNCTION, file_path="x.py", qualified_name="x:f")
    own = SymbolTable()
    own.add(a)
    own.add(a2)  # redefinition: both stay in the bare-name index
    shared = SymbolTable()
    shared.merge(own)
    assert shared.get_by_name("f") == [a, a2] and shared.get("x:f") is a2
    other = SymbolTable()
    b = Node(id="y.ts:f:Function", name="f", kind=NodeKind.FUNCTION, file_path="y.ts", qualified_name="y:f")
    other.add(b)
    shared.merge(other)
    assert shared.get_by_name("f") == [a, a2, b] and len(shared) == 2
