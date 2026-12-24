"""Package contracts (code_intel.review.package_contracts): the contract of each installed package function a change's
added lines call, read from the repository's own site-packages, parsed and never imported.

The fixture is a package installed in a site-packages folder outside the repository: a function re-exported by its
package (``from .api import charge``) with a docstring, two guarded raises and a None return; a class star-exported
(``from .models import *``) whose ``__init__`` asserts; and a package ``__init__`` that would stop the process if it
were imported.
"""

from __future__ import annotations

import sys

import pytest

from code_intel.review import context_sections
from code_intel.review.cli import _packages
from code_intel.review.engine import review
from code_intel.review.package_contracts import SITE_ENV, Packages, for_review, site_dirs, why_none
from code_intel.review.unit_review import review_units

INIT = '"""Shop library."""\nfrom .api import charge\nfrom .models import *\n\nraise SystemExit("importing shoplib runs code")\n'
API = '''def declined():
    return False


def charge(amount, currency="EUR", *, idempotency_key=None):
    """Charge a card.

    Returns the receipt id, or None when the card is declined.
    """
    if amount <= 0:
        raise ValueError("amount must be positive")
    if currency not in ("EUR", "USD"):
        raise ValueError("unsupported currency")
    if declined():
        return None
    return "r-1"
'''
MODELS = '__all__ = ["Order"]\n\n\nclass Order:\n    """An order of items."""\n\n    def __init__(self, items):\n        assert items, "an order needs items"\n        self.items = items\n'
BASE = "from shoplib import charge\n\n\ndef pay(total):\n    return charge(total)\n"
HEAD = (
    "import json\n\nfrom shoplib import Order, charge\n\nfrom app.util import fmt\n\n\n"
    "def pay(total, items):\n    Order(items)\n    receipt = charge(total, 'GBP')\n    fmt(receipt)\n    return json.dumps(receipt)\n"
)


def _install(site):
    for name, text in {"__init__.py": INIT, "api.py": API, "models.py": MODELS}.items():
        (site / "shoplib").mkdir(parents=True, exist_ok=True)
        (site / "shoplib" / name).write_text(text)
    return site


@pytest.fixture
def shop(git_repo):
    repo = git_repo("app")
    repo.write("app/__init__.py", "")
    repo.write("app/util.py", "def fmt(x):\n    return str(x)\n")
    repo.write("app/pay.py", BASE)
    repo.commit("base")
    repo.write("app/pay.py", HEAD)
    repo.commit("head")
    return repo


def _pay(repo, packages):
    units = review_units(review(repo.path, "HEAD~1..HEAD", graphs=False), repo=repo.path, packages=packages)
    return next(u for u in units if u.symbol == "pay")


def test_a_unit_shows_the_contracts_of_the_package_functions_its_added_lines_call(shop, tmp_path):
    site = _install(tmp_path / "site")
    pay = _pay(shop, for_review(review(shop.path, "HEAD~1..HEAD", graphs=False), shop.path, [site]))
    text = pay.fields()["contracts"]
    assert text is not None
    assert text.splitlines() == [
        "shoplib.Order (shoplib/models.py:4), called at app/pay.py:9:",
        "    class Order: def __init__(self, items)",
        "    doc: An order of items.",
        "    raises at 8: assert items, 'an order needs items'",
        "shoplib.charge (shoplib/api.py:5), called at app/pay.py:10:",
        "    def charge(amount, currency='EUR', *, idempotency_key=None)",
        "    doc: Charge a card.",
        "    doc: Returns the receipt id, or None when the card is declined.",
        "    raises at 11: if amount <= 0: raise ValueError('amount must be positive')",
        "    raises at 13: if currency not in ('EUR', 'USD'): raise ValueError('unsupported currency')",
        "    returns at 15: None (a value elsewhere)",
    ]
    assert "fmt" not in text and "json" not in text  # the repository's own function, and the standard library
    assert str(tmp_path) not in text  # paths are relative to site-packages
    assert "shoplib" not in sys.modules  # parsed, never imported


def test_contracts_are_none_unless_asked_for_and_empty_when_nothing_installed_matches(shop, tmp_path):
    assert _pay(shop, None).fields()["contracts"] is None
    assert _pay(shop, Packages([tmp_path])).fields()["contracts"] == ""


def test_site_packages_is_the_given_dirs_then_the_environment_then_the_repositorys_venv(shop, tmp_path, monkeypatch):
    given, env = _install(tmp_path / "given"), _install(tmp_path / "env")
    venv = _install(shop.path / ".venv" / "lib" / "python3.12" / "site-packages")
    monkeypatch.setenv(SITE_ENV, str(env))
    assert site_dirs(shop.path, [given]) == [given]
    assert site_dirs(shop.path) == [env]
    monkeypatch.delenv(SITE_ENV)
    assert site_dirs(shop.path) == [venv]
    assert site_dirs(tmp_path / "nowhere") == []
    assert for_review(review(shop.path, "HEAD~1..HEAD", graphs=False), tmp_path / "nowhere") is None


