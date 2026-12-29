"""``build --repo R`` builds every language R holds, TS/JS included, at its real paths.

The TS stages build TS/JS under ``frontend/`` (the layout of the deprecated ``--frontend``); a repository's own TS/JS
is built there alone, then joins its other languages at its real paths (``pipeline.ts_real_paths``).
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.models import Edge, Node
from pipeline.scan import _listed
from pipeline.ts_real_paths import ts_alone

_G = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]

_WIDGETS = {  # TS/JS only
    "package.json": '{"name": "widgets", "private": true}\n',
    "src/cart.ts": "export function addToCart(id: string): string {\n  return id;\n}\n",
    "src/app.tsx": 'import { addToCart } from "./cart";\n\nexport function App() {\n  addToCart("x");\n  return null;\n}\n',
    "lib/util.js": "function twice(n) {\n  return n * 2;\n}\n\nmodule.exports = { twice };\n",
}

_SHOP = {  # Python routes, a TS client of them, and a real top-level frontend/ folder holding both languages
    "shop/__init__.py": "",
    "shop/routes.py": 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/v1/orders")\ndef list_orders():\n    return []\n',
    "packages/app/src/api/orders.ts": 'import axios from "axios";\n\nexport function listOrders() {\n  return axios.get("/v1/orders");\n}\n',
    "frontend/checkout.ts": "export function pay(): number {\n  return 2;\n}\n",
    "frontend/tools.py": "def price():\n    return 1\n",
}


def _git_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run([*_G, *args], cwd=root, check=True)
    return root


def _build(repo: Path, db: Path, *args: str) -> tuple[KnowledgeGraph, str]:
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), *args])
    assert res.exit_code == 0, res.output
    return load_graph(db.parent), res.output


def _ids(g: KnowledgeGraph, kind: NodeKind) -> set[str]:
    return {n.id for n in g.iter_nodes() if n.kind == kind}


def _calls(g: KnowledgeGraph) -> set[tuple[str, str]]:
    return {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == EdgeType.CALLS}


@pytest.fixture(scope="module")
def widgets(tmp_path_factory: pytest.TempPathFactory) -> KnowledgeGraph:
    repo = _git_repo(tmp_path_factory.mktemp("widgets"), _WIDGETS)
    return _build(repo, tmp_path_factory.mktemp("out") / "graph.db")[0]


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> KnowledgeGraph:
    repo = _git_repo(tmp_path_factory.mktemp("shop"), _SHOP)
    return _build(repo, tmp_path_factory.mktemp("out") / "graph.db")[0]


def test_a_ts_repository_is_built_at_its_real_paths(widgets: KnowledgeGraph) -> None:
    assert {"src/cart.ts:addToCart:Function", "src/app.tsx:App:Function", "lib/util.js:twice:Function"} <= _ids(widgets, NodeKind.FUNCTION)
    assert not any(n.file_path.startswith("frontend") for n in widgets.iter_nodes() if n.file_path)


def test_ts_calls_resolve_at_real_paths(widgets: KnowledgeGraph) -> None:
    assert ("src/app.tsx:App:Function", "src/cart.ts:addToCart:Function") in _calls(widgets)


def test_one_folder_holds_the_ts_files_and_the_rest(widgets: KnowledgeGraph) -> None:
    """The full walk and the TS walk both make src/; the join keeps one node with one edge per child."""
    contains = [e for e in widgets.iter_edges() if e.type == EdgeType.CONTAINS and e.source_id == "src:src:Folder"]
    assert sorted(e.target_id for e in contains) == ["src/app.tsx:app.tsx:File", "src/cart.ts:cart.ts:File"]


def test_python_and_ts_of_one_repository_are_both_built(shop: KnowledgeGraph) -> None:
    functions = _ids(shop, NodeKind.FUNCTION)
    assert {"shop/routes.py:list_orders:Function", "packages/app/src/api/orders.ts:listOrders:Function"} <= functions


def test_a_real_frontend_folder_keeps_its_python_and_its_ts_apart(shop: KnowledgeGraph) -> None:
    assert {"frontend/tools.py:price:Function", "frontend/checkout.ts:pay:Function"} <= _ids(shop, NodeKind.FUNCTION)


def test_removing_a_ts_target_removes_incoming_edges_from_other_languages() -> None:
    graph = KnowledgeGraph()
    field = "frontend/settings.ts:Settings.options:Field"
    reader = "frontend/tools.py:read:Function"
    graph.add_node(Node(id=field, file_path="frontend/settings.ts", name="options", kind=NodeKind.FIELD))
    graph.add_node(Node(id=reader, file_path="frontend/tools.py", name="read", kind=NodeKind.FUNCTION))
    graph.add_edge(Edge(source_id=reader, target_id=field, type=EdgeType.REFERENCES))

    view = ts_alone(graph)
    assert view.get_node(field) is not None
    assert view.get_node(reader) is None
    view.remove_nodes({field})
    assert view.remove_edges_for_targets({field}) == 1
    assert graph.get_node(field) is None
    assert not graph.get_edges(source_id=reader)


def test_a_mounted_frontend_does_not_trace_python_as_typescript(tmp_path: Path) -> None:
    files = {
        "frontend/server.py": "def encode():\n    return 1\n\n\ndef items():\n    return encode()\n",
        "frontend/pay": "#!/usr/bin/env node\nfunction bill() { return 1 }\nexport function pay() { return bill() }\n",
    }
    repo = _git_repo(tmp_path / "shop", files)
    graph, _ = _build(repo, tmp_path / "out" / "graph.db", "--frontend", str(repo / "frontend"))
    encode = "frontend/server.py:encode:Function"
    assert {source for source, target in _calls(graph) if target == encode} == {"frontend/server.py:items:Function"}
    node = graph.get_node(encode)
    assert node is not None and (node.metadata or {}).get("dead_status") == "dead"
    assert ("frontend/pay:pay:Function", "frontend/pay:bill:Function") in _calls(graph)


def test_an_api_call_links_to_the_route_and_sits_at_its_real_path(shop: KnowledgeGraph) -> None:
    calls = [n for n in shop.iter_nodes() if n.kind == NodeKind.API_CALL]
    assert [n.file_path for n in calls] == ["packages/app/src/api/orders.ts"]
    linked = {e.target_id for e in shop.iter_edges() if e.type == EdgeType.CALLS_ENDPOINT and e.source_id == calls[0].id}
    assert linked and all(t.startswith("endpoint:GET:/v1/orders") for t in linked)


def _texts(note: object, key: str = "") -> Iterator[tuple[str, str]]:
    """Each text in what a symbol or a link says of itself, with the first key above it."""
    if isinstance(note, str):
        yield key, note
    elif isinstance(note, dict):
        for name, held in note.items():
            yield from _texts(name, key or name)
            yield from _texts(held, key or name)
    elif isinstance(note, list | tuple):
        for held in note:
            yield from _texts(held, key)


def _names_a_symbol(text: str) -> bool:
    """``src/bus.ts:bus.on:Function``, and not the place of a call, ``98:14:src/bus.ts:..``."""
    return text.count(":") > 1 and text.rpartition(":")[2] in set(NodeKind) and not text.partition(":")[0].isdigit()


@pytest.mark.parametrize(
    "repos", [[""], ["frontend/"], ["web", "admin"]], ids=["one repository", "in a folder frontend", "two repositories"]
)
def test_a_note_that_names_a_symbol_finds_it(tmp_path: Path, repos: list[str]) -> None:
    """The symbols of TS/JS move after they are built, those of several repositories do, and each note that has the id of one moves with it."""
    files = {
        "src/bus.ts": "import { one, two } from './run'\nbus.on('done', { before: () => one(), after: () => two() })\n",
        "src/run.ts": "export function one() {\n  function inner() {}\n  return inner()\n}\nexport const two = () => 2\n",
        "src/all.ts": "export * from './run'\n",
        "src/api.ts": "export class Api {\n  base = '/api'\n  get(path: string) { return fetch(this.base + path) }\n}\n"
        "export class Two extends Api {\n  get(path: string) { return fetch('/v2' + path) }\n}\n",
        "src/page.ts": "import { Two } from './api'\nimport * as all from './all'\nexport const page = () => [new Two().get('/items'), all]\n",
    }
    if len(repos) == 1:
        _git_repo(tmp_path / "ws", {repos[0] + path: text for path, text in files.items()})
    else:
        for name in repos:
            _git_repo(tmp_path / "ws" / name, files)
        (tmp_path / "ws/.code-intel.toml").write_text("".join(f'[[repos]]\nname = "{name}"\npath = "{name}"\n\n' for name in repos))
    g, _ = _build(tmp_path / "ws", tmp_path / "out" / "graph.db")
    ids = {n.id for n in g.iter_nodes()}
    said = [each for held in (*g.iter_nodes(), *g.iter_edges()) for each in _texts(held.metadata) if _names_a_symbol(each[1])]
    assert {"nested_in", "said_with", "dispatches", "owner"} <= {key for key, _ in said}
    assert all(
        "dead_code_refs" not in (n.metadata or {}) for n in g.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.endswith(".ts")
    )
    inside = {
        i.removeprefix(f"{name}/") for i in ids for name in repos if name
    }  # what sends requests is noted without its repository's folder
    assert not {(key, name) for key, name in said if name not in ids and not (key == "sends" and name in inside)}


def test_no_language_typescript_leaves_ts_out(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "widgets", _WIDGETS)
    g, _ = _build(repo, tmp_path / "out" / "graph.db", "--no-language", "typescript")
    assert not _ids(g, NodeKind.FUNCTION)


def test_the_repository_patterns_leave_its_ts_out_too(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "widgets", _WIDGETS)
    g, _ = _build(repo, tmp_path / "out" / "graph.db", "--exclude", "lib/**")
    assert "src/cart.ts:addToCart:Function" in _ids(g, NodeKind.FUNCTION)
    assert not any(n.file_path.startswith("lib/") for n in g.iter_nodes() if n.file_path)


def test_a_committed_bundle_is_no_ts_to_build(tmp_path: Path) -> None:
    """The TS walk leaves minified JS out, so a Python repository whose only JS is a committed bundle has no TS/JS to
    build and builds as before; a hand-written script beside it is TS/JS to build."""
    from pipeline.languages import load_plugins
    from pipeline.scan import build_scan_context
    from pipeline.ts_real_paths import ts_source

    body = ";".join(f"var a{i}=function(b){{return b+{i}}}" for i in range(80))
    repo = _git_repo(
        tmp_path / "shop",
        {"shop/cart.py": "def total():\n    return 1\n", "shop/static/assets/index-Z2AbOzqN.js": f"!function(){{{body}}}();\n"},
    )

    def real_paths() -> bool:
        return ts_source(repo, None, load_plugins(), set(), build_scan_context(repo))[0].real_paths

    assert not real_paths()
    g, _ = _build(repo, tmp_path / "out" / "graph.db")
    assert not [n.id for n in g.iter_nodes() if n.file_path and n.file_path.endswith(".js")]
    _git_repo(repo, {"shop/static/replay.js": "export function replay() {\n  return 1;\n}\n"})
    assert real_paths()


def test_the_same_symbols_and_calls_as_the_deprecated_layout(widgets: KnowledgeGraph, tmp_path: Path) -> None:
    """Decision 0053's comparison: ``--repo R`` builds the symbols (at the same lines) and the CALLS edges that
    ``--repo STUB --frontend R`` built, once ``frontend/`` is dropped from the workaround's paths."""
    repo = _git_repo(tmp_path / "widgets", _WIDGETS)
    stub = _git_repo(tmp_path / "stub", {"keep.py": ""})
    old = _build(stub, tmp_path / "out" / "graph.db", "--frontend", str(repo))[0]
    kinds = (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.COMPONENT)

    def symbols(g: KnowledgeGraph, prefix: str) -> set[tuple[str, str, int | None, int | None]]:
        return {(n.id.removeprefix(prefix), n.kind, n.start_line, n.end_line) for n in g.iter_nodes() if n.kind in kinds}

    assert symbols(old, "frontend/") == symbols(widgets, "")
    assert {(s.removeprefix("frontend/"), t.removeprefix("frontend/")) for s, t in _calls(old)} == _calls(widgets)
    assert ("src/app.tsx:App:Function", "src/cart.ts:addToCart:Function") in _calls(widgets)


