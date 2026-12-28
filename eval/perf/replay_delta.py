"""Compare each incremental revision of a trusted public Git history with a clean build."""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path

from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import SYMBOL_COLUMNS, GraphStore
from code_intel.graph_diff import main as compare
from eval.perf.bench import git
from search.bm25 import BM25Index


def digest(rows):
    hashes = sorted(hashlib.sha256(json.dumps(r).encode()).digest() for r in rows)
    return len(rows), hashlib.sha256(b"".join(hashes)).hexdigest()


def run_cli(log, *args):
    result = CliRunner().invoke(cli, list(map(str, args)))
    log.write_text(result.output)
    if result.exception:
        raise RuntimeError(f"Failed {log}") from result.exception
    return result.output


def graph_rows(path):
    reader = GraphStore(path)
    reader.init_db(read_only=True)
    try:
        nodes = reader.query(f"SELECT {SYMBOL_COLUMNS} FROM CodeNode")
        edges = reader.query("SELECT a.id,b.id,r.type, r.confidence, r.metadata FROM Link r JOIN CodeNode a ON "
                             "a.num = r.source JOIN CodeNode b ON b.num = r.target")
        if reader.query("SELECT count(*) FROM Link") != [(len(edges),)]:
            raise ValueError(f"Stored relationship count disagrees with the rows in {path}")
        return nodes, edges
    finally:
        reader.close()


def rows(path):
    nodes, edges = graph_rows(path)
    return digest(nodes), digest(edges)


def scores(db):
    result = {}
    for name in ("bm25_index.json", "bm25_body.json"):
        index = BM25Index.load(db.with_name(name))
        result[name] = {q: index.search(q, 10) for q in (
            "Context", "command", "get help", "Argument", "group", "Option", "format", "parse", "click", "test",
        )}
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("-n", type=int, default=8)
    args = p.parse_args()
    from code_intel.freshness.revisions import resolve_graph
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON", "PINECONE_API_KEY"):
        os.environ.pop(key, None)
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    out = args.out.resolve()
    out.mkdir(parents=True)
    source = args.source.resolve()
    repo = out / "repo"
    git(source, "clone", "-q", "--no-hardlinks", str(source), str(repo))
    base = git(repo, "rev-parse", f"HEAD~{args.n}")
    commits = git(repo, "rev-list", "--reverse", f"{base}..HEAD").split()
    git(repo, "checkout", "--detach", "-q", base)
    inc = out / "inc/graph.db"
    run_cli(out / "base.log", "build", "--repo", repo, "--db", inc)
    failed = False
    for sha in commits:
        git(repo, "checkout", "-q", sha)
        folder = out / sha[:10]
        folder.mkdir()
        log = run_cli(folder / "inc.log", "build", "--repo", repo, "--db", inc, "--incremental", "--verbose")
        fresh = folder / "state/graph.db"
        run_cli(folder / "full.log", "build", "--repo", repo, "--db", fresh)
        a, b = resolve_graph(inc), resolve_graph(fresh)
        with (folder / "diff.json").open("w") as stream, contextlib.redirect_stdout(stream):
            same = compare([str(a.parent), str(b.parent), "--attrs", "--json"]) == 0
        run_cli(folder / "strict.log", "check", "--db", a, "--strict", "--baseline", b)
        stored = rows(a), rows(b)
        (folder / "rows.json").write_text(json.dumps(stored))
        rank = scores(a) == scores(b)
        info = {"sha": sha, "attrs": same, "rows": stored[0] == stored[1], "top10": rank,
                "incremental": "Incremental build complete" in log, "strict": True}
        failed |= not all(info.values())
        print(json.dumps(info), flush=True)
    raise SystemExit(int(failed))


if __name__ == "__main__":
    main()
