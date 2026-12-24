"""A line that names a symbol is left to the reader only where nothing settles what it means: what the language itself rules out is no
open line, and a line that can be a use stays one."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.types import TextContent

from code_intel.cli import cli
from code_intel.explorer.app import create_mcp_server
from code_intel.mcp.tools import unexplained
from code_intel.skills.sites import OPEN_CLASSES

GO = {
    "go.mod": "module shop\n\ngo 1.21\n\nrequire example.com/kit v1.0.0\n",
    "cart/cart.go": """package cart

import (
	"testing"

	"example.com/kit"
	"shop/price"
)

type Cart struct{ n int }

type box struct {
	price int
	Error string
}

func (c *Cart) price() int { return c.n }

func (c *Cart) Error() string { return "no" }

func (c *Cart) Total() int { return c.price() + price.Of(c.n) }

func Check(t *testing.T, tb testing.TB, k *kit.Log, err error) {
	t.Error("wrong")
	tb.Error("can be one")
	k.Error("not ours")
	_ = err.Error()
}

func Shadowed(t *testing.T, all []error) {
	for _, t := range all {
		_ = t.Error()
	}
}

func Names(b box) []string { return []string{"price"} }

func (b *box) Total() int { return b.price }

func Sum(b *box) int { return run(b.Total) + b.Total() }

func Twice(b *box, c *Cart) int { return run(b.Total) + run(c.Total) }

func run(f func() int) int { return f() }
""",
    "cart/more.go": """package cart

func Any(v interface{}, w box) int { return Made(v).price() + w.price }

func made() string { return "made" }

var Text = made()
""",
    "price/of.go": 'package price\n\nfunc Of(n int) int { return n }\n\nvar price = 3\n\nfunc Both(v map[string]int) int { return price + v["price"] }\n',
    "web/app.mjs": "export const n = cart.price()\n",
}
PYTHON = {
    "ids.py": "def make():\n    return 1\n",
    "walk.py": """from other import ids


def first(tree):
    def walk(node):
        return [walk(n) for n in node]

    def ids(node):
        return node

    return walk(tree), ids(tree)


def second(tree):
    def walk(node):
        return node

    return walk(tree)


def third(graph, walk):
    graph.walk(1)
    return getattr(graph, "walk")


def cached(f):
    def clear():
        return None

    f.clear = clear
    return f


def again(f):
    cached(f).clear()


def deep(n):
    return deep(n - 1) if n else 0


def named(deep, x):
    return x.deep()
""",
    "use.py": "from ids import make\nfrom pack.ids import other\nimport pack.ids\n\n\ndef go():\n    return make()\n",
    "pack/__init__.py": "",
    "pack/ids.py": "other = 1\n",
    "seed.py": "def main(argv):\n    return argv\n",
    "junit.py": "def main(argv):\n    return 1\n",
    "again.py": "from seed import main\n",
    "queue.py": "def join():\n    return 1\n",
    "waits.py": "import queue\n\nqueue.join()\nqueue.main([])\n",
    "own.py": "def main(argv):\n    return 2\n\n\nmain([])\n",
    "calls.py": """import unittest

import again
import junit
from junit import main


def one(thing):
    main([])
    junit.main([])
    unittest.main()
    again.main([])
    return thing.main([])
""",
    "through.py": "from again import main\n\nmain([])\n",
    "stars.py": "from again import *\n\nmain([])\n",
    "either.py": "try:\n    from seed import main\nexcept ImportError:\n    def main(argv):\n        return 3\n\n\nmain([])\n",
}
TYPESCRIPT = {
    "package.json": '{"name": "shop"}\n',
    "row.tsx": """export function Row(props: any) {
  return <b>{props.children}</b>
}

Row.displayName = 'Row'

export default Row
""",
    "page.tsx": """import {
  Row,
} from './row'

interface Shape {
  Row?: string
}

