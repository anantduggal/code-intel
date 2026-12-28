"""A file typed through another file's imports is traced again only when those imports now bind something else.

``import stock`` then ``stock.other()`` reads the package's imports. An edit of stock/a.py resolves the package's imports
again (one of them follows a.py's own import), and they bind what they bound: the file that reads the package has nothing
new to see. Django's ``django/db/models/__init__.py`` is such a package: an edit of ``query.py`` traced 219 more files
through it. Each replay checks the incremental build against a full build of the same commit, on every stored column.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import pytest

from code_intel.constants import EdgeType
from code_intel.freshness import refresh
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, StepResult, run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.import_resolver import _ImportChoices
from pipeline.py_imports import ImportChoice
from pipeline.symbol_table import SymbolTable

A = "from stock.b import helper\n\n\nclass Cart:\n    def total(self):\n        return {total}\n"
BASE = {
    "stock/__init__.py": "from stock.a import helper\nfrom stock.c import other\n",
    "stock/a.py": A.format(total=1),
    "stock/b.py": "def helper():\n    return 1\n",
    "stock/c.py": "def other():\n    return 1\n\n\ndef helper():\n    return 2\n",
    "use.py": "import stock\n\n\ndef run():\n    return stock.other()\n\n\ndef help_():\n    return stock.helper()\n",
}


@pytest.fixture
def traced(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """The files each incremental build traces."""
    seen: list[set[str]] = []
    real = refresh.trace_calls

    def spy(
        graph: KnowledgeGraph, symbols: SymbolTable, root: Path, changed_files: Iterable[str] | None = None, **more: Any
    ) -> KnowledgeGraph:
        files = set(changed_files or ())
        seen.append(files)
        return real(graph, symbols, root, changed_files=files, **more)

    monkeypatch.setattr(refresh, "trace_calls", spy)
    return seen


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def _replay(tmp_path: Path, base: dict[str, str], *edits: dict[str, str]) -> list[StepResult]:
    steps = run_replay(tmp_path, [("base", _writer(base)), *((f"edit {n}", _writer(e)) for n, e in enumerate(edits))])
    for step in steps:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert step.strict == [], (step.name, [str(v) for v in step.strict])
        assert step.db_diff == "", (step.name, step.db_diff)
        for path in step.tracked:
            assert step.incremental.files_reading({path}) == step.full.files_reading({path}), (step.name, path)
        assert step.incremental.import_digests(step.tracked) == step.full.import_digests(step.tracked), step.name
    assert all(step.incremental_path_taken for step in steps[1:])
    return steps


def _calls(graph: KnowledgeGraph, caller: str) -> set[str]:
    return {e.target_id for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.source_id == caller}


def test_readers_of_a_package_wait_for_its_imports_to_change(tmp_path: Path, traced: list[set[str]]) -> None:
    edits = [{"stock/a.py": A.format(total=2)}, {"stock/a.py": A.format(total=3) + "\n\ndef more():\n    return 1\n"}]
    _replay(tmp_path, BASE, *edits)
    assert traced[-len(edits) :] == [{"stock/a.py"}] * 2  # nobody else can see either (pipeline.py_shown)
    _replay(tmp_path / "helper", BASE, {"stock/a.py": A.format(total=1).replace("import helper", "import helper as helper")})
    assert traced[-1] == {"stock/a.py", "stock/__init__.py"}  # which still binds what it did, so its readers have nothing new to see


def test_readers_of_a_package_follow_an_import_that_moved(tmp_path: Path, traced: list[set[str]]) -> None:
    moved = {"stock/a.py": A.format(total=1).replace("stock.b", "stock.c")}
    first, last = _replay(tmp_path, BASE, moved)
    assert _calls(first.incremental, "use.py:help_:Function") == {"stock/b.py:helper:Function"}
    assert _calls(last.incremental, "use.py:help_:Function") == {"stock/c.py:helper:Function"}
    assert "use.py" in traced[-1]


def test_readers_of_a_package_follow_a_name_that_gets_another_choice(tmp_path: Path, traced: list[set[str]]) -> None:
    """The imports resolve to what they did. What else the name may be stands beside them (decision 0149)."""
    either = "try:\n    from stock.c import helper\nexcept ImportError:\n    from stock.b import helper\n"
    first, last = _replay(tmp_path, BASE, {"stock/a.py": A.format(total=1).replace("from stock.b import helper\n", either)})
    assert _calls(first.incremental, "use.py:help_:Function") == {"stock/b.py:helper:Function"}
    assert _calls(last.incremental, "use.py:help_:Function") == {"stock/b.py:helper:Function", "stock/c.py:helper:Function"}
    assert "use.py" in traced[-1]


def test_readers_follow_an_import_that_binds_only_after_the_edit(tmp_path: Path) -> None:
    base = {
        "stock/__init__.py": "",
        "stock/a.py": "LIMIT = 1\n",
        "stock/box.py": "from stock.a import Cart\n\n\nclass Box:\n    cart: Cart\n",
        "use.py": "from stock.box import Box\n\n\ndef run(b: Box):\n    return b.cart.total()\n",
    }
    _, last = _replay(tmp_path, base, {"stock/a.py": "LIMIT = 1\n\n\nclass Cart:\n    def total(self):\n        return 1\n"})
    assert _calls(last.incremental, "use.py:run:Function") == {"stock/a.py:Cart.total:Method"}


def test_two_names_from_one_module_are_told_apart(tmp_path: Path, traced: list[set[str]]) -> None:
    """Storage keeps one edge per (file, target), so the stored edges of ``from stock.a import LOW, HIGH`` are fewer than
    the resolved ones. That is no move."""
    base = {**BASE, "stock/__init__.py": BASE["stock/__init__.py"] + "from stock.a import LOW, HIGH\n"}
    base["stock/a.py"] += "\nif True:\n    LOW = 1\n    HIGH = 2\n"
    _replay(tmp_path, base, {"stock/a.py": base["stock/a.py"].replace("LOW = 1", "LOW = None")})
    assert "stock/__init__.py" in traced[-1]
    assert "use.py" not in traced[-1]


@pytest.mark.parametrize("names", ["*", "Cart"])
def test_an_import_through_a_package_follows_a_module_that_is_new(tmp_path: Path, names: str) -> None:
    """stock/__init__.py takes Cart from stock.box, which only now becomes a package. Neither the new file nor use.py names
    the other: what leads from one to the other is what stock/__init__.py imports."""
    base = {
        "stock/__init__.py": f"from .box import {names}\n",
        "stock/box/core.py": "class Cart:\n    def total(self):\n        return 1\n",
        "use.py": "from stock import Cart\n\n\ndef run():\n    return Cart().total()\n",
        "again.py": "from use import Cart\n\n\ndef more():\n    return Cart().total()\n",
    }
    steps = _replay(tmp_path, base, {"stock/box/__init__.py": "from .core import Cart\n"})
    total = "stock/box/core.py:Cart.total:Method"
    assert [total in _calls(steps[-1].incremental, caller) for caller in ("use.py:run:Function", "again.py:more:Function")] == [True, True]


#: a file with an import of two choices and a call on ``self`` that nothing answers: each is an entry stored with the file
DECODER = """from errors import Broken

