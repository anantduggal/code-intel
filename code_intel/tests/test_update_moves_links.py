"""An update moves the links of a Python file that nobody edited, as a full build does.

What a call reaches is decided in other files: a star import, a fixture, a base class, what a function gives back. Each story
below edits only those, but for three that edit the calling file itself. All of them share one repository and one replay, each in a package and with names of its own, so that
no story makes an update read another one's files again.

Before that, one update reads only the files that call: what they link to stays, and what the later updates need to know of
them is then what an update wrote down, not a full build.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from pipeline.call_tracer import MAY_RUN

Links = dict[str, float]


@dataclass(frozen=True)
class Story:
    """*callers* are ``file:name``. An edit is the files it writes (None: the file goes) and what each caller links to afterwards,
    with the confidence."""

    callers: tuple[str, ...]
    files: dict[str, str]
    edits: tuple[tuple[dict[str, str | None], Links], ...]


TWINKLE, X = "def twinkle(): ...\n", "x = 1\n"
RACE = "def race(): ...\n"
OPTIONAL = "try:\n    from ._fast import *\nexcept ImportError:\n    from ._slow import *\n"
SLOW, EITHER = {"runner/_slow.py:race": 1.0}, {"runner/_slow.py:race": MAY_RUN, "runner/_fast.py:race": MAY_RUN}
SUMS = "def total_sum(): ...\n"
DISK = "from storage.base import Storage\n\n\nclass Disk(Storage):\n    def _put(self): ...\n"
CACHED = "from storage.disk import Disk\n\n\nclass Cached(Disk):\n    def _put(self): ...\n"
STORAGE = "class Storage:\n    def store(self):\n        self._put()\n"
CART = "import pytest\n\nfrom shelf import Basket, Row\n\n\n@pytest.fixture\ndef held():\n    return Basket()\n"
ROW = CART.replace("return Basket", "return Row")
LAMP = "\n\n@pytest.fixture(autouse=True)\ndef lamp(): ...\n"
FAR_ROW = {"shelves/conftest.py:held": 1.0, "shelf.py:Row.tally": 0.8}
NEAR_BASKET = {"shelves/unit/conftest.py:held": 1.0, "shelf.py:Basket.tally": 0.8}
GIVES = "from depot.stores import Depot, open_depot\n\n\ndef depot_now(){}\n"
ONE_DEPOT = {"depot/now.py:depot_now": 1.0, "depot/stores.py:Depot.deposit": 0.8}
DEPOTS = ONE_DEPOT | {"depot/stores.py:Small.deposit": 0.6}
ONE_YARD = {"yard/makers.py:Cooper.fresh": 0.8, "yard/makers.py:Barrel.fill": 0.8}
ONE_OF_TWO = "try:\n    from picks.two import pick\nexcept ImportError:\n    from picks.one import pick\n"
ONE_PICK, BOTH_PICKS = {"picks/one.py:pick": MAY_RUN}, {"picks/one.py:pick": MAY_RUN, "picks/two.py:pick": MAY_RUN}
EITHER_PRONG = "try:\n    from prongs.right import prong\nexcept ImportError:\n    from prongs.left import prong\n"
GO_PRONG = "\n\ndef go_prong():\n    prong()\n"

STORIES = {
    "a star import": Story(
        ("sky_app.py:look",),
        {"sky/__init__.py": "from ._core import *\n", "sky/_core.py": X, "sky_app.py": "import sky\n\n\ndef look():\n    sky.twinkle()\n"},
        (
            ({"sky/_core.py": TWINKLE}, {"sky/_core.py:twinkle": 1.0}),
            ({"sky/_core.py": '__all__ = ["x"]\n' + TWINKLE}, {}),
            ({"sky/_core.py": TWINKLE}, {"sky/_core.py:twinkle": 1.0}),
            ({"sky/__init__.py": "from ._core import *\nfrom ._late import *\n", "sky/_late.py": TWINKLE}, {"sky/_late.py:twinkle": 1.0}),
            ({"sky/_late.py": X}, {"sky/_core.py:twinkle": 1.0}),
            ({"sky/__init__.py": "from ._new import *\n"}, {}),  # a module that is not there
            ({"sky/_new.py": TWINKLE}, {"sky/_new.py:twinkle": 1.0}),
        ),
    ),
    "a star import in one of two branches": Story(
        ("dotted.py:run_dotted", "named.py:run_named", "starred.py:run_starred"),
        {
            "runner/__init__.py": OPTIONAL,
            "runner/_slow.py": RACE,
            "runner/_fast.py": RACE,
            "dotted.py": "import runner\n\n\ndef run_dotted():\n    runner.race()\n",
            "named.py": "from runner import race\n\n\ndef run_named():\n    race()\n",
            "starred.py": "from runner import *\n\n\ndef run_starred():\n    race()\n",
        },
        (
            ({"runner/_fast.py": X}, SLOW),
            ({"runner/_fast.py": RACE}, EITHER),
            ({"runner/_fast.py": "__all__ = []\n" + RACE}, SLOW),
            ({"runner/_fast.py": RACE}, EITHER),
            ({"runner/__init__.py": "from ._slow import *\n"}, SLOW),
        ),
    ),
    "a path in a text": Story(
        ("tests/test_paths.py:test_dot", "tests/test_paths.py:test_colon"),
        {
            "tests/test_paths.py": 'def test_dot(load):\n    load("books.sums.total_sum")\n\n\n'
            'def test_colon(load):\n    load("books.sums:total_sum")\n'
        },
        (
            ({"books/__init__.py": ""}, {}),
            ({"books/sums.py": X}, {}),
            ({"books/sums.py": SUMS}, {"books/sums.py:total_sum": 0.6}),
            ({"books/sums.py": "from books.far import total_sum\n", "books/far.py": SUMS}, {"books/far.py:total_sum": 0.6}),
            ({"books/sums/__init__.py": SUMS}, {"books/sums/__init__.py:total_sum": 0.6}),  # a package takes the module's place
        ),
    ),
    "a module that comes with the name of an attribute": Story(
        ("tests/test_web.py:test_attribute",),
        {
            "web/__init__.py": "from web.tool import Shell as shell\n",
            "web/tool.py": "class Shell:\n    def launch(self): ...\n",
            "tests/test_web.py": 'def test_attribute(load):\n    load("web:shell.launch")\n\n\n'
            'def test_module(load):\n    load("web.shell:launch")\n',
        },
        (({"web/shell.py": "def launch(): ...\n"}, {"web/tool.py:Shell.launch": 0.6}),),
    ),
    "a subclass that overrides": Story(
        ("storage/base.py:Storage.store",),
        {"storage/__init__.py": "", "storage/base.py": STORAGE},
        (
            ({"storage/disk.py": DISK}, {"storage/disk.py:Disk._put": 0.6}),
            ({"storage/cached.py": CACHED}, {"storage/disk.py:Disk._put": 0.6, "storage/cached.py:Cached._put": 0.6}),
            ({"storage/disk.py": DISK.replace("_put", "_other")}, {"storage/cached.py:Cached._put": 0.6}),
            (  # the class that calls gets the method itself
                {"storage/base.py": STORAGE + "\n    def _put(self): ...\n"},
                {"storage/base.py:Storage._put": 0.8, "storage/cached.py:Cached._put": 0.6},
            ),
        ),
    ),
    "a class that a subclass holds": Story(
        ("crates/maker.py:Maker.produce",),
        {
            "crates/__init__.py": "",
            "crates/boxes.py": "class Carton:\n    def __init__(self, size): ...\n\n\nclass Crate(Carton):\n    pass\n",
            "crates/maker.py": "from crates.boxes import Carton\n\n\nclass Maker:\n    held_class = Carton\n\n"
            "    def produce(self):\n        return self.held_class(3)\n",
        },
        (
            (
                {
                    "crates/own.py": "from crates.boxes import Crate\nfrom crates.maker import Maker\n\n\n"
                    "class Own(Maker):\n    held_class = Crate\n"
                },
                {"crates/boxes.py:Carton": 0.6, "crates/boxes.py:Crate": 0.6},
            ),
        ),
    ),
    "a fixture": Story(
        ("shelves/unit/test_shelf.py:test_held",),
        {
            "shelf.py": "class Basket:\n    def tally(self): ...\n\n\nclass Row:\n    def tally(self): ...\n",
            "shelves/conftest.py": CART,
            "shelves/unit/test_shelf.py": "def test_held(held):\n    held.tally()\n",
        },
        (
            ({"shelves/conftest.py": ROW}, FAR_ROW),
            ({"shelves/unit/conftest.py": CART}, NEAR_BASKET),
            ({"shelves/unit/conftest.py": CART.replace("def held", "def other")}, FAR_ROW),
            ({"shelves/unit/conftest.py": CART}, NEAR_BASKET),
            ({"shelves/unit/conftest.py": CART + LAMP}, NEAR_BASKET),  # one for each test is none of its own
        ),
    ),
    "a fixture that a test asks for while it runs": Story(
        ("asking/test_ask.py:test_ask",),
        {"asking/test_ask.py": "def test_ask(request):\n    request.getfixturevalue('asked')\n"},
        (
            ({"asking/conftest.py": "import pytest\n\n\n@pytest.fixture\ndef asked(): ...\n"}, {"asking/conftest.py:asked": 1.0}),
            ({"asking/conftest.py": None}, {}),
        ),
    ),
    "a value of a module": Story(
        ("rows/draw.py:draw_row",),
        {
            "rows/__init__.py": "",
            "rows/plain.py": "class Plain:\n    def get_cell(self): ...\n",
            "rows/fancy.py": "class Fancy:\n    def get_cell(self): ...\n",
            "rows/value.py": "from rows.plain import Plain\n\nstyle = Plain()\n",
            "rows/draw.py": "from rows.value import style\n\n\ndef draw_row():\n    style.get_cell()\n",
        },
        (({"rows/value.py": "from rows.fancy import Fancy\n\nstyle = Fancy()\n"}, {"rows/fancy.py:Fancy.get_cell": 0.8}),),
    ),
    "a declared result": Story(
        ("catalog/issue.py:Slip.keep",),
        {
            "catalog/__init__.py": "",
            "catalog/models.py": "class Item:\n    def persist(self): ...\n\n\nclass Registry:\n    def lookup(self): ...\n",
            "catalog/find.py": "from catalog.models import Item, Registry\n\n\ndef find_item() -> Item: ...\n",
            "catalog/issue.py": "from catalog.find import find_item\n\n\nclass Slip:\n    def __init__(self):\n"
            "        self.item = find_item()\n\n    def keep(self):\n        self.item.persist()\n",
        },
        (
            ({"catalog/find.py": "from catalog.models import Item, Registry\n\n\ndef find_item() -> 'Registry': ...\n"}, {}),
            (
                {"catalog/find.py": "from catalog.models import Item, Registry\n\n\ndef find_item() -> 'Item': ...\n"},
                {"catalog/models.py:Item.persist": 0.8},
            ),
        ),
    ),
    "a call that the calling file gets": Story(
        ("parcels/send.py:send_again",),
        {
            "parcels/__init__.py": "",
            "parcels/box.py": "class Parcel:\n    def dispatch(self): ...\n\n\ndef find_parcel() -> Parcel: ...\n",
            "parcels/send.py": "from parcels.box import find_parcel\n",
        },
        (
            (
                {"parcels/send.py": "from parcels.box import find_parcel\n\n\ndef send_again():\n    find_parcel().dispatch()\n"},
                {"parcels/box.py:find_parcel": 1.0, "parcels/box.py:Parcel.dispatch": 0.8},
            ),
        ),
    ),
    "an alias in an annotation": Story(
        ("routes.py:read_route",),
        {
            "inject.py": "def Inject(f=None): ...\n\n\ndef get_first(): ...\n\n\ndef get_second(): ...\n",
            "wired.py": "from typing import Annotated\n\nfrom inject import Inject, get_first\n\nWired = Annotated[int, Inject(get_first)]\n",
            "routes.py": "from wired import Wired\n\n\ndef read_route(db: Wired): ...\n",
        },
        (
            (
                {
                    "wired.py": "from typing import Annotated\n\nfrom inject import Inject, get_second\n\n"
                    "Wired = Annotated[int, Inject(get_second)]\n"
                },
                {"inject.py:Inject": 1.0, "inject.py:get_second": 1.0},
            ),
        ),
    ),
    "a function that says what it gives": Story(
        ("depot/app.py:use_depot",),
        {
            "depot/__init__.py": "",
            "depot/stores.py": "class Depot:\n    def deposit(self): ...\n\n\nclass Small(Depot):\n    def deposit(self): ...\n\n\n"
            "def open_depot() -> Depot: ...\n",
            "depot/now.py": GIVES.format(":\n    return Depot()"),
            "depot/app.py": "from depot.now import depot_now\n\n\ndef use_depot():\n    depot_now().deposit()\n",
        },
        (
            ({"depot/now.py": GIVES.format(" -> Depot:\n    return Depot()")}, DEPOTS),
            ({"depot/now.py": GIVES.format(":\n    return Depot()")}, ONE_DEPOT),
            ({"depot/now.py": GIVES.format(":\n    return open_depot()")}, DEPOTS),
        ),
    ),
    "a factory of a subclass far away": Story(
        ("yard/app.py:use_yard",),
        {
            "yard/__init__.py": "",
            "yard/makers.py": "class Barrel:\n    def fill(self): ...\n\n\nclass Oak(Barrel):\n    def fill(self): ...\n\n\n"
            "class Cooper:\n    def fresh(self):\n        return Barrel()\n",
            "yard/app.py": "from yard.makers import Cooper\n\n\ndef use_yard(c: Cooper):\n    c.fresh().fill()\n",
        },
        (
            (
                {
                    "elsewhere/own_cooper.py": "from yard.makers import Cooper, Oak\n\n\n"
                    "class FarCooper(Cooper):\n    def fresh(self):\n        return Oak()\n"
                },
                ONE_YARD | {"elsewhere/own_cooper.py:FarCooper.fresh": 0.6, "yard/makers.py:Oak.fill": 0.6},
            ),
            ({"elsewhere/own_cooper.py": None}, ONE_YARD),
        ),
    ),
    "a function that gives another object": Story(
        ("stock/run.py:run_stock",),
        {
            "stock/__init__.py": "",
            "stock/pallet.py": "class Pallet:\n    def weigh(self): ...\n",
            "stock/barrow.py": "class Barrow:\n    def weigh(self): ...\n",
            "stock/make.py": "from stock.pallet import Pallet\n\n\ndef make_load():\n    return Pallet()\n",
            "stock/run.py": "from stock.make import make_load\n\n\ndef run_stock():\n    load = make_load()\n    load.weigh()\n",
        },
        (
            (
                {"stock/make.py": "from stock.barrow import Barrow\n\n\ndef make_load():\n    return Barrow()\n"},
                {"stock/make.py:make_load": 1.0, "stock/barrow.py:Barrow.weigh": 0.8},
            ),
        ),
    ),
    "a name with branches": Story(
        ("picks/own.py:go_own", "picks/taken.py:go_taken"),
        {
            "picks/__init__.py": "",
            "picks/one.py": "def pick(): ...\n",
            "picks/two.py": "def pick(): ...\n",
            "picks/compat.py": ONE_OF_TWO,
            "picks/own.py": ONE_OF_TWO + "\n\ndef go_own():\n    pick()\n",
            "picks/taken.py": "from picks.compat import pick\n\n\ndef go_taken():\n    pick()\n",
        },
        (
            ({"picks/two.py": X}, ONE_PICK),
            ({"picks/two.py": "def pick(): ...\n"}, BOTH_PICKS),
        ),
    ),
    "branches of the calling file itself": Story(
        ("prongs/own.py:go_prong",),
        {
            "prongs/__init__.py": "",
            "prongs/left.py": "def prong(): ...\n",
            "prongs/right.py": "def prong(): ...\n",
            "prongs/own.py": EITHER_PRONG + GO_PRONG,
        },
        (
            ({"prongs/own.py": "from prongs.left import prong\n" + GO_PRONG}, {"prongs/left.py:prong": 1.0}),
            ({"prongs/own.py": EITHER_PRONG + GO_PRONG}, {"prongs/left.py:prong": MAY_RUN, "prongs/right.py:prong": MAY_RUN}),
        ),
    ),
    "a module whose branches go and come": Story(
        ("forks/taken.py:go_fork",),
        {
            "forks/__init__.py": "",
            "forks/left.py": "def fork(): ...\n",
            "forks/right.py": "def fork(): ...\n",
            "forks/either.py": "try:\n    from forks.right import fork\nexcept ImportError:\n    from forks.left import fork\n",
            "forks/taken.py": "from forks.either import fork\n\n\ndef go_fork():\n    fork()\n",
        },
        (
            ({"forks/either.py": "from forks.left import fork\n"}, {"forks/left.py:fork": 1.0}),
            (
                {"forks/either.py": "try:\n    from forks.right import fork\nexcept ImportError:\n    from forks.left import fork\n"},
                {"forks/left.py:fork": MAY_RUN, "forks/right.py:fork": MAY_RUN},
            ),
        ),
    ),
}


def _links(graph: KnowledgeGraph, caller: str) -> Links:
    return {
        e.target_id.rsplit(":", 1)[0]: e.confidence
        for e in graph.iter_edges()
        if e.type in ("CALLS", "REFERENCES") and e.source_id.rsplit(":", 1)[0] == caller
    }


def test_an_update_moves_the_links_of_files_that_nobody_edited(tmp_path: Path) -> None:
    def edit(n: int):
        def write(repo: Repo) -> None:
            for story in STORIES.values():
                for path, text in story.edits[n][0].items() if n < len(story.edits) else ():
                    if text is None:
                        (repo.path / path).unlink()
                    else:
                        repo.write(path, text)

        return write

    files = {path: text for story in STORIES.values() for path, text in story.files.items()}
    files |= {f"aside/m{n}.py": X for n in range(20)}  # with these, the files that call are few enough for an update
    calling = sorted({caller.split(":")[0] for story in STORIES.values() for caller in story.callers})

    def read_again(repo: Repo) -> None:
        for path in calling:
            repo.write(path, files[path] + "# read again\n")

    edits = [(str(n), edit(n)) for n in range(max(len(s.edits) for s in STORIES.values()))]
    first, *steps = run_replay(tmp_path, [("the calling files", read_again), *edits], initial_files=files)
    assert first.incremental_path_taken
    assert first.diff.empty and not first.strict and not first.db_diff, (first.diff.summary(), first.strict[:3], first.db_diff)
    for n, step in enumerate(steps):
        assert step.incremental_path_taken, n
        for name, story in STORIES.items():
            if n < len(story.edits):
                for caller in story.callers:
                    assert _links(step.incremental, caller) == story.edits[n][1], (name, n, caller)
        assert step.diff.empty and not step.strict and not step.db_diff, (n, step.diff.summary(), step.strict[:3], step.db_diff)