export function Page(shape: Shape) {
  return <Row>
    text
  </Row>
}
""",
    "price.ts": "export function price(n: number): number {\n  return n ? price(n - 1) : 0\n}\n",
    "about.ts": """import { other } from './kit/price'

export function outer(xs: number[]) {
  const price = (n: number) => n
  function hidden() {
    return 1
  }
  const late = (n: number) => n
  xs.forEach(late)
  return xs.map(price).length + hidden()
}

export function show(thing: any) {
  thing.hidden()
  return thing.price() + other
}
""",
    "kit/price.ts": "export const other = 1\n",
    "own.ts": "export function price(n: number) { return n }\nexport const two = price(2)\n",
    "take.ts": "import { price } from './own'\nexport const wrapped = [price].map(f => f(1))\n",
    "hand.ts": "import { price } from './price'\nexport const wrapped = [price].map(f => f(1))\n",
    "main.ts": "export function main() {\n  return 1\n}\n",
    "layout.tsx": 'export function Layout() {\n  return <main id="a"><main /></main>\n}\n',
    "block.ts": "export class Block {\n  render() {\n    return 1\n  }\n}\n",
    "block.test.ts": "import {\n  render,\n} from 'kit'\n\nrender()\n",
}
RUST = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": """pub mod price;
use crate::price::{
    count,
    total,
};

pub struct Bill {
    pub total: u32,
}

pub fn first() -> u32 {
    fn inner() -> u32 { 1 }
    inner() + total() + count()
}

