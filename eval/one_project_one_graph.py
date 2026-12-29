"""Build a fixture in independent processes and compare its published graphs."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from code_intel.freshness.revisions import resolve_graph
from eval.perf.replay_delta import digest, graph_rows

BUILDS = 6
BUILD_TIMEOUT = 180
FIXTURE = Path(__file__).resolve().parents[1] / ".github/fixtures/one_project_one_graph"


def prepare_project(project: Path) -> None:
    for source in sorted(FIXTURE.rglob("*.fixture")):
        relative = source.relative_to(FIXTURE)
        target = project / relative.with_suffix("")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", "init", "-q", str(project)], env=env, check=True, timeout=5)
    subprocess.run(["git", "add", "--all"], cwd=project, env=env, check=True, timeout=5)
    subprocess.run(
        ["git", "-c", "user.name=Graph Test", "-c", "user.email=graph@example.invalid", "commit", "-qm", "Four-language fixture"],
        cwd=project,
        env=env,
        check=True,
        timeout=5,
    )


def build_graph(project: Path, state: Path, build: int) -> Path:
    db = state / "state/graph.db"
    env = dict(
        os.environ,
        XDG_CACHE_HOME=str(state / "cache"),
        XDG_CONFIG_HOME=str(state / "config"),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    # Shift parser allocations between processes as well as letting Python choose its hash seed.
    env["PAD"] = "x" * (700 * build)
    env.pop("PYTHONHASHSEED", None)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "code_intel.cli", "build", "--repo", str(project), "--db", str(db)],
            env=env,
            capture_output=True,
            text=True,
            timeout=BUILD_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Build {build} did not finish within {BUILD_TIMEOUT}s") from error
    if proc.returncode:
        raise ValueError(f"Build {build} exited {proc.returncode}:\n{proc.stdout}\n{proc.stderr}")
    return resolve_graph(db)


def row_differences(first, other, build: int) -> None:
    for kind, left, right in zip(("symbol", "relationship"), first, other, strict=True):
        base, new = (Counter(json.dumps(row) for row in rows) for rows in (left, right))
        for index, diff in ((1, base - new), (build, new - base)):
            if diff:
                print(f"{diff.total()} {kind} rows only in build {index} when comparing builds 1 and {build}:", flush=True)
                for row in sorted(diff.elements())[:5]:
                    print(f"  {row}", flush=True)


def main() -> None:
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="code-intel-one-graph-") as folder:
        scratch = Path(folder)
        project = scratch / "project"
        prepare_project(project)
        with ThreadPoolExecutor(max_workers=BUILDS) as pool:
            runs = [pool.submit(build_graph, project, scratch / str(index), index) for index in range(1, BUILDS + 1)]
        digests: dict[str, int] = {}
        graphs = []
        for index, run in enumerate(runs, 1):
            nodes, links = graph_rows(run.result())
            if not nodes or not links:
                raise ValueError(f"Build {index} published an empty graph")
            graphs.append((nodes, links))
            fingerprint = hashlib.sha256(json.dumps((digest(nodes), digest(links))).encode()).hexdigest()
            print(f"Build {index}: {fingerprint}", flush=True)
            digests.setdefault(fingerprint, index)
        duration = time.monotonic() - start
        print(f"{BUILDS} builds, {len(digests)} distinct graphs in {duration:.2f}s", flush=True)
        for index in list(digests.values())[1:]:
            row_differences(graphs[0], graphs[index - 1], index)
        if len(digests) != 1:
            raise ValueError("The same project produced different graphs")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from error
