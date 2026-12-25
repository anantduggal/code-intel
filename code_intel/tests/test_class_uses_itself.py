"""Where a class is built by its own members: told by `callers`, `impact`, their JSON and the server's tools, apart from who
else uses it."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.impact import _seed_members
from code_intel.tests.graph_fixture import build_graph
from pipeline.checker import native_program

for grammar in ("tree_sitter_typescript", "tree_sitter_go", "tree_sitter_rust"):
    pytest.importorskip(grammar)

FILES = {
    "node.py": """\
class Base:
    def __init__(self, x):
        self.x = x


class Node(Base):
    def __init__(self, x):
        super().__init__(x)

    def again(self):
        self.__init__(1)

    def child(self):
        return Node(self.x), Node(2)

    @classmethod
    def top(cls):
        return cls(0)

    def named(self):
        return self.child()

    def same(self):
        return type(self)(1), self.__class__(2)


def outside():
    return Node(1)


class Only:
    def child(self):
        return Only()


class Plain:
    def run(self):
        return self.stop()

    def stop(self):
        return 1


def runs():
    return Plain()
""",
    "shadow.py": """\
def type(x):
    return x


class Shadow:
    def same(self):
        return type(self)(1)

    def child(self):
        return Shadow()
""",
    "foreign.py": """\
class Loan:
    @staticmethod
    def of(self):
        return type(self)()

    def other(self, thing):
        self = thing.next()
        return type(self)()

    def inner(self):
        def helper(self):
            return self.__class__()

        return helper(3)

    def mine(this):
        return type(this)()

    def many(self, xs):
        def one(x):
            return Loan()

        return map(one, xs)
""",
    "tree.ts": """\
export class Tree {
  constructor(public x: number) {}
  child() { return new Tree(this.x) }
  same() { return new (this.constructor as any)(1) }
  static top() { return new this(0) }
  named() { return this.child() }
  static readonly ENDS = [new Tree(0), new Tree(9)]
  first() { return one }
}
const one = new Tree(1)
export function outside() { return new Tree(1) }
""",
    "go.mod": "module example.com/a\n\ngo 1.21\n",
    "leaf.go": """\
package a

type Leaf struct{ x int }

func (l Leaf) Child() Leaf {
	return Leaf{x: l.x}
}

func (l *Leaf) Many() []*Leaf {
	return []*Leaf{
		{x: 1},
	}
}

func (l Leaf) Named() Leaf { return l.Child() }

func (l Leaf) Two() (Leaf, Leaf) { return Leaf{x: 1}, Leaf{x: 2} }

func (l Leaf) Place() **Leaf { return new(*Leaf) }

func Outside() Leaf { return Leaf{x: 1} }
""",
    "more.go": """\
package a

func (l Leaf) Fresh() *Leaf {
	return new(Leaf)
}
""",
    "Cargo.toml": '[package]\nname = "a"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": """\
pub struct Twig {
    pub x: i32,
}

impl Twig {
    pub fn new(x: i32) -> Self {
        todo!()
    }

    pub fn size() -> i32 {
        1
    }

    pub fn child(&self) -> Self {
        Self::new(Self::size())
    }

    pub fn named(&self) -> Self {
        self.child()
    }

    pub fn maybe() -> Option<Self> {
        todo!()
    }

    pub fn other() -> far::Twig {
        todo!()
    }

    pub fn both(&self) {
        Self::other();
        Self::maybe();
        Self::global();
        Self::first(&[]);
        Self::reader();
        Self::tag();
        Self::locked();
        (Self::new(1), Self::new(2));
    }

    pub fn locked() -> std::sync::MutexGuard<'static, Self> {
        todo!()
    }

    pub fn global() -> &'static Self {
        todo!()
    }

    pub fn first(all: &[Self]) -> Option<&Self> {
        all.first()
    }

    pub fn reader() -> fn(&Self) -> i32 {
        todo!()
    }

    pub fn tag() -> std::marker::PhantomData<Self> {
        todo!()
    }
}

pub mod far {
    pub struct Twig;
}

