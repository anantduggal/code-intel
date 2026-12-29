"""Vue and Svelte files: their scripts, and what their markup calls, shows and hands on."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.review.own_code import quiet_lines
from code_intel.tests.differential import Repo, load
from code_intel.tests.graph_fixture import build_graph
from pipeline.ts_components import code_of
from pipeline.ts_parser import parse_file

SHOP = """export class Shop { save(id: number) {} get size() { return 1 } }
export function format(price: number) { return price }
export function load(): Shop[] { return [] }
"""
VUE = """<!-- App.vue: save(9) -->
<script setup lang="ts">
import { ref } from "vue"
import ItemRow from "./ItemRow.vue"
import OtherRow from "./OtherRow.vue"
import { Shop, format, load } from "./shop"

const shop = new Shop()
const items = ref(load())
function save(id: number) { shop.save(id) }
function close() {}
const total = (n: number) => format(n)
</script>

<template>
  <div class="save(1)" :title="total(1)" @click="save(1)" :class="{ 'is-open': shop.size > 1 }">
    déjà {{ format(2) }} {{ total(3) }}
    <item-row v-for="(close, i) in load()" :key="close.save(i)" :shop="shop" @done="close" />
    <OtherRow v-if="items.length > 1" v-slot="{ total }"><b @click="total(1); save(2)">x</b></OtherRow>
    <p>close(3)</p>
  </div>
</template>

<style scoped>
.save { color: red }
</style>
"""
SVELTE = """<script lang="ts">
  import Row from "./Row.svelte"
  import { Shop, format, load } from "./shop"
  import { tooltip } from "./actions"
  let shop = new Shop()
  function save(id: number) { shop.save(id) }
  function close() {}
  const total = (n: number) => format(n)
</script>

