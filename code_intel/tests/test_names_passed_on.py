"""A name that a file only passed on, by an import, and gives no more: who still takes it from there is told.

The definition is where it was, so nothing was removed that the graph knows. Both ``code-intel diff-impact`` and ``code-intel review
--no-model`` have to see it."""

from __future__ import annotations

import json

import pytest

from code_intel.review import removed_uses
from code_intel.review.engine import review
from code_intel.tests.test_commands import _type
from code_intel.tests.test_pr_report import _report

TAX = "LIMIT = 5\n\n\ndef rate(region):\n    return 0.2\n\n\nclass Base:\n    pass\n"
GIVES = "from json import dumps\n\nfrom shop.tax import LIMIT, Base, rate\n\n\ndef total(order):\n    return order * rate('eu')\n"
#: Every import of api.py goes into a function, where the words still stand
MOVED = "def total(order):\n    from json import dumps\n\n    from shop.tax import LIMIT, Base, rate\n\n    return dumps([order * rate('eu'), LIMIT, Base])\n"
GONE = "def total(order):\n    return order\n"
USES = {
    "a call": "from shop import api\n\n\ndef show(order):\n    return api.rate('eu')\n",
    "an import": "from shop.api import rate\n\n\ndef show(order):\n    return rate('eu')\n",
    "handed on as a value": "from shop import api\n\n\ndef show(order):\n    return map(api.rate, order)\n",
    "a base class": "from shop import api\n\n\nclass Desk(api.Base):\n    pass\n",
    "a constant": "from shop import api\n\n\ndef show(order):\n    return api.LIMIT\n",
    "a name of a library": "from shop import api\n\n\ndef show(order):\n    return api.dumps(order)\n",
}


def _told(tmp_path, base: dict[str, str], head: dict[str, str | None]) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
    """The places that ``diff-impact`` says will break, and those of the review without a model."""
    base = {"shop/__init__.py": "", "shop/tax.py": TAX, **base}
    report = _report(tmp_path, base, {**base, **head})
    findings = review(tmp_path / "repo", "HEAD~1..HEAD").findings
    return (
        {(ref["file_path"], line) for x in report["removed"] for ref in x["referenced_by"] for line in ref["lines"]},
        {(e.path, e.line or 0) for f in findings if f.rule == "removed-still-referenced" for e in f.evidence},
    )


@pytest.mark.parametrize("after", [MOVED, GONE, None], ids=["moved into a function", "deleted", "the file is deleted"])
def test_every_use_of_a_name_that_is_passed_on_no_more_is_told(tmp_path, after):
    files = {f"shop/{name.replace(' ', '_')}.py": text for name, text in USES.items()}
    wanted = {("shop/a_call.py", 5), ("shop/an_import.py", 1), ("shop/handed_on_as_a_value.py", 5), ("shop/a_base_class.py", 4)}
    wanted |= {("shop/an_import.py", 5), ("shop/a_constant.py", 5), ("shop/a_name_of_a_library.py", 5)}
    impact, reviewed = _told(tmp_path, {"shop/api.py": GIVES, **files}, {"shop/api.py": after})
    assert (impact, reviewed) == (wanted, wanted)


def test_a_definition_of_that_name_that_goes_in_another_language_hides_nothing(tmp_path):
    base = {"shop/api.py": GIVES, "shop/desk.py": USES["a call"], "web/old.ts": "export function rate() {}\nexport const more = 1\n"}
    impact, reviewed = _told(tmp_path, base, {"shop/api.py": GONE, "web/old.ts": "export const more = 1\n"})
    assert (impact, reviewed) == ({("shop/desk.py", 5)}, {("shop/desk.py", 5)})