try:
    import fast as codec
except ImportError:
    import slow as codec


class Decoder:
    def decode(self, data):
        return self.unpack(data)
"""


@pytest.mark.parametrize(
    "errors",
    ["class Broken(Exception):\n    code = 2\n", "from slow import Broken\n", "Other = 1\n"],
    ids=["its imports bind what they bound", "an import now leads elsewhere", "an import binds nothing"],
)
def test_what_is_stored_with_a_file_keeps_its_order(tmp_path: Path, errors: str) -> None:
    base = {
        "errors.py": "class Broken(Exception):\n    code = 1\n",
        "fast.py": "def go():\n    return 1\n",
        "slow.py": "class Broken(Exception):\n    pass\n\n\ndef go():\n    return 2\n",
        "decoder.py": DECODER,
    }
    _replay(tmp_path, base, {"errors.py": errors}, {"errors.py": base["errors.py"]})


#: Modules in which ``a`` may come from several places, over more than one module.
SEVERAL_CHOICES = {
    "one of them twice": "from lib import a\ntry:\n    from pkg.shop import a\nexcept ImportError:\n    from lib import a\n",
    "one that comes back here": "from pkg.user import a\ntry:\n    from lib import a\nexcept ImportError:\n    from pkg.shop import a\n",
}


@pytest.mark.parametrize("compat", SEVERAL_CHOICES.values(), ids=SEVERAL_CHOICES)
def test_what_is_noted_of_imports_is_the_same_whoever_is_resolved(tmp_path: Path, traced: list[set[str]], compat: str) -> None:
    """``pkg.api`` hands on a name with several choices and is read again for ``Shop``: what is noted of its imports is as before, so nobody reads
    it again for that."""
    shop = "class a:\n    pass\n\n\nclass Shop:\n    def go(self):\n        return 1\n"
    base = {
        "pkg/__init__.py": "",
        "pkg/shop.py": shop,
        "pkg/compat.py": compat,
        "pkg/api.py": "from pkg.compat import a\nfrom pkg.shop import Shop\n",
        "pkg/user.py": "from pkg.api import a\n\n\ndef run():\n    return a()\n",
        "pkg/other.py": "from pkg.api import a\n\n\ndef go():\n    return a()\n",
    }
    _replay(tmp_path, base, {"pkg/shop.py": shop + "\n    def more(self):\n        return 2\n"})
    assert traced[-1] == {"pkg/shop.py", "pkg/api.py"}


ONE_FUNCTION_MORE = "\n\ndef more():\n    return 5\n"
#: ``pkg.either`` takes ``x`` from ``pkg.a``, where it is a module, or from ``pkg.b``.
HANDED_ON = {
    "pkg/__init__.py": "",
    "pkg/b.py": "class x:\n    def run():\n        return 0\n",
    "pkg/c.py": "def run():\n    return 1\n",
    "pkg/d.py": "def run():\n    return 2\n",
    "pkg/either.py": "try:\n    from pkg.a import x\nexcept ImportError:\n    from pkg.b import x\n\n\ndef use():\n    return x.run()\n",
    "pkg/reader.py": "from pkg.either import x\n\n\ndef go():\n    return x.run()\n",
}
ONE_PARAMETER_MORE = ("run()", "run(deep=None)")


@pytest.mark.parametrize(
    ("edited", "old", "new", "leads_to"),
    [
        pytest.param("pkg/either.py", "def use", "def more():\n    return 5\n\n\ndef use", "pkg/c.py", id="the file that has the choice"),
        pytest.param("pkg/b.py", *ONE_PARAMETER_MORE, "pkg/c.py", id="one of the places"),
        pytest.param("pkg/c.py", *ONE_PARAMETER_MORE, "pkg/c.py", id="the module that is handed on"),
        pytest.param("pkg/a.py", "c as x", "d as x", "pkg/d.py", id="who hands it on takes another"),
    ],
)
@pytest.mark.parametrize("module_as", ["import pkg.c as x", "from pkg import c as x"])
def test_an_update_keeps_the_calls_of_a_module_that_is_handed_on(
    tmp_path: Path, module_as: str, edited: str, old: str, new: str, leads_to: str
) -> None:
    """After an edit of any of the files ``x.run()`` leads to the function of that module, as in a whole build."""
    base = {**HANDED_ON, "pkg/a.py": module_as + "\n"}
    *_, last = _replay(tmp_path, base, {edited: base[edited].replace(old, new, 1)})
    for caller in ("pkg/either.py:use:Function", "pkg/reader.py:go:Function"):
        assert f"{leads_to}:run:Function" in _calls(last.incremental, caller)


def test_an_update_drops_the_calls_of_a_module_that_is_gone(tmp_path: Path) -> None:
    base = {**HANDED_ON, "pkg/a.py": "import pkg.c as x\n"}
    _, last = run_replay(tmp_path, [("base", _writer(base)), ("pkg.c goes", lambda repo: (repo.path / "pkg/c.py").unlink())])
    assert last.incremental_path_taken and last.diff.empty and last.strict == [] and last.db_diff == ""
    assert _calls(last.incremental, "pkg/reader.py:go:Function") == {"pkg/b.py:x.run:Method"}


#: A module that has ``x`` by what a function of it imports, or only looks as if it had.
IN_A_FUNCTION = {
    "a plain function": "def init():\n{0}    return x\n",
    "global": "def init():\n    global x\n{0}",
    "its own __getattr__": "def __getattr__(name):\n{0}    return x\n",
    "a value beside it": "x = None\n\n\ndef init():\n{0}    return x\n",
    "the value that it gives back": "def init():\n{0}    return x\n\n\nx: object = init()\n",
}


@pytest.mark.parametrize("taken_from", ["pkg.either", "pkg.a"], ids=["of two places", "of one place"])
@pytest.mark.parametrize("lazy", IN_A_FUNCTION.values(), ids=IN_A_FUNCTION)
def test_an_update_hands_on_what_a_function_imports_as_a_build_does(tmp_path: Path, lazy: str, taken_from: str) -> None:
    taker = "try:\n    from pkg.lazy import x\nexcept ImportError:\n    from pkg.b import x\n\n\ndef go():\n    return x.run()\n"
    base = {
        **HANDED_ON,
        "pkg/a.py": "import pkg.c as x\n",
        "pkg/lazy.py": lazy.format(f"    from {taken_from} import x\n"),
        "pkg/taker.py": taker,
    }
    _replay(tmp_path, base, *({path: base[path] + ONE_FUNCTION_MORE} for path in ("pkg/taker.py", "pkg/lazy.py", "pkg/a.py")))


BY_GLOBAL = "def init():\n    global x\n    from pkg.{0} import x\n"
#: What stands between ``pkg.a`` and ``pkg.either``, which does not say that it reads ``pkg.a``.
BETWEEN = {
    "a function": {"pkg/lazy.py": BY_GLOBAL.format("a")},
    "two functions": {"pkg/lazy.py": BY_GLOBAL.format("second"), "pkg/second.py": BY_GLOBAL.format("a")},
    "a function and a module": {"pkg/lazy.py": "from pkg.second import x\n", "pkg/second.py": BY_GLOBAL.format("a")},
    "a function and a choice": {
        "pkg/lazy.py": HANDED_ON["pkg/either.py"].replace("pkg.a", "pkg.second"),
        "pkg/second.py": BY_GLOBAL.format("a"),
    },
}
TAKES_C, TAKES_D = "import pkg.c as x\n", "import pkg.d as x\n"
#: A star import that may not run, so that each name is asked for in every star import beside it, too.
PERHAPS = "try:\n    from pkg.extra import *\nexcept ImportError:\n    pass\n"
#: Who hands ``x`` on: the file that is edited, and what is there before.
GIVES = {
    "a module": ("pkg/a.py", {"pkg/a.py": TAKES_C}),
    "a star import, later": ("pkg/shelf.py", {"pkg/a.py": "from pkg.b import x\nfrom pkg.shelf import *\n" + PERHAPS, "pkg/shelf.py": ""}),
    "a star import far off, later": (
        "pkg/shelf.py",
        {
            "pkg/a.py": "from pkg.b import x\nfrom pkg.shop import *\n" + PERHAPS,
            "pkg/shop.py": "from pkg.shelf import *\n",
            "pkg/shelf.py": "",
        },
    ),
}


@pytest.mark.parametrize(
    ("gives", "between"),
    [
        *(("a module", between) for between in BETWEEN),
        ("a star import, later", "a function"),
        ("a star import far off, later", "two functions"),
    ],
)
def test_an_update_follows_a_name_there_and_back(tmp_path: Path, gives: str, between: str) -> None:
    """What hands ``x`` on takes another module, then that is taken back, with an edit in between that changes nothing for ``x``. Each time all who
    come by it are read again, over whatever files it goes, and each file is noted to have read what it is in a whole build."""
    path, files = GIVES[gives]
    taker = {"pkg/either.py": HANDED_ON["pkg/either.py"].replace("pkg.a", "pkg.lazy")}
    base = {
        **HANDED_ON,
        "pkg/extra.py": "y = 1\n",
        **files,
        **BETWEEN[between],
        **taker,
        "pkg/behind.py": HANDED_ON["pkg/reader.py"].replace("either", "reader"),
    }
    quiet = [{name: base[name] + ONE_FUNCTION_MORE} for name in ("pkg/either.py", "pkg/reader.py")]
    _replay(tmp_path, base, {path: TAKES_D}, quiet[0], {path: files[path]}, quiet[1], {path: TAKES_D})


def test_what_functions_hand_on_is_gone_through_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each of 60 modules takes ``x`` in a function from the one before it: whether that counts is asked once for each, not once more for all behind it."""
    asked, real = [0], _ImportChoices._open

    def counted(self: _ImportChoices, choice: ImportChoice, taken: tuple[str, str] | None) -> bool:
        asked[0] += 1
        return real(self, choice, taken)

    monkeypatch.setattr(_ImportChoices, "_open", counted)
    lazy = "def go():\n    from pkg.m{0:02} import x\n    return x.run()\n"
    build_python_graph(
        tmp_path,
        {"pkg/__init__.py": "", "pkg/m00.py": HANDED_ON["pkg/b.py"], **{f"pkg/m{n:02}.py": lazy.format(n - 1) for n in range(1, 61)}},
    )
    assert asked[0] == 60


