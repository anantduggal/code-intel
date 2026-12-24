"""Names that reach a file through ``from module import *``: the call links as it does through a named import."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, call_pairs
from pipeline.call_tracer import MAY_RUN

CORE = "class Client:\n    def get(self):\n        return 1\n\n\ndef fetch():\n    return Client()\n"
USE = "import pkg\n\n\ndef use():\n    client = pkg.Client()\n    client.get()\n    pkg.fetch()\n"
STAR = "from ._core import *\n"
ALL = {"_core.py:Client:Class", "_core.py:Client.get:Method", "_core.py:fetch:Function"}


def _used(tmp_path, files: dict[str, str]) -> set[str]:
    """What ``use`` in app.py calls, without the package's folder."""
    return _calls(build_python_graph(tmp_path / "repo", files, dead_code=False))


def _calls(graph: KnowledgeGraph) -> set[str]:
    return {t.removeprefix("src/").removeprefix("pkg/") for s, t in call_pairs(graph) if s == "app.py:use:Function"}


CASES = {
    "import pkg": {"pkg/__init__.py": STAR, "app.py": USE},
    "import pkg as p": {"pkg/__init__.py": STAR, "app.py": USE.replace("import pkg", "import pkg as p").replace("pkg.", "p.")},
    "absolute star": {"pkg/__init__.py": "from pkg._core import *\n", "app.py": USE},
    "a star of a star": {"pkg/__init__.py": "from .api import *\n", "pkg/api.py": STAR, "app.py": USE},
    "a star of a named import": {"pkg/__init__.py": "from .api import *\n", "pkg/api.py": "from ._core import Client, fetch\n", "app.py": USE},
    "listed in __all__": {"pkg/__init__.py": STAR + '\n__all__ = ["Client", "fetch"]\n', "app.py": USE},
    "in a try": {"pkg/__init__.py": "try:\n    from ._core import *\nexcept ImportError:\n    pass\n", "app.py": USE},
    "the caller's own star": {"pkg/__init__.py": STAR, "app.py": "from pkg import *\n" + USE.replace("import pkg\n", "").replace("pkg.", "")},
    "a cycle of stars": {"pkg/__init__.py": "from .api import *\nfrom ._core import *\n", "pkg/api.py": "from . import *\n", "app.py": USE},
}  # fmt: skip


@pytest.mark.parametrize("files", CASES.values(), ids=CASES)
def test_a_name_from_a_star_import_is_linked(tmp_path, files):
    assert _used(tmp_path, {"pkg/_core.py": CORE, **files}) == ALL


def test_a_package_under_src(tmp_path):
    files = {"src/pkg/__init__.py": "from pkg._core import *\n", "src/pkg/_core.py": CORE, "app.py": USE}
    assert _used(tmp_path, files) == ALL


def test_a_declared_type_and_a_value_come_through_too(tmp_path):
    use = "import pkg\nfrom pkg import *\n\n\ndef use(one: pkg.Client, two: Client):\n    {}.get()\n"
    for name, receiver in {"dotted": "one", "bare": "two", "value": "pkg.shared", "bare value": "shared"}.items():
        files = {"pkg/__init__.py": STAR, "pkg/_core.py": CORE + "\n\nshared = Client()\n", "app.py": use.format(receiver)}
        assert _used(tmp_path / name, files) == {"_core.py:Client.get:Method"}, name