def test_frontend_is_deprecated_and_keeps_its_layout(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "widgets", _WIDGETS)
    stub = _git_repo(tmp_path / "stub", {"keep.py": ""})
    g, output = _build(stub, tmp_path / "out" / "graph.db", "--frontend", str(repo))
    assert "--frontend is deprecated" in output
    assert "frontend/src/cart.ts:addToCart:Function" in _ids(g, NodeKind.FUNCTION)


def test_incremental_keeps_an_unchanged_graph_and_a_ts_change_equals_a_full_build(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "widgets", _WIDGETS)
    db = tmp_path / "out" / "graph.db"
    _build(repo, db)
    _, output = _build(repo, db, "--incremental", "--verbose")
    assert "Nothing changed since the last build" in output
    _commit(repo, "src/cart.ts", _WIDGETS["src/cart.ts"] + "\nexport function emptyCart(): void {}\n")
    g, output = _build(repo, db, "--incremental", "--verbose")
    assert "Incremental build complete" in output
    assert "src/cart.ts:emptyCart:Function" in _ids(g, NodeKind.FUNCTION)
    full, _ = _build(repo, tmp_path / "full" / "graph.db")
    assert _nodes_and_edges(g) == _nodes_and_edges(full)


def test_a_python_change_beside_ts_stays_incremental_and_equals_a_full_build(tmp_path: Path) -> None:
    """The incremental Python steps re-walk the TS/JS skeleton at real paths, so they keep it (they removed it)."""
    repo = _git_repo(tmp_path / "shop", _SHOP)
    db = tmp_path / "inc" / "graph.db"
    _build(repo, db)
    _commit(repo, "frontend/tools.py", _SHOP["frontend/tools.py"] + "\n\ndef tax():\n    return price()\n")
    inc, output = _build(repo, db, "--incremental", "--verbose")
    assert "Incremental build complete" in output
    full, _ = _build(repo, tmp_path / "full" / "graph.db")
    assert _nodes_and_edges(inc) == _nodes_and_edges(full)
    assert "frontend/checkout.ts:pay:Function" in _ids(inc, NodeKind.FUNCTION)