pub fn outside() -> Twig {
    Twig::new(1)
}
""",
}
#: Each class: who else calls or names it, and the places in the class itself, as every answer says them.
TOLD = {
    "node.py:Node:Class": (["outside"], "3 lines, 14 (2 times), 18, 24 (2 times)"),
    "node.py:Only:Class": ([], "1 line, 33"),
    "node.py:Plain:Class": (["runs"], None),
    "shadow.py:Shadow:Class": ([], "1 line, 10"),
    "foreign.py:Loan:Class": ([], "2 lines, 17, 21"),
    "tree.ts:Tree:Class": (["outside", "tree.ts"], "4 lines, 3, 4, 5, 7 (2 times)"),
    "leaf.go:Leaf:Class": (["Outside"], "4 lines, 6, 11, 17 (2 times), more.go:4"),
    "src/lib.rs:Twig:Class": (["outside"], "3 lines, 15, 32, 38"),
    "src/lib.rs:lib.rs:File": ([], None),  # no class: that its functions call each other is no use of their own
}


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    root = tmp_path_factory.mktemp("own")
    build_graph(root, FILES)
    return str(root / "out" / "graph.db")


def _said(db: str, *args: str) -> str:
    result = CliRunner(env={"COLUMNS": "200"}).invoke(cli, [*args, "--db", db])
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize("node", TOLD)
def test_the_places_in_the_class_itself_are_told_apart(db, node):
    others, own = TOLD[node]
    line = f"In the class itself: {own}"
    callers, impact = (json.loads(_said(db, command, node, "--json")) for command in ("callers", "impact"))
    member = ":" + node.split(":")[1] + "."
    members = {r["name"] for r in callers["references"] if member in r["id"]}  # they name it, and build none
    assert sorted({r["name"] for r in callers["callers"] + callers["references"]} - members) == others
    assert sorted(r["name"] for tier in impact["tiers"].values() for r in tier) == others
    assert bool(callers["own_uses"]) == (own is not None)
    places = {(r["file_path"], place[0]) for r in callers["own_uses"] for place in r["called_at"]}
    assert places <= set(map(tuple, impact["inside_itself"])) and ("Inside itself:" in _said(db, "impact", node)) == bool(
        impact["inside_itself"]
    )
    unexplained = {tuple(at) for answer in (impact["lines_without_a_link"],) for lines in answer.values() for at in lines}
    unexplained |= {(one["file_path"], one["line"]) for one in callers["lines_without_a_link"]}
    assert unexplained.isdisjoint(places)
    texts = {"callers": _said(db, "callers", node)}
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        texts |= {how: format_callers(node, graph) for how, graph in {"stored": store, "served": ServingGraph(store)}.items()}
    for name, text in texts.items():
        assert (line in text) if own else ("the class itself" not in text), f"{name}: {text}"
        if own and not others:  # nobody else: not that nobody builds it
            assert "outside of the class" in text or "]: 0\n" in text, f"{name}: {text}"


def test_the_members_are_named_with_their_places(db):
    own = json.loads(_said(db, "callers", "node.py:Node:Class", "--json"))["own_uses"]
    assert [(r["id"], [place[0] for place in r["called_at"]]) for r in own] == [
        ("node.py:Node.child:Method", [14, 14]),
        ("node.py:Node.top:Method", [18]),
        ("node.py:Node.same:Method", [24, 24]),
    ]


def test_what_stands_in_a_method_belongs_to_the_class_and_who_runs_it_is_affected(tmp_path):
    """A function of a method is in the class: who runs it from outside is reached through it. A class of a method is one of its own."""
    files = {
        "tree.py": """\
class Tree:
    def many(self):
        def one():
            return Tree()

        return one

    def with_a_class(self):
        class Leaf:
            def back(self):
                return Tree()

        return Leaf


class Wood:
    def first(self):
        def plant():
            return Tree()

        return plant
