"""After an edit of a TypeScript file those that import it are read again only where they can see what changed, and the graph is that
of a fresh build all the same."""

from __future__ import annotations

import re
import textwrap
from collections import Counter
from copy import deepcopy
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, load, stored_db_diff
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.test_ts_calls import SHOP as CALLS
from code_intel.tests.test_ts_calls_oracle import FILES as ORACLE
from code_intel.tests.test_ts_components import SHOP as COMPONENT_SHOP
from code_intel.tests.test_ts_components import SVELTE, VUE
from pipeline import ts_shown
from pipeline.languages.ts_calls import trace_ts_calls
from pipeline.ts_file_walker import walk_ts_repo
from pipeline.ts_import_resolver import resolve_ts_imports, taken_from, unknown_packages
from pipeline.ts_parser import PARSED, Parsed, parse_file, parse_ts_repo, tree_of

SHOP = {
    "src/shop.ts": """import { log } from "./log"

export class Cart { total() { return 1 } }

export class Bag { total() { return 2 } }

export class Box { typed: Cart | Bag = new Cart(); fill() { log() } }

export class Till { cart = new Cart(); constructor() { this.held = new Cart() } open(): Cart { log(); return this.cart } }

export function open(): Cart { log(); return new Cart() }

export function desk() { log(); return { close() { return 1 }, lock } ; function lock() { return 2 } }

let current = new Cart()

export function swap() { log() }

export const now = () => current

export const ready = wrap(() => { log() })

export function wrap(run: () => void) { return run }

export const kept = made

export function lent(box: unknown) { log(); return box as Cart }

function inner() { return 1 }
""",
    "src/log.ts": "export function log() {}\n\nexport function warn() {}\n",
    "src/index.ts": 'export * from "./shop"\n',
    "src/use.ts": """import { Till, current, desk, kept, lent, open, ready } from "./index"

export function a() { return open().total() }

export function b(t: Till) { t.held.total(); return t.open().total() }

export function c() { const d = desk(); d.close(); return d.lock() }

export function e() { return current.total() }

export function h() { kept.total(); return new Till() }

export function i() { return lent(1).total() }

export const f = () => ready
""",
    "src/far.ts": 'import { fresh, a } from "./use"\n\nexport function g() { fresh(); return a() }\n',
}
SHOP["src/shop.ts"] = SHOP["src/shop.ts"].replace("let current", "export let current")


CLASSES = "export class Cart { total() { return 1 } }\n\nexport class Bag { total() { return 2 } }\n\n"


def _build(repo: Repo, db: Path, *mode: str) -> str:
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode], catch_exceptions=False)
    assert done.exit_code == 0 and (not mode or "falling back" not in done.output), done.output
    return done.output


def _read_again(tmp_path: Path, path: str, old: str, new: str, files: dict[str, str] = SHOP) -> int:
    """How many files an update after this edit reads besides the edited one. Its graph is that of a fresh build."""
    repo = Repo(tmp_path / "repo")
    for name, text in files.items():
        repo.write(name, text)
    repo.commit("shop")
    updated, fresh = (tmp_path / name / "graph.db" for name in ("updated", "fresh"))
    _build(repo, updated)
    assert files[path].count(old) == 1
    repo.write(path, files[path].replace(old, new))
    said = _build(repo, updated, "--incremental")
    _build(repo, fresh)
    assert not stored_db_diff(updated, fresh)
    found = re.search(r"Cascade: (\d+) additional", said)
    return int(found[1]) if found else 0


UNSEEN = {
    "the body of a function with a written type": (
        "open(): Cart { log(); return new Cart() }",
        "open(): Cart { log(); const c = new Bag(); return c }",
    ),
    "the body of a method": ("log(); return this.cart }", "return new Cart() }"),
    "the body of a function that returns nothing with a type": (
        "export function swap() { log() }",
        "export function swap() { inner(); return `${current}` }",
    ),
    "a line in a body with a shown result that does not lead there": (
        "desk() { log(); return",
        "desk() { const trial = inner(); log(trial); if (trial > 1) { log() } /* twice */ return",
    ),
    "lines above all of it": ('import { log } from "./log"', '\n\n\nimport { log } from "./log"'),
    "a comment, and lines above": ("export class Cart {", "// carts\n\n\nexport class Cart {"),
    "a new function that nobody names": ("function inner() {", "export function other() { return new Bag() }\n\nfunction inner() {"),
    "a variable of the file that a body only reads": (
        "export function swap() { log() }",
        "export function swap() { log(Object.keys(current), current.total()) }",
    ),
    "a field with a written type that a method sets": (
        "typed: Cart | Bag = new Cart(); fill() { log() }",
        "typed: Cart | Bag = new Cart(); fill() { this.typed = new Bag(); this.typed.total = inner }",
    ),
    "a new import, whose name others know": ('import { log } from "./log"', 'import { log } from "./log"\nimport { warn } from "./log"'),
}
SEEN = {
    "a function that gives what another one gives": ("export function swap() { log() }", "export function swap() { return inner() }"),
    "a written type": ("export function open(): Cart", "export function open(): Bag"),
    "a member that a class gets in its constructor": ("this.held = new Cart()", "this.held = new Bag()"),
    "what stands in an object that a function returns": ("{ close() { return 1 }, lock }", "{ lock, close: inner }"),
    "the type that a function gives what it returns": ("return box as Cart", "return box as Bag"),
    "a value that a function gives a variable of the file": (
        "export function swap() { log() }",
        "export function swap() { current = new Bag() }",
    ),
    "what is called when the file loads": ("wrap(() => { log() })", "wrap(() => { inner() })"),
    "a new name that the file has used all along": ("function inner() {", "const made = new Cart()\n\nfunction inner() {"),
    "a member that a call gives a variable of the file": (
        "export function swap() { log() }",
        "export function swap() { Object.assign(current, { total: inner }) }",
    ),
    "a field that a method sets": ("open(): Cart { log(); return this.cart }", "open(): Cart { this.held = new Bag(); return this.cart }"),
    "a field that a method sets, one of several": (
        "open(): Cart { log(); return this.cart }",
        "open(): Cart { [this.held] = [inner]; return this.cart }",
    ),
    "a comment in an expression": ("return box as Cart", "return box as /* one of ours */ Cart"),
    "two functions come to stand on one line": ("export class Bag {", "export class Bag { open() {} "),
    "a member that a function gives a variable of the file": (
        "export function swap() { log() }",
        "export function swap() { current.total = inner }",
    ),
    "a type goes": ("export class Bag { total() { return 2 } }\n", ""),
}


