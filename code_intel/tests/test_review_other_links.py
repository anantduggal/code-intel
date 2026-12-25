"""A review knows who renders a component, who uses a hook and who hands a function on, not only who calls."""

from __future__ import annotations

import pytest

from code_intel.constants import EdgeType
from code_intel.review import graph_tools
from code_intel.review.checks import OTHER_USES, REACHES, REF_EDGES
from code_intel.review.engine import review
from code_intel.review.reach import reach_context
from code_intel.review.render import render_text

PAGE = 'import {{ {name} }} from "./shop";\n\nexport function Page() {{\n  {use}\n}}\n'


@pytest.mark.parametrize(
    ("name", "shop", "changed", "use"),
    [
        (
            "Row",
            "export function Row({ name }: { name: string }) {\n  return <li>{name}</li>;\n}\n",
            ("<li>{name}</li>", "<b>{name}</b>"),
            'return <Row name="a" />;',
        ),
        ("useCart", "export function useCart() {\n  return ['a'];\n}\n", ("['a']", "['b']"), "return <b>{useCart()[0]}</b>;"),
        ("total", "export function total() {\n  return ['a'];\n}\n", ("['a']", "['b']"), "return <b>{total()[0]}</b>;"),
    ],
    ids=["a component", "a hook", "a function"],
)
def test_who_renders_a_component_or_uses_a_hook_is_a_caller(git_repo, name, shop, changed, use):
    repo = git_repo("shop")
    repo.write("shop.tsx", shop)
    repo.write("page.tsx", PAGE.format(name=name, use=use))
    repo.commit("a shop")
    repo.write("shop.tsx", shop.replace(*changed))
    repo.commit("another look")
    report = review(repo.path, "HEAD~1..HEAD")
    [symbol] = [c for c in report.changed if c.name == name]
    assert (symbol.callers, symbol.caller_files, symbol.callers_outside_diff) == (1, 1, 1)
    assert "Blast radius (changed symbols by callers):" in render_text(report)
    ix = report.context.hix
    for tool in (graph_tools.callers, graph_tools.context, graph_tools.impact):
        assert "page.tsx:Page:Component  (page.tsx:3)" in tool(ix, name), tool
    assert "export function Page()" in reach_context(report.context, 8_000)


def test_a_component_on_every_page_takes_no_function_its_mark_as_a_hub(git_repo):
    repo = git_repo("shop")
    shop = "export function Row() {\n  return <li>a</li>;\n}\n\nexport function total() {\n  return 1;\n}\n"
    repo.write("shop.tsx", shop)
    for n in range(12):
        use = "{total()}" if n < 6 else ""
        repo.write(
            f"page{n}.tsx", f'import {{ Row, total }} from "./shop";\n\nexport function Page{n}() {{\n  return <b><Row />{use}</b>;\n}}\n'
        )
    repo.commit("a shop")
    repo.write("shop.tsx", shop.replace("<li>a</li>", "<li>b</li>").replace("return 1", "return 2"))
    repo.commit("another look")
    report = review(repo.path, "HEAD~1..HEAD")
    assert {c.name: (c.callers, c.hub) for c in report.changed} == {"Row": (12, True), "total": (6, True)}
    assert report.context.hub_min == 6


def test_who_only_hands_a_function_on_is_no_caller(git_repo):
    """``get`` gives a coroutine from now on. Whether the pool or the table awaits it is not said at the place that hands it on."""
    repo = git_repo("shop")
    net = "def fetch():\n    return 1\n\n\ndef get():\n    return fetch()\n"
    repo.write("net.py", net)
    repo.write(
        "page.py", "from net import get\n\nTABLE = {'get': get}\n\n\nasync def page(name):\n    return await get(), await TABLE[name]()\n"
    )
    repo.write("jobs.py", "from net import get\n\n\ndef start(pool):\n    return pool.submit(get)\n")
    repo.commit("a shop")
    repo.write("net.py", net.replace("def fetch", "async def fetch"))
    repo.commit("fetch does not block")
    report = review(repo.path, "HEAD~1..HEAD")
    ix = report.context.hix
    [node] = ix.by_name["get"]
    assert {e.source_id for e in ix.callers(node.id)} == {"page.py:page:Function"}
    assert "jobs.py:start:Function" in {e.source_id for e in ix.used_by(node.id)}
    assert not report.findings


#: The edges by which no code uses other code, each with what it says instead.
NO_USE = {
    EdgeType.CONTAINS: "a folder holds a file",
    EdgeType.DEFINES: "a file or a class holds a definition",
    EdgeType.MEMBER_OF: "a symbol is in a group that was worked out",
    EdgeType.STEP_IN_PROCESS: "a step of a process that was worked out",
    EdgeType.COUPLED_WITH: "two files that change in the same commits",
    EdgeType.READS: "the value of a field, asked for by itself",
    EdgeType.WRITES: "the value of a field, asked for by itself",
}


def test_each_kind_of_edge_is_kept_by_a_review_or_named_here_as_no_use():
    """A new kind of edge that no list has would be dropped without a word, as RENDERS, USES_HOOK and REFERENCES were."""
    assert sorted([*REF_EDGES, *OTHER_USES, *NO_USE]) == sorted(EdgeType)
    assert graph_tools.REACHES == tuple(map(str, REACHES))
