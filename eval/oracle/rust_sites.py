"""Every call place of a Rust repository as rust-analyzer binds it, for eval/oracle/call_places.py.

The places come from the source text (tree-sitter: calls, method calls, macro uses, and ``name(..)`` inside a macro's
arguments); what each one means comes only from the SCIP index (``rust-analyzer scip REPO --output index.scip``). A
struct or enum variant built with ``Some(x)`` is no call. A place the index says nothing about is ``unread``: code
behind a feature or a platform that this build leaves out.

    python -m eval.oracle.rust_sites --index index.scip --repo REPO --out sites.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import tree_sitter_rust
from tree_sitter import Language, Node, Parser

from code_intel.scip.decode import descriptor_class, descriptor_name, is_local, load_index

_TRAIT = 53  # SymbolInformation.Kind.Trait
_RUST = Language(tree_sitter_rust.language())


def _text(node: Node | None) -> str:
    return (node.text or b"").decode() if node is not None else ""


def _callee(fn: Node | None) -> tuple[Node | None, str]:
    """The name node of a callee expression and how the call is written."""
    if fn is None:
        return None, "computed()"
    if fn.type == "generic_function":  # f::<T>(..)
        return _callee(fn.child_by_field_name("function"))
    if fn.type == "identifier":
        return fn, "f()"
    if fn.type == "scoped_identifier":
        return fn.child_by_field_name("name"), "path::f()"
    if fn.type == "field_expression":
        on = fn.child_by_field_name("value")
        kind = on.type if on is not None else ""
        name = _text(on)
        shape = (
            "self.m()" if kind == "self" else "f().m()" if kind in ("call_expression", "try_expression", "await_expression") else "a.b.m()"
        )
        if kind == "identifier":
            shape = "mod.m()" if name.isupper() else "x.m()"  # a static or const is written in capitals
        return fn.child_by_field_name("field"), shape
    return None, "computed()"


def _behind_types(tokens: list[Node], i: int) -> Node | None:
    """What follows the ``<..>`` that begins at ``i``: a macro's arguments are tokens, so ``f::<T>(..)`` is no call in the tree."""
    depth = 0
    for at, token in enumerate(tokens[i:], i):
        depth += {"<": 1, ">": -1, ">>": -2}.get(token.type, 0)
        if depth <= 0:
            return tokens[at + 1] if at > i and at + 1 < len(tokens) else None
    return None


def places(root: Node) -> Iterator[tuple[Node | None, Node, str, bool]]:
    """(name node, call node, shape, sure): not ``sure`` inside a macro's arguments, where ``name(..)`` may be a pattern."""
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(reversed(node.children))
        if node.type == "call_expression":
            name, shape = _callee(node.child_by_field_name("function"))
            yield name, node, shape, True
        elif node.type == "macro_invocation":
            macro = node.child_by_field_name("macro")
            yield (
                (macro.child_by_field_name("name") if macro is not None and macro.type == "scoped_identifier" else macro),
                node,
                "macro!",
                True,
            )
        elif node.type == "token_tree":
            for i, (before, name, after) in enumerate(zip([None, *node.children], node.children, node.children[1:]), 1):
                if name.type != "identifier":
                    continue
                if after.type == "::":
                    after = _behind_types(node.children, i + 1) or after
                if after.type == "token_tree" and _text(after).startswith("("):
                    yield name, name, "x.m() in a macro" if _text(before) == "." else "f() in a macro", False
                elif after.type == "!":
                    yield name, name, "macro! in a macro", False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--index", required=True)
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    index = load_index(args.index)
    kinds = {si.symbol: si.kind for doc in index.documents for si in doc.symbols}
    names = {si.symbol: si.display_name for doc in index.documents for si in doc.symbols if si.display_name}
    defs = {
        o.symbol: (doc.path, o.line + 1) for doc in index.documents for o in doc.occurrences if o.is_definition and not is_local(o.symbol)
    }
    notes: Counter = Counter(files=len(index.documents))
    rows = []
    for doc in sorted(index.documents, key=lambda d: d.path):
        try:
            source = (args.repo / doc.path).read_bytes()
        except OSError:
            notes["files_missing"] += 1
            continue
        at = {(o.line, o.col): o.symbol for o in doc.occurrences if not o.is_definition}
        for name, node, shape, sure in places(Parser(_RUST).parse(source).root_node):
            here = (name or node).start_point
            symbol = at.get((here.row, here.column)) if name is not None else None
            cls = descriptor_class(symbol) if symbol and not is_local(symbol) else ""
            if symbol is None and not sure:
                notes["no_symbol_in_macro_arguments"] += 1  # code left out, or a pattern: ``unread`` below
            if cls and cls not in ("method", "macro"):
                notes[f"not_a_call_{cls}"] += 1
                continue
            row: dict = {"file": doc.path, "line": here.row + 1, "col": here.column, "name": _text(name), "shape": shape, "targets": []}
            if symbol in defs:
                row["targets"].append([*defs[symbol], names.get(symbol) or descriptor_name(symbol)])
                owner = symbol[: symbol.rindex("#") + 1] if "#" in symbol else ""
                if kinds.get(owner) == _TRAIT:
                    row["note"] = "trait method"
            elif name is None:
                row["why"] = "computed callee"
            elif symbol is None:
                row["why"] = "unread"
            else:
                row["why"] = "function value: local" if is_local(symbol) else "outside"
            rows.append(row)
    args.out.write_text("".join(json.dumps(r) + "\n" for r in rows))
    print(f"places={len(rows)} {dict(notes)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
