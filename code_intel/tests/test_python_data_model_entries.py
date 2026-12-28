import asyncio
import copy
import pickle
from pathlib import Path
from typing import ClassVar

import pytest
from mcp.types import TextContent

from code_intel.constants import EdgeType
from code_intel.explorer.app import create_mcp_server
from code_intel.mcp.formatting import entry_source
from code_intel.tests.differential import Repo, build, run_replay
from code_intel.tests.graph_fixture import alive_reason, build_python_graph
from pipeline import python_protocols
from pipeline.parser import extract_file_symbols


@pytest.mark.parametrize("recursive", [False, True])
def test_repeated_returns_resolve_each_factory_and_arguments_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recursive: bool) -> None:
    path = "factory.py"
    definitions = [f"def f{i}(arg):\n    if arg: return f{i + 1}(arg)\n    return f{i + 1}(arg)\n" for i in range(40)]
    leaf = "def f40(arg):\n    if arg: return f0(arg)\n    return hook\n" if recursive else "def f40(arg): return hook\n"
    definitions += ["def hook(name): return name\n", leaf, "__getattr__ = f0(1)\n"]
    (tmp_path / path).write_text("".join(definitions))
    original = python_protocols._Installations._value
    calls = 0

    def count(self, expr, args, seen):
        nonlocal calls
        calls += 1
        assert calls < 1500, "each second return retraces the same factories"
        return original(self, expr, args, seen)

    monkeypatch.setattr(python_protocols._Installations, "_value", count)
    parsed = extract_file_symbols(tmp_path, path)
    assert parsed is not None
    hook = next(node for node in parsed[0] if node.name == "hook")
    assert "Python may invoke __getattr__" in (hook.metadata or {}).get("dead_code_root", "")


def test_dense_cycle_propagates_possible_returns_without_enumerating_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = ["def hook(name): return name\n"]
    for i in range(40):
        branches = [f"    if arg: return f{j}(arg)\n" for j in range(40) if i != j]
        leaf = "    return arg\n" if i == 39 else "    return f39(arg)\n"
        source.extend([f"def f{i}(arg):\n", *branches, leaf])
    source.append("__getattr__ = f0(hook)\n")
    path = "circular.py"
    (tmp_path / path).write_text("".join(source))
    original = python_protocols._Installations._value
    visits = 0

    def count(self, expr, args, seen):
        nonlocal visits
        visits += 1
        assert visits < 30_000, "a repeated factory reference must not start a new traversal"
        return original(self, expr, args, seen)

    monkeypatch.setattr(python_protocols._Installations, "_value", count)
    parsed = extract_file_symbols(tmp_path, path)
    assert parsed is not None
    hook = next(node for node in parsed[0] if node.name == "hook")
    assert "Python may invoke __getattr__" in (hook.metadata or {}).get("dead_code_root", "")


def test_instance_check_receivers_and_mapping_bases(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "hooks.py": """from collections import ChainMap, OrderedDict
from other_module import Imported
from typing import Dict

class Choice:
    def __instancecheck__(self, subject): return True
    def __subclasscheck__(self, subject): return True

class Typed(Dict[str, int]):
    def __missing__(self, key): return key

class Ordered(OrderedDict):
    def __missing__(self, key): return key

class External(Imported):
    def __missing__(self, key): return key

class KnownList(list):
    def __missing__(self, key): return key

class KnownChain(ChainMap):
    def __missing__(self, key): return key
""",
            "unknown.py": """from other_module import ChainMap
class External(ChainMap):
    def __missing__(self, key): return key

list = dict
class Shadowed(list):
    def __missing__(self, key): return key
""",
        },
    )
    for name in ("__instancecheck__", "__subclasscheck__"):
        assert f"Python may invoke {name}" in alive_reason(graph, f"hooks.py:Choice.{name}:Method")
    for owner in ("Typed", "Ordered", "External"):
        assert "Python may invoke __missing__" in alive_reason(graph, f"hooks.py:{owner}.__missing__:Method")
    for owner in ("KnownList", "KnownChain"):
        assert "Python may invoke" not in alive_reason(graph, f"hooks.py:{owner}.__missing__:Method")
    for owner in ("External", "Shadowed"):
        assert "Python may invoke __missing__" in alive_reason(graph, f"unknown.py:{owner}.__missing__:Method")


