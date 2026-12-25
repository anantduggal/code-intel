"""A refresh re-checks every file that imports an edited file (the cascade) and first drops what those files'
nodes point at. A route belongs to its handler's file, so a cascade file's routes must be found again: a comment
edit in a module the handler imports leaves the graph as a full build of the same tree leaves it."""

from collections.abc import Callable
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.differential import Repo, run_replay

WEB = {
    "shop/web/__init__.py": "",
    "shop/web/greet.py": "def greeting() -> str:\n    return 'hello'\n",
    "shop/web/setup.py": (
        "from fastapi import APIRouter\n\n"
        "from shop.web.greet import greeting\n\n"
        "router = APIRouter()\n\n\n"
        '@router.get("/setup")\n'
        "def setup() -> str:\n"
        "    return greeting()\n"
    ),
}
ROUTE = ("endpoint:GET:/setup", "shop/web/setup.py:setup:Function")


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def test_a_route_whose_handler_imports_the_edited_module_survives_the_refresh(tmp_path: Path) -> None:
    comment = {"shop/web/greet.py": WEB["shop/web/greet.py"] + "# the greeting is fixed\n"}
    steps = run_replay(tmp_path, [("routes", _writer(WEB)), ("comment", _writer(comment))])
    last = steps[-1]
    assert last.incremental_path_taken
    routes = {e.source_id: e.target_id for e in last.incremental.get_edges(edge_type=EdgeType.ROUTES_TO)}
    assert routes.get(ROUTE[0]) == ROUTE[1]
    for step in steps:
        lost = {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "ROUTES_TO"}
        assert not lost, (step.name, lost)


ADMIN = {
    "shop/__init__.py": "",
    "shop/routers.py": (
        "from fastapi import APIRouter\n\n\nclass Admin(APIRouter):\n"
        "    def __init__(self, prefix: str = '/admin') -> None:\n        super().__init__(prefix=prefix)\n"
    ),
    "shop/debug.py": "from shop.routers import Admin\n\nrouter = Admin()\n\n\n@router.get('/log')\ndef log() -> list[str]:\n    return []\n",
    "shop/views.py": "def add_health(app) -> None:\n    @app.get('/health')\n    def health() -> str:\n        return 'ok'\n",
    "shop/main.py": (
        "from fastapi import FastAPI\n\nfrom shop import debug\nfrom shop.views import add_health\n\n"
        "app = FastAPI()\napp.include_router(debug.router)\nadd_health(app)\n"
    ),
}


def test_a_route_follows_the_class_of_its_router_and_the_call_that_gives_an_app(tmp_path: Path) -> None:
    """Both stand in another file than the route, and the update reads only what changed."""
    steps = run_replay(
        tmp_path,
        [
            ("routes", _writer(ADMIN)),
            ("the class", _writer({"shop/routers.py": ADMIN["shop/routers.py"].replace("'/admin'", "'/staff'")})),
            ("the call", _writer({"shop/main.py": ADMIN["shop/main.py"].replace("add_health(app)", "add_health(object())")})),
        ],
    )
    found = [
        {
            (n.metadata or {})["route_path"]: bool((n.metadata or {}).get("prefix_dynamic"))
            for n in s.incremental.iter_nodes()
            if n.kind == NodeKind.ENDPOINT
        }
        for s in steps[1:]
    ]
    assert found == [{"/staff/log": False, "/health": False}, {"/staff/log": False, "/health": True}]
    for step in steps:
        assert not {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "ROUTES_TO"}, step.name
