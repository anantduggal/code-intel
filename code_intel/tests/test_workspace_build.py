"""Several repositories in one graph: ``[[repos]]`` in ``.code-intel.toml``.

Each repository is built on its own in the single-repository layout, then moved under its mount and merged;
communities and processes run on the merged graph. TS/JS API calls link to routes any repository serves.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import NamedTuple

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import graph_dir, resolve_graph
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.models import Edge, Node
from code_intel.tests.differential import stored_db_diff
from code_intel.workspace import Workspace
from pipeline.invariants import check_invariants
from pipeline.symbol_table import SymbolTable
from pipeline.workspace_graph import RepoGraph, WorkspaceGraph

_G = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]

_TOML = """\
[[repos]]
name = "api"
path = "api"

[[repos]]
name = "web"
path = "web"

[[repos]]
name = "orders"
path = "mono/services/orders"
mount = "svc/orders"
"""

_REPOS = {
    "api": {
        "shop/__init__.py": "",
        "shop/products.py": "def price(sku):\n    return 1\n",
        "shop/orders.py": "from shop.products import price\n\n\ndef total(skus):\n    return sum(price(s) for s in skus)\n",
        "shop/routes.py": 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/v1/orders")\ndef list_orders():\n    return []\n',
    },
    "web": {
        "package.json": '{"name": "web", "private": true}\n',
        "tsconfig.json": '{"compilerOptions": {"jsx": "react-jsx"}}\n',
        "src/cart.ts": "export function addToCart(id: string): string {\n  return id;\n}\n",
        "src/app.tsx": 'import { addToCart } from "./cart";\n\nexport function App() {\n  addToCart("x");\n  return null;\n}\n',
        "packages/app/src/api/orders.ts": 'import axios from "axios";\n\nexport function listOrders() {\n  return axios.get("/v1/orders");\n}\n',
    },
    "mono": {
        "services/orders/orders/__init__.py": "",
        "services/orders/orders/core.py": "def place():\n    return check()\n\n\ndef check():\n    return 1\n",
        "services/checkout/checkout.py": "def pay():\n    return 2\n",
    },
}


def _git_repo(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run([*_G, *args], cwd=root, check=True)


def _workspace(root: Path) -> Path:
    for name, files in _REPOS.items():
        _git_repo(root / name, files)
    (root / ".code-intel.toml").write_text(_TOML)
    return root


def _build(*args: str) -> str:
    res = CliRunner().invoke(cli, ["build", *args])
    assert res.exit_code == 0, res.output
    return res.output


def _build_fails(ws: Path, tmp_path: Path, *args: str) -> str:
    res = CliRunner().invoke(cli, ["build", "--repo", str(ws), "--db", str(tmp_path / "x" / "graph.db"), *args])
    assert res.exit_code == 1, res.output
    return res.output


class Built(NamedTuple):
    ws: Path  # the workspace folder, holding .code-intel.toml
    graph: KnowledgeGraph
    out: Path  # the published revision's folder: graph.db, workspace.json and manifest.json
    output: str  # what the build printed


@pytest.mark.parametrize("command", ["impact", "callers", "mcp impact"])
def test_same_named_imports_in_two_repositories(tmp_path: Path, command: str) -> None:
    files = {
        "supply.py": "def eventEmitter():\n    return 3\n",
        "use.py": "from supply import eventEmitter, eventEmitter as emit\n\ndef run():\n    return eventEmitter() + emit()\n",
    }
    for name in ("one", "two"):
        _git_repo(tmp_path / name, files)
    ws = tmp_path / "workspace"
    ws.mkdir()
    # Keep the workspace outside both roots, as with a configuration of sibling repositories.
    (ws / ".code-intel.toml").write_text('[[repos]]\nname = "one"\npath = "../one"\n[[repos]]\nname = "two"\npath = "../two"\n')
    solo_root = tmp_path / "two"
    solo_db, multi_db = (str(tmp_path / folder / "graph.db") for folder in ("alone", "combined"))
    _build("--repo", str(solo_root), "--db", solo_db)
    _build("--repo", str(ws), "--db", multi_db)

    if command == "mcp impact":
        for root, db, prefix in ((solo_root, solo_db, ""), (ws, multi_db, "two/"), (ws, multi_db, "one/")):
            with GraphStore(resolve_graph(db)) as adapter:
                adapter.init_db(read_only=True)
                server = create_mcp_server(Path(db), repo_path=root, adapter=adapter)
                result = asyncio.run(server.call_tool("impact", {"symbol": f"{prefix}supply.py:eventEmitter:Function"}))
                assert "affects 1 symbol in 1 file" in str(result)
                assert f"{prefix}use.py" in str(result)
        return

    def ask(root: Path, db: str, prefix: str) -> dict:
        result = CliRunner().invoke(
            cli,
            [
                command,
                f"{prefix}supply.py:eventEmitter:Function",
                "--repo",
                str(root),
                "--db",
                db,
                "--json",
            ],
        )
        assert result.exit_code == 0, result.exception or result.output
        return json.loads(result.stdout)

    expected = ask(solo_root, solo_db, "")
    for prefix in ("two/", "one/"):
        answer = ask(ws, multi_db, prefix)
        assert answer["lines_without_a_link"] == expected["lines_without_a_link"]
        if command == "impact":
            assert answer["counts"] == expected["counts"]
            groups = [(answer["tiers"]["uses_it"], expected["tiers"]["uses_it"])]
        else:
            groups = [(answer[key], expected[key]) for key in ("callers", "references")]
        for rows, solo_rows in groups:
            assert [(row["file_path"], row["via"], row["called_at"]) for row in rows] == [
                (prefix + row["file_path"], row["via"], row["called_at"]) for row in solo_rows
            ]


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Built:
    """The three-repository workspace, built once."""
    ws = _workspace(tmp_path_factory.mktemp("ws"))
    db = tmp_path_factory.mktemp("out") / "graph.db"
    output = _build("--repo", str(ws), "--db", str(db))
    return Built(ws, load_graph(db.parent), graph_dir(db), output)


def _repo(node: Node) -> str | None:
    return (node.metadata or {}).get("repo")


def _files(g: KnowledgeGraph) -> set[str]:
    return {n.file_path for n in g.iter_nodes() if n.kind == NodeKind.FILE}


def _calls(g: KnowledgeGraph) -> set[tuple[str, str]]:
    out = set()
    for e in g.iter_edges():
        s, t = g.get_node(e.source_id), g.get_node(e.target_id)
        if e.type == EdgeType.CALLS and s is not None and t is not None:
            out.add((f"{s.file_path}:{s.name}", f"{t.file_path}:{t.name}"))
    return out


def test_files_sit_under_their_repository_mounts(built: Built) -> None:
    files = _files(built.graph)
    assert {"api/shop/orders.py", "web/src/app.tsx", "web/src/cart.ts", "svc/orders/orders/core.py"} <= files
    assert all(p.startswith(("api/", "web/", "svc/orders/")) for p in files), sorted(files)


def test_ts_files_lose_the_frontend_segment_of_a_single_build(built: Built) -> None:
    assert not any(p.startswith("frontend/") for p in _files(built.graph))


def test_a_repository_in_a_sub_folder_leaves_its_siblings_out(built: Built) -> None:
    assert not any("checkout" in p for p in _files(built.graph))


def test_calls_resolve_inside_each_language_under_the_mounts(built: Built) -> None:
    calls = _calls(built.graph)
    assert ("api/shop/orders.py:total", "api/shop/products.py:price") in calls
    assert ("web/src/app.tsx:App", "web/src/cart.ts:addToCart") in calls
    assert ("svc/orders/orders/core.py:place", "svc/orders/orders/core.py:check") in calls


def test_an_api_call_links_to_the_route_another_repository_serves(built: Built) -> None:
    """The single build links --frontend calls to --repo routes; with [[repos]] any repository's routes count."""
    links = [
        (built.graph.get_node(e.source_id), built.graph.get_node(e.target_id))
        for e in built.graph.iter_edges()
        if e.type == EdgeType.CALLS_ENDPOINT
    ]
    assert [(c.file_path, _repo(c), r.id, _repo(r)) for c, r in links if c and r] == [
        ("web/packages/app/src/api/orders.ts", "web", "endpoint:GET:/v1/orders", "api")
    ]


