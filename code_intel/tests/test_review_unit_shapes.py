"""Unit review's units (code_intel.review.unit_review) on Python shapes the other unit specs leave out: a decorator
added, a decorated class, an async method, a package re-export, a rename together with its updated caller, a function
moved and edited, a deleted method, a class's base list, and new code between and after existing code.

test_review_unit_review.py pins the fields, the graph items and the budget; test_review_units.py the common cases; the
edge pack the cases a split gets wrong most easily (same-name defs, renames, moves, unparsable sides, line endings).
Each spec here writes its own small public repository, commits a base and a head, and pins which units the change
makes, as (kind, symbol, path), plus the lines that decide it. The units are the same with or without a graph, so the
specs cut them without one, except where a link to another unit is the point.
"""

from __future__ import annotations

from code_intel.review.engine import review
from code_intel.review.unit_review import Units, review_units


def _cut(git_repo, base: dict[str, str], head: dict[str, str | None], *, graphs: bool = False) -> Units:
    """The units of one commit that turns *base* into *head* (a path mapped to None is deleted)."""
    repo = git_repo("pkg")
    for path, text in {"pkg/__init__.py": "", **base}.items():
        repo.write(path, text)
    repo.commit("base")
    for path, text in head.items():
        if text is None:
            repo.remove(path)
        else:
            repo.write(path, text)
    repo.commit("head")
    if graphs:
        return review_units(review(repo.path, "HEAD~1..HEAD", checks=()))
    return review_units(review(repo.path, "HEAD~1..HEAD", graphs=False), repo=repo.path)


def _shapes(units: Units) -> set[tuple[str, str, str]]:
    return {(u.kind, u.symbol, u.path) for u in units}


def _one(units: Units, symbol: str):
    [unit] = [u for u in units if u.symbol == symbol]
    return unit


# --- decorators -----------------------------------------------------------------------------------------------------

CACHE = "import functools\n\n\n@functools.lru_cache(maxsize=8)\ndef lookup(key):\n    return key.upper()\n\n\ndef other():\n    return 1\n"


def test_a_decorator_added_to_an_unchanged_function_is_its_unit(git_repo):
    bare = CACHE.replace("@functools.lru_cache(maxsize=8)\n", "")
    units = _cut(git_repo, {"pkg/cache.py": bare}, {"pkg/cache.py": CACHE})
    assert _shapes(units) == {("function", "lookup", "pkg/cache.py")}
    lookup = _one(units, "lookup")
    assert lookup.start == 4  # the new decorator's line: a decorated def starts at its first decorator
    assert "+  @functools.lru_cache(maxsize=8)" in lookup.diff and " -  " not in lookup.diff


POINT = """from dataclasses import dataclass


@dataclass
class Point:
    x: int
    y: int

    def norm(self):
        return abs(self.x) + abs(self.y)
"""


def test_a_decorated_classs_changed_decorator_is_a_class_unit_without_its_methods(git_repo):
    units = _cut(git_repo, {"pkg/point.py": POINT}, {"pkg/point.py": POINT.replace("@dataclass\n", "@dataclass(frozen=True)\n")})
    assert _shapes(units) == {("class", "Point", "pkg/point.py")}
    body = _one(units, "Point").body
    assert "@dataclass(frozen=True)" in body and "x: int" in body
    assert "def norm" not in body  # its methods are their own units


# --- async methods --------------------------------------------------------------------------------------------------

WORKER = """import asyncio


class Worker:
    async def run(self, jobs):
        for job in jobs:
            await job()
        return len(jobs)
"""


def test_an_async_method_is_a_method_unit(git_repo):
    head = WORKER.replace("await job()", "await asyncio.wait_for(job(), 5)")
    units = _cut(git_repo, {"pkg/worker.py": WORKER}, {"pkg/worker.py": head})
    assert _shapes(units) == {("method", "Worker.run", "pkg/worker.py")}
    assert _one(units, "Worker.run").id == "pkg/worker.py:Worker.run:Method"


# --- a package's re-exports -----------------------------------------------------------------------------------------

INIT = 'from pkg.cart import total\n\n__all__ = ["total"]\n'
CART = "def total(items):\n    return sum(items)\n\n\ndef count(items):\n    return len(items)\n"


def test_a_re_export_added_to_a_package_init_is_its_module_unit(git_repo):
    head = 'from pkg.cart import count, total\n\n__all__ = ["count", "total"]\n'
    units = _cut(git_repo, {"pkg/__init__.py": INIT, "pkg/cart.py": CART}, {"pkg/__init__.py": head})
    assert _shapes(units) == {("module", "<module>", "pkg/__init__.py")}
    diff = _one(units, "<module>").diff
    assert "from pkg.cart import count, total" in diff and '__all__ = ["count", "total"]' in diff