def test_who_has_it_from_a_file_in_between_or_from_the_package_is_told_too(tmp_path):
    use = "\n\n\ndef show(order):\n    return rate('eu')\n"
    files = {
        "shop/near.py": "from . import rate" + use,
        "shop/same.py": "import json; from shop import rate" + use,
        "shop/between.py": "from shop import rate\n",
        "shop/far.py": "from shop.between import rate" + use,
        "shop/star.py": "from shop.between import *\n",  # it has not even the word
        "shop/last.py": "from shop.star import rate" + use,
    }
    impact, reviewed = _told(tmp_path, {**files, "shop/__init__.py": "from shop.tax import rate\n"}, {"shop/__init__.py": ""})
    wanted = {("shop/between.py", 1), *((f"shop/{name}.py", line) for name in ("near", "same", "far", "last") for line in (1, 5))}
    assert (impact, reviewed) == (wanted, wanted)


def test_nobody_looks_behind_a_file_that_has_the_name_from_elsewhere(tmp_path, monkeypatch):
    """One ``import json`` went, and the search went on through each file with a ``json`` of its own: to 1,150 modules, for two minutes."""
    use = "\n\n\ndef show(order):\n    return {}.dumps(order.json())\n"
    files = {
        "shop/api.py": "import json\n\nLIMIT = 5\n",
        "shop/own.py": "import json\n\nfrom shop import api" + use.format("json"),
        "shop/behind.py": "from shop import own" + use.format("own.json"),
        "shop/given.py": "from shop.api import json\n",
        "shop/again.py": "from shop import given\n\njson = given.json\n",
        "shop/far.py": "from shop.again import json" + use.format("json"),
    }
    asked, real = set[str](), removed_uses.lines_naming
    monkeypatch.setattr(
        removed_uses, "lines_naming", lambda repo, head, names, *more: asked.update(names) or real(repo, head, names, *more)
    )
    impact, reviewed = _told(tmp_path, files, {"shop/api.py": "LIMIT = 5\n"})
    assert (impact, reviewed) == ({("shop/given.py", 1), ("shop/again.py", 3)},) * 2
    assert {"api", "given"} <= asked and not {"own", "again", "behind", "far"} & asked, asked


STILL_GIVEN = {
    "another line gives it": "from shop.tax import *\n",
    "it is defined there now": "def rate(region):\n    return 0.3\n",
    "__getattr__ gives it": "import shop.tax\n\n\ndef __getattr__(name):\n    return getattr(shop.tax, name)\n",
    "the file sets it on itself": "import sys\n\nimport shop.tax\n\nsetattr(sys.modules[__name__], 'rate', shop.tax.rate)\n",
    "a function sets it for the file": "def load():\n    global rate\n    from shop.tax import rate\n",
}


@pytest.mark.parametrize("after", STILL_GIVEN.values(), ids=STILL_GIVEN)
def test_a_name_that_can_still_come_from_there_is_not_told(tmp_path, after):
    assert _told(tmp_path, {"shop/api.py": "from shop.tax import rate\n", "shop/desk.py": USES["a call"]}, {"shop/api.py": after}) == (
        set(),
        set(),
    )


@pytest.mark.parametrize(
    ("line", "told"),
    [("from shop.api import *", set()), ("if len(sys.argv) > 99:\n    from shop.api import rate", {("shop/mid.py", 5)})],
    ids=["a star import", "an import that may not run"],
)
def test_a_file_in_between_that_sets_the_name_on_itself_still_has_it(tmp_path, line, told):
    mid = f"import sys\n\nimport shop.tax\n{line}\n\nsetattr(sys.modules[__name__], 'rate', shop.tax.rate)\n"
    base = {"shop/api.py": "from shop.tax import rate\n", "shop/mid.py": mid, "shop/desk.py": USES["a call"].replace("api", "mid")}
    assert _told(tmp_path, base, {"shop/api.py": GONE}) == (told, told)


