"""A call through a local alias resolves to what the alias names.

The alias may name a method (``combine = Style.combine; combine()``) or a function (``_len = cell_len; _len(w)``,
``show = fmt; show(r)`` for a nested ``fmt``). A name bound once to a parameter or other value is not a function
alias, and a call through it is never matched by name. A call runs what the name can hold at that place: one value is
certain, several are not.
"""

from __future__ import annotations

import symtable
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN
from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs
from pipeline.call_tracer import _collect_local_bindings
from pipeline.parser import parse_tree

STYLE = "class Style:\n    @classmethod\n    def combine(cls, styles):\n        return styles\n"
CONSOLE = "class Console:\n    def get_style(self, name):\n        return name\n"


def test_alias_of_a_classmethod_on_an_imported_class(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/style.py": STYLE,
            "shop/report.py": (
                "from shop.style import Style\n"
                "\n\n"
                "def render(rows):\n"
                "    combine = Style.combine\n"
                "    return [combine(row) for row in rows]\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/report.py:render:Function", "shop/style.py:Style.combine:Method")
    assert edge is not None
    assert edge.metadata["via_alias"] == "combine"
    assert edge.confidence == 1.0


#: What a variable is given, and what a call through it runs, with no checker.
ON_AN_OBJECT = {
    "Console().get_style": {"Console.get_style"},
    "make().get_style": {"Console.get_style", "Wide.get_style"},
    "shop.console.get_style": {"Console.get_style", "Wide.get_style"},
    "(shop.console if rows else rows).get_style": {"Console.get_style", "Wide.get_style"},  # as the call without the variable
}


@pytest.mark.parametrize("given", ON_AN_OBJECT)
def test_a_variable_holds_a_method_of_whatever_object(tmp_path: Path, given: str) -> None:
    console = (
        "class Console:\n    def get_style(self): ...\n\n\nclass Wide(Console):\n    def get_style(self): ...\n\n\n"
        "class Shop:\n    console: Console\n\n\ndef make() -> Console: ...\n"
    )
    report = f"from shop.console import Console, Shop, make\n\n\ndef render(shop: Shop, rows):\n    style = {given}\n    return style()\n"
    graph = build_python_graph(tmp_path, {"shop/console.py": console, "shop/report.py": report}, dead_code=False)
    ran = {to.split(":")[1] for by, to in call_pairs(graph) if by == "shop/report.py:render:Function"}
    assert ran - {"Console", "make"} == ON_AN_OBJECT[given]


def test_alias_of_a_self_method(tmp_path: Path) -> None:
    # Aliases of methods on annotated parameters (``console: Console``) resolve once receiver
    # typing covers annotated parameters; the alias mechanism itself is exercised here via self.
    graph = build_python_graph(
        tmp_path,
        {
            "shop/console.py": (
                "class Console:\n"
                "    def get_style(self, name):\n"
                "        return name\n"
                "\n"
                "    def render(self, names):\n"
                "        get_style = self.get_style\n"
                "        return [get_style(n) for n in names]\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/console.py:Console.render:Method", "shop/console.py:Console.get_style:Method")
    assert edge is not None
    assert edge.metadata["via_alias"] == "get_style"


def test_a_reassigned_name_is_not_treated_as_an_alias(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/console.py": CONSOLE,
            "shop/tree.py": (
                "from shop.console import Console\n"
                "\n\n"
                "def draw(console: Console, other):\n"
                "    get_style = console.get_style\n"
                "    get_style = other\n"
                "    return get_style('bold')\n"
            ),
        },
        dead_code=False,
    )
    assert "shop/console.py:Console.get_style:Method" not in {t for _, t in call_pairs(graph)}


def test_alias_of_an_attribute_on_an_untyped_local_creates_no_edge(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/text.py": "class Text:\n    def append_text(self, other):\n        return other\n",
            "shop/render.py": (
                "def render(parts):\n"
                "    out = []\n"
                "    append_text = out.append\n"
                "    for part in parts:\n"
                "        append_text(part)\n"
                "    return out\n"
            ),
        },
        dead_code=False,
    )
    assert "shop/text.py:Text.append_text:Method" not in {t for _, t in call_pairs(graph)}


def test_alias_of_an_imported_function(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/cells.py": "def cell_len(text):\n    return len(text)\n",
            "shop/wrap.py": (
                "from shop.cells import cell_len\n\n\ndef measure(words):\n    _len = cell_len\n    return [_len(word) for word in words]\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/wrap.py:measure:Function", "shop/cells.py:cell_len:Function")
    assert edge is not None
    assert edge.metadata["via_alias"] == "_len"


def test_alias_of_a_nested_def(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/report.py": (
                "def render(rows):\n    def fmt(row):\n        return str(row)\n\n    show = fmt\n    return [show(row) for row in rows]\n"
            ),
        },
        dead_code=False,
    )
    assert call_edge(graph, "shop/report.py:render:Function", "shop/report.py:render.fmt:Function") is not None


