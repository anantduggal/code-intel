"""Issue localization: rank a repo's code for each issue with code-intel search and score it like LocAgent.

Usage (from the code-intel checkout)::

    uv run --python 3.12 python eval/localization/run.py --tasks lite.parquet --repos clones/ --work /tmp/loc \\
        [--ids split.txt] [--set long_query_words=20 ...] [--mode bm25|hybrid] [--out result.json] \\
        [--baseline before.json]

Tasks: a ``.parquet`` or ``.jsonl`` file with ``instance_id``, ``repo`` (``owner/name``), ``base_commit``,
``problem_statement`` and either ``edit_functions`` (LocAgent's filtered SWE-bench sets, e.g. ``czlll/SWE-bench_Lite``;
with ``gold_files`` for the files gold at file level only) or ``patch`` (SWE-bench Verified and others; gold from ``metrics.gold_from_patch``). Download it yourself: this
script never touches the network.

Code: ``--repos DIR`` holds one clone per repo, named ``owner__name``. Each base commit is checked out as a detached
worktree under ``--work`` and built with ``code-intel build``. Builds are kept, so a rerun only searches.
``--graphs DIR --sources DIR`` instead reuses graphs built elsewhere (``DIR/<sha>/graph.pickle`` and the source tree
``DIR/<sha>/``) and rebuilds only the search indexes, with the code under test.

Scoring: ``metrics.py`` (LocAgent's Acc@k with deduplicated, ``__init__``-folded predictions; MRR; all-gold recall).
``--baseline`` adds the paired bootstrap (5000 resamples, seed 7) of this run minus that one, per metric, over the
tasks both scored. The query is the issue text, the top 100 results are kept, and the search runs with its defaults
unless ``--set`` changes an engine field.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, NotRequired, TypedDict

sys.path.insert(0, str(Path(__file__).resolve().parent))

import metrics

TOP_K = 100
#: The metrics of a task whose code could not be checked out or built: a miss everywhere, never left out
BUILD_FAILED: dict[str, float | None] = dict.fromkeys(metrics.task_metrics({level: [None] for level in metrics.LEVELS}), 0.0)
_REPORT = ("file@1", "file@5", "module@10", "func@1", "func@5", "func@10", "func_all@10", "func_mrr")
#: The metrics a claim rests on, judged together (Holm) at two-sided alpha 0.05: the functions to change in the
#: first five, and their files in the first five.
PRIMARY = ("func@5", "file@5")
ALPHA = 0.05


class Task(TypedDict):
    """One task: a row of the set, in LocAgent's columns. The multi-language sets add ``language`` and
    ``gold_files``; ``patch`` is the fallback gold of a set with neither."""

    instance_id: str
    repo: str
    base_commit: str
    problem_statement: str
    edit_functions: NotRequired[list[str] | None]
    gold_files: NotRequired[list[str] | None]
    patch: NotRequired[str | None]
    language: NotRequired[str]


def load_tasks(path: Path, ids: set[str] | None = None) -> list[Task]:
    """The tasks of a parquet or JSONL set, those in ``ids`` when given, in instance-id order."""
    if path.suffix == ".parquet":
        import pyarrow.parquet as pq

        rows = pq.read_table(path).to_pylist()
    else:
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    rows = [r for r in rows if ids is None or r["instance_id"] in ids]
    return sorted(rows, key=lambda r: r["instance_id"])


def _git(*args: str | Path) -> None:
    subprocess.run(["git", *map(str, args)], check=True, capture_output=True)


#: Languages ``code-intel build --repo`` does not parse in the repository itself yet: only in a ``--frontend``
#: repository, mounted at MOUNT. Until the build parses every language it finds, such a task builds an empty stub
#: as the repository and its checkout as the frontend, and its result paths drop MOUNT again.
FRONTEND_LANGUAGES = frozenset({"tsjs", "typescript", "javascript"})
MOUNT = "frontend/"


def unmounted(node_id: str, root: Path) -> str:
    """``node_id`` without the frontend MOUNT when that is the build's prefix, not a real directory: its path exists
    in ``root`` only without it (a repository's own ``frontend/x.ts`` stays; mounted, it is ``frontend/frontend/x.ts``)."""
    path = node_id.partition(":")[0]
    if path.startswith(MOUNT) and not (root / path).exists() and (root / path[len(MOUNT) :]).exists():
        return node_id[len(MOUNT) :]
    return node_id


def _build_command(src: Path, db: Path, frontend: bool) -> list[str]:
    build = [sys.executable, "-m", "code_intel.cli", "build", "--db", str(db)]
    if not frontend:
        return [*build, "--repo", str(src)]
    stub = src.parent / "stub"
    if not (stub / ".git").exists():
        stub.mkdir(parents=True, exist_ok=True)
        _git("-C", stub, "init", "-q")
        _git("-C", stub, "-c", "user.name=eval", "-c", "user.email=eval@localhost", "commit", "-q", "--allow-empty", "-m", "stub")
    return [*build, "--repo", str(stub), "--frontend", str(src)]


def checkout_and_build(
    repos: Path, work: Path, repo: str, sha: str, timeout: float | None = None, frontend: bool = False
) -> tuple[Path, Path]:
    """(index dir, source root) of ``repo`` at ``sha``: a detached worktree built once with ``code-intel build``
    (``frontend``: as the frontend of an empty stub, see FRONTEND_LANGUAGES).

    The graph database is deleted after the build. Scoring reads only the search indexes (and graph.pickle for a
    rebuild), and the database is the largest artifact: 47 of 128 MB on a Django build, which adds up over hundreds of
    base commits. A build slower than ``timeout`` seconds raises ``subprocess.TimeoutExpired``, a counted miss.
    The build publishes its files as a revision (``graphs/<rev>/``, named by ``CURRENT``); ``graph_dir`` finds it."""
    from code_intel.freshness.revisions import graph_dir

    src = work / sha / "src"
    db = src / ".code-intel" / "graph.db"
    if not (graph_dir(db) / "symbols.json").exists():
        if not src.exists():
            _git("-C", repos / repo.replace("/", "__"), "worktree", "add", "--detach", src, sha)
        cmd = _build_command(src, db, frontend)
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        # search_manifest.json is the build's last search artifact. A crash after it, at interpreter exit (seen as
        # SIGSEGV with tqdm installed beside bm25s), leaves a complete index: say so and use it.
        if done.returncode and not (graph_dir(db) / "search_manifest.json").exists():
            raise subprocess.CalledProcessError(done.returncode, cmd, done.stdout, done.stderr)
        if done.returncode:
            print(f"{sha}: build exited {done.returncode} after writing its indexes; using them", file=sys.stderr)
        for leftover in graph_dir(db).glob("graph.db*"):
            shutil.rmtree(leftover) if leftover.is_dir() else leftover.unlink()
    return graph_dir(db), src


def repo_pipeline() -> None:
    """Import the repo's ``pipeline`` package, which a graph.pickle's symbol table names (pipeline.symbol_table). Run as
    a script, this folder is first on sys.path and its pipeline.py (the A/B harness's retrieval agent) would stand for
    the package, so the package is imported with this folder off the path; once imported, it stays the one used."""
    if getattr(sys.modules.get("pipeline"), "__path__", None) is not None:
        return
    here, saved = Path(__file__).resolve().parent, list(sys.path)
    sys.modules.pop("pipeline", None)
    sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != here]
    try:
        importlib.import_module("pipeline.symbol_table")
    finally:
        sys.path[:] = saved


