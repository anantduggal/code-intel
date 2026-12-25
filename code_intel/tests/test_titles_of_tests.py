"""The title of a test names what it is about for people: ``describe("price", ...)`` is no use of ``price``. Any other text may be one."""

from __future__ import annotations

import json

from code_intel.tests.differential import Repo, build
from code_intel.tests.test_every_call_place import _asked, _db

#: Where the word stands, by the runners' own pages (`code_intel.advanced.js_runner`), and by the way it came into the file.
TITLES = {
    "imported.test.ts": "import { describe } from 'vitest'\ndescribe('price', () => {})\n",
    "global.test.ts": "describe('price', () => {})\n",
    "member.test.ts": "import { it } from 'vitest'\nit.skip('price', () => {})\n",
    "table.test.ts": "import { test } from 'vitest'\ntest.concurrent.each([1, 2])('price', () => {})\n",
    "lines.test.ts": "describe(\n  'price',\n  () => {},\n)\n",
    "renamed.test.ts": "import { it as check } from 'vitest'\ncheck('price', () => {})\n",
    "default.test.ts": "import check from 'ava'\ncheck.serial('price', () => {})\n",
    "required.test.js": "const { test } = require('node:test')\ntest('price', () => {})\n",
    "said.test.ts": "it('shop.price(4) is 4, price', () => {})\n",
    "quoted.test.ts": 'it("doesn\'t lose shop.price(4)", () => {})\n',
    "inner.test.ts": "it('calls \"price\" once', () => {})\n",
    "deno.test.ts": "Deno.test('price', () => {})\n",
    "e2e/pay.spec.ts": "import { test } from './fixtures'\ntest.describe('price', () => {})\n",
    "handed.test.ts": "import { it } from './handed'\nit('price', () => {})\n",
    "all.test.ts": "import { it } from './all'\nit('price', () => {})\n",
}
OPEN = {
    "spied.test.ts": "import { vi } from 'vitest'\nimport * as shop from './shop'\nvi.spyOn(shop, 'price')\n",
    "sent.test.ts": "context.client.send('price')\n",
    "asked.test.ts": "const context = new Map()\ncontext.get('price')\n",
    "second.test.ts": "it('is one', 'price')\n",
    "condition.test.ts": "import { it } from 'vitest'\nit.runIf('price')('is one', () => {})\n",
    "menu.ts": "describe('price', () => {})\n",
    # a function of the project under such a word, which may look the name up
    "of_the_project.test.ts": "import { it } from './own'\nit('price', () => {})\n",
    "of_the_file.test.ts": "function test(name: string) {}\ntest('price')\n",
    "parameter.test.ts": "export const run = (it: (name: string) => void) => it('price')\n",
    "var.test.js": "var shop = require('./shop')\nvar test = function (name) { shop[name](4) }\ntest('price')\n",
    "var_of_a_block.test.js": "if (process.env.CI) {\n  var suite = require('./own').it\n}\nsuite('price')\n",
    "declared.test.ts": "declare function it(name: string): void\nit('price')\n",
    "equals.test.ts": "import it = require('./own')\nit('price')\n",
    "by_an_alias.test.ts": "import { test } from '@/own'\ntest('price')\n",  # that only the runner's settings know
    "beside_a_library.test.ts": "import { it } from './utils'\nit('price', () => {})\n",
    "taken_apart.test.ts": "import { it } from './made'\nit('price', () => {})\n",
    "of_a_library.test.ts": "import { test } from 'ramda'\ntest('price')\n",
    "in_a_library.test.ts": "import * as di from 'some-container'\ndi.context('price')\n",
    "spelled_twice.test.ts": "import { shop } from './own'\nimport { it } from '~/own'\nit('price')\n",
    "missing.test.ts": "import * as own from './generated/own'\nown.it('price')\n",
    "tests/Own.vue": "<script setup>\nconst test = (name) => shop[name](4)\ntest('price')\n</script>\n",
    "circle.test.ts": "import { it } from './one'\nit('price', () => {})\n",
    "itself.test.ts": "const one = two\nconst two = one\none('price', () => {})\n",
}
OTHERS = {
    "shop.ts": "export function price(n: number) {\n  return n\n}\n",
    "e2e/fixtures.ts": "import { test as base } from '@playwright/test'\nexport const test = base.extend({})\n",
    "handed.ts": "export { it } from 'vitest'\n",
    "all.ts": "export * from 'vitest'\n",
    "own.ts": "export function it(name: string, run: () => void) {}\nexport const test = it\n",
    "utils.ts": "export * from '@testing-library/react'\nexport * from './own'\n",
    "made.ts": "export * from 'vitest'\nexport const { it } = make()\n",
    "one.ts": "export * from './two'\n",
    "two.ts": "export * from './one'\n",
    "package.json": '{"name": "shop"}\n',
    "tsconfig.json": '{"compilerOptions": {"paths": {"~/*": ["./*"]}}}\n',
}


def test_a_title_is_no_line_of_which_nobody_knows_what_is_meant(tmp_path) -> None:
    repo = Repo(tmp_path / "repo")
    for name, text in {**TITLES, **OPEN, **OTHERS}.items():
        repo.write(name, text)
    repo.commit("shop")
    build(repo.path, _db(repo), incremental=False)
    lines = {path: next(n for n, line in enumerate(text.splitlines(), 1) if "'price'" in line) for path, text in OPEN.items()}
    impact, callers = (json.loads(_asked(repo, command, "shop.ts:price:Function", "--json")) for command in ("impact", "callers"))
    assert dict(impact["lines_without_a_link"]["price"]) == lines
    assert {each["file_path"]: each["line"] for each in callers["lines_without_a_link"]} == lines
