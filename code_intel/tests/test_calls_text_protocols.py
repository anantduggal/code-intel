from pathlib import Path

from code_intel.constants import MAY_RUN
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, call_pairs
from pipeline.invariants import check_invariants


def test_text_protocols_call_the_methods_python_selects(tmp_path: Path) -> None:
    source = """\
class Item:
    def __str__(self): return "text"
    def __repr__(self): return "repr"
    def __format__(self, spec): return "format"

class Plain:
    def __repr__(self): return "plain"

class Kept(str):
    def __str__(self): return "converted"

def explicit():
    return str(Item()), repr(Item()), ascii(Item()), format(Item(), "x")

def default_format():
    return f"{Item():x}"

def fstring_str():
    return f"{Item()!s:8}"

def fstring_repr():
    return f"{Item()!r:8}"

def fstring_ascii():
    return f"{Item()!a:8}"

def nested_format():
    return f"{Item():{Item()!s}}"

def percent_positional():
    return "%r / %*s" % (Item(), 4, Item())

def percent_mapping():
    return "%(a)s / %(b)r" % {"b": Item(), "a": Item()}

def str_format():
    return "{thing!s} {0!a} {1:8}".format(Item(), Item(), thing=Item())

def format_attribute(value: Item):
    return "{0!s}".format(value)

def printed():
    print(Item(), Item(), sep="-", end="!")

def joined():
    return ",".join(map(str, [Item(), Item()]))

def format_local():
    template = "{0}"
    return template.format(Item())

def join_local():
    separator = ","
    return separator.join(map(str, [Item(), Item()]))

def changed_value(flag):
    template = "{0!s}"
    if flag:
        template = 3
    return template.format(Item())

class Shadowed(Plain):
    __repr__ = staticmethod(lambda: "replacement")

def shadowed_repr():
    return repr(Shadowed())

def join_no_conversion():
    return ",".join([Kept("stored")])

def inherited_fallback():
    return str(Plain()), format(Plain(), ""), f"{Plain()}"

def fallback_with_spec():
    return format(Plain(), "x")

def excluded(value: Plain | str):
    if isinstance(value, (Plain, str)):
        return ""
    return f"{value!r}"

def guarded(value):
    if isinstance(value, Item):
        return f"{value!s}"
    return ""

def unknown_object(value):
    return repr(value)

def class_object():
    return str(Item)
"""
    graph = build_python_graph(tmp_path, {"texts.py": source})
    calls = call_pairs(graph)

    def targets(owner: str) -> set[str]:
        return {target.rsplit(":", 2)[1] for src, target in calls if src == f"texts.py:{owner}:Function" and target.endswith(":Method")}

    assert targets("explicit") == {"Item.__str__", "Item.__repr__", "Item.__format__"}
    assert targets("default_format") == {"Item.__format__"}
    assert targets("fstring_str") == {"Item.__str__"}
    assert "calls_have_known_tier" not in {violation.check for violation in check_invariants(graph)}
    assert targets("fstring_repr") == {"Item.__repr__"}
    assert targets("fstring_ascii") == {"Item.__repr__"}
    assert targets("nested_format") == {"Item.__format__", "Item.__str__"}
    assert targets("percent_positional") == {"Item.__str__", "Item.__repr__"}
    assert targets("percent_mapping") == {"Item.__str__", "Item.__repr__"}
    assert targets("str_format") == {"Item.__str__", "Item.__repr__", "Item.__format__"}
    assert targets("format_attribute") == {"Item.__str__"}
    assert targets("printed") == {"Item.__str__"}
    assert targets("joined") == {"Item.__str__"}
    assert targets("format_local") == {"Item.__format__"}
    assert targets("join_local") == {"Item.__str__"}
    assert targets("changed_value") == set()
    assert targets("shadowed_repr") == set()
    assert targets("join_no_conversion") == set()
    assert targets("inherited_fallback") == {"Plain.__repr__"}
    assert targets("fallback_with_spec") == set()
    assert targets("excluded") == set()
    assert targets("guarded") == {"Item.__str__"}
    assert targets("unknown_object") == set()
    assert targets("class_object") == set()


def test_debug_fstring_uses_repr_unless_a_spec_or_conversion_is_written(tmp_path: Path) -> None:
    source = """\
class Value:
    def __repr__(self): return "repr"
    def __str__(self): return "str"
    def __format__(self, spec): return "format"

def render():
    a = Value()
    return f"{a=}"

def specified():
    a = Value()
    return f"{a=:}"

def converted():
    a = Value()
    return f"{a=!s}"
"""
    calls = call_pairs(build_python_graph(tmp_path, {"app.py": source}))
    for function, method in (("render", "__repr__"), ("specified", "__format__"), ("converted", "__str__")):
        assert {dst for src, dst in calls if src == f"app.py:{function}:Function" and dst.endswith(":Method")} == {
            f"app.py:Value.{method}:Method"
        }


def test_local_percent_template_uses_its_conversion(tmp_path: Path) -> None:
    source = """\
class Value:
    def __repr__(self): return "repr"

def render():
    template = "%r"
    return template % Value()
"""
    calls = call_pairs(build_python_graph(tmp_path, {"app.py": source}))
    assert ("app.py:render:Function", "app.py:Value.__repr__:Method") in calls


