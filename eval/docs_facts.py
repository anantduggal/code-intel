"""Check the pages ``code-intel docs`` wrote against oracles that do not come from the graph.

Every page lists its facts in ``docs.json``. This script grades them:

  sym      a symbol cited at ``path:line``: the checkout has that file, and a definition of that name
           (``def`` / ``class`` / assignment / TS or Go declaration) starts within the symbol's first lines
  doc      a quoted purpose: ``ast`` reads the same docstring from the file, or a README's text holds the paragraph
  count    files per module: ``git ls-files`` lists the same number of source files directly in that folder, counting
           the extensions a build of the checkout walks (TS/JS only in a ``--frontend`` repository, so not here)
  history  a commit in a module's history: it changed a file now directly in that folder, the reason quoted from
           it is in its message, and nothing before an "introduced" commit changed the folder's files. (Its PR
           number needs the forge, so it is not graded here; eval/why/ grades the `why` tool's PR numbers.)
  edge     a call drawn in a call map: the graph holds it (with --db), and Jedi resolves the call site to the
           same callee (with --jedi; dev extra)
  coverage how many non-test modules and symbols the pages cover

With ``--coverage <coverage.json>`` (``coverage json`` after running the subject's own test suite) it also grades
the pages' test-reach estimate: a callable counts as run when coverage.py saw a line of its body run.

Usage (from the code-intel repo root; the checkout must be at the commit the graph was built from):
    python eval/docs_facts.py --docs <out> --src <checkout> [--db <graph.db>] [--coverage cov.json] [--jedi] [--json]
"""

from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# The words that TypeScript lets stand before a declaration or a class member.
_TS_MODIFIERS = r"((export|default|declare|abstract|async|public|private|protected|static|override|readonly|accessor|get|set)\s+)*"


_GETS_A_FUNCTION = re.compile(r"([\w$]+)\(.*\)$")


def _def_patterns(name: str) -> list[re.Pattern[str]]:
    n = re.escape(name)
    return [
        re.compile(rf"^\s*(async\s+)?def\s+{n}\b"),
        re.compile(rf"^\s*class\s+{n}\b"),
        re.compile(rf"^\s*{_TS_MODIFIERS}{n}\s*(:[^=]+)?="),  # constants, aliases, TS class fields
        re.compile(rf"^\s*{_TS_MODIFIERS}(function\*?|class|interface|type|enum|const|let|var)\s+{n}\b"),
        re.compile(rf"^\s*func\s+(\([^)]*\)\s*)?{n}\b"),  # Go functions / methods
        re.compile(rf"^\s*(type\s+)?{n}\s+(struct|interface)\b"),  # Go types
        re.compile(rf"^\s*{_TS_MODIFIERS}\*?\s*{n}\s*[(<]"),  # TS methods
    ]


class Checkout:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._lines: dict[str, list[str] | None] = {}

    def lines(self, rel: str) -> list[str] | None:
        if rel not in self._lines:
            p = self.root / rel
            self._lines[rel] = p.read_text(encoding="utf-8", errors="replace").splitlines() if p.is_file() else None
        return self._lines[rel]