def test_incremental_after_leaving_ts_out_rebuilds_in_full(tmp_path: Path) -> None:
    """The manifest records that TS/JS was built at real paths; a build that leaves it out may not reuse that graph."""
    repo = _git_repo(tmp_path / "shop", _SHOP)
    db = tmp_path / "out" / "graph.db"
    _build(repo, db)
    _commit(repo, "shop/routes.py", _SHOP["shop/routes.py"] + "\n\ndef ping():\n    return 1\n")
    g, output = _build(repo, db, "--incremental", "--verbose", "--no-language", "typescript")
    assert "falling back to full build" in output
    assert not any(n.file_path.endswith(".ts") for n in g.iter_nodes() if n.file_path)


def test_an_excluded_file_is_counted_once(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "widgets", _WIDGETS)
    _, output = _build(repo, tmp_path / "out" / "graph.db", "--exclude", "lib/**")
    assert "Excluded 1 be file(s) by pattern: lib/** (1)" in output
    assert "fe file(s)" not in output


def test_ts_at_real_paths_is_the_repositorys_own_side(widgets: KnowledgeGraph) -> None:
    """The TS stages mark what they build `repo: fe` (the --frontend side); at real paths it is the repository's."""
    ts = [n for n in widgets.iter_nodes() if n.file_path.endswith((".ts", ".tsx", ".js"))]
    assert ts and not [n.id for n in ts if (n.metadata or {}).get("repo") == "fe"]