pub fn second(thing: &dyn Fn() -> u32) -> u32 {
    fn inner() -> u32 { 2 }
    inner() + thing()
}
""",
    "src/price.rs": "pub fn total() -> u32 { 1 }\npub fn count() -> u32 { 2 }\npub fn price() -> u32 { 3 }\n",
}
PROJECTS = {"go": GO, "python": PYTHON, "typescript": TYPESCRIPT, "rust": RUST}


def build(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    result = CliRunner().invoke(cli, ["build", "--repo", str(root), "--db", str(root / "graph.db")])
    assert result.exit_code == 0, result.output
    return root


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return {language: build(tmp_path_factory.mktemp(language), files) for language, files in PROJECTS.items()}


def left_open(root: Path, symbol: str) -> set[str]:
    """The lines that the reader has to decide."""
    asked = CliRunner().invoke(cli, ["sites", symbol, "--db", str(root / "graph.db"), "--repo", str(root), "--tests", "--json"])
    assert asked.exit_code == 0, asked.output
    hits = json.loads(asked.output)["hits"]
    return {f"{hit['path']}: {hit['code']}" for hit in hits if hit["cls"] in OPEN_CLASSES}


@pytest.mark.parametrize(
    ("language", "symbol", "expected"),
    [
        # A small letter: no other package can name it (Go specification, Exported identifiers). In its own package a value of any type can be a
        # Cart, but the field `price int` of a box holds no method. A string and another language can ask for it from everywhere.
        (
            "go",
            "cart/cart.go:Cart.price:Method",
            {
                "cart/more.go: func Any(v interface{}, w box) int { return Made(v).price() + w.price }",
                'cart/cart.go: func Names(b box) []string { return []string{"price"} }',
                'price/of.go: func Both(v map[string]int) int { return price + v["price"] }',
                "web/app.mjs: export const n = cart.price()",
            },
        ),
        # What another package has under the name is linked to its own.
        ("go", "cart/more.go:made:Function", {'cart/more.go: func made() string { return "made" }'}),
        (
            "go",
            "cart/cart.go:Cart.Error:Method",
            {
                'cart/cart.go: t.Error("wrong")',
                'cart/cart.go: tb.Error("can be one")',
                'cart/cart.go: k.Error("not ours")',
                "cart/cart.go: _ = err.Error()",
                "cart/cart.go: _ = t.Error()",
            },
        ),
        # The links say of which type each value is.
        ("go", "cart/cart.go:Cart.Total:Method", set()),
        # What a function defines for itself is named in that function alone, and so is another one's of the same name.
        ("python", "walk.py:first.walk:Function", {"walk.py: return [walk(n) for n in node]", 'walk.py: return getattr(graph, "walk")'}),
        ("python", "walk.py:first.ids:Function", set()),
        # Unless it is handed on: then what holds it has it under its name.
        ("python", "walk.py:cached.clear:Function", {"walk.py: f.clear = clear", "walk.py: cached(f).clear()"}),
        # The links know what each file imports, by whatever way.
        ("python", "seed.py:main:Function", {"calls.py: return thing.main([])", "calls.py: unittest.main()", "waits.py: queue.main([])"}),
        ("python", "walk.py:deep:Function", {"walk.py: return deep(n - 1) if n else 0", "walk.py: return x.deep()"}),
        (
            "typescript",
            "price.ts:price:Function",
            {
                "about.ts: return thing.price() + other",
                "price.ts: return n ? price(n - 1) : 0",
            },
        ),
        # An import over several lines, the end of an element, an export of its own file and the field of a type.
        ("typescript", "row.tsx:Row:Component", {"row.tsx: Row.displayName = 'Row'"}),
        ("typescript", "about.ts:outer.hidden:Function", set()),
        ("typescript", "main.ts:main:Function", set()),  # an element with a small letter is one of the page (JSX, intrinsic elements)
        # What a function defines for itself and hands on is used there, and is no other name of the kind.
        ("typescript", "about.ts:outer.late:Function", set()),
        ("rust", "src/price.rs:total:Function", set()),
        ("rust", "src/lib.rs:first.inner:Function", set()),
    ],
)
def test_only_what_nothing_settles_is_open(built: dict[str, Path], language: str, symbol: str, expected: set[str]) -> None:
    assert left_open(built[language], symbol) == expected


def callers(root: Path, symbol: str) -> str:
    return told(root, "callers", symbol)


def told(root: Path, tool: str, symbol: str) -> str:
    asked = asyncio.run(create_mcp_server(root / "graph.db", repo_path=root).call_tool(tool, {"symbol": symbol}))
    blocks = asked[0] if isinstance(asked, tuple) else asked
    return "".join(block.text for block in blocks if isinstance(block, TextContent))


@pytest.mark.parametrize(
    ("symbol", "named"),
    [
        ("block.ts:Block.render:Method", []),  # what an import brings in is no method
        ("row.tsx:Row:Component", []),  # what its own file gives out is it
    ],
)
def test_callers_lists_no_line_that_is_settled(built: dict[str, Path], symbol: str, named: list[str]) -> None:
    _, _, after = callers(built["typescript"], symbol).partition("no link says what is meant there:\n")
    assert [line for line in after.partition("\n\n")[0].splitlines() if line] == named


#: Forms in which a line is a use though something near it looks as if the name meant another thing: each stays open.
FORMS: dict[str, tuple[dict[str, str], str, set[str]]] = {
    "a function of a function, given out by shorthand": (
        {
            "cart.ts": "export function useCart() {\n  const addItem = (n: number) => n\n  return { addItem }\n}\n",
            "page.ts": "export const go = (cart: any) => cart.addItem(1)\nexport const fake = { addItem: 1 }\n",
        },
        "cart.ts:useCart.addItem:Function",
        {"page.ts: export const go = (cart: any) => cart.addItem(1)", "page.ts: export const fake = { addItem: 1 }"},
    ),
    "the parameter of a function's type": (
        {
            "price.ts": "export function price(n: number) { return n }\n",
            "row.ts": "import * as kit from './kit'\nexport function row(show: (price: string) => void) {\n  return kit.all(price)\n}\n",
            "kit.ts": "export const all = (f: any) => f\n",
        },
        "price.ts:price:Function",
        {"row.ts: return kit.all(price)"},
    ),
    "a variable that is filled later": (
        {
            "price.ts": "export function price(n: number) { return n }\n",
            "late.ts": "export function late(load: any) {\n  let price: any\n  load(() => { ({ price } = load()) })\n  return () => price(1)\n}\n",
        },
        "price.ts:price:Function",
        {"late.ts: return () => price(1)"},
    ),
    "a parameter with a value of its own, and one that gets a new one": (
        {
            "price.js": "function price(n) { return n }\nexports.price = price\n",
            "use.js": "function a(kit, price = kit.price) {\n  return price(1)\n}\nfunction b(kit, price) {\n  price = kit.price\n  return price(2)\n}\n",
        },
        "price.js:price:Function",
        {"use.js: return price(1)", "use.js: return price(2)", "use.js: function a(kit, price = kit.price) {", "use.js: price = kit.price"},
    ),
    "a module that is the function": (
        {
            "price.js": "function price(n) { return n }\nmodule.exports = price\n",
            "a.js": "const cost = require('./price')\nmodule.exports = [1].map((n) => cost(n))\n",
            "b.js": "module.exports = { cost: require('./price') }\n",
        },
        "price.js:price:Function",
        {"a.js: const cost = require('./price')", "b.js: module.exports = { cost: require('./price') }"},
    ),
    "a member with a variable of the same name in it": (
        {
            "api.ts": "export const api = {\n  add: (n: number) => {\n    const add = n + 1\n    return { add }\n  },\n}\n",
            "use.ts": "export const go = (s: any) => s.api.add(1)\n",
        },
        "api.ts:api.add:Function",
        {"use.ts: export const go = (s: any) => s.api.add(1)"},
    ),
    "Go: the same name for another value, a type parameter, a type of another module": (
        {
            "go.mod": "module shop\n\ngo 1.21\n\nrequire example.com/kit v1.0.0\n",
            "ev/ev.go": """package ev