""",
        "far.py": "from tree import Tree\n\n\ndef far(tree: Tree):\n    tree.many()()\n",
    }
    build_graph(tmp_path, files)
    db = str(tmp_path / "out" / "graph.db")
    callers, impact = (json.loads(_said(db, command, "tree.py:Tree:Class", "--json")) for command in ("callers", "impact"))
    assert [(r["id"], [place[0] for place in r["called_at"]]) for r in callers["own_uses"]] == [("tree.py:Tree.many.one:Function", [4])]
    outside = {"tree.py:Tree.with_a_class.Leaf.back:Method", "tree.py:Wood.first.plant:Function"}
    assert outside < {r["id"] for r in callers["callers"]}
    reached = {r["id"] for tier in impact["tiers"].values() for r in tier}
    assert outside | {"far.py:far:Function"} < reached
    assert "tree.py:Tree.many.one:Function" not in reached


def test_impact_goes_through_a_function_of_a_method(tmp_path):
    """The link from outside leads to the inner function alone."""
    build_graph(
        tmp_path,
        {
            "tree.py": "class Tree:\n    def many(self):\n        def one():\n            return Tree()\n\n        return one\n",
            "far.py": "def far():\n    return 1\n",
        },
    )
    with GraphStore(tmp_path / "out" / "graph.db") as store:
        store.init_db(read_only=True)
        assert "tree.py:Tree.many.one:Function" in _seed_members(store, "tree.py:Tree:Class")


@pytest.mark.skipif(native_program("python") is None, reason="pyrefly is not installed")
def test_a_type_checker_does_not_take_the_word_type_for_the_class(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    build_graph(tmp_path, {"node.py": "class Node:\n    def same(self):\n        return type(self)()\n"})
    [member] = json.loads(_said(str(tmp_path / "out" / "graph.db"), "callers", "node.py:Node:Class", "--json"))["own_uses"]
    assert [place[0] for place in member["called_at"]] == [3]


def test_the_server_counts_the_callers_that_the_command_counts(db):
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        assert format_callers("node.py:Node:Class", store).startswith("## Callers of Node [node.py:6], its methods included: 1\n")


def test_a_member_that_only_names_its_class_is_told_as_before(db):
    """It builds none, so it stands among those that refer to the class, with the lines that are not told already."""
    named = {
        node: {r["name"]: [place[0] for place in r["called_at"]] for r in json.loads(_said(db, "callers", node, "--json"))["references"]}
        for node in ("leaf.go:Leaf:Class", "tree.ts:Tree:Class")
    }
    assert named == {
        "leaf.go:Leaf:Class": {"Child": [5], "Many": [9, 10], "Named": [15], "Place": [19, 19], "Outside": [21, 21], "Fresh": [3]},
        "tree.ts:Tree:Class": {"first": [8]},
    }
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        assert "\n6 refer to it in other ways" in format_callers("leaf.go:Leaf:Class", store)


def test_a_rust_function_gives_a_new_one_where_its_type_says_so(tmp_path):
    """By value, or in what the prelude has for it. Of another holder (a guard, an ``Arc``, a boxed future) the type does not say whether
    what it holds is new; what the function writes does not decide it, and must not end the build (``::log()``)."""
    gives = {
        "Conn": True,
        "(Self, u32)": True,
        "[Self; 2]": True,
        "std::io::Result<Self>": True,
        "Option<Box<Conn>>": True,
        "Vec<Self>": True,
        "BoxFuture<'static, Self>": False,
        "impl Future<Output = Self>": False,
        "Arc<Self>": False,
        "MutexGuard<Self>": False,
        "MutexGuard<'static, Self>": False,
        "Option<Ref<Conn>>": False,
        "Option<&'static Self>": False,
        "&'static Self": False,
        "Box<dyn Fn() -> Self>": False,
    }
    body = "{ ::log(); debug_assert!(Self::ok()); match *g { Conn::Idle => {} _ => {} } todo!() }"
    made = "".join(f"    pub fn f{n}() -> {of} {body}\n" for n, of in enumerate(gives))
    asked = "".join(f"        Self::f{n}();\n" for n in range(len(gives)))
    build_graph(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "a"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": f"pub struct Conn {{ n: u32 }}\nimpl Conn {{\n    pub fn all(&self) {{\n{asked}    }}\n{made}}}\n",
        },
    )
    own = json.loads(_said(str(tmp_path / "out" / "graph.db"), "callers", "src/lib.rs:Conn:Class", "--json"))["own_uses"]
    told = {place[0] - 4 for row in own for place in row["called_at"]}
    assert [of for n, of in enumerate(gives) if n in told] == [of for of, is_new in gives.items() if is_new]


def test_a_class_with_many_builders_hides_no_user_from_outside(tmp_path):
    many = "".join(f"    def with_option_{i}(self, value):\n        return Tree(self, option_{i}=value)\n\n" for i in range(400))
    outside = "".join(f"\n\ndef user_{i}():\n    return Tree()\n" for i in range(20))
    build_graph(tmp_path, {"tree.py": f"class Tree:\n{many}", "other.py": f"from tree import Tree\n{outside}"})
    with GraphStore(tmp_path / "out" / "graph.db") as store:
        store.init_db(read_only=True)
        callers = format_callers("tree.py:Tree:Class", store)
    assert all(f"user_{i} [" in callers for i in range(20))
    assert callers.index("user_19 [") < callers.index("In the class itself: 400 lines, 3, 6,")
    assert len(callers) < 40_000
    [line] = [line for line in callers.splitlines() if line.startswith("In the class itself")]
    assert line.endswith(", 147, 150 and 350 more")


OWN = "class Other: ...\n\n\nclass Shop:\n    count = 0\n\n    def go(self, o=None):\n        {}\n\n    def turn(self):\n        {}\n"
SETS = "def turn(self, to): self.__class__ = to"


@pytest.mark.parametrize("elsewhere", ["", f"class Box:\n    {SETS}\n"], ids=["alone", "beside a class that sets its own"])
@pytest.mark.parametrize(
    ("says", "turns", "links"),
    [
        # it takes another class, and makes no object of its own
        ("self.__class__ = Other", "pass", {("WRITES", "Shop.__class__"), ("REFERENCES", "Other")}),
        ("self.__class__, x = Other, 1", "pass", {("WRITES", "Shop.__class__"), ("REFERENCES", "Other")}),
        ("for self.__class__ in [Other]: pass", "pass", {("WRITES", "Shop.__class__"), ("REFERENCES", "Other")}),
        # it is only named, and it is read where another method sets it
        ("return self.__class__.__name__", "pass", set()),
        ("return o.__class__ is self.__class__", "pass", set()),
        ("return self.__class__", "self.__class__ = Other", {("READS", "Shop.__class__")}),
        # it is called
        ("return self.__class__()", "pass", {("CALLS", "Shop")}),
        ("return type(self)()", "pass", {("CALLS", "Shop")}),
    ],
)
def test_a_class_is_built_where_it_is_called_and_not_where_it_is_named(tmp_path, elsewhere, says, turns, links):
    """What a file says does not hang on whether some other class of the project sets its ``__class__``."""
    graph = build_graph(tmp_path, {"shop.py": OWN.format(says, turns), "elsewhere.py": elsewhere})
    found = {(str(e.type), e.target_id.split(":")[1]) for e in graph.iter_edges() if e.source_id == "shop.py:Shop.go:Method"}
    assert {one for one in found if one[0] != "MEMBER_OF"} == links
