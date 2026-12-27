"""After an edit of a Python file only those who can see what changed are read again, and the graph is that of a fresh build all the same."""

from __future__ import annotations

import re
import textwrap
from collections import Counter, UserDict
from collections.abc import Callable, Set
from pathlib import Path

import pytest

from code_intel.freshness.refresh import _who_can_see
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import INITIAL_FILES, Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.test_update_asks_an_edited_file_again import FILES as CARTS
from pipeline import py_shown
from pipeline.call_tracer import trace_calls
from pipeline.file_walker import walk_repo
from pipeline.import_resolver import resolve_imports
from pipeline.parser import parse_repo, parse_tree

A_AND_B = "class A:\n    def run(self): return 1\n\n\nclass B:\n    def run(self): return 2\n"
#: Edits by which the links of a file change that never says the name of the edited statement: files, the edited one, its text before and
#: after, and the link that the reader has then.
UNSAID = {
    "a name comes into __all__": (
        {"shop/__init__.py": "from shop.made import *\n", "shop/made.py": "__all__ = ['one']\n\n\ndef one(): return 1\n\n\ndef _two(): return 2\n",
         "app/use.py": "from shop import *\n\n\ndef use(): return _two()\n"},
        "shop/made.py", "__all__ = ['one']", "__all__ = ['one', '_two']",
    ),
    "a list that hides what a star import took": (
        {"shop/__init__.py": "from shop.made import  *\n", "shop/made.py": "def one(): return 1\n",
         "app/use.py": "from shop import one\n\n\ndef use(): return one()\n"},
        "shop/made.py", "def one()", "__all__ = []\n\n\ndef one()",
    ),
    "a name that a star import on the way took": (
        {"shop/__init__.py": "try:\n    from shop.fast import *\nexcept ImportError:\n    from shop.made import*\n", "shop/made.py": "def one(): return 1\n",
         "shop/fast.py": "def one(): return 2\n", "app/use.py": "import shop\n\n\ndef use(): return shop.one()\n"},
        "shop/fast.py", "def one()", "def other()",
    ),
    "a fixture under another name": (
        {"shop.py": A_AND_B, "tests/conftest.py": "import pytest\nfrom shop import A, B\n\n\n@pytest.fixture(name='thing')\ndef _made(): return A()\n",
         "tests/test_thing.py": "def test_thing(thing): return thing.run()\n"},
        "tests/conftest.py", "return A()", "return B()",
    ),
    "a __getattr__ of a module": (
        {"shop.py": A_AND_B + "\n\ndef lazy(): return A()\n", "app/use.py": "import shop\n\n\ndef use(): return shop.lazy().run(), shop.late().run()\n"},
        "shop.py", "def lazy(): return A()\n", "def lazy(): return A()\n\n\ndef __getattr__(name): return B\n",
    ),
    "the only import that loads a submodule": (
        {"shop/__init__.py": "", "shop/auth.py": "class Token:\n    def run(self): return 1\n", "app/load.py": "import shop.auth\n",
         "app/use.py": "import shop\n\n\ndef use(): return shop.auth.Token().run()\n"},
        "app/load.py", "import shop.auth\n", "import os\n",
    ),
    "a fixture that every test uses": (
        {"shop.py": A_AND_B, "tests/conftest.py": "import pytest\n\n\n@pytest.fixture\ndef ready(): return 1\n", "tests/test_a.py": "def test_a(): return 1\n"},
        "tests/conftest.py", "@pytest.fixture\n", "@pytest.fixture(autouse=True)\n",
    ),
    "an attribute set through another name": (
        {"shop.py": A_AND_B + "\n\nclass Page:\n    def __init__(self):\n        self.x = A()\n\n    def fill(self, raw) -> None:\n        page = self\n        print(page, raw)\n",
         "app/use.py": "from shop import Page\n\n\ndef use(p: Page): return p.x.run()\n"},
        "shop.py", "print(page, raw)", "page.x = raw",
    ),
    "what a with statement gives, behind a written result": (
        {"shop.py": A_AND_B + "\n\nclass Own(A):\n    def __enter__(self) -> 'A': return self\n\n    def __exit__(self, *of): return None\n\n    def run(self): return 3\n",
         "app/use.py": "from shop import Own\n\n\ndef use():\n    with Own() as o:\n        return o.run()\n"},
        "shop.py", "-> 'A': return self", "-> 'A': return A()",
    ),
    "a subclass with a method of its own": (
        {"shop.py": A_AND_B + "\n\nclass Shop:\n    def make(self): return A()\n", "sub.py": "from shop import B, Shop\n\n\nclass Sub(Shop):\n    pass\n",
         "app/use.py": "from shop import Shop\n\n\ndef use(s: Shop): return s.make().run()\n"},
        "sub.py", "    pass\n", "    def make(self): return B()\n",
    ),
    "a name that becomes a property": (
        {"shop.py": A_AND_B + "\n\nclass Cart:\n    def __init__(self):\n        self.extra = 1\n", "box.py": "from shop import Cart\n\n\ndef cart() -> Cart: return Cart()\n",
         "app/use.py": "from box import cart\n\n\ndef use(): return cart().extra\n"},
        "shop.py", "    def __init__(self):\n        self.extra = 1\n", "    @property\n    def extra(self): return 1\n",
    ),
    "a class on the way that has a member of a function's name": (
        {"shop.py": A_AND_B, "base.py": "from shop import A, B\n\n\nclass Base:\n    made: type[A]\n\n    def __init__(self):\n        self.made = A()\n        self.env.globals['x'] = 1\n",
         "app/use.py": "from base import Base\n\n\nclass Use(Base):\n    def use(self): return self.made.run()\n"},
        "shop.py", "class A:\n    def run(self)", "class A:\n    def walk(self)",
    ),
    "a class on the way that sets what no text says": (
        {"shop.py": A_AND_B, "base.py": "from shop import A, B\n\n\nclass Base:\n    def __init__(self, **more):\n        self.made = A()\n        for name in more:\n            self.last = setattr(self, name, 1)\n",
         "app/use.py": "from base import Base\n\n\nclass Use(Base):\n    def use(self): return self.made.run()\n"},
        "shop.py", "class A:\n    def run(self)", "class A:\n    def walk(self)",
    ),
    "a module under another name, from a file between": (
        {"shop.py": A_AND_B + "\n\ndef make(): return A()\n", "hub.py": "import shop\n\nu = shop\n", "app/use.py": "from hub import u\n\n\ndef use(): return u.make().run()\n"},
        "shop.py", "def make(): return A()", "def make(): return B()",
    ),
    "a path in quotes": (
        {"shop/__init__.py": "", "shop/db.py": "def make(): return 1\n\n\nclass Till:\n    def open(self): return 1\n",
         "tests/test_a.py": "def test_a(monkeypatch):\n    monkeypatch.setattr('shop.db.make', None)\n    monkeypatch.setattr('shop.db.Till.open', None)\n"},
        "shop/db.py", "def make(): return 1", "make = None",
    ),
    "a second function of a name that nobody imports": (
        {"shop.py": "def lonely(): return 1\n", "other.py": "def other(): return 1\n", "app/use.py": "def use(): return lonely()\n"},
        "other.py", "def other(): return 1\n", "def lonely(): return 1\n",
    ),
    "a name for a part of a sum": (
        {"shop.py": f"{A_AND_B}\n\nn = 1 + len([held := A()])\n", "app/use.py": "from shop import held\n\n\ndef use(): return held.run()\n"},
        "shop.py", "held := A()", "held := B()",
    ),
}  # fmt: skip