OTHER = "def fetch():\n    return 2\n"
PLAIN = "import pkg\n\n\ndef use():\n    pkg.fetch()\n"
WHICH = {
    "the last star wins": ("from ._core import *\nfrom ._other import *\n", OTHER, {"_other.py:fetch:Function"}),
    "a star that does not list it": ("from ._core import *\nfrom ._other import *\n", '__all__ = ["x"]\n' + OTHER, {"_core.py:fetch:Function"}),
    "a star module without it": ("from ._core import *\nfrom ._other import *\n", "x = 1\n", {"_core.py:fetch:Function"}),
    "a star module that sets it to something else": ("from ._core import *\nfrom ._other import *\n", "fetch = len\n", {"_other.py:fetch:Constant"}),
    "the package's own name": ("from ._core import *\n\nfetch = len\n", OTHER, {"__init__.py:fetch:Constant"}),
    "a star after the package's own name": ("fetch = len\nfrom ._core import *\n", OTHER, {"_core.py:fetch:Function"}),
    "a star after it that lacks the name": ("fetch = len\nfrom ._other import *\n", "x = 1\n", {"__init__.py:fetch:Constant"}),
    "a star after it that may not run": ("fetch = len\ntry:\n    from ._core import *\nexcept ImportError:\n    pass\n", OTHER, {"__init__.py:fetch:Constant"}),
    "a star module with a star after it": ("from ._other import *\n", "fetch = len\nfrom ._core import *\n", {"_core.py:fetch:Function"}),
    "two that take it from each other": ("fetch = len\nfrom ._other import *\n", "fetch = max\nfrom . import *\n", {"__init__.py:fetch:Constant"}),
    "the package's own import": ("from ._core import *\nfrom ._other import fetch\n", OTHER, {"_other.py:fetch:Function"}),
    "a list that can't be read": ("from ._other import *\n", "import os\n__all__ = os.listdir()\n" + OTHER, {"_other.py:fetch:Function"}),
}  # fmt: skip


@pytest.mark.parametrize(("init", "other", "called"), WHICH.values(), ids=WHICH)
def test_which_definition_a_star_import_binds(tmp_path, init, other, called):
    """A name for something the repository does not hold (``fetch = len``) is what is called there."""
    assert _used(tmp_path, {"pkg/__init__.py": init, "pkg/_core.py": CORE, "pkg/_other.py": other, "app.py": PLAIN}) == called


OWN = "\n\ndef use():\n    fetch()\n"
AFTER = {
    "in the file": {"pkg/__init__.py": "", "app.py": "fetch = len\nfrom pkg._core import *\n" + OWN},
    "by its name": {"pkg/__init__.py": "fetch = len\nfrom ._core import *\n", "app.py": "from pkg import fetch\n" + OWN},
    "through one more module": {
        "pkg/__init__.py": "from .api import fetch\n",
        "pkg/api.py": "fetch = len\nfrom ._core import *\n",
        "app.py": "from pkg import fetch\n" + OWN,
    },
}


@pytest.mark.parametrize("files", AFTER.values(), ids=AFTER)
def test_a_star_import_after_a_name_takes_it_over(tmp_path, files):
    assert _used(tmp_path, {"pkg/_core.py": CORE, **files}) == {"_core.py:fetch:Function"}


def test_a_star_import_without_the_name_leaves_it(tmp_path):
    files = {"pkg/__init__.py": "fetch = len\nfrom ._core import *\n", "pkg/_core.py": "x = 1\n", "app.py": "from pkg import fetch\n" + OWN}
    assert _used(tmp_path, files) == {"__init__.py:fetch:Constant"}


