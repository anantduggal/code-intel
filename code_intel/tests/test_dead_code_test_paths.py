"""Code called only from test files is "only reachable through test files", whatever the language's test layout.

The rule used to know only Python's layout (``/tests/``, ``test_*.py``) and ``is_test``. TypeScript keeps tests beside
the code (``label.test.ts``, ``Button.spec.tsx``, ``__tests__/``), so a TS function called only by its tests looked
alive.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.tests.differential import Repo
from code_intel.tests.graph_fixture import build_graph, build_python_graph
from pipeline.dead_code import _is_test_site, detect_dead_code, is_test_path
from pipeline.languages.of_file import LANGUAGE
from pipeline.test_paths import is_python_test


def _fn(file_path: str, name: str, line: int = 1) -> Node:
    return Node(
        id=f"{file_path}:{name}:Function",
        name=name,
        kind=NodeKind.FUNCTION,
        file_path=file_path,
        start_line=line,
        end_line=line + 2,
    )


def _meta(graph: KnowledgeGraph, node_id: str) -> dict:
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node.metadata or {}


@pytest.mark.parametrize(
    "path",
    [
        "src/label.test.ts",
        "src/Button.spec.tsx",
        "src/__tests__/label.ts",
        "web/test/label.js",
        "tests/test_orders.py",
        "shop/orders_test.py",
        "pkg/orders_test.go",
        "tests/orders.rs",
        "crates/shop/tests/common/mod.rs",
    ],
)
def test_test_paths(path: str) -> None:
    assert is_test_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/label.ts",
        "src/contest.ts",
        "src/testing_utils.ts",
        "shop/latest.py",
        "src/test_seeder.rs",
        "src/spec/mod.rs",
        "src/tests/seed.rs",
        "crates/shop/src/test/mod.rs",
        "spec/spec.go",
        "test/server.go",
        "api/test_data.go",
    ],
)
def test_not_test_paths(path: str) -> None:
    assert not is_test_path(path)


@pytest.mark.parametrize(
    ("path", "is_one"),
    [
        ("shop/tests/helpers.py", True),
        ("shop/test_data/rows.py", True),
        ("spec/run.py", False),
        ("django/test/client.py", False),
        ("django/test/serve", False),
        ("shop/tests/serve", True),
        ("spec/api.ts", True),
        ("src/test_data/rows.ts", True),
        ("src/test_data/rows.rs", False),
        ("pkg/tests/rows.go", False),
        ("tests/common/mod.rs", True),
    ],
)
def test_whose_uses_are_a_tests(path: str, is_one: bool) -> None:
    node = _fn(path, "use")
    node.metadata = {} if Path(path).suffix else {LANGUAGE: "python"}  # `#!/usr/bin/env python3` in its first line
    assert _is_test_site(node) is is_one


@pytest.mark.parametrize(
    ("path", "is_one"),
    [
        ("conftest.py", True),
        ("testing/conftest.py", True),
        ("shop/tests/rows.py", True),
        ("django/test/client.py", True),
        ("shop/test_tax.py", True),
        ("shop/tax_test.py", True),
        ("shop/conftest_rows.py", False),
        ("spec/tax.py", False),  # the custom of other languages
        ("__tests__/tax.py", False),
        ("shop/contest.py", False),
    ],
)
def test_the_python_files_that_are_tests(path: str, is_one: bool) -> None:
    assert is_python_test(path) is is_one


CONFTEST = """import pytest

from shop.tax import seed


class Helper:
    def total(self):
        return seed()

    def spare(self): ...


def price():
    return 1


def unused(): ...


def pytest_configure(config): ...


@pytest.fixture
def till():
    return Helper()
