"""A review looks for its change's peers once, and a review's peers are its own, through the review command.

With ``--peers`` the whole-change prompt shows the change's peers (the callees' contracts, how other code calls them,
the names' other readers and writers), and with ``--units`` too each unit shows its own share of them. Both come from
one search over the review's graphs: it runs once per review, not once per pass. A search that is kept for reuse
belongs to its own review: a second review in the same process (the gate, the test runner) never sees the first's.
The models are stand-ins (reviewer, checker and same-family fallback). The spies count the search's own work (the
callees walk and the data-sites walk, which only the peers search runs) and change nothing, so either way of sharing
one search passes: handing it on, or keeping it on the review's context.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend, data_sites, peers, unit_pass
from code_intel.tests.conftest import GitRepo

# -- the review command with stand-in models (as in the checker-line edge specs, here so this file stands alone) ------

QUIET = (
    "CODE_INTEL_REVIEW_CHECK_WINDOW_TOKENS",
    "CODE_INTEL_REVIEW_CHARS_PER_TOKEN",
    "CODE_INTEL_REVIEW_PROMPT_SHARE",
    "CODE_INTEL_REVIEW_WINDOW_TOKENS",
    "CODE_INTEL_REVIEW_INPUT_CAP_CHARS",
)


@pytest.fixture(autouse=True)
def every_fact(monkeypatch):
    for k in QUIET:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CODE_INTEL_REVIEW_EVIDENCE_ALL", "1")


def _checker(prompt: str, _model: str) -> str:
    """Stage 4's stand-in: "yes" for every candidate its prompt shows, by the id the prompt gives it."""
    ids = [int(n) for n in re.findall(r"^### candidate (\d+):", prompt, re.M)]
    return json.dumps({"verdicts": [{"id": n, "real": "yes", "proof": "", "severity": "major", "new": "yes"} for n in ids]})


def _run(repo: GitRepo, monkeypatch, review: Any, *extra: str) -> dict[str, Any]:
    monkeypatch.setattr(unit_pass, "_wait", lambda _s: None)
    monkeypatch.setattr(backend, "pick", lambda _n: ("stand-in", review))
    monkeypatch.setattr(backend, "checker", lambda _n: ("stand-in", _checker, "checker-x"))
    monkeypatch.setattr(backend, "same_family", lambda _r: None)
    res = CliRunner().invoke(
        cli, ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--draws", "1", "--format", "json", *extra]
    )
    assert res.exit_code == 0, (res.stderr, res.exception)
    return json.loads(res.stdout) if "--format" not in extra else {"text": res.stdout}


def _shop(git_repo, helper: str = "price", name: str = "shop") -> GitRepo:
    """A changed function that now calls *helper*, which six other functions call too (its siblings)."""
    repo = git_repo(name)
    repo.write("shop/__init__.py", "")
    repo.write("shop/util.py", f'def {helper}(x):\n    if x < 0:\n        raise ValueError("negative")\n    return x * 2\n')
    for k in range(6):
        repo.write(f"shop/c{k}.py", f"from shop.util import {helper}\n\n\ndef use_{k}(v):\n    return {helper}(v) + {k}\n")
    repo.write("shop/core.py", "def total(items):\n    return sum(items)\n")
    repo.commit("base")
    repo.write("shop/core.py", f"from shop.util import {helper}\n\n\ndef total(items):\n    return sum({helper}(i) for i in items)\n")
    repo.commit("head")
    return repo


def _quiet(prompt: str, _model: str) -> str:
    return json.dumps({"verdict": "no bug", "issues": []} if "You review ONE unit" in prompt else {"issues": []})


