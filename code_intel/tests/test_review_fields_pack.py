"""A field-contract finding reaches the model's graph context. Its symbol is the data model's class, and a modified
class is never a listed changed symbol (its methods are listed instead), so the finding rides in the pack's block
for findings on code no block lists."""

from __future__ import annotations

from code_intel.review.engine import review
from code_intel.review.pack import pack_context

MODELS = "from dataclasses import dataclass\n\n\n@dataclass\nclass Order:\n    order_id: str\n    subtotal: int\n"
REPORT = "from shop.models import Order\n\n\ndef line(order: Order) -> str:\n    return f'{order.order_id}: {order.subtotal}'\n"


def test_a_field_contract_on_a_class_reaches_the_model_with_its_use_sites(git_repo):
    repo = git_repo("shop")
    repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "0"\n')
    repo.write("shop/__init__.py", "")
    repo.write("shop/models.py", MODELS)
    repo.write("shop/report.py", REPORT)
    repo.commit("shop")
    repo.write("shop/models.py", MODELS.replace("    subtotal: int\n", "    net_total: int\n"))
    repo.commit("rename Order.subtotal")
    rep = review(repo.path, "HEAD~1..HEAD")
    assert [c.id for c in rep.changed] == []  # the class alone changed: no changed symbol lists it
    pack = pack_context(rep, rep.context)
    assert "graph finding: field-contract (error, 0.90): dataclass field `Order.subtotal` renamed to `net_total`" in pack
    assert "shop/report.py:5" in pack  # the use the diff does not show
