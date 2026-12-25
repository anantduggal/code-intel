"""Who changes a symbol edits each line that uses it: `impact` names them all for a direct user, and in a file of tests, too."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import pytest

from code_intel.mcp import room
from code_intel.tests.differential import Repo, build
from code_intel.tests.test_every_call_place import _asked, _db, _told

LINES = ", ".join(map(str, range(5, 28)))
TEN = "5, 6, 7, 8, 9, 10, 11, 12, 13, 14, ... (23 places)"
SHOP = {
    "lib.py": "def price(x):\n    return x\n",
    "shop.py": "from lib import price\n\n\ndef order(x):\n" + "    price(x)\n" * 23,
    "far.py": "from shop import order\n\n\ndef ship(x):\n" + "    order(x)\n" * 23,
    "tests/test_lib.py": "from lib import price\n\n\ndef test_price():\n" + "    price(1)\n" * 23,
}


def _built(tmp_path: Path, files: dict[str, str]) -> Repo:
    repo = Repo(tmp_path / "repo")
    for name, text in files.items():
        repo.write(name, text)
    repo.commit("shop")
    build(repo.path, _db(repo), incremental=False)
    return repo


def _row(said: str, name: str) -> str:
    rows = [line for line in said.splitlines() if re.search(rf"\b{re.escape(name)}\b", line)]
    return next(line for line in rows if line.startswith((f"- `{name}`", name)))


def test_a_direct_user_has_every_line_and_one_further_away_the_first_ten(tmp_path: Path) -> None:
    repo = _built(tmp_path, SHOP)
    told, asked = _told(repo, "impact", symbol="price"), _asked(repo, "impact", "price")
    for name in ("order", "test_price"):
        assert _row(told, name).endswith(f" -- calls it directly at {LINES}") and LINES in _row(asked, name), (told, asked)
    assert TEN in _row(told, "ship")


@pytest.mark.parametrize(
    ("files", "target", "row"),
    [
        (
            {"lib.py": "def price(x):\n    return x\n", "tests/test_lib.py": "from lib import price\n\nLOW = price(1)\nHIGH = price(2)\n\n\ndef test_low():\n    assert LOW\n"},
            "lib.py:price:Function",
            "- `test_lib.py` -- uses it directly at 1, 3, 4",
        ),
        (
            {"package.json": '{"name": "shop"}', "lib.ts": "export function price(x: number) { return x }\n", "lib.test.ts": "import { price } from './lib'\n\ntest('low', () => {\n  expect(price(1)).toBe(1)\n  expect(price(2)).toBe(2)\n})\n"},
            "lib.ts:price:Function",
            "- `lib.test.ts` -- uses it directly at 1, 4, 5",
        ),
        (
            {"go.mod": "module shop\n\ngo 1.22\n", "lib.go": "package shop\n\nfunc price(x int) int { return x }\n", "lib_test.go": "package shop\n\nvar low = price(1)\nvar high = price(2)\n"},
            "lib.go:price:Function",
            "- `lib_test.go` -- uses it directly at 3, 4",
        ),
        (
            {"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n', "src/lib.rs": "pub const fn price(x: i32) -> i32 { x }\n", "tests/low.rs": "use shop::price;\n\nstatic LOW: i32 = price(1);\nstatic HIGH: i32 = price(2);\n"},
            "src/lib.rs:price:Function",
            "- `LOW`:3 -- calls it directly at 3, no test itself",
        ),
    ],
    ids=["Python", "TypeScript", "Go", "Rust"],
)  # fmt: skip
def test_a_file_of_tests_has_its_lines(tmp_path: Path, files: dict[str, str], target: str, row: str) -> None:
    said = _told(_built(tmp_path, files), "impact", symbol=target)
    assert row in said, said


def test_in_a_full_answer_the_lines_of_tests_go_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every row of the program and of the tests stays, and every line of the program; the tests have ten lines, or the file alone."""
    files = SHOP | {"tests/test_all.py": "from lib import price\n\n" + "price(2)\n" * 23}
    repo = _built(tmp_path, files)
    whole = _told(repo, "impact", symbol="price")
    of_tests = len(_row(whole, "test_all.py")) + len(LINES) - len(TEN)
    listed = [line for line in whole.split("(via).\n")[1].splitlines() if line and "Tests to run" not in line]
    monkeypatch.setattr(room, "ROOM", sum(len(line) + 1 for line in listed) - of_tests + 20)
    short = _told(repo, "impact", symbol="price")
    assert (
        "more, by file and line" not in short
        and _row(short, "order").endswith(f"at {LINES}")
        and _row(short, "ship") == _row(whole, "ship")
    )
    assert LINES in _row(whole, "test_price") and _row(whole, "test_all.py").endswith(f"at 1, {', '.join(map(str, range(3, 26)))}")
    assert TEN not in _row(whole, "test_price") and "tests/test_all.py" in short and "test_all.py`" not in short
    assert _row(short, "test_price").count(",") < _row(whole, "test_price").count(",") and "more lines in" not in whole
    assert re.search(r"\n\d+ more lines in 2 files use it directly, `code-intel impact lib.py:price:Function --json` has them all", short)
    # no room for the lines of the program, either: the answer has all its rows all the same
    monkeypatch.setattr(room, "ROOM", room.ROOM - len(LINES) + len(TEN) - 11)
    full = _told(repo, "impact", symbol="price")
    assert "Whole" in full and "more, by file and line" not in full and _row(full, "ship") == _row(whole, "ship")
    assert _row(full, "order").count(",") < _row(whole, "order").count(",")


def test_many_users_of_many_lines_leave_the_answer_its_size(tmp_path: Path) -> None:
    many = "".join(f"\n\ndef user_{n}(x):\n" + "    price(x)\n" * 40 for n in range(60))
    repo = _built(tmp_path, {"lib.py": SHOP["lib.py"], "shop.py": "from lib import price\n" + many})
    said = [line for line in _told(repo, "impact", symbol="price").splitlines() if line.startswith("- `user_")]
    in_full = [line for line in said if "places)" not in line]
    assert len(said) == 60 and 15 < len(in_full) < 30 and sum(map(len, said)) < 60 * 130 + 3_100


def test_the_lines_that_have_no_room_are_one_command_away(tmp_path: Path) -> None:
    repo = _built(tmp_path, {"lib.py": SHOP["lib.py"], "shop.py": "from lib import price\n\n\ndef order(x):\n" + "    price(x)\n" * 2_000})
    for said in (_told(repo, "impact", symbol="price"), _asked(repo, "impact", "price")):
        left = re.search(r"(\d+) more lines in 1 file use it directly, `code-intel (.+?)` has them all", " ".join(said.split()))
        assert left and 1_000 < int(left[1]) < 1_990, said[-600:]
        (row,) = json.loads(_asked(repo, *shlex.split(left[2])))["tiers"]["uses_it"]
        assert [line for line, *_ in row["called_at"]] == list(range(5, 2_005))