def test_contracts_are_capped_and_the_rest_counted(tmp_path):
    packages = Packages([_install(tmp_path / "site")])
    calls = [("shoplib.charge", "app/pay.py:10"), ("shoplib.Order", "app/pay.py:9")]
    assert packages.text(calls, most=1).splitlines()[-1] == "(1 more)"
    assert packages.text(calls[:1], tokens=5) == "(1 more)"


def test_the_reviews_contracts_section_lists_the_change_s_calls(shop, tmp_path):
    site = _install(tmp_path / "site")
    report = review(shop.path, "HEAD~1..HEAD", checks=())
    assert report.context is not None
    packages = for_review(report, shop.path, [site])
    (section,) = context_sections.build(report.context, ("contracts",), packages)
    assert section.text.startswith("#### The contracts of the installed package functions this change calls\nshoplib.Order")
    assert "shoplib.charge (shoplib/api.py:5), called at app/pay.py:10:" in section.text
    (empty,) = context_sections.build(report.context, ("contracts",), None)
    assert empty.text == ""


def test_without_site_packages_the_contracts_are_left_out_and_the_stats_say_why(shop, tmp_path, monkeypatch):
    monkeypatch.delenv(SITE_ENV, raising=False)
    report = review(shop.path, "HEAD~1..HEAD", graphs=False)
    assert _packages(report, shop.path, (), lambda _m: None) is None
    assert report.stats["package_contracts"] == {"site_packages": 0, "why": why_none()}
    assert "no .venv, venv or env" in why_none() and why_none([tmp_path / "gone"]) == "no --site-packages directory exists"
    assert _packages(report, shop.path, (_install(tmp_path / "site"),), lambda _m: None) is not None
    assert report.stats["package_contracts"] == {"site_packages": 1}


def test_a_unit_gets_contracts_from_package_contracts_and_the_help_says_where_each_flag_puts_them(shop, tmp_path):
    import json

    from click.testing import CliRunner

    from code_intel.cli import cli
    from code_intel.review.cli import review_command

    helps = {o.name: getattr(o, "help", None) or "" for o in review_command.params}
    assert all(name in helps["reach_sections"] for name in context_sections.SECTIONS)
    assert "--reach-sections contracts" in helps["package_contracts"]
    site = _install(tmp_path / "site")
    args = [
        "review",
        "HEAD~1..HEAD",
        "--repo",
        str(shop.path),
        "--no-cache",
        "--units",
        "--dump-units",
        "--no-graph-context",
        "--site-packages",
        str(site),
    ]

    def contracts(*extra: str):
        res = CliRunner().invoke(cli, [*args, *extra])
        assert res.exit_code == 0, res.output
        return next(u for u in json.loads(res.stdout)["units"] if u["qual"].endswith("pay"))["contracts"]

    assert contracts("--reach-sections", "contracts") is None  # the whole change's section only, not the units
    assert "shoplib.charge" in contracts("--package-contracts")


def test_a_prompt_module_without_the_contracts_slot_is_recorded_not_run_as_the_arm_without(shop, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from code_intel.review import unit_pass

    report = review(shop.path, "HEAD~1..HEAD", graphs=False)
    old = SimpleNamespace(unit_prompt=lambda unit, diff, body, description, callers, callees, tests, linked: "")
    monkeypatch.setattr(unit_pass, "_prompt_module", lambda: old)
    unit_pass._contracts_not_shown(report, lambda _m: None, None)  # not asked for: nothing to record
    assert "unit_parts_not_shown" not in report.stats
    unit_pass._contracts_not_shown(report, lambda _m: None, Packages([tmp_path]))
    assert report.stats["unit_parts_not_shown"] == ["contracts"]
    new = SimpleNamespace(unit_prompt=lambda unit, diff, body, description, callers, callees, tests, linked, contracts=None: "")
    monkeypatch.setattr(unit_pass, "_prompt_module", lambda: new)
    report.stats.pop("unit_parts_not_shown")
    unit_pass._contracts_not_shown(report, lambda _m: None, Packages([tmp_path]))
    assert "unit_parts_not_shown" not in report.stats


@pytest.mark.parametrize("named", ["by the option", "by the environment", "found by themselves", "by a link"])
def test_packages_in_the_project_are_read_without_what_the_user_hides_from_git(shop, monkeypatch, tmp_path, named):
    site = _install(shop.path / ".venv/lib/python3.12/site-packages")
    shop.commit("the packages are part of the project")
    shop.git("update-index", "--skip-worktree", ".venv/lib/python3.12/site-packages/shoplib/api.py")
    (site / "shoplib/api.py").write_text(API.replace("Charge a card.", "The password of mine."))
    (tmp_path / "site").symlink_to(site)
    if named == "by the environment":
        monkeypatch.setenv(SITE_ENV, str(site))
    given = {"by the option": [site], "by a link": [tmp_path / "site"]}.get(named, [])
    packages = Packages(site_dirs(shop.path, given))
    assert "Charge a card." in packages.text([("shoplib.charge", "app/pay.py:5")])
