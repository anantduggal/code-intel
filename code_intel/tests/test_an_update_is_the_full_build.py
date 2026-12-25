"""After every update the graph is the one that a full build of the same files gives, in every stored column.

Each case below is one way in which an update once differed, and has a repository of its own. That costs a few builds more than one
history for all of them, and it has to: an update does much of its work for the whole project or not at all (it looks for routes,
derives overrides, asks who can see an edit), so of two cases that share a project one does that work for the other, and a fault
that only one of them would show stays unseen.

A new case: files at the first commit, then what changes in each step (None: the file goes), and what the graph has to say, so that it
cannot be equal by being empty.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, StepResult, run_replay
from code_intel.tests.graph_fixture import call_pairs
from code_intel.tests.test_imports_across_projects import HERE, LAYOUTS, USER, _graph_says, _repository

Files = dict[str, str | bytes | None]
#: A step in which nothing of the graph changes: the update gives what the first build gave.
NOTHING: Files = {"notes.txt": "nothing of the graph's\n"}
#: Beside each case, for an update of which more than ``MAX_CHANGED_FILE_SHARE`` of the files changed is a full build.
BESIDE_IT = {f"beside/n{n}.py": "" for n in range(16)}


@dataclass(frozen=True)
class Case:
    files: dict[str, str]
    steps: list[Files] = field(default_factory=list)


def _replay(tmp_path: Path, case: Case) -> list[StepResult]:
    """Each step of a case as an update and as a full build, which have to say the same."""

    def step(changed: Files):
        def apply(repo: Repo) -> None:
            for path, text in changed.items():
                if text is None:
                    (repo.path / path).unlink()
                elif isinstance(text, bytes):
                    (repo.path / path).write_bytes(text)
                else:
                    repo.write(path, text)

        return apply

    done = run_replay(
        tmp_path, [(f"step {n}", step(changed)) for n, changed in enumerate(case.steps)], initial_files={**case.files, **BESIDE_IT}
    )
    for one in done:
        assert one.incremental_path_taken, one.name
        assert one.strict == [], one.name
        assert one.db_diff == "", one.name
    return done


def _targets(graph: KnowledgeGraph, source: str, edge_type: EdgeType) -> set[str]:
    return {e.target_id for e in graph.get_edges(edge_type=edge_type, source_id=source)}


def _routes(graph: KnowledgeGraph) -> set[tuple[str, str]]:
    return {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.ROUTES_TO)}


# -- calls ----------------------------------------------------------------------------------------------------------

# Storage keeps one link for each caller and callee, and an update derives what a call may run from the stored one. Two calls in
# one method reach the same method: the stored link has to carry the mark of either.
_CATALOG = """\
class Catalog:
    def items(self) -> list[str]:
        return []


class Remote(Catalog):
    def items(self) -> list[str]:
        return ["remote"]


class Router(Catalog):
    def __init__(self, remote: Catalog) -> None:
        self._remote = remote

    def _source(self) -> Catalog:
        return self._remote

    def items(self) -> list[str]:
        source = self._source()
        if source is not self._remote:
            return source.items()
        return self._remote.items()
