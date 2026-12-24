"""Who uses this class, this constant, this function? Each place that names it, wherever the name stands; a call, a base class, a type and an
import have links of their own."""

from __future__ import annotations

from collections.abc import Callable

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph, dead_status

KINDS = "class Order:\n    @classmethod\n    def made(cls): ...\n\n\nLIMIT = 4\n\n\ndef add(): ...\n"
NAMES = ["Order", "LIMIT", "add"]
IMPORTS = "from shop import kinds\nfrom shop.kinds import LIMIT, Order, add\n"
#: What a def does with the name; ``{n}`` is each of the three.
PLACES = [
    "x == {n}",
    "x is not {n}",
    "x in {n}",
    "x + {n}",
    "-{n}",
    "not {n}",
    "x and {n}",
    "x if {n} else y",
    "x({n})",
    "x(y={n})",
    "x(*{n})",
    "x(**{n})",
    "x(y, {n} | y)",
    "[x, {n}]",
    "{{x: {n}}}",
    "{{{n}: x}}",
    "[*{n}]",
    "x[{n}]",
    "x[1:{n}]",
    "{n}[x]",
    "f'{{{n}}} pieces'",
    "{n}.real",
    "{n}.real()",
    "{n}.real.imag",
    "[y for y in {n}]",
    "[y for y in x if y > {n}]",
    "lambda: {n}",
    "return {n}",
    "raise {n}",
    "yield {n}",
    "assert {n}",
    "del x[{n}]",
    "x = {n}",
    "x += {n}",
    "x.y = {n}",
    "x = y = {n}",
    "(x := {n})",
    "\n    if {n}: ...",
    "\n    while {n}: ...",
    "\n    for y in {n}: ...",
    "\n    with {n}: ...",
    "\n    with {n} as x: ...",
    "kinds.{n}",
    "x < kinds.{n}",
    "kinds.{n}.real",
    "kinds.{n} = x",
    "kinds.{n} += 1",
    "\n    global {n}\n    {n} += 1",
    "\n    try: ...\n    except {n}: ...",
    "\n    try: ...\n    except (x, {n}) as e: ...",
    "\n    match x:\n        case kinds.{n}: ...",
    "\n    match x:\n        case [kinds.{n}, _]: ...",
    "\n    match x:\n        case {{kinds.{n}: 1}}: ...",
    "\n    match x:\n        case int(real=kinds.{n}) | kinds.other: ...",
    "\n    match x:\n        case {n}(): ...",
    "\n    match x:\n        case kinds.{n}(real=1): ...",
    "\n    match {n}:\n        case 1: ...",
]
#: Another thing has the name there, or nothing is read.
OTHERS = [
    "def use{i}({n}): return {n}",
    "def use{i}(x):\n    {n} = x\n    return {n}",
    "def use{i}(x): return [{n} for {n} in x]",
    "def use{i}(x): return x({n}=1)",
    "def use{i}(x): return x.{n}",
    "def use{i}(x): return '{n}'",
    "def use{i}(x):\n    match x:\n        case {n}: return {n}",
]


#: A type that a def writes inside its body.
TYPES = ["y: Order = x", "y: 'Order' = x", "cast('Order | None', x)", "cast(Order, x)", "\n    def g(y) -> Order: ..."]


def _uses(graph: KnowledgeGraph, file: str, kind: EdgeType = EdgeType.REFERENCES) -> dict[str, set[str]]:
    """Who in *file* uses a name of the repository -> the names. A package from outside of that name is none."""
    found: dict[str, set[str]] = {}
    for edge in graph.get_edges(edge_type=kind):
        if edge.source_id.startswith(f"{file}:") and not edge.target_id.startswith("<external>"):
            found.setdefault(edge.source_id.split(":")[1], set()).add(edge.target_id.split(":")[1])
    return found


