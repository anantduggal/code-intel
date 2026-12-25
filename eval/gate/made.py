"""Kinds of code that a real project may not have and that once ended a build, made it endless or made an answer wrong, written into a real project as two
commits on top of the pinned one: they arrive, and then they change. Each came from a fault that went out; a kind, and not the case itself, is what is
made here, as the next fault of the kind stands somewhere else. Each kind has a checkout of its own: a build that one of them ends says nothing of the
others."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

#: So many that what grows with the square is seen, and few enough that the present version needs less than ten seconds for each step
MANY = 6000
STEPS, USERS, LINES, ROWS_OF_RUST = 800, 600, 36_000, 2000
#: What is asked by name besides what is drawn: a changed function, a common word, a name with and without its number, what a library may bring
ASKED = ("price", "url", "Problem.code", "Wide", "size", "size#2", "Upload")

Files = dict[str, str]


def _word(price: Files) -> Files:
    """One word a hundred thousand times on one line of a data file."""
    rows = ",".join(f'{{"url":"https://example.net/{n}","search":"price {n}"}}' for n in range(50_000))
    return price | {"made/data/pages.json": f'{{"pages":[{rows}]}}\n'}


def _sum() -> str:
    """As deep as a parser can bear, and with the same call hundreds of times on one line."""
    return " + ".join(str(n) if n % 3 else f"price({n})" for n in range(900))


def _script(price: Files, rate: str) -> Files:
    """A script without an ending that is longer than most programs."""
    steps = "".join(f"def step_{n}(value):\n    return value * {rate} + {n}\n\n\n" for n in range(STEPS))
    return price | {"made/tool": f"#!/usr/bin/env python3\n{steps}print(step_1(2))\n"}


def _python(changed: bool) -> dict[str, Files]:
    price = "def price(n, rate):\n    return n * rate\n" if changed else "def price(n, rate=2):\n    return n * rate\n"
    rows = "".join(f"    {{'id': {n}, 'run': lambda: price({n})}},\n" for n in range(MANY))
    chain = "def give_0():\n    return price\n\n\n" + "".join(f"def give_{n}():\n    return give_{n - 1}()\n\n\n" for n in range(1, 400))
    shop: Files = {"made/py/shop.py": f"{price}\n\ndef url(n):\n    return n\n\n\nclass Problem(Exception):\n    code = 1\n"}
    of_shop = "from made.py.shop import price\n"
    return {
        "a long table": shop | {"made/py/rows.py": f"{of_shop}\nROWS = [\n{rows}]\n"},
        "a long chain": shop | {"made/py/chain.py": f"{of_shop}\n\n{chain}def run():\n    return give_399()(1)\n"},
        "a long sum": shop | {"made/py/long.py": f"{of_shop}\nTOTAL = " + _sum() + "\n"},
        "a function as a condition": shop | {"made/py/odd.py": f"{of_shop}\nif lambda: None:\n    price(1)\n"},
        "one of several": shop
        | {
            "made/py/each.py": f"{of_shop}\nx = {{1: price, \\\n     2: price}}\nfor run in (price, len):\n    run(1)\n\n\ndef one(n):\n    return x[n](1)\n"
        },
        "handed on": shop
        | {
            "made/py/hands.py": "from made.py.shop import Problem as Upload\n\nKEPT = []\n\n\ndef callable(what):\n    KEPT.append(what)\n    return True\n\n\n"
            "def hand():\n    return callable(Upload)\n"
        },
        "a common word": _word(shop),
        "a long script": _script(shop, "3" if changed else "2"),
    }


def _typescript(changed: bool) -> dict[str, Files]:
    rate = "rate: number" if changed else "rate = 2"
    rows = "".join(f"  {{ id: {n}, run: () => price({n}) }},\n" for n in range(MANY))
    shop: Files = {
        "made/ts/shop.ts": f"export function price(n: number, {rate}) {{\n  return n * 2;\n}}\nexport function url(n: number) {{\n  return n;\n}}\n"
        "export class Problem extends Error {\n  code = 1;\n}\nexport function map<T, U>(all: T[], f: (one: T) => U): U[] {\n  return all.map(f);\n}\n"
    }
    of_shop = 'import { map, price, url } from "./shop";\n\n'
    return {
        "a long table": shop | {"made/ts/rows.ts": f"{of_shop}export const rows = [\n{rows}];\n"},
        "a long sum": shop | {"made/ts/long.ts": f"{of_shop}export const total = " + _sum() + ";\n"},
        "a set of what a call gives": shop
        | {"made/ts/ids.ts": f"{of_shop}const rows = [{{ id: 1 }}];\nexport const ids = Array.from(new Set(map(rows, (r) => r.id)));\n"},
        "one of several": shop | {"made/ts/each.ts": f"{of_shop}for (const run of [price, url]) run(1);\n"},
        "two of one name": shop
        | {
            "made/ts/shop.test.ts": 'import { Problem as Real } from "./shop";\n\ntest("a", () => {\n  class Problem {\n    code = 2;\n  }\n'
            "  new Problem().code;\n  new Real().code;\n});\n"
        },
        "a request of two addresses": shop
        | {
            "made/ts/asks.ts": 'export function send(path: string, { base = "/api" }: { base?: string } = {}) {\n  return fetch(base + path);\n}\n'
            'export function page(beta: boolean) {\n  let base: string | undefined;\n  if (beta) base = "/v2";\n  return send("/orders", { base });\n}\n',
            "made/ts/server.ts": 'import express from "express";\n\nconst app = express();\napp.get("/api/orders", (q, r) => r.json([]));\n'
            'app.get("/v2/orders", (q, r) => r.json([]));\napp.listen(1);\n',
        },
        "an event": shop
        | {
            "made/ts/bus.ts": f"{of_shop}declare const bus: {{ on(name: string, runs: object): void }};\n"
            'bus.on("order:done", { before: () => price(1, 2), after: () => url(1) });\n',
            "made/ts/finish.ts": 'export const finish = (bus: { emit(name: string): void }) => bus.emit("order:done");\n',
        },
        "handed on": shop
        | {
            "made/ts/upload.ts": "export class Upload {\n  pipe(to: unknown) {\n    return to;\n  }\n}\n",
            "made/ts/hands.ts": 'import { Upload } from "./upload";\n\nconst up = new Upload();\nexport function hand(to: { pipe(from: unknown): void }) {\n'
            "  to.pipe(up);\n  up.pipe(to);\n}\n",
            "made/ts/kinds.ts": 'import { Upload } from "./upload";\n\nexport const kinds = { one: Upload };\n',
        },
        "a name goes that a long file uses": shop
        | {
            "made/ts/gone.ts": f"export function {'went' if changed else 'gone'}(n: number) {{\n  return n;\n}}\n",
            "made/ts/uses_it.ts": 'import { gone } from "./gone";\n\n'
            + "".join(f"export function use_{n}() {{\n  return gone({n});\n}}\n" for n in range(USERS))
            + "// and what was here before\n" * LINES,
        },
        "a component in another form": shop
        | {
            "made/ts/Tile.vue": '<script setup lang="ts">\nconst size = 1\n</script>\n'
            if changed
            else "<script lang=\"ts\">\nexport default { name: 'Tile' }\n</script>\n",
            "made/ts/uses.ts": 'import Tile from "./Tile.vue";\n\nexport const shown = [Tile];\n',
        },
        "a common word": _word(shop),
        "a long script": _script(shop, "3" if changed else "2"),
    }


def _go(changed: bool) -> dict[str, Files]:
    rate, two = (", rate int", ", 2") if changed else ("", "")
    rows = "".join(f"\t{{ID: {n}, Run: func() int {{ return Price({n}{two}) }}}},\n" for n in range(MANY))
    shop: Files = {
        "made/go/go.mod": "module made\n\ngo 1.24\n",
        "made/go/shop.go": f"package made\n\nfunc Price(n int{rate}) int {{\n\treturn n * 2\n}}\n\nfunc url(n int) int {{ return n }}\n\nfunc Wide() {{}}\n",
    }
    mid, hooks = (
        "# example.net/mid v1.0.0\n## explicit\nexample.net/mid\n",
        "# example.net/go-hooks v1.0.0\n## explicit\nexample.net/go-hooks\n",
    )
    library: Files = {
        "made/go/go.mod": "module made\n\ngo 1.24\n\nrequire (\n\texample.net/go-hooks v1.0.0\n\texample.net/mid v1.0.0\n)\n",
        "made/go/use.go": 'package made\n\nimport "example.net/mid"\n\nfunc Use(s mid.Srv) { _ = s.Wide }\n',
        "made/go/vendor/example.net/mid/a.go": 'package mid\n\nimport "example.net/go-hooks"\n\ntype Mux struct{ hooks.Handler }\n\n'
        "type Srv struct{ Wide Mux }\n",
        "made/go/vendor/modules.txt": mid + (hooks if changed else ""),
    }
    if changed:  # a package arrives on which the library leans
        library["made/go/vendor/example.net/go-hooks/a.go"] = "package hooks\n\ntype Handler int\n"
    return {
        "a long table": shop
        | {"made/go/rows.go": f"package made\n\nvar rows = []struct {{\n\tID  int\n\tRun func() int\n}}{{\n{rows}}}\n"},
        "two of one name": shop
        | {
            "made/go/problem.go": "package made\n\ntype Problem struct{ code int }\n\nfunc in() int {\n\ttype Problem struct{ code int }\n\treturn Problem{1}.code\n}\n"
        },
        "a library arrives": shop | library,
        "a common word": _word(shop),
        "a long script": _script(shop, "3" if changed else "2"),
    }


def _rust(changed: bool) -> dict[str, Files]:
    rate, two = (", rate: i32", ", 2") if changed else ("", "")
    options = ", ".join(f'feature = "f{n}"' for n in range(600))
    rows = "".join(f"    Row {{ id: {n}, run: || price({n}{two}) }},\n" for n in range(ROWS_OF_RUST))

    def crate(name: str = "", text: str = "") -> Files:
        files: Files = {
            "made/rust/Cargo.toml": '[package]\nname = "made"\nversion = "0.1.0"\nedition = "2021"\n',
            "made/rust/src/lib.rs": "pub mod shop;\n" + (f"pub mod {name};\n" if name else ""),
            "made/rust/src/shop.rs": f"pub fn price(n: i32{rate}) -> i32 {{\n    n * 2\n}}\npub fn url(n: i32) -> i32 {{\n    n\n}}\n",
        }
        return files | ({f"made/rust/src/{name}.rs": text} if name else {})

    return {
        "a long table": crate(
            "rows",
            f"use crate::shop::price;\npub struct Row {{\n    pub id: i32,\n    pub run: fn() -> i32,\n}}\npub const ROWS: &[Row] = &[\n{rows}];\n",
        ),
        "many options": crate(
            "sizes",  # who has a condition of its own calls one of two that have each option as theirs
            f"use crate::shop::price;\n#[cfg(all({options}))]\npub fn size() -> i32 {{\n    price(1{two})\n}}\n"
            f'#[cfg(not(all({options})))]\npub fn size() -> i32 {{\n    2\n}}\n#[cfg(feature = "f1")]\npub fn all() -> i32 {{\n    size()\n}}\n',
        ),
        "a call in a macro": crate(
            "asks",
            "mod a {\n    pub trait Total {\n        fn total(&self) -> i32;\n    }\n    impl Total for super::Price {\n"
            "        fn total(&self) -> i32 {\n            1\n        }\n    }\n}\nmod b {\n    pub trait Total {\n        fn total(&self) -> i32;\n    }\n"
            "    impl Total for super::Price {\n        fn total(&self) -> i32 {\n            2\n        }\n    }\n}\npub struct Price(pub i32);\nuse a::Total as _;\n"
            "macro_rules! once {\n    ($name:ident, $what:expr) => {\n        static $name: std::sync::LazyLock<i32> = std::sync::LazyLock::new(|| $what);\n    };\n}\n"
            "once!(SUM, Price(1).total());\npub fn all() -> i32 {\n    *SUM\n}\n",
        ),
        "a bridge": crate("bridge", '#[cxx::bridge]\nmod ffi {\n    extern "Rust" {\n        type Shop;\n    }\n}\npub struct Shop;\n'),
        "a common word": _word(crate()),
        "a long script": _script(crate(), "3" if changed else "2"),
    }


BY_LANGUAGE: dict[str, Callable[[bool], dict[str, Files]]] = {"python": _python, "typescript": _typescript, "go": _go, "rust": _rust}


def kinds(language: str) -> list[str]:
    return list(BY_LANGUAGE[language](False))


def commits(repo: Path, language: str, kind: str) -> Iterator[str]:
    """Lays the files of each of the two commits out, and gives what it is called."""
    for changed, name in ((False, "it arrives"), (True, "it changes")):
        for path, text in BY_LANGUAGE[language](changed)[kind].items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)
        yield name
