"""A name that a change takes away is an error where a line means it, and not wherever the word stands."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review

GO = {"go.mod": "module shop\n\ngo 1.22\n"}
BOX = "package card\n\ntype Box struct{ n uint64 }\n\nfunc (c *Box) Uint64(name string) uint64 { return c.n }\n\nfunc (c *Box) Stay() {}\n"
NO_BOX = {"card/box.go": BOX.replace("func (c *Box) Uint64(name string) uint64 { return c.n }\n\n", "")}
FLAGS = 'package card\n\nimport "flag"\n\nfunc use(c *Box) {{\n\tset := flag.NewFlagSet("x", 0)\n\tset.Uint64("a", 1, "")\n\t{}\n}}\n'
SOURCE = "class Source:\n    async def take(self): ...\n\n    async def stay(self): ...\n"
NO_SOURCE = {"shop/source.py": SOURCE.replace("    async def take(self): ...\n\n", "")}
OR_ANOTHER = "from shop.source import Source\n\n\nclass Desk:\n    def __init__(self, src=None):\n        self.src = src or Source()\n\n    async def go(self):\n        return await self.src.take()\n"
DISK = "from shop.source import Source\n\n\nclass Disk(Source):\n    async def take(self):\n        return 1\n\n\ndef make(kind): ...\n"
HOLDS = "from shop.source import Source\n\n\nclass Desk:\n    def open(self):\n        self.src = Source()\n\n    async def go(self):\n        return await self.src.take()\n"
SET_BY_OTHERS = HOLDS + "\n\ndef fill(desk, src):\n    desk.src = src\n"
BY_THE_CLASS = "from shop.source import Source\n\n\nasync def one(src):\n    return await Source.take(src)\n\n\nasync def two(kind: type[Source], src):\n    return await kind.take(src)\n"
MADE_ELSEWHERE = """from shop.source import Source

FIRST = Source()


def make():
    return Source()


class Desk:
    src = Source()

    async def go(self):
        await self.src.take()
        await FIRST.take()
        await make().take()
"""
ON_ONE_WAY = """from shop.disk import Disk
from shop.source import Source


async def one(src: Source = None):
    src = src or Source()
    await src.take()


async def two(src: Source = None):
    if src is None:
        src = Source()
    await src.take()


async def back(src: Source = None):
    if src is None:
        src = Source()
        return src
    await src.take()


async def flag(src: Source = None):
    if src is None:
        src = Source()
        fresh = True
    else:
        fresh = False
    if not fresh:
        await src.take()


async def another(src: Source = None):
    src = Disk() or Source()
    await src.take()


async def never(src: Source = None):
    if src is None and False:
        src = Source()
    await src.take()


async def guarded(src: Source = None):
    def was_given():
        return isinstance(src, Disk)

    src = src or Source()
    if was_given():
        await src.take()


async def given(src: Source = Disk()):
    src = src or Source()
    await src.take()