def test_a_long_chain_of_modules_that_import_in_functions_is_followed(tmp_path: Path) -> None:
    lazy = "def go():\n    from pkg.m{0} import x\n    return x.run()\n"
    base = {"pkg/__init__.py": "", "pkg/m400.py": HANDED_ON["pkg/b.py"], **{f"pkg/m{n}.py": lazy.format(n + 1) for n in range(400)}}
    _replay(tmp_path, base, {"pkg/m0.py": base["pkg/m0.py"] + "\n\ndef more():\n    return 5\n"})


#: ``pkg.f`` takes ``x`` from ``pkg.a``, and others take it from ``pkg.f``, each in another way.
TWO_AT_ONCE = {
    "pkg/__init__.py": "",
    "pkg/b.py": HANDED_ON["pkg/b.py"],
    "pkg/c.py": "def run():\n    return 1\n\n\nclass K:\n    def run(self):\n        return 1\n",
    "pkg/d.py": "def run():\n    return 2\n\n\nclass K:\n    def run(self):\n        return 2\n",
    "pkg/f.py": "from pkg.a import x\n\n\ndef make():\n    return x.K()\n\n\ndef lazy():\n    from pkg.a import x as y\n\n    return y\n\n\ndef alone():\n    return 0\n",
    "pkg/g.py": "from pkg.f import x\n",
    "by_name.py": "from pkg.f import x\n\n\ndef go():\n    return x.run()\n",
    "by_a_call.py": "from pkg.f import make\n\n\ndef go():\n    return make().run()\n",
    "by_a_lazy_call.py": "from pkg.f import lazy\n\n\ndef go():\n    return lazy().run()\n",
    "by_a_star.py": "from pkg.f import *\n\n\ndef go():\n    return x.run()\n",
    "by_its_module.py": "import pkg.f\n\n\ndef go():\n    return pkg.f.x.run()\n",
    "by_another.py": "from pkg.g import x\n\n\ndef go():\n    return x.run()\n",
    "of_another_name.py": "from pkg.f import alone\n\n\ndef go():\n    return alone()\n",
}