def test_text_conversions_find_imported_instances_and_conditional_receivers(tmp_path: Path) -> None:
    files = {
        "lib.py": """\
class Value:
    def __str__(self): return "text"
    def __repr__(self): return "repr"
    def __format__(self, spec): return "format"

class Other:
    def __repr__(self): return "other"

VALUE = Value()
""",
        "app.py": """\
import lib
from lib import VALUE, Other, Value

def plain():
    return str(VALUE)

def qualified():
    return f"{lib.VALUE}"

def conditional(flag):
    return repr(Value() if flag else Other())

def class_object():
    return str(Value), str(lib.Value)
""",
    }
    calls = call_pairs(build_python_graph(tmp_path, files))
    for function, method in (("plain", "__str__"), ("qualified", "__format__"), ("conditional", "__repr__")):
        assert (f"app.py:{function}:Function", f"lib.py:Value.{method}:Method") in calls
    assert ("app.py:conditional:Function", "lib.py:Other.__repr__:Method") in calls
    assert not any(src == "app.py:class_object:Function" and dst.endswith(":Method") for src, dst in calls)


def test_default_format_uses_own_exception_hook_but_respects_an_imported_base(tmp_path: Path) -> None:
    files = {
        "app.py": """\
class Err(Exception):
    def __str__(self): return "message"

def direct():
    return f"{Err()}"

def caught():
    try:
        raise Err()
    except Err as error:
        return "{}".format(error)
""",
        "other.py": """\
from third_party import Exception

class External(Exception):
    def __str__(self): return "not necessarily chosen"

def render():
    return f"{External()}"
""",
    }
    calls = call_pairs(build_python_graph(tmp_path, files))
    for function in ("direct", "caught"):
        assert (f"app.py:{function}:Function", "app.py:Err.__str__:Method") in calls
    assert ("other.py:render:Function", "other.py:External.__str__:Method") not in calls


def test_inherited_text_conversion_selects_runtime_receiver_hooks(tmp_path: Path) -> None:
    source = """\
class Base:
    def __str__(self): return "base str"
    def __repr__(self): return "base repr"
    def render(self): return str(self), repr(self)
    def format_self(self): return f"{self}"

class Child(Base):
    def __str__(self): return "child str"
    def __repr__(self): return "child repr"
    def __format__(self, spec): return "child format"

def exact():
    return str(Base())
"""
    graph = build_python_graph(tmp_path, {"app.py": source})
    links = {(edge.source_id, edge.target_id): edge.confidence for edge in graph.iter_edges()}
    for method in ("__str__", "__repr__"):
        assert links["app.py:Base.render:Method", f"app.py:Base.{method}:Method"] == 0.8
        assert links["app.py:Base.render:Method", f"app.py:Child.{method}:Method"] == MAY_RUN
    assert links["app.py:Base.format_self:Method", "app.py:Child.__format__:Method"] == MAY_RUN
    assert ("app.py:Base.format_self:Method", "app.py:Child.__str__:Method") not in links
    assert ("app.py:exact:Function", "app.py:Child.__str__:Method") not in links


def test_a_subclass_can_supply_the_only_text_hook(tmp_path: Path) -> None:
    source = """\
class Base:
    def accepts_self(self): return str(self), repr(self), f"{self}"

class Child(Base):
    def __str__(self): return "text"
    def __repr__(self): return "repr"
    def __format__(self, spec): return "format"

def accepts_base(value: Base):
    return str(value), repr(value), f"{value}"

def accepts_exact_base():
    return str(Base())
"""
    graph = build_python_graph(tmp_path, {"app.py": source})
    links = {(edge.source_id, edge.target_id): edge.confidence for edge in graph.iter_edges()}
    for caller in ("Base.accepts_self:Method", "accepts_base:Function"):
        for hook in ("__str__", "__repr__", "__format__"):
            assert links.get((f"app.py:{caller}", f"app.py:Child.{hook}:Method")) == MAY_RUN
    assert ("app.py:accepts_exact_base:Function", "app.py:Child.__str__:Method") not in links


def test_a_new_subclass_updates_an_unchanged_text_caller(tmp_path: Path) -> None:
    def write_base(repo: Repo) -> None:
        repo.write("base.py", "class Base:\n    def render(self): return str(self)\n")

    def write_child(repo: Repo) -> None:
        repo.write("child.py", "from base import Base\nclass Child(Base):\n    def __str__(self): return 'child'\n")

    before, after = run_replay(tmp_path, [("base only", write_base), ("new subclass", write_child)])
    edge = ("base.py:Base.render:Method", "child.py:Child.__str__:Method")
    assert edge not in call_pairs(before.incremental)
    assert after.incremental_path_taken
    assert not after.diff.missing_edges
    assert not after.diff.stale_edges
    assert edge in call_pairs(after.incremental)


def test_text_uses_a_parameter_after_it_is_reassigned(tmp_path: Path) -> None:
    source = """\
class Item:
    def __repr__(self): return "item"

def render(value: Item):
    value = "ordinary text"
    return f"a {value}"
"""
    calls = call_pairs(build_python_graph(tmp_path, {"app.py": source}))
    assert ("app.py:render:Function", "app.py:Item.__repr__:Method") not in calls


def test_reading_str_as_a_value_does_not_shadow_its_builtin_call(tmp_path: Path) -> None:
    source = """\
from collections.abc import Iterable

class Item:
    def __repr__(self): return "item"

D = {"a": str}
Types = Iterable[str]

def default(kind=str):
    return kind

def render(value: Item):
    return str(value)
"""
    calls = call_pairs(build_python_graph(tmp_path, {"app.py": source}))
    assert ("app.py:render:Function", "app.py:Item.__repr__:Method") in calls
