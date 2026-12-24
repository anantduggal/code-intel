"""``import shop`` and then ``shop.auth.Token``: the package never names ``auth``, but Python puts a module there when any file loads it, and only then."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import run_replay
from code_intel.tests.graph_fixture import build_python_graph

AUTH = "class Token:\n    def ask(self): ...\n\n    @classmethod\n    def make(cls): return cls()\n\n\ndef give(): return Token()\n\n\nMAIN = Token()\n"
SHOP = {
    "shop/__init__.py": "from .sales import sell\n",
    "shop/sales.py": "from .auth import Token\n\n\ndef sell(): ...\n",
    "shop/auth.py": AUTH,
}
APP = "import shop\n\n\n"
USES = {
    "made": ("def use(): shop.auth.Token().ask()", {}, {"Token", "Token.ask"}),
    "a class method": ("def use(): shop.auth.Token.make().ask()", {}, {"Token.make", "Token.ask"}),
    "a function": ("def use(): shop.auth.give().ask()", {}, {"give", "Token.ask"}),
    "a value": ("def use(): shop.auth.MAIN.ask()", {}, {"Token.ask"}),
    "a parameter": ("def use(t: shop.auth.Token = shop.auth.MAIN): t.ask()", {}, {"Token.ask"}),
    "a package below": (
        "def use(): shop.deep.low.Token().ask()",
        {"shop/deep/__init__.py": "", "shop/deep/low.py": AUTH, "shop/sales.py": "import shop.deep.low\n\n\ndef sell(): ...\n"},
        {"Token", "Token.ask"},
    ),
    "a folder and a file of one name": (
        "def use(): shop.auth.Token().ask()",
        {"shop/auth/__init__.py": "class Token:\n    def ask(self): self.other()\n\n    def other(self): ...\n"},
        {"Token", "Token.ask"},
    ),
    "loaded by a file beside it": (
        "import other\n\n\ndef use(): shop.auth.Token().ask()",
        {"shop/__init__.py": "", "other.py": "import shop.auth\n"},
        {"Token", "Token.ask"},
    ),
    "a value of the package has the name": (
        "def use(): shop.auth.ask()",
        {"shop/__init__.py": "from .sales import sell\nfrom .auth import MAIN as auth\n"},
        {"Token.ask"},
    ),
    "a function of the package has the name": (
        "def use(): shop.auth()",
        {"shop/__init__.py": "from .auth import auth\n", "shop/auth.py": f"{AUTH}\n\ndef auth(): ...\n"},
        {"auth"},
    ),
}


def _built(root: Path, use: str, files: dict[str, str]):
    return build_python_graph(root, {**SHOP, **files, "app.py": f"{APP}{use}\n"}, dead_code=False)


def _ran(root: Path) -> set[str]:
    """What ``use`` runs of the package when Python runs it."""
    look = (
        "import sys\nimport app\nseen = set()\n"
        "def look(frame, event, arg):\n    by = frame.f_back\n"
        "    if event == 'call' and by is not None and by.f_code.co_name == 'use': seen.add(frame.f_code.co_qualname)\n"
        "sys.setprofile(look)\napp.use()\nsys.setprofile(None)\nprint(*sorted(seen))"
    )
    env = {**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
    return set(
        subprocess.run(
            [sys.executable, "-c", look], cwd=root, env=env, capture_output=True, text=True, check=True, timeout=30
        ).stdout.split()
    )


@pytest.mark.parametrize(("use", "files", "called"), USES.values(), ids=USES)
def test_a_module_that_the_package_loads_without_a_name(tmp_path: Path, use: str, files: dict[str, str], called: set[str]) -> None:
    graph = _built(tmp_path, use, files)
    calls = {e.target_id for e in graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")}
    assert {target.split(":")[1] for target in calls} == called
    assert _ran(tmp_path) <= called  # a class without a constructor of its own runs nothing when it is made
    assert "shop/auth/__init__.py" not in files or not [target for target in calls if target.startswith("shop/auth.py")]


@pytest.mark.parametrize("bound", ["auth = object()", "for auth in (1, 2): ...", "import json as auth", "from json import loads as auth"])
def test_a_name_that_the_package_binds_itself_is_not_the_module(tmp_path: Path, bound: str) -> None:
    graph = _built(
        tmp_path,
        "class Mine(shop.auth.Token): ...\n\n\ndef use(): shop.auth.Token().ask()",
        {"shop/__init__.py": f"from .sales import sell\n{bound}\n"},
    )
    assert not [e.target_id for e in graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")]
    assert "shop/auth.py:Token:Class" not in {e.target_id for e in graph.get_edges(EdgeType.EXTENDS)}


def test_a_base_class_there(tmp_path: Path) -> None:
    graph = _built(tmp_path, "class Mine(shop.auth.Token): ...", {})
    assert [e.target_id for e in graph.get_edges(EdgeType.EXTENDS)] == ["shop/auth.py:Token:Class"]


def test_a_module_that_nothing_loads_is_not_there(tmp_path: Path) -> None:
    graph = _built(
        tmp_path, "class Mine(shop.auth.Token): ...\n\n\ndef use(): shop.auth.Token().ask()", {"shop/sales.py": "def sell(): ...\n"}
    )
    assert not [e.target_id for e in graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")]
    assert "shop/auth.py:Token:Class" not in {e.target_id for e in graph.get_edges(EdgeType.EXTENDS)}
    with pytest.raises(subprocess.CalledProcessError) as error:
        _ran(tmp_path)
    assert "has no attribute 'auth'" in error.value.stderr  # so says Python


def test_a_module_that_only_somebody_else_loads(tmp_path: Path) -> None:
    """``app`` fails alone and runs where ``main`` has loaded the module before: a link says which function a line means, not that the line
    runs, and this one can mean no other."""
    main = "import shop.auth\nimport app\n\napp.use()\nprint(app.shop.auth.Token.ask.__qualname__)\n"
    graph = _built(tmp_path, "def use(): shop.auth.Token().ask()", {"shop/__init__.py": "", "main.py": main})
    calls = graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")
    assert {e.target_id for e in calls} == {"shop/auth.py:Token:Class", "shop/auth.py:Token.ask:Method"}
    with pytest.raises(subprocess.CalledProcessError):
        _ran(tmp_path)
    assert subprocess.run([sys.executable, "main.py"], cwd=tmp_path, capture_output=True, text=True).stdout == "Token.ask\n"


def test_an_update_sees_the_first_file_load_the_module_and_the_last_one_stop(tmp_path: Path) -> None:
    """No line of app.py or of the module changes in any step."""
    none = "def sell(): ...\n"
    files = {**SHOP, "shop/sales.py": none, "app.py": f"{APP}class Mine(shop.auth.Token): ...\n\n\ndef use(): shop.auth.Token().ask()\n"}
    steps = run_replay(
        tmp_path,
        [
            ("one loads it", lambda repo: repo.write("shop/sales.py", SHOP["shop/sales.py"])),
            ("a second one does", lambda repo: repo.write("more.py", "from shop import auth\n")),
            # what starts the program can load auth before app runs, so it is still the target
            ("the first stops", lambda repo: repo.write("shop/sales.py", none)),
            ("the last one goes", lambda repo: (repo.path / "more.py").unlink()),
            ("a new one, by a module below", lambda repo: repo.write("less.py", "def f():\n    from shop.auth import give\n")),
        ],
        initial_files=files,
    )
    assert [step.db_diff for step in steps] == [""] * 5 and all(step.incremental_path_taken for step in steps)
    found = [
        (
            {e.target_id.split(":")[1] for e in step.incremental.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")},
            {e.target_id.split(":")[1] for e in step.incremental.get_edges(EdgeType.EXTENDS)},
        )
        for step in steps
    ]
    there = ({"Token", "Token.ask"}, {"Token"})
    assert found[:3] == [there] * 3 and found[3][0] == set() and "Token" not in found[3][1] and found[4] == there


def test_an_update_sees_the_module_come_and_the_name_taken(tmp_path: Path) -> None:
    files = {**SHOP, "app.py": f"{APP}def use(): shop.auth.Token().ask()\n"}
    del files["shop/auth.py"]
    steps = run_replay(
        tmp_path,
        [
            ("the module comes", lambda repo: repo.write("shop/auth.py", AUTH)),
            ("the name is taken", lambda repo: repo.write("shop/__init__.py", "from .sales import sell\nauth = object()\n")),
            ("and given back", lambda repo: repo.write("shop/__init__.py", SHOP["shop/__init__.py"])),
        ],
        initial_files=files,
    )
    assert [step.db_diff for step in steps] == [""] * 3
    found = [
        {e.target_id.split(":")[1] for e in step.incremental.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")} for step in steps
    ]
    assert found == [{"Token", "Token.ask"}, set(), {"Token", "Token.ask"}]
