"""A Python module has a variable no more: whoever still takes it is told, by ``code-intel diff-impact`` and by ``code-intel review --no-model``.

All cases lie in one repository, each in a package of its own and with names that no other has: ``%`` stands for its number. Python itself
is the judge: it loads the user of each case in GOES before the change and not after it, and that of each in STAYS before and after."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field

from code_intel.review.engine import review
from code_intel.tests.test_pr_report import _report


@dataclass
class Case:
    before: dict[str, str]
    after: dict[str, str | None]  # None: the file goes
    told: dict[str, tuple[int, ...]] = field(default_factory=dict)  # file -> the lines that break
    line: int = 1  # where the variable was bound


USE = "from c%.tax import RATE%\n\nk = RATE%\n"
BOTH = {"use.py": (1, 3)}
RATE, NONE = "RATE% = 0.2\n", "x = 1\n"
OF_ITSELF = "import sys\n\nif sys.version_info < (3,):\n    RATE% = RATE%\nelse:\n    RATE% = 1\n"


def _of(tax: str, after: str | None, told: dict[str, tuple[int, ...]] = BOTH, line: int = 1, use: str = USE, **more: str) -> Case:
    return Case({"tax.py": tax, "use.py": use} | {f"{name}.py": text for name, text in more.items()}, {"tax.py": after}, told, line)


GOES = {
    "a number": _of(RATE, NONE),
    "what a call makes": _of('"""Routes."""\n\nRATE% = dict(\n    a=1,\n)\n', '"""Routes."""\n', line=3),
    "one with a type": _of("RATE%: float = 0.2\n", NONE),
    "one of two": _of("b, RATE% = 1, 2\n", "b = 1\n"),
    "the name of a loop": _of("for RATE% in (1, 2):\n    pass\n", NONE),
    "one that is renamed": _of(RATE, "RATES% = 0.2\n"),
    "its module is deleted": _of(RATE, None),
    "only its type is left": _of("RATE%: float = 0.2\n", "RATE%: float\n"),
    "only a type checker still has it": _of(RATE, "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    RATE% = 0.2\n"),
    "under another name": _of(RATE, NONE, use="from c%.tax import RATE% as z\n\nk = z\n"),
    "read off the module": _of(RATE, NONE, {"use.py": (3,)}, use="from c% import tax\n\nk = tax.RATE%\n"),
    "in a function": _of(RATE, NONE, {"use.py": (2, 4)}, use="def f():\n    from c%.tax import RATE%\n\n    return RATE%\n\n\nf()\n"),
    "given on by the package": _of(
        RATE, NONE, {"__init__.py": (1,), "use.py": (1, 3)}, use=USE.replace("c%.tax", "c%"), __init__="from c%.tax import RATE%\n"
    ),
    "by a star": _of(RATE, NONE, {"use.py": (3,)}, use="from c%.tax import *\n\nk = RATE%\n"),
    "its own module still reads it": _of(RATE + "\n\ndef f():\n    return RATE%\n", "def f():\n    return RATE%\n", {"tax.py": (2,)}, use="from c%.tax import f\n\nf()\n"),
    "a blueprint that is renamed": _of(  # flask is not here: any call that gets a name for itself
        "from types import ModuleType\n\nRATE% = ModuleType('RATE%', __name__)\n", "from types import ModuleType\n\nbp = ModuleType('RATE%', __name__)\n", line=3
    ),
    "one of a chain": _of("x = RATE% = 1\n", NONE),
    "its line stays, and is a function's own now": _of("if x := 1:\n    RATE% = 2\n", "def f():\n    RATE% = 2\n", line=2),
    "only what adds to it is left": _of("RATE% = [1]\nRATE% += [2]\n", "RATE% += [2]\n", BOTH | {"tax.py": (1,)}),
    "its user adds to what a star brought": _of("RATE% = [1]\n", NONE, {"use.py": (3,)}, use="from c%.tax import *\n\nRATE% += [2]\n"),
    "its user makes its own of what a star brought": _of("RATE% = [1]\n", NONE, {"use.py": (3,)}, use="from c%.tax import *\n\nRATE% = [*RATE%, 2]\nk = RATE%\n"),
    "its user adds to that of the module": _of(RATE, NONE, {"use.py": (3,)}, use="from c% import tax\n\ntax.RATE% += 1\n"),
    "what a match leaves over": _of("match {1: 2}:\n    case {**RATE%}:\n        pass\n", NONE, line=2),
    "the user waits for a module that is not there, and it is": _of(RATE, NONE, {"use.py": (2,)}, use="try:\n    from c%.tax import RATE%\nexcept ModuleNotFoundError:\n    pass\n"),
    "the package brings the module itself": _of(RATE, NONE, {"use.py": (3,)}, use="from c% import tax\n\nk = tax.RATE%\n", __init__="from . import tax\n"),
    "a file with a byte order mark": _of("\ufeff" + RATE, "\ufeff" + NONE),
    "a file beside it loses one of its name": Case(
        {"tax.py": RATE, "use.py": USE, "far.py": "\n" + RATE, "also.py": USE.replace("tax", "far")},
        {"tax.py": NONE, "far.py": NONE},
        BOTH | {"also.py": (1, 3)},
    ),
    "the package that gave it on drops it, too": Case(
        {"tax.py": RATE, "__init__.py": "from c%.tax import RATE%\n", "use.py": USE.replace("c%.tax", "c%")}, {"tax.py": NONE, "__init__.py": ""}, BOTH
    ),
    "a module says of itself that it is a package, and no more": _of("__path__ = ['c%']\n", NONE, use="from c%.tax import __path__\n\nk = __path__\n"),
    "a function of its name goes elsewhere": Case(
        {"tax.py": RATE, "use.py": USE, "other.py": "def RATE%(): ...\n\n\ny = 1\n"}, {"tax.py": NONE, "other.py": "y = 1\n"}, BOTH
    ),
}  # fmt: skip
STAYS = {
    "it is a function now": _of(RATE, "def RATE%(): ...\n", {}),
    "it is imported now": _of(RATE, "from c%.new import RATE%\n", {}, new=RATE),
    "a star brings it": _of(RATE, "from c%.new import *\n", {}, new=RATE),
    "it is set in a branch": _of(RATE, "try:\n    RATE% = 1\nexcept ValueError:\n    RATE% = 2\n", {}),
    "a match gives it": _of(RATE, "match {1: 2}:\n    case {**RATE%}:\n        pass\n", {}),
    "the user goes on without its module": _of(RATE, None, {}, use="try:\n    from c%.tax import RATE%\nexcept ModuleNotFoundError:\n    RATE% = 0\n"),
    "the package gives an object that has the module's name": _of(
        "class Tax:\n    RATE% = 1\n\n\ntax = Tax()\nRATE% = 2\n", "class Tax:\n    RATE% = 1\n\n\ntax = Tax()\n", {},
        use="from c% import tax\n\nk = tax.RATE%\n", __init__="from .tax import tax\n",
    ),
    "its user has one of its own before it reads it": _of(RATE, NONE, {}, use="from c%.tax import *\n\nRATE% = 1\nRATE% = [RATE%]\nk = RATE%\n"),
    "a function adds to its own": _of(RATE, NONE, {}, use="def f():\n    RATE% = 1\n    RATE% += 1\n    return RATE%\n\n\nf()\n"),
    "one arm of a try goes": _of("try:\n    RATE% = 1\nexcept ValueError:\n    RATE% = 2\n", RATE, {}),
    "each package has one": Case({"__init__.py": "__path__ = [*__path__]\n", "use.py": "from c% import __path__\n"}, {"__init__.py": ""}),
    "each module has one": _of("__doc__ = 'c%'\n", NONE, {}, use="from c%.tax import __doc__\n"),
    "its module makes it": _of(RATE, "def __getattr__(name):\n    return 1\n", {}),
    "its module sets it by name": _of(RATE, "globals()['RATE%'] = 1\n", {}),
    "a function sets it": _of(RATE, "def load():\n    global RATE%\n    RATE% = 1\n\n\nload()\n", {}),
    "the user has its own": _of(RATE, NONE, {}, use="RATE% = 2\n\nk = RATE%\n"),
    "the user goes on without it": _of(RATE, NONE, {}, use="try:\n    from c%.tax import RATE%\nexcept ImportError:\n    RATE% = 0\n"),
    "the import went along": Case({"tax.py": RATE, "use.py": USE}, {"tax.py": NONE, "new.py": RATE, "use.py": USE.replace("tax", "new")}),
    "its module goes elsewhere as it is, and sets it from itself": Case(
        {"tax.py": OF_ITSELF, "use.py": USE}, {"tax.py": None, "new.py": OF_ITSELF, "use.py": USE.replace("tax", "new")}
    ),
    "its module is a package": Case({"tax.py": RATE, "use.py": USE}, {"tax.py": None, "tax/__init__.py": RATE}),
    "it went with its only use": Case({"tax.py": RATE, "use.py": USE}, {"tax.py": NONE, "use.py": "k = 1\n"}),
    "a class's own goes": _of("class Tax:\n    RATE% = 1\n    b = 2\n", "class Tax:\n    b = 2\n", {}, use="from c%.tax import Tax\n\nk = Tax.b\n"),
    "a function's own goes": _of("def f():\n    RATE% = 1\n    return 1\n", "def f():\n    return 1\n", {}, use="from c%.tax import f\n\nk = f()\n"),
}  # fmt: skip

LOADS = """import importlib, json, sys
sys.path.insert(0, sys.argv[1])
loads = {}
for name in json.loads(sys.argv[2]):
    try:
        importlib.import_module(name + ".use")
        loads[name] = True
    except (ImportError, AttributeError, NameError):
        loads[name] = False