@pytest.mark.parametrize(
    ("before", "now", "told"),
    [
        (
            "shop/api.py",
            {"shop/api/__init__.py": "from shop.tax import rate\n\nfrom .parts import total\n", "shop/api/parts.py": GONE},
            set(),
        ),
        ("shop/api.py", {"shop/api/__init__.py": "from .parts import total\n", "shop/api/parts.py": GONE}, {("shop/desk.py", 5)}),
        ("shop/api/__init__.py", {"shop/api.py": GONE}, {("shop/desk.py", 5)}),
    ],
    ids=["a package that gives it", "a package that does not", "a package made a module"],
)
def test_a_module_that_is_in_another_file_now(tmp_path, before, now, told):
    base = {before: "from shop.tax import rate\n\n\n" + GONE, "shop/desk.py": USES["a call"]}
    assert _told(tmp_path, base, {before: None, **now}) == (told, told)


SRC = '[project]\nname = "shop"\n\n[tool.setuptools.packages.find]\nwhere = ["src"]\n'
TAKES_IT = "from shop.tax import rate\nfrom shop import api\n\n\ndef show():\n    return rate('eu'), api.dumps\n"
_NOW = {"src/shop/__init__.py": "", "src/shop/tax.py": TAX, "src/shop/api.py": GIVES}
_ANEW = {path.replace("shop", "store"): text.replace("shop", "store") for path, text in _NOW.items()}
_COPY = {path.replace("src", "examples"): text for path, text in _NOW.items()}
_ALL = {("docs/conf.py", 1), ("docs/conf.py", 6)}
_LOST = _ALL | {("src/shop/api.py", 3), ("src/shop/api.py", 7)}  # which takes it, too
_STAYS = {("docs/conf.py", 6)}  # as of any file that moves: its functions are told by the review alone
_MORE = "\n\n" + "".join(f"PRICE_{n} = {n}\n" for n in range(20))
MOVES = {
    "into src": ({}, _NOW, set(), set()),
    "into src, and no settings say so": ({}, {**_NOW, "pyproject.toml": ""}, set(), set()),
    "into src, and a function goes on the way": ({}, {**_NOW, "src/shop/tax.py": "LIMIT = 5\n"}, _LOST, _LOST),
    "into src, and git still sees that it is the file without the function": (
        {"shop/tax.py": TAX + _MORE},
        {**_NOW, "src/shop/tax.py": TAX.replace("def rate(region):\n    return 0.2\n\n\n", "") + _MORE},
        _LOST,
        _LOST,
    ),
    "to another name": ({}, _ANEW, _STAYS, _ALL),
    "into src, and one of the old name stays": ({}, {**_NOW, "shop/__init__.py": ""}, _STAYS, _ALL),
    "nowhere, and an example has a copy": (_COPY, {}, _ALL, _ALL),
    "nowhere, and another service has one of its name": (
        {path.replace("examples", "web"): text for path, text in _COPY.items()} | {"web/run.py": "from shop.tax import rate\n"},
        {},
        _ALL,
        _ALL,
    ),
}


@pytest.mark.parametrize(("before", "now", "impact", "reviewed"), MOVES.values(), ids=MOVES)
def test_a_package_that_moves_is_gone_only_where_no_import_finds_it(tmp_path, before, now, impact, reviewed):
    """``from shop.tax import rate`` finds it in ``src/shop`` as it did in ``shop``: its functions and what it passes on."""
    base = {"shop/api.py": GIVES, "docs/conf.py": TAKES_IT, "pyproject.toml": SRC.replace("src", "."), **before}
    gone = dict.fromkeys(("shop/__init__.py", "shop/tax.py", "shop/api.py"))
    assert _told(tmp_path, base, {"pyproject.toml": SRC, **gone, **now}) == (impact, reviewed)


def test_a_module_that_becomes_a_package_in_src_is_still_found(tmp_path):
    base = {
        "cart.py": GIVES,
        "pyproject.toml": SRC.replace("src", "."),
        "docs/conf.py": "from cart import dumps, total\n\ntotal(dumps(1))\n",
    }
    assert _told(tmp_path, base, {"pyproject.toml": SRC, "cart.py": None, "src/cart/__init__.py": GIVES}) == (set(), set())


