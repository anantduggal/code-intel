"""A base class and an annotation name the class Python would see from that line, graded against Python itself."""

from __future__ import annotations

import itertools
import json
import math
import random
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from types import FrameType

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.python_scope_oracle import ClassKey, runtime_bases, same_file_bases
from pipeline.call_tracer import trace_calls
from pipeline.file_walker import walk_repo
from pipeline.heritage import analyze_heritage
from pipeline.import_resolver import resolve_imports
from pipeline.parser import parse_repo
from pipeline.symbol_table import SymbolTable
from pipeline.type_analyzer import analyze_types

#: name -> (source, whether the runtime can be asked: the functions are called at the end of the file)
CASES = {
    "module_class_beside_nested_ones": """
class Base: pass
class Uses(Base): pass
def test_one():
    class Base: pass
    class Inner(Base): pass
def test_two():
    class Base: pass
test_one(); test_two()
""",
    "two_tests_with_one_class_name": """
class Tests:
    def test_one(self):
        class Parent: pass
        class Child(Parent): pass
    def test_two(self):
        class Parent: pass
        class Child(Parent): pass
Tests().test_one(); Tests().test_two()
""",
    "method_does_not_see_its_class_body": """
class Meta: pass
class Outer:
    class Meta: pass
    class Direct(Meta): pass
    def method(self):
        class Inner(Meta): pass
Outer().method()
""",
    "class_body_falls_back_to_the_module": """
class Meta: pass
class Outer:
    class Meta(Meta): pass
""",
    "closure_sees_the_enclosing_function": """
class Base: pass
def outer():
    class Base: pass
    def inner():
        class Child(Base): pass
    inner()
outer()
""",
    "function_sees_a_class_defined_below_it": """
def late():
    class Child(Base): pass
class Base: pass
late()
""",
    "a_global_class_made_in_a_function": """
def make():
    global Base
    class Base: pass
    class Child(Base): pass
make()
""",
    "redefinition_of_an_imported_name": """
from collections import OrderedDict
class Uses(OrderedDict): pass
class OrderedDict(OrderedDict): pass
class After(OrderedDict): pass
""",
}


def _build(root: Path, source: str) -> KnowledgeGraph:
    (root / "mod.py").write_text(source)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    graph, symbols = parse_repo(walk_repo(root), root)
    graph = resolve_imports(graph, symbols, root)
    return analyze_types(analyze_heritage(graph, symbols, root), symbols, root)


def _graph_bases(graph: KnowledgeGraph) -> dict[ClassKey, list[ClassKey | str]]:
    """Every class's EXTENDS targets, named as the oracle names them."""

    def key(node_id: str) -> ClassKey | str:
        node = graph.get_node(node_id)
        assert node is not None
        qual = node_id.rsplit(":", 2)[1]
        return (qual, node.start_line or 0) if node.kind == NodeKind.CLASS else qual

    out: dict[ClassKey, list[ClassKey | str]] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.CLASS:
            out[(node.id.rsplit(":", 2)[1], node.start_line or 0)] = [key(e.target_id) for e in graph.get_edges(EdgeType.EXTENDS, node.id)]
    return out


def _bare(key: ClassKey) -> ClassKey:
    return key[0].rsplit(".", 1)[-1], key[1]


def _in_file(bases: dict[ClassKey, list[ClassKey | str]]) -> dict[ClassKey, list[ClassKey]]:
    """The bases that are classes of the file, by bare name and line."""
    return {_bare(k): [_bare(b) for b in v if isinstance(b, tuple)] for k, v in bases.items()}


def _reversed(graph: KnowledgeGraph) -> KnowledgeGraph:
    """The same graph as a refresh may hold it: nodes in another order."""
    graph._nodes = dict(reversed(list(graph._nodes.items())))
    return graph


@pytest.mark.parametrize("name", CASES)
def test_the_oracle_agrees_with_the_running_program(name: str) -> None:
    ran = _in_file(runtime_bases(CASES[name]))
    read: dict[ClassKey, list[ClassKey]] = {source: [] for source in ran}
    for link in same_file_bases(CASES[name]):
        read[_bare(link.source)] += [_bare(link.target)] if link.target else []
    assert read == ran


