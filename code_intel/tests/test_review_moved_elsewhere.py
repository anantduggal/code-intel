"""A function that moved to another file while the old one still gives it (``export { price } from './prices'``) is not gone.

Each form has a twin in which nothing gives the name any more: that one is still told. All forms are projects of one repository, and one change moves them all."""

from __future__ import annotations

import re

from code_intel.review.engine import review
from code_intel.tests.review_fixture import assert_none_answers_for_another

TS = "export function price(x: number) {\n  return x * 2;\n}\n"
JS = "function price(x) {\n  return x * 2;\n}\n"
GIVEN = JS + "module.exports = { price };\n"
RS = "pub fn price(x: i32) -> i32 {\n    x * 2\n}\n"
USE = "import {{ price }} from '{}';\n\nexport function use(x: number) {{\n  return price(x);\n}}\n"
REQUIRE = "const { price } = require('./run');\n\nfunction use(x) {\n  return price(x);\n}\n\nmodule.exports = { use };\n"
PATHS = '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}}\n'

#: the user's file, and how it looks -> what the old file has instead of the function, where it moved, and where it is gone
TYPESCRIPT = {
    "by its name": (USE.format("./run"), "export { price } from './prices';\n", "export { tax } from './prices';\n"),
    "all of the file": (USE.format("./run"), "export * from './prices';\n", "export * from './other';\n"),
    "all of two files": (USE.format("./run"), "export * from './other';\nexport * from './prices';\n", "export * from './other';\n"),
    "imported and given on": (
        USE.format("./run"),
        "import { price } from './prices';\nexport { price };\nexport const k = price(1);\n",
        "import { price } from './prices';\nexport const k = price(1);\n",
    ),
    "under its old name": (USE.format("./run"), "export { tax as price } from './prices';\n", "export { price as tax } from './prices';\n"),
    "the default of a file": (USE.format("./run"), "export { default as price } from './whole';\n", "export { default } from './whole';\n"),
    "as a value of its own": (
        USE.format("./run"),
        "import * as all from './prices';\nexport const price = all.price;\n",
        "export const cost = 1;\n",
    ),
    "through an alias of the project": (USE.format("@/run"), "export { price } from '@/prices';\n", "export { tax } from '@/prices';\n"),
    "read from the module": (
        "import * as run from './run';\n\nexport function use(x: number) {\n  return run.price(x);\n}\n",
        "export { price } from './prices';\n",
        "export { tax } from './prices';\n",
    ),
}
JAVASCRIPT = {
    "taken out": (REQUIRE, "const { price } = require('./prices');\nmodule.exports = { price };\n", "module.exports = {};\n"),
    "all of the file": (REQUIRE, "module.exports = require('./prices');\n", "module.exports = require('./other');\n"),
    "among others": (
        REQUIRE,
        "module.exports = { ...require('./prices'), k: 1 };\n",
        "module.exports = { ...require('./other'), k: 1 };\n",
    ),
    "one by one": (REQUIRE, "exports.price = require('./prices').price;\n", "exports.tax = require('./prices').price;\n"),
    "under its old name": (
        REQUIRE,
        "const { tax: price } = require('./prices');\nmodule.exports = { price };\n",
        "const { price: tax } = require('./prices');\nmodule.exports = { tax };\n",
    ),
    "imported, and the import finds nothing": (
        REQUIRE,
        "const { price } = require('./prices');\nmodule.exports = { price };\n",
        "const { price } = require('./other');\nmodule.exports = { price };\n",
    ),
    "asked at once": (
        "function use(x) {\n  return require('./run').price(x);\n}\n\nmodule.exports = { use };\n",
        "module.exports = require('./prices');\n",
        "module.exports = {};\n",
    ),
}
CALL = "pub fn go(x: i32) -> i32 {{\n    {}\n}}\n"
RUST = {
    "pub use": (
        CALL.format("crate::run::price(x)"),
        "pub use crate::prices::price;\n",
        "use crate::prices::price;\n\npub fn two() -> i32 {\n    price(1)\n}\n",
    ),
    "all of the module": (CALL.format("crate::run::price(x)"), "pub use crate::prices::*;\n", "pub const K: i32 = 1;\n"),
    "beside another of that name": (
        CALL.format("crate::run::price(x) + crate::other::price(x)"),
        "pub use crate::prices::price;\n",
        "pub const K: i32 = 1;\n",
    ),
}


def _typescript(use: str, left: str) -> tuple[dict[str, str], dict[str, str], str]:
    tax, whole = "export function tax(x: number) {\n  return x + 1;\n}\n", TS.replace("export", "export default").replace("price", "whole")
    stay = {"tsconfig.json": PATHS, "src/other.ts": "export const Y = 1;\n", "src/whole.ts": whole, "src/use.ts": use}
    return stay | {"src/run.ts": TS, "src/prices.ts": tax}, {"src/run.ts": left, "src/prices.ts": tax + TS}, "src/use.ts"


def _javascript(use: str, left: str) -> tuple[dict[str, str], dict[str, str], str]:
    prices = JS + JS.replace("price", "tax") + "module.exports = { price, tax };\n"
    before = {"src/run.js": GIVEN, "src/prices.js": "exports.tax = 1;\n", "src/other.js": "exports.y = 1;\n", "src/use.js": use}
    return before, {"src/run.js": left, "src/prices.js": prices}, "src/use.js"


def _rust(use: str, left: str) -> tuple[dict[str, str], dict[str, str], str]:
    stay = {
        "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub mod run;\npub mod prices;\npub mod other;\npub mod user;\n",
        "src/other.rs": RS.replace("* 2", "* 3"),
        "src/user.rs": use,
    }
    before = stay | {"src/run.rs": RS, "src/prices.rs": "pub const Y: i32 = 1;\n"}
    return before, {"src/run.rs": left, "src/prices.rs": RS}, "src/user.rs"


def test_a_function_that_the_old_file_still_gives_is_not_gone(git_repo) -> None:
    repo, users = git_repo("shop"), {}
    tables = ((_typescript, TYPESCRIPT), (_javascript, JAVASCRIPT), (_rust, RUST))
    forms = ((project, f"{project.__name__[1:]}, {form}", *row) for project, table in tables for form, row in table.items())
    cases = [
        (project, f"{name}: {how}", use, left)
        for project, name, use, *both in forms
        for how, left in zip(("moved", "gone"), both, strict=True)
    ]
    sides = {name: ({}, {}) for _, name, _, _ in cases}
    for side, commit in enumerate(("start", "moved")):
        for n, (project, name, use, left) in enumerate(cases):
            *files, user = project(use, left)
            users[f"p{n}/{user}"] = name
            sides[name][side].update(sides[name][0])
            for path, text in files[side].items():  # a name of its own in each project, so that none is taken for another's
                sides[name][side][f"p{n}/{path}"] = re.sub(r"\b(price|tax)\b", rf"\g<1>{n}", text)
                repo.write(f"p{n}/{path}", sides[name][side][f"p{n}/{path}"])
        repo.commit(commit)
    assert_none_answers_for_another(sides)
    log: list[str] = []
    found = [f for f in review(repo.path, "HEAD~1..HEAD", log=log.append).findings if f.rule == "removed-still-referenced"]
    assert any(line.startswith("Review graph refreshed") for line in log), log
    told = {users[e.path] for f in found for e in f.evidence if e.path in users}
    assert told == {name for _, name, _, _ in cases if name.endswith(": gone")}