@pytest.mark.parametrize(
    ("take", "hand_on", "made", "leads_to"),
    [
        (
            "import pkg.c as x",
            "try:\n    from pkg.a import x\nexcept ImportError:\n    from pkg.b import x\n",
            "x.K()",
            "pkg/d.py:run:Function",
        ),
        ("from pkg.c import K as x", "from pkg.a import x\n", "x()", "pkg/d.py:K.run:Method"),
    ],
    ids=["a module, in a try", "a class"],
)
def test_files_edited_at_once_are_followed_through_each_other(
    tmp_path: Path, traced: list[set[str]], take: str, hand_on: str, made: str, leads_to: str
) -> None:
    """``pkg.a`` gives another ``x``, and ``pkg.f``, which hands it on, gets a function more in the same update."""
    f = TWO_AT_ONCE["pkg/f.py"].replace("from pkg.a import x\n", hand_on).replace("x.K()", made)
    base = {**TWO_AT_ONCE, "pkg/a.py": take + "\n", "pkg/f.py": f}
    edited = {
        "pkg/a.py": take.replace("pkg.c", "pkg.d") + "\n",
        **{path: base[path] + ONE_FUNCTION_MORE for path in ("pkg/f.py", "pkg/g.py")},
    }
    *_, last = _replay(tmp_path, base, edited)
    for reader in ("by_name.py", "by_a_star.py", "by_its_module.py", "by_another.py"):
        assert leads_to in _calls(last.incremental, f"{reader}:go:Function"), reader
    assert "pkg/d.py:K.run:Method" in _calls(last.incremental, "by_a_call.py:go:Function")
    assert "by_a_lazy_call.py" in traced[-1]
    assert "of_another_name.py" not in traced[-1]