def test_a_name_bound_to_a_parameter_is_not_matched_by_name(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/hooks.py": "def callback(row):\n    return row\n",
            "shop/report.py": "def apply(callback, rows):\n    f = callback\n    return [f(row) for row in rows]\n",
        },
        dead_code=False,
    )
    assert not [p for p in call_pairs(graph) if p[0] == "shop/report.py:apply:Function"]


def test_a_name_rebound_in_a_branch_may_call_either_value(tmp_path: Path) -> None:
    # ``append = emit`` then ``if wrap: append = boxed``: a call through ``append`` runs one or the other
    graph = build_python_graph(
        tmp_path,
        {
            "shop/report.py": (
                "def emit(row):\n    return row\n\n\n"
                "def render(rows, wrap):\n"
                "    append = emit\n"
                "    if wrap:\n"
                "        def boxed(row):\n            return [row]\n\n"
                "        append = boxed\n"
                "    return [append(row) for row in rows]\n"
            ),
        },
        dead_code=False,
    )
    callees = {t for s, t in call_pairs(graph) if s == "shop/report.py:render:Function"}
    assert {"shop/report.py:emit:Function", "shop/report.py:render.boxed:Function"} <= callees


def test_a_later_binding_in_the_same_block_replaces_the_earlier(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/report.py": (
                "def emit(row):\n    return row\n\n\n"
                "def keep(row):\n    return row\n\n\n"
                "def render(rows):\n    show = emit\n    show = keep\n    return [show(row) for row in rows]\n"
            ),
        },
        dead_code=False,
    )
    callees = {t for s, t in call_pairs(graph) if s == "shop/report.py:render:Function"}
    assert "shop/report.py:keep:Function" in callees
    assert "shop/report.py:emit:Function" not in callees