@pytest.mark.parametrize("listed", ["", '__all__ = ["_hidden"]\n'], ids=["private", "listed"])
def test_a_private_name_comes_only_when_listed(tmp_path, listed):
    core = listed + "def _hidden():\n    return 1\n"
    files = {"pkg/__init__.py": STAR, "pkg/_core.py": core, "app.py": "import pkg\n\n\ndef use():\n    pkg._hidden()\n"}
    assert _used(tmp_path, files) == ({"_core.py:_hidden:Function"} if listed else set())


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the file that calls."""
    steps = run_replay(
        tmp_path,
        [
            ("the name is not there", _writer({"pkg/__init__.py": STAR, "pkg/_core.py": "x = 1\n", "app.py": PLAIN})),
            ("it comes", _writer({"pkg/_core.py": OTHER})),
            ("a list hides it", _writer({"pkg/_core.py": '__all__ = ["x"]\n' + OTHER})),
            ("the list goes", _writer({"pkg/_core.py": OTHER})),
            ("a later star has it", _writer({"pkg/__init__.py": STAR + "from ._other import *\n", "pkg/_other.py": OTHER})),
            ("the later star drops it", _writer({"pkg/_other.py": "x = 1\n"})),
            ("the star reads a module that is not there", _writer({"pkg/__init__.py": "from ._new import *\n"})),
            ("the module comes", _writer({"pkg/_new.py": OTHER})),
        ],
    )
    core, other, new = ({f"{m}.py:fetch:Function"} for m in ("_core", "_other", "_new"))
    assert [_calls(s.full) for s in steps] == [set(), core, set(), core, other, core, set(), new]
    for step in steps[1:]:
        assert step.incremental_path_taken, step.name
        assert not {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}, step.name


def _users(tmp_path, files: dict[str, str], *modules: str) -> dict[str, set[str]]:
    """Which ``tool`` a file calls that has the star import of each module; the files ask in this order."""
    users = {f"use{n}_{m}.py": f"from {m} import *\n\n\ndef use():\n    tool()\n" for n, m in enumerate(modules)}
    pairs = call_pairs(build_python_graph(tmp_path, {**files, **users}, dead_code=False))
    return {m: {t.split(":")[0] for s, t in pairs if s == f"use{n}_{m}.py:use:Function"} for n, m in enumerate(modules)}


TOOL = "def tool(): ...\n"


@pytest.mark.parametrize("last", ["", TOOL])
def test_star_imports_in_a_circle(tmp_path, last):
    """Each file asks on its own: that one search came back to a file says nothing about what the file has."""
    ring = {f"r{i}.py": "".join(f"from r{j} import *\n" for j in range(12) if j != i) for i in range(12)}
    found = {"r11.py"} if last else set()
    assert _users(tmp_path / "ring", {**ring, "r11.py": ring["r11.py"] + last}, "r0", "r5") == {"r0": found, "r5": found}
    files = {"a.py": "from b import *\n", "b.py": "from c import *\nfrom a import *\n", "c.py": last}
    found = {"c.py"} if last else set()
    assert _users(tmp_path / "b", files, "b", "a") == _users(tmp_path / "a", files, "a", "b") == {"a": found, "b": found}


def test_the_last_star_import_wins_at_every_depth(tmp_path):
    files = {"m.py": "from b import *\nfrom a import *\n", "a.py": "from c import *\nfrom b import *\n", "b.py": TOOL, "c.py": TOOL}
    names: dict[str, object] = {}
    for name in "cbam":
        names[name] = names[files[f"{name}.py"].split()[-3]] if "import" in files[f"{name}.py"] else f"{name}.py"
    assert _users(tmp_path, files, "m") == {"m": {names["m"]}}


def test_a_long_chain_of_star_imports(tmp_path):
    chain = {f"m{i}.py": f"from m{i + 1} import *\n" for i in range(400)}
    assert _users(tmp_path, {**chain, "m400.py": TOOL}, "m0") == {"m0": {"m400.py"}}


OPTIONAL = "try:\n    from ._fast import *\nexcept ImportError:\n    from ._core import *\n"
SETTINGS = "from ._core import *\n\ntry:\n    from ._fast import *\nexcept ImportError:\n    pass\n"
ASKS = {
    "dotted": PLAIN,
    "by name": "from pkg import fetch\n\n\ndef use():\n    fetch()\n",
    "by a star": "from pkg import *\n\n\ndef use():\n    fetch()\n",
}
SURE_CORE, SURE_FAST = {("_core.py:fetch", 1.0)}, {("_fast.py:fetch", 1.0)}
EITHER = {("_core.py:fetch", MAY_RUN), ("_fast.py:fetch", MAY_RUN)}
CHOICES = {
    "in try and except": ({"__init__": OPTIONAL, "_fast": OTHER}, EITHER),
    "an override that may be missing": ({"__init__": SETTINGS, "_fast": OTHER}, EITHER),
    "in if and else": ({"__init__": "import os\n\nif os.name == 'nt':\n    from ._fast import *\nelse:\n    from ._core import *\n", "_fast": OTHER}, EITHER),
    "behind another star": ({"__init__": "from ._api import *\n", "_api": OPTIONAL, "_fast": OTHER}, EITHER),
    "behind a star that a list limits": (
        {"__init__": "from ._api import *\n", "_api": "from ._any import *\n\n__all__ = ['fetch']\n", "_any": OPTIONAL, "_fast": OTHER},
        EITHER,
    ),
    "only one has the name": ({"__init__": OPTIONAL, "_fast": "x = 1\n"}, SURE_CORE),
    "one that is not in the repository": ({"__init__": OPTIONAL}, {("_core.py:fetch", MAY_RUN)}),
    "a later one that is not in the repository": ({"__init__": "from ._core import *\nfrom os.path import *\n"}, {("_core.py:fetch", MAY_RUN)}),
    "an earlier one that is not in the repository": ({"__init__": "from os.path import *\nfrom ._core import *\n"}, SURE_CORE),
    "a branch, then one for sure": ({"__init__": OPTIONAL + "\nfrom ._fast import *\n", "_fast": OTHER}, SURE_FAST),
}  # fmt: skip


def _links(graph: KnowledgeGraph) -> set[tuple[str, float]]:
    calls = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:use:Function"]
    return {(e.target_id.removeprefix("pkg/").rsplit(":", 1)[0], e.confidence) for e in calls}


@pytest.mark.parametrize("app", ASKS.values(), ids=ASKS)
@pytest.mark.parametrize(("package", "links"), CHOICES.values(), ids=CHOICES)
def test_star_imports_of_which_one_runs(tmp_path, package, links, app):
    files = {"app.py": app, **{f"pkg/{name}.py": text for name, text in {"_core": CORE, **package}.items()}}
    assert _links(build_python_graph(tmp_path, files, dead_code=False)) == links


LISTS = {
    "an empty list": ("__all__ = []\n", SURE_CORE),
    "a list set again": ('__all__ = ["fetch"]\n__all__ = ["x"]\n', SURE_CORE),
    "a list set again, with it": ('__all__ = ["x"]\n__all__ = ["fetch"]\n', SURE_FAST),
    "a list added to": ('__all__ = ["x"]\n__all__ += ["fetch"]\n', SURE_FAST),
}


@pytest.mark.parametrize("app", ASKS.values(), ids=ASKS)
@pytest.mark.parametrize(("listed", "links"), LISTS.values(), ids=LISTS)
def test_a_star_import_takes_what_the_last_list_holds(tmp_path, listed, links, app):
    init = "from ._core import *\nfrom ._fast import *\n"
    files = {"pkg/__init__.py": init, "pkg/_core.py": CORE, "pkg/_fast.py": listed + "x = 1\n" + OTHER, "app.py": app}
    assert _links(build_python_graph(tmp_path, files, dead_code=False)) == links


def test_what_one_function_imports_itself_takes_a_name_of_a_star_import_from_no_other(tmp_path):
    app = "from pkg import *\n\n\ndef other():\n    from slow import fetch\n    fetch()\n\n\ndef use():\n    fetch()\n"
    steps = run_replay(
        tmp_path,
        [("the star brings it", _writer({"pkg/_core.py": CORE})), ("no more", _writer({"pkg/_core.py": "x = 1\n"}))],
        initial_files={"pkg/__init__.py": STAR, "pkg/_core.py": "x = 1\n", "slow.py": OTHER, "app.py": app},
    )
    assert _calls(steps[0].full) == {"_core.py:fetch:Function"}
    assert {t for s, t in call_pairs(steps[0].full) if s == "app.py:other:Function"} == {"slow.py:fetch:Function"}
    assert [step.name for step in steps if step.db_diff] == []


@pytest.mark.parametrize("app", ASKS.values(), ids=ASKS)
def test_an_update_follows_an_optional_star_import(tmp_path, app):
    steps = run_replay(
        tmp_path,
        [
            ("both", _writer({"pkg/__init__.py": OPTIONAL, "pkg/_core.py": CORE, "pkg/_fast.py": OTHER, "app.py": app})),
            ("the first drops the name", _writer({"pkg/_fast.py": "x = 1\n"})),
            ("the first has it again", _writer({"pkg/_fast.py": OTHER})),
            ("a list hides it", _writer({"pkg/_fast.py": "__all__ = []\n" + OTHER})),
            ("no branch any more", _writer({"pkg/__init__.py": STAR, "pkg/_fast.py": OTHER})),
        ],
    )
    assert [_links(s.full) for s in steps] == [EITHER, SURE_CORE, EITHER, SURE_CORE, SURE_CORE]
    for step in steps[1:]:
        assert step.incremental_path_taken, step.name
        assert _links(step.incremental) == _links(step.full), step.name