def test_an_api_call_id_carries_its_mount(built: Built) -> None:
    calls = [n.id for n in built.graph.iter_nodes() if n.kind == NodeKind.API_CALL]
    assert calls == ["apicall:GET:/v1/orders:web/packages/app/src/api/orders.ts:4:10"]


def test_every_file_and_function_is_stamped_with_its_repository(built: Built) -> None:
    owner = {"api/": "api", "web/": "web", "svc/orders/": "orders"}
    for n in built.graph.iter_nodes():
        if n.kind in (NodeKind.FILE, NodeKind.FUNCTION):
            assert _repo(n) == next(r for m, r in owner.items() if n.file_path.startswith(m)), n.id


def test_communities_take_the_repository_of_their_members(built: Built) -> None:
    """They are computed on the merged graph, after the merge stamped every node it moved."""
    communities = [n for n in built.graph.iter_nodes() if n.kind == NodeKind.COMMUNITY]
    assert communities and {_repo(n) for n in communities} <= {"api", "web", "orders", "shared"}
    assert all(_repo(n) for n in built.graph.iter_nodes())


def test_the_merged_graph_keeps_every_invariant(built: Built) -> None:
    assert check_invariants(built.graph) == []


def test_workspace_json_maps_graph_paths_back_to_repositories_and_files(built: Built) -> None:
    ws = Workspace.load_sidecar(built.out)
    assert ws is not None and ws.names == ("api", "web", "orders")
    assert ws.repo_of("svc/orders/orders/core.py") == "orders"
    assert ws.abs_path("web/src/app.tsx").resolve() == (built.ws / "web" / "src" / "app.tsx").resolve()


