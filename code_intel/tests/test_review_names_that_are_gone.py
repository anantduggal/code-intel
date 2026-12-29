"""Who still says the name of something that a change takes away. The review tells a model of it as a suspicion, and each has to be answered: so a line
is one only if it can mean what is gone. The same letters are often a variable, a word of a comment or an import that finds its file."""

from __future__ import annotations

import pytest

from code_intel.review import flows, ts_names
from code_intel.review.checks import check_removed_references
from code_intel.review.issues import from_graph, text_only
from code_intel.review.ways import relying
from code_intel.review.ways.links import Around
from code_intel.review.ways.meant import Meant

VIEW = """import { isView } from './checks';

export class DebugView {
  constructor(readonly raw: any) {}
  get tail_() { return this.raw[1]; }
  get tree() { return isView(this.raw); }
}

export function makeView(raw: any) { return new DebugView(raw); }

export interface Raw { size: number }
"""
CHECKS = "export function isView(x: any) { return !!x; }\n"
STAYS = "import { isView } from './checks';\n\nexport interface Raw { size: number }\n\nexport const other = isView(1);\n"

#: The lines of ``use.ts`` with ``# told`` behind them are suspicions, and no others are.
TYPESCRIPT = {
    "a variable and a parameter": "export function f(tail_: number) {\n  const tree = tail_ + 1;\n  return tree;\n}\n",
    "a comment": "// makeView gives a tree with tail_\n/* the tree\n * of a DebugView */\nexport const a = 1;\n",
    "a text": "export const a = `the tree\n  tail_ of it`;\nexport const b = 'tree';\n",
    "with another sign in front": "export interface Scope {\n  $$tree: any;\n}\nexport const f = (s: Scope) => s.$$tree;\n",
    "an import of what stands": "import { isView } from './checks';\nexport const a = isView(2);\n",
    "a variable of another file": "import { tree } from './forest';\nexport const a = tree;\n",
    "an import of what is gone": "import { makeView } from './view';  # told\nexport const a = makeView(1);  # told\n",
    "by another name": "import { makeView as mk } from './view';  # told\nexport const a = mk(1);  # told\n",
    "through its module": "import * as view from './view';\nexport const a = view.makeView(1);  # told\n",
    "asked for by a text": "export function f(v: any) {\n  if (!v.hasOwnProperty('tail_')) return 0;  # told\n  return (v as any as { tail_: number }).tail_;  # told\n}\n",
    "asked for by a text and in": "export const f = (v: any) => 'tree' in v;  # told\n",
    "of an object that nobody typed": "export const f = (v: any) => v.tree;\n",
}


@pytest.fixture
def told(git_repo):
    """The lines that are told as a suspicion, with every other place that is only shown, for a change of *old* to *new*."""

    def of(old: dict[str, str], new: dict[str, str]) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
        repo = git_repo("shop")
        for path, text in old.items():
            repo.write(path, text)
        repo.commit("before")
        for path, text in new.items():
            repo.write(path, text)
        repo.commit("after")
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
            assert report.context is not None
            places = list(relying._gone(report.context, Around(report.context)))
        return {(p.path, n) for p in places if p.claims for n in p.lines}, {(p.path, n) for p in places if not p.claims for n in p.lines}

    return of


def _marked(text: str) -> tuple[str, set[int]]:
    lines = text.split("\n")
    return "\n".join(line.partition("  # told")[0] for line in lines), {n for n, line in enumerate(lines, 1) if "  # told" in line}


@pytest.mark.parametrize("use", TYPESCRIPT.values(), ids=TYPESCRIPT)
def test_only_what_can_mean_it_is_told_in_typescript(told, use):
    text, lines = _marked(use)
    files = {"checks.ts": CHECKS, "forest.ts": "export const tree = 1;\n", "use.ts": text}
    if "forest" not in use:  # a definition of that name that stands: then the name is not gone
        del files["forest.ts"]
    suspicions, _ = told(files | {"view.ts": VIEW}, {"view.ts": STAYS})
    assert suspicions == {("use.ts", n) for n in lines}


@pytest.mark.parametrize("extra", [0, 100])
def test_only_the_names_used_for_a_lost_import_are_checked_for_shadowing(told, monkeypatch, extra):
    use = """import { makeView as mk } from './view';
export const first = mk(1);
export function local(mk: () => number) { return mk(); }
export const last = mk(2);
"""
    use += "".join(f"const other{i} = {i};\n" for i in range(extra))
    asked, rebound = [], ts_names.is_rebound

    def counted(node):
        asked.append(node.text)
        return rebound(node)

    monkeypatch.setattr(ts_names, "is_rebound", counted)
    suspicions, _ = told({"view.ts": VIEW, "checks.ts": CHECKS, "use.ts": use}, {"view.ts": STAYS})
    assert suspicions == {("use.ts", n) for n in (1, 2, 4)}
    assert set(asked) == {b"mk"}
    assert len(asked) <= 8  # three uses and one parameter declaration, by link and by name


