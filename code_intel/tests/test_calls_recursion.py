"""A recursive call binds to the caller itself and must never fall through to fuzzy matching."""

from __future__ import annotations

from pathlib import Path

import pytest
from tree_sitter import Node as SyntaxNode

from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs
from pipeline import py_reaching
from pipeline._call_tracing import resolver_returns
from pipeline._call_tracing.resolver import _ClassResolver

TREE = "shop/tree.py"
FILES = "shop/files.py"


def test_recursive_call_does_not_link_a_same_named_function_elsewhere(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: "def walk(node):\n    for child in node.children:\n        walk(child)\n",
            FILES: "def walk(path):\n    return path\n",
        },
        dead_code=False,
    )
    targets = {t for _, t in call_pairs(graph)}
    assert f"{FILES}:walk:Function" not in targets


def test_recursion_keeps_its_exact_site(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {TREE: "def walk(node):\n    walk(node.left)\n"},
        dead_code=False,
    )
    edge = call_edge(graph, f"{TREE}:walk:Function", f"{TREE}:walk:Function")
    assert edge is not None
    assert edge.metadata["resolution_tier"] == "same_file"
    assert edge.metadata["call_line"] == 2


def test_ordinary_same_file_call_still_resolves(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: "def walk(node):\n    visit(node)\n    walk(node.left)\n\ndef visit(node):\n    return node\n",
            FILES: "def visit(path):\n    return path\n",
        },
        dead_code=False,
    )
    edge = call_edge(graph, f"{TREE}:walk:Function", f"{TREE}:visit:Function")
    assert edge is not None
    assert edge.confidence == 1.0
    assert edge.metadata["resolution_tier"] == "same_file"
    assert call_edge(graph, f"{TREE}:walk:Function", f"{FILES}:visit:Function") is None


@pytest.mark.parametrize(
    ("result", "expected", "recursive"),
    [
        ("walk(n - 1)", 0, True),
        ("[walk(n - 1) for item in (1,)][0]", 0, True),
        ("[walk for walk in [walk(n - 1)]][0]", 0, True),
        ("(lambda: walk(n - 1))()", 0, True),
        ("(lambda walk=walk(n - 1): walk)()", 0, True),
        ("[walk(n) for walk in (other,)][0]", 42, False),
        ("(lambda *, walk=other: walk(n))()", 42, False),
    ],
)
def test_nested_self_proof_respects_expression_scope(tmp_path: Path, result: str, expected: int, recursive: bool) -> None:
    source = f"def outer():\n    def other(n): return 42\n    def walk(n):\n        return {result} if n else 0\n    return walk\n"
    namespace = {}
    exec(compile(source, "fixture.py", "exec"), namespace)
    assert namespace["outer"]()(2) == expected
    graph = build_python_graph(tmp_path, {TREE: source}, dead_code=False)
    own = f"{TREE}:outer.walk:Function"
    edge = call_edge(graph, own, own)
    assert (edge is not None and edge.confidence == 1.0) is recursive


def test_nested_local_alias_records_its_recursive_call(tmp_path: Path) -> None:
    source = "def outer():\n    def walk(n):\n        saved = walk\n        return saved(n - 1) if n else 0\n    return walk\n"
    graph = build_python_graph(tmp_path, {TREE: source}, dead_code=False)
    own = f"{TREE}:outer.walk:Function"
    edge = call_edge(graph, own, own)
    assert edge is not None and edge.confidence == 1.0 and edge.metadata["call_line"] == 4


def test_nested_self_proof_respects_the_scope_of_a_same_named_import(tmp_path: Path) -> None:
    source = (
        "def imported_in_caller():\n"
        "    def walk(n):\n"
        "        from math import factorial as walk\n"
        "        return walk(n)\n"
        "    return walk\n"
        "def imported_before_definition():\n"
        "    from math import factorial as walk\n"
        "    def walk(n):\n"
        "        return walk(n - 1) if n else 0\n"
        "    return walk\n"
    )
    namespace = {}
    exec(compile(source, "fixture.py", "exec"), namespace)
    assert namespace["imported_in_caller"]()(3) == 6
    assert namespace["imported_before_definition"]()(3) == 0
    graph = build_python_graph(tmp_path, {TREE: source}, dead_code=False)
    imported = f"{TREE}:imported_in_caller.walk:Function"
    recursive = f"{TREE}:imported_before_definition.walk:Function"
    assert call_edge(graph, imported, imported) is None
    edge = call_edge(graph, recursive, recursive)
    assert edge is not None and edge.confidence == 1.0 and edge.metadata["call_line"] == 9


