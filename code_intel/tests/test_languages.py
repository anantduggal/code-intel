"""Language plug-in registry, the phase-by-phase build loop and the `languages` command."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from importlib import metadata
from pathlib import Path
from typing import ClassVar

import pytest
from click.testing import CliRunner

import pipeline.languages as languages
from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph_diff import load_graph
from code_intel.models import Edge, Node
from code_intel.tests.differential import Repo
from pipeline import frameworks, plug_ins
from pipeline.build import RepoPlan, build_languages, legacy_plans, select_plugins
from pipeline.languages import BaseLanguagePlugin, RepoCtx, all_extensions, discover, load_plugins
from pipeline.symbol_table import SymbolTable


class CartLangPlugin(BaseLanguagePlugin):
    """A toy out-of-tree language: every `.cart` file defines one function named after the file."""

    id = "cartlang"
    display_name = "Cart"
    extensions = frozenset({".cart"})
    maturity = "L1"
    calls: ClassVar[list[str]] = []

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


HERE = "code_intel.tests.test_languages"
NOT_A_PLUGIN = object()


class PackedPlugin(CartLangPlugin):
    id = "packed"


class _Site:
    """A folder of ``sys.path`` that packages are installed into, as an installer does it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()

    def install(self, group: str = languages.ENTRY_POINT_GROUP, **plugins: str) -> None:
        for name, target in plugins.items():
            package = self.path / f"{name}_plugin-1.0.dist-info"
            package.mkdir()
            (package / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}-plugin\nVersion: 1.0\n")
            (package / "entry_points.txt").write_text(f"[{group}]\n{name} = {target}\n")

    def remove(self, name: str) -> None:
        shutil.rmtree(self.path / f"{name}_plugin-1.0.dist-info")

    def settle(self, seconds_ago: int) -> None:
        """As if the last change was so long ago."""
        then = time.time() - seconds_ago
        os.utime(self.path, (then, then))


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Site:
    site = _Site(tmp_path / "site-packages")
    monkeypatch.setattr(sys, "path", [*sys.path, str(site.path)])
    return site


