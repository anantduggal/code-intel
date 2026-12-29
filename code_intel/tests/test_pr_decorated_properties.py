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


@pytest.mark.parametrize("call", [True, False])
@pytest.mark.parametrize(
    ("imports", "decorator"),
    [
        ("", "property"),
        (_CACHED, "cached_property"),
        ("import functools", "functools.cached_property"),
        ("from django.utils.functional import cached_property", "cached_property"),
        ("from werkzeug.utils import cached_property", "cached_property"),
        ("from sqlalchemy.ext.hybrid import hybrid_property", "hybrid_property"),
        ("from pydantic import computed_field", "computed_field\n    @property"),
        ("import abc", "property\n    @abc.abstractmethod"),
        ("from typing import override", "override\n    @property"),
        ("import functools", "property\n    @functools.lru_cache"),
        ("from cached_property import cached_property", "cached_property"),
        ("", "property"),
        (
            "try:\n    from functools import cached_property\nexcept ImportError:\n    from backports.cached_property import cached_property",
            "cached_property",
        ),
        ("from functools import *", "cached_property"),
    ],
)
def test_library_property(tmp_path: Path, imports: str, decorator: str, call: bool) -> None:
    method = "    def fill(self):\n        return self.n\n"
    prop = f"    @{decorator}\n{method}"
    old, new = (method, prop) if call else (prop, method)
    files = {
        "box.py": imports + "\nclass Box:\n    n = 1\n" + old,
        "pay.py": "from box import Box\n\ndef use(b: Box):\n    return b.fill" + ("()" if call else " + 1") + "\n",
    }
    adapter, report = _changed(tmp_path, files, "box.py", (old, new))
    adapter.close()
    assert (_tier(report, "use") == "will_break") == (decorator != "hybrid_property")


@pytest.mark.parametrize(
    ("setup", "expr", "broken"),
    [
        ("", "lambda: 1", False),
        ("def f(): return 1", "f", False),
        ("class C: pass", "C", False),
        ("f = lambda: 1", "f", False),
        ("", "self.n", False),
        ("", "len([1])", True),
        ("", "self.n + 1", True),
        ("", "self.n", True),
    ],
)
def test_property_result(tmp_path: Path, setup: str, expr: str, broken: bool) -> None:
    init = "3" if broken else "lambda: 3"
    method = "    def fill(self):\n        return 3\n"
    prop = "    @property\n    def fill(self):\n        return " + expr + "\n"
    files = {
        "box.py": setup + f"\nclass Box:\n    def __init__(self): self.n = {init}\n" + method,
        "pay.py": "from box import Box\n\ndef use(b: Box):\n    return b.fill()\n",
    }
    adapter, report = _changed(tmp_path, files, "box.py", (method, prop))
    adapter.close()
    assert (_tier(report, "use") == "will_break") == broken


@pytest.mark.parametrize("overwrite", ['setattr(self, "n", 3)', "self.n = 3", "self.n, = (3,)"])
def test_replaced_callable(tmp_path: Path, overwrite: str) -> None:
    method = "    def fill(self): return 3\n"
    files = {
        "box.py": f"class Box:\n    def __init__(self):\n        self.n = lambda: 3\n        {overwrite}\n" + method,
        "pay.py": "from box import Box\n\ndef use(b: Box): return b.fill()\n",
    }
    adapter, report = _changed(tmp_path, files, "box.py", (method, "    @property\n    def fill(self): return self.n\n"))
    adapter.close()
    assert _tier(report, "use") == "will_break"


_WRAPS = "import functools\n\n\ndef logged(fn):\n    @functools.wraps(fn)\n    def inner(*args, **kwargs):\n        return fn(*args, **kwargs)\n    return inner\n"
_BARE = "def logged(fn):\n    def inner(*args, **kwargs):\n        return fn(*args, **kwargs)\n    return inner\n"
_SAME = "def logged(fn):\n    fn.seen = True\n    return fn\n"
_MADE = "import functools\n\n\ndef retry(times):\n    def around(fn):\n        @functools.wraps(fn)\n        def inner(*args, **kwargs):\n            return fn(*args, **kwargs)\n        return inner\n    return around\n"
_ASKS = "import functools\n\n\ndef logged(fn=None, *, level=1):\n    if fn is None:\n        return lambda f: logged(f, level=level)\n    @functools.wraps(fn)\n    def inner(*args, **kwargs):\n        return fn(*args, **kwargs)\n    return inner\n"
_DECORATORS = {
    "none": ("", "", {}),
    "lru_cache": ("from functools import lru_cache\n", "@lru_cache", {}),
    "lru_cache(maxsize=None)": ("from functools import lru_cache\n", "@lru_cache(maxsize=None)", {}),
    "functools.lru_cache()": ("import functools\n", "@functools.lru_cache()", {}),
    "functools.cache": ("import functools\n", "@functools.cache", {}),
    "own, wraps, same file": (_WRAPS, "@logged", {}),
    "own, bare, same file": (_BARE, "@logged", {}),
    "own, gives it back": (_SAME, "@logged", {}),
    "own, wraps, imported": ("from deco import logged\n", "@logged", {"deco.py": _WRAPS}),
    "own, by module": ("import deco\n", "@deco.logged", {"deco.py": _WRAPS}),
    "own, made by a call": (_MADE, "@retry(3)", {}),
    "own, made, imported": ("from deco import retry\n", "@retry(times=3)", {"deco.py": _MADE}),
    "own, with or without a call": (_ASKS, "@logged", {}),
    "own, with a call": (_ASKS, "@logged(level=2)", {}),
    "outside, plain": ("from tenacity import retry\n", "@retry", None),
    "outside, by a call": ("from tenacity import retry, stop\n", "@retry(stop=3)", None),
    "outside, by module": ("import sentry_sdk\n", "@sentry_sdk.trace", None),
    "outside, module and call": ("import celery\n", "@celery.shared_task(bind=False)", None),
    "final": ("from typing import final\n", "@final", {}),
    "override": ("from typing import override\n", "@override", {}),
}


@pytest.mark.parametrize("name", _DECORATORS)
@pytest.mark.parametrize("prop", ["property", "cached_property"])
@pytest.mark.parametrize("call", [False, True])
@pytest.mark.parametrize("stacked", [False, True])
def test_wrapped_method(tmp_path: Path, name: str, prop: str, call: bool, stacked: bool) -> None:
    imports, decorator, helpers = _DECORATORS[name]
    body = "    def fill(self): return 3\n"
    method = (f"    {decorator}\n" if decorator else "") + body
    getter = f"    @{prop}\n" + (method if stacked else body)
    old, new = (method, getter) if call else (getter, method)
    files = {
        "box.py": _CACHED + imports + "\nclass Box:\n" + old,
        "pay.py": "from box import Box\n\ndef use(b: Box): return b.fill" + ("()" if call else " + 1") + "\n",
        **(helpers or {}),
    }
    adapter, report = _changed(tmp_path, files, "box.py", (old, new))
    adapter.close()
    assert _tier(report, "use") == "will_break"