@pytest.mark.parametrize("name", CASES)
def test_a_class_extends_the_class_python_gives_it(name: str, tmp_path: Path) -> None:
    assert _in_file(_graph_bases(_build(tmp_path, CASES[name]))) == _in_file(runtime_bases(CASES[name]))


@pytest.mark.parametrize("name", CASES)
def test_the_base_does_not_depend_on_graph_order(name: str, tmp_path: Path) -> None:
    graph = _build(tmp_path, CASES[name])
    first = _graph_bases(graph)
    graph.remove_edges_of_type(EdgeType.EXTENDS)
    assert _graph_bases(analyze_heritage(_reversed(graph), SymbolTable(), tmp_path)) == first


def test_an_annotation_names_the_class_its_scope_sees(tmp_path: Path) -> None:
    source = """
class Item: pass
def shop(x: Item): pass
class Cart:
    class Item: pass
    def add(self, item: Item): pass
class Other:
    class Item: pass
"""
    graph = _build(tmp_path, source)
    used = {e.source_id.rsplit(":", 2)[1]: e.target_id.rsplit(":", 2)[1] for e in graph.get_edges(EdgeType.USES_TYPE)}
    assert used == {"shop": "Item", "Cart.add": "Cart.Item"}


def _imported(root: Path, sources: dict[str, str], *, reverse: bool) -> tuple[KnowledgeGraph, SymbolTable]:
    """The graph call tracing starts from, its nodes and edges in the opposite order when ``reverse``."""
    for name, text in sources.items():
        (root / name).write_text(text)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    graph, symbols = parse_repo(walk_repo(root), root)
    graph = resolve_imports(graph, symbols, root)
    if reverse:
        _reversed(graph)
        graph._edges.reverse()
    return graph, symbols


def _calls(root: Path, source: str, *, reverse: bool) -> set[tuple[str, str]]:
    graph, symbols = _imported(root, {"mod.py": source}, reverse=reverse)
    graph = trace_calls(graph, symbols, root)
    return {(e.source_id.rsplit(":", 2)[1], e.target_id.rsplit(":", 2)[1]) for e in graph.get_edges(EdgeType.CALLS)}


@pytest.mark.parametrize("reverse", [False, True])
def test_an_inherited_call_reaches_the_parent_the_scope_sees(reverse: bool, tmp_path: Path) -> None:
    source = """
class Parent:
    def save(self): pass
class Tests:
    def test_one(self):
        class Parent:
            def save(self): pass
        class Child(Parent):
            def run(self): self.save()
"""
    calls = _calls(tmp_path, source, reverse=reverse)
    assert ("Tests.test_one.Child.run", "Tests.test_one.Parent.save") in calls
    assert ("Tests.test_one.Child.run", "Parent.save") not in calls


@pytest.mark.parametrize("reverse", [False, True])
def test_a_class_in_a_class_body_never_stands_for_a_module_name(reverse: bool, tmp_path: Path) -> None:
    source = """
class Options: pass
class One:
    class Options: pass
    class Meta: pass
class Two:
    class Options: pass
    class Meta: pass
    meta = Meta()
def build(): return Options()
def guess(): return Meta()
"""
    assert _calls(tmp_path, source, reverse=reverse) == {("build", "Options"), ("Two", "Two.Meta")}