def test_nested_global_uses_the_module_binding_and_nonlocal_can_recurse(tmp_path: Path) -> None:
    source = (
        "def walk(n):\n"
        "    global walk\n"
        "    return walk(n - 1) if n else 42\n"
        "def module_name():\n"
        "    def walk(n):\n"
        "        global walk\n"
        "        return walk(n - 1) if n else 5\n"
        "    return walk\n"
        "def closure_name():\n"
        "    def walk(n):\n"
        "        nonlocal walk\n"
        "        return walk(n - 1) if n else 0\n"
        "    return walk\n"
    )
    namespace = {}
    exec(compile(source, "fixture.py", "exec"), namespace)
    assert namespace["module_name"]()(3) == 42
    assert namespace["closure_name"]()(3) == 0
    assert namespace["walk"](3) == 42
    graph = build_python_graph(tmp_path, {TREE: source}, dead_code=False)
    redirected = f"{TREE}:module_name.walk:Function"
    assert call_edge(graph, redirected, redirected) is None
    for name in ("walk", "closure_name.walk"):
        own = f"{TREE}:{name}:Function"
        edge = call_edge(graph, own, own)
        assert edge is not None and edge.confidence == 1.0


@pytest.mark.parametrize("nested", [False, True])
def test_recursive_decorator_does_not_rescan_previous_definitions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool) -> None:
    definition_scans = older_decorators = 0
    reading_definition = reading_reaching = False
    each_def, definitions = _ClassResolver._each_def_of, _ClassResolver._defs
    reaching, over = resolver_returns.reaching, py_reaching._Back._over

    class CountedDefinitions(dict[int, SyntaxNode]):
        def values(self):
            nonlocal definition_scans
            definition_scans += 1
            return super().values()

    def count_definitions(resolver, made, **options):
        nonlocal reading_definition
        reading_definition = made.name == "same"
        try:
            return each_def(resolver, made, **options)
        finally:
            reading_definition = False

    def counted(resolver, path):
        found = definitions(resolver, path)
        return CountedDefinitions(found) if reading_definition else found

    def count_reaching(*args, **kwargs):
        nonlocal reading_reaching
        reading_reaching = True
        try:
            return reaching(*args, **kwargs)
        finally:
            reading_reaching = False

    def count_older(walk, statement):
        nonlocal older_decorators
        if reading_reaching and statement.type == "decorated_definition":
            older_decorators += 1
        return over(walk, statement)

    monkeypatch.setattr(_ClassResolver, "_each_def_of", count_definitions)
    monkeypatch.setattr(_ClassResolver, "_defs", counted)
    monkeypatch.setattr(resolver_returns, "reaching", count_reaching)
    monkeypatch.setattr(py_reaching._Back, "_over", count_older)
    indent = "    " if nested else ""
    source = "def same(fn): return fn\n" + ("def outer():\n" if nested else "")
    source += "".join(f"{indent}@same\n{indent}def walk{n}(n): return walk{n}(n - 1) if n else 0\n" for n in range(40))
    graph = build_python_graph(tmp_path, {TREE: source}, dead_code=False)
    assert sum(src == dst for src, dst in call_pairs(graph)) == 40
    assert (definition_scans, older_decorators) == (1, 0)


def test_module_rebinding_is_not_certain_recursion(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: (
                "def walk(n):\n"
                "    return walk(n - 1) if n else 0\n"
                "saved = walk\n"
                "walk = lambda n: 42\n"
                "def scan(n):\n"
                "    return scan(n - 1) if n else 0\n"
                "kept = scan\n"
                "def replacement(n):\n"
                "    return 42\n"
                "scan = replacement\n"
                "def changed(n):\n"
                "    return changed(n - 1) if n else 0\n"
                "def install():\n"
                "    global changed\n"
                "    changed = replacement\n"
                "def replace(fn):\n"
                "    return replacement\n"
                "@replace\n"
                "def decorated(n):\n"
                "    return decorated(n - 1) if n else 0\n"
                "stable = None\n"
                "def stable(n):\n"
                "    return stable(n - 1) if n else 0\n"
                "stable: object\n"
                "alias = stable\n"
                "def other():\n"
                "    stable = replacement\n"
                "    return stable(1)\n"
            ),
        },
        dead_code=False,
    )
    for name in ("walk", "scan", "changed", "decorated"):
        target = f"{TREE}:{name}:Function"
        assert call_edge(graph, target, target) is None
    stable = f"{TREE}:stable:Function"
    assert call_edge(graph, stable, stable) is not None


def test_external_cache_keeps_module_and_nested_self_calls(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: (
                "from functools import lru_cache\n"
                "@lru_cache(maxsize=None)\n"
                "def walk(n):\n"
                "    return walk(n - 1) if n else 0\n"
                "def outer(n):\n"
                "    from functools import lru_cache as cached\n"
                "    @cached(maxsize=None)\n"
                "    def scan(n):\n"
                "        return scan(n - 1) if n else 1\n"
                "    return scan(n)\n"
            ),
        },
        dead_code=False,
    )
    for name, line in (("walk", 4), ("outer.scan", 9)):
        target = f"{TREE}:{name}:Function"
        edge = call_edge(graph, target, target)
        assert edge is not None
        assert edge.confidence == 1.0
        assert edge.metadata["call_line"] == line