#: What the call tracer does not look at yet.
NOT_YET = {
    "a name comes into __all__",
    "a __getattr__ of a module",
    "a fixture that every test uses",
    "an attribute set through another name",
    "what a with statement gives, behind a written result",
}


@pytest.mark.parametrize("name", UNSAID)
def test_who_never_says_the_edited_name_has_the_links_of_a_fresh_build(tmp_path: Path, name: str) -> None:
    files, path, old, new = UNSAID[name]
    repo, kept = Repo(tmp_path / "repo"), tmp_path / "kept" / "graph.db"
    for file, text in {**files, **{f"pad/m{n}.py": f"PAD_{n} = 1\n" for n in range(9)}}.items():
        repo.write(file, text)
    repo.commit("before")
    build(repo.path, kept, incremental=False)
    before, text = tmp_path / "before" / "graph.db", files[path]
    build(repo.path, before, incremental=False)
    assert text.count(old) == 1
    # there and back; with a comment, for a text that was there before has its graph taken out again
    for number, now in enumerate((text.replace(old, new), f"{text}# back\n")):
        repo.write(path, now)
        said = build(repo.path, kept, incremental=True)
        assert "Incremental build complete" in said, said
        fresh = tmp_path / f"fresh{number}" / "graph.db"
        build(repo.path, fresh, incremental=False)
        assert stored_db_diff(kept, fresh) == ""
        moves = _links_of(fresh, "app/use.py", "tests/") != _links_of(before, "app/use.py", "tests/")
        assert number or moves or name in NOT_YET, "the edit moves nothing"