@pytest.mark.parametrize("name", UNSEEN)
def test_nobody_is_read_again_for_what_nobody_sees(tmp_path: Path, name: str) -> None:
    assert _read_again(tmp_path, "src/shop.ts", *UNSEEN[name]) == 0


@pytest.mark.parametrize("name", SEEN)
def test_those_that_import_a_file_are_read_again_for_what_they_can_see(tmp_path: Path, name: str) -> None:
    """``use.ts`` says the name. ``index.ts`` passes every name on, and what ``far.ts`` has from ``use.ts`` did not change."""
    assert _read_again(tmp_path, "src/shop.ts", *SEEN[name]) == (0 if name in UNNAMED else 2 if name in GIVEN_BACK else 1)


#: What nobody says by its name: a class that only another one says, which nobody says either.
UNNAMED = {"a type goes", "two functions come to stand on one line", "a function that gives what another one gives"}
#: What a function of ``use.ts`` gives back without a type of its own: ``far.ts`` calls that one.
GIVEN_BACK = {"a written type"}


def test_who_names_a_function_that_was_not_there_is_read_again(tmp_path: Path) -> None:
    """``far.ts`` imports ``fresh``, which nothing declares until now."""
    assert _read_again(tmp_path, "src/use.ts", "export const f =", "export function fresh() { return 1 }\n\nexport const f =") == 1


def test_a_function_that_becomes_a_component_keeps_its_users(tmp_path: Path) -> None:
    """Its body says which of the two it is, and that is a part of its id."""
    files = SHOP | {
        "src/box.tsx": "export function Box() {\n  return null\n}\n",
        "src/page.tsx": 'import { Box } from "./box"\n\nexport function Page() {\n  return <Box />\n}\n',
        "src/top.tsx": 'import { Page } from "./page"\n\nexport const top = () => <Page />\n',
    }
    assert _read_again(tmp_path, "src/box.tsx", "return null", "return <b>box</b>", files) == 1  # page.tsx, but not top.tsx


CARD = """<script lang="ts">
import { Shop } from "./shop"

export function price(): Shop { ring(); return new Shop() }

function ring() { return 1 }
</script>

<template><p @click="ring()">{{ price() }}</p></template>
"""


@pytest.mark.parametrize(
    ("old", "new", "again"),
    [("ring(); return", "return", 0), ("price(): Shop {", "price(): any {", 1), ("<p @click", "<b>new</b><p @click", None)],
    ids=["a body", "a written type", "the markup"],
)
def test_a_component_file_shows_what_its_program_does(tmp_path: Path, old: str, new: str, again: int | None) -> None:
    files = {path: COMPONENTS[path] for path in ("src/shop.ts", "src/Card.vue", "src/page.ts")}
    files["src/page.ts"] = files["src/page.ts"].replace('import App from "./App.vue"\n', "").replace("App, ", "")
    files |= {f"src/pad{n}.ts": "export const pad = 1\n" for n in range(4)}  # so that one file is few enough for an update
    assert _read_again(tmp_path, "src/Card.vue", old, new, files) in ((0, 1) if again is None else (again,))