PRICED = "    def price(self): return type(self).__qualname__ + '.price'\n"
NESTED = "    class Item:\n    " + PRICED.replace("\n", "\n    ").rstrip(" ")
#: how ``Cart`` names ``Item`` -> (the rest of its body, the method that calls ``price``, how to run that method)
RECEIVERS = {
    "a parameter": ("    def go(self, item: Item): return item.price()\n", "go", "Cart().go(Cart.go.__annotations__['item']())"),
    "a list": (
        "    def go(self, items: list[Item]): return [i.price() for i in items][0]\n",
        "go",
        "Cart().go([Cart.go.__annotations__['items'].__args__[0]()])",
    ),
    "written in full": (
        "    def go(self, item: 'Cart.Item'): return item.price()\n",
        "go",
        "Cart().go(eval(Cart.go.__annotations__['item'])())",
    ),
    "a return": (
        "    def make(self) -> Item: return Cart.make.__annotations__['return']()\n    def go(self): return self.make().price()\n",
        "go",
        "Cart().go()",
    ),
    "a class attribute": ("    item: Item = Item()\n    def go(self): return self.item.price()\n", "go", "Cart().go()"),
    "a value in the class body": ("    item = Item()\n    def go(self): return self.item.price()\n", "go", "Cart().go()"),
    "a parameter kept on self": (
        "    def __init__(self, item: Item): self.item = item\n    def go(self): return self.item.price()\n",
        "go",
        "Cart(Cart.__init__.__annotations__['item']()).go()",
    ),
    "a value in a method": ("    def go(self):\n        item = Item()\n        return item.price()\n", "go", "Cart().go()"),
    "a value kept on self": (
        "    def __init__(self): self.item = Item()\n    def go(self): return self.item.price()\n",
        "go",
        "Cart().go()",
    ),
}


def _python(root: Path, ask: str) -> str:
    """What running ``ask`` in the module prints."""
    code = f"import mod; print(eval({ask!r}, vars(mod)))"
    return subprocess.run([sys.executable, "-B", "-c", code], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


@pytest.mark.parametrize("module_class", ["above", "below", "none"])
@pytest.mark.parametrize("name", RECEIVERS)
def test_a_receiver_is_of_the_class_python_gives_it(name: str, module_class: str, tmp_path: Path) -> None:
    body, method, ask = RECEIVERS[name]
    if module_class == "none" and name in ("a value in a method", "a value kept on self"):
        pytest.skip("Python raises NameError")
    cart, item = f"class Cart:\n{NESTED}{body}", f"class Item:\n{PRICED}"
    source = "\n\n".join({"above": [item, cart], "below": [cart, item], "none": [cart]}[module_class])
    calls = _calls(tmp_path, source, reverse=False)
    assert {to for caller, to in calls if caller == f"Cart.{method}" and to.endswith("price")} == {_python(tmp_path, ask)}


def test_a_receiver_of_a_class_made_in_a_function(tmp_path: Path) -> None:
    source = f"""
class Item:
{PRICED}
def outer():
    class Item:
    {PRICED}
    def go(item: Item): return item.price()
    return go
"""
    assert ("outer.go", "outer.Item.price") in _calls(tmp_path, source, reverse=False)


RUNS = {f"{name}.py": f"def run(): return '{name}.py'\ndef other(): pass\n" for name in ("one", "two", "pkg/one", "pkg/sub/one")}
RUNS["three.py"] = "def other(): return 'three.py'\n"
GO = "\n\ndef go():\n    return run()\n"
TRY = "try:\n    from {0} import run\nexcept ImportError:\n    from {1} import run\n"
SETTLED = {
    "the later statement": "from two import run\nfrom one import run\n",
    "an import in a function changes nothing": (
        "from two import run\nfrom one import run\n\ndef other():\n    from two import run\n    return run\n"
    ),
    "a statement after the branches": TRY.format("one", "one") + "from two import run\n",
    "every branch takes the same one": TRY.format("one", "one"),
    "one import, in an if": "if True:\n    from one import run\n",
    "one import, in a try": "try:\n    from one import run\nexcept ImportError:\n    raise\n",
}


def _run_links(root: Path, modules: dict[str, str], *, reverse: bool = False) -> tuple[dict[str, dict[str, float]], dict[str, str]]:
    """For each module, given what binds its ``run``: the file of each ``run`` that its ``go`` is linked to, with the
    link's confidence; and the file of the one Python runs (a module that Python can't import or run has none)."""
    for folder in ("pkg", "pkg/sub"):
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / "__init__.py").write_text("")
    files = {name.replace(".", "/") + ".py": text + GO for name, text in modules.items()}
    graph, symbols = _imported(root, {**RUNS, **files}, reverse=reverse)
    links: dict[str, dict[str, float]] = {name: {} for name in modules}
    for edge in trace_calls(graph, symbols, root).get_edges(EdgeType.CALLS):
        path, caller, _ = edge.source_id.rsplit(":", 2)
        if path in files and caller == "go":
            links[path.removesuffix(".py").replace("/", ".")][edge.target_id.split(":")[0]] = edge.confidence
    ask = """
import importlib, json, sys
ran = {}
for name in json.load(sys.stdin):
    try:
        ran[name] = importlib.import_module(name).go()
    except (ImportError, NameError):
        pass
print(json.dumps(ran))
"""
    command = [sys.executable, "-B", "-c", ask]
    ran = subprocess.run(command, cwd=root, input=json.dumps(list(modules)), capture_output=True, text=True, check=True)
    return links, json.loads(ran.stdout)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name", SETTLED)
