"""Follow the head graph from a changed Python function to the lines a reviewer needs."""

from code_intel.review.engine import review
from code_intel.review.facts import evidence_block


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