KINDS = """export class Cart { total() { return 1 } }

export class Bag { total() { return 2 } }
"""
#: What a name leads to, through one file or several: files beside ``kinds.ts``, the edited one, its text before and after, and which of
#: the others are read again. ``far.ts`` never says the name of what is edited, and ``no.ts`` imports it all and sees nothing of it.
LEADS: dict[str, tuple[dict[str, str], str, str, str, set[str]]] = {
    "a type in a type in the one that is exported": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\ninterface Inner { cart: Cart }\n\ninterface Mid { inner: Inner }\n\nexport interface Outer { mid: Mid }\n\nexport const other = 1\n',
         "far.ts": 'import type { Outer } from "./a"\n\nexport function use(o: Outer) { return o.mid.inner.cart.total() }\n',
         "no.ts": 'import { other } from "./a"\n\nexport const twice = other + other\n'},
        "a.ts", "{ cart: Cart }", "{ cart: Bag }", {"far.ts"},
    ),
    "a function under another name": (
        {"a.ts": 'import { Cart } from "./kinds"\n\nexport function open(): Cart { return new Cart() }\n\nexport function shut() { return 1 }\n',
         "far.ts": 'import { open } from "./a"\n\nexport function use() { return open().total() }\n',
         "no.ts": 'import { shut } from "./a"\n\nexport function use() { return shut() }\n'},
        "a.ts", "function open()", "function unlock()", {"far.ts"},
    ),
    "one of two interfaces of a name": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport interface Row { a: Cart }\n\nexport interface Row { b: Cart }\n',
         "far.ts": 'import type { Row } from "./a"\n\nexport function use(row: Row) { return row.b.total() }\n'},
        "a.ts", "{ b: Cart }", "{ b: Bag }", {"far.ts"},
    ),
    "one of several names in a statement": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport const one = new Cart(), two = new Cart()\n',
         "far.ts": 'import { two } from "./a"\n\nexport function use() { return two.total() }\n'},
        "a.ts", "two = new Cart()", "two = new Bag()", {"far.ts"},
    ),
    "what stands behind another name": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nconst x = new Cart()\n\nconst z = new Bag()\n\nexport { x as shown }\n\nexport { z }\n',
         "far.ts": 'import { shown } from "./a"\n\nexport function use() { return shown.total() }\n',
         "no.ts": 'import { z } from "./a"\n\nexport function use() { return z.total() }\n'},
        "a.ts", "{ x as shown }", "{ z as shown }", {"far.ts"},
    ),
    "a file under one name": (
        {"bags.ts": "export class Cart { total() { return 3 } }\n", "a.ts": 'export * as goods from "./kinds"\n',
         "far.ts": 'import { goods } from "./a"\n\nexport function use() { return new goods.Cart().total() }\n'},
        "a.ts", '"./kinds"', '"./bags"', {"far.ts"},
    ),
    "a namespace": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport namespace Till { export function make(): Cart { return null! } }\n',
         "far.ts": 'import { Till } from "./a"\n\nexport function use() { return Till.make().total() }\n'},
        "a.ts", "make(): Cart", "make(): Bag", {"far.ts"},
    ),
    "a function that is the default, through a file that hands it on": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport default function made(): Cart { return null! }\n\nexport const other = 1\n',
         "mid.ts": 'export { default } from "./a"\n', "named.ts": 'import start from "./mid"\n\nexport const begin = start\n',
         "far.ts": 'import { begin } from "./named"\n\nexport function use() { return begin().total() }\n',
         "near.ts": 'import anything from "./a"\n\nexport function use() { return anything().total() }\n',
         "no.ts": 'import { other } from "./a"\n\nexport const twice = other + other\n'},
        "a.ts", "made(): Cart", "made(): Bag", {"mid.ts", "named.ts", "far.ts", "near.ts"},
    ),
    "a class that is the default": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport default class Till { held: Cart = new Cart() }\n',
         "far.ts": 'import Shop from "./a"\n\nexport function use() { return new Shop().held.total() }\n'},
        "a.ts", "held: Cart = new Cart()", "held: Bag = new Bag()", {"far.ts"},
    ),
    "what a CommonJS file is": (
        {"a.js": "function one() { return 1 }\n\nfunction two() { return 2 }\n\nmodule.exports = { go: one }\n",
         "far.js": 'const { go } = require("./a")\n\nfunction use() { return go() }\n\nmodule.exports = { use }\n',
         "near.js": 'const all = require("./a")\n\nfunction use() { return all.go() }\n\nmodule.exports = { use }\n'},
        "a.js", "{ go: one }", "{ go: two }", {"far.js", "near.js"},
    ),
    "a function that a CommonJS file is, under other names": (
        {"a.js": "function one() { return 1 }\n\nfunction two() { return 2 }\n\nmodule.exports = one\n",
         "mid.js": 'const start = require("./a")\n\nmodule.exports = { begin: start }\n',
         "far.js": 'const { begin } = require("./mid")\n\nfunction use() { return begin() }\n\nmodule.exports = { use }\n',
         "near.js": 'const start = require("./a")\n\nfunction use() { return start() }\n\nmodule.exports = { use }\n'},
        "a.js", "module.exports = one", "module.exports = two", {"mid.js", "far.js", "near.js"},
    ),
    "one export of a CommonJS file": (
        {"a.js": "function one() { return 1 }\n\nfunction two() { return 2 }\n\nexports.go = one\n\nexports.stay = one\n",
         "far.js": 'const { go } = require("./a")\n\nfunction use() { return go() }\n\nmodule.exports = { use }\n'},
        "a.js", "exports.go = one", "exports.go = two", {"far.js"},
    ),
    "a type that nobody wrote, two files on": (
        {"db.ts": 'import { Cart, Bag } from "./kinds"\n\nexport class Db { cart: Cart = new Cart() }\n',
         "a.ts": 'import { Db } from "./db"\n\nexport function load(): Db { return new Db() }\n',
         "far.ts": 'import { load } from "./a"\n\nexport function use() { return load().cart.total() }\n'},
        "db.ts", "cart: Cart = new Cart()", "cart: Bag = new Bag()", {"a.ts", "far.ts"},
    ),
    "a method more in an interface that a class of another file has": (
        {"a.ts": "export interface Store { get(): number }\n",
         "far.ts": 'import type { Store } from "./a"\n\nexport class Redis implements Store { get() { return 1 } put() { return 2 } }\n',
         "use.ts": 'import type { Store } from "./a"\n\nexport function use(s: Store) { return s.put() }\n'},
        "a.ts", "{ get(): number }", "{ get(): number; put(): number }", {"far.ts", "use.ts"},
    ),
    "a method that a file sets on the class of another": (
        {"a.ts": 'import { Cart } from "./kinds"\n\nfunction one() { return 1 }\n\nfunction two() { return 2 }\n\nCart.prototype.extra = one\n\nexport { Cart }\n',
         "far.ts": 'import { Cart } from "./a"\n\nexport function use(c: Cart) { return c.extra() }\n'},
        "a.ts", "extra = one", "extra = two", {"far.ts"},
    ),
    "what a function of a package is given": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport function open(): Cart { return new Cart() }\n',
         "rules.ts": 'import { z } from "zod"\nimport { open } from "./a"\n\nexport const rules = z.object({ open: open() }).strict()\n',
         "no.ts": 'import { rules } from "./rules"\n\nexport function use() { return rules.parse(1).open.total() }\n'},
        "a.ts", "function open(): Cart", "function open(): Bag", {"rules.ts"},
    ),
    "one of a package that the file puts another thing over": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport function open(): Cart { return new Cart() }\n',
         "made.ts": 'import { make } from "shop"\nimport { open } from "./a"\n\nexport let till = make()\n\nexport function fill() { till = open() }\n',
         "far.ts": 'import { till } from "./made"\n\nexport function use() { return till.total() }\n'},
        "a.ts", "function open(): Cart", "function open(): Bag", {"made.ts", "far.ts"},
    ),
    "what a function of a package is given, for a name that is exported later": (
        {"a.ts": "export function open() { return 1 }\n",
         "made.ts": 'import { make } from "shop"\nimport { open } from "./a"\n\nconst till = make(open)\n\nexport { till }\n',
         "far.ts": 'import { till } from "./made"\n\nexport function use() { return till.total() }\n'},
        "a.ts", "function open()", "function unlock()", {"made.ts", "far.ts"},
    ),
    "what a function of a package is given, for a part of it": (
        {"a.ts": "export function open() { return 1 }\n",
         "made.ts": 'import { make } from "shop"\nimport { open } from "./a"\n\nexport const { till } = make(open)\n',
         "far.ts": 'import { till } from "./made"\n\nexport function use() { return till.total() }\n'},
        "a.ts", "function open()", "function unlock()", {"made.ts", "far.ts"},
    ),
    "one of a package beside a written type": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport interface Till { cart: Cart }\n',
         "made.ts": 'import { make } from "shop"\nimport type { Till } from "./a"\n\nexport const till: Till = make()\n',
         "far.ts": 'import { till } from "./made"\n\nexport function use() { return till.cart.total() }\n'},
        "a.ts", "{ cart: Cart }", "{ cart: Bag }", {"made.ts", "far.ts"},
    ),
    "the address that a client is given": (
        {"a.ts": 'export const BASE = "/api"\n',
         "client.ts": 'import axios from "axios"\nimport { BASE } from "./a"\n\nexport const client = axios.create({ baseURL: BASE })\n',
         "far.ts": 'import { client } from "./client"\n\nexport function use() { return client.get("/carts") }\n',
         "server.ts": 'import express from "express"\n\nconst app = express()\n\nfunction list(req, res) { res.json([]) }\n\napp.get("/api/carts", list)\n'},
        "a.ts", '"/api"', '"/shop"', {"client.ts", "far.ts"},
    ),
    "what a ref of Vue holds": (
        {"a.ts": 'import { Cart, Bag } from "./kinds"\n\nexport function open(): Cart { return null! }\n',
         "held.ts": 'import { ref } from "vue"\nimport { open } from "./a"\n\nexport const held = ref(open())\n',
         "far.ts": 'import { held } from "./held"\n\nexport function use() { return held.value.total() }\n'},
        "a.ts", "function open(): Cart", "function open(): Bag", {"held.ts", "far.ts"},
    ),
    "a function of its own beside one of its name that it hands on": (
        {"b.ts": "export function open() { return 1 }\n", "a.ts": 'export { open } from "./b"\n\nconst pad = 1\n',
         "far.ts": 'import { open } from "./a"\n\nexport function use() { return open() }\n'},
        "a.ts", "const pad = 1", "function open() { return 2 }", {"far.ts"},
    ),
    "a component in a wrapper": (
        {"a.tsx": "export function Row() { return null }\n\nexport function Cell() { return null }\n",
         "kept.tsx": 'import { memo } from "react"\nimport { Row } from "./a"\n\nexport const Kept = memo(Row)\n',
         "use.tsx": 'import { Kept } from "./kept"\n\nexport function Page() { return <Kept /> }\n'},
        "a.tsx", "function Row()", "function Line()", {"kept.tsx", "use.tsx"},
    ),
}  # fmt: skip