def test_an_imported_name_is_the_one_python_binds(name: str, reverse: bool, tmp_path: Path) -> None:
    links, python = _run_links(tmp_path, {"mod": SETTLED[name]}, reverse=reverse)
    assert links["mod"] == {python["mod"]: 1.0}


@pytest.mark.parametrize("reverse", [False, True])
def test_the_dots_of_a_relative_import_tell_two_modules_apart(reverse: bool, tmp_path: Path) -> None:
    source = "from .one import run\nfrom ..one import run\n"
    swapped = "from ..one import run\nfrom .one import run\nfrom one import other\n"
    links, python = _run_links(tmp_path, {"pkg.sub.mod": source, "pkg.sub.swapped": swapped}, reverse=reverse)
    assert links == {name: {ran: 1.0} for name, ran in python.items()}


def _random_block(rng: random.Random, depth: int) -> list[str]:
    """Statements of a module: imports of ``run`` and others that work or fail, with branches around them."""
    works = [*(f"from {module} import run" for module in ("one", "two", "pkg.one", "pkg.sub.one")), "import json", "pass"]
    fails = ["import nowhere", "from three import run", "from nowhere import run", "from json import nothing"]
    lines: list[str] = []
    for _ in range(rng.randint(1, 3)):
        if depth == 0 or rng.random() < 0.5:
            lines.append(rng.choice(fails if depth < 3 and rng.random() < 0.3 else works))
            continue
        if rng.random() < 0.3:
            parts = [(f"if {rng.random() < 0.5}:", _random_block(rng, depth - 1))]
            if rng.random() < 0.6:
                parts.append(("else:", _random_block(rng, depth - 1)))
        else:
            parts = [("try:", _random_block(rng, depth - 1))]
            caught = ["ImportError", "ModuleNotFoundError", "ValueError", "(KeyError, ImportError) as e", "Exception"]
            for name in rng.sample(caught, rng.randint(0, 2)):
                parts.append((f"except {name}:", _random_block(rng, depth - 1)))
            if len(parts) > 1 and rng.random() < 0.4:
                parts.append(("else:", _random_block(rng, depth - 1)))
            if len(parts) == 1 or rng.random() < 0.3:
                parts.append(("finally:", _random_block(rng, depth - 1)))
        for head, body in parts:
            lines += [head, *(f"    {line}" for line in body)]
    return lines


@pytest.mark.parametrize("reverse", [False, True])
def test_a_name_imported_in_branches_may_be_each_of_them(reverse: bool, tmp_path: Path) -> None:
    """Which branch runs is not told by the source: what Python runs is always among the links, and a certain link is
    never to anything else."""
    rng = random.Random(7)
    modules = {f"mod{n}": "\n".join(_random_block(rng, 3)) + "\n" for n in range(600)}
    links, python = _run_links(tmp_path, modules, reverse=reverse)
    missed = [name for name, ran in python.items() if ran not in links[name]]
    wrong = [name for name, ran in python.items() if any(sure == 1.0 and file != ran for file, sure in links[name].items())]
    several = [found for found in links.values() if len(found) > 1]
    assert len(python) > 200 and len(several) > 100
    assert not missed + wrong, f"{len(missed)} missed, {len(wrong)} wrong of {len(python)}; the first:\n{modules[(missed + wrong)[0]]}"
    assert {sure for found in several for sure in found.values()} == {0.6}