def test_protocol_entries_keep_branch_provenance_and_proven_installations(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "hooks.py": """class Conditional:
    if flag:
        def __hash__(self): return 1
    else:
        def __hash__(self): return 2
    try:
        def __len__(self): return 1
    except RuntimeError:
        def __len__(self): return 2

def equals(self, other): return True
def lower(self, other): return True
def greater(self, other): return True
def ordinary(self, other): return True

def decorate(cls):
    cls.__eq__ = equals
    return cls

@decorate
class Decorated: pass

def untouched(obj):
    obj = object()
    obj.__eq__ = ordinary

from typing import Any, Type as ClassType

def shorten(self): return 1
def typed(target: ClassType[Any]):
    target.__len__ = shorten

namespace = dict(__gt__=greater)
namespace.update({'__lt__': lower})
Other = type('Other', (), namespace)
"""
        },
    )
    for hook, lines in (("__hash__", (3, 5)), ("__len__", (7, 9))):
        reason = alive_reason(graph, f"hooks.py:Conditional.{hook}:Method")
        assert all(f"at hooks.py:{line}" in reason for line in lines)
    for name, hook in (("equals", "__eq__"), ("lower", "__lt__"), ("greater", "__gt__"), ("shorten", "__len__")):
        assert f"Python may invoke {hook}" in alive_reason(graph, f"hooks.py:{name}:Function")
    assert "Python may invoke" not in alive_reason(graph, "hooks.py:ordinary:Function")


def test_numeric_and_auxiliary_data_model_methods_have_documented_entries(tmp_path: Path) -> None:
    names = ("__add__", "__mul__", "__index__", "__int__", "__float__", "__bytes__", "__fspath__", "__missing__", "__reversed__")
    graph = build_python_graph(
        tmp_path,
        {
            "hooks.py": "class Hooks(dict):\n"
            + "".join(f"    def {name}(self, *args): pass\n" for name in names)
            + "class Meta(type):\n    def __instancecheck__(self, obj): return True\n"
        },
    )
    for name in names:
        assert f"Python may invoke {name}" in alive_reason(graph, f"hooks.py:Hooks.{name}:Method")
    assert "Python may invoke __instancecheck__" in alive_reason(graph, "hooks.py:Meta.__instancecheck__:Method")


def test_a_state_hook_names_the_operations_that_can_restore_it(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {"states.py": "class Record:\n    def __setstate__(self, state):\n        self.state = state\n"},
    )
    target = "states.py:Record.__setstate__:Method"
    entry = entry_source(alive_reason(graph, target), "states.py", 2)
    assert entry == ("Python may invoke __setstate__ when pickle, copy.copy or copy.deepcopy restores saved state at states.py:2")
    assert not any(edge.target_id == target for edge in graph.get_edges(edge_type=EdgeType.CALLS))


def test_a_namespace_slot_counts_only_when_used_to_make_a_class(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "slots.py": (
                "def __ne__(self, other): return False\n"
                "def ordinary(self, other): return False\n"
                "def uninstalled(self, other): return False\n"
                "options = {'__ne__': ordinary}\n"
                "unused = {'__ne__': uninstalled}\n"
                "namespace = dict()\n"
                "namespace['__ne__'] = __ne__\n"
                "Record = type('Record', (), namespace)\n"
            ),
        },
    )
    target = "slots.py:__ne__:Function"
    rendered = entry_source(alive_reason(graph, target), "slots.py", 1)
    assert "Python may invoke __ne__" in rendered and rendered.endswith("at slots.py:7")
    assert not any(edge.target_id == target for edge in graph.get_edges(edge_type=EdgeType.CALLS))
    for name, line in (("ordinary", 2), ("uninstalled", 3)):
        reason = alive_reason(graph, f"slots.py:{name}:Function")
        assert not entry_source(reason, "slots.py", line)