def test_the_manifest_path_filter_names_the_repositories(built: Built) -> None:
    """A single build's pattern fingerprint never equals it, so `build --incremental` of one repository over this
    graph falls back to a full build instead of patching paths it does not have."""
    manifest = json.loads((built.out / "manifest.json").read_text())
    assert manifest["path_filter"].startswith("repos:")


def test_db_repo_column_is_the_repository_name() -> None:
    from code_intel.db import _derive_repo

    assert _derive_repo("api/shop/x.py:f:Function", "Function", json.dumps({"repo": "api"})) == "api"


def test_db_repo_column_of_a_single_build_keeps_fe_and_be() -> None:
    from code_intel.db import _derive_repo

    assert _derive_repo("frontend/src/a.ts:f:Function", "Function", None) == "fe"
    assert _derive_repo("shop/x.py:f:Function", "Function", None) == "be"
    assert _derive_repo("frontend/src/a.ts:a.ts:File", "File", json.dumps({"repo": "fe"})) == "fe"


def test_incremental_with_several_repos_runs_a_full_build(tmp_path: Path) -> None:
    db = tmp_path / "out" / "graph.db"
    output = _build("--repo", str(_workspace(tmp_path / "ws")), "--db", str(db), "--incremental")
    assert "several repositories" in output
    assert (graph_dir(db) / "workspace.json").is_file()


def _callers(ws: Path, symbol: str) -> set[str]:
    res = CliRunner().invoke(cli, ["callers", f"{symbol}:Function", "--json", "--db", str(ws / ".code-intel" / "graph.db")])
    assert res.exit_code == 0, res.output
    return {row["name"] for row in json.loads(res.stdout)["callers"]}


