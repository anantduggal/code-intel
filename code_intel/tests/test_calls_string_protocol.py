from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_pairs


def test_builtin_string_converters_call_the_receivers_methods(tmp_path: Path) -> None:
    data = """\
class Item:
    def __str__(self): return "text"
    def __repr__(self): return "code"

str(Item())

def spell():
    item = Item()
    return repr(item)
"""
    shadowed = """\
from data import Item

def skip(str):
    return str(Item())

repr = str

def skip_repr():
    return repr(Item())
"""
    calls = call_pairs(build_python_graph(tmp_path, {"data.py": data, "shadowed.py": shadowed}))
    assert ("data.py:data.py:File", "data.py:Item.__str__:Method") in calls
    assert ("data.py:spell:Function", "data.py:Item.__repr__:Method") in calls
    assert ("shadowed.py:skip:Function", "data.py:Item.__str__:Method") not in calls
    assert ("shadowed.py:skip_repr:Function", "data.py:Item.__repr__:Method") not in calls