def test_an_incremental_build_with_nothing_to_do_lists_the_files_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The no-op path lists the files to compare them with what the last build read (decision 0154), and does not list
    them again to find whether the repository tracks TS/JS: each ``git ls-files`` is a good part of that path's time."""
    repo = _git_repo(tmp_path / "widgets", _WIDGETS)
    db = tmp_path / "out" / "graph.db"
    _build(repo, db)
    listed: list[Path] = []

    def counted(root: Path) -> tuple[list[str], frozenset[str]]:
        listed.append(root)
        return _listed(root)

    monkeypatch.setattr("pipeline.scan._listed", counted)
    _, out = _build(repo, db, "--incremental", "--verbose")
    assert "Nothing changed since the last build" in out
    assert len(listed) == 1


def test_an_edit_left_in_a_real_frontend_folder_is_read_again_once_reverted(tmp_path: Path) -> None:
    """The stored graph holds a build's uncommitted edits, and the next incremental build re-reads those files. Under a
    repository's own ``frontend/`` folder they are the repository's files, not a ``--frontend`` repository's."""
    repo = _git_repo(tmp_path / "shop", _SHOP)
    db = tmp_path / "out" / "graph.db"
    tools = repo / "frontend" / "tools.py"
    committed = tools.read_text()
    tools.write_text(committed + "\n\ndef discount():\n    return 0\n")
    dirty, _ = _build(repo, db)
    assert dirty.get_node("frontend/tools.py:discount:Function") is not None
    tools.write_text(committed)
    graph, out = _build(repo, db, "--incremental", "--verbose")
    assert "Incremental build complete" in out and "falling back" not in out
    assert graph.get_node("frontend/tools.py:discount:Function") is None


