"""A call reads the receiver that reaches that expression along each control-flow path."""

from pathlib import Path
from textwrap import indent

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import places_of, sure_places
from code_intel.tests.graph_fixture import build_python_graph

CLASSES = """\
class Cert:
    def raw(self):
        return self

    def next(self):
        return Other()

class Other:
    def raw(self):
        return self
"""

EXACT = 0.8


@pytest.mark.parametrize(
    ("body", "method", "expected"),
    [
        pytest.param(
            "if isinstance(value, Cert):\n    value = 3\n    return value.raw()  # target",
            "raw",
            {},
            id="nonreceiver-assignment-before-call",
        ),
        pytest.param(
            "replacement = Other()\nassert isinstance(value, Cert)\nvalue = replacement\nreturn value.raw()  # target",
            "raw",
            {"Other": EXACT},
            id="independent-alias-rebind",
        ),
        pytest.param(
            "if isinstance(value, Cert):\n    return\nelse:\n    if flag:\n        value = Other()\n    return value.raw()  # target",
            "raw",
            {"Other": EXACT},
            id="exclusion-path-joined-with-assignment",
        ),
        pytest.param(
            "match value:\n    case Cert():\n        value = value.raw()  # target",
            "raw",
            {"Cert": EXACT},
            id="match-class",
        ),
        pytest.param(
            "match value:\n    case Cert() as narrowed:\n        narrowed = narrowed.raw()  # target",
            "raw",
            {"Cert": EXACT},
            id="match-class-alias",
        ),
        pytest.param(
            "while isinstance(value, Cert):\n    value = value.next()  # target\n    break",
            "next",
            {"Cert": EXACT},
            id="while-guard",
        ),
        pytest.param(
            "if not isinstance(value, Cert):\n    return\nelse:\n    value = value.raw()  # target",
            "raw",
            {"Cert": EXACT},
            id="negated-guard-else",
        ),
        pytest.param(
            "assert isinstance(value, Cert)\nif flag:\n    value = Other()\nreturn value.raw()  # target",
            "raw",
            {"Cert": MAY_RUN, "Other": MAY_RUN},
            id="conditional-rebind",
        ),
        pytest.param(
            "assert isinstance(value, Cert)\nfor _ in items:\n    value = Other()\nreturn value.raw()  # target",
            "raw",
            {"Cert": MAY_RUN, "Other": MAY_RUN},
            id="loop-may-not-rebind",
        ),
        pytest.param(
            "assert isinstance(value, Cert)\ntry:\n    value = Other() if flag else value\n"
            "    raise ValueError()\nexcept ValueError:\n    return value.raw()  # target",
            "raw",
            {"Cert": MAY_RUN, "Other": MAY_RUN},
            id="reaching-exception-handler",
        ),
        pytest.param(
            "assert isinstance(value, Cert)\nwhile value:\n    if flag:\n        value = Other()\n"
            "        flag = False\n        continue\n    return value.raw()  # target",
            "raw",
            {"Cert": MAY_RUN, "Other": MAY_RUN},
            id="continue-reaches-next-iteration",
        ),
        pytest.param(
            "if isinstance(value, Cert):\n    while value:\n        value = value.next()  # target\n        break",
            "next",
            {"Cert": EXACT},
            id="outer-guard-inner-loop",
        ),
    ],
)
def test_checked_receiver_follows_each_reaching_assignment(tmp_path: Path, body: str, method: str, expected: dict[str, float]) -> None:
    code = f"{CLASSES}\n\ndef use(value, flag, items):\n{indent(body, '    ')}\n"
    site = next(index for index, line in enumerate(code.splitlines(), 1) if "# target" in line)
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    actual = {
        edge.target_id: confidence
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "app.py:use:Function" and edge.target_id.endswith(f".{method}:Method")
        for line, _column, confidence in sure_places(edge.confidence, places_of(edge.metadata))
        if line == site
    }
    assert actual == {f"app.py:{owner}.{method}:Method": confidence for owner, confidence in expected.items()}


