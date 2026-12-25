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


CART = "export class Cart { save() {} }\n"


def _sure(tmp_path: Path, files: dict[str, str]) -> set[tuple[str, bool]]:
    """Whose ``save`` is called, and whether that is certain."""
    links = build_graph(tmp_path, {**files, "shop.ts": SHOP, "cart.ts": CART}).iter_edges()
    return {(e.target_id.split(":")[1], e.confidence >= 0.7) for e in links if e.type == EdgeType.CALLS and ".save:" in e.target_id}


@pytest.mark.parametrize(
    "kept",
    ["ref<Shop | Cart>(new Shop())", "ref<any>(new Shop())", "ref<Far>(new Shop())", "shallowRef<Shop | Cart>(new Shop())"],
)
def test_a_written_type_that_nobody_reads_is_not_that_of_the_first_value(tmp_path: Path, kept: str) -> None:
    """Another file may put a Cart there, as the written type says."""
    files = {
        "kept.ts": f'import {{ ref, shallowRef }} from "vue"\nimport {{ Shop }} from "./shop"\nimport {{ Cart }} from "./cart"\n'
        f"export const cur = {kept}\nexport function f() {{ cur.value.save() }}\n",
        "other.ts": 'import { cur } from "./kept"\nimport { Cart } from "./cart"\nexport function put() { cur.value = new Cart() }\n',
    }
    assert ("Shop.save", True) not in _sure(tmp_path, files)


@pytest.mark.parametrize("kept", ["$state<Shop | Cart>(new Shop())", "$state<any>(new Shop())", "$state.raw<any>(new Shop())"])
def test_nor_is_it_in_svelte(tmp_path: Path, kept: str) -> None:
    imports = "import { Shop } from './shop'\nimport { Cart } from './cart'\n"
    app = f'<script lang="ts">\n{imports}let x = {kept}\nfunction f() {{ x.save() }}\n</script>\n'
    assert ("Shop.save", True) not in _sure(tmp_path, {"App.svelte": app})


STORE = "import { writable, readable } from 'svelte/store'\nimport { Shop } from './shop'\nimport { Cart } from './cart'\n"


@pytest.mark.parametrize(
    ("script", "called"),
    [
        ("const x = writable<Shop | Cart>(new Shop())", {("Shop.save", False), ("Cart.save", False)}),
        ("const x = writable<any>(new Shop())", set()),
        ("const x = readable(new Shop())", {("Shop.save", True)}),
        ("const x = writable(new Shop())", {("Shop.save", True)}),  # TypeScript lets only a Shop take its place
        ("function make() { return { subscribe(run) {}, save() {} } }\nconst x = make()", set()),  # ``$x`` is what the store holds
        ("const x = { subscribe(run) {}, save() {} }", set()),
    ],
)
def test_the_value_of_a_store(tmp_path: Path, script: str, called: set[tuple[str, bool]]) -> None:
    app = f'<script lang="ts">\n{STORE}{script}\nfunction f() {{ $x.save() }}\n</script>\n<b on:click={{() => $x.save()}} />\n'
    assert _sure(tmp_path, {"App.svelte": app}) == called


@pytest.mark.parametrize("put", ["$x = new Cart()", "x.set(new Cart())", "x.update(() => new Cart())"])
def test_in_javascript_a_store_can_get_anything(tmp_path: Path, put: str) -> None:
    app = f"<script>\n{STORE}const x = writable(new Shop())\nfunction g() {{ {put} }}\nfunction f() {{ $x.save() }}\n</script>\n"
    assert ("Shop.save", True) not in _sure(tmp_path, {"App.svelte": app})
    assert ("Shop.save", False) in _sure(tmp_path / "again", {"App.svelte": app})


def test_a_variable_of_the_script_is_no_property_of_the_component(tmp_path: Path) -> None:
    app = """<script setup lang="ts">
import { Shop } from "./shop"
import { toCart } from "./made"
const props = defineProps<{ shop: Shop; other: Shop }>()
const shop = toCart(props.shop)
</script>
<template><b @click="shop.save()" /></template>
"""
    made = {"made.ts": "export function toCart(x: any) { return JSON.parse(x) }\n"}
    assert _sure(tmp_path, {**made, "App.vue": app}) == set()
    assert _sure(tmp_path / "again", {**made, "App.vue": app.replace("shop.save()", "other.save()")}) == {("Shop.save", True)}


@pytest.mark.parametrize(
    ("kept", "inside", "stays"),
    [
        ("ref(new Shop())", "cur.value", False),
        ("shallowRef(new Shop())", "cur.value", False),
        ("reactive({ value: new Shop() })", "cur.value", False),
        ("reactive(new Shop())", "cur", True),  # what it is stays, and only what it holds can be another
    ],
)
@pytest.mark.parametrize("ending", ["js", "ts"])
def test_in_javascript_what_is_kept_can_be_anything_later(tmp_path: Path, kept: str, inside: str, stays: bool, ending: str) -> None:
    """TypeScript lets only a Shop take the place of a Shop."""
    files = {
        f"kept.{ending}": f'import {{ reactive, ref, shallowRef }} from "vue"\nimport {{ Shop }} from "./shop"\nexport const cur = {kept}\n'
        f"export function f() {{ {inside}.save() }}\n",
        f"other.{ending}": 'import { cur } from "./kept"\nimport { Cart } from "./cart"\nexport function put() { cur.value = new Cart() }\n',
    }
    assert _sure(tmp_path, files) == {("Shop.save", stays or ending == "ts")}


def test_a_key_that_only_the_run_knows_gives_no_type(tmp_path: Path) -> None:
    code = """import { toRef } from "vue"
import { Shop } from "./shop"
const form = new Shop()
export function f(key: string) { toRef(form, key).value.save() }
"""
    assert _sure(tmp_path, {"a.ts": code}) == set()