import (
	"example.com/kit"
	"fmt"
	"testing"
)

type Cart struct{ n int }

func (c *Cart) Error() string { return "cart" }

func Switch(t *testing.T, v any) any {
	switch t := v.(type) {
	case error:
		return t.Error()
	}
	return nil
}

func Shown[T error](t T) string { return t.Error() }

func Visit(t fmt.Stringer, visit func(t *testing.T)) any { return t.(error).Error() }

func Log(e *kit.Entry) string { return e.Error() }
""",
        },
        "ev/ev.go:Cart.Error:Method",
        {
            "ev/ev.go: return t.Error()",
            "ev/ev.go: func Shown[T error](t T) string { return t.Error() }",
            "ev/ev.go: func Visit(t fmt.Stringer, visit func(t *testing.T)) any { return t.(error).Error() }",
            "ev/ev.go: func Log(e *kit.Entry) string { return e.Error() }",
        },
    ),
    "Go: a table that a string leads into": (
        {
            "go.mod": "module shop\n\ngo 1.21\n",
            "file/file.go": """package file

var table = map[string]func(int) int{"price": price}

func price(n int) int { return n }

func Call(name string, n int) int { return table[name](n) }
""",
            "web/web.go": 'package web\n\nimport "shop/file"\n\nfunc Page() int { return file.Call("price", 1) }\n',
        },
        "file/file.go:price:Function",
        {'web/web.go: func Page() int { return file.Call("price", 1) }'},
    ),
    "Python: a name of the library that is set anew": (
        {
            "nap.py": "import time\n\n\ndef sleep(n):\n    return n\n\n\ndef put():\n    time.sleep = sleep\n",
            "wait.py": "import time\n\n\ndef wait():\n    time.sleep(3)\n",
        },
        "nap.py:sleep:Function",
        {"nap.py: time.sleep = sleep", "wait.py: time.sleep(3)"},
    ),
    "Python: a name of the library that is set anew by a string": (
        {
            "nap.py": "def sleep(n):\n    return n\n",
            "test_wait.py": "import time\n\nfrom nap import sleep\n\n\ndef test_wait(monkeypatch):\n    monkeypatch.setattr(time, 'sleep', sleep)\n    time.sleep(1)\n",
        },
        "nap.py:sleep:Function",
        {"test_wait.py: time.sleep(1)"},
    ),
    "Python: another value under the name of a module": (
        {
            "jobs.py": "import queue\n\n\nclass Queue:\n    def join(self):\n        return 1\n\n\ndef drain(pool):\n    with pool() as queue:\n        queue.join()\n",
        },
        "jobs.py:Queue.join:Method",
        {"jobs.py: queue.join()"},
    ),
    "what is taken out of a module that is loaded late": (
        {
            "price.ts": "export function price(n: number) { return n }\n",
            "late.ts": "export const late = () =>\n  import('./price').then(({ price }) => {\n    return price(1)\n  })\n",
        },
        "price.ts:price:Function",
        {"late.ts: return price(1)"},
    ),
    "a class that stands in for another, with a field for the method": (
        {
            "user.ts": "export class UserService {\n  getUser(id: number) { return id }\n}\n",
            "user.spec.ts": "class MockUserService { getUser = jest.fn() }\nexport const all = [{ provide: 'x', useClass: MockUserService }]\n",
        },
        "user.ts:UserService.getUser:Method",
        {"user.spec.ts: class MockUserService { getUser = jest.fn() }"},
    ),
    "a key in quotes with a variable of the same name in it": (
        {
            "api.ts": "export const api = {\n  'addItem': async (n: number) => { const addItem = await load('x'); return addItem(n) },\n}\n",
            "use.ts": "export const go = (k: any) => k.addItem(1)\n",
        },
        "api.ts:api.addItem:Function",
        {"use.ts: export const go = (k: any) => k.addItem(1)"},
    ),
    "Go: the tag of a field, by which a table is asked": (
        {
            "go.mod": "module shop\n\ngo 1.21\n",
            "file/file.go": """package file

