"""A handler the framework routes to is an entry point whether or not a decorator says so: a Starlette ``Route``
object, a URLconf entry or ``add_api_route`` names it from another file. Its graph callers say nothing about who calls
it, so the review says so, and a unit review shows the routes that run it as its callers."""

from __future__ import annotations

import pytest

from code_intel.review.checks import entry_point
from code_intel.review.engine import review
from code_intel.review.unit_review import review_units

VIEWS = "def rows(request):\n    return []\n\n\ndef helper():\n    return 1\n"
MAIN = (
    "from starlette.applications import Starlette\n"
    "from starlette.routing import Route\n\n"
    "from web.views import rows\n\n"
    'app = Starlette(routes=[Route("/rows", rows)])\n'
)


@pytest.fixture
def web(git_repo):
    repo = git_repo("web")
    for path, text in {"web/__init__.py": "", "web/views.py": VIEWS, "web/main.py": MAIN}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("web/views.py", VIEWS.replace("return []", "return [1]").replace("return 1", "return 2"))
    repo.commit("head")
    return review(repo.path, "HEAD~1..HEAD", checks=())


def test_a_handler_routed_from_another_file_is_a_route_handler(web):
    ix = web.context.hix
    assert entry_point(ix, "web/views.py:rows:Function") == "route handler"
    assert entry_point(ix, "web/views.py:helper:Function") == ""


def test_a_route_handler_unit_names_the_routes_that_run_it_as_its_callers(web):
    units = {u.symbol: u for u in review_units(web)}
    callers = units["rows"].fields()["callers"]
    assert callers is not None and "GET /rows" in callers and "web/main.py:6" in callers
    assert units["helper"].fields()["callers"] == ""  # no caller and no route: nothing to show


def test_an_entry_point_shows_three_routes_and_counts_the_rest(git_repo):
    repo = git_repo("many")
    routes = ", ".join(f'Route("/r{n}", rows)' for n in range(5))
    main = MAIN.replace('Route("/rows", rows)', routes)
    for path, text in {"web/__init__.py": "", "web/views.py": VIEWS, "web/main.py": main}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("web/views.py", VIEWS.replace("return []", "return [1]"))
    repo.commit("head")
    units = {u.symbol: u for u in review_units(review(repo.path, "HEAD~1..HEAD", checks=()))}
    lines = units["rows"].fields()["callers"].splitlines()
    assert [line.split(" route ")[1].split(":")[0] for line in lines[:3]] == ["GET /r0", "GET /r1", "GET /r2"]
    assert lines[3:] == ["(2 more routes)"]
