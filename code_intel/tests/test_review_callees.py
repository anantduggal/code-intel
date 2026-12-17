"""Follow the head graph from a changed Python function to the lines a reviewer needs."""

import pytest

from code_intel.review.engine import review
from code_intel.review.facts import CODE_BUDGET, Fact, block_layout, evidence_block
from code_intel.review.model import Report
from code_intel.review.verify import Claim, Verifier


def test_module_callee_after_many_local_calls_earns_the_first_slot(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/tax.py", "def rate(amount):\n    return amount * 2\n")
    helpers = "".join(f"def local_{i}():\n    return {i}\n\n" for i in range(12))
    calls = "".join(f"    local_{i}()\n" for i in range(12))
    code = f"import shop.tax as rates\n\n{helpers}def checkout(price):\n{calls}    return rates.rate(price)\n"
    repo.write("shop/orders.py", code)
    repo.commit("many local calls before the one cross-file call")
    repo.write("shop/orders.py", code.replace("rates.rate(price)", "rates.rate(price + 1)"))
    repo.commit("adjust amount")
    report = review(repo.path, "HEAD~1..HEAD", checks=())
    assert len([f for f in report.facts if f.kind == "callee"]) == 13
    text = evidence_block(report, cap=1, tools=False)
    assert "[callee:shop/tax.py:1]" in text
    assert "[callee:shop/orders.py:" not in text


def test_a_shared_callee_keeps_the_direct_link_even_if_seen_indirectly_first(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/c.py", "def price(n):\n    return n\n")
    repo.write("shop/b.py", "from shop.c import price\n\ndef middle(n):\n    return price(n)\n")
    repo.write("shop/a.py", "from shop.b import middle\n\ndef outer(n):\n    return middle(n)\n")
    repo.commit("chain")
    for path in ("shop/a.py", "shop/b.py"):
        source = (repo.path / path).read_text()
        repo.write(path, source.replace("(n)\n", "(n + 1)\n"))
    repo.commit("change both callers")
    report = review(repo.path, "HEAD~1..HEAD", checks=())
    [price] = [f for f in report.facts if f.path == "shop/c.py" and f.kind == "callee"]
    assert price.symbol == "shop/b.py:middle:Function"
    assert price.fact == "callee, 1 hop"


@pytest.fixture
def downstream(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    code = "from shop.api import submit\n\ndef order(n):\n    return prepare(n)\n\ndef prepare(n):\n    return submit(n)\n"
    repo.write("shop/orders.py", code)
    repo.write(
        "shop/api.py",
        "from shop.db import store, format_key\n\ndef submit(n):\n    format_key(n)\n    return store(n)\n",
    )
    repo.write(
        "shop/db.py",
        "from shop.last import finish\n\ndef store(n):\n    if n < 0:\n        raise ValueError(n)\n    return finish(n)\n\n"
        "def format_key(n):\n    return str(n)\n",
    )
    repo.write("shop/last.py", "def finish(n):\n    return None\n")
    repo.commit("local wrapper and downstream writes")
    repo.write("shop/orders.py", code.replace("return prepare(n)", "return prepare(n - 1)"))
    repo.commit("allow negative values")
    return review(repo.path, "HEAD~1..HEAD", checks=())


def test_chain_through_local_wrapper_shows_effect_before_neutral_helper(downstream):
    block = evidence_block(downstream, cap=2, code_entries=0, tools=False)
    assert "[callee:shop/orders.py:6]" in block
    assert "[callee:shop/db.py:3] callee, 3 hops" in block
    assert "order:4 → prepare:7 → submit:5 → store" in block
    assert "shop/db.py:5 raises: raise ValueError(n)" in block
    assert "format_key" not in block
    assert not any(f.path == "shop/last.py" for f in downstream.facts)
    assert downstream.stats["prefetch"]["callee_hops_shown"] == {"1": 1, "3": 1}


def test_verifier_only_extends_reach_to_the_cited_line(downstream):
    verify = Verifier(downstream.context, downstream)
    assert verify(Claim("shop/db.py", 5, "negative values now raise", ""))["kept"]
    assert not verify(Claim("shop/db.py", 6, "unrelated return", ""))["kept"]
    assert not verify(Claim("shop/last.py", 2, "outside the chain", ""))["kept"]


@pytest.mark.parametrize(
    ("body", "label"),
    [
        ("return False", "returns False"),
        ("return None", "returns None"),
        ("value.ready = True", "writes an attribute or item"),
        ("value[0] = True", "writes an attribute or item"),
        ("await value", "waits asynchronously (possible I/O)"),
        ("with value:\n        pass", "enters a context (possible I/O)"),
    ],
)
def test_operation_ignores_unreachable_nested_definitions(git_repo, body, label):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    code = "from shop.api import handle\n\ndef start(n):\n    return handle(n)\n"
    repo.write("shop/orders.py", code)
    repo.write("shop/api.py", f"async def handle(value):\n    def inner():\n        raise RuntimeError()\n    {body}\n")
    repo.commit("operation and nested function")
    repo.write("shop/orders.py", code.replace("handle(n)", "handle(n + 1)"))
    repo.commit("change input")
    report = review(repo.path, "HEAD~1..HEAD", checks=())
    block = evidence_block(report, code_entries=0)
    assert f"shop/api.py:4 {label}: {body.splitlines()[0]}" in block
    assert "RuntimeError" not in block


def test_changed_operation_wins_over_an_unchanged_raise_and_cycle_stops(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    code = "from shop.api import save\n\ndef start(n):\n    return save(n)\n"
    api = "def save(n):\n    if n < 0:\n        raise ValueError(n)\n    return save(n - 1)\n"
    repo.write("shop/orders.py", code)
    repo.write("shop/api.py", api)
    repo.commit("recursive call")
    repo.write("shop/orders.py", code.replace("save(n)", "save(n + 1)"))
    repo.write("shop/api.py", api.replace("n - 1", "n - 2"))
    repo.commit("change the recursion")
    report = review(repo.path, "HEAD~1..HEAD", checks=())
    block = evidence_block(report, code_entries=0)
    assert "shop/api.py:4 returns a value: return save(n - 2)" in block
    assert block.count("[callee:shop/api.py:1]") == 1


def test_graph_budget_includes_headers_and_complete_rows():
    report = Report("a", "b", "a", "b")
    report.facts = [Fact(f"caller:x.py:{i}", "caller", "", "x.py", i, "x" * 500, "caller") for i in range(1, 51)]
    block = evidence_block(report)
    stats = report.stats["prefetch"]
    assert stats["chars"] == len(block) <= CODE_BUDGET
    assert block.count("x" * 500) == stats["shown"] == block.count("[caller:")
    assert stats["dropped"] == {"character_budget": 50 - stats["shown"]}
    evidence_block(report, cap=1)
    assert report.stats["prefetch"]["dropped"] == {"entry_cap": 49}


def test_direct_callers_and_callees_share_the_excerpt_slots(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    repo.write("shop/api.py", "".join(f"def part_{i}(n):\n    return n + {i}\n\n" for i in range(14)))
    calls = "".join(f"    api.part_{i}(n)\n" for i in range(14))
    code = f"import shop.api as api\n\ndef order(n):\n{calls}    return n\n"
    repo.write("shop/orders.py", code)
    users = "".join(f"def buyer_{i}():\n    return order({i})\n\n" for i in range(7))
    repo.write("shop/users.py", "from shop.orders import order\n\n" + users)
    repo.commit("many callers and callees")
    repo.write("shop/orders.py", code.replace("return n", "return n + 1"))
    repo.commit("change the order result")
    report = review(repo.path, "HEAD~1..HEAD", checks=())
    layout = block_layout(report)
    assert [p.fact.kind for p in layout if p.code] == ["callee", "caller"] * 6
    assert [p.fact.kind for p in block_layout(report, cap=2) if not p.dropped] == ["callee", "caller"]


def test_unseen_same_file_definition_precedes_a_definition_already_in_the_diff(git_repo):
    repo = git_repo()
    repo.write("shop/__init__.py", "")
    api = "def external(n):\n    return n\n"
    code = "from shop.api import external\n\ndef local(n):\n    return n\n\ndef order(n):\n    return external(local(n))\n"
    repo.write("shop/api.py", api)
    repo.write("shop/orders.py", code)
    repo.commit("two callees")
    repo.write("shop/api.py", api.replace("external(n)", "external(n=0)"))
    repo.write("shop/orders.py", code.replace("external(local(n))", "external(local(n + 1))"))
    repo.commit("change the external definition and its input")
    report = review(repo.path, "HEAD~1..HEAD", checks=())
    callees = [p.fact for p in block_layout(report) if p.fact.kind == "callee"]
    assert [f.path for f in callees] == ["shop/orders.py", "shop/api.py"]
    local, external = callees
    assert local.route is not None and not local.route.definition_in_diff
    assert external.route is not None and external.route.definition_in_diff