def test_files_edited_at_once_are_followed_through_a_name_that_nobody_lists(tmp_path: Path, traced: list[set[str]]) -> None:
    """Who takes a name that ``pkg.f`` only has by its ``__getattr__`` cannot be found by that name: all who read ``pkg.f`` are read again."""
    any_name = "\n\ndef __getattr__(name):\n    return x\n"
    base = {**TWO_AT_ONCE, "pkg/a.py": "from pkg.c import K as x\n", "pkg/f.py": TWO_AT_ONCE["pkg/f.py"] + any_name}
    base["by_any_name.py"] = "from pkg.f import some\n\n\ndef go():\n    return some().run()\n"
    _replay(tmp_path, base, {"pkg/a.py": "from pkg.d import K as x\n", "pkg/f.py": base["pkg/f.py"] + ONE_FUNCTION_MORE})
    assert "by_any_name.py" in traced[-1]


@pytest.mark.parametrize("lazy", IN_A_FUNCTION.values(), ids=IN_A_FUNCTION)
def test_an_edit_inside_a_function_is_followed_to_who_takes_what_it_imports(tmp_path: Path, lazy: str) -> None:
    """The text of ``pkg.lazy`` says that ``init`` is another thing now, and not that ``x`` is."""
    taker = "try:\n    from pkg.lazy import x\nexcept ImportError:\n    from pkg.b import x\n\n\ndef go():\n    return x.run()\n"
    base = {
        **HANDED_ON,
        "pkg/a.py": "import pkg.c as x\n",
        "pkg/lazy.py": lazy.format("    from pkg.either import x\n"),
        "pkg/taker.py": taker,
    }
    base["pkg/other.py"] = HANDED_ON["pkg/either.py"].replace("pkg.a", "pkg.e")
    base["pkg/e.py"] = "import pkg.d as x\n"
    *_, last = _replay(tmp_path, base, {"pkg/lazy.py": base["pkg/lazy.py"].replace("pkg.either", "pkg.other")})
    assert "pkg/d.py:run:Function" in _calls(last.incremental, "pkg/taker.py:go:Function")