def test_each_place_that_names_it_is_a_use(tmp_path):
    ways = {(place, name): f"use{i}_{name}" for i, place in enumerate(PLACES) for name in NAMES}
    defs = [f"def {of}(x, y): {place.format(n=name)}\n" for (place, name), of in ways.items()]
    others = [other.format(i=i, n=name) + "\n" for i, (other, name) in enumerate((o, n) for o in OTHERS for n in NAMES)]
    files = {"shop/kinds.py": KINDS, "app.py": IMPORTS + "\n\n" + "\n\n".join(defs), "others.py": IMPORTS + "\n\n" + "\n\n".join(others)}
    graph = build_graph(tmp_path, {"shop/__init__.py": "", **files})
    uses, sets = _uses(graph, "app.py"), _uses(graph, "app.py", EdgeType.WRITES)
    assert {way: uses.get(of, set()) | sets.get(of, set()) for way, of in ways.items()} == {(place, name): {name} for place, name in ways}
    set_there = [("kinds.{n} = x", "LIMIT"), ("kinds.{n} += 1", "LIMIT"), *(("\n    global {n}\n    {n} += 1", name) for name in NAMES)]
    assert sets == {ways[way]: {way[1]} for way in set_there}  # a function or a class of a module that is set anew is one of its uses
    assert _uses(graph, "others.py") == {}


def test_the_arguments_that_a_name_stands_for_are_a_use_of_it(tmp_path):
    code = (
        'from typing import Callable, ParamSpec\n\nP = ParamSpec("P")\n\n\nclass Tasks:\n    def add(self, *args: P.args, **more: P.kwargs): ...\n\n\n'
        "def again(run: Callable[P, int]):\n    def inner(*args: P.args, **more: P.kwargs): ...\n"
    )
    graph = build_graph(tmp_path, {"app.py": code})
    users = {(e.source_id.split(":")[1], e.target_id, e.metadata["call_at"][0]) for e in graph.get_edges(edge_type=EdgeType.USES_TYPE)}
    assert users == {(user, "app.py:P:Constant", line) for user, line in (("Tasks.add", 7), ("again", 10), ("again.inner", 11))}
    assert not [n.id for n in graph.iter_nodes() if n.id.startswith("<external>:P:")]


def test_a_variable_that_a_class_is_based_on_is_used_there(tmp_path):
    """A class has the link ``EXTENDS`` for that; the variable had none."""
    code = "from logging import Handler\n\nclass Own: ...\n\nif Handler:\n    Kept = Handler\nelse:\n    Kept = Own\n\n\nclass Mine(Kept): ...\n\n\nclass Its(Own): ...\n"
    assert _uses(build_graph(tmp_path, {"app.py": code}), "app.py").get("Mine") == {"Kept"}
    assert "Its" not in _uses(build_graph(tmp_path / "again", {"app.py": code}), "app.py")


def test_a_field_in_a_decorator_and_one_set_on_the_type(tmp_path):
    """A decorator is read with the names of the module; ``type(self).left = 4`` is no ``type`` statement."""
    code = (
        "class Router:\n    def post(self, name): ...\n\n\nclass App:\n    left = 5\n\n    def __init__(self):\n        self.hooks = Router()\n\n"
        "    def run(self):\n        type(self).left = 4\n\n\napp = App()\n\n\n@app.hooks.post('new')\ndef one(): ...\n\n\ndef two(given=app.hooks): ...\n"
    )
    graph = build_graph(tmp_path, {"app.py": code})
    found = {
        (
            e.source_id.split(":")[1],
            e.type.value,
            e.target_id.split(":")[1],
            *(e.metadata["lines"]),
            *(value for _, value in e.metadata.get("values", ())),
        )
        for kind in (EdgeType.READS, EdgeType.WRITES)
        for e in graph.get_edges(edge_type=kind)
    }
    assert found == {
        ("App.__init__", "WRITES", "App.hooks", 9, "Router()"),
        ("App.run", "WRITES", "App.left", 12, "4"),
        ("one", "READS", "App.hooks", 18),
        ("two", "READS", "App.hooks", 22),
        ("one", "READS", "app", 18),
        ("two", "READS", "app", 22),
    }