"""
_NOTE = "def note() -> str:\n    return 'catalog'\n"
DISPATCH = Case(
    {"dispatch/__init__.py": "", "dispatch/catalog.py": _CATALOG, "dispatch/note.py": _NOTE},
    [{"dispatch/note.py": _NOTE + "# nothing calls this\n"}],
)


def test_a_method_that_calls_its_base_twice_still_reaches_the_overrides(tmp_path: Path) -> None:
    steps = _replay(tmp_path, DISPATCH)
    calls = steps[0].incremental.get_edges(edge_type=EdgeType.CALLS, source_id="dispatch/catalog.py:Router.items:Method")
    derived = {e.target_id for e in calls if (e.metadata or {}).get("resolution_tier") == "override_dispatch"}
    assert "dispatch/catalog.py:Remote.items:Method" in derived


# A bare Python call binds to Python only. A full build traces Python when the Go is there and the TypeScript is not; an update
# has every language at hand (dify: ``raise TimeoutError(...)`` went to a TypeScript class of that name).
_PICK = 'def pick(code: str) -> str:\n    if not code:\n        raise TimeoutError("no such language")\n    return code\n'
OTHER_LANGUAGE = Case(
    {
        "picks/__init__.py": "",
        "picks/pick.py": _PICK,
        "picks/errors.ts": "export class TimeoutError {}\n",
        "picks/load.py": "def load():\n    return Default()\n",
        "picks/go.mod": "module picks\n\ngo 1.22\n",
        "picks/settings.go": "package picks\n\nfunc Default() int { return 1 }\n",
    },
    [{"picks/pick.py": _PICK + "# codes are ISO 639-1\n"}],
)


def test_a_python_call_binds_nothing_of_another_language(tmp_path: Path) -> None:
    steps = _replay(tmp_path, OTHER_LANGUAGE)
    for graph in (steps[0].incremental, steps[0].full):
        assert graph.get_node("picks/errors.ts:TimeoutError:Class") and graph.get_node("picks/settings.go:Default:Function")
        assert _targets(graph, "picks/pick.py:pick:Function", EdgeType.CALLS) == set()
        assert _targets(graph, "picks/load.py:load:Function", EdgeType.CALLS) == set()


# A new or removed method is reached through its class, never by its bare name: by a subclass that another file declares, and by
# a return type that a third one declares.
_CART = "class Cart:\n    def total(self):\n        return 1\n"
METHODS = Case(
    {
        "methods/__init__.py": "",
        "methods/cart.py": _CART,
        "methods/a.py": "from methods.cart import Cart\n\n\nclass Basket(Cart):\n    pass\n",
        "methods/x.py": "from methods.a import Basket\n\n\ndef x():\n    return Basket().get()\n",
        "methods/make.py": "from methods.cart import Cart\n\n\ndef make_cart() -> Cart:\n    return Cart()\n",
        "methods/c.py": "from methods.make import make_cart\n\n\ndef go():\n    return make_cart().get()\n",
    },
    [{"methods/cart.py": _CART + "\n    def get(self):\n        return 2\n"}, {"methods/cart.py": _CART}],
)


def test_a_method_that_comes_or_goes_reaches_its_callers(tmp_path: Path) -> None:
    steps = _replay(tmp_path, METHODS)
    callers = {
        ("methods/x.py:x:Function", "methods/cart.py:Cart.get:Method"),
        ("methods/c.py:go:Function", "methods/cart.py:Cart.get:Method"),
    }
    assert [callers <= call_pairs(step.incremental) for step in steps] == [True, False]


# A name that no field had so far is looked for in every file that says it, and one of these is in Latin-1 (pylint). The update that
# brought the field failed there, and the whole graph was built anew.
_SAYS_IT = "# caf\xe9\n\n\ndef ask(box):\n    return box.height\n".encode("latin-1")
LATIN = Case(
    {"latin/__init__.py": "", "latin/shelf.py": "class Shelf:\n    pass\n"},
    [{"latin/asks.py": _SAYS_IT}, {"latin/shelf.py": "class Shelf:\n    height: int = 1\n"}],
)


def test_a_new_field_is_looked_for_in_a_file_that_is_not_utf8(tmp_path: Path) -> None:
    _replay(tmp_path, LATIN)


# ``RENDER = 1`` that becomes ``def RENDER()`` keeps its name, and a bare ``RENDER()`` elsewhere has a candidate now. A bare
# ``MAKE()`` that reached the only other ``MAKE`` has two.
_CONSTANTS = "RENDER = 1\nBUILD = 2\nMAKE = 3\n"
_DEFINITIONS = "def RENDER():\n    return 1\n\n\nclass BUILD:\n    pass\n\n\ndef MAKE():\n    return 3\n"
KINDS = Case(
    {
        "kinds/__init__.py": "",
        "kinds/helpers.py": _CONSTANTS,
        "kinds/other.py": "def MAKE():\n    return 30\n",
        "kinds/bare_call.py": "def f():\n    return RENDER()\n",
        "kinds/bare_class.py": "def f():\n    return BUILD()\n",
        "kinds/bare_ambiguous.py": "def f():\n    return MAKE()\n",
    },
    [{"kinds/helpers.py": _DEFINITIONS}, {"kinds/helpers.py": _CONSTANTS}, {"kinds/helpers.py": _DEFINITIONS}],
)


def test_a_name_that_changes_its_kind_is_a_changed_name(tmp_path: Path) -> None:
    steps = _replay(tmp_path, KINDS)
    link = ("kinds/bare_call.py:f:Function", "kinds/helpers.py:RENDER:Function")
    assert [link in call_pairs(step.incremental) for step in steps] == [True, False, True]


# Files that import another module's name, define it themselves or take it from outside are left alone; a bare call that has
# two candidates now, and an import through a chain of modules, are not.
_FMT = "def fmt(x):\n    return str(x)\n"
_TOTAL = _FMT + "\n\ndef render_total(x):\n    return x\n"
NAMES = Case(
    {
        "bound/__init__.py": "",
        "bound/helpers.py": _FMT,
        "bound/other.py": "def render_total(x):\n    return -x\n",
        "bound/reexp/__init__.py": "from .inner import *  # noqa\n",
        "bound/reexp/inner.py": "from bound.helpers import fmt, render_total  # noqa\n",
        "bound/via_chain.py": "from bound.reexp import render_total\n\n\ndef f():\n    return render_total(1)\n",
        "bound/rel.py": "from .helpers import render_total\n",
        "bound/from_other.py": "from bound.other import render_total\n\n\ndef f():\n    return render_total(2)\n",
        "bound/external.py": "from extlib import render_total\n\n\ndef f():\n    return render_total(3)\n",
        "bound/own_def.py": "def render_total(x):\n    return x\n\n\ndef f():\n    return render_total(4)\n",
        "bound/bare.py": "def f():\n    return render_total(5)\n",
        "bound/assigned.py": "render_total = print\n\n\ndef f():\n    return render_total(6)\n",
        "bound/own_unique.py": "def make_receipt(x):\n    return [x]\n\n\ndef f():\n    return make_receipt(7)\n",
        "bound/bare_unique.py": "def f():\n    return make_receipt(8)\n",
        "bound/assigned_unique.py": "make_receipt = print\n\n\ndef f():\n    return make_receipt(9)\n",
    },
    [{"bound/helpers.py": _TOTAL + "\n\ndef make_receipt(x):\n    return x\n"}, {"bound/helpers.py": _TOTAL}],
)


def test_a_new_name_is_followed_through_a_chain_of_modules(tmp_path: Path) -> None:
    steps = _replay(tmp_path, NAMES)
    assert ("bound/via_chain.py:f:Function", "bound/helpers.py:render_total:Function") in call_pairs(steps[0].incremental)


# Two links of one line wait for a class that comes later: the file that calls does not change.
_SHOWN = "        return goods.fresh().price(1) + goods.fresh().price(2), self.shown(1) + self.shown(2)"
WAITING = Case(
    {
        "waiting/__init__.py": "",
        "waiting/kinds.py": "class Goods:\n    def fresh(self): return Goods()\n    def price(self, x): return x\n\n\nclass Base:\n    pass\n",
        "waiting/app.py": f"from waiting.kinds import Base, Goods\n\n\nclass Page(Base):\n    def rows(self, goods: Goods):\n{_SHOWN}\n",
    },
    [
        {
            "waiting/later.py": "from waiting.app import Page\nfrom waiting.kinds import Goods\n\n\nclass Cheap(Goods):\n"
            "    def fresh(self): return Cheap()\n    def price(self, x): return -x\n\n\nclass Shown(Page):\n    def shown(self, x): return x\n"
        },
        {"waiting/later.py": None},
    ],
)


def test_calls_that_wait_for_a_class_reach_it_when_it_comes(tmp_path: Path) -> None:
    steps = _replay(tmp_path, WAITING)

    def reached(step: StepResult) -> set[str]:
        found = _targets(step.incremental, "waiting/app.py:Page.rows:Method", EdgeType.CALLS)
        return {target.split(":")[1] for target in found} - {"Goods.fresh", "Cheap.fresh"}

    assert [reached(step) for step in steps] == [{"Goods.price", "Cheap.price", "Shown.shown"}, {"Goods.price"}]


# -- imports --------------------------------------------------------------------------------------------------------

# ``import extkit`` is a library until a folder ``extkit/`` holds a file; no edited file is called ``extkit``. The same below
# ``src/`` and for a package inside a package. The modules define a name that no importer mentions.
_FIRST: Files = dict.fromkeys(("extkit/zz_mod.py", "src/srcext/zz_mod.py", "folders/newns/zz_mod.py"), "def zz_only():\n    return 1\n")
FOLDERS = Case(
    {
        "folders/__init__.py": "",
        "src/srcapp/__init__.py": "",
        "user_top_ns.py": "import extkit\n\n\ndef f():\n    return extkit.helper_fn()\n",
        "src/srcapp/user_src_ns.py": "import srcext\n\n\ndef f():\n    return srcext.helper_fn()\n",
        "user_nested.py": "from folders import newns\n\n\ndef f():\n    return newns\n",
    },
    [_FIRST, dict.fromkeys(_FIRST), _FIRST],
)


def test_a_folder_that_gains_its_first_file_is_a_module(tmp_path: Path) -> None:
    steps = _replay(tmp_path, FOLDERS)
    library = "<external>:extkit:ExternalModule"
    seen = [library in _targets(step.incremental, "user_top_ns.py:user_top_ns.py:File", EdgeType.IMPORTS) for step in steps]
    assert seen == [False, True, False]


# ``assist`` is another module's ``helper``: who imports it never names what changed. ``aid`` is a name for that name.
_IMPL = "def other():\n    return 0\n"
ALIASES = Case(
    {
        "alias/__init__.py": "",
        "alias/pkg/__init__.py": "from .impl import helper as assist  # noqa\n",
        "alias/pkg/impl.py": _IMPL,
        "alias/pkg2/__init__.py": "from alias.pkg import assist as aid  # noqa\n",
        "alias/uses_alias.py": "from alias.pkg import assist\n\n\ndef f():\n    return assist\n",
        "alias/uses_chain.py": "from alias.pkg2 import aid\n\n\ndef f():\n    return aid\n",
    },
    [
        {"alias/pkg/impl.py": _IMPL + "\n\ndef helper():\n    return 1\n"},
        {"alias/pkg/impl.py": _IMPL},
        {"alias/pkg/impl.py": _IMPL + "\n\ndef helper():\n    return 1\n"},
    ],
)


def test_an_import_under_an_alias_follows_the_name_behind_it(tmp_path: Path) -> None:
    steps = _replay(tmp_path, ALIASES)
    for user in ("alias/uses_alias.py:uses_alias.py:File", "alias/uses_chain.py:uses_chain.py:File"):
        seen = ["alias/pkg/impl.py:helper:Function" in _targets(step.incremental, user, EdgeType.IMPORTS) for step in steps]
        assert seen == [True, False, True], user


# No till/utils.py: modules called utils are taken, and those of pkg_a and pkg_b are equally near. A full build lists files by
# path; an update has the ones that it adds last.
TIE = Case(
    {
        **{f"pkg_{n}/__init__.py": "" for n in "ab"},
        **{f"pkg_{n}/utils.py": f"def rate():\n    return '{n}'\n" for n in "ab"},
        "till/__init__.py": "",
        "till/x.py": "import till.utils\n\n\ndef f():\n    return till.utils.rate()\n",
    },
    [{"pkg_0/__init__.py": "", "pkg_0/utils.py": "def rate():\n    return '0'\n"}, {"pkg_a/utils.py": "def rate():\n    return 'a2'\n"}],
)


def test_a_new_module_that_ties_with_the_old_ones_is_taken_by_its_path(tmp_path: Path) -> None:
    steps = _replay(tmp_path, TIE)
    assert _targets(steps[0].incremental, "till/x.py:x.py:File", EdgeType.IMPORTS) == {"pkg_0/utils.py:utils.py:File"}


# A base class that is read through another module's import.
MOVED_BASE = Case(
    {
        "stock/__init__.py": "from stock.core import Crate\n",
        "stock/core.py": "class Crate:\n    pass\n",
        "stock/other.py": "class Crate:\n    pass\n",
        "pallet.py": "import stock\n\n\nclass Pallet(stock.Crate):\n    pass\n",
    },
    [{"stock/__init__.py": "from stock.other import Crate\n"}],
)


def test_a_base_read_through_a_re_export_follows_its_move(tmp_path: Path) -> None:
    steps = _replay(tmp_path, MOVED_BASE)
    assert _targets(steps[0].incremental, "pallet.py:Pallet:Class", EdgeType.EXTENDS) == {"stock/other.py:Crate:Class"}


# ``from m import n`` binds what m binds as n, never a definition of that name elsewhere (astropy: ``from .core import any``, which
# core.py no longer had, went to a vendored ``any``): m's own import of it, something m assigns, or nothing, which is recorded.
_CORE = "import io\n\n\ndef read(text):\n    return io.StringIO(text)\n"
BINDS = Case(
    {
        "binds/__init__.py": "",
        "binds/vendor/__init__.py": "",
        "binds/vendor/configobj.py": "def any(seq):\n    return bool(seq)\n\n\ndef helpers():\n    return []\n",
        "binds/ascii/__init__.py": "",
        "binds/ascii/core.py": _CORE + "\n\ndef any(seq):\n    return bool(seq)\n",
        "binds/ascii/rpc.py": "def connect():\n    return None\n",
        "binds/ascii/rpc.pyi": "class Stub: ...\n\ndef connect() -> Stub: ...\n",  # generated: Stub only in the stub
        "binds/ascii/basic.py": (
            "from .core import io, any, read\nfrom .rpc import Stub\n\n\ndef has_rows(text):\n    return any(read(text).readlines())\n"
        ),
        "binds/tools/__init__.py": "",
        "binds/tools/_impl.py": "def helpers():\n    return ['trim']\n",
        "binds/tools/_cache.py": "def helpers():\n    return []\n",  # nearer by name order than _impl.py
        "binds/tools/api.py": "from ._impl import helpers\n",
        "binds/tools/use.py": "from binds.tools.api import helpers\n\n\ndef names():\n    return helpers()\n",
        "binds/conf/__init__.py": "class Config:\n    pass\n\n\nhelpers = Config()\n",
        "binds/conf/use.py": "from binds.conf import helpers\n\n\ndef read():\n    return helpers\n",
    },
    [NOTHING, {"binds/ascii/core.py": _CORE}],
)


def test_an_import_is_what_its_module_binds(tmp_path: Path) -> None:
    steps = _replay(tmp_path, BINDS)

    def unbound(graph: KnowledgeGraph, file_id: str) -> list[dict]:
        node = graph.get_node(file_id)
        assert node is not None
        return (node.metadata or {}).get("unbound_imports", [])

    basic, conf = "binds/ascii/basic.py:basic.py:File", "binds/conf/use.py:use.py:File"
    before, after = (step.incremental for step in steps)
    assert "binds/ascii/core.py:any:Function" in _targets(before, basic, EdgeType.IMPORTS) and unbound(before, basic) == []
    assert unbound(after, basic) == [{"line": 1, "module": ".core", "name": "any"}]  # io is core's ``import io``
    for source, kind in ((basic, EdgeType.IMPORTS), ("binds/ascii/basic.py:has_rows:Function", EdgeType.CALLS)):
        assert "binds/vendor/configobj.py:any:Function" not in _targets(after, source, kind)
    its_own = {"binds/tools/_impl.py:helpers:Function"}
    assert _targets(after, "binds/tools/use.py:use.py:File", EdgeType.IMPORTS) == its_own
    assert _targets(after, "binds/tools/use.py:names:Function", EdgeType.CALLS) == its_own
    assert _targets(after, conf, EdgeType.IMPORTS) == {"binds/conf/__init__.py:__init__.py:File"} and unbound(after, conf) == []


# ``from sidekick import tool`` in a script is the file beside it, until the folder is a package.
BESIDE = Case(
    {
        user: f"from {module} import tool\n\n\ndef use():\n    tool()\n"
        for user, module in (("scripts/run.py", "sidekick"), ("scripts/also.py", "run"), ("top.py", "scripts.run"))
    },
    [NOTHING, {"scripts/sidekick.py": "def tool(): ...\n"}, {"scripts/__init__.py": ""}, {"scripts/__init__.py": None}],
)


def test_a_file_beside_a_script_is_found_when_it_comes(tmp_path: Path) -> None:
    steps = _replay(tmp_path, BESIDE)
    for user in ("scripts/run.py", "scripts/also.py", "top.py"):  # the last two take the name through the first
        link = (f"{user}:use:Function", "scripts/sidekick.py:tool:Function")
        assert [link in call_pairs(step.incremental) for step in steps] == [False, True, False, True], user


# A package that lies in several projects (PEP 420), and becomes a real one in one of them.
_TELE = "sdk/src/tele/sdk/use.py"
PROJECTS = Case(
    {path: text for path, text in {**_repository(*LAYOUTS["src"]), _TELE: USER}.items() if not path.startswith("api/src/tele/trace/")},
    [
        NOTHING,
        {"api/src/tele/trace/__init__.py": HERE.format("tracer")},
        {"out/common/src/tele/__init__.py": ""},
        {"out/common/src/tele/__init__.py": None},
        {"api/src/tele/context.py": None, "sdk/src/tele/context.py": HERE.format("attach")},
    ],
)


def test_a_package_in_several_projects_is_followed(tmp_path: Path) -> None:
    steps = _replay(tmp_path, PROJECTS)
    missing, there, real, again, moved = (_graph_says(step.incremental, _TELE) for step in steps)
    assert (missing["names"], there["names"]) == ("", "api/src/tele/trace/__init__.py")
    assert real["names"] == "" and real["below_a_gap"] == "out/common/src/tele/out/proto/common/__init__.py"
    assert again == there and moved == {**there, "second_name": "sdk/src/tele/context.py"}


# -- routes ---------------------------------------------------------------------------------------------------------

# A route belongs to the file of its handler, which is read again when a module that it imports is edited.
_GREET = "def greeting() -> str:\n    return 'hello'\n"
HANDLER = Case(
    {
        "web/__init__.py": "",
        "web/greet.py": _GREET,
        "web/setup.py": (
            "from fastapi import APIRouter\n\nfrom web.greet import greeting\n\nrouter = APIRouter()\n\n\n"
            '@router.get("/setup")\ndef setup() -> str:\n    return greeting()\n'
        ),
    },
    [{"web/greet.py": "class Polite(str): ...\n\n\ndef greeting() -> Polite:\n    return Polite('hello')\n"}],
)


def test_a_route_survives_an_edit_of_what_its_handler_imports(tmp_path: Path) -> None:
    steps = _replay(tmp_path, HANDLER)
    assert ("endpoint:GET:/setup", "web/setup.py:setup:Function") in _routes(steps[0].incremental)


# The path of a route is set in another file: a router (FastAPI) or a blueprint (Flask) is mounted with a prefix.
def _main(prefix: str, *, orders: bool = False) -> str:
    more = 'app.include_router(orders.router, prefix="/orders")\n' if orders else ""
    head = "from fastapi import FastAPI\n\nfrom webapp.routers import items, orders\n\napp = FastAPI()\n"
    return f'{head}app.include_router(items.router, prefix="{prefix}")\n{more}'


def _asks(path: str) -> str:
    head = "from fastapi.testclient import TestClient\n\nfrom webapp.main import app\n\nclient = TestClient(app)\n\n\n"
    return f'{head}def test_list() -> None:\n    assert client.get("{path}").status_code == 200\n'


def _flask(prefix: str) -> str:
    head = "from flask import Flask\n\nfrom flaskapp.views import bp\n\napp = Flask(__name__)\n"
    return f'{head}app.register_blueprint(bp, url_prefix="{prefix}")\n'


_ROUTER = "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n"
MOUNTS = Case(
    {
        "webapp/__init__.py": "",
        "webapp/routers/__init__.py": "",
        "webapp/routers/items.py": _ROUTER + '@router.get("/list")\ndef list_items() -> list[str]:\n    return []\n',
        "webapp/routers/orders.py": _ROUTER + '@router.post("/new")\ndef new_order() -> dict:\n    return {}\n',
        "webapp/main.py": _main("/items"),
        "tests/__init__.py": "",
        "tests/test_items.py": _asks("/items/list"),
        "flaskapp/__init__.py": "",
        "flaskapp/views.py": (
            'from flask import Blueprint\n\nbp = Blueprint("api", __name__)\n\n\n@bp.route("/ping")\ndef ping() -> str:\n    return "pong"\n'
        ),
        "flaskapp/app.py": _flask("/api"),
    },
    [
        {"webapp/main.py": _main("/goods")},
        {"tests/test_items.py": _asks("/goods/list")},
        {"webapp/main.py": _main("/goods", orders=True)},
        {"webapp/main.py": _main("/goods")},
        {"flaskapp/app.py": _flask("/v2")},
    ],
)


def test_a_route_moves_with_the_place_where_its_router_is_mounted(tmp_path: Path) -> None:
    steps = _replay(tmp_path, MOUNTS)
    items, order, ping = (
        "webapp/routers/items.py:list_items:Function",
        "webapp/routers/orders.py:new_order:Function",
        "flaskapp/views.py:ping:Function",
    )
    prefix, follows, mount, unmount, blueprint = (step.incremental for step in steps)
    assert ("endpoint:GET:/goods/list", items) in _routes(prefix)
    asked = "tests/test_items.py:test_list:Function"  # reaches the handler only at the path that the mount gives
    assert [items in _targets(graph, asked, EdgeType.CALLS) for graph in (prefix, follows)] == [False, True]
    assert ("endpoint:POST:/orders/new", order) in _routes(mount) and ("endpoint:POST:/new", order) in _routes(unmount)
    assert ("endpoint:GET:/v2/ping", ping) in _routes(blueprint)


# What a route needs stands in another file: the class of its router, and the call that gives a function its app.
_ADMIN = (
    "from fastapi import APIRouter\n\n\nclass Admin(APIRouter):\n"
    "    def __init__(self, prefix: str = '/admin') -> None:\n        super().__init__(prefix=prefix)\n"
)
_SHOP = (
    "from fastapi import FastAPI\n\nfrom shop import debug\nfrom shop.views import add_alive\n\n"
    "app = FastAPI()\napp.include_router(debug.router)\nadd_alive(app)\n"
)
OWN_ROUTER = Case(
    {"shop/__init__.py": ""},
    [
        {
            "shop/routers.py": _ADMIN,
            "shop/debug.py": "from shop.routers import Admin\n\nrouter = Admin()\n\n\n@router.get('/log')\ndef log() -> list[str]:\n    return []\n",
            "shop/views.py": "def add_alive(app) -> None:\n    @app.get('/alive')\n    def alive() -> str:\n        return 'ok'\n",
            "shop/main.py": _SHOP,
        },
        {"shop/routers.py": _ADMIN.replace("'/admin'", "'/staff'")},
        {"shop/main.py": _SHOP.replace("add_alive(app)", "add_alive(object())")},
    ],
)


def test_a_route_follows_the_class_of_its_router_and_the_call_that_gives_an_app(tmp_path: Path) -> None:
    steps = _replay(tmp_path, OWN_ROUTER)

    def shop(graph: KnowledgeGraph) -> dict[str, bool]:
        """Each address, and whether a part of it is not known"""
        nodes = [n.metadata or {} for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT and n.file_path.startswith("shop/")]
        return {said["route_path"]: bool(said.get("prefix_dynamic")) for said in nodes}

    assert [shop(step.incremental) for step in steps] == [
        {"/admin/log": False, "/alive": False},
        {"/staff/log": False, "/alive": False},
        {"/staff/log": False, "/alive": True},
    ]


# One node stands for all files that declare a route, and lies in one of them; each file has a link of its own into its handler.
def _declares(name: str, *, routed: tuple[bool, bool] = (True, True), more: str = "", comment: str = "") -> Files:
    activity, health = ('@activity.defn(name="send_report")\n' if routed[0] else "", '@app.get("/health")\n' if routed[1] else "")
    return {
        f"jobs/fmt_{name}.py": f"def fmt_{name}(text: str) -> str:\n    return text.upper()\n{comment}",
        f"jobs/worker_{name}.py": (
            f"from temporalio import activity\n\nfrom jobs.fmt_{name} import fmt_{name}\n\n\n{activity}"
            f"def send_report_{name}(text: str) -> str:\n    return fmt_{name}(text)\n{more}"
        ),
        f"svc_{name}/util.py": f"def ok_{name}() -> bool:\n    return True\n{comment}",
        f"svc_{name}/app.py": (
            f"from fastapi import FastAPI\n\nfrom svc_{name}.util import ok_{name}\n\napp = FastAPI()\n\n\n{health}"
            f"def health_{name}() -> bool:\n    return ok_{name}()\n{more}"
        ),
    }


SHARED = Case(
    {
        **dict.fromkeys(("jobs/__init__.py", "svc_a/__init__.py", "svc_b/__init__.py"), ""),
        **{path: text for name in "ab" for path, text in _declares(name).items() if isinstance(text, str)},
    },
    [
        _declares("a", comment="# fixed\n"),
        _declares("b", comment="# fixed\n"),
        _declares("a", more="\n\ndef spare() -> int:\n    return 2\n"),
        _declares("a", routed=(False, False)),
        _declares("a"),
        _declares("b", routed=(False, True)),
    ],
)


def test_each_file_that_declares_a_shared_route_keeps_its_link(tmp_path: Path) -> None:
    steps = _replay(tmp_path, SHARED)

    def files(step: StepResult, route: str) -> str:
        return "".join(sorted(target.split(":")[1][-1] for node, target in _routes(step.incremental) if node == route))

    assert [files(step, "activity:send_report") for step in steps] == ["ab", "ab", "ab", "b", "ab", "a"]
    assert [files(step, "endpoint:GET:/health") for step in steps] == ["ab", "ab", "ab", "b", "ab", "ab"]
