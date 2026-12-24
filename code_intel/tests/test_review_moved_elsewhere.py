"""A function that moved to another file while the old one still gives it (``export { price } from './prices'``) is not gone.

Each form has a twin in which nothing gives the name any more: that one is still told. Real commits, and the graph of both sides."""

from __future__ import annotations

import pytest

from code_intel.review.engine import review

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


def _told(git_repo, before: dict[str, str], after: dict[str, str], user: str) -> set[int]:
    repo = git_repo("shop")
    for files, commit in ((before, "start"), (after, "moved")):
        for path, text in files.items():
            repo.write(path, text)
        repo.commit(commit)
    found = [f for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule == "removed-still-referenced"]
    return {e.line or 0 for f in found for e in f.evidence if e.path == user}


@pytest.mark.parametrize("gone", [False, True], ids=["moved", "gone"])
@pytest.mark.parametrize("form", TYPESCRIPT)
def test_typescript(git_repo, form, gone) -> None:
    use, *left = TYPESCRIPT[form]
    tax, whole = "export function tax(x: number) {\n  return x + 1;\n}\n", TS.replace("export", "export default").replace("price", "whole")
    stay = {"tsconfig.json": PATHS, "src/other.ts": "export const Y = 1;\n", "src/whole.ts": whole, "src/use.ts": use}
    told = _told(
        git_repo, stay | {"src/run.ts": TS, "src/prices.ts": tax}, {"src/run.ts": left[gone], "src/prices.ts": tax + TS}, "src/use.ts"
    )
    assert bool(told) is gone


@pytest.mark.parametrize("gone", [False, True], ids=["moved", "gone"])
@pytest.mark.parametrize("form", JAVASCRIPT)
def test_javascript_with_require(git_repo, form, gone) -> None:
    use, *left = JAVASCRIPT[form]
    prices = JS + JS.replace("price", "tax") + "module.exports = { price, tax };\n"
    before = {"src/run.js": GIVEN, "src/prices.js": "exports.tax = 1;\n", "src/other.js": "exports.y = 1;\n", "src/use.js": use}
    assert bool(_told(git_repo, before, {"src/run.js": left[gone], "src/prices.js": prices}, "src/use.js")) is gone


@pytest.mark.parametrize("gone", [False, True], ids=["moved", "gone"])
@pytest.mark.parametrize("form", RUST)
def test_rust(git_repo, form, gone) -> None:
    use, *left = RUST[form]
    stay = {
        "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub mod run;\npub mod prices;\npub mod other;\npub mod user;\n",
        "src/other.rs": RS.replace("* 2", "* 3"),
        "src/user.rs": use,
    }
    told = _told(
        git_repo,
        stay | {"src/run.rs": RS, "src/prices.rs": "pub const Y: i32 = 1;\n"},
        {"src/run.rs": left[gone], "src/prices.rs": RS},
        "src/user.rs",
    )
    assert bool(told) is gone