def test_generated_hooks_are_entered_via_the_names_they_are_installed_under(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "built.py": """def order():
    def lower(self, other): return True
    def greater(self, other): return False
    return lower, greater

def make_getattr():
    def load(name): return name
    return load

__getattr__ = make_getattr()

class Builder:
    def __init__(self):
        self.namespace = {}
        self.wrapper = self.identity

    def identity(self, fn: object):
        return fn

    def add(self):
        values = self.namespace
        values['__lt__'], values['__gt__'] = (self.wrapper(fn) for fn in order())

    def finish(self):
        values = {key: val for key, val in self.namespace.items() if key != '__weakref__'}
        return type('Result', (), values)
""",
        },
    )
    for name, hook in (("order.lower", "__lt__"), ("order.greater", "__gt__"), ("make_getattr.load", "__getattr__")):
        reason = alive_reason(graph, f"built.py:{name}:Function")
        assert f"Python may invoke {hook}" in reason
        assert sum(f"may invoke {other}" in reason for other in ("__lt__", "__gt__", "__getattr__")) == 1


def test_an_overwritten_namespace_hook_does_not_become_an_entry(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "built.py": """def old(self): return 1
def new(self): return 2
namespace = {'__hash__': old}
namespace['__hash__'] = new
Result = type('Result', (), namespace)
Inline = type('Inline', (), {'__hash__': old, '__hash__': new})
""",
        },
    )
    assert "Python may invoke" not in alive_reason(graph, "built.py:old:Function")
    assert "Python may invoke __hash__" in alive_reason(graph, "built.py:new:Function")


def test_deleted_and_excluded_namespace_keys_do_not_install_hooks(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "built.py": """def removed(self): return 1
def excluded(self): return 2
def replacement(self): return 3
namespace = {'__len__': removed, '__hash__': excluded}
del namespace['__len__']
filtered = {k: v for k, v in namespace.items() if k != '__hash__'}
Empty = type('Empty', (), filtered)
filtered['__len__'] = replacement
Other = type('Other', (), filtered)
""",
        },
    )
    for name in ("removed", "excluded"):
        assert "Python may invoke" not in alive_reason(graph, f"built.py:{name}:Function")
    assert "Python may invoke __len__" in alive_reason(graph, "built.py:replacement:Function")


def test_inline_namespace_and_setattr_loop_install_only_the_named_hook(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "building.py": """def first(self): return 1
def second(self): return 2
def ordinary(self): return 3
class Existing: pass
New = type('New', (), {'__hash__': first})
for key, value in {'__hash__': second}.items():
    setattr(Existing, key, value)

def make(type):
    return type('Ordinary', (), {'__hash__': ordinary})
""",
        },
    )
    assert "Python may invoke __hash__" in alive_reason(graph, "building.py:first:Function")
    assert "Python may invoke __hash__" in alive_reason(graph, "building.py:second:Function")
    assert "Python may invoke" not in alive_reason(graph, "building.py:ordinary:Function")


def test_protocol_proof_handles_deletion_lists_and_concatenated_slot_names(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "example.py": """class Removed:
    def __len__(self): return 2
    discard = 1
    del discard, __len__
""",
            "install.py": """def size(self): return 2
class Keep: pass
setattr(Keep, "__len__" "", size)
""",
        },
    )
    assert "Python may invoke" not in alive_reason(graph, "example.py:Removed.__len__:Method")
    assert "Python may invoke __len__" in alive_reason(graph, "install.py:size:Function")


def test_staticmethod_class_arguments_are_not_shifted(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "example.py": """def correct(self): return 2
def wrong(self): return 1
def size_hash(self): return 3
class Plain: pass

class Visitor:
    @staticmethod
    def choose(first, second):
        return first
    def run(self):
        Visitor.__len__ = self.choose(correct, wrong)
    @classmethod
    def install_hash(cls):
        cls.__hash__ = size_hash
"""
        },
    )
    assert "Python may invoke __len__" in alive_reason(graph, "example.py:correct:Function")
    assert "Python may invoke" not in alive_reason(graph, "example.py:wrong:Function")
    assert "Python may invoke __hash__" in alive_reason(graph, "example.py:size_hash:Function")


