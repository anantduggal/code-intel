"""A route's path can be set in another file: a router mounted with a prefix (FastAPI ``include_router``, Flask
``register_blueprint``). A refresh that edits only the mounting file moves routes declared elsewhere, and the tests
that request them, exactly as a full build of the same tree does."""

from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, StepResult, run_replay

ITEMS = 'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get("/list")\ndef list_items() -> list[str]:\n    return []\n'
ORDERS = 'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.post("/new")\ndef new_order() -> dict:\n    return {}\n'
VIEWS = 'from flask import Blueprint\n\nbp = Blueprint("api", __name__)\n\n\n@bp.route("/ping")\ndef ping() -> str:\n    return "pong"\n'
LIST, NEW, PING = (
    "webapp/routers/items.py:list_items:Function",
    "webapp/routers/orders.py:new_order:Function",
    "flaskapp/views.py:ping:Function",
)
TEST = "tests/test_items.py:test_list:Function"


def _main(prefix: str, *, orders: bool = False) -> str:
    mounts = f'app.include_router(items.router, prefix="{prefix}")\n'
    mounts += 'app.include_router(orders.router, prefix="/orders")\n' if orders else ""
    return "from fastapi import FastAPI\n\nfrom webapp.routers import items, orders\n\napp = FastAPI()\n" + mounts


def _test(path: str) -> str:
    return (
        "from fastapi.testclient import TestClient\n\nfrom webapp.main import app\n\nclient = TestClient(app)\n\n\n"
        f'def test_list() -> None:\n    assert client.get("{path}").status_code == 200\n'
    )


def _flask(prefix: str) -> str:
    return f'from flask import Flask\n\nfrom flaskapp.views import bp\n\napp = Flask(__name__)\napp.register_blueprint(bp, url_prefix="{prefix}")\n'


def _writes(files: dict[str, str]) -> Callable[[Repo], None]:
    def apply(repo: Repo) -> None:
        for rel, text in files.items():
            repo.write(rel, text)

    return apply


STEPS = [
    (
        "setup",
        _writes(
            {
                "webapp/__init__.py": "",
                "webapp/routers/__init__.py": "",
                "webapp/routers/items.py": ITEMS,
                "webapp/routers/orders.py": ORDERS,
                "webapp/main.py": _main("/items"),
                "tests/__init__.py": "",
                "tests/test_items.py": _test("/items/list"),
                "flaskapp/__init__.py": "",
                "flaskapp/views.py": VIEWS,
                "flaskapp/app.py": _flask("/api"),
            }
        ),
    ),
    ("prefix", _writes({"webapp/main.py": _main("/goods")})),
    ("test_follows", _writes({"tests/test_items.py": _test("/goods/list")})),
    ("mount", _writes({"webapp/main.py": _main("/goods", orders=True)})),
    ("unmount", _writes({"webapp/main.py": _main("/goods")})),
    ("blueprint", _writes({"flaskapp/app.py": _flask("/v2")})),
]


@pytest.fixture(scope="module")
def replay(tmp_path_factory: pytest.TempPathFactory) -> dict[str, StepResult]:
    return {step.name: step for step in run_replay(Path(tmp_path_factory.mktemp("mounts")), STEPS)}


def _pairs(graph: KnowledgeGraph) -> set[tuple[str, str]]:
    return {(e.source_id, e.target_id) for e in graph.get_edges(EdgeType.ROUTES_TO)}


def _routes(step: StepResult) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """(the refresh's ROUTES_TO pairs, the full build's)."""
    return _pairs(step.incremental), _pairs(step.full)


def _reaches(graph: KnowledgeGraph) -> bool:
    return any(e.target_id == LIST for e in graph.get_edges(EdgeType.CALLS, source_id=TEST))


def _test_reaches(step: StepResult) -> tuple[bool, bool]:
    """Whether the test reaches the handler, in the refresh and in the full build."""
    return _reaches(step.incremental), _reaches(step.full)


def test_a_prefix_changed_where_the_router_is_mounted_moves_its_routes(replay: dict[str, StepResult]) -> None:
    refreshed, full = _routes(replay["prefix"])
    assert ("endpoint:GET:/goods/list", LIST) in full
    assert refreshed == full


def test_a_router_mounted_by_the_edited_file_gets_its_prefix(replay: dict[str, StepResult]) -> None:
    refreshed, full = _routes(replay["mount"])
    assert ("endpoint:POST:/orders/new", NEW) in full
    assert refreshed == full


def test_an_unmounted_router_loses_the_prefix(replay: dict[str, StepResult]) -> None:
    refreshed, full = _routes(replay["unmount"])
    assert ("endpoint:POST:/new", NEW) in full
    assert refreshed == full


def test_a_blueprint_prefix_set_where_it_is_registered_moves_its_routes(replay: dict[str, StepResult]) -> None:
    refreshed, full = _routes(replay["blueprint"])
    assert ("endpoint:GET:/v2/ping", PING) in full
    assert refreshed == full


def test_a_test_reaches_the_handler_only_at_the_path_the_mount_gives(replay: dict[str, StepResult]) -> None:
    assert _test_reaches(replay["prefix"]) == (False, False)  # the test still requests the old path
    assert _test_reaches(replay["test_follows"]) == (True, True)


def test_every_refresh_equals_a_full_build_on_every_stored_column(replay: dict[str, StepResult]) -> None:
    for name, step in replay.items():
        assert name == "setup" or step.incremental_path_taken, name
        assert step.strict == [], (name, step.strict)
        assert step.db_diff == "", name
