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
from code_intel.tests.differential import Repo, stored_db_diff
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.test_ts_calls import SHOP as CALLS
from code_intel.tests.test_ts_calls_oracle import FILES as ORACLE
from code_intel.tests.test_ts_components import SHOP as COMPONENT_SHOP
from code_intel.tests.test_ts_components import SVELTE, VUE
from pipeline import ts_shown
from pipeline.languages.ts_calls import trace_ts_calls
from pipeline.ts_file_walker import walk_ts_repo
from pipeline.ts_import_resolver import resolve_ts_imports
from pipeline.ts_parser import PARSED, Parsed, parse_ts_repo, tree_of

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
    assert _read_again(tmp_path, "src/shop.ts", *SEEN[name]) == 3  # index.ts, use.ts and far.ts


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
    assert _read_again(tmp_path, "src/box.tsx", "return null", "return <b>box</b>", files) == 2  # page.tsx and top.tsx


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


def _digest(text: str) -> str:
    source = text.encode()
    return ts_shown.digest(tree_of("src/a.ts", source), source)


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


def _new_names(before: str, after: str) -> frozenset[str] | None:
    source = after.encode()
    return ts_shown.new_names(_digest(before), tree_of("src/a.js", source), source)


def test_a_new_name_of_a_script_is_one_that_others_may_use() -> None:
    assert _new_names("function old() {}\n", "function old() {}\nfunction fresh() {}\n") == {"fresh"}


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("const a = 1\n", 'import { c } from "./b"\nconst a = 1\n'),
        ('import "./setup"\nfunction old() {}\n', 'import "./setup"\nfunction old() {}\nexport function fresh() {}\n'),
    ],
)
def test_a_file_that_becomes_a_module_is_another_one(before: str, after: str) -> None:
    """Without an export, all names of a file can be used by others; the first export hides the rest."""
    assert _new_names(before, after) is None


def test_two_functions_that_come_to_stand_on_one_line_count() -> None:
    """Their members are told apart by where they stand."""
    apart = "export function x() {\n  return 1\n}\nexport function y() { return 2 }\n"
    assert _new_names(apart, apart.replace("return 1", "return 3")) == frozenset()
    assert _new_names(apart, apart.replace("{\n  return 1\n}", "{ return 1 }")) is None
    assert _new_names(apart, apart.replace("}\nexport", "} export")) is None


@pytest.mark.parametrize("half", ["export function open(): Cart { return foo( }\n", "export class {\n"])
def test_all_of_a_half_written_file_counts(half: str) -> None:
    assert _digest(half) == "" and _new_names(half, half) is None
    assert _new_names("export function open(): Cart { return 1 }\n", half) is None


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


@pytest.mark.parametrize("files", [BODIES, SHOP, CALLS, ORACLE, COMPONENTS], ids=["bodies", "shop", "calls", "oracle", "components"])
def test_the_tracer_sees_no_more_of_another_file_than_it_shows(tmp_path: Path, files: dict[str, str]) -> None:
    """A tracer that starts to look into the bodies of other files has to say so in :mod:`pipeline.ts_shown`."""
    root = write_repo(tmp_path / "repo", {path: textwrap.dedent(text) for path, text in files.items()})
    graph = walk_ts_repo(root)
    graph, symbols = parse_ts_repo(graph, root)
    graph = resolve_ts_imports(graph, symbols, root)
    as_they_are = dict(PARSED)

    def with_what_it_shows(path: str, parsed: Parsed) -> Parsed:
        grammar = path if parsed.code is None else f"src/a.{parsed.code.language}"
        return parsed._replace(tree=tree_of(grammar, ts_shown.masked(parsed.tree, parsed.source)))

    masked = {path: with_what_it_shows(path, parsed) for path, parsed in as_they_are.items()}

    def links(path: str, others: dict[str, Parsed]) -> Counter[tuple[str, str, str, float, str]]:
        PARSED.clear()
        PARSED.update(others)
        PARSED[path] = as_they_are[path]
        traced = deepcopy(graph)
        trace_ts_calls(traced, root, changed_files={path})
        return Counter((e.type, e.source_id, e.target_id, e.confidence, str(e.metadata)) for e in traced.iter_edges())

    assert any(parsed.tree.root_node.text != as_they_are[path].tree.root_node.text for path, parsed in masked.items())
    for path in as_they_are:
        assert links(path, masked) == links(path, as_they_are), path