@pytest.mark.parametrize("built", [False, True], ids=["by the first question", "by a build"])
@pytest.mark.parametrize(
    ("path", "old", "new", "symbol"),
    [
        ("api/shop/orders.py", "def total", "def sum_of", "api/shop/products.py:price"),
        ("web/src/app.tsx", "function App", "function Page", "web/src/cart.ts:addToCart"),
        ("mono/services/orders/orders/core.py", "def place", "def put", "svc/orders/orders/core.py:check"),
    ],
)
def test_a_question_finds_an_edit_in_any_of_the_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, old: str, new: str, symbol: str, built: bool
) -> None:
    """The folder that lists them is in no repository itself."""
    ws = _workspace(tmp_path / "ws")
    if built:
        _build("--repo", str(ws), "--db", str(ws / ".code-intel" / "graph.db"))
    assert _callers(ws, symbol) == {old.split()[1]}  # the first question builds the first graph
    file = ws / path
    file.write_text(file.read_text().replace(old, new))
    assert _callers(ws, symbol) == {new.split()[1]}
    subprocess.run([*_G, "commit", "-qam", "edit"], cwd=file.parent, check=True)
    assert _callers(ws, symbol) == {new.split()[1]}
    if built:
        db, fresh = ws / ".code-intel" / "graph.db", tmp_path / "fresh" / "graph.db"
        assert "nothing to build" in _build("--repo", str(ws), "--db", str(db), "--incremental")
        _build("--repo", str(ws), "--db", str(fresh))
        assert stored_db_diff(db, fresh) == ""

    def refuse(*args: object) -> None:
        raise AssertionError("nothing to build")

    monkeypatch.setattr("code_intel.cli._build_into", refuse)
    assert _callers(ws, symbol) == {new.split()[1]}


