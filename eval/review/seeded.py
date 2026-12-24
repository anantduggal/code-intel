"""Seeded-bug benchmark for ``code-intel review``: does a review catch a known breaking edit, and how often does it
cry wolf?

For a real commit of a public repository, the harness samples targets from the commit's own graph and injects one
known breaking edit at a time:

    signature   add a required parameter to a function or method that has callers, without updating them
    delete      delete a function that is used
    rename      rename a function or method without updating its references
    invert      invert the first condition of a function with several callers
    unreachable add a new helper function that nothing calls

Each mutation is reviewed against the unmodified tree (the engine runs on the two trees; nothing is committed).
A mutation is **detected** when a finding of severity >= warning points at the mutated symbol (its id, the renamed
id, or an anchor inside the mutated lines). Every other >= warning finding on a mutated diff is a **false
positive**. **False alarms** come from clean, real merged commits (first parent), reviewed as they were merged.

    python -m eval.review.seeded --repo ../click --per-kind 8 --clean 30 --out eval/review/results/click.json
    python -m eval.review.seeded --repo ../click --report eval/review/results/click.json   # print the table

Arms: ``graph`` (the deterministic engine) runs here. The LLM arms (a plain diff review, and the same review given
the engine's report and graph context) are run by ``eval/review/llm_arms.py`` on the cases this file writes.
"""

from __future__ import annotations

import argparse
import ast
import json
import random
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from code_intel.constants import NodeKind
from code_intel.review.checks import (
    Index,
    _signature_checkable,
    qual_of,
)
from code_intel.review.engine import review, review_snapshots
from code_intel.review.linemap import diff_texts
from code_intel.review.pack import pack_context
from code_intel.review.snapshot import SnapshotBuilder, git, laid_out, resolve_ref

KINDS = ("signature", "delete", "rename", "invert", "unreachable")
_NEW_PARAMS = ("strict", "timeout", "encoding", "limit", "context", "mode", "verbose", "retries")
_HELPER_NAMES = ("format_label", "normalize_key", "coerce_value", "split_pairs", "merge_options", "render_hint")
_SEV = {"error": 2, "warning": 1, "info": 0}


@dataclass
class Mutation:
    kind: str
    path: str
    symbol: str  # base node id of the mutated symbol (for unreachable: the new symbol's id in head)
    start: int  # mutated line span in the head file
    end: int
    detail: str
    new_symbol: str = ""  # head node id after a rename
    before: str = ""
    after: str = ""


@dataclass
class CaseResult:
    case: str  # mutation id or clean commit sha
    kind: str  # mutation kind or "clean"
    detected: bool | None
    matched: list[str] = field(default_factory=list)  # rules of the findings that matched
    false_positives: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    seconds: float = 0.0
    mutation: dict[str, Any] | None = None
    diff: str = ""  # unified diff, 3 lines of context (what an LLM reviewer reads)
    context: str = ""  # pack_context(): the graph facts per changed symbol
    extra: dict[str, Any] = field(default_factory=dict)  # what a hook adds (eval/review/describe_bench.py)


# ── target sampling ──────────────────────────────────────────────────────────


def _module_level(n) -> bool:
    return "." not in qual_of(n.id)


def _has_outside_caller(ix: Index, sid: str) -> bool:
    n = ix.nodes[sid]
    return any(ix.file_of(e.source_id) != n.file_path or not e.source_id.startswith(n.file_path)
               for e in ix.callers(sid))


def candidates(ix: Index, kind: str) -> list[str]:
    out = []
    for sid, n in ix.symbols.items():
        if ix.is_test(n) or not n.file_path.endswith(".py") or n.name.startswith("__"):
            continue
        if n.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
            continue
        if any(p in n.file_path for p in ("/docs/", "examples/", "docs/", "/scripts/", "benchmarks/")):
            continue
        fan = ix.fan_in(sid)
        if (kind == "signature" and fan >= 1 and _has_outside_caller(ix, sid) and _signature_checkable(n, ix)) or (kind == "delete" and fan >= 1 and _module_level(n)) or (kind == "rename" and fan >= 1 and _has_outside_caller(ix, sid)) or (kind == "invert" and fan >= 3):
            out.append(sid)
        elif kind == "unreachable" and _module_level(n) and fan >= 1:
            out.append(sid)  # an anchor: the new helper goes right after this function
    return sorted(out)