def _review(repo: GitRepo, monkeypatch, *flags: str) -> tuple[int, list[str], dict[str, Any]]:
    """The review with *flags*: how many times it searched for peers (each walk counted apart; both must agree), the
    prompts the reviewer got, and its JSON."""
    calls: dict[str, int] = {"callees": 0, "sites": 0}
    prompts: list[str] = []
    walk, sites = peers.callees, data_sites.find

    def walked(ctx: Any) -> Any:
        calls["callees"] += 1
        return walk(ctx)

    def sited(ctx: Any) -> Any:
        calls["sites"] += 1
        return sites(ctx)

    def review(prompt: str, model: str) -> str:
        prompts.append(prompt.replace(str(repo.path), "<repo>"))
        return _quiet(prompt, model)

    monkeypatch.setattr(peers, "callees", walked)
    monkeypatch.setattr(data_sites, "find", sited)
    try:
        data = _run(repo, monkeypatch, review, *flags)
    finally:
        monkeypatch.setattr(peers, "callees", walk)
        monkeypatch.setattr(data_sites, "find", sites)
    assert calls["callees"] == calls["sites"]  # one search is both walks
    return calls["callees"], sorted(prompts), data


def _shown(prompts: list[str], helper: str) -> bool:
    """The peers block is in a prompt: a sibling call of *helper* from another file is shown."""
    return any(f"return {helper}(v) + 0" in p for p in prompts)  # the first sibling: shown whatever the cap on them


def test_a_review_with_units_and_peers_searches_once(git_repo, monkeypatch):
    repo = _shop(git_repo)
    n, prompts, _ = _review(repo, monkeypatch, "--units", "--peers")
    assert _shown(prompts, "price")  # the peers are there to be found
    assert n == 1


def test_without_units_the_whole_change_block_searches_once_and_without_peers_never(git_repo, monkeypatch):
    """Guard: one search for the whole-change block alone; none when peers are not asked for."""
    repo = _shop(git_repo)
    n, prompts, _ = _review(repo, monkeypatch, "--peers")
    assert n == 1 and _shown(prompts, "price")
    n, prompts, _ = _review(repo, monkeypatch, "--units")
    assert n == 0 and not _shown(prompts, "price")


def test_the_same_review_twice_in_one_process_is_byte_identical(git_repo, monkeypatch):
    """Guard: nothing a review keeps changes the next one: the same prompts, the same peers record."""
    repo = _shop(git_repo)
    _, first, a = _review(repo, monkeypatch, "--units", "--peers")
    _, second, b = _review(repo, monkeypatch, "--units", "--peers")
    assert _shown(first, "price") and first == second
    assert a["stats"].get("peers") == b["stats"].get("peers") and a["stats"].get("peers")


def test_a_review_never_sees_another_reviews_peers(git_repo, monkeypatch):
    """Guard: B alone, then A, then B again, in one process: B's prompts are as they were alone, and A's show A's own
    helper and never B's."""
    b = _shop(git_repo, "discount", "b")
    a = _shop(git_repo, "price", "a")
    _, alone, _ = _review(b, monkeypatch, "--units", "--peers")
    _, a_prompts, _ = _review(a, monkeypatch, "--units", "--peers")
    _, again, _ = _review(b, monkeypatch, "--units", "--peers")
    assert _shown(alone, "discount") and again == alone
    assert _shown(a_prompts, "price") and not any("discount" in p for p in a_prompts)


@pytest.mark.parametrize("form", ["text", "markdown", "json"])
@pytest.mark.parametrize("tokens", ["200", "20000"])
def test_with_the_code_around_the_change_the_answer_is_printed_and_the_peers_once(git_repo, monkeypatch, form, tokens):
    repo = _shop(git_repo)
    issue = {"path": "shop/core.py", "line": 5, "symbol": "total", "what": "It fails for a refund.", "severity": "major", "confidence": 9}

    def review(_prompt: str, _model: str) -> str:
        return json.dumps({"issues": [issue | {"evidence": [{"kind": "diff", "path": "shop/core.py", "line": 5, "text": "price"}]}]})

    out = _run(repo, monkeypatch, review, "--reach", "--peers", "--context", "--reach-tokens", tokens, "--format", form)["text"]
    assert "It fails for a refund." in out
    if form == "json":
        assert json.loads(out)["peers"].startswith(peers.HEADING) and json.loads(out)["reach"].count(peers.HEADING) == 1
    else:
        assert out.count(peers.HEADING) == 1 and "raise ValueError" in out