@pytest.mark.parametrize("name", LEADS)
def test_who_is_led_to_an_edit_by_a_name_has_the_links_of_a_fresh_build(tmp_path: Path, name: str) -> None:
    files, path, old, new, again = LEADS[name]
    files = {"kinds.ts": KINDS} | files | {f"pad{n}.ts": "export const pad = 1\n" for n in range(9)}
    repo, kept = Repo(tmp_path / "repo"), tmp_path / "kept" / "graph.db"
    for file, text in files.items():
        repo.write(file, text)
    repo.commit("before")
    _build(repo, kept)
    assert files[path].count(old) == 1
    before = _links(kept)
    # there and back; with a comment, for a text that was there before has its graph taken out again
    for number, now in enumerate((files[path].replace(old, new), f"{files[path]}// back\n")):
        repo.write(path, now)
        said = _build(repo, kept, "--incremental")
        fresh = tmp_path / f"fresh{number}" / "graph.db"
        _build(repo, fresh)
        assert not stored_db_diff(kept, fresh)
        assert number or name in NOTHING_YET or _links(fresh) != before, "the edit moves nothing"
        found = re.search(r"Cascade: (\d+) additional", said)
        assert (int(found[1]) if found else 0) == len(again)


def _links(db: Path) -> set[tuple[str, str, str]]:
    return {(str(e.type), e.source_id, e.target_id) for e in load(db).iter_edges() if "use" in e.source_id}


