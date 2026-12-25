"""Run cold and PR builds against disposable copies of pinned public repositories."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# checkout name -> (tag, commit, extension, query, source prefix)
FIXTURES = {
    "click": ("8.1.8", "934813e4d421071a1b3db3973c02fe2721359a6e", ".py", "Context", ""),
    "rich": ("v13.9.4", "43d3b04725ab9731727fb1126e35980c62f32377", ".py", "Console", "rich/"),
    "django": ("5.1.4", "2d4add11fd57b05f7ea48e8b3e89e743c9871aa3", ".py", "QuerySet", "django/"),
    "cpython": ("v3.13.1", "067145177975eadd61a0c907d0d177f7b6a5a3de", ".py", "ArgumentParser", "Lib/"),
    "vscode": ("1.96.0", "138f619c86f1199955d53b4166bef66ef252935c", ".ts", "DisposableStore", "src/"),
    "terraform": ("v1.10.3", "7f205bcb3170da14ebb90d27cc170ddfe168e912", ".go", "Context", "internal/"),
}
SEED = ("graph.db", "manifest.json", "text_representations.json")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", repo, "-c", "maintenance.auto=false", *args], text=True).strip()


def changes(repo: Path, ext: str, prefix: str, count: int) -> list[str]:
    files = sorted(
        p for p in git(repo, "ls-files").splitlines()
        if p.startswith(prefix) and p.endswith(ext) and not p.endswith((".test.ts", ".d.ts", "_test.go"))
        and (repo / p).is_file() and not (repo / p).is_symlink()
    )
    if len(files) < count:
        raise ValueError(f"Only {len(files)} eligible files for a {count}-file PR")
    selected = [files[i * len(files) // count] for i in range(count)]
    for i, name in enumerate(selected):
        symbol = f"PerfBasket{count}Item{i}"
        source = {
            ".py": f"def {symbol}():\n    return {i}",
            ".ts": f"export function {symbol}(): number {{ return {i}; }}",
            ".go": f"func {symbol}() int {{ return {i} }}",
        }[ext]
        with (repo / name).open("ab") as out:
            out.write(f"\n\n{source}\n".encode())
    git(repo, "commit", "-qam", f"Add {count} basket helpers")
    return selected


def active_dir(state: Path) -> Path:
    """Read CURRENT once, keeping support for pre-revision baselines."""
    pointer = state / "CURRENT"
    if not pointer.is_file():
        return state
    name = json.loads(pointer.read_text())["rev"]
    if not name or name in {".", ".."} or Path(name).name != name:
        raise ValueError("Invalid revision name")
    return state / "graphs" / name


def seed_state(base: Path, dest: Path) -> None:
    """Reproduce an isolated PR checkout with its own copy of the base."""
    active = active_dir(base)
    if active == base:
        for item in SEED:
            shutil.copyfile(base / item, dest / item)
    else:
        shutil.copytree(active, dest / "graphs" / active.name)
        shutil.copyfile(base / "CURRENT", dest / "CURRENT")


def run_case(args, name: str, count: int) -> dict:
    tag, sha, ext, query, prefix = FIXTURES[name]
    root = args.out / name
    dest = root / ("full" if count == 0 else f"pr{count}")
    dest.mkdir(parents=True)
    source = args.fixtures / name
    if git(source, "rev-parse", "HEAD") != sha:
        raise ValueError(f"{name}: expected {tag} at {sha}")
    repo = dest / "repo"
    git(source, "clone", "--quiet", "--no-hardlinks", "--no-checkout", str(source), str(repo))
    git(repo, "checkout", "-q", "--detach", sha)
    backend = repo
    extra = []
    if ext == ".ts":
        backend = dest / "empty"
        backend.mkdir()
        git(backend, "init", "-q")
        git(backend, "commit", "-q", "--allow-empty", "-m", "empty backend")
        extra = ["--frontend", str(repo)]
    selected = changes(repo, ext, prefix, count) if count else []
    state = dest / "state"
    state.mkdir()
    db = state / "graph.db"
    profile = dest / "profile.json"
    command = [str(args.python), "-m", "code_intel.cli", "build", "--repo", str(backend),
               "--db", str(db), "--verbose", *extra]
    if args.legacy:
        command[1:3] = [str(HERE / "legacy_build.py"), str(profile)]
    else:
        command.extend(["--profile", str(profile)])
    if args.defer:
        command.append("--layer2=defer")
    if count:
        command.append("--incremental")
    before = time.perf_counter()
    if count:
        seed_state(root / "full/state", state)
    start = time.perf_counter()
    log = dest / "build.log"
    with log.open("w") as out:
        run = subprocess.run(command, cwd=args.engine, stdout=out, stderr=subprocess.STDOUT)
    end = time.perf_counter()
    row = {"name": name, "base": sha, "files": selected, "size": count, "exit": run.returncode,
           "seed_s": start - before, "build_s": end - start}
    if run.returncode:
        return row
    if profile.exists():
        row.update(json.loads(profile.read_text()))
    if "mode" not in row:
        warm = "Incremental build complete" in log.read_text()
        row["mode"] = ("incremental" if warm else "fallback") if count else "full"
    target = f"PerfBasket{count}Item0" if count else query
    serving_db = active_dir(state) / db.name
    row["revision"] = str(serving_db.parent.relative_to(dest))
    with (dest / "probe.log").open("w") as out:
        run = subprocess.run([str(args.python), str(HERE / "probe.py"), str(serving_db), target, str(dest)],
                             cwd=args.engine, stdout=out, stderr=subprocess.STDOUT)
    row["probe_exit"] = run.returncode
    if run.returncode == 0:
        row.update(json.loads((dest / "query.json").read_text()))
        if row["hit"]:
            row["first_query_s"] = row["answer_at"] - before
    if args.defer:
        finish = [str(args.python), "-m", "code_intel.cli", "build", "--global-only",
                  "--repo", str(backend), "--db", str(db), *extra]
        t = time.perf_counter()
        with (dest / "analytics.log").open("w") as out:
            result = subprocess.run(finish, cwd=args.engine, stdout=out, stderr=subprocess.STDOUT)
        row["analytics_exit"] = result.returncode
        row["analytics_s"] = time.perf_counter() - t
        if result.returncode:
            row["exit"] = result.returncode
        else:
            row["complete_revision"] = str(active_dir(state).relative_to(dest))
    return row


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--fixtures", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--engine", type=Path, default=Path.cwd())
    p.add_argument("--python", type=Path, default=Path(sys.executable))
    p.add_argument("--defer", action="store_true", help="Probe the pending revision, then complete analytics")
    p.add_argument("--legacy", action="store_true", help="engine without --profile")
    p.add_argument("--sizes", nargs="+", type=int, default=[0, 1, 20])
    p.add_argument("names", nargs="+", choices=FIXTURES)
    args = p.parse_args()
    if args.defer and args.legacy:
        p.error("--defer requires the revision build CLI")
    args.fixtures, args.out = args.fixtures.resolve(), args.out.resolve()
    args.python = args.python.absolute()
    args.engine = args.engine.resolve()
    os.environ.update(OMP_NUM_THREADS="2", MKL_NUM_THREADS="2", RAYON_NUM_THREADS="2", OPENBLAS_NUM_THREADS="2")
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test",
                      GIT_COMMITTER_NAME="Test", GIT_AUTHOR_EMAIL="test@example.org",
                      GIT_COMMITTER_EMAIL="test@example.org", PYTHONHASHSEED="0",
                      GIT_COMMITTER_DATE="2025-01-02T00:00:00Z", GIT_AUTHOR_DATE="2025-01-02T00:00:00Z")
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON", "PINECONE_API_KEY"):
        os.environ.pop(key, None)
    for name in args.names:
        for count in args.sizes:
            print(f"Running {name} +{count}", flush=True)
            row = run_case(args, name, count)
            with (args.out / "results.jsonl").open("a") as out:
                print(json.dumps(row), file=out)
            print(row.get("mode"), row["exit"], row.get("hit"), row["build_s"], flush=True)
            if row["exit"] and not count:
                break


if __name__ == "__main__":
    main()