#: Lists of names for a star import, before and after an edit of the list.
LISTS = {
    "one more": ("__all__ = ['cart']\n", "__all__ = ['cart', 'pay']\n"),
    "one less": ("__all__ = ['cart', 'pay']\n", "__all__ = ['cart']\n"),
    "none left": ("__all__ = ['cart', 'pay']\n", "__all__ = []\n"),
    "an empty name comes": ("__all__ = ['cart']\n", "__all__ = ['cart', '']\n"),
    "an empty name goes": ("__all__ = ['cart', '']\n", "__all__ = ['cart', 'pay']\n"),
    "of two lists the last one counts": (
        "__all__ = ['cart']\n__all__ = ['cart', 'pay']\n",
        "__all__ = ['cart', 'pay']\n__all__ = ['cart']\n",
    ),
    "set anew to nothing": ("__all__ = ['cart', 'pay']\n", "__all__ = ['cart', 'pay']\n__all__ = []\n"),
    "added to, then set": ("__all__ = ['cart']\n__all__ += ['pay']\n", "__all__ += ['pay']\n__all__ = ['cart']\n"),
    "set twice, then added to": ("__all__ = ['cart']\n__all__ = ['pay']\n", "__all__ = ['cart']\n__all__ += ['pay']\n"),
    "with a type": ("__all__: list[str] = ['cart']\n", "__all__: list[str] = ['cart', 'pay']\n"),
    "computed": ("__all__ = ['cart']\n", "__all__ = ['cart'] + ['pay']\n"),
    "a text in two pieces": ("__all__ = ['cart']\n", "__all__ = ['cart', 'p' 'ay']\n"),
    "an escape": ("__all__ = ['cart']\n", "__all__ = ['cart', '\\x70ay']\n"),
    "a tuple without brackets": ("__all__ = 'cart',\n", "__all__ = 'cart', 'pay'\n"),
    "added to by a call": ("__all__ = ['cart']\n", "__all__ = ['cart']\n__all__.append('pay')\n"),
    "added to in a branch": ("__all__ = ['cart']\n", "__all__ = ['cart']\nif True:\n    __all__ += ['pay']\n"),
}


