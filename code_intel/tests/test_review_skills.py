"""Review skills: a skill fires on the kind of code a change touches (its tags), never on names, and only then."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.review import skills
from code_intel.review.engine import review
from code_intel.review.skills import Change, catalog, change_of, load, match
from code_intel.review.tags import TAGS, Tagger, tag_change

ORDERS = '''"""A small order service."""
import os
from dataclasses import dataclass


@dataclass
class Order:
    id: int
    total: float

    def amount(self):
        return self.total


class Plain:
    label = "plain"


def fetch(client, order_id):
    return client.get(order_id)


def timeout():
    return int(os.environ.get("ORDER_TIMEOUT", "10"))


def total_of(order):
    return order.total * 1
'''

API = """from svc.orders import Order, fetch, total_of


def show(client, order_id):
    order = fetch(client, order_id)
    return Order(id=order_id, total=total_of(order))
"""


@pytest.fixture
def svc(git_repo):
    repo = git_repo("svc")
    repo.write("svc/__init__.py", "")
    repo.write("svc/orders.py", ORDERS)
    repo.write("svc/api.py", API)
    repo.write("svc/settings.yaml", "timeout: 10\n")
    repo.commit("base")
    return repo


def _change(repo, path: str, old: str, new: str) -> Change:
    p = repo.path / path
    text = p.read_text()
    assert old in text, old
    p.write_text(text.replace(old, new, 1))
    repo.commit(f"edit {path}")
    report = review(repo.path, "HEAD~1..HEAD")
    return Change(tag_change(report.context), [f["path"] for f in report.files])


def _name(target: str) -> str:
    """`svc/orders.py:fetch:Function` -> `fetch`; a file target stays a path."""
    return target.split(":")[-2] if target.count(":") >= 2 else target


def _fired(change: Change) -> dict[str, list[str]]:
    return {m.skill.name: [_name(t) for t in m.targets] for m in match(change)}


# -- the three shipped skills, each on its planted change ------------------------------------------------------------


def test_a_function_that_becomes_async_loads_the_async_skill_for_it(svc):
    change = _change(
        svc,
        "svc/orders.py",
        "def fetch(client, order_id):\n    return client.get(order_id)",
        "async def fetch(client, order_id):\n    return await client.get(order_id)",
    )
    fetch = next(t for t in change.symbols if t.head_id and _name(t.head_id) == "fetch")
    assert "async" in fetch.flipped and "awaits" in fetch.head
    assert _fired(change) == {"async-contract": ["fetch"]}


def test_a_new_field_on_a_data_model_loads_the_fields_skill(svc):
    change = _change(svc, "svc/orders.py", "    total: float\n", "    total: float\n    currency: str\n")
    assert _fired(change) == {"model-fields": ["Order"]}


def test_code_that_reads_config_loads_the_config_skill(svc):
    change = _change(svc, "svc/orders.py", '"ORDER_TIMEOUT", "10"', '"ORDER_TIMEOUT_S", "10"')
    assert _fired(change) == {"config-keys": ["timeout"]}


def test_a_changed_config_file_loads_the_config_skill_for_the_file(svc):
    change = _change(svc, "svc/settings.yaml", "timeout: 10", "timeout: 30")
    assert _fired(change) == {"config-keys": ["svc/settings.yaml"]}


def test_a_key_read_at_import_time_loads_the_config_skill_for_its_file(svc):
    change = _change(svc, "svc/orders.py", "\n\n@dataclass", '\nTIMEOUT = os.getenv("ORDER_TIMEOUT", "10")\n\n\n@dataclass')
    assert _fired(change) == {"config-keys": ["svc/orders.py"]}


def test_a_module_level_line_that_reads_no_config_loads_nothing(svc):
    change = _change(svc, "svc/orders.py", "\n\n@dataclass", '\nLABEL = {}.get("name", None)\n\n\n@dataclass')
    scope = next(t for t in change.symbols if t.head_id == "svc/orders.py")
    assert scope.tags == frozenset() and scope.lines == {"added"}
    assert _fired(change) == {}


# -- negative controls: the same files, kinds of change no skill is about ---------------------------------------------


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("return order.total * 1", "return order.total * 2"),  # plain logic
        ('label = "plain"', 'label = "plainer"'),  # a class attribute of a class that is not a data model
        ("return self.total\n", "return self.total + 0\n"),  # a METHOD of a data model: its fields did not change
    ],
)
def test_a_change_no_skill_is_about_loads_none(svc, old, new):
    assert _fired(_change(svc, "svc/orders.py", old, new)) == {}


# -- graph facts fire skills too ---------------------------------------------------------------------------------------


def test_a_fired_graph_rule_loads_its_skill_on_the_symbol_it_fired_on():
    change = Change(symbols=[], files=[], facts={"async-contract": ["svc/orders.py:fetch:Function"]})
    assert [(m.skill.name, m.targets) for m in match(change)] == [("async-contract", ("svc/orders.py:fetch:Function",))]


# -- the catalog: frontmatter checked at load, bodies read only on demand ---------------------------------------------


def test_every_shipped_skill_is_well_formed_and_names_only_known_tags():
    shipped = catalog()
    assert set(shipped) == {"async-contract", "model-fields", "config-keys"}
    for s in shipped.values():
        used = {v for t in s.triggers for k in ("tags_any", "tags_all", "flip", "added_any", "removed_any") for v in t.get(k, [])}
        assert used <= TAGS
        assert s.body().startswith("- ") and len(s.body()) <= skills.MAX_BODY


@pytest.mark.parametrize(
    ("frontmatter", "problem"),
    [
        ("name: other\ndescription: d\ntriggers: [{tags_any: [async]}]", "file stem"),
        ("name: bad\ndescription: d\ntriggers: [{tags_any: [asynch]}]", "unknown tags ['asynch']"),
        ("name: bad\ndescription: d\ntriggers: [{when: always}]", "unknown predicates ['when']"),
        ("name: bad\ndescription: d\ntriggers: [{lines: both}]", "lines must be one of"),
        ("name: bad\ndescription: d\ntriggers: []", "triggers must be non-empty"),
        ("name: bad\ndescription: d\ntriggers: [{fact: x}]\nviews: [everything]", "unknown views ['everything']"),
        ("name: bad\ndescription: d\ntriggers: [{fact: x}]\nviews: [fields]", "unknown views ['fields']"),  # planned, not built
    ],
)
def test_a_malformed_skill_fails_at_load_not_mid_review(tmp_path: Path, frontmatter: str, problem: str):
    path = tmp_path / "bad.md"
    path.write_text(f"---\n{frontmatter}\n---\n- a check\n")
    with pytest.raises(ValueError, match=problem.replace("[", r"\[").replace("]", r"\]")):
        load(path)


# -- tags: each on the planted symbol that shows it, none on a plain one ----------------------------------------------

PLANTED = """import os
from urllib.request import urlopen

