"""A variable of a module that is another name for something (``Old = Order``, ``insert = add``): it is a symbol of its own, in whatever
letters it is written, and who uses it uses what is behind it, too."""

from __future__ import annotations

import typing
from collections.abc import Callable

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph, build_python_graph
from pipeline.call_tracer import trace_calls
from pipeline.checker import Answers, Declaration
from pipeline.py_declared_types import MAKES_A_TYPE
from pipeline.symbol_table import SymbolTable

SHOP = {
    "shop/__init__.py": "from .kinds import Either\n",
    "shop/models.py": "class Far:\n    def go(self): ...\n\n\ndef far(): ...\n",
    "shop/kinds.py": """from shop import models
from shop.models import Far


class Order:
    def ship(self): ...

    @classmethod
    def made(cls): ...


class Store:
    def save(self): ...


def add(): ...


store = Store()
Old = Order
FAR = Far
insert = add
AGAIN = insert
run = models.far
made = Order.made
SAVE = store.save
impl = models
Either = Order | None
go = models.Far.go
which = models.Far.go if models else add


def inside(): insert()
""",
}
IMPORTS = "from shop import Either, kinds\nfrom shop.kinds import AGAIN, FAR, SAVE, Old, go, impl, insert, made, run, which\n"
#: What a def of another file does -> the name it uses, and what is behind that.
CALLS = {
    "Old()": ["Old", "Order"],
    "Old().ship()": ["Old", "Order", "Order.ship"],
    "FAR().go()": ["FAR", "Far", "Far.go"],
    "insert()": ["insert", "add"],
    "AGAIN()": ["AGAIN", "add"],
    "run()": ["run", "far"],
    "made()": ["made", "Order.made"],
    "SAVE()": ["SAVE", "Store.save"],
    "go()": ["go", "Far.go"],
    "which()": ["which", "Far.go", "add"],
    "kinds.Old().ship()": ["Old", "Order", "Order.ship"],
    "kinds.insert()": ["insert", "add"],
}
HANDED_ON = ["register(insert)", "register(route=insert)", "isinstance(x, insert)", "return insert", "x.kind = insert"]


def _links(graph: KnowledgeGraph, source: str, kind: EdgeType = EdgeType.CALLS) -> dict[str, float]:
    """The names of what a def or class has links to -> how sure each link is."""
    return {e.target_id.split(":")[1]: e.confidence for e in graph.get_edges(edge_type=kind) if e.source_id.startswith(f"{source}:")}


def _defs(bodies: list[str]) -> str:
    return "".join(f"\n\ndef use{n}(x, register): {body}\n" for n, body in enumerate(bodies))


def test_a_call_leads_to_the_name_and_to_what_is_behind_it(tmp_path):
    graph = build_graph(tmp_path, {**SHOP, "app.py": IMPORTS + _defs(list(CALLS))})
    found = {code: _links(graph, f"app.py:use{n}") for n, code in enumerate(CALLS)}
    assert {code: sorted(links) for code, links in found.items()} == {code: sorted(names) for code, names in CALLS.items()}
    assert {found[code][names[0]] for code, names in CALLS.items()} == {1.0}
    assert _links(graph, "shop/kinds.py:inside") == {"insert": 1.0, "add": 1.0}


def test_who_hands_the_name_on_or_reads_from_it_uses_it(tmp_path):
    reads = ["Old.made()", "kinds.Old.made()", "print(Old.limit)"]
    graph = build_graph(tmp_path, {**SHOP, "app.py": IMPORTS + _defs(HANDED_ON + reads)})
    used = [_links(graph, f"app.py:use{n}", EdgeType.REFERENCES).keys() for n in range(len(HANDED_ON + reads))]
    assert used == [{"insert", "add"}] * len(HANDED_ON) + [{"Old", "Order"}] * len(reads)
    assert _links(graph, f"app.py:use{len(HANDED_ON)}") == {"Order.made": 1.0}


def test_a_class_or_a_type_that_is_written_with_the_name_has_what_is_behind_it(tmp_path):
    app = (
        "\n\nclass Sub(Old): ...\n\n\nclass Below(kinds.Old): ...\n\n\ndef sub(): Sub().ship()\n\n\n"
        "def typed(x: Either): x.ship()\n\n\ndef module(x: impl.Far):\n    impl.far()\n    x.go()\n"
    )
    graph = build_graph(tmp_path, {**SHOP, "app.py": IMPORTS + app})
    for below in ("Sub", "Below"):
        assert _links(graph, f"app.py:{below}", EdgeType.EXTENDS).keys() == {"Old", "Order"}
    assert "Order.ship" in _links(graph, "app.py:sub")
    assert _links(graph, "app.py:typed") == {"Order.ship": 0.8}
    assert _links(graph, "app.py:module") == {"far": 1.0, "Far.go": 0.8}