@pytest.mark.parametrize(
    ("replacement", "body", "expected"),
    [
        pytest.param(
            "replacement: Other",
            "if isinstance(value, Cert):\n    if replacement:\n        value = replacement\n    value.raw()",
            {"Cert": MAY_RUN, "Other": MAY_RUN},
            id="assignment-from-typed-name",
        ),
        pytest.param(
            "replacement",
            "if isinstance(value, Cert):\n    if replacement:\n        value = replacement\n    value.raw()",
            {"Cert": MAY_RUN, "Other": MAY_RUN, "Third": MAY_RUN},
            id="assignment-from-untyped-name",
        ),
        pytest.param(
            "replacement: Cert | Other | Third",
            "if isinstance(value, Cert):\n    return\nvalue = replacement\nif isinstance(value, Other):\n    return\nvalue.raw()",
            {"Cert": MAY_RUN, "Third": MAY_RUN},
            id="older-exclusion-is-for-the-previous-value",
        ),
        pytest.param(
            "replacement: Other",
            "match value:\n    case Cert() if (value := replacement):\n        value.raw()",
            {"Other": EXACT},
            id="match-guard-assigns-a-new-value",
        ),
    ],
)
def test_new_value_after_type_check(tmp_path: Path, replacement: str, body: str, expected: dict[str, float]) -> None:
    third = "class Third:\n    def raw(self):\n        return self\n"
    code = f"{CLASSES}\n{third}\ndef use(value: Cert | Other | Third, {replacement}):\n{indent(body, '    ')}\n"
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    actual = {
        edge.target_id: edge.confidence
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id.endswith(".raw:Method")
    }
    assert actual == {f"app.py:{owner}.raw:Method": confidence for owner, confidence in expected.items()}


@pytest.mark.parametrize(
    "branch",
    ["if isinstance(node, Root):", "if isinstance(node, Leaf):\n        return\n    else:"],
)
def test_checked_step_with_unknown_result_keeps_a_possible_receiver(tmp_path: Path, branch: str) -> None:
    code = f"""\
class Root:
    def hop(self, value):
        return value

    def visit(self):
        pass

class Leaf:
    def visit(self):
        pass

def use(value):
    node = Root()
    {branch}
        node = node.hop(value)
        node.visit()
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    assert {
        (edge.target_id, edge.confidence)
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id.endswith(".visit:Method")
    } == {("app.py:Root.visit:Method", MAY_RUN)}


@pytest.mark.parametrize(("start", "owners"), [("Cert()", {"Cert"}), ("Cert() if flag else Other()", {"Cert", "Other"})])
def test_checked_assignment_from_untyped_call_keeps_possible_receivers(
    tmp_path: Path,
    start: str,
    owners: set[str],
) -> None:
    code = f"""{CLASSES}
def same(value):
    return value

def use(flag):
    value = {start}
    if isinstance(value, Cert):
        value = same(value)
        value.raw()
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    assert {
        (edge.target_id, edge.confidence)
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id.endswith(".raw:Method")
    } == {(f"app.py:{owner}.raw:Method", MAY_RUN) for owner in owners}


def test_check_in_closure_names_its_local_class_and_inherited_method(tmp_path: Path) -> None:
    code = """\
from kinds import Context, Other

def outer(receiver):
    class Local(Context):
        pass

    class Another(Context):
        def invoke(self):
            pass

    def use(value):
        assert isinstance(value, Local)
        value.invoke()

    def either(value):
        if isinstance(value, (Local, Other)):
            value.invoke()

    def ruled_out(value):
        if isinstance(value, (Local, Another)):
            return
        value.invoke()

    use(receiver)
"""
    kinds = """\
class Context:
    def invoke(self):
        pass

class Other:
    def invoke(self):
        pass
"""
    graph = build_python_graph(tmp_path, {"app.py": code, "kinds.py": kinds}, dead_code=False)
    actual = {
        (edge.source_id.split(":")[1], edge.target_id.split(":")[1], edge.confidence)
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.target_id.endswith(".invoke:Method")
    }
    assert ("outer.use", "Context.invoke", EXACT) in actual
    assert {owner for source, owner, _ in actual if source == "outer.either"} == {"Context.invoke", "Other.invoke"}
    assert {owner for source, owner, _ in actual if source == "outer.ruled_out"} == {"Context.invoke", "Other.invoke"}