#: The body of ``def f(c, xs)`` (or all of it) -> which plain names each of its calls ``g(n)`` may run: one alone is certain, but for "?".
HOLDS = {
    "one after the other": ("g = net\ng(1)\ng = tax\ng(2)", {1: "net", 2: "tax"}),
    "read and bound in one line": ("g = net\ng = pick(g(1)) and tax\ng(2)", {1: "net", 2: "tax?"}),
    "a branch before it": ("g = net\nif c:\n    g = tax\ng(1)", {1: "net tax"}),
    "a branch behind it": ("g = net\ng(1)\nif c:\n    g = tax\n    g(2)", {1: "net", 2: "tax"}),
    "each branch has its own": ("if c:\n    g = net\n    g(1)\nelse:\n    g = tax\n    g(2)\ng(3)", {1: "net", 2: "tax", 3: "net tax"}),
    "elif": ("if c:\n    g = net\nelif xs:\n    g = tax\n    g(1)\nelse:\n    g = fee\n    g(2)", {1: "tax", 2: "fee"}),
    "a condition is read before its branch": ("g = net\nif g(1):\n    g = tax", {1: "net"}),
    "a loop comes round again": ("g = net\nfor x in xs:\n    g(1)\n    g = tax\ng(2)", {1: "net tax", 2: "net tax"}),
    "a loop that binds first": ("g = net\nfor x in xs:\n    g = tax\n    g(1)", {1: "tax"}),
    "a loop around a branch": ("g = net\nwhile c:\n    if xs:\n        g(1)\n    else:\n        g = tax", {1: "net tax"}),
    "the else of a loop": ("g = net\nfor x in xs:\n    g = tax\nelse:\n    g(1)", {1: "net tax"}),
    "except and finally": (
        "g = net\ntry:\n    g = tax\nexcept ValueError:\n    g(1)\n    g = fee\nexcept KeyError:\n    g(2)\nfinally:\n    g(3)",
        {1: "net tax fee", 2: "net tax fee", 3: "net tax fee"},
    ),
    "match": ("g = net\nmatch c:\n    case 1:\n        g = tax\n    case 2:\n        g(1)\ng(2)", {1: "net tax", 2: "net tax"}),
    "a function inside runs later": ("g = net\ndef h():\n    return g(1)\ng = tax\nh()", {1: "net tax"}),
    "a lambda runs later": ("g = net\nh = lambda: g(1)\nif c:\n    g = tax\nh()", {1: "net tax"}),
    "a comprehension runs now": ("g = net\nys = [g(1) for x in xs]\ng = tax", {1: "net"}),
    "a generator runs later": ("g = net\nys = (g(1) for x in xs)\ng = tax\nreturn list(ys)", {1: "net tax"}),
    "a generator with one binding": ("g = net\nreturn sum(g(1) for x in xs)", {1: "net"}),
    "a default value is read now": ("g = net\ndef h(x=g(1)):\n    return x\ng = tax", {1: "net"}),
    "an inner function runs between two bindings": ("def h():\n    return g(1)\ng = net\nh()\ng = tax\nh()", {1: "net tax"}),
    "a round ends early": ("g = net\nfor x in xs:\n    g(1)\n    g = tax\n    if x:\n        continue\n    g = net", {1: "net tax"}),
    "a loop ends early": ("g = net\nfor x in xs:\n    g = tax\n    if x:\n        break\n    g = fee\ng(1)", {1: "net tax fee"}),
    "an error between two bindings": ("g = net\ntry:\n    g = tax\n    c()\n    g = fee\nexcept ValueError:\n    g(1)", {1: "net tax fee"}),
    "a with that keeps an error": ("g = net\nwith c:\n    g = tax\n    xs()\n    g = net\ng(1)", {1: "net tax"}),
    "a while reads its condition again": ("g = net\nwhile g(1):\n    g = tax", {1: "net tax"}),
    "another function takes the name over": ("g = net\ndef h():\n    nonlocal g\n    g = tax\nh()\ng(1)", {1: "net?"}),
    "an import takes the name over": ("g = net\nif c:\n    from shop.other import fee as g\ng(1)", {1: "net?"}),
    "bound twice to the same": ("g = net\nif c:\n    g = net\ng(1)", {1: "net"}),
    "a parameter that is filled in": (
        "def f(c, xs, g=None):\n    if g is None:\n        g = net\n        g(1)\n    g(2)",
        {1: "net", 2: "net?"},
    ),
    "a parameter before it is replaced": ("def f(c, xs, g):\n    y = g(1)\n    g = tax\n    return y + g(2)", {2: "tax"}),
    "a parameter in a function inside": (
        "def f(c, xs, *, g=None):\n    g = g or net\n    if c:\n        g = tax\n    return lambda: g(1)",
        {1: "net tax"},
    ),
    "all arguments": ("def f(c, *g):\n    if c:\n        g = net\n    g(1)", {1: "net?"}),
    "two targets": ("g = net\ng, n = tax, 2\ng(1)", {1: "tax"}),
    "two targets from one value": ("g = net\ng, n = xs\ng(1)", {}),
    "two targets change places": ("g = net\nn = tax\ng, n = n, g\ng(1)\nn(2)", {}),  # what another variable holds is not followed
    "one of two": ("g = net if c else tax\ng(1)", {1: "net tax"}),
    "it or another": ("g = net\ng = tax if c else g\ng(1)", {1: "net tax"}),
    "it keeps what it was": ("g = net\ng = g if c else pick\ng(1)", {1: "net pick"}),
    "it is put into something": ("g = net\ng = pick(g)\ng(1)", {}),
    "it decides": ("g = net\ng = tax if g else fee\ng(1)", {1: "tax fee"}),
    "two names at once": ("g = h = net\ng(1)", {1: "net"}),
    "given in a default value": ("g = net\ndef h(x=(g := tax)): pass\ng(1)", {1: "net tax"}),
    "given in the default value of a lambda": ("g = net\nh = lambda x=(g := tax): x\ng(1)", {1: "net tax"}),
    "given among the bases": ("g = net\nclass K((g := tax)): pass\ng(1)", {1: "net tax"}),
    "given in a condition": ("if g := net if c else tax:\n    g(1)", {1: "net tax"}),
    "given in a condition of a condition": ("if g := net if c else tax if xs else fee:\n    g(1)", {1: "net tax fee"}),
    "given in brackets and then a condition": ("y = (g := net) if c else tax\ng(1)", {1: "net"}),  # without c it is not bound
    "given with or": ("while g := net or tax:\n    g(1)", {1: "net tax"}),
    "given inside a function": ("g = net\ndef h(): (g := tax)\ng(1)", {1: "net"}),
    "a loop gives it": ("g = net\nfor g in xs:\n    g(1)\ng(2)", {2: "net?"}),
    "a loop reads it first": ("g = net\nfor g in g(1):\n    pass", {1: "net"}),
    "a with gives it": ("g = net\nwith c as (y, g):\n    g(1)", {}),
    "a with that reads it behind": ("g = net\nwith c as g, g(1) as y:\n    pass", {1: "net?"}),
    "an error has the name": ("g = net\ntry:\n    c()\nexcept ValueError as g:\n    g(1)\ng(2)", {2: "net?"}),
    "except is read after the body": ("g = net\ntry:\n    g = tax\n    c()\nexcept g(1):\n    pass", {1: "net tax"}),
    "a pattern gives it": ("g = net\nmatch c:\n    case [1, g]:\n        g(1)\n    case {'a': _, **g}:\n        g(2)\ng(3)", {3: "net?"}),
    "given on the way": ("g = net\npick((g := c), g(1))\ng(2)", {1: "net?", 2: "net?"}),
    "given in a comprehension": ("g = net\npick([g := x for x in xs])\ng(1)", {1: "net?"}),
    "a comprehension has its own": ("g = net\npick([g(1) for g in xs])\ng(2)", {2: "net"}),
    "a comprehension reads its first list outside": ("g = net\npick([g for g in g(1)])", {1: "net"}),
    "a lambda has its own": ("g = net\npick(lambda g: g(1))\npick(lambda x=g(2): x)", {2: "net"}),
    "a function in a comprehension that has its own": ("g = net\npick([lambda: g(1) for g in xs])", {}),
    "a class body has its own": (
        "g = net\nclass K:\n    g = tax\n    g(1)\n    def m(self):\n        return g(2)\ng(3)",
        {2: "net", 3: "net"},
    ),
    "only declared": ("g: object\nif c:\n    g = net\nelse:\n    g = tax\ng(1)", {1: "net tax"}),
    "deleted": ("g = net\ndel g\nif c:\n    g = tax\ng(1)", {1: "net tax"}),
}