def test_every_def_of_one_name_uses_what_it_writes(tmp_path):
    """They are one symbol of the graph, and each of their lines names the type."""
    code = (
        "from typing import TYPE_CHECKING, overload\n\n\nclass A: ...\n\n\nclass B: ...\n\n\n"
        "@overload\ndef get(x: A) -> A: ...\n@overload\ndef get(x: B) -> B: ...\ndef get(x): return x\n\n\n"
        "class Box:\n    @property\n    def one(self) -> A: ...\n    @one.setter\n    def one(self, given: B): ...\n\n\n"
        "if TYPE_CHECKING:\n    class Kept:\n        first: A\nelse:\n    class Kept:\n        first: B\n"
    )
    links = build_graph(tmp_path, {"app.py": code}).get_edges(edge_type=EdgeType.USES_TYPE)
    users = {(e.source_id.split(":")[1], e.target_id.split(":")[1], line) for e in links for line, *_ in places_of(e.metadata)}
    assert users == {
        *(("get", name, line) for name, line in (("A", 11), ("B", 13))),
        ("Box.one", "A", 19),
        ("Box.one", "B", 21),
        ("Kept", "A", 26),
        ("Kept", "B", 29),
    }


def test_a_type_that_a_body_writes_is_a_use(tmp_path):
    app = "from typing import cast\n" + IMPORTS + "".join(f"\n\ndef use{n}(x): {written}\n" for n, written in enumerate(TYPES))
    graph = build_graph(tmp_path, {"shop/__init__.py": "", "shop/kinds.py": KINDS, "app.py": app})
    links = [*_uses(graph, "app.py").items(), *_uses(graph, "app.py", EdgeType.USES_TYPE).items()]
    assert sorted(user.split(".")[0] for user, names in links if "Order" in names) == [f"use{n}" for n in range(len(TYPES))]


def test_a_class_that_only_its_own_methods_name_stays_dead(tmp_path):
    kinds = (
        "class Alone:\n    def __eq__(self, other): return isinstance(other, Alone)\n    def __add__(self, other): return Alone()\n\n\nclass Asked: ...\n"
        "\n\nclass Made:\n    def __add__(self, other): return Made()\n    @staticmethod\n    def of(): return Made()\n"
    )
    app = "import kinds\n\n\ndef main(x): return isinstance(x, kinds.Asked), kinds.Made.of()\n\n\nif __name__ == '__main__':\n    main(1)\n"
    graph = build_graph(tmp_path, {"kinds.py": kinds, "app.py": app})
    status = {name: dead_status(graph, f"kinds.py:{name}:Class") for name in ("Alone", "Asked", "Made")}
    assert status == {"Alone": "dead", "Asked": "alive", "Made": "alive"}