@pytest.mark.parametrize("reverse", [False, True])
def test_a_candidate_outside_the_repository_leaves_the_other_possible(reverse: bool, tmp_path: Path) -> None:
    links, python = _run_links(tmp_path, {"mod": TRY.format("nowhere", "one")}, reverse=reverse)
    assert links["mod"] == {python["mod"]: 0.6}


def test_what_follows_from_a_name_in_branches_is_possible_too(tmp_path: Path) -> None:
    """Its methods, a class built on it, an object of it, a value it holds."""
    base = "class Box:\n    def __init__(self): pass\n    def open(self): pass\n\n\nshared = Box()\n"
    source = """
if True:
    from fast import Box, shared
else:
    from slow import Box, shared
class Crate(Box):
    def go(self): self.open()
def typed(box: Box): box.open()
def built(): Crate()
def held(): shared.open()
def static(): Box.open(None)
"""
    graph, symbols = _imported(tmp_path, {"fast.py": base, "slow.py": base, "mod.py": source}, reverse=False)
    graph = analyze_types(analyze_heritage(trace_calls(graph, symbols, tmp_path), symbols, tmp_path), symbols, tmp_path)
    found: dict[tuple[str, str], dict[str, float]] = {}
    for edge in graph.iter_edges():
        if edge.source_id.startswith("mod.py:") and edge.type in (EdgeType.CALLS, EdgeType.EXTENDS, EdgeType.USES_TYPE):
            path, name, _ = edge.target_id.rsplit(":", 2)
            found.setdefault((edge.source_id.split(":")[1], name), {})[path] = edge.confidence
    both = {"fast.py": 0.6, "slow.py": 0.6}
    assert found == {
        ("Crate", "Box"): both,
        ("Crate", "Box.__init__"): both,
        ("Crate.go", "Box.open"): both,
        ("typed", "Box"): both,
        ("typed", "Box.open"): both,
        ("built", "Crate"): {"mod.py": 1.0},
        ("held", "Box.open"): both,
        ("static", "Box.open"): both,
    }


def _random_modules(rng: random.Random, folder: str, names: int) -> dict[str, str]:
    """Modules that take a class ``K`` from each other, ``names`` of them through an ``if`` / ``else``: whether it is the
    module's own, one it extends or one it passes on. The last one, ``mod``, uses it."""
    leaf = "class K:\n    def m(self): return __name__.rpartition('.')[2]\n"
    files = {f"{folder}/__init__.py": "", f"{folder}/m0.py": leaf, f"{folder}/m1.py": leaf, f"{folder}/m2.py": leaf}
    order = [*rng.sample(["choice"] * (names - 1) + ["plain"] * 2, names + 1), "choice"]
    for n, how in enumerate(order, start=3):
        first, second = rng.sample(range(n), 2)
        extends = n < len(order) + 2 and rng.random() < 0.5
        bound = "K as Base" if extends else "K"
        text = f"from .m{first} import {bound}\n"
        if how == "choice":
            text = f"import flags\nif flags.on[{n}]:\n    {text}else:\n    from .m{second} import {bound}\n"
        files[f"{folder}/m{n}.py"] = text + ("class K(Base): pass\n" if extends else "")
    last = f"{folder}/m{len(order) + 2}.py"
    files[f"{folder}/mod.py"] = files.pop(last) + "\n\ndef made(): return K().m()\ndef typed(k: K): return k.m()\n"
    return files


