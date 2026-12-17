"""eval/oracle/ts_calls_oracle.mjs writes the TypeScript truth table that eval/oracle/ts_truth.py scores against.

It runs only where Node and the TypeScript JS compiler API (5.x or 6.x) are installed. Set TS_ORACLE_TYPESCRIPT to the
package folder; otherwise the walker looks for `typescript` itself, and the tests skip when it finds none.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from eval.oracle.ts_truth import load_truth

WALKER = Path(__file__).resolve().parents[2] / "eval" / "oracle" / "ts_calls_oracle.mjs"

FILES = {
    "src/cart.ts": """\
export function price(item: { cost: number }): number {
  return item.cost;
}

export class Cart {
  items: { cost: number }[] = [];
  total(): number {
    return this.items.map(price).reduce((a, b) => a + b, 0);
  }
}

export function checkout(): number {
  return new Cart().total();
}
""",
    "src/index.ts": "export { price as cost } from './cart';\n",
    "src/order.ts": """\
import { cost } from './index';

export const due = (item: { cost: number }) => cost(item);
export const pay = (items: { cost: number }[]) => items.map(cost);
""",
}


@pytest.fixture
def truth(tmp_path: Path) -> Path:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    repo = tmp_path / "shop"
    for rel, text in FILES.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    out = tmp_path / "truth.tsv"
    run = subprocess.run(["node", str(WALKER), str(repo), "--out", str(out)], capture_output=True, text=True, timeout=120)
    if run.returncode == 2 and "cannot load typescript" in run.stderr:
        pytest.skip("no TypeScript 5.x/6.x compiler API: set TS_ORACLE_TYPESCRIPT")
    assert run.returncode == 0, run.stderr
    return out


def _edges(truth: Path) -> set[tuple[str, ...]]:
    rows = load_truth(truth, {"call", "new", "ref"}, lambda path: True)
    keys = ("caller_file", "caller_name", "caller_line", "callee_file", "callee_name", "callee_line", "kind")
    return {tuple(r[k] for k in keys) for r in rows}


def test_each_site_binds_to_the_declaration_that_runs(truth: Path) -> None:
    assert _edges(truth) == {
        # `new Cart()` goes to the class, as in the TS plug-in; the library's map and reduce are left out
        ("src/cart.ts", "checkout", "12", "src/cart.ts", "Cart", "5", "new"),
        ("src/cart.ts", "checkout", "12", "src/cart.ts", "Cart.total", "7", "call"),
        # a function passed as a value is a reference, not a call
        ("src/cart.ts", "Cart.total", "7", "src/cart.ts", "price", "1", "ref"),
        # through an import of a renamed re-export, to the declaration; an arrow is named by its const
        ("src/order.ts", "due", "3", "src/cart.ts", "price", "1", "call"),
        # a reference has no signature to fall back on: only following the aliases reaches `price`
        ("src/order.ts", "pay", "4", "src/cart.ts", "price", "1", "ref"),
    }