OTHERS = {
    "python": (
        {"cart.py": "import json\n\n\ndef total_of(items): ...\n\n\nclass Cart:\n    def encode(self): ...\n", "log.py": "import json\n"},
        {"cart.py": "import json\n\n\nclass Cart: ...\n"},
        "from cart import total_of  # told\n\n\ndef f(name, encode):\n    # total_of was here\n    name.encode('utf8')\n    return total_of(encode)  # told\n",
        "use.py",
    ),
    "go": (
        {"go.mod": "module shop\n\ngo 1.22\n", "cart.go": 'package shop\n\nimport "fmt"\n\nfunc TotalOf(n int) int { fmt.Println(n); return n }\n\ntype Cart struct{}\n\nfunc (c Cart) Title() {}\n\nfunc Stay() {}\n', "docs/usage.txt": 'run "TotalOf" to see it\n'},
        {"cart.go": "package shop\n\ntype Cart struct{}\n\nfunc Stay() {}\n"},
        'package shop\n\nimport "strings"\n\n// TotalOf was here\nfunc f(TotalOf int) int { return TotalOf }\n\nfunc g() int { return TotalOf(1) }  # told\n\nfunc h(c Cart) { c.Title() }  # told\n\nfunc i() string { return strings.Title("a") }\n',
        "use.go",
    ),
    "rust": (
        {"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": "pub mod cart;\npub mod usage;\n", "src/cart.rs": "pub fn total_of(n: i32) -> i32 { n }\npub fn stay() {}\n"},
        {"src/cart.rs": "pub fn stay() {}\n"},
        "use crate::cart::total_of;  # told\n\n// total_of was here\npub fn f(total_of: i32) -> i32 { total_of }\n\npub fn g() -> i32 { total_of(1) }  # told\n",
        "src/usage.rs",
    ),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new", "use", "path"), OTHERS.values(), ids=OTHERS)
def test_only_what_can_mean_it_is_told_in_other_languages(told, old, new, use, path):
    text, lines = _marked(use)
    suspicions, _ = told(old | {path: text}, new)
    assert suspicions == {(path, n) for n in lines}


KEYS = {
    "an event": ("on('order.paid', f)  # told\n", "emit('order.paid')\n", "emit('order_paid')\n"),
    "a line that is gone": ("on('order.paid', f)\n", "emit('order.paid')\n", ""),
    "a part of a longer text": ("say('order.paid :: now')\nx = 1\n", "emit('order.paid')\n", "emit('order_paid')\n"),
    "a name of its own": ("version = '1.2'\n", "emit('version')\n", "emit('release')\n"),
    "a comment": ("x = 1  # as 'order.paid' does\n", "emit('order.paid')\n", "emit('order_paid')\n"),
}


@pytest.mark.parametrize(("use", "was", "now"), KEYS.values(), ids=KEYS)
def test_a_text_in_whose_place_another_one_stands_is_told_where_a_text_is_just_that(told, use, was, now):
    text, lines = _marked(use)
    send = "def send(emit):\n    {}    return 1\n"
    suspicions, _ = told({"bus.py": send.format(was), "use.py": text}, {"bus.py": send.format(now)})
    assert suspicions == {("use.py", n) for n in lines}


#: Another definition of the name still stands: who means that one has lost nothing.
ANOTHER_STANDS = {
    "python": (
        {"a.py": "class A:\n    def shut(self): ...\n\n    def stay(self): ...\n", "b.py": "class B:\n    def shut(self): ...\n"},
        {"a.py": "class A:\n    def stay(self): ...\n"},
        "from a import A\nfrom b import B\n\n\ndef f():\n    A().shut()  # told\n    B().shut()\n",
        "use.py",
    ),
    "typescript": (
        {"a.ts": "export class A {\n  shut() {}\n  stay() {}\n}\n", "b.ts": "export class B {\n  shut() {}\n}\n"},
        {"a.ts": "export class A {\n  stay() {}\n}\n"},
        "import { A } from './a';\nimport { B } from './b';\nexport function f() {\n  new A().shut();  # told\n  new B().shut();\n}\n",
        "use.ts",
    ),
    "moved, and the import with it": (
        {"a.ts": "export function rate() { return 1; }\nexport const x = 1;\n", "b.ts": "export const y = 1;\n"},
        {"a.ts": "export const x = 1;\n", "b.ts": "export const y = 1;\nexport function rate() { return 2 + 1; }\n", "use.ts": "import { rate } from './b';\nexport const z = rate();\n"},
        "import { rate } from './a';\nexport const z = rate();\n",
        "use.ts",
    ),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new", "use", "path"), ANOTHER_STANDS.values(), ids=ANOTHER_STANDS)
def test_who_means_another_one_of_that_name_is_not_told(told, old, new, use, path):
    text, lines = _marked(use)
    suspicions, _ = told(old | {path: text}, new)
    assert suspicions == {(path, n) for n in lines}


#: What cannot be read means nothing else by that: what the file takes in, or the link of before, has to answer.
NOT_READ = {
    "python 2": (
        {"cart.py": "def total_of(items): ...\n\n\ndef stay(): ...\n"},
        {"cart.py": "def stay(): ...\n"},
        "from cart import total_of  # told\n\n\ndef f(x):\n    print x  # total_of\n    return total_of(x)  # told\n",
        "use.py",
    ),
    "typescript, in the middle of a change": (
        {"cart.ts": "export function totalOf(n: number) { return n; }\nexport const stay = 1;\n"},
        {"cart.ts": "export const stay = 1;\n", "use.ts": "import { totalOf } from './cart';\n\nexport const a = totalOf(1);\nexport const b = {{ x: ;\n"},
        "import { totalOf } from './cart';  # told\n\nexport const a = totalOf(1);  # told\nexport const b = 1;\n",
        "use.ts",
    ),
    "go, in the middle of a change": (
        {"go.mod": "module shop\n\ngo 1.22\n", "cart.go": "package shop\n\nfunc TotalOf(n int) int { return n }\n\nfunc Stay() {}\n"},
        {"cart.go": "package shop\n\nfunc Stay() {}\n", "use.go": "package shop\n\nfunc g() int { return TotalOf(1) }\n\nfunc h( {\n"},
        "package shop\n\nfunc g() int { return TotalOf(1) }  # told\n\nfunc h() {}\n",
        "use.go",
    ),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new", "use", "path"), NOT_READ.values(), ids=NOT_READ)
def test_a_file_that_cannot_be_read_does_not_fall_silent(told, old, new, use, path):
    text, lines = _marked(use)
    suspicions, _ = told(old | {path: text}, new)
    assert suspicions == {(path, n) for n in lines}


PY = (
    {"shop/tasks.py": "def charge(n):\n    return n\n\n\ndef tax(n):\n    return n * 2\n"},
    {"shop/tasks.py": "def tax(n):\n    return n * 2\n"},
)
CART = (
    {"src/cart.component.ts": "export class Cart {\n  charge() {\n    return 1;\n  }\n\n  tax() {\n    return 2;\n  }\n}\n"},
    {"src/cart.component.ts": "export class Cart {\n  tax() {\n    return 2;\n  }\n}\n"},
)
RUST = "pub struct Cart { pub n: i32 }\n\nimpl Cart {\n    pub fn charge(&self) -> i32 { self.n }\n    pub fn tax(&self) -> i32 { 2 }\n}\n"
CRATE = {"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": "pub mod cart;\npub mod run;\n"}
BOX = "package card\n\ntype Box struct {\n\tName int\n\tSize int\n}\n"
PY_CART = (
    {
        "shop/cart.py": "class Cart:\n    def __init__(self, kind=''):\n        self.kind = kind\n\n    def charge(self):\n        return 1\n\n    def tax(self):\n        return 2\n"
    },
    {"shop/cart.py": "class Cart:\n    def __init__(self, kind=''):\n        self.kind = kind\n\n    def tax(self):\n        return 2\n"},
)
#: Each names what went for certain (``# told``), or can (``# shown``): it is silent only where the line is shown to mean something else.
SAID = {
    "a task by its path": (*PY, "shop/run.py", "from celery import current_app\n\n\ndef go():\n    current_app.send_task('shop.tasks.charge')  # told\n"),
    "a table of names": (*PY, "shop/run.py", "HANDLERS = {'pay': 'shop.tasks:charge'}  # told\n"),
    "a setting": (*PY, "deploy.yaml", "handler: shop.tasks.charge  # told\n"),
    "an entry point": (*PY, "pyproject.toml", "[project.scripts]\npay = 'shop.tasks:charge'  # told\n"),
    "a script": (*PY, "run.sh", "#!/bin/sh\npython -c 'from shop.tasks import charge; charge(1)'  # told\n"),
    "another module of that name": (*PY, "deploy.yaml", "handler: shop.cards.charge  # shown\n"),
    "a member of a class": (*CART, "src/run.ts", "import { Cart } from './cart.component';\n\nconst CALL: keyof Cart = 'charge';  # told\n"),
    "a member by its class and a text": (
        *PY_CART, "shop/run.py",
        "from unittest.mock import patch\n\nfrom shop.cart import Cart\n\n\ndef go():\n    with patch.object(Cart, 'charge'):  # told\n        return getattr(Cart(), 'charge')  # told\n",
    ),
    "an object with the type of the class, where a class below has it": (
        PY_CART[0] | {"shop/big.py": "from shop.cart import Cart\n\n\nclass Big(Cart):\n    def charge(self):\n        return 3\n"}, PY_CART[1], "shop/run.py",
        "from shop.big import Big\nfrom shop.cart import Cart\n\n\ndef go(cart: Cart, big: Big):\n    big.charge()\n    return cart.charge()  # told\n",
    ),
    "texts beside the class": (
        *PY_CART, "shop/run.py",
        "from shop.cart import Cart\n\nHEADER = 'charge'  # shown\n\n\ndef go(row):\n    row.get('charge')  # shown\n    print(row['charge'])  # shown\n    return Cart('charge'), Cart(kind='charge')  # shown\n",
    ),
    "go, the value of a constant beside the class": (
        {"go.mod": "module shop\n\ngo 1.22\n", "card/box.go": BOX}, {"card/box.go": BOX.replace("\tName int\n", "")}, "main.go",
        'package main\n\nimport "shop/card"\n\nconst Header = "Name"  // shown\n\nfunc main() {\n\t_ = card.Box{Size: 1}\n}\n'.replace("// shown", "# shown"),
    ),
    "a text that can be it": (*CART, "src/run.ts", "export const WORDS = ['charge', 'pay'];  # shown\n"),
    "the template of the component": (*CART, "src/cart.component.html", '<button (click)="charge()">pay</button>  # told\n'),
    "another template": (*CART, "src/other.html", "<p>{{ cart.charge }}</p>  # shown\n"),
    "rust, by its type": (
        CRATE | {"src/cart.rs": RUST}, {"src/cart.rs": RUST.replace("    pub fn charge(&self) -> i32 { self.n }\n", "")}, "src/run.rs",
        'use crate::cart::Cart;\n\npub fn go(c: &Cart) -> i32 {\n    println!("{}", c.charge());  # told\n    c.charge()  # told\n}\n',
    ),
    "go, a variable that is set": (
        {"go.mod": "module shop\n\ngo 1.22\n", "clock.go": "package shop\n\nvar now = 1\n\nfunc Stay() {}\n"}, {"clock.go": "package shop\n\nfunc Stay() {}\n"}, "use.go",
        "package shop\n\nfunc f() { now = 2 }  # told\n",
    ),
    "go, a variable of its own": (
        {"go.mod": "module shop\n\ngo 1.22\n", "clock.go": "package shop\n\nvar now = 1\n\nfunc Stay() {}\n"}, {"clock.go": "package shop\n\nfunc Stay() {}\n"}, "use.go",
        "package shop\n\nfunc f() int {\n\tnow := 2\n\tnow = 3\n\treturn now\n}\n",
    ),
    "go, a field in a literal": (
        {"go.mod": "module shop\n\ngo 1.22\n", "card/box.go": BOX}, {"card/box.go": BOX.replace("\tName int\n", "")}, "main.go",
        'package main\n\nimport "shop/card"\n\nfunc main() {\n\tb := card.Box{Name: 1}  # told\n\t_ = b.Name  # told\n}\n',
    ),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new", "path", "use"), SAID.values(), ids=SAID)
def test_it_is_silent_only_where_the_line_means_something_else(told, old, new, path, use):
    shown = {n for n, line in enumerate(use.split("\n"), 1) if "  # shown" in line}
    text, lines = _marked(use.replace("  # shown", ""))
    suspicions, signposts = told(old | {path: text}, new)
    assert suspicions == {(path, n) for n in lines} and shown == {n for at, n in signposts if at == path}


ENV = 'def env_prop(name): ...\n\n\nclass {}:\n    total = env_prop(\n        "CART_TOTAL",\n    )\n'
WARNS = 'def warn(text): ...\n\n\ndef old():\n    warn(\n        "use the cart",\n    )\n'
READS = "def go(env, out):\n    out.append({})\n"
MARK = "class Mark:\n    def set_mark(self, n):\n        self.n = n\n\n    def stay(self):\n        return 1\n"
MARKED = "from shop.mark import Mark\n\n\ndef pick(kind): ...\n\n\nclass Cart(Mark):\n    def pay(self):\n        return 2\n\n\ndef make(kind=None):\n    return Cart()\n"
PICKED = MARKED.replace("return Cart()", "return pick(kind)")  # what it gives, nobody can follow any more
UNTYPED = "from shop.cart import make\n\n\ndef go():\n    rv = make()\n    rv.set_mark(1)\n"
MIXIN = "def prop(x): ...\n\n\nclass Mark:\n    changed_at = prop('Changed')\n\n    def __init__(self):\n        self.head = {}\n\n    def stay(self):\n        return 1\n"
NO_MIXIN = "def prop(x): ...\n\n\nclass Mark:\n    def stay(self):\n        return 1\n"
NO_MARK = {"shop/mark.py": "class Mark:\n    def stay(self):\n        return 1\n"}
TRAIT = {"Cargo.toml": CRATE["Cargo.toml"], "src/lib.rs": "pub mod shape;\npub mod run;\n"}
AREA = "pub trait Area {\n    fn area(&self) -> i32;\n    fn name(&self) -> i32;\n}\n"
BY_TRAIT = "use crate::shape::Area;\n\npub fn go(x: impl Area) -> i32 {\n    x.area()  # told\n}\n"
LOGIN = "class Login(dict):\n    @property\n    def user(self):\n        return self['user']\n\n    def stay(self):\n        return 1\n"
NO_USER = "class Login(dict):\n    def stay(self):\n        return 1\n"
USES_LOGIN = "from shop.login import Login\n\n\ndef go(login: Login):\n    return print(login.user)  # told\n"
FIELD = "class Lines:\n    items: list[bytes]\n\n    def stay(self):\n        return 1\n"
LOCAL = "from shop.lines import Lines\n\n\ndef go(env, start):\n    items = Lines()\n    return items(env, start)\n"
#: A name is gone if the whole change takes it away: one that it says or defines again elsewhere has moved. Beside each the same without that.
GONE_FROM_ALL = {
    "a key that moved": (
        {"shop/base.py": ENV.format("Base")}, {"shop/base.py": WARNS, "shop/cart.py": ENV.format("Cart")}, "shop/run.py", READS.format('env["CART_TOTAL"]'),
    ),
    "a key that nobody says any more": (
        {"shop/base.py": ENV.format("Base")}, {"shop/base.py": WARNS}, "shop/run.py", READS.format('env["CART_TOTAL"]').rstrip() + "  # told\n",
    ),
    "a key that a comment alone says": (
        {"shop/base.py": ENV.format("Base")}, {"shop/base.py": WARNS, "shop/cart.py": "# \"CART_TOTAL\" is \"TOTAL\" now\nx = 1\n"}, "shop/run.py",
        READS.format('env["CART_TOTAL"]').rstrip() + "  # told\n",
    ),
    "a method that moved": (
        {"shop/mark.py": MARK, "shop/cart.py": MARKED},
        NO_MARK | {"shop/cart.py": PICKED.replace("        return 2\n", "        return 2\n\n    def set_mark(self, n):\n        self.n = n\n")}, "shop/run.py", UNTYPED,
    ),
    "a method that went": (
        {"shop/mark.py": MARK, "shop/cart.py": MARKED}, NO_MARK | {"shop/cart.py": PICKED}, "shop/run.py", UNTYPED.replace("set_mark(1)", "set_mark(1)  # told"),
    ),
    "a field that moved": (
        {"shop/mark.py": MIXIN, "shop/cart.py": MARKED},
        {"shop/mark.py": NO_MIXIN, "shop/cart.py": PICKED.replace("class Cart(Mark):\n", "class Cart(Mark):\n    changed_at = prop('Changed')\n    head: dict\n\n    def __init__(self):\n        self.head = {}\n\n")},
        "shop/run.py", UNTYPED.replace("rv.set_mark(1)", "rv.changed_at = 1\n    rv.head.pop('x', None)"),
    ),
    "a field that went": (
        {"shop/mark.py": MIXIN, "shop/cart.py": MARKED}, {"shop/mark.py": NO_MIXIN, "shop/cart.py": PICKED},
        "shop/run.py", UNTYPED.replace("rv.set_mark(1)", "print(rv.changed_at)  # told\n    rv.head.pop('x', None)  # told"),
    ),
    "a method that moved to a class that is no such one": (
        {"shop/mark.py": MARK}, NO_MARK | {"shop/other.py": "class Other:\n    def set_mark(self, n):\n        self.n = n\n"}, "shop/run.py",
        "from shop.mark import Mark\n\n\ndef go():\n    Mark().set_mark(1)  # told\n",
    ),
    "a method that moved to one, of an object without a type": (
        {"shop/mark.py": MARK, "shop/cart.py": MARKED}, NO_MARK | {"shop/cart.py": PICKED, "shop/other.py": "class Other:\n    def set_mark(self, n):\n        self.n = n\n"}, "shop/run.py",
        UNTYPED.replace("set_mark(1)", "set_mark(1)  # told"),
    ),
    "a trait that moved": (
        TRAIT | {"src/shape/mod.rs": AREA}, {"src/shape/mod.rs": "mod area;\npub use self::area::Area;\n", "src/shape/area.rs": AREA}, "src/run.rs", BY_TRAIT.replace("  # told", ""),
    ),
    "a trait that lost it": (TRAIT | {"src/shape/mod.rs": AREA}, {"src/shape/mod.rs": AREA.replace("    fn area(&self) -> i32;\n", "")}, "src/run.rs", BY_TRAIT),
    "a class that answers every name now": (
        {"shop/login.py": LOGIN}, {"shop/login.py": NO_USER + "\n    def __getattr__(self, name):\n        return self.get(name)\n"}, "shop/run.py",
        USES_LOGIN.replace("  # told", ""),
    ),
    "a class that does not": ({"shop/login.py": LOGIN}, {"shop/login.py": NO_USER}, "shop/run.py", USES_LOGIN),
    "a variable with the name of a field": ({"shop/lines.py": FIELD}, {"shop/lines.py": FIELD.replace("    items: list[bytes]\n\n", "")}, "shop/run.py", LOCAL),
    "a variable that had a method of an object nobody can follow": (
        {"shop/mark.py": MARK, "shop/cart.py": MARKED}, NO_MARK | {"shop/cart.py": PICKED}, "shop/run.py",
        "from shop.cart import make\n\n\ndef go(env):\n    set_mark = make().set_mark  # told\n    return set_mark(env)\n",
    ),
    "a field": (
        {"shop/lines.py": FIELD}, {"shop/lines.py": FIELD.replace("    items: list[bytes]\n\n", "")}, "shop/run.py",
        "from shop.lines import Lines\n\n\ndef go(lines: Lines, env):\n    items = lines.items  # told\n    print(end=items)\n    return items(env)\n",
    ),
    "a stub and a new dict": (
        {"shop/auth.pyi": "class Auth:\n    realm: str\n    def stay(self) -> int: ...\n"}, {"shop/auth.pyi": "class Auth:\n    def stay(self) -> int: ...\n"}, "shop/auth.py",
        'class Auth:\n    def stay(self):\n        return 1\n\n\ndef as_dict(auth: Auth, realm):\n    return {"realm": realm}\n',
    ),
    "a word in a file of another kind": ({"setup.cfg": "[aliases]\ntest = pytest\n\n[wheel]\nuniversal = 1\n"}, {"setup.cfg": "[wheel]\nuniversal = 1\n"}, "ci.yml", "jobs:\n  test:\n    steps: 1\n"),
    "a word in one of the same kind": ({"app.yml": "timeout: 3\nname: a\n"}, {"app.yml": "name: a\n"}, "deploy/over.yml", "timeout: 5  # told\n"),
    "a setting that code asks for": ({"app.yml": "timeout: 3\nname: a\n"}, {"app.yml": "name: a\n"}, "run.py", "def go(cfg):\n    return cfg['timeout']  # told\n"),
    "a name in a file of another kind": ({"setup.cfg": "[env]\nCART_TOTAL = 1\n\n[wheel]\nuniversal = 1\n"}, {"setup.cfg": "[wheel]\nuniversal = 1\n"}, "ci.yml", "env:\n  CART_TOTAL: 2  # told\n"),
    "a helper that an untouched file still takes in": (
        {"shop/_inner.py": "def _clean(v):\n    return v\n\n\ndef stay():\n    return 1\n"}, {"shop/_inner.py": "def stay():\n    return 1\n"}, "shop/run.py",
        "from shop._inner import _clean  # told\n\n\ndef go(a, b):\n    a = _clean(a)  # told\n    b = _clean(b)  # told\n    return [a, b, _clean(a + b)]  # told\n",
    ),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new", "path", "use"), GONE_FROM_ALL.values(), ids=GONE_FROM_ALL)
def test_a_name_is_gone_if_the_whole_change_takes_it_away(told, old, new, path, use):
    text, lines = _marked(use)
    suspicions, _ = told(old | {path: text}, new)
    assert suspicions == {(path, n) for n in lines}


STATE = "export class Box {\n  state = 1;\n  size = 2;\n}\n"
#: A pattern takes a name out of an object: that asks for the member, where nobody wrote what the object is.
PATTERNS = {
    "a parameter": "app.get('/', ({ state }) => {  # told\n  return 1;\n});\n",
    "two of them, one under another name": "export const f = ({ size, state: now }) => now;  # told\n",
    "a variable": "export function f(ctx) {\n  const { state } = ctx;  # told\n  return 1;\n}\n",
    "what it gives, used below": "app.get('/', ({ state }) => {  # told\n  state.now = 1;  # told\n  return () => state['x'];  # told\n});\n",
    "... under another name": "app.get('/', ({ state: s }) => {  # told\n  s.now = 1;  # told\n});\n",
    "... bound anew inside": "app.get('/', ({ state }) => {  # told\n  return [1].map((state) => {\n    return state;\n  });\n});\n",
    "... by a variable": "export function f(ctx) {\n  const { state } = ctx;  # told\n  log(state);  # told\n}\n",
    "a parameter with a type": "import { Other } from './other';\nexport const f = ({ state }: Other) => state;\n",
    "an object with a type": "import { Other } from './other';\nexport function f(ctx: Other) {\n  const { state } = ctx;\n  return state;\n}\n",
    "what a library gives": "import { useStore } from 'store';\nexport function f() {\n  const { state } = useStore();\n  return state;\n}\n",
    "an object that is built": "export function f(state: number) {\n  return send({ state });\n}\n",
}  # fmt: skip


@pytest.mark.parametrize("use", PATTERNS.values(), ids=PATTERNS)
def test_a_pattern_asks_an_object_for_the_member(told, use):
    text, lines = _marked(use)
    suspicions, _ = told(
        {"box.ts": STATE, "other.ts": "export interface Other { size: number }\n", "use.ts": text},
        {"box.ts": STATE.replace("  state = 1;\n", "")},
    )
    assert suspicions == {("use.ts", n) for n in lines}


KIT = "pub struct Kit { pub n: usize }\n"
OF = "\nimpl From<%s> for Kit {\n    fn from(s: %s) -> Self { Kit { n: s.len() } }\n}\n"
MADE = "use crate::kit::Kit;\n\npub fn go(s: &str) -> usize {\n    Kit::from(s).n\n}\n"


@pytest.mark.parametrize(("now", "is_told"), [("(s)", True), ("(s.as_bytes())", False)], ids=["the line that had it", "it gives bytes now"])
def test_who_called_one_of_several_impls_that_is_gone(told, now, is_told):
    crate = {"Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": "pub mod kit;\npub mod run;\n"}
    left = KIT + OF % ("&[u8]", "&[u8]")
    said, _ = told(
        crate | {"src/kit.rs": left + OF % ("&str", "&str"), "src/run.rs": MADE},
        {"src/kit.rs": left, "src/run.rs": MADE.replace("(s)", now)},
    )
    assert (("src/run.rs", 4) in said) == is_told


DESK = {
    "py": "def rate(d):\n    return 3\n",
    "go": "package b\n\ntype Desk struct{ Rate int }\n\nfunc (d Desk) Charge() int { return 3 }\n",
}
CRATES = {"Cargo.toml": CRATE["Cargo.toml"], "src/lib.rs": "pub mod shop;\npub mod desk;\npub mod run;\n"}
SHOP_GO = "package a\n\ntype Shop struct {\n\tID   string\n\tRate int\n}\n\nfunc (s Shop) Charge() int { return 1 }\n\nfunc Stay() int { return 2 }\n"
SHOP_TS = "export interface Shop {\n  id: string;\n  rate: number;\n}\n"
DESK_TS = "export interface Desk {\n  rate: number;\n}\n"
#: Something goes, and its user stands in a file that the same change edits at another place, while something else has the name.
EDITED = {
    "a function of python": (
        {"shop.py": "def rate(s):\n    return 1\n\n\ndef stay(): ...\n", "desk.py": DESK["py"]},
        {"shop.py": "def stay(): ...\n"},
        "use.py",
        "from shop import rate\n\n\ndef go(s):\n    return rate(s)  # told\n\n\nOTHER = 1\n",
    ),
    "a method of python": (
        {"shop.py": "class Shop:\n    def rate(self):\n        return 1\n\n    def stay(self): ...\n", "desk.py": "class Desk:\n    def rate(self): ...\n"},
        {"shop.py": "class Shop:\n    def stay(self): ...\n"},
        "use.py",
        "from desk import Desk\nfrom shop import Shop\n\n\ndef go(s: Shop):\n    return s.rate()  # told\n\n\ndef other(d: Desk):\n    return d.rate()\n\n\nOTHER = 1\n",
    ),
    "a method of go": (
        {"go.mod": "module shop\n\ngo 1.22\n", "a/shop.go": SHOP_GO, "b/desk.go": DESK["go"]},
        {"a/shop.go": SHOP_GO.replace("func (s Shop) Charge() int { return 1 }\n\n", "")},
        "use/use.go",
        'package use\n\nimport "shop/a"\n\nfunc Go(s a.Shop) int { return s.Charge() }  # told\n\nvar OTHER = 1\n',
    ),
    "a field of go": (
        {"go.mod": "module shop\n\ngo 1.22\n", "a/shop.go": SHOP_GO, "b/desk.go": DESK["go"]},
        {"a/shop.go": SHOP_GO.replace("\tRate int\n", "")},
        "use/use.go",
        'package use\n\nimport "shop/a"\n\nfunc Go(s a.Shop) int { return s.Rate }  # told\n\nvar OTHER = 1\n',
    ),
    "a method of rust": (
        CRATES
        | {
            "src/shop.rs": "pub struct Shop;\n\nimpl Shop {\n    pub fn rate(&self) -> i32 { 1 }\n    pub fn stay(&self) {}\n}\n",
            "src/desk.rs": "pub struct Desk;\n\nimpl Desk {\n    pub fn rate(&self) -> i32 { 3 }\n}\n",
        },
        {"src/shop.rs": "pub struct Shop;\n\nimpl Shop {\n    pub fn stay(&self) {}\n}\n"},
        "src/run.rs",
        "use crate::shop::Shop;\n\npub fn go(s: &Shop) -> i32 {\n    s.rate()  # told\n}\n\npub const OTHER: i32 = 1;\n",
    ),
    "a property of typescript": (
        {"shop.ts": SHOP_TS, "desk.ts": DESK_TS},
        {"shop.ts": SHOP_TS.replace("  rate: number;\n", "")},
        "use.ts",
        "import type { Desk } from './desk';\nimport type { Shop } from './shop';\nexport const go = (s: Shop) => s.rate;  # told\nexport const other = (d: Desk) => d.rate;\nexport const OTHER = 1;\n",
    ),
    "in the file of the definition": (
        {"desk.ts": DESK_TS, "shop.ts": SHOP_TS},
        {},
        "shop.ts",
        SHOP_TS + "export const go = (s: Shop) => s.rate;  # told\nexport const OTHER = 1;\n",
    ),
    "a name that is a piece of the one on the line": (
        {"shop.py": "from typing import Callable\n\nRule = Callable[..., int]\nRuleMap = dict[str, Rule]\n"},
        {"shop.py": "from typing import Callable\n\nLaw = Callable[..., int]\nRuleMap = dict[str, Law]\n"},
        "use.py",
        "from shop import RuleMap\n\n\ndef go(rules: RuleMap) -> RuleMap:  # each Rule of it\n    return rules\n\n\nOTHER = 1\n",
    ),
    "a constant that a package has now": (
        {},
        {},
        "tls.py",
        "NO_TICKET = 0\n\ntry:\n    from ssl import OP_ALL\nexcept ImportError:\n    OP_ALL = 0\n\n\ndef go():\n    return NO_TICKET\n\n\nOTHER = 1\n",
    ),
    "it moved, and its user takes it from there": (
        {"shop.py": "def rate(s):\n    return 1\n\n\ndef stay(): ...\n", "desk.py": "def stay(): ...\n"},
        {"shop.py": "from desk import rate\n\n\ndef stay(): ...\n", "desk.py": "def rate(s):\n    return 1\n\n\ndef stay(): ...\n"},
        "use.py",
        "from shop import rate\n\n\ndef go(s):\n    return rate(s)\n\n\nOTHER = 1\n",
    ),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new", "path", "use"), EDITED.values(), ids=EDITED)
def test_who_uses_what_is_gone_is_told_in_a_file_that_the_change_edits_elsewhere(told, old, new, path, use):
    text, _ = _marked(use)
    after = text.replace("OTHER = 1", "OTHER = 2").replace("OTHER: i32 = 1", "OTHER: i32 = 2")
    marks = {line.partition("  # told")[0] for line in use.split("\n") if "  # told" in line}
    if path in old:  # the user stands in the file that loses it
        after = after.replace("  rate: number;\n", "")
    after = (
        after.replace("NO_TICKET = 0\n\n", "")
        .replace("import OP_ALL", "import OP_ALL, NO_TICKET")
        .replace("OP_ALL = 0", "OP_ALL = NO_TICKET = 0")
    )
    suspicions, _ = told(old | {path: text}, new | {path: after})
    assert suspicions == {(path, n) for n, line in enumerate(after.split("\n"), 1) if line in marks}


def test_removed_names_share_one_line_map_for_a_renamed_file(git_repo, monkeypatch):
    repo = git_repo()
    use = "from shop import tax, total\n\n\ndef due():\n    price = total()\n    return price + tax()\n"
    repo.write("shop.py", "def total(): return 2\n\ndef tax(): return 1\n")
    repo.write("before.py", use.replace("\n\n", "\n# old\n", 1))
    repo.commit("before")
    repo.move("before.py", "after.py")
    repo.write("after.py", "# new\n" + use)
    repo.write("shop.py", "def stay(): return 0\n")
    repo.write("new.py", "tax()\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        ctx = report.context
        assert ctx is not None
        file = ctx.diff.by_new()["after.py"]
        assert file.old_path == "before.py"
        mapped, original = [], file.map_line

        def counted(old):
            mapped.append(old)
            return original(old)

        monkeypatch.setattr(file, "map_line", counted)
        tax = Meant(ctx, ctx.bix.by_name["tax"])
        total = Meant(ctx, ctx.bix.by_name["total"])
        assert total._led_there("after.py", 6)
        assert mapped == [1, 2, 3, 4, 5]
        assert tax._led_there("after.py", 7)
        assert total._led_there("after.py", 6)
        assert not tax._led_there("after.py", 6)
        assert not total._led_there("after.py", 1)
        assert not tax._led_there("new.py", 1)
        assert mapped == list(range(1, len(use.splitlines()) + 1))


#: A type loses ``rate``: who sets it breaks like who reads it.
SETS = {
    "an object with that type": "export const a: Shop = { id: 'x', rate: 1 };  # told\n",
    "what a function gives": "export function a(): Shop {\n  return { id: 'x', rate: 1 };  # told\n}\n",
    "over several lines": "export const a: Shop = {\n  id: 'x',\n  rate: 1,  # told\n};\n",
    "an object of no type": "export const a = { id: 'x', rate: 1 };\n",
    "a type written in place": "export const a: { rate: number } = { rate: 1 };\n",
    "by its key as a text": "export const a = (s: Shop) => s['rate'];  # told\n",
}  # fmt: skip


@pytest.mark.parametrize("use", SETS.values(), ids=SETS)
def test_who_sets_a_property_that_is_gone_is_told(told, use):
    text, lines = _marked("import type { Shop } from './shop';\n" + use)
    suspicions, _ = told({"shop.ts": SHOP_TS, "use.ts": text}, {"shop.ts": SHOP_TS.replace("  rate: number;\n", "")})
    assert suspicions == {("use.ts", n) for n in lines}


#: The type says ``rate`` no more, and has it, or nobody can say here that it has not.
CAN_HAVE_IT = {
    "it takes any key": "export interface Shop {\n  id: string;\n  [key: string]: any;\n}\n",
    "another declaration of it": "export interface Shop {\n  id: string;\n}\nexport interface Shop { rate: number }\n",
    "a type above it": "interface Priced { rate: number }\nexport interface Shop extends Priced {\n  id: string;\n}\n",
    "a part of it": "type Priced = { rate: number };\nexport type Shop = Priced & { id: string };\n",
    "worked out of a value": "const shop = { id: '', rate: 1 };\nexport type Shop = typeof shop;\n",
    "a type of a package": "import { z } from 'zod';\nconst shop = z.object({ id: z.string(), rate: z.number() });\nexport type Shop = z.infer<typeof shop>;\n",
    "some of another": "interface Whole { id: string; rate: number }\nexport type Shop = Partial<Whole>;\n",
}  # fmt: skip


@pytest.mark.parametrize("now", CAN_HAVE_IT.values(), ids=CAN_HAVE_IT)
def test_a_type_that_can_have_the_property_still_has_lost_nothing(told, now):
    use = "import type { Shop } from './shop';\nexport const a = (s: Shop) => s.rate;\n"
    assert told({"shop.ts": SHOP_TS, "use.ts": use}, {"shop.ts": now})[0] == set()


def test_a_type_made_of_one_that_has_it_not_has_lost_it(told):
    use = "import type { Shop } from './shop';\nexport const a = (s: Shop) => s.rate;\n"
    now = "type Priced = { fee: number };\nexport type Shop = Priced & { id: string };\n"
    assert told({"shop.ts": SHOP_TS, "use.ts": use}, {"shop.ts": now})[0] == {("use.ts", 2)}


GROUP = "class Group:\n    items = ()\n\n\ndef stay(): ...\n"
USES_GROUP = "from %s import Group\n\n\ndef go(x):\n    return x.items if isinstance(x, Group) else None\n"


@pytest.mark.parametrize(("home", "is_told"), [("outside", False), ("grp", True)], ids=["a package has it now", "it is gone"])
def test_a_member_is_not_told_as_gone_when_its_type_comes_from_elsewhere_now(told, home, is_told):
    """The class went as a whole. Where the change brings another one of its name, nobody knows by the old graph what the object has."""
    after = USES_GROUP % home + "\n# Group had more than this once\nOTHER = 1\n"
    suspicions, _ = told({"grp.py": GROUP, "use.py": USES_GROUP % "grp"}, {"grp.py": "def stay(): ...\n", "use.py": after})
    assert suspicions == ({("use.py", 1), ("use.py", 5)} if is_told else set())


def test_review_leaves_open_uses_of_a_removed_described_field(git_repo) -> None:
    repo = git_repo("described")
    schema = 'import { make, integer } from "describer";\nexport const runs = make("runs", { id: integer(), attempt: integer() });\n'
    repo.write("schema.ts", schema)
    repo.write(
        "use.ts",
        'import { runs } from "./schema";\n'
        'import { load, db } from "describer";\n'
        "export function open(el: unknown) {\n"
        "  const row = load(runs);\n"
        "  const alias = row;\n"
        "  (el as any).attempt;\n"
        "  db.insert(runs).values({ attempt: 1 });\n"
        "  return alias.attempt;\n"
        "}\n"
        "export interface Other { attempt: number }\n"
        "export function own(row: Other) { return row.attempt; }\n",
    )
    repo.commit("with the field")
    repo.write("schema.ts", schema.replace(", attempt: integer()", ""))
    repo.commit("remove the field")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        report.findings.extend(check_removed_references(report.context))
        assert report.context.ts_member_leads == [("schema.ts:runs.attempt:Field", "use.ts", line) for line in (7, 8)]
        issues, notes = from_graph(report, with_model=False)
        assert not issues
        assert [note for note in notes if "runs.attempt" in note] == [f"use.ts:{line} may still use `runs.attempt`" for line in (7, 8)]
        assert not text_only(report)