<svelte:head><title>{format(1)}</title></svelte:head>
<div class="save(1)" onclick={() => save(1)} use:tooltip={{ text: "a > b" }}>
  {total(2)}{#if format(3) > 2}<b>{"close(4)"}</b>{:else if total(4)}x{/if}
  {#each load() as close, i (close.save(i))}
    <Row {shop} on:done={save} title="{format(5)} of {i}" />
    <button on:click={() => { close(); }}>x</button>
  {/each}
</div>

<style>
  .save { color: red }
</style>
"""


def _links(tmp_path: Path, files: dict[str, str]) -> dict[str, set[tuple[str, str]]]:
    links: dict[str, set[tuple[str, str]]] = {}
    for e in build_graph(tmp_path, files).iter_edges():
        if e.type in (EdgeType.CALLS, EdgeType.REFERENCES, EdgeType.RENDERS):
            links.setdefault(e.source_id.rsplit(":", 1)[0], set()).add((str(e.type), e.target_id.rsplit(":", 1)[0]))
    return links


def test_a_vue_component_uses_what_its_script_and_its_markup_use(tmp_path: Path) -> None:
    row = '<script setup lang="ts">\ndefineProps<{ shop: unknown }>()\n</script>\n<template><i /></template>\n'
    links = _links(tmp_path, {"App.vue": VUE, "ItemRow.vue": row, "OtherRow.vue": row, "shop.ts": SHOP})
    assert ("CALLS", "shop.ts:Shop.save") in links["App.vue:save"]
    assert links["App.vue:total"] == {("CALLS", "shop.ts:format")}
    assert links["App.vue:App"] == {
        ("CALLS", "shop.ts:Shop"), ("CALLS", "shop.ts:Shop.size"), ("CALLS", "shop.ts:Shop.save"), ("CALLS", "shop.ts:load"),
        ("CALLS", "shop.ts:format"), ("CALLS", "App.vue:save"), ("CALLS", "App.vue:total"),
        ("RENDERS", "ItemRow.vue:ItemRow"), ("RENDERS", "OtherRow.vue:OtherRow"),
    }  # fmt: skip


def test_a_vue_loop_over_a_record_iterates_values_only_in_the_template(tmp_path: Path) -> None:
    app = """<script setup lang="ts">
import { Item } from "./item"
const byName: Record<string, Item> = {};
const groups: Partial<Record<string, Item[]>> = {};
const entries: Map<string, Item> = new Map();
function ordinary() {
    for (const item of byName) item.inScript();
}
</script>
<template>
    <i v-for="(item, name) in byName">{{ item.fromRecord() }}</i>
    <section v-for="(items, name) in groups">
        <i v-for="item in items">{{ item.fromGroup() }}</i>
    </section>
    <i v-for="entry in entries">{{ entry[1].fromMap() }}</i>
</template>
"""
    item = "export class Item { fromRecord() {} fromGroup() {} fromMap() {} inScript() {} }"
    links = _links(tmp_path, {"App.vue": app, "item.ts": item})
    assert {link for link in links.get("App.vue:App", ()) if link[0] == "CALLS" and link[1].startswith("item.ts:Item.")} == {
        ("CALLS", "item.ts:Item.fromRecord"),
        ("CALLS", "item.ts:Item.fromGroup"),
        ("CALLS", "item.ts:Item.fromMap"),
    }
    assert ("CALLS", "item.ts:Item.inScript") not in links.get("App.vue:ordinary", set())


def test_a_svelte_component_uses_what_its_script_and_its_markup_use(tmp_path: Path) -> None:
    files = {"App.svelte": SVELTE, "Row.svelte": "<i>x</i>\n", "shop.ts": SHOP, "actions.ts": "export function tooltip(node: any) {}\n"}
    links = _links(tmp_path, files)
    assert ("CALLS", "shop.ts:Shop.save") in links["App.svelte:save"]
    assert links["App.svelte:App"] == {
        ("CALLS", "shop.ts:Shop"), ("CALLS", "shop.ts:Shop.save"), ("CALLS", "shop.ts:load"), ("CALLS", "shop.ts:format"),
        ("CALLS", "App.svelte:save"), ("CALLS", "App.svelte:total"), ("CALLS", "actions.ts:tooltip"), ("RENDERS", "Row.svelte:Row"),
        ("REFERENCES", "App.svelte:save"),  # ``on:done={save}``
    }  # fmt: skip


def _used(tmp_path: Path, name: str, script: str, markup: str) -> set[str]:
    """What the markup of a component calls or names of its script."""
    vue = name.endswith(".vue")
    text = f"<script{' setup' if vue else ''}>\n{script}\n</script>\n" + (f"<template>\n{markup}\n</template>\n" if vue else f"{markup}\n")
    links = _links(tmp_path, {name: text}).get(f"{name}:{name.split('.')[0]}", set())
    return {f"{kind} {used.split(':')[1]}" for kind, used in links}


SCRIPT = "function a() {}\nfunction b() {}\nfunction c() {}\nfunction vFocus() {}"


@pytest.mark.parametrize(
    ("markup", "used"),
    [
        ('<p @click="a">x</p>', {"REFERENCES a"}),
        ('<p @click="() => a()" v-on:input.once="b($event)">x</p>', {"CALLS a", "CALLS b"}),
        ('<p @click="a();\n  b()">x</p>', {"CALLS a", "CALLS b"}),
        ('<p @click="function () { a() }">x</p>', {"CALLS a"}),
        ('<p v-if="a() &amp;&amp; b()">x</p><p v-else-if="c()">x</p><p v-else>x</p>', {"CALLS a", "CALLS b", "CALLS c"}),
        ('<p :title=\'a("x")\' :[b()]="c()">x</p>', {"CALLS a", "CALLS b", "CALLS c"}),
        ('<p :a :title="b">x</p>', {"REFERENCES a", "REFERENCES b"}),  # ``:a`` is ``:a="a"``
        ("<p v-focus>x</p>", {"REFERENCES vFocus"}),
        ('<p :[a()]="b()" @[c()]="c()">x</p>', {"CALLS a", "CALLS b", "CALLS c"}),
        ('<p v-bind:[a].prop="1" v-on:[b()].once="1" v-model:[c()]="n">x</p>', {"REFERENCES a", "CALLS b", "CALLS c"}),
        ('<Row #[a()]="{ b }">{{ b() }}</Row>', {"CALLS a"}),
        ('<p :[a()[0]]="b()">x</p>', {"CALLS a", "CALLS b"}),
        ("<p v-pre>{{ a() }}<p>{{ a() }}</p></p>{{ b() }}", {"CALLS b"}),
        ("<!-- {{ a() }} --><textarea>{{ b() }}</textarea>", {"CALLS b"}),
        ("{{ `x ${a()}` }} {{ '}' + b() }}", {"CALLS a", "CALLS b"}),
        # a name of the markup means what the markup gives, in its element and nowhere else
        ('<p v-for="a in 3">{{ a() }}</p>{{ b() }}', {"CALLS b"}),
        ('<p v-for="a in 3"><br>{{ a() }}</p>{{ a() }}', {"CALLS a"}),
        ('<p v-for="({ a, n = c() }, b) of []" :key="a()">{{ b() }}</p>', {"CALLS c"}),
        ('<Row #default="{ a }">{{ a() }}{{ b() }}</Row>', {"CALLS b"}),
        ('<Row><template v-slot:head="a"><li>{{ a() }}</template><template #foot>{{ a() }}</template></Row>', {"CALLS a"}),
    ],
)
def test_the_markup_of_vue(tmp_path: Path, markup: str, used: set[str]) -> None:
    assert _used(tmp_path, "App.vue", SCRIPT, markup) == used


@pytest.mark.parametrize(
    ("markup", "used"),
    [
        ("<p on:click={a}>x</p>", {"REFERENCES a"}),
        ("<p {a} {...b()} title='{c()} x'>x</p>", {"REFERENCES a", "CALLS b", "CALLS c"}),
        ("<p bind:a class:x={b()} style:c>x</p>", {"REFERENCES a", "CALLS b", "REFERENCES c"}),
        ("<p transition:a|local={{ x: b() }}>x</p>", {"CALLS a", "CALLS b"}),
        ("{@html a()}{@render b()}{@const n = c()}", {"CALLS a", "CALLS b", "CALLS c"}),
        ("{#if a()}x{:else if b()}y{:else}{c()}{/if}", {"CALLS a", "CALLS b", "CALLS c"}),
        ("{#key a()}{b()}{/key}", {"CALLS a", "CALLS b"}),
        ("{#await a()}{b()}{:then b}{b()}{:catch c}{c()}{/await}", {"CALLS a", "CALLS b"}),
        ("{#await a() then b}{b()}{/await}{c()}", {"CALLS a", "CALLS c"}),
        ("{#each a() as b, c (b())}{c()}{:else}{c()}{/each}", {"CALLS a", "CALLS c"}),
        ("{#each [1] as { a, x: [b] }}{a()}{b()}{/each}{a()}", {"CALLS a"}),
        ("{#each { length: 3 }, a}{a()}{b()}{/each}", {"CALLS b"}),
        ("{#snippet row(a)}\n{a()}{b()}\n{/snippet}\n{@render row(c())}", {"CALLS row", "CALLS c"}),
        ("<Row let:a let:x={b}>{a()}{b()}{c()}</Row>{a()}", {"CALLS a", "CALLS c"}),
        ("<!-- {a()} --><p>{'{'}{b()}</p>", {"CALLS b"}),
    ],
)
def test_the_markup_of_svelte(tmp_path: Path, markup: str, used: set[str]) -> None:
    assert _used(tmp_path, "App.svelte", SCRIPT, markup) == used


@pytest.mark.parametrize(("text", "name"), [(VUE, "App.vue"), (SVELTE, "App.svelte")])
def test_the_code_of_a_component_keeps_its_places(text: str, name: str) -> None:
    file = text.encode()
    code = code_of(name, file)
    assert code is not None and not parse_file(name, file).tree.root_node.has_error
    assert code.source.count(b"\n") == file.count(b"\n")
    lines = file.split(b"\n")
    words = (b"shop.save(id)", b"total = ", b"load()", b"total(1)", b"format(2)", b"total(2)", b"format(5)", b"tooltip")
    found = {word: code.source.find(word) for word in words if word in code.source}
    assert len(found) > 4
    for word, at in found.items():
        line, column = code.written_at(at)
        assert lines[line][column:].startswith(word)
    assert b"color" not in code.source and b"App.vue" not in code.source


def test_a_component_is_what_an_import_of_its_file_gives(tmp_path: Path) -> None:
    files = {
        "App.vue": "<template><b /></template>\n",
        "Page.svelte": "<b />\n<script module>\nexport function preload() {}\n</script>\n",
        "main.ts": 'import App from "./App.vue"\nimport Page, { preload } from "./Page.svelte"\nexport { default as Again } from "./App.vue"\n'
        "function mount(x: unknown) {}\nexport function start() { mount(App); new Page({}); preload() }\n",
        "use.ts": 'import { Again } from "./main"\nexport const pages = [Again]\n',
    }
    links = _links(tmp_path, files)
    assert links["main.ts:start"] == {
        ("CALLS", "main.ts:mount"), ("REFERENCES", "App.vue:App"), ("CALLS", "Page.svelte:Page"), ("CALLS", "Page.svelte:preload"),
    }  # fmt: skip
    assert links["use.ts:pages"] == {("REFERENCES", "App.vue:App")}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "App.vue",
            '<script setup>\nimport { called, handed } from "./shop"\n</script>\n<template><b @click="handed">{{ called() }}</b></template>\n',
        ),
        ("App.svelte", '<script>\nimport { called, handed } from "./shop"\n</script>\n<b onclick={handed}>{called()}</b>\n'),
    ],
)
def test_a_function_that_only_a_component_uses_is_not_dead(tmp_path: Path, name: str, text: str) -> None:
    shop = "export function called() {}\nexport function handed() {}\nexport function unused() {}\n"
    main = f'import App from "./{name}"\nimport {{ createApp }} from "vue"\ncreateApp(App).mount("#app")\n'
    graph = build_graph(tmp_path, {name: text, "shop.ts": shop, "main.ts": main})
    dead = {n.name for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")}
    assert dead == {"unused"}


def test_the_quiet_lines_of_a_component_are_blank_or_comments() -> None:
    text = "<template>\n  <p>text</p>\n\n  <!-- a\n  b -->\n</template>\n<script>\n// a word\nrun()\n</script>\n"
    assert quiet_lines("App.vue", text.encode()) == {3, 4, 5, 8, 11}


def test_a_request_in_a_component_reaches_its_route(tmp_path: Path) -> None:
    files = {
        "server.ts": 'import express from "express"\nconst app = express()\nfunction list(req: any, res: any) {}\napp.get("/api/items", list)\n',
        "Items.vue": '<template>\n  <b @click="load" />\n</template>\n<script setup>\nasync function load() { await fetch("/api/items") }\n</script>\n',
        "Items.svelte": '<button onclick={() => fetch("/api/items")}>x</button>\n',
        "package.json": '{"name": "shop", "dependencies": {"express": "4"}}',
    }
    called = {
        e.source_id
        for e in build_graph(tmp_path, files).iter_edges()
        if e.target_id == "server.ts:list:Function" and e.type == EdgeType.CALLS
    }
    assert called == {"Items.vue:load:Function", "Items.svelte:Items:Component"}


def test_an_update_of_a_component_gives_what_a_new_build_gives(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    more = {f"pad{n}.ts": f"export const pad{n} = {n}\n" for n in range(12)}
    row = "<template><i /></template>\n"
    for path, text in {**more, "App.vue": VUE, "ItemRow.vue": row, "OtherRow.vue": row, "shop.ts": SHOP}.items():
        repo.write(path, text)
    repo.commit("start")

    def build(name: str, *mode: str) -> set[tuple[str, str, str]]:
        db = tmp_path / name / "graph.db"
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode], catch_exceptions=False)
        assert result.exit_code == 0 and "falling back" not in result.output, result.output
        assert not mode or "Incremental:" in result.output, "a new build, so this proves nothing"
        return {(str(e.type), e.source_id, e.target_id) for e in load(db).iter_edges()}

    build("kept")
    repo.write("App.vue", VUE.replace('@click="save(1)"', '@click="close()"').replace("<item-row", "<other-row"))
    repo.write("shop.ts", SHOP.replace("format(", "form("))
    repo.commit("the markup calls and shows others")
    kept, fresh = build("kept", "--incremental"), build("fresh")
    assert kept == fresh
    assert ("CALLS", "App.vue:App:Component", "App.vue:close:Function") in fresh
    assert not any(target.startswith("ItemRow.vue") for kind, _, target in fresh if kind == "RENDERS")


@pytest.mark.parametrize("path", ["a.vue", "a.svelte"])
def test_a_component_that_is_being_written_can_be_read(path: str) -> None:
    """Each beginning of a file, and a sign too many at each place, has a program with as many lines."""
    text = VUE if path == "a.vue" else SVELTE + "{#each }{#await }{:then}{/if}{#}<Row let: {"
    for cut in range(len(text)):
        for broken in (text[:cut], text[:cut] + "{" + text[cut:]) if cut % 3 == 0 else (text[:cut],):
            code = code_of(path, broken.encode())
            assert code is not None and code.source.count(b"\n") == broken.count("\n")
            assert code.written_at(len(code.source))[0] <= broken.count("\n")


@pytest.mark.parametrize(
    ("name", "text"),
    [
        # a comment, an attribute and a text can hold what closes a template or an expression
        ("App.vue", "<template><!-- </template> --><p>{{ last() }}</p></template>"),
        ("App.vue", "<template><!-- note --><p>{{ last() }}</p></template>"),
        ("App.vue", '<template><p title="</template>">{{ last() }}</p></template>'),
        ("App.vue", "<template>{{ '</template>' }}<template v-if=\"x\"><i /></template>{{ last() }}</template>"),
        ("App.vue", '<template><p v-pre><!-- </p> --><i title="</p>" /></p>{{ last() }}</template>'),
        ("App.vue", '<template><p v-for="{ a = \'in, of\', b } in [/ in [(]/]" :key="last()" /></template>'),
        ("App.svelte", '<p>{first() && /}/.test("}") ? last() : 0}</p>'),
        ("App.svelte", '<p>{"}" + last()}</p>'),
        ("App.svelte", "<p>{[/[/}]/, 1].length / 2 + last() / 2}</p>"),
        ("App.svelte", "<p>{/* } */ last() // }\n}</p>"),
        ("App.svelte", "<p>{`}${'}' + `${1}}`}` + last()}</p>"),
        ("App.svelte", "<p onclick={() => { if (x) /}/.exec(y); return typeof /}/ + last() }}>x</p>"),
        ("App.svelte", "<p>{({ a: 1 }) / 2 + '}'.length / last()}</p>"),
        ("App.svelte", "<p>{x++ / 2 + (() => { { } /}/.test(y); return 1 / last() })()}</p>"),
        ("App.svelte", "{#each 'a as b, c'.split(/ as [(]/) as { d = 'x, y', e }, i (last())}{d}{/each}"),
    ],
)
def test_an_expression_ends_by_its_syntax(tmp_path: Path, name: str, text: str) -> None:
    script = "<script setup>\nfunction first() {}\nfunction last() {}\n</script>\n"
    assert not parse_file(name, (script + text).encode()).tree.root_node.has_error
    assert ("CALLS", f"{name}:last") in _links(tmp_path, {name: script + text + "\n"})[f"{name}:App"]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("App.vue", "<template>\n  <p title=\"é…\">é𝒳 {{ 'ü' + last() }}</p>\n</template>\n"),
        ("App.svelte", "<p>\n  é𝒳 {'ü' + last()}\n</p>\n"),
    ],
)
def test_a_call_behind_letters_of_several_bytes_has_its_column_in_characters(tmp_path: Path, name: str, text: str) -> None:
    text = f"<script setup>\nfunction last() {{}}\n</script>\n{text}"
    (call,) = [e for e in build_graph(tmp_path, {name: text}).iter_edges() if e.type == EdgeType.CALLS]
    line = next(n for n, each in enumerate(text.split("\n"), 1) if "'ü'" in each)
    assert call.metadata["call_at"] == [line, text.split("\n")[line - 1].index("last")]