def _indented(text: str) -> str:
    return "".join(f"    {line}\n" for line in text.split("\n"))


def _held(tmp_path: Path, bodies: Iterable[str]) -> list[dict[int, str]]:
    """What each call ``g(n)`` of each body runs through the variable, as ``HOLDS`` writes it. One build, a file for each body."""
    names = "".join(f"def {name}(x):\n    return x\n\n\n" for name in ("net", "tax", "fee", "pick"))
    texts = [names + (body if body.startswith("def f(") else f"def f(c, xs):\n{_indented(body)}") for body in bodies]
    graph = build_python_graph(tmp_path, {f"shop/rate{n}.py": text for n, text in enumerate(texts)}, dead_code=False)
    found: list[dict[int, dict[str, float]]] = [{} for _ in texts]
    for edge in graph.iter_edges():
        meta = edge.metadata or {}
        if edge.type == "CALLS" and meta.get("via_alias") == "g":
            n = int(edge.source_id.partition(":")[0].removeprefix("shop/rate").removesuffix(".py"))
            line, column = meta["call_at"]
            call = int(texts[n].split("\n")[line - 1][column:].removeprefix("g(")[0])
            found[n].setdefault(call, {})[edge.target_id.removeprefix(f"shop/rate{n}.py:").split(":")[0]] = edge.confidence
    assert {c for calls in found for links in calls.values() for c in links.values()} <= {1.0, MAY_RUN}
    return [
        {n: " ".join(sorted(name + ("?" if sure == MAY_RUN and len(links) == 1 else "") for name, sure in links.items())) for n, links in calls.items()}
        for calls in found
    ]