"""


@pytest.mark.parametrize("folder", ["", "testing/"])
def test_what_a_conftest_beside_the_code_defines_goes_by_its_users(tmp_path: Path, folder: str) -> None:
    """A test counts as one: until now ``price`` was suspected, for only a test calls it. What nobody uses stays dead."""
    module = f"{folder}conftest".replace("/", ".")
    files = {
        f"{folder}conftest.py": CONFTEST,
        f"{folder}__init__.py": "",
        "shop/__init__.py": "",
        "shop/tax.py": "def seed():\n    return 1\n\n\ndef lost(): ...\n",
        f"{folder}checks/test_tax.py": f"from {module} import Helper, price\n\n\ndef test_it(till):\n    assert price() == Helper().total()\n",
    }
    graph = build_python_graph(tmp_path, files)
    status = {
        n.id.split(":")[1]: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes() if n.kind in ("Function", "Method", "Class")
    }
    of_conftest = {
        "Helper": "alive",
        "Helper.total": "alive",
        "Helper.spare": "dead",
        "price": "alive",
        "unused": "dead",
        "pytest_configure": "alive",
        "till": "alive",
    }
    assert status == of_conftest | {"seed": "suspected", "lost": "dead", "test_it": "alive"}
    assert _meta(graph, "shop/tax.py:seed:Function")["dead_reason"] == "only reachable through test files"


def test_a_ts_function_called_only_from_its_spec_is_test_only(tmp_path: Path) -> None:
    graph = KnowledgeGraph()
    helper, used = _fn("src/label.ts", "formatLabel"), _fn("src/label.ts", "renderLabel", 10)
    spec, page = _fn("src/label.test.ts", "checksLabel"), _fn("src/page.ts", "renderPage")
    for node in (helper, used, spec, page):
        graph.add_node(node)
    graph.add_edge(Edge(source_id=spec.id, target_id=helper.id, type=EdgeType.CALLS))
    graph.add_edge(Edge(source_id=page.id, target_id=used.id, type=EdgeType.CALLS))
    detect_dead_code(graph, tmp_path)
    meta, used_meta = _meta(graph, helper.id), _meta(graph, used.id)
    assert meta["dead_status"] == "suspected"
    assert meta["dead_reason"] == "only reachable through test files"
    assert used_meta["dead_status"] != "suspected"


MANIFEST = '[package]\nname = "vault"\nversion = "1.0.0"\nedition = "2021"\n'
RUST = {
    "Cargo.toml": MANIFEST,
    "src/main.rs": "mod util;\nmod HERE;\nfn main() { HERE::run(); }\n",
    "src/util.rs": "pub fn helper() -> u8 { 1 }\n",
    "FILE": "pub fn run() -> u8 { crate::util::helper() }\nfn never() -> u8 { 2 }\n",
}
GO = {
    "go.mod": "module shop\n\ngo 1.22\n",
    "main.go": 'package main\n\nimport "shop/HERE"\n\nfunc main() { HERE.Run() }\n',
    "util/util.go": "package util\n\nfunc helper() int { return 1 }\n\nfunc Help() int { return helper() }\n",
    "FILE": 'package HERE\n\nimport "shop/util"\n\nfunc Run() int { return util.Help() }\n\nfunc never() int { return 2 }\n',
}


@pytest.mark.parametrize(
    ("files", "here", "file"),
    [
        (RUST, "test_seeder", "src/test_seeder.rs"),
        (RUST, "spec", "src/spec/mod.rs"),
        (RUST, "specs", "src/specs/mod.rs"),
        (RUST, "test", "src/test/mod.rs"),
        (GO, "spec", "spec/spec.go"),
        (GO, "test", "test/test.go"),
        (GO, "api", "api/test_data.go"),
    ],
)
def test_code_that_only_another_language_would_take_for_a_test(tmp_path: Path, files: dict[str, str], here: str, file: str) -> None:
    """What it uses is in use, what nobody uses in it is dead, and the list shows it: vaultwarden has a src/api/test_seeder.rs."""
    repo, db = Repo(tmp_path / "repo"), str(tmp_path / "out" / "graph.db")
    for path, text in files.items():
        repo.write(path.replace("FILE", file), text.replace("HERE", here))
    repo.commit("base")
    built = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", db])
    assert built.exit_code == 0, built.output
    told = json.loads(CliRunner().invoke(cli, ["dead", "--json", "--possibly", "--repo", str(repo.path), "--db", db]).stdout)
    assert [one["name"] for one in told["confirmed"]] == ["never"]
    assert not told.get("possibly")


def test_a_handler_in_such_a_file_that_a_macro_hands_on(tmp_path: Path) -> None:
    main = """mod test_seeder;
#[cfg(test)]
mod test_help;
macro_rules! routes { ($($handler:path),*) => { vec![$($handler as fn() -> u8),*] } }
fn given() -> u8 { 2 }
fn main() { for each in test_seeder::routes() { each(); } }
"""
    files = {
        "Cargo.toml": MANIFEST,
        "src/main.rs": main,
        "src/test_seeder.rs": "pub fn routes() -> Vec<fn() -> u8> { routes![seed] }\nfn seed() -> u8 { fill() }\nfn fill() -> u8 { 1 }\n",
        "src/test_help.rs": "#[test]\nfn checks() { assert_eq!(crate::given(), 2) }\n",
    }
    marks = {node.name: node.metadata or {} for node in build_graph(tmp_path, files).iter_nodes()}
    assert marks["seed"]["dead_status"] == marks["fill"]["dead_status"] == "alive"
    assert marks["given"]["dead_reason"] == "only reachable through test files"