func price(n int) int { return n }

func init() { Register("price", price) }

type Cart struct {
	N int `validate:"price"`
}
""",
        },
        "file/file.go:price:Function",
        {'file/file.go: N int `validate:"price"`'},
    ),
    "Go: a function that a directive gives to C": (
        {
            "go.mod": "module shop\n\ngo 1.21\n",
            "c/c.go": 'package c\n\nimport "C"\n\n//export price\nfunc price(n C.int) C.int { return n }\n',
            "c/web.js": "export const p = lib.price(1)\n",
            "web/web.js": "export const p = lib.price(1)\n",
        },
        "c/c.go:price:Function",
        {"web/web.js: export const p = lib.price(1)"},
    ),
    "all that a module gives, given out": (
        {"price.ts": "export function price(n: number) { return n }\n", "index.ts": "export * from './price'\n"},
        "price.ts:price:Function",
        {"index.ts: export * from './price'"},
    ),
    "Python: a module of the library, replaced as a whole": (
        {
            "worker.py": "import time\n\n\ndef run():\n    time.sleep(3)\n",
            "test_worker.py": "import worker\n\n\nclass FakeTime:\n    def sleep(self, n):\n        return n\n\n\ndef test_run(monkeypatch):\n    monkeypatch.setattr(worker, 'time', FakeTime())\n    worker.run()\n",
        },
        "test_worker.py:FakeTime.sleep:Method",
        {"worker.py: time.sleep(3)"},
    ),
    "Go: a function that runs in another package under a parameter of its name": (
        {
            "go.mod": "module shop\n\ngo 1.21\n",
            "srv/srv.go": """package srv

import "shop/middleware"

func handler(n int) int { return n }

func Routes() int { return middleware.Log(handler)(1) }
""",
            "middleware/log.go": """package middleware