def index_from_graph(graphs: Path, sources: Path, work: Path, sha: str, rebuild: bool) -> tuple[Path, Path]:
    """(index dir, source root) from a graph built elsewhere: only the search indexes are written, with this code."""
    from code_intel.graph_diff import load_graph
    from search.build import write_search_indexes
    from search.text_repr import generate_text_representations

    out = work / sha / "index"
    if rebuild or not (out / "symbols.json").exists():
        out.mkdir(parents=True, exist_ok=True)
        graph = load_graph(graphs / sha / "graph.pickle")
        write_search_indexes(graph, out, generate_text_representations(graph), source_roots={"": sources / sha})
    return out, sources / sha


def definitions_from(index_dir: Path) -> metrics.Definitions:
    """(qualified name, first line, last line) of the definitions in one file, from the built symbol index."""
    from search.symbols import SymbolIndex

    by_file: dict[str, list[tuple[str, int, int]]] = {}
    for e in SymbolIndex.load(index_dir / "symbols.json").entries.values():
        if e.kind in ("Function", "Method", "Class") and e.start_line and e.end_line:
            by_file.setdefault(e.file_path, []).append((e.key, e.start_line, e.end_line))
    return lambda path: by_file.get(path, [])


def parse_sets(pairs: list[str]) -> dict[str, object]:
    """``FIELD=VALUE`` pairs -> {field: value}, the value read as JSON when it parses (``20``, ``true``) else a string."""
    out: dict[str, object] = {}
    for pair in pairs:
        name, _, value = pair.partition("=")
        try:
            out[name] = json.loads(value)
        except ValueError:
            out[name] = value
    return out


