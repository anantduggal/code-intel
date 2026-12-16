"""Python checker for the impact oracle: pyright (pinned, run through npx).

Mutation: a required keyword-only parameter is inserted into the target's signature with tree-sitter, so
multi-line signatures, ``*args``, ``**kwargs``, ``/`` and trailing commas are handled exactly and the line count
never changes. Truth: pyright ``reportCallIssue`` diagnostics that name the sentinel.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Node, Parser

from eval.oracle.core import SENTINEL_RE, Diagnostic, Symbol

PYRIGHT_VERSION = "1.1.408"
_PY = Language(tree_sitter_python.language())

# Written into the scratch copy. `# type: ignore` must not hide a broken call (the prototype's one false positive).
PYRIGHT_CONFIG = {
    "include": ["."],
    "exclude": ["**/node_modules", "**/__pycache__", "**/.*"],
    "typeCheckingMode": "basic",
    "enableTypeIgnoreComments": False,
    "reportCallIssue": "error",
}


def _find_def(root: Node, sym: Symbol) -> Node | None:
    """The function_definition for *sym*: same name, starting (or decorated) at the symbol's first line."""
    stack = [root]
    fallback = None
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            name = node.child_by_field_name("name")
            if name is not None and name.text.decode() == sym.name:
                first = node.parent if node.parent is not None and node.parent.type == "decorated_definition" else node
                if sym.start_line in (node.start_point.row + 1, first.start_point.row + 1):
                    return node
                if fallback is None and sym.start_line <= node.start_point.row + 1 <= sym.end_line:
                    fallback = node
        stack.extend(reversed(node.children))
    return fallback


def add_required_kwonly(source: str, sym: Symbol, sentinel: str) -> str | None:
    """Return *source* with ``sentinel`` added as a required keyword-only parameter of *sym*, or None."""
    data = source.encode()
    fn = _find_def(Parser(_PY).parse(data).root_node, sym)
    if fn is None:
        return None
    params = fn.child_by_field_name("parameters")
    if params is None:
        return None
    items = [c for c in params.children if c.type not in ("(", ")", ",", "comment")]
    texts = [c.text.decode() for c in items]
    has_star = any(t.startswith("*") and not t.startswith("**") for t in texts)
    kw = "" if has_star else "*, "
    dsplat = next((c for c, t in zip(items, texts) if t.startswith("**")), None)
    if dsplat is not None:
        at, text = dsplat.start_byte, f"{kw}{sentinel}, "
    else:
        close = params.children[-1]
        if close.type != ")":
            return None
        prev = next((c for c in reversed(params.children[:-1]) if c.type != "comment"), None)
        at = close.start_byte
        if prev is None or prev.type == "(":
            text = f"{kw}{sentinel}"
        elif prev.type == ",":
            text = f" {kw}{sentinel}"
        else:
            text = f", {kw}{sentinel}"
    return (data[:at] + text.encode() + data[at:]).decode()


class PyrightChecker:
    name = "pyright"
    version = PYRIGHT_VERSION

    def __init__(self, python: str | None = None, threads: int | None = None, npx: str = "npx") -> None:
        self.python = python or sys.executable
        self.threads = threads
        self.npx = npx

    def available(self) -> bool:
        return shutil.which(self.npx) is not None

    def mutate(self, source: str, symbol: Symbol, sentinel: str) -> str | None:
        return add_required_kwonly(source, symbol, sentinel)

    def command(self, scratch: Path) -> list[str]:
        cmd = [self.npx, "-y", f"pyright@{self.version}", "--outputjson", "-p", str(scratch / "pyrightconfig.json"), "--pythonpath", self.python]
        if self.threads:
            cmd += ["--threads", str(self.threads)]
        return cmd

    def check(self, scratch: Path) -> list[Diagnostic]:
        (scratch / "pyrightconfig.json").write_text(json.dumps(PYRIGHT_CONFIG, indent=1))
        proc = subprocess.run(self.command(scratch), cwd=scratch, capture_output=True, text=True, env=os.environ.copy(), timeout=3600)
        try:
            report = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"pyright produced no JSON (exit {proc.returncode}): {proc.stderr[-2000:]}") from exc
        return parse_report(report, scratch)


def parse_report(report: dict, scratch: Path) -> list[Diagnostic]:
    """Sentinel call-site diagnostics from a ``pyright --outputjson`` report."""
    root = scratch.resolve()
    out = []
    for d in report.get("generalDiagnostics", []):
        if d.get("rule") != "reportCallIssue":
            continue
        idxs = {int(m) for m in SENTINEL_RE.findall(d.get("message", ""))}
        if not idxs:
            continue
        try:
            rel = Path(d["file"]).resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        line = d["range"]["start"]["line"] + 1
        out += [Diagnostic(rel, line, i) for i in sorted(idxs)]
    return out