func Log(handler func(int) int) func(int) int {
	return func(n int) int { return handler(n) }
}
""",
        },
        "srv/srv.go:handler:Function",
        {"middleware/log.go: return func(n int) int { return handler(n) }"},
    ),
    "Go: a function that is given to another language": (
        {
            "go.mod": "module shop\n\ngo 1.21\n",
            "main.go": 'package main\n\nimport "syscall/js"\n\nfunc add(this js.Value, args []js.Value) any { return nil }\n\nfunc main() { js.Global().Set("add", js.FuncOf(add)) }\n',
            "web/app.js": "export const three = add(1, 2)\n",
        },
        "main.go:add:Function",
        {"web/app.js: export const three = add(1, 2)"},
    ),
    "a name with a dollar": (
        {
            "kit.ts": "export function make() {\n  const $price = (n: number) => n\n  return { $price }\n}\n",
            "use.ts": "export const go = (kit: any) => kit.$price(1)\n",
        },
        "kit.ts:make.$price:Function",
        {"use.ts: export const go = (kit: any) => kit.$price(1)"},
    ),
    "a name with other letters than those of ASCII": (
        {
            "kit.ts": "export function make() {\n  const größé = (n: number) => n\n  return { größé }\n}\n",
            "use.ts": "export const go = (kit: any) => kit.größé(1)\n",
        },
        "kit.ts:make.größé:Function",
        {"use.ts: export const go = (kit: any) => kit.größé(1)"},
    ),
    "Go: a chain over two lines": (
        {
            "go.mod": "module shop\n\ngo 1.21\n",
            "ev/ev.go": """package ev

type Cart struct{}

func (c *Cart) Open() error { return nil }

type Files struct{ n int }

func (f *Files) Open() error { return nil }

func wrap(f func() error) *Files { return nil }

func with(f func() error) error { return f() }

func Run(v any) error {
	return with(wrap(made(v).Open).
		Open)
}
""",
        },
        "ev/ev.go:Cart.Open:Method",
        {"ev/ev.go: return with(wrap(made(v).Open)."},
    ),
    "Python: all local names handed on": (
        {
            "mod.py": "def make():\n    def walk(n):\n        return n\n    return locals()\n",
            "use.py": "import mod\n\nmod.make()['walk'](1)\n",
        },
        "mod.py:make.walk:Function",
        {"use.py: mod.make()['walk'](1)"},
    ),
    "Rust: a pattern that names a type, and a function that sees no variable around it": (
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": """mod kit;

pub fn outer(n: u32) -> u32 {
    let total = 1;
    fn helper(n: u32) -> u32 {
        run(total) + n
    }
    helper(n) + total
}

pub fn run(f: fn() -> u32) -> u32 { f() }
""",
            "src/kit.rs": "pub fn total() -> u32 { 1 }\n",
        },
        "src/kit.rs:total:Function",
        {"src/lib.rs: run(total) + n"},
    ),
}


def test_another_repository_of_the_graph_can_ask_for_it_by_a_string(tmp_path: Path) -> None:
    """A service in Go and its web client in one graph: each is searched by itself, and in the client nothing shows what the service gives out."""
    repos = {
        "api": {
            "go.mod": "module shop\n\ngo 1.21\n",
            "rpc/rpc.go": """package rpc

var methods = map[string]func(int) int{"price": price}

func price(n int) int { return n }