@dataclass
class TaskResult:
    """One task's outcome: where its gold came from, the gold, each gold item's rank per level (None: not in the
    first ``TOP_K``), the task's metrics, its top 20 ids and the search's seconds."""

    gold_source: str
    gold: metrics.Gold
    ranks: dict[str, list[int | None]]
    metrics: dict[str, float | None]
    top: list[str]
    seconds: float


def constructors_as_class(task: Task) -> bool:
    """LocAgent's sets write a constructor's gold as its class (``Form``). The multi-language sets, whose rows carry a
    ``language``, write it as the method it is (``Form.__init__``, their rule A11R-2), so a class is not its constructor."""
    return "language" not in task


def task_gold(task: Task, index_dir: Path) -> tuple[metrics.Gold, str]:
    """The set's own gold when it has one, else the gold derived from the task's patch.

    The set's gold is ``edit_functions`` (LocAgent's sets, the multi-language ones) plus, at file level, the files of
    ``gold_files``: a file the fix edits outside every function (a Java ``package-info.java``) is gold there only."""
    edit_functions, gold_files = list(task.get("edit_functions") or []), list(task.get("gold_files") or [])
    if not (edit_functions or gold_files):
        return metrics.gold_from_patch(task.get("patch") or "", definitions_from(index_dir)), "patch"
    gold = metrics.gold_from_edit_functions(edit_functions, constructors_as_class(task))
    gold.files = list(dict.fromkeys([*gold.files, *gold_files]))
    return gold, "edit_functions"


def rank(engine: Any, text: str, mode: str) -> tuple[list[str], float]:
    """The engine's top ``TOP_K`` node ids for ``text`` and the seconds it took. A failed search ranks nothing, which
    scores as a miss (as in LocAgent's scorer), and is reported on stderr."""
    start = time.perf_counter()
    try:
        ids = [r.node_id for r in engine.search(text, top_k=TOP_K, mode=mode)]
    except Exception as exc:  # noqa: BLE001 -- any failure is one task's miss, never the end of the run
        print(f"search failed: {exc!r}", file=sys.stderr)
        ids = []
    return ids, time.perf_counter() - start


def run_tasks(args: argparse.Namespace, tasks: list[Task], sets: dict[str, object]) -> dict[str, TaskResult]:
    """Check out and build each task's base commit (or read its prebuilt graph), set ``sets`` on its engine, rank the
    issue and score it. A checkout or build that fails is a miss at every level, never left out."""
    from search.engine import load_search_engine

    results: dict[str, TaskResult] = {}
    for task in tasks:
        sha = task["base_commit"]
        try:
            if args.graphs is not None:
                index_dir, src = index_from_graph(args.graphs, args.sources, args.work, sha, args.rebuild)
            else:
                frontend = task.get("language") in FRONTEND_LANGUAGES
                index_dir, src = checkout_and_build(args.repos, args.work, task["repo"], sha, args.build_timeout, frontend)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:  # no checkout or build: a counted miss
            print(f"{task['instance_id']}: {exc.cmd[:3]} failed: {exc.stderr!r:.300}", file=sys.stderr)
            results[task["instance_id"]] = TaskResult("build failed", metrics.Gold(), {}, BUILD_FAILED, [], 0.0)
            continue
        gold, source = task_gold(task, index_dir)
        engine = load_search_engine(index_dir, src)
        for name, value in sets.items():
            setattr(engine, name, value)
        ids, seconds = rank(engine, task["problem_statement"], args.mode)
        ids = [unmounted(i, src) for i in ids]
        ranks = metrics.gold_ranks(gold, metrics.fold(ids, constructors_as_class(task)))
        results[task["instance_id"]] = TaskResult(source, gold, ranks, metrics.task_metrics(ranks), ids[:20], seconds)
    return results


def summarize(results: dict[str, dict[str, Any]]) -> dict[str, dict[str, float | int]]:
    """Per metric: the mean over the tasks it applies to, as hits / n."""
    out: dict[str, dict[str, float | int]] = {}
    for name in _REPORT:
        value, hits, n = metrics.mean(t["metrics"][name] for t in results.values())
        out[name] = {"mean": value, "hits": hits, "n": n}
    return out


def paired(results: dict[str, dict[str, Any]], baseline: dict[str, dict[str, Any]]) -> dict[str, tuple[metrics.Paired, int]]:
    """Per metric: this run against ``baseline`` over the tasks both scored, and how many those are."""
    out = {}
    for name in _REPORT:
        both = [
            t
            for t in sorted(results)
            if t in baseline and results[t]["metrics"][name] is not None and baseline[t]["metrics"][name] is not None
        ]
        if both:
            a = [results[t]["metrics"][name] for t in both]
            b = [baseline[t]["metrics"][name] for t in both]
            out[name] = (metrics.paired_test(a, b), len(both))
    return out