#: What the call tracer does not follow yet.
NOTHING_YET = {
    "one of two interfaces of a name",
    "a namespace",
    "what a CommonJS file is",
    "a function that a CommonJS file is, under other names",
    "one export of a CommonJS file",
    "a method that a file sets on the class of another",
    "what a function of a package is given",
    "a function of its own beside one of its name that it hands on",
}


def _digest(text: str) -> list[str]:
    source = text.encode()
    return ts_shown.digest(tree_of("src/a.ts", source), source)


def test_a_file_is_taken_apart_once_however_many_ways_lead_to_it() -> None:
    """Every name that came to a file later, by another way through an ``index.ts``, had it parsed again: in a large project hundreds of them."""
    ways = [f"way{n}.ts" for n in range(5)]
    importers = {"shop.ts": {*ways}, **{way: {"index.ts"} for way in ways}, "index.ts": {"use.ts", *ways}}
    texts = {way: f"import {{ a }} from './shop'\nexport const b{n} = a\n" for n, way in enumerate(ways)}
    texts |= {"index.ts": "".join(f"export * from './way{n}'\n" for n in range(5)), "use.ts": "import { b3 } from './index'\nb3()\n"}
    asked: Counter[str] = Counter()

    def shown(path: str) -> list[ts_shown.Statement]:
        asked[path] += 1
        parsed = parse_file(path, texts[path].encode())
        return ts_shown.statements(parsed.tree, parsed.source)

    def taken(path: str, of: str) -> dict[str, set[str]]:
        module = f"./{of.removesuffix('.ts')}"
        names = {"index.ts": {ts_shown.EVERYBODY}, "use.ts": {"b3"}}.get(path, {"a"})
        return {module: names} if module in texts[path] else {}

    found = ts_shown.readers(
        {"shop.ts": {"a"}}, importers, taken, lambda path: ts_shown.words(texts[path]), shown, lambda path: frozenset[str]()
    )
    assert found >= {*ways, "use.ts"} and max(asked.values()) == 1


def test_a_callback_of_the_file_gives_it_no_names() -> None:
    """``describe("a cart", () => {...})`` binds its names for itself, so nobody sees what is done with them."""
    source = b"describe('a cart', () => { let cart = open(); beforeEach(() => { cart = open(); cart.total() }) })\n"
    parsed = parse_file("a.ts", source)
    assert b"total" not in ts_shown.masked(parsed.tree, parsed.source)


def test_a_return_counts_for_the_function_that_it_is_in() -> None:
    """Behind another function in it, too: ``desk`` gives an object, ``bell`` only has one inside."""
    desk = "export function desk() { function lock() { return 2 } return { lock } }\n"
    assert _digest(desk) != _digest(desk.replace("{ lock }", "{ open: lock }"))
    bell = "export function bell() { const ring = () => { return { tone: 1 } }; return ring().tone > 1 }\n"
    assert _digest(bell) == _digest(bell.replace("tone: 1", "tone: 2"))


@pytest.mark.parametrize(
    "given", ["{ a: 1 }", "({ a: 1 })", "k ? { a: 1 } : k", "k ? k : { a: 1 }", "k as { a: 1 }", "<{ a: 1 }>k", "k satisfies { a: 1 }"]
)
def test_what_a_return_tells_counts_however_it_is_written(given: str) -> None:
    text = f"export function desk(k) {{ return {given} }}\n"
    assert _digest(text) != _digest(text.replace("a: 1", "a: 2"))


def _changed(before: str, after: str) -> set[str]:
    source = after.encode()
    return set(ts_shown.changed(_digest(before), tree_of("src/a.js", source), source))


@pytest.mark.parametrize(
    ("before", "after", "names"),
    [
        ("function old() {}\n", "function old() {}\nfunction fresh() {}\n", {"fresh"}),
        (
            'import { a } from "./b"\nexport function f() { return a() }\n',
            'import { a, c } from "./b"\nexport function f() { return c() }\n',
            {"c", "f"},  # its own names are told, too: an importer that names one finds it, exported or not
        ),
        ('import { a } from "./b"\nexport const f = a()\n', 'import { a } from "./c"\nexport const f = a()\n', {"a", "f"}),
        ('import { a, c } from "./b"\nexport { a as x, c }\n', 'import { a } from "./b"\nexport { a as x }\n', {"c"}),
        ("function own(a) {}\nexport function f() { own(1) }\n", "function own(a, b) {}\nexport function f() { own(1, 2) }\n", {"own"}),
        (
            "const own = { a: 1 }\nexport const f = own\nexport const g = 1\n",
            "const own = { a: 2 }\nexport const f = own\nexport const g = 1\n",
            {"f", "own"},
        ),
        ("export default function f() { return { a: 1 } }\n", "export default function f() { return { a: 2 } }\n", {"default", "f"}),
        ("export const a = 1\n", 'export const a = 1\nexport * from "./b"\n', {"*"}),
        ("module.exports = { a: 1 }\n", "module.exports = { a: 2 }\n", {"default", "a"}),
        (
            "export let now = 1\nexport function set() { now = 2 }\n",
            "export let now = 1\nexport function set() { now = 3 }\n",
            {"now", "set"},
        ),
    ],
)
def test_the_names_that_an_edit_changes(before: str, after: str, names: set[str]) -> None:
    assert _changed(before, after) == names


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("const a = 1\n", 'import { c } from "./b"\nconst a = 1\n'),
        ('import "./setup"\nfunction old() {}\n', 'import "./setup"\nfunction old() {}\nexport function fresh() {}\n'),
    ],
)
def test_a_file_that_becomes_a_module_is_another_one(before: str, after: str) -> None:
    """Without an export, all names of a file can be used by others; the first export hides the rest."""
    assert _changed(before, after) == {ts_shown.EVERYBODY}


