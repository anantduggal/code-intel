"""CALLS recall against Jedi, over every call site in non-test code (dev extra only).

For each call expression, Jedi (static; it never runs the subject code) is asked where the callee name goes
(``goto`` following imports; ``infer`` when goto stops at a variable). A site counts when Jedi lands on a
function, method or class defined in the repo. Truth is then the pair (innermost extracted enclosing symbol
→ that definition), matching how the graph attributes calls (a def the parser does not extract hands its
calls to the enclosing symbol or file). Recall is the share of true pairs that the graph has as CALLS edges,
overall and by call shape:

  bare      f()                  self      self.m()             self_attr  self.a.m()
  super     super().m()          chained   f().m() / T().m()    module     mod.f() (mod imported)
  local     x.m() (anything else with a name receiver)          other      a.b.c.m(), subscripts, ...

Impact recall (as in the impact-recall grader idea from the graph research lane): for every non-test definition
Jedi says is called, its upstream set (transitive callers, depth <= D, test callers included) in Jedi's call graph
against the same set over the graph's CALLS edges; micro recall, the share of definitions whose upstream set is
complete, and recall on affected tests.

Usage (from the repo root; the checkout must be at the sha the graph was built from):
    uv run --extra dev python eval/jedi_recall.py --db <graph.db> --src <checkout> [--sites cache.jsonl]
        [--depth 3] [--misses out.tsv] [--include-tests]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Parser

PY = Language(tree_sitter_python.language())
logger = logging.getLogger(__name__)


def _shape(fn) -> str:
    if fn.type == "identifier":
        return "bare"
    if fn.type != "attribute":
        return "other"
    obj = fn.child_by_field_name("object")
    if obj is None:
        return "other"
    if obj.type == "identifier":
        return "self" if obj.text == b"self" else "local"
    if obj.type == "call":
        inner = obj.child_by_field_name("function")
        return "super" if inner is not None and inner.text == b"super" else "chained"
    if obj.type == "attribute":
        head = obj.child_by_field_name("object")
        if head is not None and head.type == "identifier" and head.text == b"self":
            return "self_attr"
    return "other"


def _load_graph(db: str):
    from code_intel.db import KuzuAdapter  # opens through open_database (bounded address-space reservation)

    graph = KuzuAdapter(db)
    graph.init_db(read_only=True)
    try:
        nodes = graph.query(
            "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method', 'Class', 'File'] "
            "RETURN n.id, n.kind, n.name, n.file_path, n.start_line, n.end_line"
        )
        calls = graph.query("MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type = 'CALLS' RETURN a.id, b.id")
    finally:
        graph.close()
    by_file: dict[str, list[tuple[int, int, str, str, str]]] = defaultdict(list)
    for nid, kind, name, fp, start, end in nodes:
        if kind != "File":
            by_file[fp].append((start or 0, end or 0, nid, kind, name))
    for spans in by_file.values():
        spans.sort()
    edges = {(a_id, b_id) for a_id, b_id in calls}
    return by_file, edges


def _enclosing(spans, file_path: str, line: int) -> str:
    """Innermost extracted symbol whose span holds ``line``; else the file."""
    best = None
    for start, end, nid, kind, _ in spans:
        if start <= line <= end and kind in ("Function", "Method", "Class") and (best is None or start >= best[0]):
            best = (start, nid)
    return best[1] if best else f"{file_path}:{Path(file_path).name}:File"


def _definition_id(spans, line: int, name: str) -> str | None:
    """The graph node defined at ``line`` (decorators may put start_line above the ``def``)."""
    for start, end, nid, kind, nname in spans:
        if nname == name and start <= line <= min(end, start + 40) and kind in ("Function", "Method", "Class"):
            return nid
    return None


def _source_definition(scopes: list[tuple[int, int, str]], line: int, name: str) -> str | None:
    """The scope the SOURCE defines at ``line`` under ``name`` (its would-be node id), whether or not the graph has it."""
    for start, _end, nid in scopes:
        if start <= line <= start + 40 and nid.split(":")[1].rsplit(".", 1)[-1] == name:
            return nid
    return None


def _is_test_path(rel: str) -> bool:
    parts = rel.split("/")
    return parts[-1].startswith("test_") or parts[-1] == "conftest.py" or any(p in ("tests", "test") for p in parts[:-1])


def _jedi_sites(src: Path, files: list[str]) -> list[dict]:
    """Every call site in ``files`` with the in-repo definitions Jedi says it reaches (raw, graph-independent)."""
    import jedi

    jedi.settings.cache_directory = os.path.join(os.environ.get("TMPDIR", "/tmp"), "code-intel-jedi-cache")
    paths = [str(src)] + ([str(src / "src")] if (src / "src").is_dir() else [])
    stdlib = [p for p in sys.path if p and "site-packages" not in p]
    project = jedi.Project(path=str(src), sys_path=paths + stdlib, smart_sys_path=False)
    parser = Parser(PY)
    out: list[dict] = []
    for rel in files:
        try:
            text = (src / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        tree = parser.parse(text.encode())
        script = jedi.Script(text, path=str(src / rel), project=project)
        stack = [tree.root_node]
        while stack:
            node = stack.pop()
            stack.extend(node.children)
            if node.type != "call":
                continue
            fn = node.child_by_field_name("function")
            if fn is None:
                continue
            name_node = fn if fn.type == "identifier" else fn.child_by_field_name("attribute") if fn.type == "attribute" else None
            if name_node is None:
                continue
            line, col = name_node.start_point[0] + 1, name_node.start_point[1]
            try:
                found = script.goto(line, col, follow_imports=True)
                if not any(d.type in ("function", "class") for d in found):
                    found = list(found) + list(script.infer(line, col))
            except Exception:  # noqa: BLE001 - Jedi raises internal errors on unusual code; the site is skipped
                logger.debug("Jedi failed at %s:%d:%d", rel, line, col, exc_info=True)
                continue
            defs = []
            for d in found:
                if d.type not in ("function", "class") or d.module_path is None:
                    continue
                drel = os.path.relpath(str(d.module_path), str(src))
                if not drel.startswith(".."):
                    defs.append([drel, d.line, d.name])
            if defs:
                out.append({"file": rel, "line": line, "shape": _shape(fn), "defs": defs})
    return out


_MODULE_BLOCKS = ("if_statement", "try_statement", "with_statement", "for_statement", "while_statement")


def _source_scopes(src: Path, rel: str, where: dict[str, str] | None = None) -> list[tuple[int, int, str]]:
    """(start, end, node id) of every def and class in the file as the source nests them: ``outer.inner`` for a
    def in a def, ``Cls.m`` for a method; the id the graph would give it if it extracted every scope.

    ``where`` (if given) gets ``"in a def"`` for a scope inside a def (a nested def, a class in a def) and
    ``"under if/try"`` for a module-level def or class inside a module-level block, from the source alone, so the
    buckets mean the same thing whatever the graph extracts."""
    try:
        tree = Parser(PY).parse((src / rel).read_bytes())
    except OSError:
        return []
    out: list[tuple[int, int, str]] = []
    # (node, enclosing qualified name, directly in a class body, inside a def, under a module-level block)
    stack = [(tree.root_node, "", False, False, False)]
    while stack:
        node, qual, in_class, in_def, blocked = stack.pop()
        if node.type in ("function_definition", "class_definition"):
            name = node.child_by_field_name("name")
            if name is not None:
                short = (name.text or b"").decode()
                q = f"{qual}.{short}" if qual else short
                kind = "Class" if node.type == "class_definition" else ("Method" if in_class else "Function")
                nid = f"{rel}:{q}:{kind}"
                out.append((node.start_point[0] + 1, node.end_point[0] + 1, nid))
                if where is not None and in_def:
                    where[nid] = "in a def"
                elif where is not None and blocked and not qual:
                    where[nid] = "under if/try"
                body = node.child_by_field_name("body")
                if body is not None:
                    inner_def = in_def or node.type == "function_definition"
                    stack.extend((c, q, node.type == "class_definition", inner_def, False) for c in body.children)
                continue
        for c in node.children:  # a decorator wrapper keeps "directly in a class body"; any other statement ends it
            stack.append(
                (c, qual, in_class and node.type == "decorated_definition", in_def, blocked or (not qual and node.type in _MODULE_BLOCKS))
            )
    return out


def _innermost(scopes: list[tuple[int, int, str]], rel: str, line: int) -> str:
    best = None
    for start, end, nid in scopes:
        if start <= line <= end and (best is None or start >= best[0]):
            best = (start, nid)
    return best[1] if best else f"{rel}:{Path(rel).name}:File"


def _upstream(up: dict[str, set[str]], target: str, depth: int) -> set[str]:
    seen: set[str] = set()
    frontier = {target}
    for _ in range(depth):
        nxt = set()
        for x in frontier:
            for y in up.get(x, ()):
                if y not in seen and y != target:
                    seen.add(y)
                    nxt.add(y)
        frontier = nxt
    return seen


def _impact(pairs, up_g: dict[str, set[str]], depth: int) -> tuple[int, int, int, int, int, int]:
    up_j: dict[str, set[str]] = defaultdict(set)
    for caller, target in pairs:
        up_j[target].add(caller)

    def test_node(nid: str) -> bool:
        return _is_test_path(nid.split(":", 1)[0])

    n = tot = got = complete = t_tot = t_got = 0
    for target in sorted(up_j):
        if test_node(target):
            continue
        want, have = _upstream(up_j, target, depth), _upstream(up_g, target, depth)
        n += 1
        tot += len(want)
        got += len(want & have)
        complete += want <= have
        tests = {x for x in want if test_node(x)}
        t_tot += len(tests)
        t_got += len(tests & have)
    return got, tot, complete, n, t_got, t_tot


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--src", required=True)
    ap.add_argument("--include-tests", action="store_true", help="count call sites in tests for call-site recall")
    ap.add_argument("--depth", type=int, default=3, help="impact recall: upstream depth (default 3)")
    ap.add_argument("--sites", help="Jedi sites cache (JSONL): read if it exists, else written; same checkout only")
    ap.add_argument("--misses", help="write the missed (caller, callee, site, shape) rows here")
    args = ap.parse_args()

    src = Path(args.src).resolve()
    by_file, edges = _load_graph(args.db)
    if args.sites and os.path.exists(args.sites):
        with open(args.sites, encoding="utf-8") as f:
            sites = [json.loads(line) for line in f]
    else:
        sites = _jedi_sites(src, sorted(r for r in by_file if r.endswith(".py")))
        if args.sites:
            tmp = args.sites + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(r) + "\n" for r in sites)
            os.replace(tmp, args.sites)

    # Truth (caller, callee) pairs; test call sites feed impact (affected tests) always, call-site recall on request.
    # The caller is the innermost def in the SOURCE (``outer.inner`` for a nested def), so a graph that credits a
    # nested def's calls to the outer def misses them. ``lenient`` takes the innermost symbol the graph extracted,
    # as runs before 2026-12-16 01:45 did.
    # A callee the graph has no node for (a nested def, a def under a module-level if/try, a class in a def) is
    # named from the source too and counts as a miss, never dropped: excluding such sites inflated recall
    # (orchestrator 02:41, PY-QUALITY #16). ``lenient`` keeps the old rule (graph-node callees only), for comparison.
    truth: dict[tuple[str, str], tuple[str, str, bool]] = {}
    lenient: dict[tuple[str, str], bool] = {}
    where: dict[str, str] = {}  # caller id -> "in a def" | "under if/try" (from the source, see _source_scopes)
    scopes: dict[str, list[tuple[int, int, str]]] = {}
    for r in sites:
        rel, line = r["file"], r["line"]
        target = next((t for drel, dline, name in r["defs"] if (t := _definition_id(by_file.get(drel, ()), dline, name))), None)
        in_graph = target is not None
        if target is None:
            for drel, dline, name in r["defs"]:
                if drel not in scopes:
                    scopes[drel] = _source_scopes(src, drel, where)
                if (target := _source_definition(scopes[drel], dline, name)) is not None:
                    break
        if target is None:
            continue  # Jedi's definition is not a def or class in the source (a lambda, an assignment)
        if rel not in scopes:
            scopes[rel] = _source_scopes(src, rel, where)
        caller = _innermost(scopes[rel], rel, line)
        loose = _enclosing(by_file.get(rel, ()), rel, line)
        if in_graph and loose != target:
            lenient.setdefault((loose, target), _is_test_path(rel))
        if caller == target:
            continue  # recursion: the graph records no self-edge
        truth.setdefault((caller, target), (f"{rel}:{line}", r["shape"], _is_test_path(rel)))

    graded = {k: v for k, v in truth.items() if args.include_tests or not v[2]}
    hit = {k for k in graded if k in edges}
    by_shape = Counter(v[1] for v in graded.values())
    hit_shape = Counter(graded[k][1] for k in hit)
    print(f"CALLS recall vs Jedi: {args.db}")
    print(
        f"  true (caller, callee) pairs {len(graded)}; in graph {len(hit)}; recall {len(hit) / max(len(graded), 1):.3f}; "
        f"missed {len(graded) - len(hit)}"
    )
    for shape, n in by_shape.most_common():
        print(f"    {shape:10s} {hit_shape[shape]:5d}/{n:<5d} {hit_shape[shape] / n:.3f}")
    nodes = {nid for spans in by_file.values() for _, _, nid, _, _ in spans}
    nodeless = {k for k in graded if (k[0] not in nodes and not k[0].endswith(":File")) or k[1] not in nodes}
    print(
        f"    {'node-less':12s} {len(nodeless & hit):5d}/{len(nodeless):<5d} (caller or callee has no graph node: "
        f"always a miss; counted, not dropped)"
    )
    for bucket in ("in a def", "under if/try"):
        sel = {k for k in graded if where.get(k[0]) == bucket}
        print(
            f"    {bucket:12s} {len(sel & hit):5d}/{len(sel):<5d} {len(sel & hit) / max(len(sel), 1):.3f} "
            f"(caller {'nested in a def' if bucket == 'in a def' else 'a module def inside a module-level if/try/with'})"
        )
    loose_graded = {k for k, t in lenient.items() if args.include_tests or not t}
    print(
        f"  lenient (old metric: caller = innermost extracted symbol, node-less callees dropped): "
        f"{len(loose_graded & edges)}/{len(loose_graded)} = "
        f"{len(loose_graded & edges) / max(len(loose_graded), 1):.3f}"
    )

    # Impact recall: each called non-test definition's upstream set (depth D) in Jedi's call graph vs the graph's
    up_g: dict[str, set[str]] = defaultdict(set)
    for a, b in edges:
        if a != b:
            up_g[b].add(a)
    for label, pairs in (("impact recall", truth), ("lenient impact", lenient)):
        got, tot, complete, n, t_got, t_tot = _impact(pairs, up_g, args.depth)
        print(
            f"  {label} (depth {args.depth}, micro) {got}/{tot} = {got / max(tot, 1):.3f}; targets with complete "
            f"upstream {complete}/{n} = {complete / max(n, 1):.3f}; affected tests {t_got}/{t_tot} = "
            f"{t_got / max(t_tot, 1):.3f}"
        )
    if args.misses:
        with open(args.misses, "w", encoding="utf-8") as f:
            f.write("caller\tcallee\tsite\tshape\n")
            for (caller, target), (site, shape, _) in sorted(graded.items()):
                if (caller, target) not in edges:
                    f.write(f"{caller}\t{target}\t{site}\t{shape}\n")


if __name__ == "__main__":
    main()
