"""A definition named by its path in a string (``BACKENDS = {"card": "shop.cards.charge"}``) is used by whoever holds the text."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_python_graph

CARDS = (
    "FEE = 3\n\n\n"
    "def charge(order):\n    return helper(order)\n\n\n"
    "def helper(order):\n    return order\n\n\n"
    "def unused(order):\n    return order\n\n\n"
    "class Card:\n    def pay(self): ...\n\n    def refund(self): ...\n"
)


def _statuses(root: Path, files: dict[str, str]) -> dict[str, tuple[str, str]]:
    graph = build_python_graph(root, {"shop/__init__.py": "", "shop/cards.py": CARDS, **files})
    facts = {n.id.split(":")[1]: n.metadata or {} for n in graph.iter_nodes() if n.file_path == "shop/cards.py" and ":" in n.id}
    return {name: (meta["dead_status"], meta.get("dead_detail", "")) for name, meta in facts.items() if "dead_status" in meta}


@pytest.mark.parametrize(
    ("path", "alive"),
    [
        ("shop.cards.charge", {"charge", "helper"}),
        ("shop.cards.FEE", {"FEE"}),
        ("shop.cards.Card", {"Card"}),
        ("shop.cards.Card.pay", {"Card", "Card.pay"}),
        ("shop.cards:charge()", {"charge", "helper"}),
        ("shop.cards:charge('prod', debug=True)", {"charge", "helper"}),
        ('shop.cards:charge(\\"prod\\")', {"charge", "helper"}),
        ("shop.cards.charge()", set()),
        ("shop.cards.charge(mode: str)", set()),
        ("shop.cards.nothing", set()),
        ("charge", set()),
    ],
)
def test_a_path_in_a_table_keeps_what_it_names(tmp_path: Path, path: str, alive: set[str]) -> None:
    found = _statuses(tmp_path, {"shop/settings.py": f'BACKENDS = {{"card": "{path}"}}\n'})
    assert {name for name, (status, _) in found.items() if status == "alive"} == alive


def test_the_verdict_names_the_place(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path, {"shop/__init__.py": "", "shop/cards.py": CARDS, "shop/settings.py": 'CARD = "shop.cards.charge"\n'}
    )
    node = graph.get_node("shop/cards.py:charge:Function")
    assert node is not None and (node.metadata or {})["alive_reason"] == "kept alive: its path is in a string at shop/settings.py:1"


def test_a_path_held_by_dead_code_keeps_nothing(tmp_path: Path) -> None:
    found = _statuses(tmp_path, {"shop/old.py": 'def forgotten(load):\n    return load("shop.cards.charge")\n'})
    assert found["charge"] == ("dead", "orphaned_chain")  # goes with the code that names it
    assert found["unused"] == ("dead", "confirmed")


def test_a_path_in_a_test_takes_nothing_from_what_the_project_itself_reads(tmp_path: Path) -> None:
    """The test's text is one more use, not the only one."""
    files = {
        "shop/bill.py": "from shop.cards import FEE\n\nTOTAL = FEE + 1\n",
        "tests/test_cards.py": 'def test_fee(monkeypatch):\n    monkeypatch.setattr("shop.cards.FEE", 0)\n',
    }
    assert _statuses(tmp_path, files)["FEE"] == ("alive", "")


def test_a_function_that_tests_call_and_a_table_names_is_used_by_the_table(tmp_path: Path) -> None:
    test = "from shop.cards import charge\n\n\ndef test_charge():\n    assert charge(1)\n"
    assert _statuses(tmp_path / "without", {"tests/test_cards.py": test})["charge"] == ("suspected", "test_only")
    table = {"tests/test_cards.py": test, "shop/settings.py": 'BACKENDS = {"card": "shop.cards.charge"}\n'}
    assert _statuses(tmp_path / "with", table)["charge"] == ("alive", "")


def test_a_path_that_only_dead_code_holds_does_not_hide_that_only_tests_call_it(tmp_path: Path) -> None:
    files = {
        "tests/test_cards.py": "from shop.cards import charge\n\n\ndef test_charge():\n    assert charge(1)\n",
        "shop/old.py": 'def forgotten(load):\n    return load("shop.cards.charge")\n',
    }
    assert _statuses(tmp_path, files)["charge"] == ("suspected", "test_only")


def test_its_own_path_in_its_own_text_does_not_hide_that_only_tests_call_it(tmp_path: Path) -> None:
    files = {
        "shop/log.py": 'def note(order):\n    return ("shop.log.note", order)\n',
        "tests/test_log.py": "from shop.log import note\n\n\ndef test_note():\n    assert note(1)\n",
    }
    graph = build_python_graph(tmp_path, {"shop/__init__.py": "", **files})
    node = graph.get_node("shop/log.py:note:Function")
    assert node is not None and (node.metadata or {})["dead_detail"] == "test_only"


def test_a_path_counts_in_a_project_that_reads_no_name(tmp_path: Path) -> None:
    files = {"shop/cards.py": "def charge():\n    return 1\n", "shop/settings.py": 'BACKENDS = {"card": "shop.cards.charge"}\n'}
    assert _statuses(tmp_path, files)["charge"] == ("alive", "")
