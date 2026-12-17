"""Per-class checklists: a change gets the checks for the kinds of change its own lines show, and only those."""

from __future__ import annotations

import pytest

from code_intel.review.checklists import KINDS, checklist_section, detect
from code_intel.review.engine import review
from code_intel.review.llm import build_prompt, issues_pass

SERVICE = '''"""A small order service."""
import os
from dataclasses import dataclass


@dataclass
class Order:
    id: int
    total: float


class Plain:
    label = "plain"


def load(store, order_id):
    return store.get(order_id)


async def fetch(client, order_id):
    return await client.get(order_id)


def total_of(order):
    return order.total * 1


def _helper(x):
    return x
'''

SETTINGS = "timeout: 10\nretries: 3\n"


@pytest.fixture
def svc(git_repo):
    repo = git_repo("svc")
    repo.write("svc/__init__.py", "")
    repo.write("svc/orders.py", SERVICE)
    repo.write("svc/settings.yaml", SETTINGS)
    repo.commit("base")
    return repo


def _kinds(repo, path: str, old: str, new: str) -> list[str]:
    p = repo.path / path
    text = p.read_text()
    assert old in text, old
    p.write_text(text.replace(old, new, 1))
    repo.commit(f"edit {path}")
    return [f.kind.name for f in detect(review(repo.path, "HEAD~1..HEAD"))]


@pytest.mark.parametrize(
    ("old", "new", "kinds"),
    [
        ("    return await client.get(order_id)", "    data = await client.get(order_id)\n    return data", ["async"]),
        ("def load(store, order_id):", "async def load(store, order_id):", ["async", "api"]),
        ("    total: float", "    total: int", ["data-model"]),
        ("    return store.get(order_id)", "    return os.getenv('STORE_URL') or store.get(order_id)", ["config"]),
        ("    return store.get(order_id)", "    return store.execute('SELECT id FROM orders WHERE id = %s', [order_id])", ["database"]),
        (
            "    return store.get(order_id)",
            "    try:\n        return store.get(order_id)\n    except KeyError:\n        return None",
            ["exceptions"],
        ),
        ("def total_of(order):", "def total_of(order, rate):", ["api"]),
    ],
)
def test_a_change_loads_the_checklist_its_lines_show(svc, old, new, kinds):
    assert _kinds(svc, "svc/orders.py", old, new) == kinds


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("    return order.total * 1", "    return order.total * 2"),  # plain arithmetic in a body
        ('    label = "plain"', '    label = "simple"'),  # a class attribute of a class that is not a data model
        ("def _helper(x):", "def _helper(x, y=0):"),  # a private signature is no public contract
    ],
)
def test_a_change_that_shows_no_class_loads_nothing(svc, old, new):
    assert _kinds(svc, "svc/orders.py", old, new) == []


def test_a_new_public_function_is_not_a_contract_change(svc):
    assert _kinds(svc, "svc/orders.py", "def _helper(x):", "def summary(order):\n    return order.id\n\n\ndef _helper(x):") == []


def test_a_config_file_edit_loads_the_config_checklist(svc):
    assert _kinds(svc, "svc/settings.yaml", "retries: 3", "retries: 5") == ["config"]


def test_a_removed_line_counts_at_the_base(svc):
    assert _kinds(svc, "svc/orders.py", "    return await client.get(order_id)", "    return client.get(order_id)") == ["async"]


def test_the_section_lists_only_the_loaded_classes_with_the_lines_that_show_them(svc):
    p = svc.path / "svc/orders.py"
    p.write_text(SERVICE.replace("    total: float", "    total: int"))
    svc.commit("retype")
    section = checklist_section(detect(review(svc.path, "HEAD~1..HEAD")))
    assert "### Data-model fields (seen at svc/orders.py:9, svc/orders.py:9 (removed))" in section
    assert "### Async code" not in section and "### Database access" not in section


def test_no_class_means_no_section_and_the_prompt_is_unchanged():
    assert checklist_section([]) == ""
    assert build_prompt("diff", "ctx", checks="") == build_prompt("diff", "ctx")


def test_every_checklist_is_short():
    """One short core prompt plus a few checks: a class adds at most 6 checks of at most ~40 words."""
    for k in KINDS:
        assert 1 <= len(k.checks) <= 6, k.name
        assert all(len(c.split()) <= 40 for c in k.checks), k.name


def test_the_model_review_puts_the_checks_last_and_the_plain_control_gets_none(svc):
    p = svc.path / "svc/orders.py"
    p.write_text(SERVICE.replace("    total: float", "    total: int"))
    svc.commit("retype")
    prompts: list[str] = []

    def fake(prompt: str, model: str) -> str:
        prompts.append(prompt)
        return "[]"

    report = review(svc.path, "HEAD~1..HEAD")
    checks = checklist_section(detect(report))
    issues_pass(svc.path, report, fake, checks=checks)
    issues_pass(svc.path, report, fake, checks=checks, facts=False)
    assert prompts[0].rstrip().endswith(KINDS[1].checks[-1])
    assert "## Checks for the kinds of change" not in prompts[1]


def test_a_subclass_of_a_project_model_in_another_file_is_a_data_model(svc):
    svc.write("svc/base.py", "from pydantic import BaseModel\n\n\nclass Record(BaseModel):\n    id: int\n")
    svc.write("svc/user.py", "from svc.base import Record\n\n\nclass User(Record):\n    name: str\n")
    svc.commit("models")
    assert _kinds(svc, "svc/user.py", "    name: str", "    name: str | None") == ["data-model"]


@pytest.mark.parametrize("path", ["pyproject.toml", ".github/workflows/ci.yml", ".pre-commit-config.yaml"])
def test_build_and_ci_settings_are_not_runtime_config(svc, path):
    svc.write(path, "a: 1\n")
    svc.commit("tooling")
    assert _kinds(svc, path, "a: 1", "a: 2") == []