# ── mutations (source edits that must still parse) ───────────────────────────


def _func_node(tree: ast.Module, line: int, name: str):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name and node.lineno == line:
            return node
    for node in ast.walk(tree):  # decorated: the def line is after the decorators
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name and \
                min([d.lineno for d in node.decorator_list] + [node.lineno]) <= line <= node.lineno:
            return node
    return None


def _replace_at(lines: list[str], lineno: int, col: int, end_col: int, text: str) -> None:
    ln = lines[lineno - 1]
    lines[lineno - 1] = ln[:col] + text + ln[end_col:]


def mutate(src: str, n, kind: str, rng: random.Random) -> tuple[str, int, int, str, str] | None:
    """(new source, head start line, head end line, detail, new name) or None when this target cannot take it."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    fn = _func_node(tree, n.start_line or 0, n.name)
    if fn is None:
        return None
    for parent in ast.walk(tree):  # an overloaded name has several defs: one edit is not a realistic change
        body = getattr(parent, "body", None)
        if isinstance(body, list) and fn in body:
            if sum(1 for x in body if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x.name == fn.name) > 1:
                return None
            break
    lines = src.splitlines()
    first = min([d.lineno for d in fn.decorator_list] + [fn.lineno])
    end = fn.end_lineno or fn.lineno
    # byte offsets from ast are utf-8; keep to ascii lines to stay exact
    if kind == "signature":
        a = fn.args
        if a.posonlyargs:
            return None
        existing = {x.arg for x in [*a.args, *a.kwonlyargs]} | ({a.vararg.arg} if a.vararg else set()) | \
            ({a.kwarg.arg} if a.kwarg else set())
        name = next((p for p in rng.sample(_NEW_PARAMS, len(_NEW_PARAMS)) if p not in existing), None)
        if name is None:
            return None
        n_def = len(a.defaults)
        pos = a.args
        first_default = len(pos) - n_def
        if n_def and first_default < len(pos):
            tgt = pos[first_default]
            if not lines[tgt.lineno - 1].isascii():
                return None
            _replace_at(lines, tgt.lineno, tgt.col_offset, tgt.col_offset, f"{name}, ")
        elif pos:
            tgt = pos[-1]
            if not lines[tgt.end_lineno - 1].isascii():
                return None
            _replace_at(lines, tgt.end_lineno, tgt.end_col_offset, tgt.end_col_offset, f", {name}")
        else:
            ln = lines[fn.lineno - 1]
            i = ln.find(f"{fn.name}(")
            if i < 0 or not ln.isascii():
                return None
            j = i + len(fn.name) + 1
            rest = ln[j:].lstrip()
            sep = "" if rest.startswith(")") else ", "
            lines[fn.lineno - 1] = ln[:j] + name + sep + ln[j:]
        return "\n".join(lines) + "\n", fn.lineno, fn.lineno, f"added required parameter '{name}'", ""
    if kind == "delete":
        del lines[first - 1:end]
        while first - 1 < len(lines) and first > 1 and not lines[first - 2].strip() and not lines[first - 1].strip():
            del lines[first - 1]
        return "\n".join(lines) + "\n", max(1, first - 1), max(1, first - 1), f"deleted {fn.name}", ""
    if kind == "rename":
        new = f"{fn.name}_impl" if not fn.name.endswith("_impl") else f"{fn.name}2"
        ln = lines[fn.lineno - 1]
        i = ln.find(f"def {fn.name}(")
        if i < 0:
            return None
        lines[fn.lineno - 1] = ln[:i + 4] + new + ln[i + 4 + len(fn.name):]
        return "\n".join(lines) + "\n", fn.lineno, fn.lineno, f"renamed {fn.name} -> {new}", new
    if kind == "invert":
        for node in ast.walk(fn):
            if node is not fn and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(node, (ast.If, ast.While)) and node.test.lineno == node.test.end_lineno == node.lineno:
                ln = lines[node.lineno - 1]
                if not ln.isascii():
                    continue
                t = node.test
                cond = ln[t.col_offset:t.end_col_offset]
                if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not):
                    new = ln[t.operand.col_offset:t.operand.end_col_offset]
                    if isinstance(t.operand, (ast.BoolOp, ast.Compare, ast.BinOp)) and not new.startswith("("):
                        new = f"({new})"
                else:
                    new = f"not {cond}" if isinstance(t, (ast.Name, ast.Attribute, ast.Call, ast.Subscript)) \
                        else f"not ({cond})"
                _replace_at(lines, node.lineno, t.col_offset, t.end_col_offset, new)
                return "\n".join(lines) + "\n", node.lineno, node.lineno, f"inverted `{cond}`", ""
        return None
    if kind == "unreachable":
        helper = rng.choice(_HELPER_NAMES)
        private = rng.random() < 0.5
        name = f"_{helper}" if private else helper
        if f"def {name}(" in src:
            return None
        body = [f"def {name}(value):", '    """Normalize a value for display."""',
                "    if value is None:", '        return ""', "    return str(value).strip()"]
        insert_at = end  # after the anchor function
        new_lines = [*lines[:insert_at], "", "", *body, *lines[insert_at:]]
        start = insert_at + 3
        return "\n".join(new_lines) + "\n", start, start + len(body) - 1, f"added unused {'private' if private else 'public'} helper {name}", name
    return None


# ── scoring ──────────────────────────────────────────────────────────────────


def _matches(f: dict[str, Any], m: Mutation) -> bool:
    ids = {m.symbol, m.new_symbol} - {""}
    if f.get("symbol") in ids:
        return True
    if f.get("path") == m.path and f.get("line") and m.start - 1 <= f["line"] <= m.end + 1:
        return True
    return m.kind == "delete" and f.get("symbol", "").endswith(f":{m.symbol.rsplit(':', 2)[1]}:Function")


def _related(f: dict[str, Any], m: Mutation) -> bool:
    """A consequence of the mutation rather than noise: its evidence cites the mutated symbol (e.g. a helper whose
    only caller was the deleted function). Neither a detection nor a false positive."""
    qual = m.symbol.rsplit(":", 2)[1] if m.symbol.count(":") >= 2 else m.symbol
    for e in f.get("evidence", []):
        if qual and qual in (e.get("fact") or ""):
            return True
        if e.get("path") == m.path and e.get("line") and m.start - 1 <= e["line"] <= m.end + 1:
            return True
    return False


def score(findings: list[dict[str, Any]], m: Mutation | None, floor: int = 1) -> tuple[bool | None, list[str], list[dict]]:
    loud = [f for f in findings if _SEV[f["severity"]] >= floor]
    if m is None:
        return None, [], loud
    hit = [f for f in loud if _matches(f, m)]
    fps = [f for f in loud if not _matches(f, m) and not _related(f, m)]
    return bool(hit), [f["rule"] for f in hit], fps


def _slim(f: dict[str, Any]) -> dict[str, Any]:
    out = {k: f[k] for k in ("id", "rule", "severity", "confidence", "title", "path", "line", "symbol")}
    out["evidence"] = [{k: e.get(k) for k in ("path", "line", "fact")} for e in f.get("evidence", [])[:10]]
    return out


# ── runs ─────────────────────────────────────────────────────────────────────


def _unified(path: str, old: str, new: str) -> str:
    import difflib

    body = difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", n=3, lineterm="")
    return f"diff --git a/{path} b/{path}\n" + "\n".join(body) + "\n"


def run_seeded(repo: Path, commit: str, per_kind: int, seed: int, log=print, hook=None) -> list[CaseResult]:
    """One case per mutation. ``hook(report, mutation, base_node, new_name)`` may return a dict kept as ``extra``:
    a second measurement on the same report (the description bench) without building the graphs again."""
    rng = random.Random(seed)
    sha = resolve_ref(repo, commit)
    results: list[CaseResult] = []
    with SnapshotBuilder(repo) as sb:
        base = sb.at(sha)
        ix = Index.of(base)
        for kind in KINDS:
            pool = candidates(ix, kind)
            rng.shuffle(pool)
            done = 0
            for sid in pool:
                if done >= per_kind:
                    break
                n = ix.symbols[sid]
                src = "\n".join(base.lines(n.file_path)) + "\n"
                out = mutate(src, n, kind, rng)
                if out is None:
                    continue
                new_src, start, end, detail, new_name = out
                try:
                    ast.parse(new_src)
                except SyntaxError:
                    continue
                head_root = sb.scratch() / f"mut-{kind}-{done}"
                if head_root.exists():
                    shutil.rmtree(head_root)
                shutil.copytree(laid_out(base), head_root)
                (head_root / n.file_path).write_text(new_src)
                t = time.perf_counter()
                head = sb.from_dir(head_root, base.files, label=f"{kind}-{done}")
                diff = diff_texts({n.file_path: ("\n".join(base.lines(n.file_path)) + "\n", new_src)})
                rep = review_snapshots(base, head, diff)
                secs = time.perf_counter() - t
                new_id = ""
                if kind == "rename":
                    new_id = sid.replace(f":{qual_of(sid)}:", f":{qual_of(sid).rsplit('.', 1)[0] + '.' if '.' in qual_of(sid) else ''}{new_name}:")
                symbol = sid if kind != "unreachable" else f"{n.file_path}:{new_name}:{NodeKind.FUNCTION}"
                m = Mutation(kind, n.file_path, symbol, start, end, detail, new_id,
                             before=base.line(n.file_path, n.start_line).strip()[:120],
                             after=new_src.splitlines()[start - 1].strip()[:120] if start - 1 < len(new_src.splitlines()) else "")
                data = rep.to_dict()["findings"]
                detected, rules, fps = score(data, m)
                results.append(CaseResult(f"{kind}-{done}:{qual_of(sid)}", kind, detected, rules,
                                          [_slim(f) for f in fps], [_slim(f) for f in data], round(secs, 2), asdict(m),
                                          diff=_unified(n.file_path, "\n".join(base.lines(n.file_path)) + "\n", new_src),
                                          context=pack_context(rep, rep.context)))
                if hook is not None:
                    results[-1].extra = hook(rep, m, n, new_name)
                log(f"  {kind:11} {'HIT ' if detected else 'MISS'} {qual_of(sid):45} {detail}  "
                    f"[{', '.join(rules) or '-'}] fp={len(fps)} {secs:.1f}s")
                shutil.rmtree(head_root, ignore_errors=True)
                done += 1
    return results


def run_clean(repo: Path, commit: str, count: int, log=print, hook=None) -> list[CaseResult]:
    revs = str(git(repo, "rev-list", "--first-parent", f"--max-count={count}", resolve_ref(repo, commit))).split()
    results = []
    cache = repo / ".code-intel" / "review-cache"
    for sha in revs:
        parents = str(git(repo, "rev-list", "--parents", "-n", "1", sha)).split()
        if len(parents) < 2:
            continue
        t = time.perf_counter()
        try:
            rep = review(repo, base=parents[1], head=sha, cache_dir=cache)
        except Exception as exc:  # noqa: BLE001 -- a bench keeps going
            log(f"  clean {sha[:10]} error: {exc}")
            continue
        secs = time.perf_counter() - t
        data = rep.to_dict()["findings"]
        _, _, loud = score(data, None)
        text = str(git(repo, "diff", "--no-color", "--no-ext-diff", "-U3", "-M", parents[1], sha))
        results.append(CaseResult(sha[:10], "clean", None, [], [_slim(f) for f in loud], [_slim(f) for f in data],
                                  round(secs, 2), diff=text[:200_000],
                                  context=pack_context(rep, rep.context) if rep.context is not None else ""))
        if hook is not None:
            results[-1].extra = hook(rep, sha)
        log(f"  clean {sha[:10]} errors={sum(f['severity'] == 'error' for f in loud)} "
            f"warnings={sum(f['severity'] == 'warning' for f in loud)} {secs:.1f}s")
    return results


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    by_kind: dict[str, dict[str, Any]] = {}
    for kind in KINDS:
        rs = [r for r in results if r.kind == kind]
        if rs:
            hits = sum(1 for r in rs if r.detected)
            by_kind[kind] = {"n": len(rs), "detected": hits, "recall": round(hits / len(rs), 3),
                             "false_positives": sum(len(r.false_positives) for r in rs)}
    seeded = [r for r in results if r.kind != "clean"]
    tp = sum(1 for r in seeded if r.detected)
    fp = sum(len(r.false_positives) for r in seeded)
    clean = [r for r in results if r.kind == "clean"]
    errs = sum(1 for r in clean for f in r.false_positives if f["severity"] == "error")
    warns = sum(1 for r in clean for f in r.false_positives if f["severity"] == "warning")
    return {
        "seeded": {"n": len(seeded), "detected": tp, "recall": round(tp / len(seeded), 3) if seeded else None,
                   "precision": round(tp / (tp + fp), 3) if tp + fp else None, "by_kind": by_kind},
        "clean": {"commits": len(clean), "errors": errs, "warnings": warns,
                  "commits_with_error": sum(1 for r in clean if any(f["severity"] == "error" for f in r.false_positives)),
                  "commits_with_warning_or_error": sum(1 for r in clean if r.false_positives),
                  "errors_per_commit": round(errs / len(clean), 3) if clean else None,
                  "loud_per_commit": round((errs + warns) / len(clean), 3) if clean else None},
        "seconds_per_case": round(sum(r.seconds for r in results) / len(results), 2) if results else None,
    }


def render(summary: dict[str, Any], label: str = "") -> str:
    s, c = summary["seeded"], summary["clean"]
    rows = [f"## {label}".rstrip(), "", "| kind | n | detected | recall | false positives |", "|---|---:|---:|---:|---:|"]
    for k, v in s["by_kind"].items():
        rows.append(f"| {k} | {v['n']} | {v['detected']} | {v['recall']:.2f} | {v['false_positives']} |")
    recall = "-" if s["recall"] is None else f"{s['recall']:.2f}"  # a clean-only run (--per-kind 0) seeds nothing
    rows.append(f"| **all seeded** | {s['n']} | {s['detected']} | **{recall}** | precision **{s['precision']}** |")
    rows += ["", (f"Clean merged commits: {c['commits']}; errors {c['errors']} ({c['commits_with_error']} commits), "
                  f"warnings {c['warnings']}; commits with any warning/error: {c['commits_with_warning_or_error']}."),
             f"Seconds per case: {summary['seconds_per_case']}."]
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.review.seeded", description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--commit", default="HEAD", help="seed mutations into this commit (default HEAD)")
    ap.add_argument("--per-kind", type=int, default=8)
    ap.add_argument("--clean", type=int, default=30, help="clean first-parent merge commits to review")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--report", type=Path, help="print the table of a results file and exit")
    args = ap.parse_args(argv)
    if args.report:
        data = json.loads(args.report.read_text())
        print(render(data["summary"], data.get("label", "")))
        return 0
    repo = args.repo.resolve()
    t0 = time.perf_counter()
    print(f"seeded mutations into {repo.name}@{args.commit}")
    results = run_seeded(repo, args.commit, args.per_kind, args.seed)
    if args.clean:
        print(f"clean merged commits ({args.clean})")
        results += run_clean(repo, args.commit, args.clean)
    summary = summarize(results)
    label = f"{repo.name}@{resolve_ref(repo, args.commit)[:10]} (seed {args.seed}, {args.per_kind}/kind)"
    if args.out:  # written before the table, so a long run's cases are kept whatever the table does
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"label": label, "repo": repo.name, "commit": resolve_ref(repo, args.commit),
                                        "seed": args.seed, "per_kind": args.per_kind, "summary": summary,
                                        "cases": [asdict(r) for r in results],
                                        "elapsed_s": round(time.perf_counter() - t0, 1)}, indent=1) + "\n")
    print(render(summary, label))
    return 0


if __name__ == "__main__":
    sys.exit(main())
