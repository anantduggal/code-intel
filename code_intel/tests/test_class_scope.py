"""A base class and an annotation name the class Python would see from that line, graded against Python itself."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.python_scope_oracle import ClassKey, runtime_bases, same_file_bases
from pipeline.call_tracer import class_resolver, trace_calls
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
IMPORTS = {
    "the later statement": "from two import run\nfrom one import run\n",
    "an import in a function changes nothing": (
        "from two import run\nfrom one import run\n\ndef other():\n    from two import run\n    return run\n"
    ),
}


def _bound_run(root: Path, sources: dict[str, str], module: str, *, reverse: bool) -> tuple[str, str]:
    """The file whose ``run`` the module's name ``run`` is, by the graph and by Python."""
    for folder in ("pkg", "pkg/sub"):
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / "__init__.py").write_text("")
    graph, _ = _imported(root, {**RUNS, **sources}, reverse=reverse)
    path = module.replace(".", "/") + ".py"
    ask = f"import importlib; print(importlib.import_module({module!r}).run())"
    ran = subprocess.run([sys.executable, "-B", "-c", ask], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
    return class_resolver(graph, root).imports[(path, "run")].split(":")[0], ran


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name", IMPORTS)
def test_an_imported_name_is_the_one_python_binds(name: str, reverse: bool, tmp_path: Path) -> None:
    graph, python = _bound_run(tmp_path, {"mod.py": IMPORTS[name]}, "mod", reverse=reverse)
    assert graph == python


@pytest.mark.parametrize("reverse", [False, True])
def test_the_dots_of_a_relative_import_tell_two_modules_apart(reverse: bool, tmp_path: Path) -> None:
    source = "from .one import run\nfrom ..one import run\n"
    graph, python = _bound_run(tmp_path, {"pkg/sub/mod.py": source}, "pkg.sub.mod", reverse=reverse)
    assert graph == python
    swapped = "from ..one import run\nfrom .one import run\nfrom one import other\n"
    graph, python = _bound_run(tmp_path, {"pkg/sub/mod.py": swapped}, "pkg.sub.mod", reverse=reverse)
    assert graph == python