@pytest.mark.parametrize("tested", ["BOTH", "kind", "HasRaw", "Hashable", "(Cert, Hashable)"])
def test_check_with_an_unresolved_class_preserves_the_ordinary_callers(tmp_path: Path, tested: str) -> None:
    code = f"""\
from collections.abc import Hashable
from typing import Protocol, runtime_checkable

{CLASSES}
BOTH = (Cert, Other)

@runtime_checkable
class HasRaw(Protocol):
    def raw(self): ...

def use(value: Cert | Other, kind):
    if isinstance(value, {tested}):
        value.raw()
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    expected = {("app.py:Cert.raw:Method", MAY_RUN), ("app.py:Other.raw:Method", MAY_RUN)}
    if tested == "HasRaw":
        expected.add(("app.py:HasRaw.raw:Method", MAY_RUN))
    assert {
        (edge.target_id, edge.confidence)
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id.endswith(".raw:Method")
    } == expected


def test_protocol_check_keeps_the_confidence_of_a_sole_declaration(tmp_path: Path) -> None:
    code = """\
from typing import Protocol, runtime_checkable

@runtime_checkable
class HasTasks(Protocol):
    tasks: list

    def items(self): ...

def load(value):
    if isinstance(value, HasTasks):
        return value.tasks

def items(value):
    if isinstance(value, HasTasks):
        return value.items()
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    assert {(edge.target_id, edge.confidence) for edge in graph.get_edges(EdgeType.READS, "app.py:load:Function")} == {
        ("app.py:HasTasks.tasks:Field", 1.0)
    }
    assert {
        (edge.target_id, edge.confidence)
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:items:Function")
        if edge.target_id.endswith(".items:Method")
    } == {("app.py:HasTasks.items:Method", EXACT)}


def test_unknown_exclusion_keeps_the_confidence_of_the_remaining_type(tmp_path: Path) -> None:
    code = f"""{CLASSES}
def use(value: Cert | Other, other_kind):
    if isinstance(value, (Other, other_kind)):
        return
    value.raw()
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    assert {
        (edge.target_id, edge.confidence)
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id.endswith(".raw:Method")
    } == {("app.py:Cert.raw:Method", EXACT)}


def test_unknown_elif_does_not_restore_the_class_ruled_out_by_if(tmp_path: Path) -> None:
    code = f"""from collections.abc import Mapping
{CLASSES}
def use(value: Cert | Mapping):
    if isinstance(value, Cert):
        return value.raw()
    elif isinstance(value, Mapping):
        return value.raw()
"""
    line = code.splitlines().index("    elif isinstance(value, Mapping):") + 2
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    assert all(
        at != line
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id == "app.py:Cert.raw:Method"
        for at, _, _ in sure_places(edge.confidence, places_of(edge.metadata))
    )


def test_caught_exception_does_not_reuse_a_sibling_handlers_value(tmp_path: Path) -> None:
    code = """\
import socket

class Failed(Exception):
    def __str__(self):
        return "failed"

