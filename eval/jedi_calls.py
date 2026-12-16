#!/usr/bin/env python3
"""Grade every CALLS edge of a built graph against Jedi, a static Python resolver (MIT; dev extra only).

For each edge, ask Jedi where the callee name at the call site goes (``goto`` following imports, plus
``infer``, which follows a local alias to its value) and compare with the edge's callee:

  AGREE     Jedi finds a definition with the callee's name in the callee's file
  DISAGREE  Jedi resolves the name somewhere else (another file, the stdlib, a builtin)
  UNKNOWN   Jedi resolves nothing, or the callee name is not on the call line

Precision per tier is agree / (agree + disagree); UNKNOWN edges are reported, not counted. Jedi never
runs the subject code; its cache goes under $TMPDIR. Calibrate it on the hand labels first.

Usage (from the repo root; the subject checkout must be at the sha the graph was built from):
    uv run --extra dev python eval/jedi_calls.py calibrate --repo click --src <checkout>
    uv run --extra dev python eval/jedi_calls.py edges --db <graph.db> --src <checkout> [--out graded.jsonl]
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

LABELS = Path(__file__).resolve().parent / "labels"
VERDICTS = ("AGREE", "DISAGREE", "UNKNOWN")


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

    def judge(self, caller_file: str, line: int, callee_qual: str, callee_kind: str, callee_file: str) -> tuple[str, str]:
        """Verdict and where Jedi went, for a call at ``caller_file:line`` bound to ``callee_qual``."""
        parts = callee_qual.split(".")
        leaf = parts[-1]
        want = {leaf}
        if leaf == "__init__" and len(parts) > 1:  # ``Cls(...)`` bound to ``Cls.__init__``
            leaf = parts[-2]
            want.add(leaf)
        if callee_kind == "Class":
            want.add("__init__")
        try:
            script = self._script(caller_file)
            text = self._lines[caller_file][line - 1]
        except (OSError, IndexError):
            return "UNKNOWN", "no source line"
        m = re.search(rf"\b{re.escape(leaf)}\s*\(", text) or re.search(rf"\b{re.escape(leaf)}\b", text)
        if m is None:
            return "UNKNOWN", "callee name not on the call line"
        try:
            found = list(script.goto(line, m.start(), follow_imports=True)) + list(script.infer(line, m.start()))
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
                    try:
                        found += list(script.goto(d.line, eq + 1 + rhs.start(), follow_imports=True))
                    except Exception:  # noqa: BLE001
                        pass
        if not found:
            return "UNKNOWN", "jedi found no definition"
        seen = []
        for d in found:
            rel = os.path.relpath(str(d.module_path), str(self.src)) if d.module_path else "<builtin>"
            seen.append(f"{rel}:{d.line}:{d.name}")
            if rel == callee_file and d.name in want:
                return "AGREE", seen[-1]
        return "DISAGREE", "; ".join(seen[:3])


def _report(tally: Counter, key_name: str) -> None:
    for key in sorted({k for k, _ in tally}):
        a, d, u = (tally[(key, v)] for v in VERDICTS)
        prec = f"{a / (a + d):.3f}" if a + d else "n/a"
        print(f"  {key_name}={key:16s} edges={a + d + u:5d} agree={a:5d} disagree={d:4d} unknown={u:4d} precision={prec}")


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
    import kuzu

    from code_intel.db import open_database

    oracle = Oracle(Path(args.src))
    conn = kuzu.Connection(open_database(args.db, read_only=True))
    res = conn.execute(
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type = 'CALLS' "
        "RETURN a.id, a.file_path, b.id, b.kind, b.file_path, r.metadata"
    )
    tally: Counter = Counter()
    out = open(args.out, "w", encoding="utf-8") if args.out else None
    while res.has_next():
        src_id, caller_file, dst_id, kind, callee_file, meta = res.get_next()
        meta = json.loads(meta) if meta else {}
        tier = meta.get("resolution_tier", "?")
        line = int(meta.get("source_line") or 0)
        qual = dst_id.rsplit(":", 2)[1] if dst_id.count(":") >= 2 else dst_id
        if not callee_file or callee_file.startswith("<"):
            verdict, where = "UNKNOWN", "callee outside the repo"
        else:
            verdict, where = oracle.judge(caller_file, line, qual, kind, callee_file)
        tally[(tier, verdict)] += 1
        if out:
            out.write(json.dumps({"source": src_id, "target": dst_id, "tier": tier, "line": line,
                                  "jedi": verdict, "where": where}) + "\n")
    if out:
        out.close()
    print(f"CALLS graded by jedi: {args.db}")
    _report(tally, "tier")
    a = sum(v for (_, k), v in tally.items() if k == "AGREE")
    d = sum(v for (_, k), v in tally.items() if k == "DISAGREE")
    u = sum(v for (_, k), v in tally.items() if k == "UNKNOWN")
    print(f"  all edges={a + d + u} agree={a} disagree={d} unknown={u} precision={a / (a + d):.3f}" if a + d else "  no edges")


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