def test_builtins_registered() -> None:
    ids = [p.id for p in load_plugins()]
    assert ids[:8] == ["python", "typescript", "go", "java", "kotlin", "rust", "c", "cpp"]
    assert {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"} <= all_extensions()
    ts = languages.get_plugin("typescript")
    assert ts is not None
    assert ts.owns("src/cart.ts") and not ts.owns("src/cart.d.ts") and not ts.owns("node_modules/lib/index.js")
    assert ts.owns("src/cart.test.js")  # test files are walked, marked is_test


def test_entry_point_plugin_loaded_and_bad_ones_reported(site: _Site) -> None:
    site.install(
        cartlang=f"{HERE}:CartLangPlugin",
        broken="cartlang_grammar:Plugin",
        dupe="pipeline.languages.python:PythonPlugin",
        notaplugin=f"{HERE}:NOT_A_PLUGIN",
    )
    infos = {i.id: i for i in discover()}
    assert infos["cartlang"].plugin is not None and infos["cartlang"].source == "entry point cartlang (cartlang-plugin)"
    assert infos["broken"].plugin is None and "No module named 'cartlang_grammar'" in (infos["broken"].error or "")
    assert infos["notaplugin"].plugin is None and "missing" in infos["notaplugin"].error
    assert [p.id for p in load_plugins()] == ["python", "typescript", "go", "java", "kotlin", "rust", "c", "cpp", "cartlang"]
    assert ".cart" in all_extensions()


def test_a_running_process_sees_what_is_installed_and_removed(site: _Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def ours() -> list[str]:
        return [p.id for p in load_plugins()][8:]

    site.settle(seconds_ago=90)
    assert ours() == []
    site.install(cartlang=f"{HERE}:CartLangPlugin")
    assert ours() == ["cartlang"]
    site.settle(seconds_ago=60)
    first, second = (languages.get_plugin("cartlang") for _ in range(2))
    assert first is not None and first is not second  # what a build found stays in its own plug-ins
    site.remove("cartlang")
    assert ours() == []

    other = _Site(tmp_path / "another folder")
    other.install(cartlang=f"{HERE}:CartLangPlugin")
    other.settle(seconds_ago=60)
    packed = tmp_path / "packed.zip"
    with zipfile.ZipFile(packed, "w") as z:
        z.writestr("packed-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: packed\nVersion: 1.0\n")
        z.writestr("packed-1.0.dist-info/entry_points.txt", f"[{languages.ENTRY_POINT_GROUP}]\npacked = {HERE}:PackedPlugin\n")
    monkeypatch.setattr(sys, "path", [*sys.path, str(other.path), str(packed), str(tmp_path / "not there")])
    assert ours() == ["cartlang", "packed"]


def test_a_package_that_is_still_being_installed_is_seen_when_it_is_there(site: _Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """An installer makes the folder of the package, and then writes the files in it: the second does not change ``sys.path``'s folder."""
    package = site.path / "cartlang_plugin-1.0.dist-info"
    package.mkdir()
    assert languages.get_plugin("cartlang") is None
    (package / "METADATA").write_text("Metadata-Version: 2.1\nName: cartlang-plugin\nVersion: 1.0\n")
    (package / "entry_points.txt").write_text(f"[{languages.ENTRY_POINT_GROUP}]\ncartlang = {HERE}:CartLangPlugin\n")
    monkeypatch.setattr(plug_ins, "CLOCK_TICK_NS", 0)  # the two seconds are over
    assert languages.get_plugin("cartlang") is not None


def test_a_build_a_review_an_update_and_a_question_ask_once_what_is_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ask, asked = metadata.entry_points, []
    monkeypatch.setattr(metadata, "entry_points", lambda **group: (asked.append(group), ask(**group))[1])
    repo = Repo(tmp_path / "shop")

    def asks(*command: str, folder_changed: int = 1) -> int:
        asked.clear()
        monkeypatch.setattr(plug_ins, "_folders", lambda: ((" ".join(command), 1, folder_changed),))  # others may write into the real ones now
        monkeypatch.setattr(frameworks, "_DISCOVERED", None)
        result = CliRunner().invoke(cli, [*command, "--repo", str(repo.path)])
        assert result.exit_code == 0, result.output
        return len(asked)

    repo.write("shop.py", "def price():\n    return 1\n\n\ndef total():\n    return price()\n")
    repo.commit("a shop")
    assert asks("build") == 1
    repo.write("shop.py", "def price():\n    return None\n\n\ndef total():\n    return price()\n")
    repo.commit("no price")
    assert asks("review", "HEAD~1..HEAD", "--no-model", "--format", "json") == 1
    assert asks("build", "--incremental") == 1
    repo.write("desk.py", "from shop import total\n\n\ndef pay():\n    return total()\n")
    assert asks("callers", "total") == 1  # it brings the graph up to date first
    repo.write("desk.py", "from shop import total\n\n\ndef pay():\n    return total() + 1\n")
    a_day_on = time.time_ns() + 86_400 * 10**9
    assert asks("callers", "total", folder_changed=a_day_on) == 1  # a server has the project's own folder on its path: it changed just now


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


def test_out_of_tree_plugin_builds_its_files(tmp_path: Path, site: _Site) -> None:
    site.install(cartlang=f"{HERE}:CartLangPlugin")
    repo = tmp_path / "shop"
    (repo / "orders").mkdir(parents=True)
    (repo / "orders" / "checkout.cart").write_text("checkout\n")
    (repo / "orders" / "models.py").write_text("def total():\n    return 1\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    "commit", "-q", "-m", "i"], cwd=repo, check=True)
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


def test_languages_command(site: _Site) -> None:
    site.install(cartlang=f"{HERE}:CartLangPlugin", broken="nope:Plugin")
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
        ("root", "", True, ["python", "go", "java", "kotlin", "rust", "c", "cpp"]),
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