IMPORT = "from more import far as name\n"
ADD, FAR = {"name": 1.0, "add": MAY_RUN}, {"name": 1.0, "far": MAY_RUN}
#: How a module binds ``name`` -> what a call of it reaches: more than one thing is possible, and so none of them is certain.
MAY_BE = {
    "name = add\nname = far\n": ADD | FAR,
    "name = add if os.name == 'nt' else far\n": ADD | FAR,
    "if os.name == 'nt':\n    name = add\nelse:\n    name = far\n": ADD | FAR,
    "name = add\n\n\ndef swap():\n    global name\n    name = far\n": ADD | FAR,
    "name = add\nname = print(name)\n": ADD,
    "try:\n    " + IMPORT + "except ImportError:\n    name = add\n": ADD | FAR,
    IMPORT + "name = add\n": ADD | FAR,
    IMPORT + "for name in [add]: ...\n": FAR,
    IMPORT + "\n\ndef swap():\n    global name\n    name = add\n": ADD | FAR,
}
#: The import is what the name holds, as if nothing else stood there.
IS_THE_IMPORT = {
    IMPORT: {"far": 1.0},
    "name = add\n" + IMPORT: {"far": 1.0},
    "try:\n    " + IMPORT + "except ImportError:\n    name = None\n": {"far": 1.0},
    IMPORT + "name = print(name)\n": {"far": 1.0},
}


def test_a_name_that_may_hold_another_leads_there_as_a_possible_link(tmp_path):
    ways = list(MAY_BE | IS_THE_IMPORT)
    use = "\n\ndef use(): name()\n"
    files = {f"way{n}.py": f"import os\nfrom more import far\n\n\ndef add(): ...\n\n\n{lines}{use}" for n, lines in enumerate(ways)}
    files |= {f"app{n}.py": f"from way{n} import name\n{use}" for n in range(len(ways))}
    graph = build_graph(tmp_path, {**files, "more.py": "def far(): ...\n"})
    assert {lines: _links(graph, f"way{n}.py:use") for n, lines in enumerate(ways)} == MAY_BE | IS_THE_IMPORT
    assert {lines: _links(graph, f"app{n}.py:use") for n, lines in enumerate(MAY_BE)} == MAY_BE


def test_an_import_or_a_name_is_followed_as_a_base_a_type_and_before_a_dot(tmp_path):
    kinds = "class Order:\n    def ship(self): ...\n\n    @classmethod\n    def made(cls): ...\n\n\n"
    kinds += "try:\n    from more import Order as Old\nexcept ImportError:\n    Old = Order\n"
    app = "from kinds import Old\n\n\nclass Late(Old): ...\n\n\ndef typed(x: Old): x.ship()\n\n\ndef made(): Old.made()\n"
    graph = build_graph(tmp_path, {"kinds.py": kinds, "more.py": "class Order: ...\n", "app.py": app})
    bases = {e.target_id: e.confidence for e in graph.get_edges(edge_type=EdgeType.EXTENDS)}
    assert bases == {"kinds.py:Old:Constant": 1.0, "kinds.py:Order:Class": MAY_RUN, "more.py:Order:Class": MAY_RUN}
    assert _links(graph, "app.py:typed") == {"Order.ship": MAY_RUN}
    assert _links(graph, "app.py:made") == {"Order.made": MAY_RUN}


def test_a_name_that_one_of_two_imports_brings_is_used_as_a_possible_link(tmp_path):
    """Of the two that load.py asks for the later one is not in the repository, as where pytest imports a loader of its own Python version."""
    either = (
        "import sys\n\nif sys.version_info < (3, 11):\n    from {} import Old\nelse:\n    from {} import Old\n\n\ndef use(): Old.made()\n"
    )
    kinds = "class Order:\n    @classmethod\n    def made(cls): ...\n\n\nOld = Order\n"
    files = {"kinds.py": kinds, "more.py": kinds}
    files |= {"app.py": either.format("kinds", "more"), "load.py": either.format("kinds", "importlib.machinery")}
    graph = build_graph(tmp_path, files)
    names = [e for e in graph.get_edges(edge_type=EdgeType.REFERENCES) if e.target_id.endswith(f":{NodeKind.CONSTANT}")]
    used = {(e.source_id.split(":")[0], e.target_id): e.confidence for e in names}
    first, second = "kinds.py:Old:Constant", "more.py:Old:Constant"
    assert used == {("app.py", first): MAY_RUN, ("app.py", second): MAY_RUN, ("load.py", first): MAY_RUN}


