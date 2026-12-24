"""Run every eval scorer on the pinned public subjects and write the numbers the docs quote.

The docs never carry a hand-typed number: ``docs/benchmarks.md`` and the numbers table in ``README.md`` (between
``<!-- numbers:start -->`` and ``<!-- numbers:end -->``) are written by this script, with the command beside each
number and the commits it measured.

Subjects (shallow clones at the tags the label sheets in eval/labels/ are pinned to):
    git clone --depth 1 --branch 8.1.8   https://github.com/pallets/click   <cache>/click
    git clone --depth 1 --branch v13.9.4 https://github.com/Textualize/rich <cache>/rich
code-intel itself is measured from the working tree (``--self .``).

Projects in other languages (``--calls NAME=CHECKOUT=ANSWERS``) are judged by what their own compiler says of every call. ANSWERS is
the file that the language's writer in eval/oracle/ makes from the same checkout; the page names the command.

Usage (from the repo root, with the dev extra for Jedi):
    uv run --extra dev python eval/doc_numbers.py --subject click=<cache>/click --subject rich=<cache>/rich \\
        --self . --calls viper=<cache>/viper=<cache>/viper.jsonl --work <scratch dir> --write
Without ``--write`` it prints the results and changes nothing. ``--json`` prints them as JSON. ``--from-json`` re-renders the
pages from a saved result without rerunning anything.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import statistics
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


def measured_commit(checkout: Path) -> dict[str, str]:
    """The commit of code-intel that a reader of the page can check out, and what the measured checkout had beside it: a change is
    measured before it is public, under a commit that nobody else has."""

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=checkout, capture_output=True, text=True, check=False).stdout.strip()

    if not (public := git("merge-base", "HEAD", "origin/main")):
        return {"sha": _git_sha(checkout), "beside": "a commit of this checkout alone, as far as git knows here"}
    own = git("diff", "--name-only", public, "HEAD").splitlines()
    product = [f for f in own if f.startswith(("code_intel/", "pipeline/")) and not f.startswith("code_intel/tests/")]
    beside = "with changes that are not public yet" if product else "with the measuring scripts that came with this page" if own else ""
    return {"sha": git("rev-parse", "--short=9", public), "beside": beside}


def _at(sha: str, of: dict) -> str:
    return f"`{sha}`" + (f" ({of['beside']})" if of.get("beside") else "")


def _code_intel() -> list[str]:
    return [PY, "-m", "code_intel.cli"]


def _machine() -> str:
    """Where the wall times come from: the OS, the architecture and the cores this process may use (a job's slot can
    have fewer than its host)."""
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    return f"{platform.system()} {platform.machine()}, {cores} cores"


def _on(meta: dict) -> str:
    """ " on <machine>" for a result that names its machine; results saved before they did name none."""
    return f" on {meta['machine']}" if meta.get("machine") else ""


BUILDS = 3  # the first one of all also waits for Python to compile code-intel itself, so no single run stands for the time


def _build(name: str, src: Path, work: Path) -> tuple[dict, Path]:
    """The project's graph, with what every subject's row says of its build."""
    db = work / name / "graph.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    r: dict = {"subject": name, "sha": _git_sha(src), "commands": {}}

    cmd = [*_code_intel(), "build", "--repo", str(src), "--db", str(db)]
    runs = [_run(cmd) for _ in range(BUILDS)]
    out, took = runs[-1][0], statistics.median(seconds for _, seconds in runs)
    m_nodes = re.search(r"Nodes: (\d+)", out)
    m_edges = re.search(r"Edges: (\d+)", out)
    r["build_s"] = round(took, 1)
    r["nodes"] = int(m_nodes.group(1)) if m_nodes else None
    r["edges"] = int(m_edges.group(1)) if m_edges else None
    r["commands"]["build"] = f"code-intel build --repo {name} --db {name}.db   (wall time)"
    return r, db


# File ending -> the language, and what writes a compiler's answer for every call of a checkout
_WRITERS = {
    ".go": ("Go", "(cd eval/oracle/go_sites && go run . <{name}>) > {name}.jsonl"),
    ".rs": (
        "Rust",
        "rust-analyzer scip <{name}> && python -m eval.oracle.rust_sites --index index.scip --repo <{name}> --out {name}.jsonl",
    ),
    ".ts": (
        "TypeScript",
        "node eval/oracle/ts_calls_oracle.mjs <{name}> --typescript <typescript 6.0.3> --tsconfig <each that git lists> --no-workspace "
        "--out {name}.tsv --sites {name}.jsonl",
    ),
}


def measure_calls(name: str, src: Path, answers: Path, work: Path) -> dict:
    """A project of any language in ``_WRITERS``: its build, and its call links against what its compiler says of every call."""
    r, db = _build(name, src, work)
    with answers.open(encoding="utf-8") as lines:
        first = json.loads(next(lines))
    r["language"], writer = _WRITERS[{".tsx": ".ts"}.get(ending := Path(first["file"]).suffix, ending)]
    out, _ = _run([PY, "-m", "eval.oracle.call_places", "--sites", str(answers), "--graph", str(db.parent)])
    judged = json.loads(out)
    r["judged"] = {part: {label: judged[part].get(label, 0) for label in ("linked", "possible", "MISSING")} for part in ("code", "tests")}
    certain = {verdict: n for verdict, n in judged["links"].items() if verdict.startswith("certain: ")}
    r["certain_links"] = {
        "all": sum(certain.values()),
        "contradicted": sum(n for verdict, n in certain.items() if verdict.startswith("certain: wrong")),
        "not judged": certain.get("certain: not judged", 0),
    }
    r["commands"]["answers"] = writer.format(name=name)
    r["commands"]["judged"] = f"python -m eval.oracle.call_places --sites {name}.jsonl --graph <folder of {name}.db>"
    return r


def measure(name: str, src: Path, work: Path, label_set: str | None, jedi: bool) -> dict:
    r, db = _build(name, src, work)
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
            "override": verdicts.count("DISPATCH"),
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
                arms[m.group(1)] = {
                    "blind": int(m.group(2)),
                    "graded": int(m.group(3)),
                    "recall_all": float(m.group(4)),
                    "p5": float(m.group(5)),
                    "r5": float(m.group(6)),
                    "f1_5": float(m.group(7)),
                }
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
    """A share as the page shows it; 1.000 is said of all only, so 0.9999 is 0.999."""
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{min(v, 1 - 10**-digits) if v < 1 else v:.{digits}f}"
    return str(v)


def _dead_precision(r: dict) -> str:
    """Of the labelled sample, how many the graph still calls dead (the `dead` sheet), and how many of those are."""
    s = (r.get("labels") or {}).get("dead")
    if not s:
        return "–"
    still, of = s["still_dead"], s["labelled"]
    if not still:
        return f"none of {of}"
    dead = round(s["precision_on_still_dead"] * still)
    return f"{still} of {of}, " + ("and it is dead" if still == dead == 1 else f"{dead} of them dead")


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
        "| CALLS precision, of the links that Jedi could judge | "
        + " | ".join(_fmt((r.get("calls") or {}).get("precision")) for r in results)
        + " |",
        "| impact F1@5 vs Jedi references | "
        + " | ".join(_fmt(((r.get("impact") or {}).get("dependents") or {}).get("f1_5")) for r in results)
        + " |",
        "| Symbols that an older build called dead: how many this one does | " + " | ".join(_dead_precision(r) for r in results) + " |",
        "| Generated-docs facts verified | " + " | ".join(_fact_acc(r) for r in results) + " |",
    ]
    # The table sits in a snippet section that the docs site's home page includes; the README-only line with its
    # README-relative link stays outside it.
    return (
        "<!-- --8<-- [start:numbers] -->\n" + "\n".join(rows) + "\n<!-- --8<-- [end:numbers] -->\n\n"
        f"Measured by `python eval/doc_numbers.py` at code-intel {_at(meta['code_intel'], meta)}{_on(meta)}; commands and details in "
        "[docs/benchmarks.md](docs/benchmarks.md)."
    )


def _right(part: dict) -> str:
    """ "297 of 297 (100.0%)": the calls with a certain link to the definition that the compiler names, of all that have one in the project.
    100.0% is said of all only."""
    of = sum(part.values())
    if not of:
        return "–"
    share = part["linked"] / of
    return f"{part['linked']:,} of {of:,} ({share if share == 1 else min(share, 0.999):.1%})"


def _render_calls(calls: list[dict]) -> list[str]:
    rows = []
    for r in calls:
        code, tests = r["judged"]["code"], r["judged"]["tests"]
        possible, missing = (code[label] + tests[label] for label in ("possible", "MISSING"))
        links = " | ".join(f"{r['certain_links'][label]:,}" for label in ("all", "contradicted", "not judged"))
        rows.append(f"| {r['subject']} | {r['language']} | {_right(code)} | {_right(tests)} | {possible:,} | {missing:,} | {links} |")
    writers = {r["language"]: r["commands"]["answers"] for r in reversed(calls)}
    return [
        "## Calls against the language's own compiler",
        "",
        (
            "What each call in a project calls, by the type checker of its language (`go/types`, rust-analyzer, the TypeScript compiler), "
            "which never sees the graph. Counted are the calls for which it names a definition in the project; a call through a function "
            "held in a variable or a parameter has none. Right: a certain link leads from the code around the call to that definition "
            "(a function that calls itself needs none). Only possible: the one link there is says `possible`. No link: the graph misses "
            "the call."
        ),
        "",
        (
            "The last three columns turn the question round, from the graph's certain links to the compiler. Contradicted: the compiler sees no "
            "such call between the two symbols. Not each of them is wrong: a Rust function that is written once for each system or build "
            "option is contradicted in every copy that this build leaves out, though the graph links them all on purpose. Not judged: the "
            "compiler gave no answer for the code the link comes from, as in files for another system, behind a build tag or an optional "
            "feature that is off, in examples that are projects of their own, in test inputs that the project does not build, in a script in another "
            "language, or for a name it could not resolve."
        ),
        "",
        ("The TypeScript projects had their packages installed. Python's calls stand below, against Jedi."),
        "",
        "| Subject | Language | Right, outside tests | Right, in tests | Only possible | No link | Certain links | Contradicted | Not judged |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        *rows,
        "",
        f"Command: `{calls[0]['commands']['judged']}`. What writes the compiler's answers:",
        "",
        *[f"- {language}: `{writer}`" for language, writer in sorted(writers.items())],
        "",
    ]


def render_benchmarks(results: list[dict], meta: dict, calls: list[dict] | None = None) -> str:
    built = [*results, *(calls or [])]
    out = [
        "# Benchmarks",
        "",
        "<!-- Generated by eval/doc_numbers.py; do not edit by hand. Rerun it to refresh every number on this page. -->",
        "",
        (
            f"Measured at code-intel {_at(meta['code_intel'], meta)} on public repos at the commits below, "
            "click and rich at those of the label sheets. "
            "Every number below comes from a script in `eval/`, run by `eval/doc_numbers.py`; the command is beside it."
        ),
        "",
        "```bash",
        "uv run --extra dev python eval/doc_numbers.py --subject click=<click@8.1.8> --subject rich=<rich@v13.9.4> --self . \\",
        *[f"  --calls {c['subject']}=<checkout>=<{c['subject']}.jsonl> \\" for c in calls or []],
        "  --work <scratch dir> --write",
        "```",
        "",
        (
            "Indexing speed on larger repositories (Django, CPython, VS Code and more), base against a change, is measured by a "
            "separate driver: [Indexing speed](perf.md)."
        ),
        "",
        "| Subject | Commit |",
        "|---|---|",
        *[f"| {r['subject']} | {_at(r['sha'], r)} |" for r in built],
        "",
        "## Build",
        "",
        "| Subject | Wall time | Nodes | Edges |",
        "|---|---:|---:|---:|",
        *[f"| {r['subject']} | {r['build_s']} s | {r['nodes']:,} | {r['edges']:,} |" for r in built],
        "",
        f"Command: `{built[0]['commands']['build']}`. The middle of {BUILDS} builds{_on(meta) or ' on a shared machine'}, "
        "shared with other jobs; treat it as a rough size, not a benchmark.",
        "",
    ]
    if calls:
        out += _render_calls(calls)
    if any("calls" in r for r in results):
        out += [
            "## Call edges against Jedi",
            "",
            (
                "Every CALLS edge in the graph that stands for a call or a property written in the code, graded by Jedi (a static "
                "Python resolver that never runs the code): agree when Jedi resolves the call to the same definition, override when "
                "it names a method of a base class and the edge leads to one that overrides it, disagree when it resolves "
                "elsewhere, unknown when it resolves nothing. Precision = agree / (agree + disagree), 1.000 only where none disagrees."
            ),
            "",
            "| Subject | Edges | Agree | Override | Disagree | Unknown | Precision |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for r in results:
            c = r.get("calls")
            if c:
                counts = " | ".join(f"{c[label]:,}" for label in ("edges", "agree", "override", "disagree", "unknown"))
                out.append(f"| {r['subject']} | {counts} | {_fmt(c['precision'])} |")
        out += ["", f"Command: `{next(r for r in results if 'calls' in r)['commands']['calls']}`", ""]
    if any("impact" in r for r in results):
        out += [
            "## Impact against Jedi references",
            "",
            (
                "For every non-test class and function, Jedi's project-wide references give the files that use it. `impact` "
                "is graded on its first 5 files (F1@5). `dependents` is the shipped impact (every dependent edge); "
                "`calls_only` is the old reverse-CALLS-only impact, for comparison. The references list only the files that "
                "name the symbol, while `impact` follows dependents to depth 3, so a correct dependent two or three hops away "
                "counts against P@5: a graph that finds more true edges can lower P@5 while R@5 rises."
            ),
            "",
            "| Subject | Symbols graded | Arm | Blind | Recall (all) | P@5 | R@5 | F1@5 |",
            "|---|---:|---|---:|---:|---:|---:|---:|",
        ]
        for r in results:
            for arm in ("calls_only", "dependents"):
                a = (r.get("impact") or {}).get(arm)
                if a:
                    out.append(
                        f"| {r['subject']} | {a['graded']} | {arm} | {a['blind']} | {_fmt(a['recall_all'])} | {_fmt(a['p5'])} | {_fmt(a['r5'])} | {_fmt(a['f1_5'])} |"
                    )
        out += ["", f"Command: `{next(r for r in results if 'impact' in r)['commands']['impact']}`", ""]
    if any("labels" in r for r in results):
        out += [
            "## Dead code against hand labels",
            "",
            (
                "`eval/labels/` holds two-labeller sheets (Cohen's kappa 1.00) of symbols an older build called dead. Precision is "
                "the share of labelled rows the graph still calls dead that really are dead."
            ),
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
    if results:
        out += [
            "## Generated docs (`code-intel docs`)",
            "",
            (
                "Each page's facts (`docs.json`) graded against oracles outside the graph: cited `path:line` against the source, "
                "quoted docstrings via `ast`, file counts via `git ls-files`, call-map edges via Jedi."
            ),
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
            out.append(
                f"| {r['subject']} | {r['docs_pages']} | {r['docs_s']} s | {cell('sym')} | {cell('doc')} | {cell('count')} | {edge} | {(f.get('coverage') or {}).get('pages_with_docstring_purpose', '–')} |"
            )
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
    ap.add_argument(
        "--calls",
        action="append",
        default=[],
        metavar="NAME=CHECKOUT=ANSWERS",
        help="judge this project's calls by its compiler's answers, a file that eval/oracle/ writes",
    )
    ap.add_argument("--work", default=os.path.join(os.environ.get("TMPDIR", "/tmp"), "code-intel-numbers"), help="scratch folder")
    ap.add_argument("--no-jedi", action="store_true", help="skip the Jedi-graded CALLS and impact numbers")
    ap.add_argument("--write", action="store_true", help="write docs/benchmarks.md and the README numbers block")
    ap.add_argument("--json", action="store_true", help="print the results as JSON")
    ap.add_argument("--from-json", help="render from a saved --json result instead of measuring")
    args = ap.parse_args()

    if args.from_json:
        saved = json.loads(Path(args.from_json).read_text())
        results, meta, calls = saved["results"], saved["meta"], saved.get("calls", [])
    else:
        work = Path(args.work).resolve()
        results = []
        for spec in args.subject:
            name, _, path = spec.partition("=")
            label = name if (EVAL / "labels" / f"{name}-dead.tsv").exists() else None
            results.append(measure(name, Path(path).resolve(), work, label, not args.no_jedi))
        if args.self_repo:
            # the label sheet for code-intel is pinned to its d5d1d2c tree, not the working tree: no label score here
            checkout = Path(args.self_repo).resolve()
            results.append({**measure("code-intel", checkout, work, None, not args.no_jedi), **measured_commit(checkout)})
        projects = [spec.split("=", 2) for spec in args.calls]
        calls = [measure_calls(name, Path(checkout).resolve(), Path(answers).resolve(), work) for name, checkout, answers in projects]
        ours = measured_commit(ROOT)
        meta = {"code_intel": ours["sha"], "beside": ours["beside"], "machine": _machine()}
    if args.json:
        print(json.dumps({"meta": meta, "results": results, "calls": calls}, indent=2))
    if args.write:
        (ROOT / "docs").mkdir(exist_ok=True)
        (ROOT / "docs" / "benchmarks.md").write_text(render_benchmarks(results, meta, calls), encoding="utf-8")
        write_readme(ROOT / "README.md", render_readme_table(results, meta))
        print("wrote docs/benchmarks.md and the README numbers block", file=sys.stderr)
    if not (args.json or args.write):
        print(render_readme_table(results, meta))


if __name__ == "__main__":
    main()
