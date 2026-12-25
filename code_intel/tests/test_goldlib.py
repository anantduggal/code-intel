"""eval/tool_golden/goldlib: reading code-intel replies back into symbols (path:Qual) and scoring them per op.

Shared by eval/agent_ab/diagnose_misses.py (why an agent run missed) and the per-tool golden eval. A reply line
like ``- convert [src/pkg/types.py:6]`` names a def by file and line, not by qualified name, so the parser maps the
line to the innermost enclosing def with the AST; scoring then compares path:Qual sets."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.measuring

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval" / "tool_golden"))

import goldlib  # noqa: E402  # pyright: ignore[reportMissingImports]  # eval/tool_golden, on sys.path above

SRC = (
    "class ParamType:\n"
    "    def fail(self, msg):\n"
    "        raise ValueError(msg)\n"
    "\n"
    "class Choice(ParamType):\n"
    "    def convert(self, v):\n"
    "        self.fail('bad')\n"
    "\n"
    "def split_opt(opt):\n"
    "    return opt[:1], opt[1:]\n"
)


@pytest.fixture
def idx(tmp_path):
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text("")
    (tmp_path / "src" / "pkg" / "types.py").write_text(SRC)
    return goldlib.RepoIndex(tmp_path)


def _q(op, truth, **kw):
    return {
        "id": "q",
        "op": op,
        "scope": ["src/"],
        "truth": truth,
        "target": {"path": "src/pkg/types.py", "qual": "ParamType.fail", "kind": "Method"},
        **kw,
    }


def test_callers_reply_lines_map_to_enclosing_defs(idx):
    reply = (
        "# Context: fail\n## Callers (1)\n- convert [src/pkg/types.py:6] (confidence: 1.0)\n"
        "## Callees (0)\n- split_opt [src/pkg/types.py:9]\n"
    )
    s = goldlib.score(_q("callers", ["src/pkg/types.py:Choice.convert"]), reply, idx)
    assert s["metric"] == 1.0 and s["exact"]  # the callees section is not read for a callers question
    s = goldlib.score(_q("callees", ["src/pkg/types.py:split_opt"]), reply, idx)
    assert s["metric"] == 1.0


def test_cypher_ids_and_file_ids(idx):
    reply = "| col_0 |\n| --- |\n| src/pkg/types.py:Choice:Class |\n| src/pkg/types.py:types.py:File |\n"
    q = _q("cypher", ["src/pkg/types.py:Choice", "src/pkg/types.py:types.py"], target=None)
    assert goldlib.score(q, reply, idx)["metric"] == 1.0


def test_impact_is_f1_at_k_and_ignores_file_rows(idx):
    reply = (
        "## WILL BREAK (3)\n- types.py [src/pkg/types.py] (depth: 1, via IMPORTS)\n"
        "- convert [src/pkg/types.py:6] (depth: 1)\n- split_opt [src/pkg/types.py:9] (depth: 2)\n"
    )
    s = goldlib.score(_q("impact", ["src/pkg/types.py:Choice.convert"], k=10), reply, idx)
    assert s["recall_at_k"] == 1.0 and s["precision_at_k"] == 0.5 and s["file_items"] == 1


def test_find_ranks_numbered_hits(idx):
    reply = "1. ParamType [src/pkg/types.py:1]\n2. split_opt [src/pkg/types.py:9]\n"
    s = goldlib.score({"op": "find", "truth": ["src/pkg/types.py:split_opt"]}, reply, idx)
    assert s["rank"] == 2 and not s["hit1"] and s["hit5"] and s["rr"] == 0.5
