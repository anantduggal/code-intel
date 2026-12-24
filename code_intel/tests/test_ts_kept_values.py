"""What Vue and Svelte keep for a component has the type of what is put in: ``ref``, ``computed``, ``defineProps``, ``$state``, stores."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

SHOP = "export class Shop { save() {} }\nexport function load(): Shop[] { return [] }\n"


def _saved(tmp_path: Path, files: dict[str, str]) -> set[str]:
    """Who calls ``Shop.save``."""
    links = build_graph(tmp_path, {**files, "shop.ts": SHOP}).iter_edges()
    return {e.source_id.split(":")[1] for e in links if e.type == EdgeType.CALLS and e.target_id == "shop.ts:Shop.save:Method"}


@pytest.mark.parametrize(
    ("kept", "script", "markup"),
    [
        # what the script keeps, how a function of the script gets at the shop, and how the markup does
        ("const x = ref(new Shop())", "x.value", "x"),
        ("const x = ref<Shop | null>(null)", "x.value?", "x?"),
        ("const x = shallowRef(new Shop())", "unref(x)", "x"),
        ("const x = ref<Shop[]>([])", "x.value[0]", "x[0]"),
        ("const x = reactive(new Shop())", "x", "x"),
        ("const x = computed(() => load()[0])", "x.value", "x"),
        ("const x = computed(() => { const all = load(); return all[0] })", "x.value", "x"),
        ("const x = computed((): Shop => JSON.parse(''))", "x.value", "x"),
        ("const x = computed({ get: () => load()[0], set() {} })", "x.value", "x"),
        ("const x = computed<Shop>(() => JSON.parse(''))", "x.value", "x"),
        ("const all = { a: new Shop() }\nconst x = toRef(all, 'a')", "x.value", "x"),
        ("const props = defineProps<{ x: Shop }>()", "props.x", "x"),
        ("const props = withDefaults(defineProps<{ x: Shop }>(), {})", "props.x", "x"),
        ("const props = defineProps({ x: { type: Object as PropType<Shop> } })", "props.x", "x"),
        ("const { x } = defineProps<{ x: Shop }>()", "x", "x"),
        ("interface P { x: Shop }\nconst props = defineProps<P>()", "props.x", "x"),
        ("interface P { x: Shop }\nconst { x }: P = JSON.parse('')", "x", "x"),
    ],
)
def test_vue(tmp_path: Path, kept: str, script: str, markup: str) -> None:
    app = f"""<script setup lang="ts">
import {{ computed, reactive, ref, shallowRef, toRef, unref }} from "vue"
import {{ Shop, load }} from "./shop"
{kept}
function f() {{ {script}.save() }}
</script>
<template><b @click="{markup}.save()" /></template>
"""
    assert _saved(tmp_path, {"App.vue": app}) == {"f", "App"}


@pytest.mark.parametrize(
    ("kept", "script"),
    [
        ("let x = $state(new Shop())", "x"),
        ("let x = $state<Shop | null>(null)", "x?"),
        ("let x = $state.raw(new Shop())", "x"),
        ("let x = $derived(load()[0])", "x"),
        ("let x = $derived.by(() => load()[0])", "x"),
        ("let { x }: { x: Shop } = $props()", "x"),
        ("interface P { x: Shop }\nlet { x }: P = $props()", "x"),
        ("export let x: Shop", "x"),
        ("import { writable } from 'svelte/store'\nconst x = writable(new Shop())", "$x"),
        ("import { x } from './kept.svelte.ts'", "x"),
    ],
)
def test_svelte(tmp_path: Path, kept: str, script: str) -> None:
    app = f"""<script lang="ts">
import {{ Shop, load }} from "./shop"
{kept}
function f() {{ {script}.save() }}
</script>
<b onclick={{() => {script}.save()}} />
"""
    more = 'import { Shop } from "./shop"\nexport const x = $state(new Shop())\n'
    assert _saved(tmp_path, {"App.svelte": app, "kept.svelte.ts": more}) == {"f", "App"}


def test_these_names_mean_nothing_elsewhere(tmp_path: Path) -> None:
    code = """import { Shop } from "./shop"
function ref(x: any): any { return x }
export function f() { const x = ref(new Shop()); x.value.save() }
export function g() { const y = $state(new Shop()); y.save() }
"""
    assert _saved(tmp_path, {"a.ts": code}) == set()
    app = '<script setup lang="ts">\nimport { ref } from "./mine"\nimport { Shop } from "./shop"\nconst x = ref(new Shop())\nfunction f() { x.value.save() }\n</script>\n'
    assert _saved(tmp_path / "own", {"App.vue": app, "mine.ts": "export function ref(x: any): any { return x }\n"}) == set()


def test_a_store_that_the_markup_names_is_in_use(tmp_path: Path) -> None:
    files = {
        "items.ts": "export const items = make()\nfunction make() {}\n",
        "App.svelte": "<script>\nimport { items } from './items'\n</script>\n{$items.length}\n",
    }
    links = {(str(e.type), e.source_id, e.target_id) for e in build_graph(tmp_path, files).iter_edges()}
    assert ("REFERENCES", "App.svelte:App:Component", "items.ts:items:Constant") in links


def test_a_method_that_only_a_property_of_a_component_reaches_is_not_dead(tmp_path: Path) -> None:
    app = """<script setup lang="ts">
import type { Cart } from "./cart"
const p = defineProps<{ cart: Cart }>()
function buy() { p.cart.pay() }
</script>
<template><b @click="buy">{{ p.cart.total }}{{ cart.name() }}</b></template>
"""
    cart = "export class Cart { pay() {} get total() { return 1 } name() {} unused() {} }\n"
    main = 'import App from "./App.vue"\nimport { Cart } from "./cart"\nimport { createApp } from "vue"\ncreateApp(App, { cart: new Cart() })\n'
    graph = build_graph(tmp_path, {"App.vue": app, "cart.ts": cart, "main.ts": main})
    assert {n.id.split(":")[1] for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")} == {
        "Cart.unused"
    }