def use(owner, work):
    try:
        work()
    except Failed as error:
        owner.saved = error
    except socket.error as error:
        return str(error)
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    assert all(edge.target_id != "app.py:Failed.__str__:Method" for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function"))


@pytest.mark.parametrize(
    ("owner", "annotation", "expected"),
    [
        ("self", ": Cert | Other | Third", {"Cert": MAY_RUN, "Other": MAY_RUN, "Third": MAY_RUN}),
        ("other", ": Cert | Other | Third", {"Cert": MAY_RUN, "Other": MAY_RUN, "Third": MAY_RUN}),
        ("self", "", {"Other": EXACT}),
        ("other", "", {}),
    ],
)
def test_checked_attribute_keeps_the_ordinary_receiver_analysis(
    tmp_path: Path,
    owner: str,
    annotation: str,
    expected: dict[str, float],
) -> None:
    argument = "self" if owner == "self" else "other: Holder"
    method = f"""\
def use({argument}, replacement: Other, flag):
    if isinstance({owner}.value, Cert):
        if flag:
            {owner}.value = replacement
        {owner}.value.raw()
"""
    code = f"""{CLASSES}
class Third:
    def raw(self):
        return self

class Holder:
    def __init__(self, value{annotation}):
        self.value = value
"""
    code += indent(method, "    ") if owner == "self" else method
    caller = "Holder.use:Method" if owner == "self" else "use:Function"
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    actual = {
        edge.target_id: edge.confidence
        for edge in graph.get_edges(EdgeType.CALLS, f"app.py:{caller}")
        if edge.target_id.endswith(".raw:Method")
    }
    assert actual == {f"app.py:{owner}.raw:Method": confidence for owner, confidence in expected.items()}


@pytest.mark.parametrize(
    "assignment",
    [
        "value, _ = pair()",
        "for value in items:\n    pass",
        "with manager as value:\n    pass",
        "value += replacement",
    ],
    ids=["unpack-call", "for-target", "with-target", "augmented-assignment"],
)
def test_checked_name_retains_an_unknown_reaching_assignment(tmp_path: Path, assignment: str) -> None:
    code = f"""{CLASSES}
class Third:
    def raw(self):
        return self

def use(value: Cert | Other | Third, replacement: Other, pair, items, manager, flag):
    if isinstance(value, Cert):
        if flag:
{indent(assignment, "            ")}
        value.raw()
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    actual = {
        edge.target_id: edge.confidence
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id.endswith(".raw:Method")
    }
    assert actual == {f"app.py:{owner}.raw:Method": MAY_RUN for owner in ("Cert", "Other", "Third")}


@pytest.mark.parametrize("count", [20, 40])
def test_checked_loop_analyzes_each_assignment_a_bounded_number_of_times(tmp_path: Path, monkeypatch, count: int) -> None:
    from pipeline import call_tracer
    from pipeline._call_tracing import bindings, callee_syntax, scope_syntax

    real = call_tracer.reaching
    checked_reads = 0

    def reaching(*args, **kwargs):
        nonlocal checked_reads
        if kwargs.get("narrow_at") is not None:
            checked_reads += 1
            assert checked_reads <= count * (count + 1), "revisited a reaching assignment"
        return real(*args, **kwargs)

    monkeypatch.setattr(bindings, "reaching", reaching)
    monkeypatch.setattr(callee_syntax, "reaching", reaching)
    monkeypatch.setattr(scope_syntax, "reaching", reaching)
    branches = "\n".join(f"        if selector == {i}:\n            value = value.go()" for i in range(count))
    code = f"""\
class Cursor:
    def go(self) -> "Cursor":
        return self

def use(value, selector):
    while isinstance(value, Cursor):
{branches}
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    sites = {
        (line, confidence)
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id == "app.py:Cursor.go:Method"
        for line, _, confidence in sure_places(edge.confidence, places_of(edge.metadata))
    }
    assert len(sites) == count
    assert {confidence for _, confidence in sites} == {EXACT}


def test_shared_reaching_assignments_keep_the_order_of_receiver_updates(tmp_path: Path) -> None:
    code = """\
class First:
    def next(self):
        return Middle()

class Middle:
    def left(self):
        return Left()

    def right(self):
        return Right()

class Left:
    def finish(self):
        pass

class Right:
    def finish(self):
        pass

def use(value, flag):
    if isinstance(value, First):
        value = value.next()
        if flag:
            value = value.left()
        else:
            value = value.right()
        return value.finish()
"""
    graph = build_python_graph(tmp_path, {"app.py": code}, dead_code=False)
    assert {
        (edge.target_id, edge.confidence)
        for edge in graph.get_edges(EdgeType.CALLS, "app.py:use:Function")
        if edge.target_id.endswith(".finish:Method")
    } == {("app.py:Left.finish:Method", MAY_RUN), ("app.py:Right.finish:Method", MAY_RUN)}
