"""Review skills on demand: names first, a skill's checks when asked, a view when asked."""

from __future__ import annotations

import pytest

from code_intel.mcp.tools.review_skills import format_matches, format_skill, format_view

ORDERS = "def fetch(client, order_id):\n    return client.get(order_id)\n"
API = "from svc.orders import fetch\n\n\ndef show(client, order_id):\n    return fetch(client, order_id)\n"


@pytest.fixture
def svc(git_repo):
    repo = git_repo("svc")
    repo.write("svc/__init__.py", "")
    repo.write("svc/orders.py", ORDERS)
    repo.write("svc/api.py", API)
    repo.commit("base")
    repo.write("svc/orders.py", ORDERS.replace("def fetch", "async def fetch").replace("return client", "return await client"))
    repo.commit("async")
    return repo


def test_the_match_names_skills_where_and_why_and_shows_no_checks(svc):
    out = format_matches(svc.path, "HEAD~1..HEAD")
    assert out.startswith("## Review skills for HEAD~1..HEAD: 1 match")
    assert "**async-contract**" in out and "on svc/orders.py:fetch:Function; fired by flip=['async']" in out
    assert "every caller" not in out  # the checks wait for review_skill


def test_a_skill_gives_its_checks_and_says_which_views_this_build_has():
    out = format_skill("model-fields")
    assert out.startswith("## model-fields\n") and "\n- A field removed, renamed or retyped" in out
    assert out.endswith("Views it reads: fields (not in this build), callers")


def test_a_view_gives_one_symbols_lines_by_fact_id(svc):
    out = format_view(svc.path, "HEAD~1..HEAD", "svc/orders.py:fetch:Function", "callers")
    assert out.splitlines()[1] == "[caller:svc/api.py:5] in `show`, a sync function; caller, 1 hop, outside the diff"


@pytest.mark.parametrize(
    ("call", "said"),
    [
        (lambda r: format_skill("no-such-skill"), "No review skill `no-such-skill`. Known: async-contract, config-keys"),
        (lambda r: format_view(r, "HEAD~1..HEAD", "x", "fields"), "No view `fields` in this build. Views: callers, contract."),
    ],
)
def test_an_unknown_name_says_what_exists(svc, call, said):
    assert call(svc.path).startswith(said)