@pytest.mark.parametrize("name", LISTS)
def test_an_edit_of_the_names_for_a_star_import(tmp_path: Path, name: str) -> None:
    """Who writes ``from shop import *`` never says the list, and what a name in it means is another thing for the whole file."""
    before, after = LISTS[name]
    shop = "def cart():\n    return 1\n\n\ndef pay():\n    return 2\n\n\n"
    files = {
        "shop/__init__.py": shop + before,
        "app/use.py": "from shop import *\n\n\ndef use():\n    return cart() + pay()\n",
        "app/other.py": "import shop\n\n\ndef other():\n    return shop.pay()\n",
    }
    repo, kept, fresh = Repo(tmp_path / "repo"), tmp_path / "kept" / "graph.db", tmp_path / "fresh" / "graph.db"
    for file, text in {**files, **{f"pad/m{n}.py": f"PAD_{n} = 1\n" for n in range(9)}}.items():
        repo.write(file, text)
    repo.commit("before")
    build(repo.path, kept, incremental=False)
    for number, now in enumerate((after, f"{before}# back\n")):
        repo.write("shop/__init__.py", shop + now)
        assert "Incremental build complete" in build(repo.path, kept, incremental=True)
        build(repo.path, fresh.with_name(f"{number}.db"), incremental=False)
        assert stored_db_diff(kept, fresh.with_name(f"{number}.db")) == ""


def test_a_reader_that_goes_with_the_same_edit(tmp_path: Path) -> None:
    """The graph has it as a reader still, and there is no text to look into."""
    repo, kept, fresh = Repo(tmp_path / "repo"), tmp_path / "kept" / "graph.db", tmp_path / "fresh" / "graph.db"
    files = {
        "shop.py": A_AND_B,
        "app/use.py": "from shop import A\n",
        "app/old.py": "from shop import A\n\n\ndef old(): return A().run()\n",
    }
    for file, text in {**files, **{f"pad/m{n}.py": f"PAD_{n} = 1\n" for n in range(9)}}.items():
        repo.write(file, text)
    repo.commit("before")
    build(repo.path, kept, incremental=False)
    repo.write("shop.py", A_AND_B.replace("def run(self): return 1", "def walk(self): return 1"))
    (repo.path / "app/old.py").rename(repo.path / "app/new.py")
    assert "Incremental build complete" in build(repo.path, kept, incremental=True)
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(kept, fresh) == ""


def _links_of(db: Path, *readers: str) -> set[tuple[str, str, str]]:
    return {(str(e.type), e.source_id, e.target_id) for e in load(db).iter_edges() if e.source_id.startswith(readers)}


def _graph(root: Path) -> KnowledgeGraph:
    graph, symbols = parse_repo(walk_repo(root), root)
    graph = resolve_imports(graph, symbols, root)
    trace_calls(graph, symbols, root)
    return graph


def _calls(graph: KnowledgeGraph, path: str) -> Counter[tuple[str, str, str, float, str]]:
    """The links of one file, without those that are made over the whole graph once all files are read."""
    return Counter(
        (str(e.type), e.source_id, e.target_id, e.confidence, str(sorted((e.metadata or {}).items(), key=str)))
        for e in graph.iter_edges()
        if e.source_id.startswith(f"{path}:")
        and (e.metadata or {}).get("resolution_tier") not in (None, "constructor_init", "override_dispatch")
    )


PROJECTS = {"shop": INITIAL_FILES, "carts": CARTS, **{name: files for name, (files, *_) in UNSAID.items()}}


@pytest.mark.parametrize("name", PROJECTS)
def test_no_file_sees_more_of_another_one_than_it_shows(tmp_path: Path, name: str) -> None:
    """Who teaches the call tracer to look further into other files has to say so in :mod:`pipeline.py_shown`."""
    files = {path: textwrap.dedent(text) for path, text in PROJECTS[name].items() if path.endswith(".py")}
    shown = {path: py_shown.masked(parse_tree(text.encode()), text.encode()).decode() for path, text in files.items()}
    as_they_are = _graph(write_repo(tmp_path / "all", files))
    for number, path in enumerate(files):
        with_what_is_shown = _graph(write_repo(tmp_path / str(number), {**shown, path: files[path]}))
        assert _calls(with_what_is_shown, path) == _calls(as_they_are, path), path


