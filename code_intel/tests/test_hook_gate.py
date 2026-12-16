"""The agent hook injects graph context only for commands that name code, and imports nothing heavy otherwise."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.agent.augmentation import _NAMES_FILE, augment_tool_call, symbol_words
from code_intel.db import KuzuAdapter
from code_intel.tests.shop_fixture import build_shop_repo
from search.build import NAMES_FILE

GENERIC_BASH = ["git status", "git diff HEAD~1", "python -m pytest -q", "uv run pytest tests/ -x", "pip install -e .",
                "make test", "ruff check .", "docker compose up -d", "git log --oneline -20", "env | sort"]
GENERIC_GREP = ["TODO", "import os", "def test_", "return None", "print(", "logger", "raise", "except Exception", "self",
                "config"]


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    repo, index_dir, graph = build_shop_repo(tmp_path)
    adapter = KuzuAdapter(index_dir / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    adapter._conn.close()
    adapter._db.close()
    (index_dir / ".hook_prompted").touch()
    return repo


def _hook(repo: Path, tool: str, **tool_input) -> str | None:
    return augment_tool_call({"tool_name": tool, "tool_input": tool_input, "cwd": str(repo)}, str(repo))


def test_names_file_constant_matches_the_build():
    assert _NAMES_FILE == NAMES_FILE


@pytest.mark.parametrize("command", GENERIC_BASH)
def test_routine_shell_commands_get_nothing(repo, command):
    assert _hook(repo, "Bash", command=command) is None


@pytest.mark.parametrize("pattern", GENERIC_GREP)
def test_routine_search_patterns_get_nothing(repo, pattern):
    assert _hook(repo, "Grep", pattern=pattern) is None


@pytest.mark.parametrize(
    ("tool", "args", "expect"),
    [
        ("Grep", {"pattern": "apply_discount"}, "apply_discount"),
        ("Grep", {"pattern": "def find_order"}, "find_order"),
        ("Bash", {"command": "pytest -k OrderService.place -x"}, "place"),
        ("Grep", {"pattern": "is_dark_mode\\("}, "is_dark_mode"),
    ],
)
def test_commands_that_name_a_symbol_get_its_context(repo, tool, args, expect):
    out = _hook(repo, tool, **args)
    assert out is not None and expect in out


def test_gate_words():
    names = {"apply_discount": 1, "place": 1, "checkout": 2, "config": 9, "cart": 1}
    assert symbol_words("grep -rn apply_discount .", names) == ["apply_discount"]
    assert symbol_words("OrderService.place", names) == ["OrderService.place"]
    assert symbol_words("checkout flow", names) == ["checkout"]  # rare: 8 chars, 2 definitions
    assert symbol_words("config", names) == []  # common: 9 definitions
    assert symbol_words("cart", names) == []  # too short to be sure
    assert symbol_words("unknown_function_xq", names) == []
    assert symbol_words("Cart", names) == ["Cart"]  # capitalized: a class looked up on purpose
    assert symbol_words("git checkout -b fix", names, plain_words=False) == []  # a subcommand, not a symbol
    assert symbol_words("pytest -k apply_discount", names, plain_words=False) == ["apply_discount"]


def test_an_index_without_names_keeps_the_old_behaviour(repo):
    (repo / ".code-intel" / NAMES_FILE).unlink()
    assert _hook(repo, "Grep", pattern="apply_discount") is not None


def test_a_gated_out_call_imports_neither_kuzu_nor_pandas(repo):
    code = (
        "import json, sys\n"
        "from code_intel.agent.augmentation import augment_tool_call\n"
        f"out = augment_tool_call({{'tool_name': 'Bash', 'tool_input': {{'command': 'git status'}}}}, {str(repo)!r})\n"
        "print(json.dumps({'out': out, 'heavy': sorted(m for m in ('kuzu', 'pandas', 'bm25s') if m in sys.modules)}))\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).resolve().parents[2])
    assert json.loads(res.stdout.strip().splitlines()[-1]) == {"out": None, "heavy": []}
