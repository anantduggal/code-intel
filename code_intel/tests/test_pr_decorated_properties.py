"""Check the actual value read or called through a decorated method."""

from pathlib import Path

import pytest

from code_intel.tests.test_changed_fields import _changed, _tier

_CACHED = "from functools import cached_property\n"
_WRAPPER = "def mine(f):\n    def found(obj):\n        return f(obj)\n    return cached_property(found)\n"


@pytest.mark.parametrize(
    ("helper", "decorator", "before", "value", "call", "broken"),
    [
        (_WRAPPER, "mine", "@cached_property", "3", False, False),
        ("from helpers import mine as keep\n", "keep", "@property", "3", False, False),
        ("from functools import cached_property as remember\n", "remember", "@property", "3", False, False),
        ("def property(f):\n    return f\n", "property", "@cached_property", "3", False, True),
        (
            "class mine:\n    def __init__(self, f): self.f = f\n    def __get__(self, obj, owner): return self.f(obj)\n",
            "mine",
            "@property",
            "3",
            False,
            False,
        ),
        ("def mine(f):\n    if f.__name__:\n        return property(f)\n    return f\n", "mine", "@property", "3", False, False),
        ("def mine(f):\n    return f\n", "mine", "@property", "3", False, True),
        (
            "class mine:\n    def __new__(cls, f): return f\n    def __get__(self, obj, owner): return 10\n",
            "mine",
            "",
            "3",
            True,
            False,
        ),
        (_WRAPPER, "mine", "", "3", True, True),
        ("", "property", "", "lambda: 3", True, False),
        ("", "property", "", "3", True, True),
        ("def mine(f):\n    return f\n", "mine\n    @property", "@cached_property", "3", False, False),
    ],
)
def test_project_property(tmp_path: Path, helper: str, decorator: str, before: str, value: str, call: bool, broken: bool) -> None:
    old = f"    {before}\n" if before else ""
    method = "    def fill(self):\n        return "
    files = {
        "helpers.py": _CACHED + _WRAPPER,
        "box.py": _CACHED + helper + "\nclass Box:\n" + old + method + "3\n",
        "pay.py": "from box import Box\n\ndef use(b: Box):\n    return b.fill" + ("()" if call else " + 1") + "\n",
    }
    adapter, report = _changed(tmp_path, files, "box.py", (old + method + "3", f"    @{decorator}\n{method}{value}"))
    adapter.close()
    assert _tier(report, "use") is not None
    assert (_tier(report, "use") == "will_break") == broken