@pytest.mark.parametrize("names", [2, 3, 4])
def test_choices_in_several_files_reach_what_python_runs_for_each_combination(names: int, tmp_path: Path) -> None:
    rng = random.Random(names)
    sources = [_random_modules(rng, f"p{n}", names) for n in range(60)]
    for files in sources:
        (tmp_path / next(iter(files))).parent.mkdir()
    graph, symbols = _imported(tmp_path, {name: text for files in sources for name, text in files.items()}, reverse=False)
    links: dict[str, dict[str, dict[str, float]]] = {}
    for edge in trace_calls(graph, symbols, tmp_path).get_edges(EdgeType.CALLS):
        path, caller, _ = edge.source_id.rsplit(":", 2)
        if path.endswith("/mod.py") and edge.target_id.endswith(":K.m:Method"):
            target = PurePosixPath(edge.target_id.split(":")[0]).stem
            links.setdefault(path.split("/")[0], {}).setdefault(caller, {})[target] = edge.confidence
    ask = """
import importlib, itertools, json, sys, types
ran = {}
for bits in itertools.product([False, True], repeat=6):
    sys.modules["flags"] = types.SimpleNamespace(on=dict(enumerate(bits, start=3)))
    for name in [name for name in sys.modules if name[0] == "p" and name[1:].partition(".")[0].isdigit()]:
        del sys.modules[name]
    for n in range(60):
        mod = importlib.import_module(f"p{n}.mod")
        assert mod.made() == mod.typed(mod.K())
        ran.setdefault(f"p{n}", []).append(mod.made())
print(json.dumps(ran))
"""
    done = subprocess.run([sys.executable, "-B", "-c", ask], cwd=tmp_path, capture_output=True, text=True, check=True)
    python = {name: set(ran) for name, ran in json.loads(done.stdout).items()}
    assert sum(len(ran) > 1 for ran in python.values()) > 20
    for name, ran in python.items():
        modules = {k: v for k, v in sources[int(name[1:])].items() if v}
        for found in (links[name]["made"], links[name]["typed"]):
            assert found.keys() >= ran, modules
            assert all(confidence == 0.6 or ran == {target} for target, confidence in found.items()), modules


def _optional(names: str, first: str, second: str) -> str:
    return f"try:\n    from {first} import {names}\nexcept ImportError:\n    from {second} import {names}\n"


def _many_optional_names(shape: str, n: int) -> dict[str, str]:
    """``use`` calls a method that is found through ``n`` names, each imported in two branches."""
    if shape == "bases":  # class K(M0, M1, ...): the last one has the method
        files = {f"{side}{i}.py": f"class M{i}:\n    def m{i}(self): pass\n" for i in range(n) for side in "ab"}
        taken = "".join(_optional(f"M{i}", f"a{i}", f"b{i}") for i in range(n))
        bases = ", ".join(f"M{i}" for i in range(n))
        return files | {"mod.py": f"{taken}class K({bases}): pass\ndef use(): K().m{n - 1}()\n"}
    files = {f"{side}0.py": "class K:\n    def m(self): pass\n" for side in "ab"}
    for i, side in itertools.product(range(1, n), "ab"):
        names, body = ("K as Base", "class K(Base): pass\n") if shape == "inherited" else ("K", "")
        files[f"{side}{i}.py"] = _optional(names, f"a{i - 1}", f"b{i - 1}") + body
    return files | {"mod.py": _optional("K", f"a{n - 1}", f"b{n - 1}") + "def use(): K().m()\n"}


def _work(limit: float, run: Callable[[], KnowledgeGraph]) -> tuple[int, KnowledgeGraph]:
    """The function calls that ``run`` makes, and its result; stopped at ``limit``, so that a failure doesn't hang."""
    calls = 0

    def count(frame: FrameType | None, event: str, arg: object) -> None:
        nonlocal calls
        calls += event == "call"
        if calls > limit:
            sys.setprofile(None)
            pytest.fail(f"more than {limit} calls")

    sys.setprofile(count)
    try:
        result = run()
    finally:
        sys.setprofile(None)
    return calls, result


@pytest.mark.parametrize("shape", ["bases", "inherited", "passed on"])
def test_the_work_does_not_double_with_each_name_in_branches(shape: str, tmp_path: Path) -> None:
    limit = math.inf
    for n in (5, 20):
        root = tmp_path / str(n)
        root.mkdir()
        graph, symbols = _imported(root, _many_optional_names(shape, n), reverse=False)
        calls, traced = _work(limit, lambda root=root, graph=graph, symbols=symbols: trace_calls(graph, symbols, root))
        limit = 16 * calls  # four times the names: the square at most
        last = n - 1 if shape == "bases" else 0
        found = {
            e.target_id.split(":")[0]: e.confidence
            for e in traced.get_edges(EdgeType.CALLS)
            if e.source_id == "mod.py:use:Function" and e.target_id.endswith(":Method")
        }
        assert found == {f"a{last}.py": 0.6, f"b{last}.py": 0.6}


