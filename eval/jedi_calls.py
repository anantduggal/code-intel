#!/usr/bin/env python3
"""Grade every CALLS edge of a built graph against Jedi, a static Python resolver (MIT; dev extra only).

For each edge, ask Jedi where the callee name at the call site goes (``goto`` following imports, plus
``infer``, which follows a local alias to its value) and compare with the edge's callee:

  AGREE     Jedi finds the callee's definition: same file and name, and (in ``edges``) a line inside the
            callee node's span, so ``A.render`` and ``B.render`` in one file are told apart
  DISPATCH  Jedi finds ``Base.m`` and the edge goes to an override ``Sub.m``, Sub reaching Base through the
            graph's EXTENDS edges. Jedi never follows overrides, so a correct dispatch edge would otherwise
            read as DISAGREE; it counts as correct
  DISAGREE  Jedi resolves the name somewhere else (another file or class, the stdlib, a builtin)
  UNKNOWN   Jedi resolves nothing, or the callee name is not on the call line

Jedi is asked at the place that the edge says it was read from. An edge for which no call is written (a class and the constructor
it runs, a test and its fixture) is not graded.

Precision per tier is (agree + dispatch) / (agree + dispatch + disagree); UNKNOWN edges are reported, not
counted. An empty Jedi answer is retried once in a fresh session (inference state persists inside one).
Jedi never runs the subject code; its cache goes under $TMPDIR. Calibrate it on the hand labels first.

Usage (from the repo root; the subject checkout must be at the sha the graph was built from):
    uv run --extra dev python eval/jedi_calls.py calibrate --repo click --src <checkout>
    uv run --extra dev python eval/jedi_calls.py edges --db <graph.db> --src <checkout> [--out graded.jsonl]
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval.oracle.call_places import NO_CALL_WRITTEN

LABELS = Path(__file__).resolve().parent / "labels"
VERDICTS = ("AGREE", "DISPATCH", "DISAGREE", "UNKNOWN")


class Oracle:
    def __init__(self, src: Path) -> None:
        import jedi  # imported here so --help works without the dev extra

        jedi.settings.cache_directory = os.path.join(os.environ.get("TMPDIR", "/tmp"), "code-intel-jedi-cache")
        self.src = src.resolve()
        paths = [str(self.src)] + ([str(self.src / "src")] if (self.src / "src").is_dir() else [])
        # The checkout plus the stdlib only: this venv's site-packages may hold another copy of the
        # subject (code-intel itself depends on click), which would win the import.
        stdlib = [p for p in sys.path if p and "site-packages" not in p and Path(p).resolve() != Path.cwd().resolve()]
        self._jedi = jedi
        self.project = jedi.Project(path=str(self.src), sys_path=paths + stdlib, smart_sys_path=False)
        self._scripts: dict[str, object] = {}
        self._lines: dict[str, list[str]] = {}

    def _script(self, rel: str):
        if rel not in self._scripts:
            text = (self.src / rel).read_text(encoding="utf-8", errors="replace")
            self._lines[rel] = text.splitlines()
            self._scripts[rel] = self._jedi.Script(text, path=str(self.src / rel), project=self.project)
        return self._scripts[rel]

    def _ask(self, caller_file: str, line: int, col: int, fresh: bool = False) -> list:
        script: Any = self._script(caller_file)  # a jedi.Script (jedi is a dev extra, imported lazily)
        if fresh:
            script = self._jedi.Script("\n".join(self._lines[caller_file]) + "\n",
                                       path=str(self.src / caller_file), project=self.project)
        return list(script.goto(line, col, follow_imports=True)) + list(script.infer(line, col))

    def judge(
        self, caller_file: str, line: int, callee_qual: str, callee_kind: str, callee_file: str,
        callee_span: tuple[int, int] | None = None, is_override=None, column: int | None = None,
        property_of: tuple[int, int] | None = None, runs_its_call=None,
    ) -> tuple[str, str]:
        """Verdict and where Jedi went, for a call at ``caller_file:line`` bound to ``callee_qual``.

        ``callee_span`` (start, end lines of the callee node) makes AGREE class-exact; ``is_override(rel, line,
        name)`` says whether the Jedi definition at rel:line is a base-class method the callee overrides. ``column``: where the
        called name stands on the line; without it, it is looked for by the callee's name. ``property_of`` (start, end lines of
        the class) for a property that is read: its setter, and an assignment to its name in there, which runs the setter, are
        the property, too. ``runs_its_call(rel, line)`` says whether an object of the class at rel:line runs the callee, a
        ``__call__`` that the class inherits."""
        parts = callee_qual.split(".")
        leaf = parts[-1]
        want = {leaf}
        if leaf in ("__init__", "__call__") and len(parts) > 1:  # ``Cls(...)`` bound to ``Cls.__init__``, ``obj(...)`` to its class
            leaf = parts[-2]
            want.add(leaf)
        if callee_kind == "Class":
            want.add("__init__")
        try:
            script = self._script(caller_file)
            text = self._lines[caller_file][line - 1]
        except (OSError, IndexError):
            return "UNKNOWN", "no source line"
        if column is None:
            m = re.search(rf"\b{re.escape(leaf)}\s*\(", text) or re.search(rf"\b{re.escape(leaf)}\b", text)
            if m is None:
                return "UNKNOWN", "callee name not on the call line"
            column = m.start()
        try:
            found = self._ask(caller_file, line, column) or self._ask(caller_file, line, column, fresh=True)
        except Exception as exc:  # noqa: BLE001 - Jedi raises internal errors on unusual code
            return "UNKNOWN", f"jedi error {type(exc).__name__}"
        # ``f = Cls.method`` then ``f()``: goto stops at the local alias and infer yields the descriptor's
        # ``__get__``. Follow the alias once, from the name on the right of its ``=``.
        for d in list(found):
            if d.type == "statement" and d.module_path and Path(d.module_path).resolve() == (self.src / caller_file).resolve():
                alias_line = self._lines[caller_file][d.line - 1]
                eq = alias_line.find("=")
                rhs = re.search(rf"\b{re.escape(leaf)}\b", alias_line[eq + 1:]) if eq >= 0 else None
                if rhs is not None:
                    # Jedi raises internal errors on unusual code; an alias it cannot follow adds nothing
                    with contextlib.suppress(Exception):
                        found += list(script.goto(d.line, eq + 1 + rhs.start(), follow_imports=True))
        if not found:
            return "UNKNOWN", "jedi found no definition"
        seen = []
        own_name = parts[-1]  # the callee's own name: its definition line must sit in the callee's span
        dispatch = None
        for d in found:
            rel = os.path.relpath(str(d.module_path), str(self.src)) if d.module_path else "<builtin>"
            seen.append(f"{rel}:{d.line}:{d.name}")
            if rel == callee_file and d.name in want:
                exact = callee_span is None or d.name != own_name or callee_span[0] <= (d.line or 0) <= callee_span[1]
                set_there = property_of is not None and d.type != "param" and property_of[0] <= (d.line or 0) <= property_of[1]
                if exact or set_there:
                    return "AGREE", seen[-1]
            if runs_its_call is not None and runs_its_call(rel, d.line):
                return "AGREE", seen[-1]
            if dispatch is None and is_override is not None and d.name == parts[-1] and is_override(rel, d.line, d.name):
                dispatch = seen[-1]
        if dispatch is not None:
            return "DISPATCH", dispatch
        return "DISAGREE", "; ".join(seen[:3])


def _report(tally: Counter, key_name: str) -> None:
    for key in sorted({k for k, _ in tally}):
        a, x, d, u = (tally[(key, v)] for v in VERDICTS)
        prec = f"{(a + x) / (a + x + d):.3f}" if a + x + d else "n/a"
        print(f"  {key_name}={key:16s} edges={a + x + d + u:5d} agree={a:5d} dispatch={x:4d} disagree={d:4d} "
              f"unknown={u:4d} precision={prec}")


def calibrate(args: argparse.Namespace) -> None:
    oracle = Oracle(Path(args.src))
    tally: Counter = Counter()
    for sheet in sorted(LABELS.glob(f"{args.repo}-calls-*.tsv")):
        with open(sheet, encoding="utf-8") as f:
            for r in csv.DictReader(f, delimiter="\t"):
                qual = r["callee"].split(":", 1)[-1]
                verdict, where = oracle.judge(r["caller_file"], int(r["line"]), qual, "", r["callee_file"])
                tally[(r["label"], verdict)] += 1
                if args.verbose or (r["label"], verdict) in (("correct", "DISAGREE"), ("wrong", "AGREE")):
                    print(f"{sheet.name}\t{r['label']}\t{verdict}\t{r['caller_file']}:{r['line']}\t{r['callee']}\t{where}")
    print(f"[{args.repo}] human label x jedi verdict: {dict(sorted(tally.items()))}")
    wrong_agree, right_disagree = tally[("wrong", "AGREE")], tally[("correct", "DISAGREE")]
    print(f"  jedi AGREE on a wrong edge: {wrong_agree} of {sum(v for (label, _), v in tally.items() if label == 'wrong')}; "
          f"jedi DISAGREE on a correct edge: {right_disagree} of {sum(v for (label, _), v in tally.items() if label == 'correct')}")


def grade_edges(args: argparse.Namespace) -> None:
    from code_intel.db import GraphStore

    oracle = Oracle(Path(args.src))
    graph = GraphStore(args.db)
    graph.init_db(read_only=True)
    spans: dict[str, tuple[int, int]] = {}
    methods_at: dict[str, list[tuple[int, int, str]]] = {}
    for nid, kind, fp, start, end in graph.query("SELECT n.id, n.kind, n.file_path, n.start_line, n.end_line FROM "
                                                 "CodeNode n WHERE n.kind IN ('Function', 'Method', 'Class')"):
        spans[nid] = (start or 0, end or 0)
        if kind == "Method":
            methods_at.setdefault(fp, []).append((start or 0, end or 0, nid))
    parents: dict[str, set[str]] = {}
    for a_id, b_id in graph.query("SELECT a.id, b.id FROM Link r JOIN CodeNode a ON a.num = r.source JOIN CodeNode b ON "
                                  "b.num = r.target WHERE r.type = 'EXTENDS'"):
        parents.setdefault(a_id, set()).add(b_id)

    def class_of(method_id: str) -> str:
        fp, qual, _ = method_id.rsplit(":", 2)
        return f"{fp}:{qual.rsplit('.', 1)[0]}:Class"

    def reaches(sub: str, base: str) -> bool:
        stack, seen = [sub], {sub}
        while stack:
            for p in parents.get(stack.pop(), ()):
                if p == base:
                    return True
                if p not in seen:
                    seen.add(p)
                    stack.append(p)
        return False

    def override_check(dst_id: str):
        if not dst_id.endswith(":Method"):
            return None
        sub = class_of(dst_id)

        def is_override(rel: str, line: int, name: str) -> bool:
            for start, end, mid in methods_at.get(rel, ()):
                if mid.rsplit(":", 2)[1].rsplit(".", 1)[-1] == name and start <= (line or 0) <= min(end, start + 40):
                    return mid != dst_id and reaches(sub, class_of(mid))
            return False
        return is_override

    classes = {(nid.rsplit(":", 2)[0], span[0]): nid for nid, span in spans.items() if nid.endswith(":Class")}

    def call_check(dst_id: str):
        if not dst_id.endswith(".__call__:Method"):
            return None
        return lambda rel, line: (heir := classes.get((rel, line))) is not None and reaches(heir, class_of(dst_id))

    calls = graph.query(
        "SELECT a.id, a.file_path, b.id, b.kind, b.file_path, r.metadata FROM Link r JOIN CodeNode a ON a.num = "
        "r.source JOIN CodeNode b ON b.num = r.target WHERE r.type = 'CALLS'"
    )
    tally: Counter = Counter()
    with contextlib.ExitStack() as stack:
        out = stack.enter_context(open(args.out, "w", encoding="utf-8")) if args.out else None
        _grade_rows(calls, out, tally, oracle, spans, override_check, call_check)
    print(f"CALLS graded by jedi: {args.db}")
    _report(tally, "tier")
    a, x, d, u = (sum(v for (_, k), v in tally.items() if k == verdict) for verdict in VERDICTS)
    print(f"  all edges={a + x + d + u} agree={a} dispatch={x} disagree={d} unknown={u} "
          f"precision={(a + x) / (a + x + d):.3f}" if a + x + d else "  no edges")


def _grade_rows(calls, out, tally: Counter, oracle, spans: dict, override_check, call_check) -> None:
    """Judge each CALLS row with Jedi, tally (tier, verdict), and write one JSON line per edge to ``out``."""
    for src_id, caller_file, dst_id, kind, callee_file, meta in calls:
        meta = json.loads(meta) if meta else {}
        tier = meta.get("resolution_tier", "?")
        if tier in NO_CALL_WRITTEN:
            continue
        line = int(meta.get("source_line") or 0)
        qual = dst_id.rsplit(":", 2)[1] if dst_id.count(":") >= 2 else dst_id
        if not callee_file or callee_file.startswith("<"):
            verdict, where = "UNKNOWN", "callee outside the repo"
        else:
            line, column = meta.get("call_at") or (line, None)
            owner = f"{callee_file}:{qual.rpartition('.')[0]}:Class" if meta.get("call_type") == "property" else ""
            verdict, where = oracle.judge(caller_file, line, qual, kind, callee_file, callee_span=spans.get(dst_id),
                                          is_override=override_check(dst_id), column=column, property_of=spans.get(owner),
                                          runs_its_call=call_check(dst_id))
        tally[(tier, verdict)] += 1
        if out:
            out.write(json.dumps({"source": src_id, "target": dst_id, "tier": tier, "line": line,
                                  "jedi": verdict, "where": where}) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    c = sub.add_parser("calibrate", help="compare Jedi with the hand-labelled CALLS sheets in eval/labels/")
    c.add_argument("--repo", required=True, help="label set name: click, rich or code-intel")
    c.add_argument("--src", required=True, help="checkout of the subject repo at the labelled sha")
    c.add_argument("--verbose", action="store_true", help="print every row, not only the disagreements")
    e = sub.add_parser("edges", help="grade every CALLS edge in a graph.db")
    e.add_argument("--db", required=True)
    e.add_argument("--src", required=True, help="checkout the graph was built from")
    e.add_argument("--out", help="write one JSON line per graded edge")
    args = ap.parse_args()
    calibrate(args) if args.mode == "calibrate" else grade_edges(args)


if __name__ == "__main__":
    sys.exit(main())