def test_two_functions_that_come_to_stand_on_one_line_count() -> None:
    """Their members are told apart by where they stand."""
    apart = "export function x() {\n  return 1\n}\nexport function y() { return 2 }\n"
    assert _changed(apart, apart.replace("return 1", "return 3")) == set()
    assert _changed(apart, apart.replace("{\n  return 1\n}", "{ return 1 }")) == {"x"}
    assert _changed(apart, apart.replace("}\nexport", "} export")) == {"y"}


@pytest.mark.parametrize("half", ["export function open(): Cart { return foo( }\n", "export class {\n"])
def test_all_of_a_half_written_file_counts(half: str) -> None:
    assert _digest(half) == [] and _changed(half, half) == {ts_shown.EVERYBODY}
    assert _changed("export function open(): Cart { return 1 }\n", half) == {ts_shown.EVERYBODY}


@pytest.mark.parametrize(
    ("inside", "use"),
    [
        ("const all = []; k.forEach(() => { all.push(new Cart()) }); return all", "gather([1])[0].total()"),
        ("let made; const make = () => { made = new Cart() }; make(); return made", "gather([1]).total()"),
        ("const made: any = {}; function fill() { made.cart = new Cart() } fill(); return made", "gather([1]).cart.total()"),
    ],
)
def test_what_a_function_of_a_body_gives_its_result_is_seen(tmp_path: Path, inside: str, use: str) -> None:
    files = {
        "src/shop.ts": f"{CLASSES}export function gather(k: any) {{ {inside} }}\n",
        "src/use.ts": f'import {{ gather }} from "./shop"\n\nexport function a() {{ return {use} }}\n',
        **{f"src/other{n}.ts": "export function other() { return 1 }\n" for n in range(3)},  # one of two files would be a build of all
    }
    assert _read_again(tmp_path, "src/shop.ts", "new Cart()", "new Bag()", files) == 1