def test_a_call_runs_what_the_name_can_hold_there(tmp_path: Path) -> None:
    held = _held(tmp_path, [body for body, _ in HOLDS.values()])
    wanted = {shape: {n: " ".join(sorted(names.split())) for n, names in runs.items()} for shape, (_, runs) in HOLDS.items()}
    assert dict(zip(HOLDS, held, strict=True)) == wanted


#: Everything that binds a name (Python reference, 4.2.1 and the statements it names) -> whether whoever passes it has the new value.
BINDS = {
    "g = c": True,
    "y = g = c": True,
    "g: object = c": True,
    "g += c": True,
    "(y, [g, *z]) = c": True,
    "y, *g = c": True,
    "pick(g := c)": False,
    "pick([g := x for x in xs])": False,
    "pick([[(g := x) for x in y] for y in xs])": False,
    "for g in xs: pass": False,
    "for y, (*g, z) in xs: pass": False,
    "with c as g: pass": False,  # its block may bind it again
    "with (c as y, c as (z, *g)): pass": False,
    "try: pass\nexcept ValueError as g: pass": False,
    "try: pass\nexcept* ValueError as g: pass": False,
    "def g(): pass": True,
    "@pick\ndef g(): pass": True,
    "class g: pass": True,
    "import g": True,
    "import g.net": True,
    "import shop.net as g": True,
    "from shop import g": True,
    "from shop import (net as y, tax as g)": True,
    "type g = int": True,
    "type g[T] = list[T]": True,
    "del g": True,
    "del (y, g)": True,
    "del [y, g], z": True,
} | {
    f"match c:\n    case {pattern}: pass": False
    for pattern in ("g", "1 as g", "(1 | 2) as g", "[y, g]", "y, g", "[y, *g]", "{'a': g}", "{'a': 1, **g}", "int(g)", "pick(a=g)", "[pick(a=1) as g, 2]")
}  # fmt: skip
#: What only looks like it.
BINDS_NOT = (
    "g.net = c", "g[0] = c", "y = g", "g: object", "del g.net", "for g.net in xs: pass", "with c as g.net: pass", "pick(g=c)", "import shop.g as y",
    "pick([y for g in xs])", "pick(lambda g: g)", "def h(g): pass", "def h(): g = c", "class K: g = c", "match c:\n    case g(): pass",
    "match c:\n    case g.net: pass", "match c:\n    case pick(g=1): pass", "match c:\n    case y if g: pass",
)  # fmt: skip


def test_whatever_binds_the_name_is_seen(tmp_path: Path) -> None:
    held = _held(tmp_path, [f"g = net\ng(1)\n{form}\ng(2)" for form in BINDS])
    assert dict(zip(BINDS, held, strict=True)) == {form: {1: "net"} if new else {1: "net", 2: "net?"} for form, new in BINDS.items()}


def test_what_does_not_bind_the_name_changes_nothing(tmp_path: Path) -> None:
    held = _held(tmp_path, [f"g = net\n{form}\ng(2)" for form in BINDS_NOT])
    assert dict(zip(BINDS_NOT, held, strict=True)) == {form: {2: "net"} for form in BINDS_NOT}


#: Python 3.12 lists the names of a comprehension among the function's, and 3.11 has no ``type``.
COMPILED = [f for f in (*BINDS, *BINDS_NOT) if f != "pick([y for g in xs])" and (sys.version_info >= (3, 12) or not f.startswith("type "))]


def test_a_function_s_own_names_are_those_that_python_s_compiler_finds() -> None:
    def compiled(text: str) -> bool:
        (table,) = symtable.symtable(text, "rate.py", "exec").get_children()
        return "g" in table.get_identifiers() and table.lookup("g").is_local()

    def ours(text: str) -> bool:
        names, imports = _collect_local_bindings(parse_tree(text.encode()).root_node.named_children[0])
        return "g" in names | imports

    texts = [f"def f(c, xs):\n{_indented(form)}" for form in COMPILED]
    assert [text for text in texts if ours(text) != compiled(text)] == []