def test_another_thing_of_that_name_is_not_it(tmp_path):
    app = "from shop.kinds import insert\n\n\ndef parameter(insert): insert()\n\n\ndef variable():\n    insert = len\n    insert()\n"
    defined = "from shop.kinds import insert\n\n\ndef use(): insert()\n\n\ndef insert(): ...\n"
    graph = build_graph(tmp_path, {**SHOP, "app.py": app, "defined.py": defined})
    calls = {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.CALLS) if not e.source_id.startswith("shop/")}
    assert calls == {("defined.py:use:Function", "defined.py:insert:Function")}


#: How ``insert`` is set, what the type checker says that a call of it runs -> its links.
CHECKED = [
    ("insert = add\n", ["add"], {"insert": 1.0, "add": 1.0}),
    ("insert = print\n", ["add"], {"insert": 1.0, "add": 1.0}),  # what our rules cannot follow it knows
    ("insert = add if __debug__ else other\n", ["add", "other"], {"insert": 1.0, "add": MAY_RUN, "other": MAY_RUN}),
    ("insert = add\nif __debug__:\n    from more import insert\n", ["other"], {"insert": 1.0, "add": MAY_RUN, "other": MAY_RUN}),
]


def test_with_a_type_checker_the_name_keeps_its_link(tmp_path):
    lines = {"add": 1, "other": 4}
    files, answers = {"more.py": "insert = 4\n"}, {}
    for n, (how, said, _) in enumerate(CHECKED):
        files[f"app{n}.py"] = f"def add(): ...\n\n\ndef other(): ...\n\n\n{how}\n\ndef use(): insert()\n"
        answers[f"app{n}.py", 9 + how.count("\n"), 11] = [Declaration(f"app{n}.py", lines[name], 4) for name in said]
    graph = build_python_graph(tmp_path, files, dead_code=False)
    graph.remove_edges(list(graph.get_edges(edge_type=EdgeType.CALLS)))
    trace_calls(graph, SymbolTable(), tmp_path, answers=Answers(answers))
    assert [_links(graph, f"app{n}.py:use") for n in range(len(CHECKED))] == [links for *_, links in CHECKED]


def test_what_uses_of_the_name_say_of_dead_code(tmp_path):
    """The tests hand ``LIMIT`` and ``OLD`` on, the program only counts with them: it is no program that only tests use."""
    files = {
        "kinds.py": "class Order: ...\n\n\nLIMIT = 4\nOLD = Order\nGONE = Order\n",
        "app.py": "from kinds import LIMIT, OLD\n\n\ndef main(x):\n    return x > LIMIT or x is OLD\n\n\nif __name__ == '__main__':\n    main(3)\n",
        "tests/test_app.py": "from kinds import LIMIT, OLD\n\n\ndef test_it():\n    print(LIMIT, OLD)\n",
    }
    graph = build_graph(tmp_path, files)
    status = {n.name: (n.metadata or {}).get("dead_status") for n in graph.iter_nodes() if n.kind == NodeKind.CONSTANT}
    assert status == {"LIMIT": "alive", "OLD": "alive", "GONE": "dead"}