def test_review_snapshots_build_a_repositorys_ts_too(tmp_path: Path) -> None:
    """``code-intel review`` builds each side's graph with ``snapshot.build_graph``, which chooses its TS/JS as ``build
    --repo`` does: before, two TS files gave an empty base graph."""
    from code_intel.review.snapshot import build_graph

    repo = _git_repo(tmp_path / "pair", {"src/cart.ts": _WIDGETS["src/cart.ts"], "src/app.tsx": _WIDGETS["src/app.tsx"]})
    graph = build_graph(repo, ["src/cart.ts", "src/app.tsx"])
    assert ("src/app.tsx:App:Function", "src/cart.ts:addToCart:Function") in _calls(graph)


def test_framework_routes_are_found_at_real_paths(tmp_path: Path) -> None:
    """The Express plug-in reads a repository's own TS/JS with plain ``--repo``: the same routes and handlers as the
    workaround ``--repo SITE --frontend SITE``, at real paths, and the handlers stay alive."""
    import textwrap

    from code_intel.tests.test_frameworks_ts import EXPRESS, _routes

    repo = _git_repo(tmp_path / "site", {rel: textwrap.dedent(text).lstrip() for rel, text in EXPRESS.items()})
    real, _ = _build(repo, tmp_path / "real" / "graph.db")
    workaround, _ = _build(repo, tmp_path / "workaround" / "graph.db", "--frontend", str(repo))
    moved = {route: {h.removeprefix("frontend/") for h in handlers} for route, handlers in _routes(workaround).items()}
    assert _routes(real) == moved and real.get_node("src/handlers.ts:listOrders:Function") is not None
    handler = real.get_node("src/handlers.ts:getOrder:Function")
    assert handler is not None and (handler.metadata or {}).get("dead_status") == "alive"


def test_precise_overlays_run_once_on_the_joined_graph(tmp_path: Path) -> None:
    """``POST_CALLS`` overlays (precise mode) refine the whole language graph: TS/JS at its real paths with the rest,
    once, not each half on its own. They see the repository where its files are, at no ``frontend/`` mount: precise
    mode places an index by that mount."""
    from pipeline.build import POST_CALLS, RepoPlan

    seen: list[set[str]] = []
    mounts: list[set[tuple[Path, str]]] = []

    def overlay(graph: KnowledgeGraph, _symtab: object, plans: list[RepoPlan]) -> KnowledgeGraph:
        seen.append({n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE})
        mounts.append({(plan.ctx.root, plan.ctx.mount) for plan in plans})
        return graph

    repo = _git_repo(tmp_path / "shop", _SHOP)
    token = POST_CALLS.set((overlay,))
    try:
        _build(repo, tmp_path / "out" / "graph.db")
    finally:
        POST_CALLS.reset(token)
    assert len(seen) == 1 and {"shop/routes.py", "frontend/checkout.ts", "frontend/tools.py"} <= seen[0]
    assert mounts == [{(repo.resolve(), "")}]


def _commit(repo: Path, rel: str, text: str) -> None:
    (repo / rel).write_text(text)
    subprocess.run([*_G, "commit", "-q", "-am", f"edit {rel}"], cwd=repo, check=True)


def _nodes_and_edges(g: KnowledgeGraph) -> tuple[set[str], set[tuple[str, str, str]]]:
    """What a build answers with, without the global stages' numbering (communities, processes)."""
    derived = (NodeKind.COMMUNITY, NodeKind.PROCESS)
    nodes = {n.id for n in g.iter_nodes() if n.kind not in derived}
    edges = {(str(e.type), e.source_id, e.target_id) for e in g.iter_edges() if e.source_id in nodes and e.target_id in nodes}
    return nodes, edges
