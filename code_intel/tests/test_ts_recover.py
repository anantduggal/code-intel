"""Valid TypeScript that the grammar rejects keeps its symbols, calls and positions (pipeline/ts_recover.py)."""

from __future__ import annotations

from pathlib import Path

import pytest
from tree_sitter import Parser

from code_intel.review.own_code import quiet_lines
from code_intel.tests.graph_fixture import build_graph
from pipeline.ts_parser import TS_LANGUAGE, TSX_LANGUAGE
from pipeline.ts_recover import parse_ts

SIGNATURES = b"""export interface Get {
  (): Response
  <T>(value: T): Response
  <
    T extends string,
    U,
  >(value: T, other: U): Response
}
export function after() { return 1 }
"""


@pytest.mark.parametrize(
    "source",
    [SIGNATURES, b'export type * from "./a"\nexport const f = () => 1\n', b'export type * as ns from "./a"\n']
    + [
        f"export type A = {form}\nexport function f(x: {form}): {form} {{ return x }}\n".encode()
        for form in (
            "import('./a').T[]",
            "import('./a').T['id']",
            "import('./a').T<string>",
            "keyof import('./a').T",
            "`${import('./a').T}`",
            "readonly import('./a').ns.T[]",
            "[...import('./a').T]",
            "import('./a', { with: { type: 'json' } }).T[]",
            "import(/* (a) */ './a').T[]",
            "import( // a\n './a' /* (a) */)/* a */.T[]",
        )
    ],
)
def test_valid_source_is_read_in_place(source: bytes) -> None:
    assert Parser(TS_LANGUAGE).parse(source).root_node.has_error  # when this fails the grammar reads it: drop the edit
    tree = parse_ts(Parser(TS_LANGUAGE), source)
    assert not tree.root_node.has_error
    assert tree.root_node.end_byte == len(source)
    last = tree.root_node.children[-1]
    assert source[last.start_byte : last.end_byte].startswith(b"export")


def test_comments_in_brackets_that_do_not_close_are_read_once() -> None:
    """Each comment more took fifty times as long: with thirty of them this would not end."""
    source = b"import('./a',\n" + b"// one two three four five six seven\n/* eight * nine */\n" * 30 + b"f(x)\n"
    assert parse_ts(Parser(TS_LANGUAGE), source).root_node.end_byte == len(source)


def test_an_edit_that_does_not_help_is_not_kept() -> None:
    source = b"const a = (\n  <div>\n    <b>x</b>\n  </div>\n)\nfunction broken( {\n"
    assert parse_ts(Parser(TSX_LANGUAGE), source).root_node.text == source


def test_calls_after_the_signature_are_linked(tmp_path: Path) -> None:
    files = {
        "lib.ts": SIGNATURES.decode(),
        "types.ts": "export interface T {}\n",
        "index.ts": 'export type * from "./types"\nexport { after } from "./lib"\n',
        "use.ts": 'import { after } from "./index"\nexport function caller() { return after() }\n',
    }
    graph = build_graph(tmp_path, files)
    assert any(e.source_id == "use.ts:caller:Function" and e.target_id == "lib.ts:after:Function" for e in graph.iter_edges())


@pytest.mark.parametrize("name", [".Shop", ".Shop[]"])
def test_the_lines_of_a_module_that_stands_in_a_type_hold_code(name: str) -> None:
    """The tree has a name and blanks there. A comment in between, and an empty line, are none."""
    loaded = 'import(\n  // the shop\n\n  "./shop", /* as\n  it was */\n  { with: { type: "json" } }\n)'
    assert quiet_lines("a.ts", f"export let x: {loaded}{name}\n// the end\nexport let y = 1\n".encode()) == {2, 3, 5, 8, 10}