print(json.dumps(loads))"""


def _loads(repo, folders: list[str]) -> list[bool]:
    ran = subprocess.run(
        [sys.executable, "-I", "-B", "-c", LOADS, str(repo), json.dumps(folders)], capture_output=True, text=True, check=True
    )
    return list(json.loads(ran.stdout).values())


def test_who_still_takes_a_variable_that_its_module_has_no_more(tmp_path):
    before: dict[str, str] = {}
    after: dict[str, str | None] = {}
    cases = {**GOES, **STAYS}
    names, folders = list(cases), [f"c{number}" for number in range(len(cases))]
    wanted, lines = {}, {}
    for number, (name, case) in enumerate(cases.items()):
        old = {"__init__.py": ""} | case.before
        before |= {f"c{number}/{path}": text.replace("%", str(number)) for path, text in old.items()}
        after |= {f"c{number}/{path}": text and text.replace("%", str(number)) for path, text in case.after.items()}
        wanted[name] = Counter((f"c{number}/{path}", line) for path, at in case.told.items() for line in at)
        lines[name] = {case.line, 2} if "far.py" in case.before else {case.line} if case.told else set()
    report = _report(tmp_path, before, {**before, **after})
    repo = tmp_path / "repo"
    assert _loads(repo, folders) == [name in STAYS for name in names]
    impact, reviewed = ({name: Counter() for name in names} for _ in range(2))
    defined: dict[str, set[int | None]] = {name: set() for name in names}
    for entry in report["removed"]:
        for ref in entry["referenced_by"]:
            impact[names[int(ref["file_path"].partition("/")[0][1:])]].update((ref["file_path"], line) for line in ref["lines"])
    for found in review(repo, "HEAD~1..HEAD").findings:
        if found.rule == "removed-still-referenced":
            name = names[int(found.path.partition("/")[0][1:])]
            reviewed[name].update((e.path, e.line) for e in found.evidence)
            defined[name].add(found.line)
    assert reviewed == wanted
    assert defined == lines
    assert impact == wanted


def test_a_variable_whose_users_are_looked_up_leaves_no_note(tmp_path):
    """Nobody uses it: there is nothing to say, and nothing that was not looked at."""
    report = _report(tmp_path, {"a.py": "BASE = QUIET = 5\n", "b.py": NONE}, {"a.py": "BASE = 5\n", "b.py": NONE})
    assert (report["removed"], report["notes"]) == ([], [])


def test_a_module_that_may_give_itself_the_name_leaves_its_users_unclear(tmp_path):
    """As who uses a function that is gone from such a module."""
    base = {"a.py": "RATE = 1\nexec('x = 1')\n", "use.py": "from a import RATE\n\nk = RATE\n"}
    (told,) = _report(tmp_path, base, {**base, "a.py": "exec('x = 1')\n"})["removed"]
    assert (told["referenced_by"], told["unclear"]) == ([], [{"file_path": "use.py", "lines": [1, 3]}])


def test_a_package_that_goes_below_src_gives_all_that_it_gave(tmp_path):
    """It is imported as before. So nobody is asked about, not even a file that this Python cannot read. What went on the way is told."""
    tax = "from os import getcwd\n\nRATE = 1\nLIMIT = 2\n"
    users = {"old.py": "from shop.tax import RATE, getcwd\n\nprint RATE, getcwd()\n", "far.py": "from shop.tax import LIMIT, RATE\n"}
    base = {"shop/__init__.py": "", "shop/tax.py": tax, **users}
    after = {"shop/__init__.py": None, "shop/tax.py": None, "src/shop/__init__.py": "", "src/shop/tax.py": tax.replace("LIMIT = 2\n", "")}
    (gone,) = _report(tmp_path, base, {**base, **after})["removed"]
    assert (gone["name"], gone["referenced_by"], gone["unclear"]) == ("LIMIT", [{"file_path": "far.py", "lines": [1]}], [])