"""
LINK = "from urllib.parse import urlsplit\n\n\nclass Link:\n    def __init__(self, text):\n        self._val = urlsplit(text)\n\n    @property\n    def path(self):\n        return self._val.path\n\n    def stay(self):\n        return self._val.path\n"
LINKS = {"shop/link.py": LINK}
NO_LINKS = {"shop/link.py": LINK.replace("    def path(self)", "    def path_text(self)")}
USES_LINK = "from shop.link import Link\n\n\ndef test_it(client):\n    link = Link('http://x/path/to')\n    assert {} == '/path/to'\n    client.get('/path/to')\n"
CRATE = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": "pub mod ast;\npub mod kit;\npub mod run;\n",
    "src/ast.rs": "pub struct Group { pub n: i32 }\n", "src/kit.rs": "pub struct Group { pub m: i32 }\n\npub fn stay() -> i32 { 1 }\n",
}  # fmt: skip
NO_KIT = {"src/kit.rs": CRATE["src/kit.rs"].replace("Group", "Bundle")}
KIT = "pub struct Kit { pub n: usize }\n\nimpl Kit {\n    pub fn stay(&self) -> usize { self.n }\n}\n"
OF_TEXT = "\nimpl From<&str> for Kit {\n    fn from(s: &str) -> Self { Kit { n: s.len() } }\n}\n"
OF_BYTES = "\nimpl From<&[u8]> for Kit {\n    fn from(s: &[u8]) -> Self { Kit { n: s.len() } }\n}\n"
OF_LISTS = "\nimpl<'a, const N: usize> From<&'a [u8; N]> for Kit {\n    fn from(s: &'a [u8; N]) -> Self { Kit { n: s.len() } }\n}\n"
MADE = "use crate::kit::Kit;\n\npub fn go(s: &str) -> usize {\n    Kit::from(s).stay()\n}\n"
RUN = "use crate::ast;\nuse crate::kit;\n\npub fn f(g: &ast::Group) -> i32 {\n    let made = %s { m: g.n };\n    made.m\n}\n"
BOTH = "".join(f"export class {name} {{\n  total() {{ return 1; }}\n  stay() {{ return 1; }}\n}}\n" for name in ("Cart", "Basket"))
EITHER = "import { Basket, Cart } from './shop';\nexport function go(x: Cart | Basket) {\n  return x.total();\n}\n"
ONE = "import { Cart } from './shop';\nexport function go(x: Cart) {\n  return x.total();\n}\n"
TAKES_GO = 'package use\n\nimport "shop/card"\n\nfunc Use(c *card.Box) uint64 {\n\treturn c.Uint64("a")\n}\n'
#: The files before, those that change, and the lines that are certain. Each has a line that the word alone takes for the use that went.
MEANS_IT = {
    "a flag set of the library": (
        GO | {"card/box.go": BOX, "card/use.go": FLAGS.format('c.Uint64("b")')}, NO_BOX | {"card/use.go": FLAGS.format("c.Stay()")}, set(),
    ),
    "and a call of the box": (
        GO | {"card/box.go": BOX, "card/use.go": FLAGS.format('c.Uint64("b")')}, NO_BOX, {("card/use.go", 8)},
    ),
    "an object of a class below that has it": (
        {"shop/source.py": SOURCE, "shop/disk.py": DISK, "shop/run.py": "from shop.source import Source\n\n\nasync def go(src: Source):\n    return await src.take()\n"},
        NO_SOURCE, set(),
    ),
    "but one that a call of the class itself made": ({"shop/source.py": SOURCE, "shop/disk.py": DISK, "shop/run.py": HOLDS}, NO_SOURCE, {("shop/run.py", 9)}),
    "and that field where other code can set it": ({"shop/source.py": SOURCE, "shop/disk.py": DISK, "shop/run.py": SET_BY_OTHERS}, NO_SOURCE, set()),
    "the class itself, and a variable that can be one below": ({"shop/source.py": SOURCE, "shop/disk.py": DISK, "shop/run.py": BY_THE_CLASS}, NO_SOURCE, {("shop/run.py", 5)}),
    "a body of a class, a module and a function that make it": ({"shop/source.py": SOURCE, "shop/disk.py": DISK, "shop/run.py": MADE_ELSEWHERE}, NO_SOURCE, {("shop/run.py", n) for n in (14, 15, 16)}),
    "one that is made where none is given, and nothing else decides": ({"shop/source.py": SOURCE, "shop/disk.py": DISK, "shop/run.py": ON_ONE_WAY}, NO_SOURCE, {("shop/run.py", 7), ("shop/run.py", 13)}),
    "no class below has it": (
        {"shop/source.py": SOURCE, "shop/run.py": "from shop.source import Source\n\n\nasync def go(src: Source):\n    return await src.take()\n"}, NO_SOURCE, {("shop/run.py", 5)},
    ),
    "a field of the library and a word in a text": (LINKS | {"tests/test_link.py": USES_LINK.format("link.path")}, NO_LINKS | {"tests/test_link.py": USES_LINK.format("link.path_text")}, set()),
    "and a use of the property": (LINKS | {"tests/test_link.py": USES_LINK.format("link.path")}, NO_LINKS, {("tests/test_link.py", 6)}),
    "one of several of a trait, by what is given": (CRATE | {"src/kit.rs": KIT + OF_BYTES + OF_TEXT, "src/run.rs": MADE}, {"src/kit.rs": KIT + OF_BYTES}, {("src/run.rs", 4)}),
    "and one that is left takes lists of any length": (CRATE | {"src/kit.rs": KIT + OF_LISTS + OF_TEXT, "src/run.rs": MADE}, {"src/kit.rs": KIT + OF_LISTS}, {("src/run.rs", 4)}),
    "an object that can also be the library's": (
        {"shop/source.py": SOURCE, "shop/run.py": OR_ANOTHER}, NO_SOURCE, {("shop/run.py", 9)},
    ),
    "and one in TypeScript": ({"shop.ts": BOTH, "run.ts": ONE.replace("x: Cart)", "x: Cart | Thing)").replace("import", "import { Thing } from 'lib';\nimport", 1)}, {"shop.ts": BOTH.replace("  total() { return 1; }\n", "", 1)}, {("run.ts", 4)}),
    "each type that the object can have": ({"shop.ts": BOTH, "run.ts": EITHER}, {"shop.ts": BOTH.replace("  total() { return 1; }\n", "")}, {("run.ts", 3)}),
    "an object with another name now, in Go": (GO | {"card/box.go": BOX, "use/use.go": TAKES_GO}, NO_BOX | {"use/use.go": TAKES_GO.replace("c *", "it *").replace("c.Uint64(", "it.Uint64(")}, {("use/use.go", 6)}),
    "an object with another name now, in TypeScript": ({"shop.ts": BOTH, "run.ts": ONE}, {"shop.ts": BOTH.replace("  total() { return 1; }\n", ""), "run.ts": ONE.replace("x: Cart", "y: Cart").replace("x.total()", "y.total()")}, {("run.ts", 3)}),
    "the only one of a trait": (CRATE | {"src/kit.rs": KIT + OF_TEXT, "src/run.rs": MADE}, {"src/kit.rs": KIT}, {("src/run.rs", 4)}),
    "another type of that name": (CRATE | {"src/run.rs": RUN % "kit::Group"}, NO_KIT | {"src/run.rs": RUN % "kit::Bundle"}, set()),
    "and one of the type": (CRATE | {"src/run.rs": RUN % "kit::Group"}, NO_KIT, {("src/run.rs", 5)}),
}  # fmt: skip


@pytest.mark.parametrize(("old", "new", "lines"), MEANS_IT.values(), ids=MEANS_IT)
def test_a_name_that_went_is_an_error_only_where_the_line_means_it(git_repo, old, new, lines):
    repo = git_repo("shop")
    for path, text in old.items():
        repo.write(path, text)
    repo.commit("before")
    for path, text in new.items():
        repo.write(path, text)
    repo.commit("after")
    found = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "removed-still-referenced" and f.severity == "error"]
    assert {(e.path, e.line) for f in found for e in f.evidence} == lines


SIZED = "class Box:\n    def size(self):\n        return 1\n\n    def stay(self):\n        return 2\n"
USES = "from shop.box import Box\n\n\ndef go(box: Box, other):\n    a = {}\n    b = other.size()\n    return a, b\n"


@pytest.mark.parametrize(
    ("now", "errors", "warned"), [("box.stay()", set(), {6}), ("box.size()", {5}, set())], ids=["the call went", "the call stays"]
)
def test_a_member_that_is_a_value_now_and_a_line_that_only_may_use_it(git_repo, now, errors, warned):
    repo = git_repo("shop")
    repo.write("shop/box.py", SIZED)
    repo.write("shop/run.py", USES.format("box.size()"))
    repo.commit("before")
    repo.write("shop/box.py", SIZED.replace("    def size(self):\n        return 1\n", "    size = 3\n"))
    repo.write("shop/run.py", USES.format(now) + "\n\nLAST = 1\n")
    repo.commit("after")
    found = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule in ("member-became-value", "removed-still-referenced")]
    lines = {
        kind: {e.line for f in found if f.severity == kind for e in f.evidence if e.path == "shop/run.py"} for kind in ("error", "warning")
    }
    assert lines == {"error": errors, "warning": warned}