@pytest.mark.parametrize("name", PROJECTS)
def test_who_is_not_led_to_a_statement_by_a_name_has_the_same_links_without_it(tmp_path: Path, name: str) -> None:
    """A call tracer that finds something in another file in a way of its own has to say so in :mod:`pipeline.py_shown`."""
    files = {path: textwrap.dedent(text) for path, text in PROJECTS[name].items() if path.endswith(".py")}
    root = write_repo(tmp_path / "all", files)
    as_they_are = _graph(root)
    unseen: dict[str, dict[str, bytearray]] = {path: {} for path in files}  # file -> another one without what no name leads it to
    for path, text in files.items():
        shown = py_shown.statements(parse_tree(text.encode()))
        for statement in (each for each in shown if each.place[1]):
            offers = py_shown.along(statement.names, shown)
            seen = files.keys() if py_shown.EVERYBODY in offers else _who_can_see(as_they_are, {path: offers}, root)
            start, end = statement.place
            for other in files.keys() - seen - {path}:
                left = unseen[other].setdefault(path, bytearray(text.encode()))
                left[start:end] = re.sub(rb"[^\n]", b" ", left[start:end])
    assert any(unseen.values())
    for number, path in enumerate(files):
        without = {**files, **{other: text.decode() for other, text in unseen[path].items()}}
        assert _calls(_graph(write_repo(tmp_path / str(number), without)), path) == _calls(as_they_are, path), path


@pytest.mark.parametrize(
    ("before", "after", "names"),
    [
        ("def f() -> A:\n    x = 1\n    return A(x)\n", "def f() -> A:\n    x = 2  # two\n\n    return A(x)\n", set()),
        ("def f():\n    log(1)\n    return A()\n", "def f():\n    warn(2)\n    return A()\n", set()),
        ("def f():\n    a = A()\n    b = a\n    return b\n", "def f():\n    a = B()\n    b = a\n    return b\n", {"f"}),
        ("def f(x: A | None): pass\n", "def f(x: B | None): pass\n", {"f"}),
        ("from a import b, c\n", "from a import b, c, d\n", {"d", "/a", "/d"}),
        ("def f():\n    global G\n    G = A()\n", "def f():\n    global G\n    G = B()\n", {"f", "G"}),
        ("def f(p: Page):\n    p.x = A()\n", "def f(p: Page):\n    p.x = B()\n", {"f"}),  # p is nothing to others
        ("import lib\ndef f(p):\n    lib.x = A()\n", "import lib\ndef f(p):\n    lib.x = B()\n", {"f", "lib"}),
        ("def g(): return f()\n\n\ndef f(): return A()\n", "def g(): return f()\n\n\ndef f(): return B()\n", {"f", "g"}),
        ("def f():\n    a = 1; log(a)\n    return A()\n", "def f():\n    log(1); b = 2; warn()\n    return A()\n", set()),
        ("def f():\n    return A()\n", "def f():\n    log(1); return A()\n", set()),
        ("def f(): return 1\n", "__all__ = []\ndef f(): return 1\n", {"__all__", "f"}),
        ("__all__ = ['f', 'g']\ndef f(): return 1\n", "__all__ = [\n    'f',  # one\n    'h', 'g']\ndef f(): return 1\n", {"h"}),
        ("__all__ = ['f', 'g']\nf = A()\ng = A()\n", "__all__ = ['g', 'f']\nf = B()\ng = A()\n", {"f"}),
        ("__all__ = ['f']\n__all__ += ('g',)\n", "__all__ = ['f']\n__all__ += ('g', 'h')\n", {"h"}),
        ("__all__ = ['f'] + a.__all__\n", "__all__ = ['f', 'g'] + a.__all__\n", {"__all__", "f", "g", "a"}),
        ("__all__ = ['f', 'g']\n", "__all__ = ['f', 'g']\n__all__ = ['f']\n", {"__all__", "f", "g"}),
        (
            "import a\nx = 1\n\n\ndef f(): return x\n\n\ny = 1\n",
            "import b\nx = 1\n\n\ndef f(): return x\n\n\ny = a\n",
            {"a", "b", "/a", "/b", "y"},
        ),
        ("x = A()\ny = x\nx = B()\n", "x = A()\nx = B()\ny = x\n", {"x", "y"}),
        ('SHIP = ROOT / "bin/ship"\nN = 1 + 2\n', 'SHIP = ROOT / "bin/other"\nN = 1 + 3\n', {"SHIP"}),
        ("def f(): return 1\n", "def f(: return 1\n", {py_shown.EVERYBODY}),
    ],
)
def test_the_names_that_an_edit_changes(before: str, after: str, names: set[str]) -> None:
    assert py_shown.changed(py_shown.digest(parse_tree(before.encode())), parse_tree(after.encode())) == names


