"""Run every eval scorer on the pinned public subjects and write the numbers the docs quote.

The docs never carry a hand-typed number: ``docs/benchmarks.md`` and the numbers table in ``README.md`` (between
``<!-- numbers:start -->`` and ``<!-- numbers:end -->``) are written by this script, with the command beside each
number and the commits it measured.

Subjects (shallow clones at the tags the label sheets in eval/labels/ are pinned to):
    git clone --depth 1 --branch 8.1.8   https://github.com/pallets/click   <cache>/click
    git clone --depth 1 --branch v13.9.4 https://github.com/Textualize/rich <cache>/rich
code-intel itself is measured from the working tree (``--self .``).

Usage (from the repo root, with the dev extra for Jedi):
    uv run --extra dev python eval/doc_numbers.py --subject click=<cache>/click --subject rich=<cache>/rich \\
        --self . --work <scratch dir> --write
Without ``--write`` it prints the results and changes nothing. ``--json`` prints them as JSON. ``--from-json`` re-renders the
pages from a saved result without rerunning anything.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "eval"
PY = sys.executable
MARK_START, MARK_END = "<!-- numbers:start -->", "<!-- numbers:end -->"


def _run(cmd: list[str], cwd: Path = ROOT, env: dict | None = None) -> tuple[str, float]:
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env={**os.environ, **(env or {})}, check=False)
    took = time.perf_counter() - t0
    if proc.returncode != 0:
        raise SystemExit(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
    return proc.stdout, took


def _git_sha(path: Path) -> str:
    out = subprocess.run(["git", "rev-parse", "--short=9", "HEAD"], cwd=path, capture_output=True, text=True, check=False)
    return out.stdout.strip()


def _code_intel() -> list[str]:
    return [PY, "-m", "code_intel.cli"]


def _machine() -> str:
    """Where the wall times come from: the OS, the architecture and the cores this process may use (a job's slot can
    have fewer than its host)."""
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    return f"{platform.system()} {platform.machine()}, {cores} cores"


def _on(meta: dict) -> str:
    """" on <machine>" for a result that names its machine; results saved before they did name none."""
    return f" on {meta['machine']}" if meta.get("machine") else ""


def measure(name: str, src: Path, work: Path, label_set: str | None, jedi: bool) -> dict:
    db = work / name / "graph.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    r: dict = {"subject": name, "sha": _git_sha(src), "commands": {}}

    cmd = [*_code_intel(), "build", "--repo", str(src), "--db", str(db)]
    out, took = _run(cmd)
    m_nodes = re.search(r"Nodes: (\d+)", out)
    m_edges = re.search(r"Edges: (\d+)", out)
    r["build_s"] = round(took, 1)
    r["nodes"] = int(m_nodes.group(1)) if m_nodes else None
    r["edges"] = int(m_edges.group(1)) if m_edges else None
    r["commands"]["build"] = f"code-intel build --repo {name} --db {name}.db   (wall time)"

    if label_set:
        out, _ = _run([PY, str(EVAL / "score_labels.py"), "--db", str(db), "--repo", label_set, "--json"])
        labels = json.loads(out.strip().splitlines()[-1])
        r["labels"] = labels
        r["commands"]["labels"] = f"python eval/score_labels.py --db {name}.db --repo {label_set} --json"

    if jedi:
        graded = work / name / "jedi_calls.jsonl"
        _run([PY, str(EVAL / "jedi_calls.py"), "edges", "--db", str(db), "--src", str(src), "--out", str(graded)])
        verdicts = [json.loads(line)["jedi"] for line in graded.read_text().splitlines() if line.strip()]
        agree, disagree = verdicts.count("AGREE"), verdicts.count("DISAGREE")
        r["calls"] = {
            "edges": len(verdicts),
            "agree": agree,
            "disagree": disagree,
            "unknown": verdicts.count("UNKNOWN"),
            "precision": round(agree / (agree + disagree), 4) if agree + disagree else None,
        }
        r["commands"]["calls"] = f"python eval/jedi_calls.py edges --db {name}.db --src {name}"

        out, _ = _run([PY, str(EVAL / "impact_refs.py"), "--db", str(db), "--src", str(src), "--k", "5"])
        arms = {}
        for line in out.splitlines():
            m = re.match(r"\s+(\w+)\s+blind (\d+)/(\d+).*recall\(all\) ([\d.]+)\s+P@5 ([\d.]+)\s+R@5 ([\d.]+)\s+F1@5 ([\d.]+)", line)
            if m:
                arms[m.group(1)] = {"blind": int(m.group(2)), "graded": int(m.group(3)), "recall_all": float(m.group(4)),
                                    "p5": float(m.group(5)), "r5": float(m.group(6)), "f1_5": float(m.group(7))}
        r["impact"] = arms
        r["commands"]["impact"] = f"python eval/impact_refs.py --db {name}.db --src {name} --k 5"

    docs_out = work / name / "docs"
    out, took = _run([*_code_intel(), "docs", "--repo", str(src), "--db", str(db), "--out", str(docs_out), "--json"])
    r["docs_s"] = round(took, 1)
    r["docs_pages"] = len(json.loads(out)["pages"])
    facts_cmd = [PY, str(EVAL / "docs_facts.py"), "--docs", str(docs_out), "--src", str(src), "--db", str(db), "--json"]
    if jedi:
        facts_cmd.append("--jedi")
    out, _ = _run(facts_cmd)
    facts = json.loads(out)
    r["docs_facts"] = {k: facts[k] for k in ("sym", "doc", "count", "edge", "edge_jedi", "coverage") if k in facts}
    r["commands"]["docs"] = f"code-intel docs --repo {name} --db {name}.db --out docs-{name}"
    r["commands"]["docs_facts"] = f"python eval/docs_facts.py --docs docs-{name} --src {name} --db {name}.db" + (" --jedi" if jedi else "")
    return r


# ── rendering ────────────────────────────────────────────────────────────────────────────────────


def _fmt(v, digits: int = 3) -> str:
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def _dead_precision(r: dict) -> str:
    """Precision on the labelled sample the graph still calls dead (the `dead` sheet), e.g. "1.00 (3 of 40)"."""
    s = (r.get("labels") or {}).get("dead")
    if not s:
        return "–"
    p = s.get("precision_on_still_dead")
    return f"{_fmt(p, 2)} ({s['still_dead']} of {s['labelled']} still flagged)" if p is not None else f"no labelled row flagged (of {s['labelled']})"


def _fact_acc(r: dict) -> str:
    f = r.get("docs_facts", {})
    checked = sum(f[k]["checked"] for k in ("sym", "doc", "count", "edge") if k in f)
    verified = sum(f[k]["verified"] for k in ("sym", "doc", "count", "edge") if k in f)
    return f"{verified}/{checked}" if checked else "–"


def render_readme_table(results: list[dict], meta: dict) -> str:
    rows = [
        "| | " + " | ".join(r["subject"] for r in results) + " |",
        "|---|" + "---:|" * len(results),
        "| Full build, wall time | " + " | ".join(f"{r['build_s']} s" for r in results) + " |",
        "| Graph size (nodes / edges) | " + " | ".join(f"{r['nodes']:,} / {r['edges']:,}" for r in results) + " |",
        "| CALLS precision vs Jedi | " + " | ".join(_fmt((r.get("calls") or {}).get("precision")) for r in results) + " |",
        "| impact F1@5 vs Jedi references | " + " | ".join(_fmt(((r.get("impact") or {}).get("dependents") or {}).get("f1_5")) for r in results) + " |",
        "| Dead-code precision, labelled sample | " + " | ".join(_dead_precision(r) for r in results) + " |",
        "| Generated-docs facts verified | " + " | ".join(_fact_acc(r) for r in results) + " |",
    ]
    # The table sits in a snippet section that the docs site's home page includes; the README-only line with its
    # README-relative link stays outside it.
    return (
        "<!-- --8<-- [start:numbers] -->\n" + "\n".join(rows) + "\n<!-- --8<-- [end:numbers] -->\n\n"
        f"Measured by `python eval/doc_numbers.py` at code-intel `{meta['code_intel']}`{_on(meta)}; commands and details in "
        "[docs/benchmarks.md](docs/benchmarks.md)."
    )


def render_benchmarks(results: list[dict], meta: dict) -> str:
    out = [
        "# Benchmarks",
        "",
        "<!-- Generated by eval/doc_numbers.py; do not edit by hand. Rerun it to refresh every number on this page. -->",
        "",
        (f"Measured at code-intel `{meta['code_intel']}` on public repos pinned to the commits the label sheets use. "
        "Every number below comes from a script in `eval/`, run by `eval/doc_numbers.py`; the command is beside it."),
        "",
        "```bash",
        "uv run --extra dev python eval/doc_numbers.py --subject click=<click@8.1.8> --subject rich=<rich@v13.9.4> --self . --work <scratch dir> --write",
        "```",
        "",
        ("Indexing speed on larger repositories (Django, CPython, VS Code and more), base against a change, is measured by a "
        "separate driver: [Indexing speed](perf.md)."),
        "",
        "| Subject | Commit |",
        "|---|---|",
        *[f"| {r['subject']} | `{r['sha']}` |" for r in results],
        "",
        "## Build",
        "",
        "| Subject | Wall time | Nodes | Edges |",
        "|---|---:|---:|---:|",
        *[f"| {r['subject']} | {r['build_s']} s | {r['nodes']:,} | {r['edges']:,} |" for r in results],
        "",
        f"Command: `{results[0]['commands']['build']}`. One run{_on(meta) or ' on a shared machine'}, shared with other jobs; "
        "treat it as a rough size, not a benchmark.",
        "",
    ]
    if any("calls" in r for r in results):
        out += [
            "## Call edges against Jedi",
            "",
            ("Every CALLS edge in the graph, graded by Jedi (a static Python resolver that never runs the code): AGREE when "
            "Jedi resolves the call site to the same definition, DISAGREE when it resolves elsewhere, UNKNOWN when it "
            "resolves nothing. Precision = agree / (agree + disagree)."),
            "",
            "| Subject | Edges | Agree | Disagree | Unknown | Precision |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for r in results:
            c = r.get("calls")
            if c:
                out.append(f"| {r['subject']} | {c['edges']} | {c['agree']} | {c['disagree']} | {c['unknown']} | {_fmt(c['precision'])} |")
        out += ["", f"Command: `{next(r for r in results if 'calls' in r)['commands']['calls']}`", ""]
    if any("impact" in r for r in results):
        out += [
            "## Impact against Jedi references",
            "",
            ("For every non-test class and function, Jedi's project-wide references give the files that use it. `impact` "
            "is graded on its first 5 files (F1@5). `dependents` is the shipped impact (every dependent edge); "
            "`calls_only` is the old reverse-CALLS-only impact, for comparison. The references list only the files that "
            "name the symbol, while `impact` follows dependents to depth 3, so a correct dependent two or three hops away "
            "counts against P@5: a graph that finds more true edges can lower P@5 while R@5 rises."),
            "",
            "| Subject | Symbols graded | Arm | Blind | Recall (all) | P@5 | R@5 | F1@5 |",
            "|---|---:|---|---:|---:|---:|---:|---:|",
        ]
        for r in results:
            for arm in ("calls_only", "dependents"):
                a = (r.get("impact") or {}).get(arm)
                if a:
                    out.append(f"| {r['subject']} | {a['graded']} | {arm} | {a['blind']} | {_fmt(a['recall_all'])} | {_fmt(a['p5'])} | {_fmt(a['r5'])} | {_fmt(a['f1_5'])} |")
        out += ["", f"Command: `{next(r for r in results if 'impact' in r)['commands']['impact']}`", ""]
    if any("labels" in r for r in results):
        out += [
            "## Dead code against hand labels",
            "",
            ("`eval/labels/` holds two-labeller sheets (Cohen's kappa 1.00) of symbols an older build called dead. Precision is "
            "the share of labelled rows the graph still calls dead that really are dead."),
            "",
            "| Subject | Sheet | Labelled rows | Precision at d5d1d2c | Still flagged dead | Precision now | True-dead rows lost | Dead symbols now |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for r in results:
            labels = r.get("labels") or {}
            for sheet, s in sorted(labels.items()):
                if sheet.startswith("dead") and isinstance(s, dict):
                    out.append(
                        f"| {r['subject']} | {sheet} | {s['labelled']} | {_fmt(s.get('baseline_precision'), 3)} | {s['still_dead']} | "
                        f"{_fmt(s.get('precision_on_still_dead'), 2)} | {len(s.get('lost_true_dead') or [])} | {labels.get('dead_symbols_now', '–')} |"
                    )
        out += ["", "Command: `python eval/score_labels.py --db <graph.db> --repo <click|rich|code-intel> --json`", ""]
    out += [
        "## Generated docs (`code-intel docs`)",
        "",
        ("Each page's facts (`docs.json`) graded against oracles outside the graph: cited `path:line` against the source, "
        "quoted docstrings via `ast`, file counts via `git ls-files`, call-map edges via Jedi."),
        "",
        "| Subject | Pages | Time | Symbols cited | Docstrings | File counts | Call-map edges (Jedi agree) | Pages with a purpose line |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        f = r.get("docs_facts", {})

        def cell(k: str, f: dict = f) -> str:
            v = f.get(k)
            return f"{v['verified']}/{v['checked']}" if v else "–"

        ej = f.get("edge_jedi") or {}
        edge = cell("edge") + (f" ({ej.get('AGREE', 0)} agree, {ej.get('DISAGREE', 0)} disagree)" if ej else "")
        out.append(f"| {r['subject']} | {r['docs_pages']} | {r['docs_s']} s | {cell('sym')} | {cell('doc')} | {cell('count')} | {edge} | {(f.get('coverage') or {}).get('pages_with_docstring_purpose', '–')} |")
    out += ["", f"Commands: `{results[0]['commands']['docs']}`, then `{results[0]['commands']['docs_facts']}`", ""]
    return "\n".join(out) + "\n"


def write_readme(readme: Path, table: str) -> None:
    text = readme.read_text(encoding="utf-8")
    if MARK_START not in text or MARK_END not in text:
        raise SystemExit(f"{readme} has no {MARK_START} ... {MARK_END} block")
    head, rest = text.split(MARK_START, 1)
    _, tail = rest.split(MARK_END, 1)
    new = f"{head}{MARK_START}\n{table}\n{MARK_END}{tail}"
    tmp = readme.with_suffix(".md.tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, readme)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--subject", action="append", default=[], metavar="NAME=PATH", help="click=<checkout>, rich=<checkout>")
    ap.add_argument("--self", dest="self_repo", help="measure this code-intel checkout too (label set code-intel)")
    ap.add_argument("--work", default=os.path.join(os.environ.get("TMPDIR", "/tmp"), "code-intel-numbers"), help="scratch folder")
    ap.add_argument("--no-jedi", action="store_true", help="skip the Jedi-graded CALLS and impact numbers")
    ap.add_argument("--write", action="store_true", help="write docs/benchmarks.md and the README numbers block")
    ap.add_argument("--json", action="store_true", help="print the results as JSON")
    ap.add_argument("--from-json", help="render from a saved --json result instead of measuring")
    args = ap.parse_args()

    if args.from_json:
        saved = json.loads(Path(args.from_json).read_text())
        results, meta = saved["results"], saved["meta"]
    else:
        work = Path(args.work).resolve()
        results = []
        for spec in args.subject:
            name, _, path = spec.partition("=")
            label = name if (EVAL / "labels" / f"{name}-dead.tsv").exists() else None
            results.append(measure(name, Path(path).resolve(), work, label, not args.no_jedi))
        if args.self_repo:
            # the label sheet for code-intel is pinned to its d5d1d2c tree, not the working tree: no label score here
            results.append(measure("code-intel", Path(args.self_repo).resolve(), work, None, not args.no_jedi))
        meta = {"code_intel": _git_sha(ROOT), "machine": _machine()}
    if args.json:
        print(json.dumps({"meta": meta, "results": results}, indent=2))
    if args.write:
        (ROOT / "docs").mkdir(exist_ok=True)
        (ROOT / "docs" / "benchmarks.md").write_text(render_benchmarks(results, meta), encoding="utf-8")
        write_readme(ROOT / "README.md", render_readme_table(results, meta))
        print("wrote docs/benchmarks.md and the README numbers block", file=sys.stderr)
    if not (args.json or args.write):
        print(render_readme_table(results, meta))


if __name__ == "__main__":
    main()