#: classes around ``Base``, which has ``m``, and ``Opt``, imported in two branches -> what ``K().m()`` is linked to
OPTIONAL_BASE = {
    "a certain base first": ("class K(Base, Opt): pass", {"base": 0.8}),
    "its own method": ("class K(Opt):\n    def m(self): return 'mod'", {"mod": 0.8}),
    "the optional base first": ("class K(Opt, Base): pass", {"base": 0.6, "fast": 0.6}),
    "the optional base first, above another": ("class P(Opt): pass\nclass K(P, Base): pass", {"base": 0.6, "fast": 0.6}),
    "a certain base above it first": ("class P(Base, Opt): pass\nclass K(P): pass", {"base": 0.8}),
    "the method above a certain base": ("class P(Base): pass\nclass K(P, Opt): pass", {"base": 0.8}),
    "the optional base extends the certain one": (
        "class Mixed(Opt, Base): pass\nclass P(Base): pass\nclass K(P, Mixed): pass",
        {"base": 0.6, "fast": 0.6},
    ),
}


@pytest.mark.parametrize("shape", OPTIONAL_BASE)
def test_an_optional_base_makes_unsure_only_what_it_may_hide(shape: str, tmp_path: Path) -> None:
    classes, expected = OPTIONAL_BASE[shape]
    has_method = "    def m(self): return __name__\n"
    imports = "import flags\nfrom base import Base\nif flags.on:\n    from fast import Opt\nelse:\n    from slow import Opt\n"
    graph, symbols = _imported(
        tmp_path,
        {
            "base.py": f"class Base:\n{has_method}",
            "fast.py": f"class Opt:\n{has_method}",
            "slow.py": "class Opt: pass\n",
            "mod.py": f"{imports}{classes}\ndef go(): return K().m()\n",
        },
        reverse=False,
    )
    found = {
        e.target_id.split(".")[0]: e.confidence
        for e in trace_calls(graph, symbols, tmp_path).get_edges(EdgeType.CALLS)
        if e.source_id == "mod.py:go:Function" and e.target_id.endswith(".m:Method")
    }
    ran = set()
    for on in (True, False):
        ask = f"import sys, types; sys.modules['flags'] = types.SimpleNamespace(on={on}); import mod; print(mod.go())"
        ran.add(subprocess.run([sys.executable, "-B", "-c", ask], cwd=tmp_path, capture_output=True, text=True, check=True).stdout.strip())
    assert ran == expected.keys()
    assert found == expected


def test_bases_that_python_would_reject_with_one_of_the_choices_are_all_possible(tmp_path: Path) -> None:
    """``class K(M, N, Opt)`` can't be made with an ``Opt`` that extends ``N``, so there is no order to tell what is hidden."""
    has_method = "    def m(self): return '{}'\n"
    bases = "class S:\n{}class M(S): pass\nclass N(S):\n{}".format(has_method.format("S.m"), has_method.format("N.m"))
    graph, symbols = _imported(
        tmp_path,
        {
            "bases.py": bases,
            "fast.py": "from bases import N\nclass Opt(N): pass\n",
            "slow.py": "class Opt: pass\n",
            "mod.py": "from bases import M, N\ntry:\n    from fast import Opt\nexcept ImportError:\n    from slow import Opt\n"
            "class K(M, N, Opt):\n    def own(self): pass\nclass L(K): pass\ndef go(): return K().m()\ndef below(): return L().m()\n"
            "def own(): L().own()\n",
        },
        reverse=False,
    )
    found: dict[str, dict[str, float]] = {}
    for edge in trace_calls(graph, symbols, tmp_path).get_edges(EdgeType.CALLS):
        if edge.target_id.endswith(":Method"):
            found.setdefault(edge.source_id.split(":")[1], {})[edge.target_id.split(":")[1]] = edge.confidence
    assert found["go"] == found["below"] == {"S.m": 0.6, "N.m": 0.6}
    assert found["own"] == {"K.own": 0.8}


