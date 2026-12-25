"""Kinds of code that a real project may not have and that once ended a build, made it endless or made an answer wrong, written into a real project as two
commits on top of the pinned one: they arrive, and then they change. Each came from a fault that went out; a kind, and not the case itself, is what is
made here, as the next fault of the kind stands somewhere else."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

MANY = 6000
#: What is asked by name besides what is drawn: a changed function, a common word, a name with and without its number, what a library may bring
ASKED = ("price", "url", "Problem.code", "Wide", "size", "size#2", "Upload")

Files = dict[str, str | None]


def _data() -> Files:
    """One word a hundred thousand times on one line of a data file, and a script without an ending that is longer than most programs."""
    rows = ",".join(f'{{"url":"https://example.net/{n}","search":"price {n}"}}' for n in range(50_000))
    return {"made/data/pages.json": f'{{"pages":[{rows}]}}\n'}


def _script(rate: str) -> Files:
    body = "".join(f"def step_{n}(value):\n    return value * {rate} + {n}\n\n\n" for n in range(MANY // 2))
    return {"made/tool": f"#!/usr/bin/env python3\n{body}print(step_1(2))\n"}


def _python(changed: bool) -> Files:
    price = "def price(n, rate):\n    return n * rate\n" if changed else "def price(n, rate=2):\n    return n * rate\n"
    rows = "".join(f"    {{'id': {n}, 'run': lambda: price({n})}},\n" for n in range(MANY))
    chain = "def give_0():\n    return price\n\n\n" + "".join(f"def give_{n}():\n    return give_{n - 1}()\n\n\n" for n in range(1, 400))
    return {
        "made/py/shop.py": f"{price}\n\ndef url(n):\n    return n\n\n\nclass Problem(Exception):\n    code = 1\n",
        "made/py/rows.py": f"from made.py.shop import price\n\nROWS = [\n{rows}]\n",
        "made/py/chain.py": f"from made.py.shop import price\n\n\n{chain}def run():\n    return give_399()(1)\n",
        "made/py/long.py": "from made.py.shop import price\n\nTOTAL = " + " + ".join(f"price({n})" for n in range(900)) + "\n",
        "made/py/hands.py": "from made.py.shop import Problem as Upload\n\nKEPT = []\n\n\ndef callable(what):\n    KEPT.append(what)\n    return True\n\n\n"
        "def hand():\n    return callable(Upload)\n",
        "made/py/odd.py": "from made.py.shop import price\n\nif lambda: None:\n    price(1)\nx = {1: price, \\\n     2: price}\nfor run in (price, len):\n    run(1)\n",
    }


def _typescript(changed: bool) -> Files:
    price = "rate: number" if changed else "rate = 2"
    rows = "".join(f"  {{ id: {n}, run: () => price({n}) }},\n" for n in range(MANY))
    setup = '<script setup lang="ts">\nconst size = 1\n</script>\n'
    options = "<script lang=\"ts\">\nexport default { name: 'Tile' }\n</script>\n"
    return {
        "made/ts/shop.ts": f"export function price(n: number, {price}) {{\n  return n * 2;\n}}\nexport function url(n: number) {{\n  return n;\n}}\n"
        "export class Problem extends Error {\n  code = 1;\n}\nexport function map<T, U>(all: T[], f: (one: T) => U): U[] {\n  return all.map(f);\n}\n",
        "made/ts/rows.ts": f'import {{ price }} from "./shop";\n\nexport const rows = [\n{rows}];\n',
        "made/ts/odd.ts": 'import { map, price } from "./shop";\nimport { rows } from "./rows";\n\nexport const ids = Array.from(new Set(map(rows, (r) => r.id)));\n'
        "for (const run of [price, String]) run(1);\nexport const total = " + " + ".join(f"price({n})" for n in range(900)) + ";\n",
        "made/ts/shop.test.ts": 'import { Problem as Real } from "./shop";\n\ntest("a", () => {\n  class Problem {\n    code = 2;\n  }\n'
        "  new Problem().code;\n  new Real().code;\n});\n",
        "made/ts/asks.ts": 'export function send(path: string, { base = "/api" }: { base?: string } = {}) {\n  return fetch(base + path);\n}\n'
        'export function page(beta: boolean) {\n  let base: string | undefined;\n  if (beta) base = "/v2";\n  return send("/orders", { base });\n}\n',
        "made/ts/server.ts": 'import express from "express";\n\nconst app = express();\napp.get("/api/orders", (q, r) => r.json([]));\n'
        'app.get("/v2/orders", (q, r) => r.json([]));\napp.listen(1);\n',
        "made/ts/bus.ts": 'import { price, url } from "./shop";\n\ndeclare const bus: { on(name: string, runs: object): void };\n'
        'bus.on("order:done", { before: () => price(1, 2), after: () => url(1) });\n',
        "made/ts/finish.ts": 'export const finish = (bus: { emit(name: string): void }) => bus.emit("order:done");\n',
        "made/ts/upload.ts": "export class Upload {\n  pipe(to: unknown) {\n    return to;\n  }\n}\n",
        "made/ts/hands.ts": 'import { Upload } from "./upload";\n\nconst up = new Upload();\nexport function hand(to: { pipe(from: unknown): void }) {\n'
        "  to.pipe(up);\n  up.pipe(to);\n}\n",
        "made/ts/kinds.ts": 'import { Upload } from "./upload";\n\nexport const kinds = { one: Upload };\n',
        "made/ts/Tile.vue": setup if changed else options,
        "made/ts/uses.ts": 'import Tile from "./Tile.vue";\n\nexport const shown = [Tile];\n',
    }


def _go(changed: bool) -> Files:
    listed = "# example.net/mid v1.0.0\n## explicit\nexample.net/mid\n"
    rows = "".join(f"\t{{ID: {n}, Run: func() int {{ return Price({n}{', 2' if changed else ''}) }}}},\n" for n in range(MANY))
    files: Files = {
        "made/go/go.mod": "module made\n\ngo 1.24\n\nrequire (\n\texample.net/go-hooks v1.0.0\n\texample.net/mid v1.0.0\n)\n",
        "made/go/shop.go": f"package made\n\nfunc Price(n int{', rate int' if changed else ''}) int {{\n\treturn n * 2\n}}\n\nfunc url(n int) int {{ return n }}\n\n"
        "func Wide() {}\n\ntype Problem struct{ code int }\n\nfunc in() int {\n\ttype Problem struct{ code int }\n\treturn Problem{1}.code\n}\n",
        "made/go/use.go": 'package made\n\nimport "example.net/mid"\n\nfunc Use(s mid.Srv) { _ = s.Wide }\n',
        "made/go/rows.go": f"package made\n\nvar rows = []struct {{\n\tID  int\n\tRun func() int\n}}{{\n{rows}}}\n",
        "made/go/vendor/example.net/mid/a.go": 'package mid\n\nimport "example.net/go-hooks"\n\ntype Mux struct{ hooks.Handler }\n\n'
        "type Srv struct{ Wide Mux }\n",
        "made/go/vendor/modules.txt": listed,
    }
    if changed:  # a package arrives on which the library leans
        files["made/go/vendor/example.net/go-hooks/a.go"] = "package hooks\n\ntype Handler int\n"
        files["made/go/vendor/modules.txt"] = f"{listed}# example.net/go-hooks v1.0.0\n## explicit\nexample.net/go-hooks\n"
    return files


def _rust(changed: bool) -> Files:
    options = ", ".join(f'feature = "f{n}"' for n in range(600))
    rows = "".join(f"    Row {{ id: {n}, run: || price({n}{', 2' if changed else ''}) }},\n" for n in range(MANY))
    return {
        "made/rust/Cargo.toml": '[package]\nname = "made"\nversion = "0.1.0"\nedition = "2021"\n',
        "made/rust/src/lib.rs": "pub mod asks;\npub mod rows;\npub mod shop;\n",
        "made/rust/src/shop.rs": f"pub fn price(n: i32{', rate: i32' if changed else ''}) -> i32 {{\n    n * 2\n}}\npub fn url(n: i32) -> i32 {{\n    n\n}}\n"
        f"#[cfg(any({options}))]\npub fn size() -> i32 {{\n    price(1{', 2' if changed else ''})\n}}\n#[cfg(not(any({options})))]\npub fn size() -> i32 {{\n    2\n}}\n",
        "made/rust/src/rows.rs": f"use crate::shop::price;\npub struct Row {{\n    pub id: i32,\n    pub run: fn() -> i32,\n}}\npub const ROWS: &[Row] = &[\n{rows}];\n",
        "made/rust/src/asks.rs": "use crate::shop::size;\nmod a {\n    pub trait Total {\n        fn total(&self) -> i32;\n    }\n    impl Total for super::Price {\n"
        "        fn total(&self) -> i32 {\n            1\n        }\n    }\n}\nmod b {\n    pub trait Total {\n        fn total(&self) -> i32;\n    }\n"
        "    impl Total for super::Price {\n        fn total(&self) -> i32 {\n            2\n        }\n    }\n}\npub struct Price(pub i32);\nuse a::Total as _;\n"
        "macro_rules! once {\n    ($name:ident, $what:expr) => {\n        static $name: std::sync::LazyLock<i32> = std::sync::LazyLock::new(|| $what);\n    };\n}\n"
        "once!(SUM, Price(1).total());\npub fn all() -> i32 {\n    *SUM + size()\n}\n"
        '#[cxx::bridge]\nmod ffi {\n    extern "Rust" {\n        type Shop;\n    }\n}\npub struct Shop;\n',
    }


BY_LANGUAGE: dict[str, Callable[[bool], Files]] = {"python": _python, "typescript": _typescript, "go": _go, "rust": _rust}


def commits(repo: Path, language: str) -> Iterator[str]:
    """Lays the files of each of the two commits out, and gives what it is called."""
    for changed, name in ((False, "hard code arrives"), (True, "the hard code changes")):
        for path, text in (BY_LANGUAGE[language](changed) | _script("3" if changed else "2") | ({} if changed else _data())).items():
            file = repo / path
            if text is None:
                file.unlink()
            else:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text)
        yield name
