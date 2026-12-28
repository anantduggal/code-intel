from pathlib import Path

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.graph_fixture import build_python_graph


def test_an_imported_registry_lists_the_possible_constructors(tmp_path: Path) -> None:
    files = {
        "registry.py": """\
class Text:
    def __init__(self): pass

class Binary:
    def __init__(self): pass

DECODERS = {"text": Text, "binary": Binary}
if unavailable:
    DECODERS.pop("binary")
""",
        "consumer.py": """\
from registry import DECODERS

def create(key):
    decoder_cls = DECODERS[key]
    return decoder_cls()

def shadowed(DECODERS, key):
    decoder_cls = DECODERS[key]
    return decoder_cls()
""",
    }
    graph = build_python_graph(tmp_path, files)
    actual = {
        (edge.source_id, edge.target_id, edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id.startswith("registry.py:")
    }
    assert ("consumer.py:create:Function", "registry.py:Text:Class", MAY_RUN) in actual
    assert ("consumer.py:create:Function", "registry.py:Binary:Class", MAY_RUN) in actual
    assert not any(src == "consumer.py:shadowed:Function" for src, _, _ in actual)


def test_a_literal_selects_one_imported_registry_entry(tmp_path: Path) -> None:
    files = {
        "registry.py": """\
class Text:
    pass

class Binary:
    pass

DECODERS = {"text": Binary, "other": Binary, "text": Text, 3: Binary}
DECODERS["other"] = Text
""",
        "consumer.py": """\
import registry
from registry import DECODERS

def text():
    chosen = DECODERS["text"]
    return chosen()

def numeric():
    return registry.DECODERS[3]()

def absent():
    chosen = DECODERS["missing"]
    return chosen()

def replaced():
    return DECODERS["other"]()
""",
    }
    graph = build_python_graph(tmp_path, files)
    edges = graph.get_edges(edge_type=EdgeType.CALLS)
    targets = {
        fn: {
            edge.target_id for edge in edges if edge.source_id == f"consumer.py:{fn}:Function" and edge.target_id.startswith("registry.py:")
        }
        for fn in ("text", "numeric", "absent", "replaced")
    }
    assert targets == {
        "text": {"registry.py:Text:Class"},
        "numeric": {"registry.py:Binary:Class"},
        "absent": set(),
        "replaced": {"registry.py:Text:Class"},
    }


def test_a_direct_subscription_uses_the_value_at_its_own_site(tmp_path: Path) -> None:
    files = {
        "consumer.py": """\
class Decoder:
    def __init__(self): pass

def create(table: dict[str, type[Decoder]]):
    first = table["x"]()
    table = "ordinary text"
    return table["x"]()
""",
    }
    graph = build_python_graph(tmp_path, files)
    edges = graph.get_edges(edge_type=EdgeType.CALLS, source_id="consumer.py:create:Function")
    assert {(edge.target_id, edge.metadata["call_line"]) for edge in edges if edge.target_id == "consumer.py:Decoder:Class"} == {
        ("consumer.py:Decoder:Class", 5),
    }


def test_an_in_place_registry_union_does_not_use_the_old_literal_entry(tmp_path: Path) -> None:
    files = {
        "registry.py": """\
class Earlier:
    pass

class Replacement:
    pass

TABLE = {"key": Earlier}
TABLE |= {"key": Replacement}
UNCHANGED = {"key": Earlier}
""",
        "consumer.py": """\
from registry import TABLE, UNCHANGED

def changed():
    return TABLE["key"]()

def unchanged():
    return UNCHANGED["key"]()
""",
    }
    graph = build_python_graph(tmp_path, files)
    edges = graph.get_edges(edge_type=EdgeType.CALLS)
    target = "registry.py:Earlier:Class"
    assert any(edge.source_id == "consumer.py:unchanged:Function" and edge.target_id == target for edge in edges)
    assert not any(edge.source_id == "consumer.py:changed:Function" and edge.target_id == target for edge in edges)


def test_a_runtime_key_can_call_an_imported_registry_directly(tmp_path: Path) -> None:
    files = {
        "registry.py": """\
class Text:
    pass

class Binary:
    pass

READERS = {"text": Text, "binary": Binary}
""",
        "consumer.py": """\
import registry
from registry import READERS

def bare(kind):
    return READERS[kind]()

def qualified(kind):
    return registry.READERS[kind]()

def shadowed(READERS, kind):
    return READERS[kind]()
""",
    }
    graph = build_python_graph(tmp_path, files)
    actual = {
        (edge.source_id, edge.target_id, edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id.startswith("registry.py:")
    }
    assert actual == {
        (f"consumer.py:{caller}:Function", f"registry.py:{target}:Class", MAY_RUN)
        for caller in ("bare", "qualified")
        for target in ("Text", "Binary")
    }
