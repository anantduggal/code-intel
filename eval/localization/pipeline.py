#!/usr/bin/env python3
"""Code-intel retrieval as a pipeline "agent" of the A/B harness: BEAT_SOTA's retrieval-only arm (R, no LLM).

The harness runs it on the same tasks and prompt as the coding agents, times the process and prices its tokens
(none), so its wall time and cost compare one to one with theirs::

    pipeline.py --repo <work dir> --prompt-file <file> --out <answer.json> --arm R --model <ignored>
    pipeline.py --version

It reads the issue out of the prompt, searches it with the repository's own index (``<repo>/.code-intel``, where
``code-intel build`` writes it) and answers the functions of the top results, folded the way the localization
scorer folds a ranking. It makes no LLM call. The one-call re-rank arm (RL) is another pipeline; it can start from
``candidates()``.

Run outside an environment that has code-intel, it re-runs itself under the Python of the ``code-intel`` on PATH,
which is the install under test.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import metrics
from run import TOP_K, code_commit, repo_pipeline, unmounted

NAME = "code-intel-retrieval"
#: The answer's length: the agents are asked for at most 10, and the scorer reads the first 10.
ANSWER = 10
#: The issue is the prompt's text after an "Issue:" line, up to the answer instructions that every prompt ends with.
_ISSUE = re.compile(r"^Issue:[ \t]*\n(.*?)(?=\n\s*\n(?:Rank up to|When you are done)|\Z)", re.S | re.M)


def issue_text(prompt: str) -> str:
    """The issue a harness prompt quotes, or the whole prompt when it quotes none."""
    match = _ISSUE.search(prompt)
    return match.group(1).strip() if match else prompt.strip()


def candidates(repo: Path, issue: str, depth: int = TOP_K) -> list:
    """The search results for ``issue`` in ``repo``'s own index, best first (``search.engine.SearchResult``): as deep
    as the localization eval reads, since files, classes and repeats fold away before the answer is full."""
    from code_intel.freshness.revisions import graph_dir
    from search.engine import load_search_engine

    engine = load_search_engine(graph_dir(repo / ".code-intel" / "graph.db"), repo)  # the published revision
    return engine.search(issue, top_k=depth)


def answer(results: list, repo: Path, size: int = ANSWER) -> list[str]:
    """``path:Qualified.name`` of the first ``size`` functions, methods and classes, as the harness's multi-language
    golds name them: a constructor is a method (``Form.__init__``), and paths are relative to ``repo`` (a TS/JS
    repository built as a ``--frontend`` has its paths mounted: see run.py)."""
    ids = (unmounted(r.node_id, repo) for r in results)
    return metrics.fold(ids, constructors_as_class=False)["func"][:size]


def version() -> str:
    """The arm and the commit of the code that answers, as the harness records it."""
    return f"{NAME} (arm R, no LLM), code-intel {code_commit() or 'unknown commit'}"


def _reexec_under_test() -> None:
    """Re-run this script with the interpreter of the ``code-intel`` on PATH, when this one cannot import it."""
    exe = shutil.which("code-intel")
    first = Path(exe).read_text(errors="replace").splitlines()[0] if exe else ""
    if not first.startswith("#!"):
        sys.exit(f"{NAME}: code-intel is not importable here and no code-intel script is on PATH")
    python = first[2:].strip()
    os.execv(python, [python, __file__, *sys.argv[1:]])


def main(argv: list[str] | None = None) -> int:
    """Answer the harness's prompt, or print ``--version``: the pipeline contract's two calls."""
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--version"]:
        print(version())
        return 0
    ap = argparse.ArgumentParser(prog=NAME, description="code-intel retrieval as an A/B harness pipeline (arm R)")
    for flag in ("--repo", "--prompt-file", "--out", "--model"):
        ap.add_argument(flag, required=True)
    ap.add_argument("--arm", required=True, choices=("R",), help="R only: the re-rank arm is another pipeline")
    args = ap.parse_args(argv)
    issue = issue_text(Path(args.prompt_file).read_text())
    repo = Path(args.repo)
    ranked = answer(candidates(repo, issue), repo)
    usage = {"model": None, "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    Path(args.out).write_text(json.dumps({"answer": ranked, "llm_calls": 0, "usage": usage}))
    return 0


if __name__ == "__main__":
    try:
        repo_pipeline()
        import search.engine  # noqa: F401
    except ImportError:
        _reexec_under_test()
    sys.exit(main())