@pytest.mark.parametrize("classes", ["class K(Opt, Slow): pass", "class P(Opt): pass\nclass K(P, Slow): pass"])
def test_a_certain_base_that_is_also_a_choice_does_not_hide_the_other_choice(classes: str, tmp_path: Path) -> None:
    has_method = "class Opt:\n    def m(self): pass\n"
    imports = "try:\n    from fast import Opt\nexcept ImportError:\n    from slow import Opt\nfrom slow import Opt as Slow\n"
    graph, symbols = _imported(
        tmp_path, {"fast.py": has_method, "slow.py": has_method, "mod.py": f"{imports}{classes}\ndef go(): return K().m()\n"}, reverse=False
    )
    found = {
        e.target_id.split(":")[0]: e.confidence
        for e in trace_calls(graph, symbols, tmp_path).get_edges(EdgeType.CALLS)
        if e.target_id.endswith(":Method")
    }
    assert found == {"fast.py": 0.6, "slow.py": 0.6}


def test_a_method_is_found_however_far_up_the_bases_it_is(tmp_path: Path) -> None:
    classes = "".join(f"class C{i}(C{i - 1}): pass\n" for i in range(1, 50))
    source = f"class C0:\n    def m(self): pass\n{classes}def use(): C49().m()\n"
    assert ("use", "C0.m") in _calls(tmp_path, source, reverse=False)


TAKEN = "from compat import run\n"


@pytest.mark.parametrize("compat", ["compat.py", "compat/__init__.py"])
def test_a_name_taken_from_a_module_with_branches_may_be_each_of_them(compat: str, tmp_path: Path) -> None:
    (tmp_path / compat).parent.mkdir(exist_ok=True)
    (tmp_path / compat).write_text(TRY.format("two", "one"))
    modules = {"mod": TAKEN, "far": "from passed import run\n", "again": TAKEN + "from pkg.one import run\n"}
    links, python = _run_links(tmp_path, {"passed": TAKEN, **modules})
    both = {"one.py": 0.6, "two.py": 0.6}
    assert links == {"passed": both, "mod": both, "far": both, "again": {python["again"]: 1.0}}


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        ("two.py", RUNS["two.py"], RUNS["three.py"]),
        ("two.py", RUNS["three.py"], RUNS["two.py"]),
        ("compat.py", TRY.format("two", "one"), "from one import run\n"),
        ("compat.py", "from one import run\n", TRY.format("two", "one")),
        ("mod.py", TRY.format("two", "one") + GO, "from one import run\n" + GO),
        ("mod.py", "from one import run\n" + GO, TRY.format("two", "one") + GO),
    ],
    ids=["a module loses the name", "a module gets the name", "branches go", "branches come", "own ones go", "own ones come"],
)
def test_an_update_gives_a_name_the_choices_a_full_build_does(tmp_path: Path, path: str, before: str, after: str) -> None:
    files = {**RUNS, **{f"other{n}.py": "x = 1\n" for n in range(6)}}  # enough that one changed file is an update
    files |= {"compat.py": TRY.format("two", "one"), "mod.py": TRY.format("two", "one") + GO, "far.py": TAKEN + GO}

    def base(repo: Repo) -> None:
        for name, text in {**files, path: before}.items():
            repo.write(name, text)

    first, last = run_replay(tmp_path, [("base", base), ("change", lambda repo: repo.write(path, after))])
    linked = [{(e.source_id, e.target_id, e.confidence) for e in step.full.get_edges(EdgeType.CALLS)} for step in (first, last)]
    assert linked[0] != linked[1], "the change moves no link, so this proves nothing"
    assert last.incremental_path_taken
    assert last.diff.empty, last.diff.summary()
    assert last.strict == [], [str(v) for v in last.strict]