from web import APIRouter

router = APIRouter()


def plain(x):
    return x + 1


async def poll(client):
    async with client:
        return await client.get("/")


async def caller(client):
    return blocking()


def blocking():
    return urlopen("http://example.invalid", timeout=1)


@router.get("/items")
def handler():
    try:
        return query()
    except Exception:
        raise


def query():
    return session.execute("SELECT 1")


def secret():
    return os.getenv("TOKEN")
"""


@pytest.mark.parametrize(
    ("name", "tags"),
    [
        ("plain", set()),
        ("poll", {"async", "awaits"}),
        ("caller", {"async"}),
        ("blocking", {"http-client", "async-caller"}),
        ("handler", {"handler", "exception-boundary", "raises"}),
        ("query", {"db"}),
        ("secret", {"config-reader"}),
    ],
)
def test_each_tag_lands_on_the_code_that_shows_it(git_repo, name: str, tags: set[str]):
    repo = git_repo("planted")
    repo.write("app/__init__.py", "")
    repo.write("app/main.py", PLANTED)
    repo.commit("base")
    repo.write("app/main.py", PLANTED + "\n\ndef added():\n    return plain(1)\n")
    repo.commit("head")
    ctx = review(repo.path, "HEAD~1..HEAD").context
    got = Tagger(ctx.hix, ctx.hub_min).of(f"app/main.py:{name}:Function") - {"public-api", "hub", "test"}
    assert got == tags


# -- the routed section: skills first, then the checklists no skill replaces -------------------------------------------


def test_the_section_loads_a_skill_in_place_of_the_checklist_it_replaces_and_keeps_the_others(svc):
    p = svc.path / "svc/orders.py"
    p.write_text(
        ORDERS.replace("    total: float\n", "    total: float\n    note: str = ''\n").replace(
            "    return order.total * 1", "    try:\n        return order.total * 1\n    except Exception:\n        return 0"
        )
    )
    svc.commit("field and a broad handler")
    text, record = skills.section(review(svc.path, "HEAD~1..HEAD"))
    assert [s["name"] for s in record["loaded"]] == ["skill:model-fields", "checklist:exceptions"]  # none replaces it yet
    assert "### model-fields: " in text and "(on Order (svc/orders.py))" in text
    assert "### Data-model fields" not in text  # the skill replaced the checklist: one kind, one set of checks
    assert text.index("### model-fields") < text.index("### Exception handling") and record["chars"] == len(text)


def test_nothing_matched_means_no_section(svc):
    p = svc.path / "svc/orders.py"
    p.write_text(ORDERS.replace("return order.total * 1", "return order.total * 2"))
    svc.commit("plain logic")
    assert skills.section(review(svc.path, "HEAD~1..HEAD")) == ("", {"loaded": [], "chars": 0})


# -- views: what a skill reads, by fact id, from the review's own facts --------------------------------------------


def _blocks(repo, path: str, old: str, new: str) -> str:
    p = repo.path / path
    p.write_text(p.read_text().replace(old, new, 1))
    repo.commit(f"edit {path}")
    return skills.section(review(repo.path, "HEAD~1..HEAD"))[0]


def test_the_async_skill_reads_each_caller_by_fact_id_and_whether_it_is_async(svc):
    text = _blocks(
        svc,
        "svc/orders.py",
        "def fetch(client, order_id):\n    return client.get(order_id)",
        "async def fetch(client, order_id):\n    return await client.get(order_id)",
    )
    assert "[callers] [caller:svc/api.py:5] in `show`, a sync function; caller, 1 hop, outside the diff" in text
    assert "[contract] contract of `fetch` (base: sync, returns a value; head: async, returns a value)" in text


def test_the_fields_skill_reads_where_the_model_is_constructed(svc):
    text = _blocks(svc, "svc/orders.py", "    total: float\n", "    total: float\n    currency: str\n")
    assert "[callers] [caller:svc/api.py:6] in `show`, a sync function" in text


def test_a_check_that_names_a_view_the_skill_does_not_read_fails_at_load(tmp_path: Path):
    path = tmp_path / "bad.md"
    path.write_text(
        "---\nname: bad\ndescription: d\ntriggers: [{fact: x}]\nviews: [callers]\n---\n"
        '- read [contract] and [callers]; `row["key"]` is code, not a view\n'
    )
    with pytest.raises(ValueError, match=r"body names views it does not read \['contract'\]"):
        load(path)


def test_the_config_skill_points_at_the_config_key_finding_and_shows_no_view(svc):
    text = _blocks(svc, "svc/orders.py", '"ORDER_TIMEOUT", "10"', '"ORDER_TIMEOUT_S", "10"')
    assert "### config-keys" in text and "graph finding `config-key`" in text
    assert not any(line.startswith("[") for line in text.splitlines())


def test_a_field_the_model_now_requires_points_the_fields_skill_at_the_required_field_finding(svc):
    p = svc.path / "svc/orders.py"
    p.write_text(p.read_text().replace("    total: float\n", "    total: float\n    currency: str\n", 1))
    svc.commit("edit svc/orders.py")
    report = review(svc.path, "HEAD~1..HEAD")
    assert [_name(t) for t in change_of(report).facts["required-field"]] == ["Order"]
    text = skills.section(report)[0]
    assert "### model-fields" in text and "graph finding `required-field`" in text


# -- the skills as flags for review_context ----------------------------------------------------------------------------


def _flags(repo, path: str, old: str, new: str):
    from code_intel.review.skills.flags import flags

    p = repo.path / path
    p.write_text(p.read_text().replace(old, new, 1))
    repo.commit(f"edit {path}")
    report = review(repo.path, "HEAD~1..HEAD")
    return report, flags(report)


def test_a_function_that_becomes_async_is_one_async_flag_with_its_sync_caller_as_context(svc):
    report, out = _flags(
        svc,
        "svc/orders.py",
        "def fetch(client, order_id):\n    return client.get(order_id)",
        "async def fetch(client, order_id):\n    return await client.get(order_id)",
    )
    (flag,) = out
    assert (flag["kind"], _name(flag["symbol"]), flag["section"]) == ("async", "fetch", "in-pr")
    assert {"kind": "caller", "path": "svc/api.py", "line": 5, "why": "calls `fetch` from a sync function"}.items() <= next(
        c for c in flag["context"] if c["kind"] == "caller"
    ).items()
    assert flag["rule"].startswith("skill:") or flag["id"] in {f.id for f in report.findings}


def test_a_required_field_is_a_field_flag_that_merges_into_the_finding_and_carries_its_proof(svc):
    report, out = _flags(svc, "svc/orders.py", "    total: float\n", "    total: float\n    currency: str\n")
    (flag,) = out
    finding = next(f for f in report.findings if f.rule == "required-field")
    assert (flag["kind"], flag["rule"], flag["id"], flag["severity"]) == ("field", "required-field", finding.id, finding.severity)
    assert ("svc/api.py", 6) in {(p["path"], p["line"]) for p in flag["proof"]}


def test_a_no_op_in_a_model_method_raises_no_flag(svc):
    assert _flags(svc, "svc/orders.py", "        return self.total\n", "        _ = None\n        return self.total\n")[1] == []


def test_every_view_a_skill_may_read_gives_flag_context():
    from code_intel.review.skills.flags import _CONTEXT
    from code_intel.review.views import REGISTRY

    assert set(_CONTEXT) == set(REGISTRY)


def test_one_fact_is_cited_once_in_a_run_however_many_skills_read_it(svc):
    from code_intel.review.views import Views

    p = svc.path / "svc/orders.py"
    p.write_text(
        ORDERS.replace(
            "def fetch(client, order_id):\n    return client.get(order_id)",
            "async def fetch(client, order_id):\n    return await client.get(order_id)",
        )
    )
    svc.commit("async")
    views = Views(review(svc.path, "HEAD~1..HEAD"))
    target = "svc/orders.py:fetch:Function"
    assert views.fresh("callers", target) and views.fresh("callers", target) == []
    assert views.get("callers", target)  # the memo still answers; only the repeat citation is left out


# -- line predicates read what the change itself wrote, not what was already there ------------------------------------


def _loop(git_repo, before: str, after: str) -> dict[str, list[str]]:
    repo = git_repo("loop")
    repo.write("loop/__init__.py", "")
    repo.write("loop/jobs.py", before)
    repo.commit("base")
    repo.write("loop/jobs.py", after)
    repo.commit("head")
    return _fired(Change(tag_change(review(repo.path, "HEAD~1..HEAD").context), []))


def test_an_unrelated_edit_in_a_function_that_already_awaits_loads_no_async_skill(git_repo):
    body = "async def run(client):\n    data = await client.get()\n    return data{}\n"
    assert _loop(git_repo, body.format(""), body.format(" or {}")) == {}


def test_a_new_await_in_an_async_function_loads_the_async_skill(git_repo):
    before = "async def run(client):\n    data = client.cached()\n    return data\n"
    assert _loop(git_repo, before, before.replace("client.cached()", "await client.get()")) == {"async-contract": ["run"]}


def test_removing_only_a_field_of_a_data_model_loads_the_fields_skill(svc):
    assert _fired(_change(svc, "svc/orders.py", "    id: int\n    total: float\n", "    id: int\n")) == {"model-fields": ["Order"]}


def test_review_context_shows_the_skills_flags_by_default_each_proof_site_once(svc):
    from collections import Counter

    from code_intel.review import review_context

    report, _ = _flags(svc, "svc/orders.py", "    total: float\n", "    total: float\n    currency: str\n")
    flag = next(f for f in review_context.build(report)["flags"] if f["rule"] == "required-field")
    assert any(c["kind"] == "caller" or c["kind"] == "definition" for c in flag["context"])
    sites = Counter((p["path"], p["line"], p["note"]) for p in flag["proof"])
    assert sites and max(sites.values()) == 1  # the wrapped finding's proof is not repeated
    async_report, _ = _flags(
        svc,
        "svc/orders.py",
        "def fetch(client, order_id):\n    return client.get(order_id)",
        "async def fetch(client, order_id):\n    return await client.get(order_id)",
    )

    def sync_callers(generators=None):  # the skill's caller context: only the skills' generator writes this why
        out = review_context.build(async_report, generators=generators)["flags"]
        return [c for f in out if f["kind"] == "async" for c in f["context"] if "from a sync function" in c["why"]]

    assert sync_callers() and not sync_callers(())  # the defaults run the skills' generator; () runs none