def compare(results: dict[str, dict[str, Any]], baseline: dict[str, dict[str, Any]]) -> list[str]:
    """One line per metric: this run minus ``baseline`` with its 95% interval, the tasks won / lost, and the p-value;
    the primary metrics also get the Holm-adjusted p-value and a verdict."""
    tests = paired(results, baseline)
    adjusted = metrics.holm({name: tests[name][0].p for name in PRIMARY if name in tests})
    lines = []
    for name, (t, n) in tests.items():
        line = f"  {name:12s} {t.diff:+.3f} [{t.lo:+.3f}, {t.hi:+.3f}]  won {t.won} / lost {t.lost}  p={t.p:.4f} ({t.method})  n={n}"
        if name in adjusted:
            verdict = "significant" if adjusted[name] < ALPHA else "not significant"
            line += f"  Holm p={adjusted[name]:.4f}: {verdict}"
        lines.append(line)
    return lines


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """The command line, checked: one source of code (``--repos``, or ``--graphs`` with ``--sources``), and every
    ``--set`` names a field of the search engine."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasks", type=Path, required=True)
    ap.add_argument("--ids", type=Path, help="file of instance ids to keep, one per line")
    ap.add_argument("--repos", type=Path, help="one clone per repo, named owner__name")
    ap.add_argument("--graphs", type=Path, help="prebuilt graphs: <dir>/<sha>/graph.pickle")
    ap.add_argument("--sources", type=Path, help="with --graphs: source trees, <dir>/<sha>/")
    ap.add_argument("--work", type=Path, required=True, help="worktrees, builds and indexes (kept between runs)")
    ap.add_argument("--rebuild", action="store_true", help="with --graphs: write the search indexes again")
    ap.add_argument("--build-timeout", type=float, help="seconds a build may take; a slower one is a counted miss")
    ap.add_argument("--set", dest="sets", action="append", default=[], metavar="FIELD=JSON", help="engine field")
    ap.add_argument("--mode", default="bm25", choices=("bm25", "hybrid"))
    ap.add_argument("--out", type=Path)
    ap.add_argument("--baseline", type=Path, help="an earlier --out to compare with (paired bootstrap)")
    args = ap.parse_args(argv)
    if (args.repos is None) == (args.graphs is None) or (args.graphs is not None and args.sources is None):
        ap.error("give either --repos, or --graphs with --sources")
    from search.engine import SearchEngine

    unknown = [name for name in parse_sets(args.sets) if name not in SearchEngine.__dataclass_fields__]
    if unknown:
        ap.error(f"the search engine has no field {unknown[0]!r}")
    return args


def code_commit() -> str | None:
    """The checkout's HEAD, with ``+dirty`` when tracked files differ from it: the numbers belong to the code that ran."""
    git = ["git", "-C", str(Path(__file__).parent)]
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run([*git, "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True).stdout
    return f"{head}+dirty" if head and dirty.strip() else head or None


def main(argv: list[str] | None = None) -> int:
    """Score the set, print the summary (and the comparison with ``--baseline``), write ``--out``; exit status 0."""
    repo_pipeline()  # first: ``search`` imports it, and so does a graph.pickle
    args = parse_args(argv)
    ids = set(args.ids.read_text().split()) if args.ids else None
    sets = parse_sets(args.sets)
    results = {k: asdict(v) for k, v in run_tasks(args, load_tasks(args.tasks, ids), sets).items()}
    summary = summarize(results)
    print(f"n={len(results)} tasks ({args.tasks.name}{', ' + args.ids.name if args.ids else ''})")
    for name, row in summary.items():
        print(f"  {name:12s} {row['hits']:>4}/{row['n']:<4} = {row['mean']:.3f}")
    if args.baseline:
        print(
            f"this run minus {args.baseline.name}: bootstrap 95% interval (5000 resamples, seed 7); p from the bootstrap "
            f"with >= {metrics.MIN_DISCORDANT_FOR_BOOTSTRAP} discordant tasks, else the exact sign test; "
            f"Holm across {', '.join(PRIMARY)} at two-sided alpha {ALPHA}:"
        )
        print("\n".join(compare(results, json.loads(args.baseline.read_text())["tasks"])))
    if args.out:
        meta = {
            "code_commit": code_commit(),
            "tasks_file": args.tasks.name,
            "tasks_sha256": hashlib.sha256(args.tasks.read_bytes()).hexdigest(),
            "ids": sorted(ids) if ids else None,
            "mode": args.mode,
            "sets": sets,
            "top_k": TOP_K,
        }
        args.out.write_text(json.dumps({"meta": meta, "summary": summary, "tasks": results}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