def test_a_hook_written_on_a_parameter_used_only_from_another_file_is_conditional(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "decorating.py": "def hook(self, other): return False\n\ndef decorate(target):\n    target.__ne__ = hook\n    return target\n",
            "using.py": "from decorating import decorate\n\n@decorate\nclass Item: pass\n",
        },
    )
    target = "decorating.py:hook:Function"
    reason = alive_reason(graph, target)
    assert "Python may invoke __ne__" in reason and "at decorating.py:4" in reason
    assert not any(edge.target_id == target for edge in graph.get_edges(edge_type=EdgeType.CALLS))


def test_factory_results_keep_only_the_arity_that_the_installation_unpacks(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "example.py": """def lower(self, other): return True
def greater(self, other): return True
def wrong(self, other): return False

def make(which):
    if which: return (lower, greater)
    return (wrong,)

slots = {}
slots['__lt__'], slots['__gt__'] = make(1)
Item = type('Item', (), slots)
"""
        },
    )
    assert "Python may invoke __lt__" in alive_reason(graph, "example.py:lower:Function")
    assert "Python may invoke __gt__" in alive_reason(graph, "example.py:greater:Function")
    assert "Python may invoke" not in alive_reason(graph, "example.py:wrong:Function")


def test_starred_unpack_preserves_hooks_on_both_sides(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "example.py": """def lower(self, other): return True
def greater(self, other): return True
def middle(self, other): return False
slots = {}
slots['__lt__'], *rest, slots['__gt__'] = (lower, middle, middle, greater)
Item = type('Item', (), slots)
"""
        },
    )
    assert "Python may invoke __lt__" in alive_reason(graph, "example.py:lower:Function")
    assert "Python may invoke __gt__" in alive_reason(graph, "example.py:greater:Function")
    assert "Python may invoke" not in alive_reason(graph, "example.py:middle:Function")


def test_a_redecorated_parameter_can_receive_a_function_descriptor(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "example.py": """from elsewhere import decorate

def installer(cls):
    cls = decorate()(cls)
    def set_field(self, name, value): return None
    cls.__setattr__ = set_field.__get__(None, cls)
    return cls
"""
        },
    )
    reason = alive_reason(graph, "example.py:installer.set_field:Function")
    assert "Python may invoke __setattr__" in reason and "at example.py:6" in reason


def test_hook_assignments_after_redecorating_a_parameter(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "example.py": """import dataclasses
from contextlib import nullcontext
from typing import cast
from elsewhere import Other, decorate

def installer(cls):
    with nullcontext():
        cls = dataclasses.dataclass(cls, eq=True)
    def set_field(self, name, value): return None
    def get_state(self): return None
    def set_state(self, state): return None
    cls.__setattr__ = set_field.__get__(None, cls)
    cls.__getstate__ = get_state
    cls.__setstate__ = set_state

def keyword(cls):
    cls = decorate(target=cls)
    def size(self): return 1
    cls.__len__ = size

def narrowed(cls):
    cls = cast(type, cls)
    def equal(self, other): return False
    cls.__eq__ = equal

def other(cls):
    cls = Other()
    def instance_size(self): return 1
    cls.__len__ = instance_size
"""
        },
    )
    for symbol, hook, line in (
        ("installer.set_field", "__setattr__", 12),
        ("installer.get_state", "__getstate__", 13),
        ("installer.set_state", "__setstate__", 14),
        ("keyword.size", "__len__", 19),
        ("narrowed.equal", "__eq__", 24),
    ):
        reason = alive_reason(graph, f"example.py:{symbol}:Function")
        assert f"Python may invoke {hook}" in reason and f"at example.py:{line}" in reason
    assert "Python may invoke" not in alive_reason(graph, "example.py:other.instance_size:Function")