#: Projects of so many files, each with its text and the names that it imports, in which each hands on what it takes.
HANDED_ON: dict[str, Callable[[int], dict[str, tuple[str, set[str]]]]] = {
    "a row of imports": lambda n: {f"m{i}.py": (f"from m{i + 1} import go\n", {"go"}) for i in range(n)},
    "packages with a star import": lambda n: {
        path: said
        for i in range(n // 2)
        for path, said in ((f"p{i}/__init__.py", (f"from p{i}.x import *\n", {"*"})), (f"p{i}/x.py", ("from hub import go\n", {"go"})))
    },
    "packages with a star import and a name of their own": lambda n: {
        path: said
        for i in range(n // 2)
        for path, said in (
            (f"p{i}/__init__.py", (f"from p{i}.x import *\n", {"*"})),
            (f"p{i}/x.py", (f"from hub import go\ndef own{i}(): return go()\n", {"go"})),
        )
    },
    "tests that patch by the path": lambda n: {f"m{i}.py": (f"from m{i + 1} import go\n", {"go"}) for i in range(n // 2)}
    | {f"tests/test_{i}.py": (f"from m{i} import go\n@patch('m{i}.go')\ndef test_{i}(): go()\n", {"go"}) for i in range(n // 2)},
}


def _gone_through(text: dict[str, tuple[str, set[str]]]) -> int:
    """How often the readers of a file are looked up or gone through until all who see an edit of ``go`` in the hub are found. Who read whom is noted
    over all the files between them, so every file is a reader of all others here."""
    count = [0]

    class Reading(UserDict[str, set[str]]):
        def __getitem__(self, path: str) -> set[str]:
            count[0] += 1
            return super().__getitem__(path)

    class GoneThrough(set[str]):
        def __and__(self, some: Set[object]) -> set[str]:
            count[0] += 1
            return super().__and__(some)

    text = text | {"hub.py": ("def go(): return 1\n", set())}
    readers = py_shown.Readers(
        Reading({path: GoneThrough(text) for path in text}),
        {},
        lambda path: frozenset(text[path][1]),
        lambda path: text[path][0].encode(),
        lambda path: py_shown.statements(parse_tree(text[path][0].encode())),
    )
    assert readers.of("hub.py", {"go"}) == text.keys() - {"hub.py", "quiet.py"}
    return count[0]


@pytest.mark.parametrize("project", HANDED_ON.values(), ids=HANDED_ON)
def test_each_reader_is_asked_about_a_name_once_however_many_files_hand_it_on(
    project: Callable[[int], dict[str, tuple[str, set[str]]]],
) -> None:
    quiet = {"quiet.py": ("import hub\n", set[str]())}  # it never says the name, and so keeps the way open to its end
    assert _gone_through(project(80) | quiet) < 3 * _gone_through(project(40) | quiet)


def test_who_is_found_by_the_edited_file_is_not_looked_for_behind_the_star_imports() -> None:
    says = {f"m{i}.py": ("from hub import go\ngo()\n", {"go"}) for i in range(20)}
    stars = {f"p{i}/__init__.py": (f"from m{i} import *\n__all__ = ['go']\n", {"*"}) for i in range(20)}
    assert _gone_through(says | stars) < 50  # each of the 40 once, and the edited file