_HELPER = {"utils.py": TAX, "run.py": "from utils import rate\n\nrate('eu')\n"}
_SERVICE = {"shop/tax.py": TAX, "shop/__init__.py": "", "run.py": "from shop.tax import rate\n\nrate('eu')\n"}
ELSEWHERE = {
    "into lib": (_HELPER, {"utils.py": None, "lib/utils.py": TAX}),
    "into a package": ({**_HELPER, "app/__init__.py": ""}, {"utils.py": None, "app/utils.py": TAX}),
    "it goes, and another of its name comes": (
        _HELPER,
        {"utils.py": None, "lib/utils.py": "import os\n\n\ndef home():\n    return os.getcwd()\n"},
    ),
    "a package into a folder of services": (
        _SERVICE,
        {"shop/tax.py": None, "shop/__init__.py": None, "services/shop/tax.py": TAX, "services/shop/__init__.py": ""},
    ),
}


@pytest.mark.parametrize(("before", "after"), ELSEWHERE.values(), ids=ELSEWHERE)
@pytest.mark.parametrize(
    "settings", [{}, {"pyproject.toml": '[project]\nname = "shop"\n'}], ids=["no settings", "settings that name no folder"]
)
def test_what_moves_to_where_python_does_not_look_is_gone(tmp_path, before, after, settings):
    """Only the folder of ``run.py`` is searched, and none in it."""
    _, reviewed = _told(tmp_path, {**before, **settings}, after)
    assert reviewed == {("run.py", 1), ("run.py", 3)}


def test_a_module_with_the_name_of_its_function_moves_into_src(tmp_path):
    """``from shop import rate`` is the module, and ``rate.rate`` the function in it, as it was; and a word in a list is no use."""
    files = {
        "shop/__init__.py": "VERSION = 1\n",
        "shop/rate.py": "def rate(region):\n    return 0.2\n",
        "shop/inner.py": "from . import rate\n\n\ndef total():\n    return rate.rate('eu')\n",
        "shop/given.py": "from .rate import *\n",
    }
    users = {
        "docs/late.py": "def show():\n    from shop import rate\n\n    return rate.rate('eu')\n",
        "docs/star.py": "given = None\n\n\ndef show():\n    global given\n    from shop import given\n\n    return given.rate('eu')\n",
        "docs/words.py": "NAMES = ['rate']\n\n\ndef first():\n    from shop import rate\n    from shop.rate import rate\n\n    return rate\n",
    }
    now = {f"src/{path}": text for path, text in {"shop/tax.py": TAX, **files}.items()}
    base = {**files, **users, "pyproject.toml": SRC.replace("src", ".")}
    assert _told(tmp_path, base, {"pyproject.toml": SRC, "shop/tax.py": None, **dict.fromkeys(files), **now}) == (set(), set())


ASKS = "'json' in sys.modules, sys.modules.get(name) is None, hasattr(sys.modules.get(name), 'rate'), isinstance(sys.modules[name], str)"


@pytest.mark.parametrize(
    ("uses", "told"), [(ASKS, {"rate", "own"}), ("sorted(sys.modules)", {"own"})], ids=["it only asks", "it can be more"]
)
def test_a_file_that_uses_sys_modules(tmp_path, uses, told):
    """One that only asks what is loaded does not write itself: what it gives no more is gone. With any other use it may have set the
    imported name on itself, so nothing is told of that; a definition that is gone is told as ever."""
    base = {
        "shop/__init__.py": "",
        "shop/tax.py": TAX,
        "shop/api.py": "from shop.tax import rate\n\n\ndef own():\n    return 1\n",
        "shop/desk.py": "from shop import api\n\n\ndef show(order):\n    return api.rate('eu') + api.own()\n",
    }
    report = _report(tmp_path, base, {"shop/api.py": f"import sys\n\n\ndef loaded(name):\n    return {uses}\n"})
    places = {(x["name"], ref["file_path"], *ref["lines"]) for x in report["removed"] for ref in x["referenced_by"]}
    assert places == {(name, "shop/desk.py", 5) for name in told}