def test_files_edited_at_once_that_give_each_other_nothing_are_read_alone(tmp_path: Path, traced: list[set[str]]) -> None:
    base = {**TWO_AT_ONCE, "pkg/a.py": "import pkg.c as x\n"}
    _replay(tmp_path, base, {f: base[f] + ONE_FUNCTION_MORE for f in ("pkg/a.py", "pkg/f.py", "pkg/g.py")})
    assert traced[-1] == {"pkg/a.py", "pkg/f.py", "pkg/g.py"}


@pytest.mark.parametrize("beside", ["a file comes", "a file goes"])
def test_files_edited_at_once_with_one_that_comes_or_goes(tmp_path: Path, beside: str) -> None:
    base = {**TWO_AT_ONCE, "pkg/a.py": "import pkg.c as x\n", "pkg/old.py": "def old():\n    return 1\n"}

    def edit(repo: Repo) -> None:
        repo.write("pkg/a.py", "import pkg.d as x\n")
        repo.write("pkg/f.py", base["pkg/f.py"] + ONE_FUNCTION_MORE)
        repo.write("pkg/new.py", "def new():\n    return 1\n") if beside == "a file comes" else (repo.path / "pkg/old.py").unlink()

    _, last = run_replay(tmp_path, [("base", _writer(base)), ("edit", edit)])
    assert last.incremental_path_taken and last.diff.empty and last.strict == [] and last.db_diff == ""
