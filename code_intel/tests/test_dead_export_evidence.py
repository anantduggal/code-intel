"""Dead-code evidence describes the symbol's export mark without guessing who imports it."""

from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_graph

EXPORTED = "exported, but no package gives it out"
INTERNAL = "not exported"
NO_MARK = "not an entry point"

CASES = [
    (
        {
            "package.json": '{"name":"app","private":true}',
            "src/mode.ts": (
                "export const start = 2;\n"
                "export let level = 1;\n"
                "export function switchMode() { level = 2; }\n"
                "export function show() { return 2; }\n"
                "function listed() { return 4; }\n"
                "export { listed };\n"
                "function own() { return 5; }\n"
                "export function taken() { return 6; }\n"
            ),
            "src/default.ts": "export default function given() { return 3; }\nexport const anchor = 1;\n",
            "src/ask.ts": 'import { level } from "./mode";\nexport function ask() { return level; }\n',
            "src/main.ts": (
                'import { ask } from "./ask";\nimport { anchor } from "./default";\n'
                'import { taken } from "./mode";\nconsole.log(ask(), anchor);\n'
            ),
        },
        {**dict.fromkeys(("start", "switchMode", "show", "listed"), EXPORTED), "own": INTERNAL},
        {},
    ),
    (
        {
            "go.mod": "module example.com/dead\n\ngo 1.22\n",
            "main.go": 'package main\nimport "example.com/dead/internal/price"\n'
            "func main() { price.Used() }\nfunc neverCalled() int { return price.Price() }\n",
            "internal/price/price.go": "package price\nfunc Used() {}\nfunc Price() int { return 1 }\nfunc own() int { return 2 }\n",
        },
        {"Price": EXPORTED, "own": INTERNAL},
        {"Price": "only called by dead code: neverCalled"},
    ),
    (
        {
            "Cargo.toml": '[package]\nname = "dead"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/main.rs": "mod price;\nuse price::price;\nfn never_called() -> i32 { price() }\nfn main() {}\n",
            "src/price.rs": "pub fn price() -> i32 { 1 }\nfn own() -> i32 { 2 }\n",
        },
        {"price": EXPORTED, "own": INTERNAL},
        {"price": "only called by dead code: never_called"},
    ),
    (
        {
            "shop/__init__.py": "",
            "shop/price.py": "def price():\n    return 1\n\ndef own():\n    return 2\n",
            "main.py": "from shop.price import price\n\nif __name__ == '__main__':\n    print(1)\n",
        },
        {"price": NO_MARK, "own": NO_MARK},
        {"price": "imported at main.py:1, where nothing reads it"},
    ),
]


@pytest.mark.parametrize(("files", "expected", "other_evidence"), CASES, ids=("typescript", "go", "rust", "python"))
def test_dead_evidence_uses_the_symbols_export_mark(
    tmp_path: Path, files: dict[str, str], expected: dict[str, str], other_evidence: dict[str, str]
) -> None:
    graph = build_graph(tmp_path, files)
    evidence = {}
    for node in graph.iter_nodes():
        metadata = node.metadata or {}
        if node.name in expected and metadata.get("dead_status") == "dead":
            evidence[node.name] = metadata["dead_evidence"]
        if node.name == "given":
            assert metadata["default_export"] is True and metadata["dead_status"] == "suspected"
        if node.name == "taken":
            assert metadata["dead_status"] == "alive"
    assert evidence.keys() == expected.keys()
    for name, reason in expected.items():
        assert set(evidence[name].split("; ")) & {EXPORTED, INTERNAL, NO_MARK} == {reason}
    for name, part in other_evidence.items():
        assert part in evidence[name]