def test_which_variables_are_symbols(tmp_path):
    """Those that are written with names, or say that they are a type, in a branch, too; not one that the file defines as well."""
    code = (
        "import os\nimport typing as t\nfrom typing import NewType, TypeAlias\nfrom typing import TypeVar as Var\nfrom fast import load\n\n\nclass Order: ...\n\n\ndef slow(): ...\n\n\n"
        "same = Order\nrows = list[Order]\neither = Order | None\nflags = os.O_RDWR | os.O_CREAT\nquoted: TypeAlias = 'Order'\ntype New = Order\n"
        "one = two = slow\nhandler: object = slow\n"
        "Id = NewType('Id', int)\nT = Var('T')\nPoint = t.NamedTuple('Point', [('x', int)])\nboth = (Order, os.PathLike)\n"
        "load = slow\nlong = (  # in parentheses\n    Order\n    | None\n)\nif os.name == 'nt':\n    inside = slow\n    INSIDE = 4\n"
        "number = 4\ntext = 'x'\nmade = slow()\nsum = 1 + 2\nnothing = None\npart, rest = slow, slow\npair = (Order, 1)\n"
    )
    graph = build_graph(tmp_path, {"kinds.py": code})
    constants = {n.name: n for n in graph.iter_nodes() if n.kind == NodeKind.CONSTANT}
    assert sorted(constants) == sorted(
        "same rows either flags quoted New one two handler Id T Point both load long inside".split(),
    )
    assert all("dead_status" not in (n.metadata or {}) for n in constants.values())  # a server may load ``application`` by its name


def test_what_makes_a_type_is_what_typing_has():
    """Each one takes the name of the type first."""
    behind = {"NamedTuple": [[]], "NewType": [int], "TypeAliasType": [int], "TypedDict": [{}]}
    made = {name: getattr(typing, name)("Made", *behind.get(name, [])) for name in MAKES_A_TYPE if hasattr(typing, name)}
    assert {each.__name__ for each in made.values()} == {"Made"}
    assert MAKES_A_TYPE - made.keys() <= {"TypeAliasType"}  # Python 3.12 has it


def _write(path: str, text: str) -> Callable[[Repo], None]:
    return lambda repo: repo.write(path, text)


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the file that uses the name."""
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}  # one changed file of a few would be built in full
    kinds = "from more import other\n\n\ndef add(): ...\n\n\ninsert = add\n"
    either = "try:\n    from more import first as insert\nexcept ImportError:\n    insert = add"
    steps = [
        ("another function", _write("kinds.py", kinds.replace("= add", "= other")), {"insert", "other"}),
        ("which is another name now", _write("more.py", "def first(): ...\n\n\nother = first\n"), {"insert", "first"}),
        ("no name any more", _write("kinds.py", kinds.replace("= add", "= 4")), set()),
        ("a def in its place", _write("kinds.py", "def insert(): ...\n"), {"insert"}),
        ("an import or a name", _write("kinds.py", kinds.replace("insert = add", either)), {"insert", "add", "first"}),
    ]
    files = {"kinds.py": kinds, "more.py": "def other(): ...\n", "app.py": "from kinds import insert\n\n\ndef use(): insert()\n", **beside}
    done = run_replay(tmp_path, [(name, edit) for name, edit, _ in steps], initial_files=files)
    assert [_links(step.full, "app.py:use").keys() for step in done] == [links for *_, links in steps]
    assert [(step.name, step.db_diff[:300]) for step in done if step.db_diff] == []


def test_a_base_that_is_outside_whichever_it_is_leaves_the_class_s_own_certain(tmp_path):
    """As pytest writes ``logging.StreamHandler[StringIO]`` for type checkers alone."""
    app = (
        "import logging\nfrom io import StringIO\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    Handler = logging.StreamHandler[StringIO]\n"
        "else:\n    Handler = logging.StreamHandler\n\n\nclass Out:\n    def write(self): ...\n\n\n"
        "class Live(Handler):\n    def __init__(self, out: Out): self.out = out\n    def emit(self): self.out.write()\n"
    )
    graph = build_python_graph(tmp_path, {"app.py": app}, dead_code=False)
    assert _links(graph, "app.py:Live.emit") == {"Out.write": 0.8}


def test_the_name_before_the_dot_is_the_one_that_the_function_imports(tmp_path):
    kinds = "class Order:\n    @classmethod\n    def made(cls): ...\n\n\nOld = Order\n"
    app = "from first import Old\n\n\ndef one(): Old.made()\n\n\ndef two():\n    from second import Old\n    Old.made()\n\n\ndef three(): Old.made()\n"
    graph = build_python_graph(tmp_path, {"first.py": kinds, "second.py": kinds, "app.py": app}, dead_code=False)
    used = {
        e.source_id.split(":")[1]: e.target_id
        for e in graph.get_edges(edge_type=EdgeType.REFERENCES)
        if e.target_id.endswith(":Old:Constant")
    }
    assert used == {"one": "first.py:Old:Constant", "two": "second.py:Old:Constant", "three": "first.py:Old:Constant"}