#: What a function's body can tell about, and what another file does with it.
FORMS = {
    "a field that a method sets": ("export class Till { held; init() { this.held = new Cart() } }", "const t = new Till(); t.held.total()"),
    "that of a base class": (
        "class Base { open() { this.held ??= new Cart() } }\nexport class Till extends Base { }",
        "new Till().held.total()",
    ),
    "one with a written type": ("export class Till { held: Cart; init() { this.held = new Cart() } }", "new Till().held.total()"),
    "a pair of functions": ("export function Till() { function one() {} ; return [one, one] }", "const [a] = Till(); a()"),
    "an object behind a condition": ("export function Till(k) { function one() {} ; return k && { go: one } }", "Till(1).go()"),
    "an object in a variable": ("export function Till() { function one() {} ; const api = { go: one }; return api }", "Till().go()"),
    "an object": ("export function Till() { function one() {} ; return { go: one } }", "Till().go()"),
    "the promise of one": ("export async function Till() { function one() {} ; return { go: one } }", "(await Till()).go()"),
    "an object by a method": ("export class Till { make() { return { c: new Cart() } } }", "new Till().make().c.total()"),
    "an instance": ("export function Till() { return new Cart() }", "Till().total()"),
    "a function": ("export function Till() { return () => new Cart() }", "Till()().total()"),
    "a getter": ("export class Till { get cart() { return new Cart() } }", "new Till().cart.total()"),
    "a member of a variable of the file": (
        "function one() {}\nexport const Till: any = {}\nexport function put() { Till.go = one }",
        "Till.go()",
    ),
    "one by a call": (
        "function one() {}\nexport const Till: any = {}\nexport function put() { Object.assign(Till, { go: one }) }",
        "Till.go()",
    ),
    "what a branch gives a local": ("export function Till(k) { let c = null; if (k) { c = new Cart() } return c }", "Till(1).total()"),
    "what a loop gives a local": ("export function Till() { let c; for (const x of [new Cart()]) { c = x } return c }", "Till().total()"),
    "what a try gives a local": ("export function Till() { let c; try { c = new Cart() } catch { c = null } return c }", "Till().total()"),
    "a local taken apart": ("export function Till() { const { c } = { c: new Cart() }; const d = c; return d }", "Till().total()"),
    "a local list that is filled": (
        "export function Till() { const all = []; const c = new Cart(); all.push(c); return all }",
        "Till()[0].total()",
    ),
    "an object that is filled": ("export function Till() { const r: any = {}; function one() {} ; r.go = one; return r }", "Till().go()"),
    "an object that a call fills": (
        "export function Till() { const r: any = {}; function one() {} ; Object.assign(r, { go: one }); return r }",
        "Till().go()",
    ),
    "a class of the body": (
        "export function Till() { class In { total() { return new Cart() } } ; return new In() }",
        "Till().total().total()",
    ),
    "a function of the body": (
        "export function Till() { function made() { return new Cart() } ; const c = made(); return c }",
        "Till().total()",
    ),
    "a list that a callback fills": (
        """export function Till(k: any) { const all = []; k.forEach(() => { all.push(new Cart()) }); return all }""",
        """Till([1])[0].total()""",
    ),
    "what a callback gives a local": (
        """export function Till(k: any) { let c = null; k.forEach(() => { c = new Cart() }); return c }""",
        """Till([1]).total()""",
    ),
    "a list that is filled beside another variable": (
        """export function Till(k: any) { const all = []; const n = all.push(new Cart()); return all }""",
        """Till(1)[0].total()""",
    ),
    "a list that a kept callback fills": (
        """export function Till(k: any) { const all = []; const done = k.map((x) => { all.push(new Cart()); return x }); return all }""",
        """Till([1])[0].total()""",
    ),
    "a list that a function of the body fills": (
        """export function Till(k: any) { const all = []; function fill() { all.push(new Cart()) } ; fill(); return all }""",
        """Till(1)[0].total()""",
    ),
    "a list that a constant function fills": (
        """export function Till(k: any) { const all = []; const fill = () => { all.push(new Cart()) }; fill(); return all }""",
        """Till(1)[0].total()""",
    ),
    "a member that a callback gives": (
        """export function Till(k: any) { const r: any = {}; function one() {} ; k.forEach(() => { r.go = one }); return r }""",
        """Till([1]).go()""",
    ),
    "an object that a call fills beside another variable": (
        """export function Till(k: any) { const r: any = {}; function one() {} ; const x = Object.assign(r, { go: one }); return r }""",
        """Till(1).go()""",
    ),
    "a local that is set beside another variable": (
        """export function Till(k: any) { let c; const d = (c = new Cart()); return c }""",
        """Till(1).total()""",
    ),
    "a list that is filled behind an await": (
        """export async function Till(k: any) { const all = []; await Promise.all(k.map(async () => { all.push(new Cart()) })); return all }""",
        """(await Till([1]))[0].total()""",
    ),
    "what another function may change behind a test": (
        """export function Till(k: any) { if (!(k instanceof Cart)) { throw 1 } ; [1].forEach(() => { k = k.other }); return k }""",
        """Till(1).total()""",
    ),
    "a member that a method of the body gives": (
        """export function Till(k: any) { class In { init() { api.go = other } } ; function one() {} ; function other() {} ; const api = { go: one }; return api }""",
        """Till(1).go()""",
    ),
    "a call that may run what changes it": (
        "export function Till(k: any) { let c: any; const set = () => { c = new Cart() }; k(); return { go: c } }",
        "Till(1).go.total()",
    ),
    "a call that may run another function of the file": (
        "let held: any\nexport function set() { held = new Cart() }\nexport function Till(k: any) { let c = held; k(); c = held; return { go: c } }",
        "Till(1).go.total()",
    ),
    "a call that may run the same function again": (
        "class Bag { total() {} }\nlet held: any\nexport function Till(k: any) { held = new Bag(); held = new Cart(); k(); return { go: held } }",
        "Till(1).go.total()",
    ),
    "a class built on what a local holds": (
        "export function Till(Base: any) { const inner = Base; return class extends inner { walk() {} } }",
        "class Shop extends Till(Cart) {}\nnew Shop().total()",
    ),
    "a class behind a written result": (
        "export function Till(Base: any): any { const inner = Base; return class extends inner { walk() {} } }",
        "class Shop extends Till(Cart) { walk() {} }\nnew Shop().walk()\nnew Shop().total()",
    ),
    "a class that only the body uses": (
        "export function Till(Base: any) { const inner = Base; class Shop extends inner {} ; const made = new Shop(); return made }",
        "Till(Cart).total()",
    ),
    "an assertion": (
        """export function Till(k: any) { if (!(k instanceof Cart)) { throw 1 } ; return k }""",
        """Till(1).total()""",
    ),
    "a type that a test says": (
        "export function Till(k: Cart | string) { if (typeof k === 'string') { return new Cart() } ; const c = k; return c }",
        "Till('a').total()",
    ),
    "a prototype": ("export class Till {}\nexport function put() { Till.prototype.go = function () {} }", "new Till().go()"),
    "a variable of the file": ("export let Till = new Cart()\nexport function put() { Till = null }", "Till.total()"),
    "an instance in a variable": ("export function Till() { const made = new Cart(); return made }", "Till().total()"),
    "one of several": ("export function Till(k) { if (k) { return new Cart() } ; return null }", "Till(1).total()"),
    "what another function gives": ("function made() { return new Cart() }\nexport function Till() { return made() }", "Till().total()"),
    "the object itself": ("export class Till { held = new Cart(); by() { return this } }", "new Till().by().held.total()"),
    "a list": ("export function Till() { return [new Cart()] }", "Till().map((c) => c.total())"),
    "a list that is filled": (
        "export const Till: any[] = []\nexport function put() { Till.push(new Cart()) }",
        "Till.map((c) => c.total())",
    ),
    "a list without a type": ("export const Till = []\nexport function put() { Till.push(new Cart()) }", "Till.map((c) => c.total())"),
    "a list filled at a place": ("export const Till = []\nexport function put() { Till[0] = new Cart() }", "Till.map((c) => c.total())"),
    "a field of the class itself": ("export class Till { static one; static make() { this.one = new Cart() } }", "Till.one.total()"),
    "the same by its name": ("export class Till { static one; make() { Till.one = new Cart() } }", "Till.one.total()"),
    "a text": ("export function Till() { const name = new Cart(); return `a ${name}` }", "Till()"),
    "a function of another one": (
        "function made() { return () => new Cart() }\nexport function Till() { return made() }",
        "Till()().total()",
    ),
    "a function in a variable": (
        "export function Till() { const give = () => new Cart(); return give }",
        "const run = Till(); run().total()",
    ),
    "a maker that is set again": (
        "export let Till = () => () => new Cart()\nexport function put(given) { Till = given }",
        "Till()().total()",
    ),
    "a namespace": ("export namespace Till { export function make() { return { c: new Cart() } } }", "Till.make().c.total()"),
}
BODIES = {"cart.ts": "export class Cart { total() { return 1 } }\n"} | {
    path: text
    for n, (given, used) in enumerate(FORMS.values())
    for path, text in {
        f"a{n}.ts": f'import {{ Cart }} from "./cart"\n{given}\n',
        f"b{n}.ts": f'import {{ Till }} from "./a{n}"\nexport async function use() {{ {used} }}\n',
    }.items()
}


