"""An API call of the TypeScript links to the route it calls. An update that sees only the route change gives what a build
gives: the link goes with the route, and comes back with it."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.differential import Repo, load, stored_db_diff

ROUTE = 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/v1/{}")\ndef listed():\n    return []\n'
CLIENT = 'import axios from "axios"\n\nexport function list() {\n  return axios.get("/v1/items")\n}\n'


@pytest.mark.parametrize("layout", ["its own", "--frontend"])
def test_a_route_goes_and_comes_back(tmp_path: Path, layout: str) -> None:
    repo = Repo(tmp_path / "repo")
    pads = {f"shop/pad{n}.py": f"pad = {n}\n" for n in range(9)}
    files = {"shop/__init__.py": "", "shop/routes.py": ROUTE.format("items"), "packages/app/src/api/items.ts": CLIENT, **pads}
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")

    def links(name: str, *mode: str) -> tuple[list[bool], list[tuple[str, str, float]]]:
        db = tmp_path / name / "graph.db"
        side = ["--frontend", str(repo.path)] if layout == "--frontend" else []
        done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), *side, "--db", str(db), "--verbose", *mode])
        assert done.exit_code == 0 and "falling back" not in done.output, done.output
        graph = load(db)
        matched = [(node.metadata or {})["matched"] for node in graph.iter_nodes() if node.kind == NodeKind.API_CALL]
        return matched, [(e.source_id, e.target_id, e.confidence) for e in graph.get_edges(EdgeType.CALLS_ENDPOINT)]

    links("kept")
    for number, (path, found) in enumerate([("things", False), ("items", True)]):
        repo.write("shop/routes.py", ROUTE.format(path) + f"# {number}\n")
        repo.commit(path)
        updated, fresh = links("kept", "--incremental"), links(f"fresh{number}")
        assert fresh[0] == [found]
        assert len(fresh[1]) == found
        assert updated == fresh


def test_a_function_that_asks_one_route_several_times(tmp_path: Path) -> None:
    """Its one link to the handler names the first of the places, after an update as well, when the graph comes from the database."""
    repo = Repo(tmp_path / "repo")
    asks = '  await axios.get("/v1/items")\n'
    twice = 'import axios from "axios"\n\nexport async function poll() {\n' + "\n" * 5 + asks + "\n\n" + asks + "}\n"
    pads = {f"shop/pad{n}.py": f"pad = {n}\n" for n in range(9)}
    for path, text in {"shop/routes.py": ROUTE.format("items"), "web/poll.ts": twice, **pads}.items():
        repo.write(path, text)
    repo.commit("base")

    def build(name: str, *mode: str) -> Path:
        done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / name / "graph.db"), "--verbose", *mode])
        assert done.exit_code == 0 and "falling back" not in done.output, done.output
        return tmp_path / name / "graph.db"

    build("kept")
    repo.write("shop/pad0.py", "pad = 10\n")
    updated, fresh = build("kept", "--incremental"), build("fresh")
    lines = [
        [e.metadata["call_line"] for e in load(db).get_edges(EdgeType.CALLS) if e.target_id == "shop/routes.py:listed:Function"]
        for db in (updated, fresh)
    ]
    assert lines == [[9], [9]]
    assert not stored_db_diff(updated, fresh)