def test_what_warns_that_it_goes_is_deprecated_and_nothing_else_that_names_the_warning(tmp_path):
    kinds = (
        'import warnings\n\n\nclass GoesSoon(DeprecationWarning):\n    """A DeprecationWarning of our own."""\n\n\n'
        "def old(): warnings.warn('use new', DeprecationWarning)\n\n\ndef older(): warnings.warn('use new', category=GoesSoon)\n\n\n"
        "def quiet():\n    try: old()\n    except DeprecationWarning: ...\n\n\n"
        "def made(): warnings.warn(DeprecationWarning('use new'), stacklevel=2)\n\n\n"
        "class Old:\n    def __init__(self): warnings.warn('use New', DeprecationWarning)\n\n\n"
        "class Base:\n    def __init_subclass__(cls): warnings.warn(GoesSoon('no more'))\n\n\n"
        "class Kept:\n    def __init__(self): ...\n    def gone(self): warnings.warn('use other', DeprecationWarning)\n"
    )
    app = (
        "import kinds\n\n\nclass Below(kinds.Base): ...\n\n\ndef main(x):\n    kinds.old(), kinds.older(), kinds.quiet(), kinds.made(), kinds.Old(), Below()\n"
        "    kinds.Kept().gone()\n    raise kinds.GoesSoon\n\n\nif __name__ == '__main__':\n    main(1)\n"
    )
    ship = "#!/usr/bin/env python3\nimport warnings\n\n\ndef old(): warnings.warn('use new', DeprecationWarning)\n\n\nold()\n"
    graph = build_graph(tmp_path, {"kinds.py": kinds, "app.py": app, "bin/ship": ship})
    status = {
        node.id.split(":")[1]: dead_status(graph, node.id)
        for node in graph.iter_nodes()
        if node.file_path == "kinds.py" and node.kind.value != "File"
    }
    goes = {"old", "older", "made", "Old", "Old.__init__", "Base", "Base.__init_subclass__", "Kept.gone"}
    assert {name for name, said in status.items() if said == "deprecated"} == goes
    assert {status[name] for name in ("GoesSoon", "quiet", "Kept")} == {"alive"}
    assert dead_status(graph, "bin/ship:old:Function") == "deprecated"  # a program without an ending is Python, too


def test_a_use_outside_a_body_is_one_of_what_it_belongs_to(tmp_path):
    """A default and what a decorator takes: the def's. In a class: the class's. What a constant holds: the constant's."""
    app = IMPORTS + (
        "\n\ndef default(x=LIMIT): ...\n\n\n@print({'type': Order}, LIMIT + 1)\ndef decorated(): ...\n\n\n@add.group\ndef dotted(): ...\n\n\n"
        "class Box:\n    size = LIMIT * 2\n    kind = [Order]\n\n    @print(LIMIT)\n    def go(self): ...\n\n\nTABLE = {'order': (Order, LIMIT)}\n"
        "\n\nclass Meta(metaclass=Order): ...\n\n\nclass Many(list[Order]): ...\n"
    )
    uses = _uses(build_graph(tmp_path, {"shop/__init__.py": "", "shop/kinds.py": KINDS, "app.py": app}), "app.py")
    assert uses == {
        "default": {"LIMIT"}, "decorated": {"Order", "LIMIT"}, "dotted": {"add"}, "Box": {"LIMIT", "Order"}, "Box.go": {"LIMIT"}, "TABLE": {"Order", "LIMIT"},
        "Meta": {"Order"}, "Many": {"Order"},
    }  # fmt: skip


def _write(path: str, text: str) -> Callable[[Repo], None]:
    return lambda repo: repo.write(path, text)


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the file that uses the names."""
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}  # one changed file of a few would be built in full
    app = "import kinds\nfrom kinds import LIMIT\n\n\ndef use(x): return x < LIMIT or x is kinds.Order\n\n\ndef later(x: kinds.Order): return [x.ship, kinds.SIZE]\n"
    steps = [
        ("the class goes", _write("kinds.py", "LIMIT = 4\n"), {"LIMIT"}),
        ("the constant is a def now", _write("kinds.py", "def LIMIT(): ...\n"), {"LIMIT"}),
        ("both go", _write("kinds.py", "other = 4\n"), set()),
        ("and come back", _write("kinds.py", KINDS), {"LIMIT", "Order"}),
        (
            "with names that nothing had",
            _write("kinds.py", "SIZE = 3\n" + KINDS.replace("    @", "    def ship(self): ...\n\n    @")),
            {"LIMIT", "Order"},
        ),
    ]
    done = run_replay(tmp_path, [(name, edit) for name, edit, _ in steps], initial_files={"kinds.py": KINDS, "app.py": app, **beside})
    assert [_uses(step.full, "app.py").get("use", set()) for step in done] == [names for *_, names in steps]
    assert _uses(done[-1].incremental, "app.py")["later"] == {"Order.ship", "SIZE"}
    assert [(step.name, step.db_diff[:300]) for step in done if step.db_diff] == []
