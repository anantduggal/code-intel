"""What a promise or a list hands to a callback has its type there, and what the callback gives back has one, too."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import places_of
from code_intel.tests.graph_fixture import build_graph

SHOP = """export class Item { sell() {} }
export class Shop { item = new Item(); save() {} }
export async function load() { return new Shop() }
export function all(): Shop[] { return [] }
"""


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("load().then((s) => s.save())", {"save"}),
        ("load().then(({ item }) => item.sell())", {"sell"}),
        ("load().then(function (s) { s.save() }, (error) => error.save())", {"save"}),
        ("load().catch(() => undefined).finally(() => {}).then((s) => s.save())", {"save"}),
        ("load().then((s) => s.item).then((i) => i.sell())", {"sell"}),
        ("load().then((s) => load()).then((s) => s.save())", {"save"}),  # a promise of a promise is one
        ("const i = await load().then((s) => s.item); i.sell()", {"sell"}),
        ("all().forEach(({ item }) => item.sell())", {"sell"}),
        ("all().map((s) => s.item).forEach((i) => i.sell())", {"sell"}),
        ("for (const i of all().map((s) => s.item)) i.sell()", {"sell"}),
        # nothing is made up
        ("load().catch((error) => error.save())", set()),
        ("load().then(undefined, (error) => error.save())", set()),
        ("load().then((s) => { const load = s.item; return load }).then((i) => i.save())", set()),
        ("load().then((s) => 1).then((n) => n.save())", set()),
        ("all().map((s) => s.item).forEach((i) => i.save())", set()),
    ],
)
def test_the_callback_of_a_promise_or_a_list(tmp_path: Path, code: str, called: set[str]) -> None:
    text = f'import {{ all, load }} from "./shop"\nexport async function run() {{ {code} }}\n'
    links = build_graph(tmp_path, {"shop.ts": SHOP, "use.ts": text}).iter_edges()
    found = {e.target_id.split(":")[1] for e in links if e.type == EdgeType.CALLS and e.source_id.startswith("use.ts")}
    assert {name.split(".")[1] for name in found if "." in name and not name.startswith("run.")} == called


def test_a_constant_that_names_a_function_and_calls_it(tmp_path: Path) -> None:
    """``[price].map((f) => f(1))``: the name in the list is a use of its own, beside the call through ``f`` on the same line."""
    files = {
        "own.ts": "export function price(n: number) { return n }\n",
        "take.ts": "import { price } from './own'\nexport const all = [price].map((f) => f(1))\nexport const one = price(2)\n",
    }
    links = [e for e in build_graph(tmp_path, files).iter_edges() if e.target_id == "own.ts:price:Function" and ":Constant" in e.source_id]
    assert {(e.source_id.split(":")[1], e.type, *(e.metadata or {})["call_at"]) for e in links} == {
        ("all", EdgeType.REFERENCES, 2, 20),
        ("all", EdgeType.CALLS, 2, 38),
        ("one", EdgeType.REFERENCES, 3, 19),  # the file makes this call when it is loaded
    }


HOOK = """import React /* all */, { /* and */ useCallback } from 'react' // of it
import { send } from './send'
export function useApi() {
  const own = React.useCallback(() => send('/own'), [])
  return { own, get: useCallback(async (url: string) => send(url), []) }
}
"""
PAGE = """import { useCallback } from 'react'
import { useApi } from './api'
export function Page() {
  const { get, own } = useApi()
  const save = useCallback(() => { get('/x'); own() }, [get, own])
  const again = useCallback(save, [save])
  window.addEventListener('focus', useCallback(() => own(), [own]))
  return <a onClick={save} onBlur={() => again()} />
}
"""


def _links(repo: Path, hook: str, page: str) -> set[tuple[str, str, str]]:
    graph = build_graph(repo, {"send.ts": "export function send(url: string) {}\n", "api.ts": hook, "page.tsx": page})
    return {(e.source_id, e.target_id, e.type) for e in graph.iter_edges() if e.type != EdgeType.IMPORTS}


def test_react_gives_back_the_function_that_use_callback_gets(tmp_path: Path) -> None:
    """So the links are those of the function without it: https://react.dev/reference/react/useCallback"""
    found = _links(tmp_path / "with", HOOK, PAGE)
    assert {
        ("page.tsx:Page.save:Function", "api.ts:useApi.get:Function", EdgeType.CALLS),
        ("page.tsx:Page.save:Function", "api.ts:useApi.own:Function", EdgeType.CALLS),
        ("page.tsx:Page.window.addEventListener#1:Function", "api.ts:useApi.own:Function", EdgeType.CALLS),
        ("api.ts:useApi.get:Function", "send.ts:send:Function", EdgeType.CALLS),
    } <= found
    plain = [re.sub(r"(React\.)?useCallback\((.*), \[.*\]\)", r"\2", text) for text in (HOOK, PAGE)]
    assert found == _links(tmp_path / "without", *plain)


def test_a_use_callback_that_is_not_that_of_react_gives_back_nothing_known(tmp_path: Path) -> None:
    found = _links(tmp_path, HOOK.replace("'react'", "'./own'"), PAGE.replace("'react'", "'./own'"))
    assert not [link for link in found if "Page.save" in link[0] or "useApi.get" in link[1]]


def test_a_call_in_the_computed_name_of_a_method(tmp_path: Path) -> None:
    """It runs when the class or the object is made, not when the method does."""
    code = """import { key } from './key'
export class Shop {
  [key(1)]() { return key(2) }
  static get [key(3)]() { return 1 }
}
export function make() { return { [key(4)]() {} } }
"""
    graph = build_graph(tmp_path, {"key.ts": "export function key(n: number): string { return `k${n}` }\n", "shop.ts": code})
    links = [e for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.target_id == "key.ts:key:Function"]
    found = {(e.source_id.split(":")[1], line) for e in links for line, _ in places_of(e.metadata)}
    assert found == {("Shop", 3), ("Shop.[key(1)]", 3), ("Shop", 4), ("make", 6)}
