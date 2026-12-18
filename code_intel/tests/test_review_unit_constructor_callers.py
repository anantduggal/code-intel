"""A changed ``__init__``'s callers (code_intel.review.unit_review): the lines that construct its class, or a subclass
that inherits it, since a call of the class is what runs it; never the class's own ``class`` line."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review
from code_intel.review.unit_review import review_units

MODELS = (
    "class Base:\n"
    "    def __init__(self, size):\n"
    "        self.size = size\n"
    "\n\n"
    "class Worker(Base):\n"
    "    pass\n"
    "\n\n"
    "class Own:\n"
    "    def __init__(self):\n"
    "        self.n = 0\n"
)
USE = "from pkg.models import Own, Worker\n\n\ndef start():\n    return Worker(3)\n\n\ndef fresh():\n    return Own()\n"


@pytest.fixture
def built_repo(git_repo):
    repo = git_repo("built")
    for path, text in {"pkg/__init__.py": "", "pkg/models.py": MODELS, "pkg/use.py": USE}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/models.py", MODELS.replace("self.size = size", "self.size = size * 2").replace("self.n = 0", "self.n = 1"))
    repo.commit("head")
    return repo


def _init_units(repo):
    units = review_units(review(repo.path, "HEAD~1..HEAD", checks=()))
    return {u.symbol: u for u in units if u.symbol.endswith(".__init__")}


def test_a_changed_init_is_called_where_its_class_or_a_subclass_is_constructed(built_repo):
    inits = _init_units(built_repo)
    assert sorted(inits) == ["Base.__init__", "Own.__init__"]
    for qual, made, line, call in [("Base.__init__", "Worker", 5, "start"), ("Own.__init__", "Own", 9, "fresh")]:
        callers = [i for i in inits[qual].items if i["kind"] == "caller"]
        assert [(i["path"], i["line"], i["symbol"].split(":")[1]) for i in callers] == [("pkg/use.py", line, call)]
        assert callers[0]["why"] == f"constructs `{made}`, which runs `{qual}`"
        assert inits[qual].fields()["callers"] == f"pkg/use.py:{line} in {call} (constructs {made}):  return {made}(" + (
            "3)" if made == "Worker" else ")"
        )


def test_a_removed_init_is_shown_where_its_class_is_still_constructed(git_repo):
    repo = git_repo("unbuilt")
    for path, text in {"pkg/__init__.py": "", "pkg/models.py": MODELS, "pkg/use.py": USE}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/models.py", MODELS.replace("    def __init__(self):\n        self.n = 0\n", "    n = 0\n"))
    repo.commit("head")
    units = review_units(review(repo.path, "HEAD~1..HEAD", checks=()))
    gone = next(u for u in units if u.kind == "removed" and u.symbol == "Own.__init__")
    assert gone.fields()["callers"] == "pkg/use.py:9 in fresh (constructs Own):  return Own()"