def check_sym(fact: dict, src: Checkout) -> tuple[bool, str]:
    lines = src.lines(fact["path"])
    if lines is None:
        return False, "file missing"
    line = fact.get("line")
    if not line or line < 1 or line > len(lines):
        return False, f"line {line} out of range"
    if fact["path"].endswith((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")):
        name = re.escape(fact["name"])
        # A member assignment must stand at the cited line. The broader declaration window can contain unrelated writes.
        if re.search(rf"""(?:\.\s*{name}|\[\s*(["'`]){name}\1\s*\])\s*=(?![=>])""", lines[line - 1]):
            return True, ""
    pats = _def_patterns(fact["name"])
    window = lines[line - 1 : line + 40]
    if gets := _GETS_A_FUNCTION.search(fact["name"]):  # ``app.get("/x")``: that call stands before the function, which begins on the line
        pats, window = [re.compile(rf"(?<![\w$]){re.escape(gets[1])}\s*\(")], lines[max(line - 6, 0) : line]
    for text in window:
        if any(p.search(text) for p in pats):
            return True, ""
    return False, f"no definition of {fact['name']!r} near line {line}"


def check_doc(fact: dict, src: Checkout) -> tuple[bool, str]:
    lines = src.lines(fact["path"])
    if lines is None:
        return False, "file missing"
    text = "\n".join(lines)
    if fact["path"].endswith((".py", ".pyi")):
        try:
            doc = ast.get_docstring(ast.parse(text)) or ""
        except SyntaxError:
            return False, "unparseable"
    else:
        doc = text
    want = fact["text"].rstrip("…")
    have = " ".join(doc.split())
    return (want in have, "" if want in have else "docstring differs")


def indexed_source(root: Path) -> Callable[[str], bool]:
    """Is a tracked file one a page counts in the checkout at *root*: a file the pages call source that a build of
    *root* indexes? The root walk's extensions for every language but TS/JS, which a build parses at its real paths
    (decision 0053) and filters per file as the TS walk does: a script beside Python code is one of its page's files,
    a ``.d.ts`` declaration or a minified bundle is not. No build walks ``.pyi`` stubs.
    (Languages switched off in ``.code-intel.toml`` or by ``--no-language`` are not known here.)"""
    from code_intel.synthesis.module_docs import SOURCE_EXTENSIONS
    from pipeline.build import legacy_plans
    from pipeline.languages import load_plugins
    from pipeline.scan import build_scan_context
    from pipeline.ts_real_paths import ts_source

    plugins = load_plugins()
    ts, _ = ts_source(root, None, plugins, set(), build_scan_context(root))  # the choice `build --repo` makes
    root_plan, *_ = legacy_plans(root, None, plugins, disabled=set())  # every language but TS/JS
    walked = SOURCE_EXTENSIONS & root_plan.walk_extensions
    own = frozenset(ts.sources.kept if ts.real_paths else ())
    return lambda rel: posixpath.splitext(rel)[1] in walked or rel in own


def tracked_source_files(root: Path) -> dict[str, list[str]]:
    """Folder -> the tracked files directly in it that a page of that folder counts."""
    out = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True).stdout
    indexed = indexed_source(root)
    files: dict[str, list[str]] = defaultdict(list)
    for rel in out.splitlines():
        if indexed(rel):
            files[posixpath.dirname(rel)].append(rel)
    return files


def _git(root: Path, *args: str) -> str | None:
    proc = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=root, capture_output=True, text=True,
                          check=False)
    return proc.stdout if proc.returncode == 0 else None


def check_commit(fact: dict, root: Path, folder_files: dict[str, list[str]]) -> tuple[bool, str]:
    """A cited commit holds when it exists, changed a file of its folder, its message says the quoted reason and,
    when cited as the one that introduced the folder, no earlier commit changed the folder's files."""
    message = _git(root, "show", "-s", "--format=%B", fact["sha"])
    if message is None:
        return False, "no such commit"
    rules = (
        lambda: _changed_no_file_of(fact, root),
        lambda: _misquotes(fact, message),
        lambda: _not_the_first(fact, root, folder_files),
    )
    failure = next((why for rule in rules if (why := rule())), "")
    return not failure, failure


def _changed_no_file_of(fact: dict, root: Path) -> str:
    changed = _git(root, "diff-tree", "--root", "--no-commit-id", "--name-only", "--no-renames", "-r", fact["sha"]) or ""
    if any(posixpath.dirname(f) == fact["module"] for f in changed.splitlines()):
        return ""
    return "the commit changed no file of this folder"


def _misquotes(fact: dict, message: str) -> str:
    reason = (fact.get("reason") or "").removesuffix("...").rstrip(". ")
    if not reason or reason in " ".join(message.split()):
        return ""
    return f"its message does not say {reason[:60]!r}"


def _not_the_first(fact: dict, root: Path, folder_files: dict[str, list[str]]) -> str:
    if fact.get("role") != "introduced":
        return ""
    parents = (_git(root, "rev-list", "--parents", "-n1", fact["sha"]) or "").split()[1:]
    files = folder_files.get(fact["module"], [])
    if parents and files and _git(root, "rev-list", "--no-merges", "-n1", *parents, "--", *files):
        return "an earlier commit changed this folder's files"
    return ""


