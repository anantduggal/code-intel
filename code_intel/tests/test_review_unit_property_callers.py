"""A changed property's callers (code_intel.review.unit_review): the lines that read it, since a read runs the getter."""

from __future__ import annotations

from code_intel.review.engine import review
from code_intel.review.unit_review import review_units

MODELS = "class Box:\n    @property\n    def size(self):\n        return 1\n"
USE = (
    "from pkg.models import Box\n"
    "\n\n"
    "def bigger(box: Box):\n"
    "    return box.size + 1\n"
    "\n\n"
    "def empty(box: Box):\n"
    "    if box.size == 0:\n"
    "        return True\n"
    "    return False\n"
)


def test_a_changed_property_is_called_where_it_is_read(git_repo):
    repo = git_repo("prop")
    for path, text in {"pkg/__init__.py": "", "pkg/models.py": MODELS, "pkg/use.py": USE}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/models.py", MODELS.replace("return 1", "return None"))
    repo.commit("head")
    units = review_units(review(repo.path, "HEAD~1..HEAD", checks=()))
    size = next(u for u in units if u.symbol == "Box.size")
    callers = [i for i in size.items if i["kind"] == "caller"]
    assert [(i["path"], i["line"]) for i in callers] == [("pkg/use.py", 5), ("pkg/use.py", 9)]
    assert {i["why"] for i in callers} == {"reads `Box.size`"}
    assert size.fields()["callers"].splitlines()[0] == "pkg/use.py:5 in bigger:  return box.size + 1"


def test_a_changed_reader_lists_the_getter_it_reads_as_a_callee_it_reads(git_repo):
    repo = git_repo("reader")
    for path, text in {"pkg/__init__.py": "", "pkg/models.py": MODELS, "pkg/use.py": USE}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/use.py", USE.replace("return box.size + 1", "return box.size + 2"))
    repo.commit("head")
    units = review_units(review(repo.path, "HEAD~1..HEAD", checks=()))
    bigger = next(u for u in units if u.symbol == "bigger")
    callees = [i for i in bigger.items if i["kind"] == "callee"]
    assert [(i["path"], i["why"]) for i in callees] == [("pkg/models.py", "`bigger` reads it")]