func Call(name string, n int) int { return methods[name](n) }
""",
        },
        "web": {
            "src/api.ts": "export const cost = (rpc: any) => rpc.call('price', 1)\n",
            "src/sum.js": "export const sum = () => price(1)\n",
        },
    }
    for repo, files in repos.items():
        for name, text in files.items():
            (tmp_path / repo / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / repo / name).write_text(text)
        subprocess.run(["git", "init", "-q", "."], cwd=tmp_path / repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=tmp_path / repo, check=True)
    both = "".join(f'[[repos]]\nname = "{repo}"\npath = "../{repo}"\n\n' for repo in repos)
    root = build(tmp_path / "all", {".code-intel.toml": both})
    for tool in ("callers", "impact"):
        said = told(root, tool, "api/rpc/rpc.go:price:Function")
        assert "web/src/api.ts" in said and "web/src/sum.js" in said and "Whole" not in said


def test_impact_is_not_whole_where_the_file_itself_gives_it_out(tmp_path: Path) -> None:
    files = {
        "price.ts": "function price(n: number) { return n }\nexport { price }\n",
        "use.ts": "import { price } from './price'\nexport const two = () => price(2)\n",
    }
    said = told(build(tmp_path, files), "impact", "price.ts:price:Function")
    assert "- `price`: price.ts: 2" in said and "Whole" not in said


def test_impact_of_a_name_says_what_can_be_one_of_its_symbols(tmp_path: Path) -> None:
    files = {
        "a.py": "def first(tree):\n    def walk(n):\n        return n\n    return walk(tree)\n",
        "b.py": "def walk(n):\n    return n\n",
        "use.py": "def third(graph):\n    return graph.walk(1)\n",
    }
    root = build(tmp_path, files)
    assert "`walk`: use.py: 2" in told(root, "impact", "walk")
    assert "use.py" not in told(root, "impact", "a.py:first.walk:Function")


def test_impact_names_each_symbol_that_it_did_not_look_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Of two symbols of a name one can be looked at and the other not: then the name is not done with."""
    monkeypatch.setattr(unexplained, "_MOST_SYMBOLS", 2)
    files = {
        "go.mod": "module shop\n\ngo 1.21\n",
        "c/c.go": "package c\n\nfunc Log() {}\n",
        "a/a.go": 'package a\n\nimport "shop/c"\n\ntype Cart struct{}\n\nfunc (x *Cart) close() { c.Log() }\n',
        "z/z.go": 'package z\n\nimport "shop/c"\n\ntype Bag struct{}\n\nfunc (x *Bag) close() { c.Log() }\n',
        "z/more.go": "package z\n\nfunc More(v any) { made(v).close() }\n",
    }
    said = told(build(tmp_path, files), "impact", "c/c.go:Log:Function")
    assert "Not looked at for lines without a link: `close`" in said and "Whole" not in said


def test_of_several_symbols_of_a_name_a_line_can_be_each(tmp_path: Path) -> None:
    """Asked for a name, `callers` gives all symbols of it. What one of them cannot be, another one can."""
    files = {
        "a.py": "def first(tree):\n    def walk(n):\n        return n\n    return walk(tree)\n",
        "b.py": "def walk(n):\n    return n\n",
        "use.py": "def third(graph):\n    return graph.walk(1)\n",
    }
    root = build(tmp_path, files)
    assert "- use.py:2" in told(root, "callers", "walk")
    assert "- use.py:2" not in told(root, "callers", "a.py:first.walk:Function")


def test_where_a_function_is_at_home_is_known_whatever_file_is_read_first(tmp_path: Path) -> None:
    """Each of the two files defines one function in a function, and calls a method of the other one's name."""

    def file(outer: str, inner: str, other: str) -> str:
        return (
            f"from lib import shared\n\n\ndef {outer}(tree):\n    def {inner}(n):\n        return shared(n)\n\n    return {inner}(tree)\n"
            f"\n\ndef {outer}_other(kit):\n    return kit.{other}(1)\n"
        )

    files = {"a.py": file("first", "step", "walk"), "b.py": file("second", "walk", "step"), "lib.py": "def shared(n):\n    return n\n"}
    assert "Whole" in told(build(tmp_path, files), "impact", "lib.py:shared:Function")


@pytest.mark.parametrize("form", FORMS)
def test_a_line_that_can_be_a_use_stays_open(tmp_path: Path, form: str) -> None:
    files, symbol, expected = FORMS[form]
    assert expected <= left_open(build(tmp_path, files), symbol)