def test_frontend_flag_with_several_repos_is_refused(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws")
    assert "[[repos]]" in _build_fails(ws, tmp_path, "--frontend", str(ws / "web"))


def test_an_unknown_language_in_a_repos_entry_is_an_error(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws")
    (ws / ".code-intel.toml").write_text(_TOML.replace('path = "api"\n', 'path = "api"\nlanguages = ["cobol"]\n'))
    assert "[[repos]] api: unknown language(s) cobol" in _build_fails(ws, tmp_path)


def test_a_repository_outside_git_is_an_error(tmp_path: Path) -> None:
    """Files are listed with `git ls-files`, so a plain folder has none to list."""
    ws = _workspace(tmp_path / "ws")
    (ws / "plain").mkdir()
    (ws / "plain" / "x.py").write_text("def f():\n    return 1\n")
    (ws / ".code-intel.toml").write_text(_TOML + '\n[[repos]]\nname = "plain"\npath = "plain"\n')
    assert "[[repos]] plain: " in _build_fails(ws, tmp_path)


# A type, what it is asked for by, and a call of it: what a language has to know of the whole repository. AA and BB are names of files.
_EACH_LANGUAGE = {
    "go": {
        "go.mod": "module ex.com/shop\n\ngo 1.22\n",
        "AA.go": "package shop\n\ntype Priced interface{ Price() int }\n\ntype Item struct{ N int }\n\nfunc (i Item) Price() int { return i.N }\n",
        "BB.go": "package shop\n\nfunc total(p Priced) int { return p.Price() }\n\nfunc Run() int { return total(Item{N: 1}) }\n",
    },
    "text": {"AA.md": "any text\n"},
    "ts": {
        "AA.ts": "export interface Priced { price(): number }\nexport class Item implements Priced { price() { return 1 } }\n",
        "BB.ts": "import { Item } from './AA'\nexport function run() { return new Item().price() }\n",
    },
    "py": {
        "shop/__init__.py": "",
        "shop/AA.py": "class Priced:\n    def price(self):\n        return 0\n\n\nclass Item(Priced):\n    def price(self):\n        return 1\n",
        "shop/BB.py": "from shop.AA import Item\n\n\ndef run():\n    return Item().price()\n",
    },
    "rust": {
        "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub mod AA;\npub mod BB;\n",
        "src/AA.rs": "pub trait Priced { fn price(&self) -> i32; }\npub struct Item;\nimpl Priced for Item { fn price(&self) -> i32 { 1 } }\n",
        "src/BB.rs": "use crate::AA::{Item, Priced};\npub fn total(p: &dyn Priced) -> i32 { p.price() }\npub fn run() -> i32 { total(&Item) }\n",
    },
    "java": {
        "AA/Priced.java": "package AA;\npublic interface Priced { int price(); }\n",
        "AA/Item.java": "package AA;\npublic class Item implements Priced {\n  public int price() { return 1; }\n"
        "  static int total(Priced p) { return p.price(); }\n  static int run() { return total(new Item()); }\n}\n",
    },
    "c": {
        "AA.h": "int price(int n);\n",
        "AA.c": '#include "AA.h"\nint price(int n) { return n; }\n',
        "BB.c": '#include "AA.h"\nint run(void) { return price(1); }\n',
    },
}  # fmt: skip


def _under(graph: KnowledgeGraph, mount: str) -> tuple[set[tuple[str, NodeKind]], set[tuple[str, str, str]]]:
    """(the symbols of a repository, its links); not the groups, which are made of the whole graph."""
    nodes = {(n.id, n.kind) for n in graph.iter_nodes() if (n.file_path or "").startswith(mount)}
    links = {(e.source_id, e.type, e.target_id) for e in graph.iter_edges() if e.source_id.startswith(mount)}
    return nodes, {link for link in links if link[1] != EdgeType.MEMBER_OF}


def test_what_a_language_knows_of_one_repository_stays_out_of_the_next(tmp_path: Path) -> None:
    """Each language has two repositories whose files have other names. Whichever of them comes first, which nothing can have come before for its
    language, both are what they are in the other order."""
    said = {"one": ("cart", "main"), "two": ("shelf", "start")}
    built = {}
    for order in (("one", "two"), ("two", "one")):
        ws, names = tmp_path / order[0], [f"{which}-{language}" for which in order for language in _EACH_LANGUAGE]
        for name in names:
            which, _, language = name.partition("-")
            a, b = said[which]
            files = {path: text.replace("AA", a).replace("BB", b) for path, text in _EACH_LANGUAGE[language].items()}
            _git_repo(ws / name, {path.replace("AA", a).replace("BB", b): text for path, text in files.items()})
        (ws / ".code-intel.toml").write_text("".join(f'[[repos]]\nname = "{name}"\npath = "{name}"\n\n' for name in names))
        _build("--repo", str(ws), "--db", str(ws / "out" / "graph.db"))
        graph = load_graph(ws / "out")
        built[order[0]] = {name: _under(graph, f"{name}/") for name in sorted(names)}
    assert built["one"] == built["two"]
    without_a_call = [name for name, (_, links) in built["one"].items() if not any(kind == EdgeType.CALLS for _, kind, _ in links)]
    assert without_a_call == ["one-text", "two-text"]  # else a language says nothing here


def test_a_top_level_frontend_folder_keeps_its_python_and_its_ts_apart(tmp_path: Path) -> None:
    """TS/JS is built alone before it joins the other languages, so a real frontend/ folder is just a folder."""
    ws = _workspace(tmp_path / "ws")
    _git_repo(ws / "full", {"frontend/src/a.ts": "export function a() {\n  return 1;\n}\n", "frontend/b.py": "def b():\n    return 2\n"})
    (ws / ".code-intel.toml").write_text(_TOML + '\n[[repos]]\nname = "full"\npath = "full"\n')
    db = tmp_path / "out" / "graph.db"
    _build("--repo", str(ws), "--db", str(db))
    functions = {n.id for n in load_graph(db.parent).iter_nodes() if n.kind == NodeKind.FUNCTION}
    assert {"full/frontend/src/a.ts:a:Function", "full/frontend/b.py:b:Function"} <= functions


def test_coupling_paths_are_relative_to_a_sub_folder_repository(tmp_path: Path) -> None:
    from pipeline.coupling import _parse_git_log

    _git_repo(tmp_path / "mono", _REPOS["mono"])
    commits = _parse_git_log(tmp_path / "mono" / "services" / "orders", 10)
    assert {f for c in commits for f in c.files} == {"orders/__init__.py", "orders/core.py"}


# -- WorkspaceGraph: moving one repository's graph under its mount ---------------------------------------------------


def _ts_repo() -> tuple[KnowledgeGraph, SymbolTable]:
    """A TS repository as a single build lays it out: everything under frontend/, plus a route and an external call."""
    g, st = KnowledgeGraph(), SymbolTable()
    for path in ("frontend", "frontend/src"):
        g.add_node(Node(id=f"{path}:{Path(path).name}:Folder", name=Path(path).name, kind=NodeKind.FOLDER, file_path=path))
    g.add_node(Node(id="frontend/src/a.ts:a.ts:File", name="a.ts", kind=NodeKind.FILE, file_path="frontend/src/a.ts"))
    fn = Node(
        id="frontend/src/a.ts:go:Function",
        name="go",
        kind=NodeKind.FUNCTION,
        file_path="frontend/src/a.ts",
        qualified_name="frontend/src/a.ts:go",
    )
    g.add_node(fn)
    st.add(fn)
    g.add_node(Node(id="endpoint:GET:/health", name="GET /health", kind=NodeKind.ENDPOINT, file_path=""))
    g.add_edge(Edge("frontend:frontend:Folder", "frontend/src:src:Folder", EdgeType.CONTAINS))
    g.add_edge(Edge("frontend/src:src:Folder", "frontend/src/a.ts:a.ts:File", EdgeType.CONTAINS))
    g.add_edge(Edge("frontend/src/a.ts:a.ts:File", fn.id, EdgeType.DEFINES))
    g.add_edge(Edge(fn.id, "<external>:fetch", EdgeType.CALLS))
    g.add_edge(Edge(fn.id, "endpoint:GET:/health", EdgeType.CALLS_ENDPOINT))
    return g, st


@pytest.fixture()
def two_ts_repos() -> WorkspaceGraph:
    merged = WorkspaceGraph()
    for name, mount in (("web", "web/"), ("admin", "apps/admin/")):
        g, st = _ts_repo()
        merged.add(RepoGraph(name, mount, g, st, ts_under_frontend=True))
    return merged


def _edges(g: KnowledgeGraph) -> set[tuple[str, str, EdgeType]]:
    return {(e.source_id, e.target_id, e.type) for e in g.iter_edges()}


def test_paths_and_path_ids_move_to_the_mount(two_ts_repos: WorkspaceGraph) -> None:
    ids = {n.id for n in two_ts_repos.graph.iter_nodes()}
    assert {"web/src/a.ts:go:Function", "apps/admin/src/a.ts:go:Function"} <= ids
    assert not any(i.startswith("frontend") for i in ids)
    fn = two_ts_repos.graph.get_node("web/src/a.ts:go:Function")
    assert fn is not None and fn.qualified_name == "web/src/a.ts:go"


def test_a_scheme_id_two_repositories_have_is_one_node_marked_shared(two_ts_repos: WorkspaceGraph) -> None:
    route = two_ts_repos.graph.get_node("endpoint:GET:/health")
    assert route is not None and _repo(route) == "shared"
    assert sum(1 for e in two_ts_repos.graph.iter_edges() if e.type == EdgeType.CALLS_ENDPOINT) == 2


def test_an_edge_to_a_scheme_id_keeps_its_target(two_ts_repos: WorkspaceGraph) -> None:
    assert ("web/src/a.ts:go:Function", "<external>:fetch", EdgeType.CALLS) in _edges(two_ts_repos.graph)


def test_a_folder_holding_two_mounts_is_one_shared_node_with_one_edge_per_child() -> None:
    merged = WorkspaceGraph()
    for name in ("a", "b"):
        g, st = _ts_repo()
        merged.add(RepoGraph(name, f"svc/{name}/", g, st, ts_under_frontend=True))
    svc = merged.graph.get_node("svc:svc:Folder")
    assert svc is not None and _repo(svc) == "shared"
    children = sorted(e.target_id for e in merged.graph.iter_edges() if e.source_id == svc.id)
    assert children == ["svc/a:a:Folder", "svc/b:b:Folder"]


def test_mount_folders_give_every_nested_path_a_parent(two_ts_repos: WorkspaceGraph) -> None:
    edges = _edges(two_ts_repos.graph)
    assert ("web:web:Folder", "web/src:src:Folder", EdgeType.CONTAINS) in edges
    assert ("apps:apps:Folder", "apps/admin:admin:Folder", EdgeType.CONTAINS) in edges
    assert [v for v in check_invariants(two_ts_repos.graph) if v.check == "nested_paths_have_folder_parent"] == []


def test_symbols_follow_their_nodes_to_the_mount(two_ts_repos: WorkspaceGraph) -> None:
    assert two_ts_repos.symtab.get("apps/admin/src/a.ts:go") is not None


def test_at_the_root_mount_the_ts_root_folder_and_its_edges_disappear() -> None:
    g, st = _ts_repo()
    merged = WorkspaceGraph()
    merged.add(RepoGraph("one", "", g, st, ts_under_frontend=True))
    assert merged.graph.get_node("src:src:Folder") is not None and merged.graph.get_node("frontend:frontend:Folder") is None
    assert not any("frontend" in (e.source_id + e.target_id) for e in merged.graph.iter_edges())


def test_merge_keeps_a_function_that_calls_itself() -> None:
    """Recursion is a CALLS edge from a node to itself. The merge drops a self-edge only when the move folded two
    different nodes into one (the TS root folder into the mount); a 15-edge gap on go-chi found the earlier rule."""
    g = KnowledgeGraph()
    walk = Node(id="tree.go:walk:Function", name="walk", kind=NodeKind.FUNCTION, file_path="tree.go")
    g.add_node(Node(id="tree.go:tree.go:File", name="tree.go", kind=NodeKind.FILE, file_path="tree.go"))
    g.add_node(walk)
    g.add_edge(Edge(source_id=walk.id, target_id=walk.id, type=EdgeType.CALLS))
    merged = WorkspaceGraph()
    merged.add(RepoGraph("router", "router/", g, SymbolTable()))
    assert [(e.source_id, e.target_id) for e in merged.graph.iter_edges() if e.type == EdgeType.CALLS] == [
        ("router/tree.go:walk:Function", "router/tree.go:walk:Function")
    ]


@pytest.mark.parametrize(
    ("mount", "ts_under_frontend", "path", "expected"),
    [
        ("", True, "frontend/src/cart.ts", "src/cart.ts:save:Function"),  # TS/JS to its real paths
        ("store/", False, "src/cart.ts", "store/src/cart.ts:save:Function"),  # a repository under its mount
        ("shop/", True, "frontend/src/cart.ts", "shop/src/cart.ts:save:Function"),  # both
    ],
)
def test_a_use_moves_with_the_node_it_names_declared_before_or_after(mount: str, ts_under_frontend: bool, path: str, expected: str) -> None:
    """A plug-in's ``dead_code_refs`` (decision 0060) name nodes by id, so they move with them. The user is declared
    before the function it uses, so the move must know every id first."""
    g = KnowledgeGraph()
    user = Node(
        id=f"{path}:cart:Function",
        name="cart",
        kind=NodeKind.FUNCTION,
        file_path=path,
        metadata={"dead_code_refs": [f"{path}:save:Function"], "nested_in": f"{path}:save:Function"},
    )
    g.add_node(user)
    g.add_node(Node(id=f"{path}:save:Function", name="save", kind=NodeKind.FUNCTION, file_path=path))
    merged = WorkspaceGraph()
    merged.add(RepoGraph("shop", mount, g, SymbolTable(), ts_under_frontend=ts_under_frontend))
    moved_user = merged.graph.get_node(expected.replace(":save:", ":cart:"))
    assert moved_user is not None and moved_user.metadata is not None
    assert (moved_user.metadata["dead_code_refs"], moved_user.metadata["nested_in"]) == ([expected], expected)