@dataclass
class _Grader:
    """Each fact type's oracle. A check returns (holds, why not), or None for a fact it does not grade."""

    src: Checkout
    root: Path
    tracked: Counter[str]
    folder_files: dict[str, list[str]]
    calls: set[tuple[str, str]] | None  # None without a graph: edge facts are then collected, not graded
    seen_sym: set[tuple[str, int | None]] = field(default_factory=set)

    def sym(self, f: dict) -> tuple[bool, str] | None:
        key = (f["id"], f.get("line"))
        if key in self.seen_sym:  # one symbol cited on several pages is one fact
            return None
        self.seen_sym.add(key)
        return check_sym(f, self.src)

    def doc(self, f: dict) -> tuple[bool, str] | None:
        return check_doc(f, self.src)

    def history(self, f: dict) -> tuple[bool, str] | None:
        return check_commit(f, self.root, self.folder_files)

    def count(self, f: dict) -> tuple[bool, str] | None:
        if f["key"] != "files" or f["module"] is None:  # only file counts have an independent oracle
            return None
        have = self.tracked.get(f["module"], 0)
        return have == f["value"], f"git ls-files has {have}, page says {f['value']}"

    def edge(self, f: dict) -> tuple[bool, str] | None:
        if self.calls is None:
            return None
        return (f["src"], f["dst"]) in self.calls, "edge not in graph"


def run(args: argparse.Namespace) -> dict:
    docs = Path(args.docs)
    manifest = json.loads((docs / "docs.json").read_text())
    src = Checkout(Path(args.src))
    folders = tracked_source_files(Path(args.src))
    graph = None
    if args.db:
        from code_intel.graph_diff import load_graph

        graph = load_graph(Path(args.db))
    calls = {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == "CALLS"} if graph is not None else None
    tracked = Counter({folder: len(files) for folder, files in folders.items()})
    grader = _Grader(src, Path(args.src), tracked, folders, calls)
    checks = {"sym": grader.sym, "doc": grader.doc, "history": grader.history, "count": grader.count, "edge": grader.edge}

    tally: dict[str, Counter[str]] = defaultdict(Counter)
    failures: list[dict] = []
    edge_facts: list[dict] = []
    for page in manifest["pages"]:
        for f in page["facts"]:
            if f["t"] == "edge":
                edge_facts.append(f)  # Jedi grades these below, with or without a graph check here
            check = checks.get(f["t"])
            verdict = check(f) if check else None
            if verdict is None:
                continue
            ok, why = verdict
            tally[f["t"]]["ok" if ok else "bad"] += 1
            if not ok:
                failures.append({"page": page["page"], **f, "why": why})

    result: dict = {"repo": manifest.get("repo"), "commit": manifest.get("commit"), "pages": len(manifest["pages"])}
    for t, c in sorted(tally.items()):
        total = c["ok"] + c["bad"]
        result[t] = {"checked": total, "verified": c["ok"], "accuracy": round(c["ok"] / total, 4) if total else None}

    if args.jedi and graph is not None and edge_facts:
        result["edge_jedi"] = grade_edges_with_jedi(edge_facts, graph, Path(args.src))

    if graph is not None:
        result["coverage"] = page_coverage(manifest, graph)
    if args.coverage and graph is not None:
        result["test_reach"] = grade_test_reach(graph, Path(args.src), Path(args.coverage))
    result["failures"] = failures[:50]
    return result


def page_coverage(manifest: dict, graph) -> dict:
    from code_intel.synthesis.module_docs import _Index

    idx = _Index(graph)
    documented = {p["module"] for p in manifest["pages"][1:]}
    wanted = [m for m in idx.modules.values() if m.symbols and not m.is_test]
    covered_syms = sum(len(m.symbols) for m in wanted if m.path in documented)
    all_syms = sum(len(m.symbols) for m in wanted)
    with_purpose = sum(1 for p in manifest["pages"][1:] if any(f["t"] == "doc" for f in p["facts"]))
    return {
        "modules_documented": f"{sum(1 for m in wanted if m.path in documented)}/{len(wanted)}",
        "symbols_in_documented_modules": round(covered_syms / all_syms, 4) if all_syms else None,
        "pages_with_docstring_purpose": f"{with_purpose}/{len(manifest['pages']) - 1}",
    }