COMPONENTS = {
    "src/shop.ts": COMPONENT_SHOP,
    "src/App.vue": VUE,
    "src/Row.svelte": SVELTE,
    "src/Card.vue": CARD,
    "src/page.ts": 'import App from "./App.vue"\nimport { price } from "./Card.vue"\n\nexport function page() { return [App, price().save(1)] }\n',
}


def _built(root: Path) -> tuple[KnowledgeGraph, dict[str, Parsed]]:
    """The graph of TypeScript files before their calls are followed, and the files as they were parsed."""
    PARSED.clear()  # of the tests before
    graph = walk_ts_repo(root)
    graph, symbols = parse_ts_repo(graph, root)
    return resolve_ts_imports(graph, symbols, root), dict(PARSED)


def _links_with(
    graph: KnowledgeGraph, root: Path, path: str, own: Parsed, others: dict[str, Parsed]
) -> Counter[tuple[str, str, str, float, str]]:
    """The links that the tracer finds for one file beside these others."""
    PARSED.clear()
    PARSED.update(others)
    PARSED[path] = own
    traced = deepcopy(graph)
    trace_ts_calls(traced, root, changed_files={path})
    links = Counter((str(e.type), e.source_id, e.target_id, e.confidence, str(e.metadata)) for e in traced.iter_edges())
    # what is linked later, a request with its address, is noted at the file until then
    noted = Counter(
        (str(n.kind), n.id, "", 0.0, str(n.metadata)) for n in traced.iter_nodes() if n.file_path.removeprefix("frontend/") == path
    )
    return links + noted


def _with_text(path: str, parsed: Parsed, text: bytes) -> Parsed:
    grammar = path if parsed.code is None else f"src/a.{parsed.code.language}"
    return parsed._replace(tree=tree_of(grammar, text))


PROJECTS = {"bodies": BODIES, "shop": SHOP, "calls": CALLS, "oracle": ORACLE, "components": COMPONENTS}


@pytest.mark.parametrize("files", PROJECTS.values(), ids=PROJECTS)
def test_the_tracer_sees_no_more_of_another_file_than_it_shows(tmp_path: Path, files: dict[str, str]) -> None:
    """A tracer that starts to look into the bodies of other files has to say so in :mod:`pipeline.ts_shown`."""
    root = write_repo(tmp_path / "repo", {path: textwrap.dedent(text) for path, text in files.items()})
    graph, there = _built(root)
    masked = {path: _with_text(path, parsed, ts_shown.masked(parsed.tree, parsed.source)) for path, parsed in there.items()}
    assert any(parsed.tree.root_node.text != there[path].tree.root_node.text for path, parsed in masked.items())
    for path, own in there.items():
        assert _links_with(graph, root, path, own, masked) == _links_with(graph, root, path, own, there), path


NAMED_PROJECTS = PROJECTS | {name: {"kinds.ts": KINDS, **files} for name, (files, *_) in LEADS.items()}


@pytest.mark.parametrize("files", NAMED_PROJECTS.values(), ids=NAMED_PROJECTS)
def test_who_is_not_led_to_a_statement_by_a_name_has_the_same_links_without_it(tmp_path: Path, files: dict[str, str]) -> None:
    """A tracer that finds something in another file by anything but a name that is written has to say so in :mod:`pipeline.ts_shown`."""
    root = write_repo(tmp_path / "repo", {path: textwrap.dedent(text) for path, text in files.items()})
    graph, there = _built(root)
    nodes = {node.file_path: node for node in graph.iter_nodes() if node.kind == "File"}
    importers: dict[str, set[str]] = {}
    for edge in graph.iter_edges():
        if edge.type == "IMPORTS":
            importers.setdefault(edge.target_id.partition(":")[0], set()).add(edge.source_id.partition(":")[0])
    shown = {path: ts_shown.statements(p.tree, p.source, component=p.code is not None) for path, p in there.items()}
    unseen: dict[str, dict[str, list[tuple[int, int]]]] = {path: {} for path in there}  # file -> of another one what it is not led to
    for path, statements in shown.items():
        everybody = _all_importers(path, importers)
        for statement in (each for each in statements if each.place[1]):
            offers = statement.offers | ts_shown.passed_on(statement.names, statements, unknown=unknown_packages(nodes[path]))
            seen = everybody
            if ts_shown.EVERYBODY not in offers:
                seen = ts_shown.readers(
                    {path: offers},
                    importers,
                    lambda each, of: taken_from(nodes[each], of.removeprefix("frontend/")),
                    lambda each: ts_shown.words(files[each.removeprefix("frontend/")]),
                    shown.__getitem__,
                    lambda each: unknown_packages(nodes[each]),
                )
            for other in there.keys() - seen - {path}:
                unseen[other].setdefault(path, []).append(statement.place)
    hidden = 0
    for path, own in there.items():
        others = dict(there)
        for other, places in unseen[path].items():
            text = bytearray(there[other].source)
            for start, end in places:
                text[start:end] = re.sub(rb"[^\n]", b" ", text[start:end])
                hidden += 1
            others[other] = _with_text(other, there[other], bytes(text))
        assert _links_with(graph, root, path, own, others) == _links_with(graph, root, path, own, there), path
    assert hidden


def _all_importers(path: str, importers: dict[str, set[str]]) -> set[str]:
    found, todo = set[str](), [path]
    while todo:
        more = importers.get(todo.pop(), set()) - found
        found |= more
        todo += more
    return found - {path}
