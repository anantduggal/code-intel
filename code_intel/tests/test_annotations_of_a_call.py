"""Python: an annotation that comes, or that says the same type in other words, is no change for who calls the function."""

from __future__ import annotations

from pathlib import Path

from code_intel.pr.report import build_report
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_changed_fields import SPEC
from code_intel.tests.test_tier_rule import _built
from code_intel.tests.test_who_breaks import _users

BEFORE = (
    "from functools import lru_cache\nfrom typing import Any, Dict, List, Match, Optional\n\nimport a\nimport b\nfrom web import app\n\n\n"
)
#: By who uses it: a function before and after, and the use
SAME = {
    "comes": ("def comes_(n, *more, key=None):", "def comes_(n: int, *more: str, key: Any = None) -> int:", "price.comes_(1)"),
    "says_more": (
        "def says_more_(d: dict) -> List[dict]:",
        "def says_more_(d: Dict[str, Any]) -> list[dict[str, Any]]:",
        "price.says_more_({})",
    ),
    "other_words": ("def other_words_(n: Optional[int]) -> 'int':", "def other_words_(n: int | None) -> int:", "price.other_words_(1)"),
    "of_python": ("@lru_cache(None)\ndef of_python_(n):", "@lru_cache(None)\ndef of_python_(n: int) -> int:", "price.of_python_(1)"),
    "a_property": (
        "class A:\n    @property\n    def total(self):",
        "class A:\n    @property\n    def total(self) -> int:",
        "price.A().total",
    ),
    "a_method": ("class B:\n    def fill(self, n):", "class B:\n    def fill(self, n: int) -> None:", "price.B().fill(1)"),
}
OTHER = {
    "a_result": ("def a_result_(n) -> Match:", "def a_result_(n) -> Match | None:", "price.a_result_(1).group()"),
    "a_type": ("def a_type_(n: int):", "def a_type_(n: str):", "price.a_type_(1)"),
    "a_class_of_the_name": ("def a_class_(n: a.Order):", "def a_class_(n: b.Order):", "price.a_class_(None)"),
    "read_by_others": ("@app.get('/')\ndef read_(n):", "@app.get('/')\ndef read_(n: int):", "price.read_(1)"),
    "a_default": ("def a_default_(n, m=1):", "def a_default_(n: int, m: int):", "price.a_default_(1)"),
}
FIELD = ("size = 1", "size: int = 1")


def test_who_calls_it_is_told_of_another_type_and_not_of_one_that_only_comes(tmp_path: Path) -> None:
    cases = {**SAME, **OTHER}
    before, after = (
        {
            "a.py": "class Order:\n    pass\n",
            "b.py": "class Order:\n    pass\n",
            "web.py": "from fastapi import FastAPI\n\napp = FastAPI()\n",
            "price.py": BEFORE + "\n\n\n".join(f"{case[side]}\n{'        ' if 'self' in case[side] else '    '}return {side}" for case in cases.values()) + "\n",
            "box.py": f"from dataclasses import dataclass\n\n\n@dataclass\nclass Box:\n    {FIELD[side]}\n    note: str = ''\n",
            "use.py": "import later\nimport price\nfrom box import Box\n\n\n"
            + "\n\n".join(f"def {name}():\n    return {use}\n" for name, (_, _, use) in cases.items())
            + "\n\ndef builds():\n    return Box('a')\n\n\ndef newer():\n    return later.newer_()\n",
            "later.py": f"def newer_() -> {('int', 'str')[side]}:\n    return 1\n\n\nprint 'not of this Python'\n",
        }
        for side in (0, 1)
    )  # fmt: skip
    write_repo(tmp_path / "repo", before)
    git(tmp_path / "repo", "commit", "-q", "-m", "base")
    users = _users(build_report(_built(tmp_path, after), str(tmp_path / "repo"), SPEC))
    assert {name: said for name, said in users.items() if said != ("uses_it", "")} == {
        "a_result": ("may_not_fit", "`a_result_`: its return type changed"),
        "a_type": ("may_not_fit", "`a_type_`: its type of a parameter changed"),
        "a_class_of_the_name": ("may_not_fit", "`a_class_`: its type of a parameter changed"),
        "read_by_others": ("may_not_fit", "`read_`: its type of a parameter changed"),
        "a_default": ("will_break", "`a_default_`: missing required argument 'm'"),
        "newer": ("may_not_fit", "`newer_`: its return type changed"),
        "builds": ("will_break", "`Box`: what it gives to build one is refused now"),
    }