def test_a_re_export_removed_from_a_package_init_is_its_module_unit(git_repo):
    units = _cut(git_repo, {"pkg/__init__.py": INIT, "pkg/cart.py": CART}, {"pkg/__init__.py": "__all__ = []\n"})
    assert _shapes(units) == {("module", "<module>", "pkg/__init__.py")}
    assert "    b1 -  from pkg.cart import total" in _one(units, "<module>").diff  # a base line, numbered as one


# --- renames, moves and deletions -----------------------------------------------------------------------------------

CHECKOUT = "from pkg.cart import total\n\n\ndef checkout(items):\n    return total(items)\n"


def test_a_renamed_function_and_its_updated_caller_are_linked_units(git_repo):
    cart = "def total(items):\n    return sum(items)\n"
    units = _cut(
        git_repo,
        {"pkg/cart.py": cart, "pkg/checkout.py": CHECKOUT},
        {"pkg/cart.py": cart.replace("def total", "def cart_total"), "pkg/checkout.py": CHECKOUT.replace("total", "cart_total")},
        graphs=True,
    )
    assert _shapes(units) == {
        ("function", "cart_total", "pkg/cart.py"),  # one unit at the new name: no removed unit for the old one
        ("function", "checkout", "pkg/checkout.py"),
        ("module", "<module>", "pkg/checkout.py"),  # the import line
    }
    renamed = _one(units, "cart_total")
    assert "b1 -  def total(items):" in renamed.diff  # the old name shows
    assert _one(units, "checkout").id in renamed.linked  # the caller that changed with it


def test_a_function_moved_to_another_file_and_edited_is_one_unit_at_its_new_place(git_repo):
    a = "def helper(x):\n    return x + 1\n\n\ndef keep():\n    return 0\n"
    b = "def other():\n    return 2\n"
    head_b = b + "\n\ndef helper(x):\n    return x + 2\n"
    units = _cut(git_repo, {"pkg/a.py": a, "pkg/b.py": b}, {"pkg/a.py": "def keep():\n    return 0\n", "pkg/b.py": head_b})
    assert _shapes(units) == {("function", "helper", "pkg/b.py")}
    diff = _one(units, "helper").diff
    assert "@@ pkg/a.py" in diff and "return x + 1" in diff and "@@ pkg/b.py" in diff and "return x + 2" in diff


def test_a_deleted_method_is_a_removed_method_unit(git_repo):
    cart = "class Cart:\n    def add(self, item):\n        self.items.append(item)\n\n    def clear(self):\n        self.items = []\n"
    units = _cut(git_repo, {"pkg/cart.py": cart}, {"pkg/cart.py": cart.split("\n\n    def clear")[0] + "\n"})
    assert _shapes(units) == {("removed", "Cart.clear", "pkg/cart.py")}
    clear = _one(units, "Cart.clear")
    assert clear.id == "pkg/cart.py:Cart.clear:Method"
    assert clear.body.startswith("[base] pkg/cart.py") and "self.items = []" in clear.body


# --- class headers --------------------------------------------------------------------------------------------------

BASES = (
    "class Base:\n    pass\n\n\nclass Mixin:\n    pass\n\n\nclass Cart(Base):\n    size = 0\n\n    def add(self):\n        self.size += 1\n"
)


def test_a_changed_base_class_list_is_a_class_unit(git_repo):
    units = _cut(git_repo, {"pkg/cart.py": BASES}, {"pkg/cart.py": BASES.replace("class Cart(Base):", "class Cart(Base, Mixin):")})
    assert _shapes(units) == {("class", "Cart", "pkg/cart.py")}
    assert "def add" not in _one(units, "Cart").body


# --- new code -------------------------------------------------------------------------------------------------------

PAIR = "def first(x):\n    y = x * 2\n    return y\n\n\ndef second(x):\n    y = x + 2\n    return y\n"


def test_a_new_function_between_two_is_one_unit_with_only_added_lines(git_repo):
    head = PAIR.replace("\n\ndef second", "\n\ndef middle(x):\n    return x\n\n\ndef second")
    units = _cut(git_repo, {"pkg/pair.py": PAIR}, {"pkg/pair.py": head})
    assert _shapes(units) == {("function", "middle", "pkg/pair.py")}  # first and second did not change
    assert " -  " not in _one(units, "middle").diff  # nothing removed: every line is new


def test_a_new_class_is_a_class_unit_plus_a_unit_per_method(git_repo):
    ledger = "class Ledger:\n    kind = 'cash'\n\n    def post(self, amount):\n        return amount\n"
    units = _cut(git_repo, {"pkg/pair.py": PAIR}, {"pkg/pair.py": PAIR + "\n\n" + ledger})
    assert _shapes(units) == {("class", "Ledger", "pkg/pair.py"), ("method", "Ledger.post", "pkg/pair.py")}
