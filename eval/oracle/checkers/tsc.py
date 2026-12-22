"""TypeScript checker for the impact oracle: the TypeScript compiler API, from a package directory the caller names.

Mutation: a required parameter goes before the first optional or rest parameter, in every overload of the target, and
its type carries the sentinel's name. So a call that lacks it, a call that passes something else in its place, and a
place that needs the old signature (a callback, an implemented interface) each give an error that names the sentinel.
Not seen: an argument of type ``any`` in its place, and plain JavaScript files. A function assigned to a variable or
field with a declared type, or returned by a getter, is no target: its callers see that type, so a change to the function breaks none of them.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from eval.oracle.core import SENTINEL_PREFIX, Diagnostic, Symbol
from pipeline.ts_recover import parse_ts

_LANGUAGES = {".tsx": Language(tree_sitter_typescript.language_tsx())}
_TS = Language(tree_sitter_typescript.language_typescript())
_SIGNATURES = {
    "function_declaration",
    "generator_function_declaration",
    "function_signature",
    "method_definition",
    "method_signature",
    "abstract_method_signature",
}
_VALUES = {"arrow_function", "function_expression", "generator_function", "function_type"}
_NAMED = {"class_declaration", "abstract_class_declaration", "class", "interface_declaration", "type_alias_declaration"}
_HOLDERS = {"variable_declarator", "public_field_definition", "property_signature", "pair"}


def _function(node: Node) -> Node | None:
    """The node with the parameters of a named function, method, or variable, field or property that holds one."""
    if node.type in _SIGNATURES:
        return None if any(c.type in ("get", "set") for c in node.children) else node
    if node.type not in _HOLDERS:
        return None
    value, declared = node.child_by_field_name("value"), node.child_by_field_name("type")
    if value is not None and declared is not None:
        return None
    value = value or declared
    while (
        value is not None and value.type not in _VALUES and value.type in ("type_annotation", "parenthesized_expression", "as_expression")
    ):
        value = value.named_children[0] if value.named_children else None
    return value if value is not None and value.type in _VALUES else None


def _named(root: Node, name: str) -> list[tuple[Node, Node]]:
    out, stack = [], [root]
    while stack:
        node = stack.pop()
        key = node.child_by_field_name("name") or node.child_by_field_name("key")
        if key is not None and key.text is not None and key.text.decode().strip("'\"") == name and (fn := _function(node)) is not None:
            out.append((node, fn))
        stack.extend(reversed(node.children))
    return out


def _qualified(node: Node | None) -> str:
    """``outer.Class.method``: the names of the definitions around a node, and its own."""
    names: list[str] = []
    while node is not None:
        name = node.child_by_field_name("name") or node.child_by_field_name("key")
        if name is not None and name.text is not None and (node.type in _SIGNATURES or node.type in _HOLDERS or node.type in _NAMED):
            names.insert(0, name.text.decode().strip("'\""))
        node = node.parent
    return "." + ".".join(names)


def _scope(node: Node) -> int:
    """The block, class or type a definition stands in; an ``export`` around it does not count."""
    parent = node.parent
    while parent is not None and parent.type in ("export_statement", "lexical_declaration", "ambient_declaration"):
        parent = parent.parent
    return parent.id if parent is not None else 0


def add_required_parameter(source: str, sym: Symbol, sentinel: str) -> str | None:
    """Return *source* with ``sentinel`` as a required parameter of *sym* and its overloads, or None."""
    if not sym.file_path.endswith((".ts", ".tsx", ".mts", ".cts")):
        return None
    data = source.encode()
    parser = Parser(_LANGUAGES.get(Path(sym.file_path).suffix, _TS))
    found = _named(parse_ts(parser, data).root_node, sym.name.rsplit(".", 1)[-1])
    qual = sym.id.split(":")[1].split("#")[0]
    fits = [
        n
        for n, _ in found
        if n.start_point.row + 1 <= sym.end_line and n.end_point.row + 1 >= sym.start_line and _qualified(n).endswith("." + qual)
    ]
    if len({_scope(n) for n in fits}) != 1:
        return None
    target = fits[0]
    text = f"{sentinel}: {{ {sentinel}: never }}"
    edits: list[tuple[int, int, str]] = []
    for node, fn in found:
        if _scope(node) != _scope(target):
            continue
        params = fn.child_by_field_name("parameters")
        if params is None:  # `x => x`
            only = fn.child_by_field_name("parameter")
            if only is None or only.text is None:
                return None
            edits.append((only.start_byte, only.end_byte, f"({only.text.decode()}, {text})"))
            continue
        items = [c for c in params.named_children if c.type != "comment"]
        later = next((p for p in items if _may_be_left_out(p)), None)
        if later is not None:
            edits.append((later.start_byte, later.start_byte, f"{text}, "))
        elif items:
            edits.append((items[-1].end_byte, items[-1].end_byte, f", {text}"))
        else:
            edits.append((params.start_byte + 1, params.start_byte + 1, text))
    for start, end, new in sorted(edits, reverse=True):
        data = data[:start] + new.encode() + data[end:]
    return data.decode()


def _may_be_left_out(parameter: Node) -> bool:
    pattern = parameter.child_by_field_name("pattern")
    is_rest = pattern is not None and pattern.type == "rest_pattern"
    return parameter.type == "optional_parameter" or is_rest or parameter.child_by_field_name("value") is not None


class TscChecker:
    name = "tsc"

    def __init__(self, typescript: str | None = None, tsconfigs: list[str] | None = None, node: str = "node") -> None:
        self.typescript = Path(typescript or os.environ.get("TS_ORACLE_TYPESCRIPT", ""))
        self.tsconfigs = tsconfigs or []
        self.node = node
        self.errors: list[dict[str, Any]] = []  # every error of every run, with its code
        package = self.typescript / "package.json"
        self.version = json.loads(package.read_text())["version"] if package.is_file() else ""

    def available(self) -> bool:
        return bool(self.version) and shutil.which(self.node) is not None

    def mutate(self, source: str, symbol: Symbol, sentinel: str) -> str | None:
        return add_required_parameter(source, symbol, sentinel)

    def check(self, scratch: Path) -> list[Diagnostic]:
        script = Path(__file__).with_name("tsc_errors.mjs")
        cmd = [self.node, str(script), str(scratch), "--typescript", str(self.typescript), "--prefix", SENTINEL_PREFIX]
        for config in self.tsconfigs:
            cmd += ["--tsconfig", config]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if proc.returncode:
            raise RuntimeError(f"tsc_errors.mjs failed (exit {proc.returncode}): {proc.stderr[-2000:]}")
        rows = [json.loads(line) for line in proc.stdout.splitlines()]
        self.errors += rows
        return [Diagnostic(r["file"], r["line"], i) for r in rows for i in r["sentinels"]]
