"""eval/oracle/ts_calls_oracle.mjs writes the TypeScript truth table that eval/oracle/ts_truth.py scores against.

It runs only where Node and the TypeScript JS compiler API (5.x or 6.x) are installed. Set TS_ORACLE_TYPESCRIPT to the
package folder; otherwise the walker looks for `typescript` itself, and the tests skip when it finds none.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from eval.oracle.ts_truth import load_truth

pytestmark = pytest.mark.measuring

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


def _walk(tmp_path: Path, files: dict[str, str], *args: str) -> Path:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    repo = tmp_path / "shop"
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    out = tmp_path / "truth.tsv"
    run = subprocess.run(["node", str(WALKER), str(repo), "--out", str(out), *args], capture_output=True, text=True, timeout=120)
    if run.returncode == 2 and "cannot load typescript" in run.stderr:
        pytest.skip("no TypeScript 5.x/6.x compiler API: set TS_ORACLE_TYPESCRIPT")
    assert run.returncode == 0, run.stderr
    return out


@pytest.fixture
def truth(tmp_path: Path) -> Path:
    return _walk(tmp_path, FILES)


def test_sites_say_where_a_call_goes_or_why_nobody_can_tell(tmp_path: Path) -> None:
    source = """\
const cost = () => 1;
const make = () => cost;
export function pick(given: () => number) {
  const made = make();
  const same = cost;
  const own = () => 1;
  made();
  same();
  own();
  given();
}
"""
    sites = tmp_path / "sites.jsonl"
    _walk(tmp_path, {"src/pick.ts": source}, "--sites", str(sites))
    rows = {r["name"]: (r["targets"], r.get("why")) for r in map(json.loads, sites.read_text().splitlines())}
    assert rows == {
        "make": ([["src/pick.ts", 2, "make"]], None),
        "made": ([], "function value: local"),  # which function it holds is decided when the code runs
        "same": ([["src/pick.ts", 1, "cost"]], None),
        "own": ([["src/pick.ts", 6, "own"]], None),
        "given": ([], "parameter"),
    }


def test_a_name_taken_out_of_an_object_is_judged_as_the_member_it_names(tmp_path: Path) -> None:
    """``const { touch } = useModified(); touch()`` calls what ``useModified().touch()`` calls: each pair of lines, one answer."""
    source = """\
interface Board {
  save(): void;
}
function touch() {}
export function useModified() {
  const reset = () => 1;
  return { touch, reset, now: Date.now };
}
export function Page(board: Board, loose: any) {
  const { touch, reset: again, now } = useModified();
  const { save } = board;
  const { lost } = loose;
  touch();
  useModified().touch();
  again();
  useModified().reset();
  now();
  useModified().now();
  save();
  board.save();
  lost();
  loose.lost();
}
export function Row({ save }: Board, row: Board) {
  save();
  row.save();
}
export function Cell({ open }, [first]: (() => void)[]) {
  open();
  first();
}
export function Maybe(board: Partial<Board>) {
  const { save = touch } = board;
  save();
}
"""
    sites = tmp_path / "sites.jsonl"
    _walk(tmp_path, {"src/page.ts": source}, "--sites", str(sites))
    rows = [r for r in map(json.loads, sites.read_text().splitlines()) if r["name"] != "useModified"]
    said = {r["line"]: (r["targets"], r.get("why"), r.get("note")) for r in rows}
    pairs = {said[line][0][0][2] if said[line][0] else said[line][1]: (said[line], said[line + 1]) for line in (13, 15, 17, 19, 21, 25)}
    assert [taken for taken, _ in pairs.values()] == [member for _, member in pairs.values()]
    assert list(pairs) == ["touch", "reset", "now", "save", "unresolved"]
    assert said[13][0] == [["src/page.ts", 4, "touch"]] and said[15][0] == [["src/page.ts", 6, "reset"]]
    # a value passed in whose type names no member, and a place in a list: nobody can tell from here
    assert said[29][1] == said[30][1] == "parameter"
    assert said[34][0] == [["src/page.ts", 2, "save"], ["src/page.ts", 4, "touch"]]  # the one or the other


def test_a_method_named_call_is_no_call_through_a_function(tmp_path: Path) -> None:
    source = """\
class Client {
  call(name: string) {}
}
function send(name: string) {}
export function run(client: Client) {
  const own = new Client();
  own.call("a");
  client.call("b");
  send.call(null, "c");
}
"""
    sites = tmp_path / "sites.jsonl"
    _walk(tmp_path, {"src/client.ts": source}, "--sites", str(sites))
    rows = {r["line"]: (r["name"], r["targets"]) for r in map(json.loads, sites.read_text().splitlines())}
    method = [["src/client.ts", 2, "call"]]
    assert {line: rows[line] for line in (7, 8, 9)} == {
        7: ("call", method),
        8: ("call", method),
        9: ("send", [["src/client.ts", 4, "send"]]),
    }


def _edges(truth: Path) -> set[tuple[str, ...]]:
    rows = load_truth(truth, {"call", "new", "ref"}, lambda path: True)
    keys = ("caller_file", "caller_name", "caller_line", "callee_file", "callee_name", "callee_line", "kind")
    return {tuple(r[k] for k in keys) for r in rows}


def test_a_super_call_stands_in_the_constructor(tmp_path: Path) -> None:
    source = """class Base {}
class Kid
  extends Base {
  constructor() {
    super()
  }
}
"""
    sites = tmp_path / "sites.jsonl"
    _walk(tmp_path, {"src/kid.ts": source}, "--sites", str(sites))
    assert [(r["line"], r["targets"]) for r in map(json.loads, sites.read_text().splitlines())] == [(5, [["src/kid.ts", 1, "Base"]])]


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