def _executed_callables(src: Path, cov_json: Path) -> dict[str, set[tuple[int, int]]]:
    """file -> {(def line, end line)} of every function whose body ran, per coverage.py."""
    data = json.loads(cov_json.read_text())
    ran: dict[str, set[tuple[int, int]]] = {}
    for fname, info in data["files"].items():
        p = Path(fname)
        rel = str(p.resolve().relative_to(src.resolve())) if p.is_absolute() else fname
        executed = set(info.get("executed_lines", []))
        try:
            tree = ast.parse((src / rel).read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        hits: set[tuple[int, int]] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body = node.body
                if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) and isinstance(body[0].value.value, str):
                    body = body[1:]
                stmt_lines = {n.lineno for stmt in body for n in ast.walk(stmt) if hasattr(n, "lineno")}
                if stmt_lines & executed:
                    hits.add((node.lineno, node.end_lineno or node.lineno))
        ran[rel] = hits
    return ran


def grade_test_reach(graph, src: Path, cov_json: Path) -> dict:
    """Precision / recall of the pages' "reached from tests" estimate against coverage.py."""
    from code_intel.synthesis.module_docs import (
        CALLABLE_KINDS,
        _Index,
        _Sources,
        is_test_path,
    )

    idx = _Index(graph, _Sources(src, None))
    ran = _executed_callables(src, cov_json)
    tp = fp = fn = tn = 0
    for n in idx.symbols.values():
        if n.kind not in CALLABLE_KINDS or is_test_path(n.file_path) or n.file_path not in ran or not n.start_line:
            continue
        ends = n.end_line or n.start_line
        truth = any(n.start_line <= d <= ends for d, _ in ran[n.file_path])
        pred = n.id in idx.reached_by_tests
        tp += pred and truth
        fp += pred and not truth
        fn += (not pred) and truth
        tn += (not pred) and (not truth)
    total = tp + fp + fn + tn
    return {
        "callables_graded": total,
        "reached_precision": round(tp / (tp + fp), 4) if tp + fp else None,
        "reached_recall": round(tp / (tp + fn), 4) if tp + fn else None,
        "untested_precision": round(tn / (tn + fn), 4) if tn + fn else None,
        "estimate_pct": round(100 * (tp + fp) / total, 1) if total else None,
        "coverage_pct": round(100 * (tp + fn) / total, 1) if total else None,
        "confusion": {"tp": tp, "fp": fp, "fn": fn, "tn": tn},
    }


def grade_edges_with_jedi(edge_facts: list[dict], graph, src: Path) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from jedi_calls import Oracle  # dev extra

    oracle = Oracle(src)
    tally: Counter[str] = Counter()
    seen: set[tuple[str, str]] = set()
    for f in edge_facts:
        key = (f["src"], f["dst"])
        if key in seen or not f.get("line") or not f["path"].endswith(".py"):
            continue
        seen.add(key)
        callee = graph.get_node(f["dst"])
        if callee is None:
            continue
        qual = (callee.qualified_name or callee.name).split(":")[-1]
        verdict, _ = oracle.judge(f["path"], int(f["line"]), qual, str(callee.kind), callee.file_path)
        tally[verdict] += 1
    agree, disagree = tally["AGREE"], tally["DISAGREE"]
    return {**dict(tally), "precision": round(agree / (agree + disagree), 4) if agree + disagree else None}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--docs", required=True, help="folder `code-intel docs` wrote (holds docs.json)")
    ap.add_argument("--src", required=True, help="checkout of the documented repo, at the graph's commit")
    ap.add_argument("--db", help="graph.db the pages came from (enables edge, coverage and test-reach checks)")
    ap.add_argument("--coverage", help="coverage.py JSON report of the subject's own test suite")
    ap.add_argument("--jedi", action="store_true", help="grade call-map edges with Jedi (dev extra)")
    ap.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = ap.parse_args()
    result = run(args)
    if args.json:
        print(json.dumps(result, indent=2))
        return
    print(f"{result['repo']} @ {str(result['commit'])[:12]}: {result['pages']} pages")
    for t in ("sym", "doc", "count", "history", "edge"):
        if t in result:
            r = result[t]
            print(f"  {t:7s} {r['verified']}/{r['checked']} verified ({r['accuracy']})")
    for key in ("edge_jedi", "coverage", "test_reach"):
        if key in result:
            print(f"  {key}: {json.dumps(result[key])}")
    for f in result["failures"][:10]:
        print(f"  FAIL {f['page']}: {f['t']} {f.get('id') or f.get('path')}: {f['why']}")


if __name__ == "__main__":
    main()