def test_redecorating_after_branch_that_constructs_a_class(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "example.py": """import dataclasses
import types as built_in_types

def installer(cls, subclass):
    if subclass:
        cls = built_in_types.new_class(cls.__name__, (cls,))
    cls = dataclasses.dataclass(cls)
    def get_state(self): return None
    cls.__getstate__ = get_state

def shadowed(cls, built_in_types):
    cls = built_in_types.new_class(cls.__name__)
    def size(self): return 1
    cls.__len__ = size

import types as makers; import custom as makers

def rebound(cls):
    cls = makers.new_class(cls.__name__)
    def size(self): return 1
    cls.__len__ = size

import types as twins, custom as twins
from types import new_class as make, prepare_class as make

def rebound_in_one_statement(cls):
    cls = twins.new_class(cls.__name__)
    def size(self): return 1
    cls.__len__ = size

def rebound_from_import(cls):
    cls = make(cls.__name__)
    def size(self): return 1
    cls.__len__ = size
"""
        },
    )
    reason = alive_reason(graph, "example.py:installer.get_state:Function")
    assert "Python may invoke __getstate__" in reason and "at example.py:9" in reason
    assert "Python may invoke" not in alive_reason(graph, "example.py:shadowed.size:Function")
    assert "Python may invoke" not in alive_reason(graph, "example.py:rebound.size:Function")
    assert "Python may invoke" not in alive_reason(graph, "example.py:rebound_in_one_statement.size:Function")
    assert "Python may invoke" not in alive_reason(graph, "example.py:rebound_from_import.size:Function")


def test_callers_and_impact_render_the_entry_saved_by_the_build(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("record.py", "class Record:\n    def __hash__(self): return 1\n")
    repo.commit("record")
    db = tmp_path / "out" / "graph.db"
    build(repo.path, db, incremental=False)
    server = create_mcp_server(db, repo_path=repo.path)
    expected = "Python may invoke __hash__ when hash or a dictionary or set operation hashes an object at record.py:2"
    for tool in ("callers", "impact"):
        asked = asyncio.run(server.call_tool(tool, {"symbol": "Record.__hash__"}))
        blocks = asked[0] if isinstance(asked, tuple) else asked
        assert expected in "".join(block.text for block in blocks if isinstance(block, TextContent))


def test_removing_and_reinstalling_a_hook_matches_a_full_build(tmp_path: Path) -> None:
    source = "def __ne__(self, other): return False\nnamespace = {'__ne__': __ne__}\n"
    install = "Record = type('Record', (), namespace)\n"
    path = "record.py"
    initial = {path: source + install, **{f"pad_{i}.py": f"X = {i}\n" for i in range(8)}}
    steps = [("remove", lambda repo: repo.write(path, source)), ("install", lambda repo: repo.write(path, source + install))]
    removed, installed = run_replay(tmp_path, steps, initial_files=initial)
    for step in (removed, installed):
        assert step.incremental_path_taken and step.db_diff == "" and step.strict == []
    assert "Python may invoke" not in alive_reason(removed.full, "record.py:__ne__:Function")
    assert "Python may invoke __ne__" in alive_reason(installed.full, "record.py:__ne__:Function")


class _State:
    events: ClassVar[list[str]] = []

    def __getstate__(self) -> dict[str, int]:
        self.events.append("get")
        return {"value": 4}

    def __setstate__(self, state: dict[str, int]) -> None:
        self.events.append("set")


class _NoState(_State):
    def __reduce__(self) -> tuple[type, tuple[()]]:
        return type(self), ()


def test_cpython_restores_state_only_when_the_saved_form_contains_it() -> None:
    for operation in (copy.copy, copy.deepcopy, lambda obj: pickle.loads(pickle.dumps(obj))):
        _State.events.clear()
        operation(_State())
        assert _State.events == ["get", "set"]
        _State.events.clear()
        operation(_NoState())
        assert not _State.events