@pytest.mark.parametrize(
    ("file", "before", "now", "user", "line"),
    [
        ("shop/__init__.py", "from . import _core\n", "", "shop/desk.py", "from shop import _core\n"),
        ("web/redis.py", "from redis import Pool, Redis\n", "from redis import Redis\n", "web/cache.py", "from redis import Pool\n"),
    ],
    ids=["a module of the package that only the build makes", "a library with the name of the file"],
)
def test_who_has_the_name_from_elsewhere_is_not_told(tmp_path, file, before, now, user, line):
    assert _told(tmp_path, {file: before, user: line}, {file: now}) == (set(), set())


def test_an_import_that_went_with_its_last_use_is_no_news(tmp_path):
    """Others import ``dumps`` themselves, or go on without it: nobody took it from api.py."""
    own = "from json import dumps\n\nfrom shop import api\n\n\ndef show(order):\n    return dumps(api.total(order))\n"
    caught = "try:\n    from shop.api import dumps\nexcept ImportError:\n    dumps = str\n"
    typed = "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from shop.api import dumps\n"
    base = {"shop/api.py": GIVES, "shop/own.py": own, "shop/caught.py": caught, "shop/typed.py": typed}
    assert _told(tmp_path, base, {"shop/api.py": GIVES.replace("from json import dumps\n\n", "")}) == (set(), set())


TS = {
    "tsconfig.json": "{}\n",
    "src/tax.ts": "export function rate() { return 1 }\nexport function other() { return 2 }\n",
    "src/index.ts": 'export { rate, other } from "./tax"\n',
    "src/pay.ts": 'import { rate } from "./index"\nexport function total() { return rate() }\n',
    "src/old.ts": "export function rate() { return 3 }\nexport const more = 1\n",
}


_LESS = {"src/index.ts": 'export { other } from "./tax"\n'}
TS_AFTER = {
    "it reads it off a module": {
        "src/index.ts": 'import * as tax from "./tax"\nexport { other } from "./tax"\nexport function twice() { return 2 * tax.rate() }\n'
    },
    "it uses it itself": {
        "src/index.ts": 'import { rate } from "./tax"\nexport { other } from "./tax"\nexport function twice() { return 2 * rate() }\n'
    },
    "the file is deleted": {"src/index.ts": None},
    "its definition goes, too": {**_LESS, "src/tax.ts": "export function other() { return 2 }\n"},
    "another definition of that name goes": {**_LESS, "src/old.ts": "export const more = 1\n"},
}


@pytest.mark.parametrize("after", TS_AFTER.values(), ids=TS_AFTER)
def test_a_typescript_file_that_passes_a_name_on_no_more(git_repo, after):
    """Both commands as a person types them."""
    repo = git_repo("shop")
    for path, text in TS.items():
        repo.write(path, text)
    repo.commit("base")
    for path, text in after.items():
        (repo.path / path).unlink() if text is None else repo.write(path, text)
    repo.commit("less of it")
    _type(repo.path, "build")
    impact, reviewed = (
        json.loads(_type(repo.path, *words))
        for words in (["diff-impact", "HEAD~1..HEAD", "--json"], ["review", "HEAD~1..HEAD", "--no-model", "--format", "json"])
    )
    broken = {("src/pay.ts", 1), ("src/pay.ts", 2)}
    assert {(ref["file_path"], line) for x in impact["removed"] for ref in x["referenced_by"] for line in ref["lines"]} == broken
    told = [(e["path"], e["line"]) for f in reviewed["findings"] if f["rule"] == "removed-still-referenced" for e in f["evidence"]]
    assert sorted(told) == sorted(broken)  # each once