def test_nested_self_call_uses_the_decorator_in_the_defining_scope(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: (
                "def decorate(fn):\n"
                "    return fn\n"
                "def replacement(n):\n"
                "    return 42\n"
                "def outer(n):\n"
                "    def decorate(fn):\n"
                "        return replacement\n"
                "    @decorate\n"
                "    def walk(n):\n"
                "        return walk(n - 1) if n else 0\n"
                "    return walk(n)\n"
            ),
        },
        dead_code=False,
    )
    caller = f"{TREE}:outer.walk:Function"
    assert call_edge(graph, caller, caller) is None


@pytest.mark.parametrize(
    "change",
    [
        "@(chosen := swap)\ndef marker(): pass",
        "def chosen(fn): return replacement",
        "class chosen:\n    def __new__(cls, fn): return replacement",
        "def marker(value=(chosen := swap)): pass",
        "class Marker((chosen := swap) and object): pass",
    ],
)
def test_a_later_decorator_reads_the_current_binding(tmp_path: Path, change: str) -> None:
    source = (
        "def same(fn): return fn\n"
        "def replacement(n): return 42\n"
        "def swap(fn): return replacement\n"
        "chosen = same\n"
        "@same\n"
        "def scan(n): return scan(n - 1) if n else 0\n"
        f"{change}\n"
        "@chosen\n"
        "def walk(n): return walk(n - 1) if n else 0\n"
    )
    namespace = {}
    exec(compile(source, "fixture.py", "exec"), namespace)
    assert namespace["scan"](3) == 0
    assert namespace["walk"](3) == 42
    graph = build_python_graph(tmp_path, {TREE: source}, dead_code=False)
    scan = f"{TREE}:scan:Function"
    walk = f"{TREE}:walk:Function"
    assert call_edge(graph, scan, scan) is not None
    assert call_edge(graph, walk, walk) is None


def test_builtin_property_is_not_a_bare_callable_but_a_shadow_can_be(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: (
                "@property\n"
                "def walk(n):\n"
                "    return walk(n - 1) if n else 0\n"
                "def outer():\n"
                "    def property(fn):\n"
                "        return fn\n"
                "    @property\n"
                "    def walk(n):\n"
                "        return walk(n - 1) if n else 0\n"
                "    return walk\n"
            ),
        },
        dead_code=False,
    )
    own = f"{TREE}:walk:Function"
    assert call_edge(graph, own, own) is None
    nested = f"{TREE}:outer.walk:Function"
    self_edge = call_edge(graph, nested, nested)
    assert self_edge is not None and self_edge.confidence == 1.0


def test_nested_decorator_does_not_guess_between_module_bindings(tmp_path: Path) -> None:
    patterns = (
        "last = same\nlast = swap\n",
        "last = swap\nlast = same\n",
        "if flag:\n    last = same\nelse:\n    last = swap\n",
        "try:\n    if flag:\n        raise ImportError\n    last = same\nexcept ImportError:\n    last = swap\n",
    )
    for i, pattern in enumerate(patterns):
        source = (
            "def same(fn):\n    return fn\n"
            "def replacement(n):\n    return 42\n"
            "def swap(fn):\n    return replacement\n" + pattern + "def outer():\n"
            "    @last\n"
            "    def walk(n):\n        return walk(n - 1) if n else 0\n"
            "    return walk\n"
        )
        native = {}
        for flag in (False, True):
            namespace = {}
            exec(compile(f"flag = {flag}\n{source}", "fixture.py", "exec"), namespace)
            native[flag] = namespace["outer"]()(2)
        expected = ({42}, {0}, {0, 42}, {0, 42})[i]
        assert set(native.values()) == expected

        graph = build_python_graph(tmp_path / str(i), {TREE: source}, dead_code=False)
        caller = f"{TREE}:outer.walk:Function"
        assert call_edge(graph, caller, caller) is None
        assert call_edge(graph, caller, f"{TREE}:replacement:Function") is None


def test_equivalent_cache_import_fallback_preserves_recursion(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            TREE: (
                "try:\n"
                "    from functools import cache\n"
                "except ImportError:\n"
                "    from functools import lru_cache\n"
                "    cache = lru_cache(None)\n"
                "def outer():\n"
                "    @cache\n"
                "    def walk(n):\n        return walk(n - 1) if n else 0\n"
                "    return walk\n"
            ),
        },
        dead_code=False,
    )
    target = f"{TREE}:outer.walk:Function"
    edge = call_edge(graph, target, target)
    assert edge is not None and edge.confidence == 1.0


def test_repeated_native_property_aliases_do_not_create_self_calls(tmp_path: Path) -> None:
    source = (
        "import builtins\n"
        "last = builtins.property\n"
        "last = builtins.property\n"
        "def outer():\n"
        "    @last\n"
        "    def walk(n):\n        return walk(n - 1) if n else 0\n"
        "    return walk\n"
    )
    namespace = {}
    exec(compile(source, "fixture.py", "exec"), namespace)
    descriptor = namespace["outer"]()
    with pytest.raises(TypeError):
        descriptor.fget(2)

    graph = build_python_graph(tmp_path, {TREE: source}, dead_code=False)
    target = f"{TREE}:outer.walk:Function"
    assert call_edge(graph, target, target) is None
