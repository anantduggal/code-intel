"""An import that nobody reads is no unused one when it runs a module that does something: the tasks, models or commands that it registers
would be gone with it."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_python_graph

BASE = """TASKS = {}
NAMES = []


def task(run):
    TASKS[run.__name__] = run
    return run


class Base:
    def __init_subclass__(cls):
        NAMES.append(cls)


class Plain:
    pass


class Table:
    def __init__(self):
        NAMES.append(self)
"""


def _told(repo: Path, files: dict[str, str], where: str = "main.py") -> dict[str, str]:
    """Each import of a file that is told unused, with why."""
    graph = build_python_graph(repo, {"app/__init__.py": "", "app/base.py": BASE, **files})
    node = next(n for n in graph.iter_nodes() if n.kind == "File" and n.file_path == where)
    return {row[0]: row[3] for row in (node.metadata or {}).get("dead_imports", [])}


def _unused(repo: Path, files: dict[str, str], where: str = "main.py") -> set[str]:
    """Those that can go without a second look: no word in the reason of what else goes with them."""
    return {name for name, why in _told(repo, files, where).items() if "the import also runs" not in why}


# what app/jobs.py does as it runs
DOES = {
    "a decorator of the project": "from app.base import task\n\n\n@task\ndef one():\n    return 1\n",
    "a decorator from outside": "from celery import shared_task\n\n\n@shared_task\ndef one():\n    return 1\n",
    "a call": "from app.base import task\n\n\ndef one():\n    return 1\n\n\ntask(one)\n",
    "a call whose result is kept": "from app.base import task\n\n\ndef _one():\n    return 1\n\n\none = task(_one)\n",
    "a call in a loop": "from app.base import task\n\nfor each in (len, max):\n    task(each)\n",
    "a class whose base takes note": "from app.base import Base\n\n\nclass One(Base):\n    pass\n",
    "a class on such a class": "from app.base import Base\n\n\nclass One(Base):\n    pass\n\n\nclass Two(One):\n    pass\n",
    "a class on one from outside": "from sqlalchemy.orm import DeclarativeBase\n\n\nclass One(DeclarativeBase):\n    pass\n",
    "a class with a metaclass": "from app.base import Plain\nfrom outside import Meta\n\n\nclass One(Plain, metaclass=Meta):\n    pass\n",
    "a write into another module": "from app import base\n\nbase.TASKS['one'] = len\n",
    "a list of another module made longer": "from app.base import NAMES\n\nNAMES += ['one']\n",
    "a setting of Python": "import os\n\nos.environ['MODE'] = 'x'\n",
    "what it imports does": "from app import deep\n",
    "a test case": "import unittest\n\n\nclass One(unittest.TestCase):\n    pass\n",
    "an object that takes note": "from app.base import Table\n\none = Table()\n",
    "a level of a log": "import logging\n\nlogging.getLogger('urllib3').setLevel(logging.WARNING)\n",
    "a level of its own log": "import logging\n\nlog = logging.getLogger('shop')\nlog.setLevel(10)\n",
    "a setting of a log": "import logging\n\nlog = logging.getLogger('shop')\nlog.propagate = False\n",
    "a method of its own object": "from app.base import NAMES\n\n\nclass Way:\n    def install(self):\n        NAMES.append(self)\n\n\nway = Way()\nway.install()\n",
    "a method of its own class": "from app.base import NAMES\n\n\nclass Way:\n    @classmethod\n    def register(cls):\n        NAMES.append(cls)\n\n\nWay.register()\n",
    "what getattr gives": "from app import base\n\ngetattr(base, 'TASKS').update(one=1)\n",
    "a check": "import os\n\nif 'KEY' not in os.environ:\n    raise SystemExit('set KEY')\n",
    "a method of what a list holds": "from app.base import Table\n\nWAYS = {'csv': Table}\nWAYS.get('csv').install()\n",
    "a folder with a name": "from pathlib import Path\n\nOUT = Path('out')\nOUT.mkdir()\n",
    "a folder": "from pathlib import Path\n\nPath('out').mkdir()\n",
    "an operator that links": "from outside import first, second\n\nfirst >> second\n",
}
DEEP = {"app/deep.py": "from app.base import task\n\n\n@task\ndef one():\n    return 1\n"}


@pytest.mark.parametrize("way", ["from app import jobs\n", "import app.jobs as jobs\n", "from .jobs import one\n"])
@pytest.mark.parametrize("name", DOES)
def test_an_import_that_runs_a_module_is_in_use(tmp_path: Path, name: str, way: str) -> None:
    where = "app/main.py" if way.startswith("from .") else "main.py"
    assert _unused(tmp_path, {**DEEP, "app/jobs.py": DOES[name], where: way + "import json\n"}, where) == {"json"}


@pytest.mark.parametrize(
    ("way", "told"),
    [
        ("from app import jobs\n", False),
        ("import app.jobs\n", False),
        ("import app.jobs as jobs\n", False),
        ("from app.jobs import one\n", True),
        ("from app import api\n", True),  # a name of the package, no module
    ],
)
def test_an_import_of_a_name_is_told_with_what_else_it_runs(tmp_path: Path, way: str, told: bool) -> None:
    """``from shop.models import Order`` is there for Order, and nobody reads it. That the module also registers its tables, the reason says."""
    files = {"app/__init__.py": "from .jobs import one as api\n", "app/jobs.py": DOES["a decorator of the project"], "main.py": way}
    why = " ".join(_told(tmp_path, files).values())
    assert ("the import also runs app/jobs.py, which does more than define things (line 4)" in why) is told
    assert bool(why) is told


WEB = {
    "a model": "from pydantic import BaseModel, Field\n\n\nclass one(BaseModel):\n    name: str = Field(min_length=1)\n",
    "a table": "from sqlalchemy.orm import DeclarativeBase\n\n\nclass one(DeclarativeBase):\n    pass\n",
    "a serializer": "from rest_framework import serializers\n\n\nclass one(serializers.Serializer):\n    name = serializers.CharField()\n",
    "a command beside it": "import click\n\n\n@click.command()\ndef run():\n    pass\n\n\ndef one():\n    pass\n",
    "a log of a package": "import structlog\n\nlog = structlog.get_logger()\n\n\ndef one():\n    pass\n",
    "an error of a package": "from requests import RequestException\n\n\nclass one(RequestException):\n    pass\n",
}


@pytest.mark.parametrize("name", WEB)
def test_a_left_over_name_in_a_web_project_is_told(tmp_path: Path, name: str) -> None:
    assert _told(tmp_path, {"app/jobs.py": WEB[name], "main.py": "from app.jobs import one\n"}).keys() == {"one"}


# a module that only defines things
DEFINES = {
    "functions": "def one(a=1, *, b=(2, 3)):\n    print(a)\n",
    "values": "import logging\nimport re\nfrom pathlib import Path\n\nlog = logging.getLogger(__name__)\nNAME = re.compile('x')\nHERE = Path(__file__).parent\none = {'a': [1]}\none['b'] = 2\n",
    "classes": "from dataclasses import dataclass, field\nfrom enum import Enum\nfrom typing import Generic, NamedTuple, TypeVar\n\nfrom app.base import Plain\n\nT = TypeVar('T')\n\n\nclass Kind(Enum):\n    A = 1\n\n\nclass Pair(NamedTuple):\n    a: int\n\n\n@dataclass(frozen=True)\nclass one(Plain, Generic[T]):\n    items: list = field(default_factory=list)\n\n    @property\n    def size(self):\n        return 1\n",
    "a program": "def one():\n    return 1\n\n\nif __name__ == '__main__':\n    print(one())\n",
    "for a type checker": "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from app.deep import one as two\n\none: 'two' = 1\n",
    "properties and overloads": "from typing import overload\n\n\nclass one:\n    @property\n    def size(self):\n        return 1\n\n    @size.setter\n    def size(self, new):\n        pass\n\n\n@overload\ndef two(a: int): ...\ndef two(a):\n    return a\n",
    "objects of its own plain classes": "from dataclasses import dataclass\n\n\n@dataclass\nclass Size:\n    a: int = 1\n\n\none = Size(a=2)\n",
    "values of values": "import os\nfrom pathlib import Path\n\nHERE = Path(__file__).resolve().parent / 'x'\nMODES = os.environ.get('MODES', '').split(',')\none = {'a': 1}\nNAMES = [k for k, _ in one.items()]\nLOW = dict.fromkeys(NAMES)\nTEXT = 'x {}'\nSAID = TEXT.format(1)\n",
    "an error where something is missing": "try:\n    import ujson\nexcept ImportError:\n    raise ImportError('pip install ujson')\none = 1\n",
    "a name that functions use, too": "word = 'A'\none = word.lower()\n\n\ndef f(word):\n    return word\n",
    "a way out": "try:\n    import ujson as one\nexcept ImportError:\n    one = None\n",
}


@pytest.mark.parametrize("name", DEFINES)
def test_one_of_a_module_that_only_defines_things_is_unused(tmp_path: Path, name: str) -> None:
    files = {**DEEP, "app/jobs.py": DEFINES[name], "main.py": "from app.jobs import one\n"}
    assert _unused(tmp_path, files) == {"one"}


JOBS = DOES["a decorator of the project"] + "\n\n@task\ndef other():\n    return 2\n"
# main.py, and what of it is unused: an import speaks for another only when it stays and runs at the same time
BESIDE = {
    "its other name is read": ("from app.jobs import one, other\n\nprint(one)\n", {"other"}),
    "another import of it is read": ("import app.jobs\nfrom app.jobs import one\n\nprint(app.jobs.other)\n", {"one"}),
    "neither is read": ("from app.jobs import one\nfrom app.jobs import other\n", set()),
    "the other is for a type checker": (
        "from typing import TYPE_CHECKING\n\nfrom app.jobs import one\n\nif TYPE_CHECKING:\n    from app.jobs import other\n\n\ndef f(x: 'other'):\n    return x\n",
        set(),
    ),
    "the other runs later": ("from app.jobs import one\n\n\ndef f():\n    from app.jobs import other\n\n    return other\n", set()),
    "the other may not run": (
        "import sys\n\nfrom app.jobs import one\n\nif sys.argv:\n    from app.jobs import other\n\n    print(other)\n",
        set(),
    ),
    "itself for a type checker": ("from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from app.jobs import one\n", {"one"}),
    "in a function": ("def f():\n    from app import jobs\n", set()),
    "in a function, its other name is read": ("def f():\n    from app.jobs import one, other\n\n    return one\n", {"other"}),
    "when the file is started": ("if __name__ == '__main__':\n    from app import jobs\n", set()),
    "a library with the name of a file": ("from jobs import shared\nfrom app import jobs as later\n\nprint(shared)\n", set()),
}


@pytest.mark.parametrize("name", BESIDE)
def test_beside_another_import_of_the_module(tmp_path: Path, name: str) -> None:
    main, unused = BESIDE[name]
    assert _unused(tmp_path, {"app/jobs.py": JOBS, "main.py": main}) == unused


def test_modules_that_import_each_other(tmp_path: Path) -> None:
    """As Celery's documentation lays out a Django project: the package takes the app, and the app's module runs the tasks."""
    files = {
        "app/__init__.py": "from .main import app as app\n",
        "app/main.py": "from outside import App\n\napp = App()\n\nfrom . import jobs\n",
        "app/jobs.py": "from .main import app\n\n\n@app.task\ndef one():\n    return 1\n",
    }
    assert _unused(tmp_path, files, "app/main.py") == set()


PLAIN = "def title():\n    return 1\n"


@pytest.mark.parametrize(
    ("main", "unused"),
    [
        (
            "from app import settings\nfrom app.util import title\n\nprint(settings.MODE)\n",
            {"title"},
        ),  # what title's module runs, runs anyway
        ("from app.util import title\n", set()),
        ("from celery import shared\nfrom app import celery as _app\n\nprint(shared)\n", set()),
    ],
)
def test_what_another_import_leads_to(tmp_path: Path, main: str, unused: set[str]) -> None:
    files = {
        "app/settings.py": "import os\n\nos.environ['A'] = 'b'\nMODE = 1\n",
        "app/util.py": f"from app import settings\n\n\n{PLAIN}\n\nMODE = settings.MODE\n",
    }
    assert _unused(tmp_path, {**files, "app/celery.py": JOBS, "main.py": main}) == unused


@pytest.mark.parametrize(
    ("main", "unused"),
    [
        (
            "import app.env\nfrom app.config import MODE\nfrom app.env import get\n\nprint(MODE, get)\n",
            set(),
        ),  # app/config.py reads what it sets
        ("import app.env\nimport torch\nfrom app.env import get\n\nprint(torch, get)\n", set()),  # so may a package
        ("import app.env\nfrom app.start import go\n\nprint(go)\n", set()),  # app/start.py runs app/env.py, after app/config.py
        ("from app.env import get\nfrom app.config import MODE\nimport app.env as env\n\nprint(MODE, get)\n", {"app.env"}),
        ("import app.env\nprint(1)\nfrom app.env import get\n\nprint(get)\n", set()),
    ],
)
def test_only_an_import_above_makes_one_needless(tmp_path: Path, main: str, unused: set[str]) -> None:
    env = "import os\n\nos.environ['MODE'] = 'set'\n\n\ndef get():\n    return 1\n"
    config = "import os\n\nMODE = os.environ.get('MODE')\n"
    files = {"app/env.py": env, "app/config.py": config, "app/start.py": "import app.config\nimport app.env\n\n\ndef go():\n    return 1\n"}
    assert _unused(tmp_path, {**files, "main.py": main}) == unused


def test_names_that_are_built_from_each_other_take_no_time(tmp_path: Path) -> None:
    chain = "N0 = 'a'\n" + "".join(f"N{n} = N{n - 1}.lower()\nN{n} = N{n - 1}.upper()\n" for n in range(1, 60))
    assert _unused(tmp_path, {"app/jobs.py": chain, "main.py": "from app.jobs import N1\n"}) == {"N1"}


def test_a_package_from_outside_with_the_name_of_a_file(tmp_path: Path) -> None:
    """netbox has a utilities/mptt.py, and ``import mptt`` in it means the library."""
    files = {"app/tools/__init__.py": "", "app/tools/mptt.py": JOBS, "app/tools/run.py": "import mptt\n", "main.py": "import mptt\n"}
    assert _unused(tmp_path, files) == {"mptt"}
    assert _unused(tmp_path, files, "app/tools/run.py") == set()  # a program started there finds the file first
    script = {"scripts/mptt.py": JOBS, "scripts/run.py": "import mptt\n"}
    assert _unused(tmp_path / "flat", script, "scripts/run.py") == set()


def test_the_same_module_by_two_ways(tmp_path: Path) -> None:
    files = {
        "src/app/__init__.py": "",
        "src/app/jobs.py": JOBS.replace("app.base", "outside"),
        "src/app/main.py": "from .jobs import other\nfrom app.jobs import one\n\nprint(other)\n",
    }
    assert _unused(tmp_path, files, "src/app/main.py") == {"one"}


def test_classes_that_the_program_looks_for(tmp_path: Path) -> None:
    ways = "class Way:\n    pass\n\n\ndef all_ways():\n    return Way.__subclasses__()\n"
    files = {"app/ways.py": ways, "app/csv_out.py": "from app.ways import Way\n\n\nclass Csv(Way):\n    pass\n"}
    assert _unused(tmp_path, {**files, "main.py": "from app import csv_out\nfrom app.ways import all_ways\n\nprint(all_ways())\n"}) == set()


def test_a_module_that_is_too_deep_to_read_ends_no_build(tmp_path: Path) -> None:
    deep = "import sys\n\nif sys.argv == 0:\n    one = 0\n" + "".join(f"elif sys.argv == {n}:\n    one = {n}\n" for n in range(1, 900))
    assert _unused(tmp_path, {"app/jobs.py": deep, "main.py": "from app.jobs import one\nimport json\n"}) >= {"json"}
    assert _unused(tmp_path, {"app/jobs.py": PLAIN, "main.py": f"from app.jobs import title\n{deep}"}) >= {"title"}


def test_thousands_of_imports_take_no_time(tmp_path: Path) -> None:
    """Each was held against each line below it: 3,000 took a minute."""
    main = "".join(f"import outside{n}\nTOP{n} = make({n})\n" for n in range(3000))
    started = time.process_time()
    assert len(_unused(tmp_path, {"app/jobs.py": PLAIN, "main.py": main})) == 3000
    assert time.process_time() - started < 20


@pytest.mark.parametrize(("beside", "unused"), [("", set()), ("from app.jobs import second\n\nprint(second)\n", {"app.jobs.plain"})])
def test_the_package_on_the_way_runs_too(tmp_path: Path, beside: str, unused: set[str]) -> None:
    files = {"app/jobs/__init__.py": JOBS, "app/jobs/plain.py": "def nothing():\n    return 1\n", "app/jobs/second.py": "TWO = 2\n"}
    assert _unused(tmp_path, {**files, "main.py": f"{beside}import app.jobs.plain as plain\n"}) == unused


MARKS = {
    "ruff, this rule": ("# ruff: noqa: E402, F401\n", True),
    "ruff, all": ("# ruff: noqa\n", True),
    "flake8": ("# flake8: noqa\n", True),
    "pylint": ("# pylint: disable=wrong-import-position, unused-import\n", True),
    "pylint, by its number": ("# pylint: disable=W0611\n", True),
    "ruff, another rule": ("# ruff: noqa: E402\n", False),
    "pylint, another rule": ("# pylint: disable=invalid-name\n", False),
    "pylint, all of a kind": ("# pylint: disable=W\n", True),
    "pylint, not this file": ("# pylint: skip-file\n", True),
    "pylint, the next line": ("# pylint: disable-next=unused-import\n", True),
    "ruff, from here on": ("# ruff: disable[F401]\n", True),
    "ruff, on again": ("# ruff: disable[F401]\n# ruff: enable[F401]\n", False),
    "pylint, off again": ("# pylint: disable=unused-import\n# pylint: enable=unused-import\n# pylint: disable=unused-import\n", True),
    "pylint, in a function": ("def f():\n    # pylint: disable=unused-import\n    import os\n\n\n", False),
    "pylint, again in a function": (
        "# pylint: disable=unused-import\ndef f():\n    # pylint: disable=unused-import\n    return 1\n\n\n",
        True,
    ),
    "pylint, beside a function": ("def f():  # pylint: disable=unused-import\n    import os\n\n\n", False),
    "pylint, on again": ("# pylint: disable=unused-import\nimport os\n# pylint: enable=unused-import\n\nprint(os)\n", False),
}


@pytest.mark.parametrize("name", MARKS)
def test_a_comment_for_the_whole_file(tmp_path: Path, name: str) -> None:
    mark, stays = MARKS[name]
    assert _unused(tmp_path, {"main.py": f"{mark}import json\n"}) == (set() if stays else {"json"})


def test_a_comment_of_pylint_on_the_line(tmp_path: Path) -> None:
    assert _unused(tmp_path, {"main.py": "import json  # pylint: disable=unused-import\nimport ast\n"}) == {"ast"}


def test_the_reason_names_what_is_not_read(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"main.py": "import os\nimport os.path\nimport xml.dom\n\nprint(os.sep)\n"})
    rows = next((n.metadata or {}).get("dead_imports", []) for n in graph.iter_nodes() if n.file_path == "main.py" and n.kind == "File")
    said = {row[0]: row[3] for row in rows}
    assert said["xml.dom"].startswith("`xml.dom` is never read in this file")
