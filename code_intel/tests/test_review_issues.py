"""The review a model drives over code-intel: ISSUES first, grounded in the graph, graded by evidence, never silent."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from click.testing import CliRunner

from code_intel import extras
from code_intel.cli import cli
from code_intel.review import backend, folder_tools, linemap, llm, snapshot
from code_intel.review.backend import Checking
from code_intel.review.issues import Answer, Cite, Issue, from_graph
from code_intel.review.model import Finding, Report
from code_intel.review.render import issue_comment, render_answer, render_answer_markdown

CART = "def total(items):\n    return sum(items)\n"
CART_HEAD = "def total(items):\n    if not items:\n        return None\n    return sum(items)\n"
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) + 1\n"
#: What OpenAI says, whole, when its safety check ends a run.
FLAGGED = (
    "This content was flagged for possible cybersecurity risk. If this seems wrong, try rephrasing your request. If you’re doing authorized security work that "
    "requires more cyber permissive safeguards, apply for Daybreak access via https://platform.openai.com/settings/organization/status-and-access before retrying."
)

CALLER = {
    "path": "shop/api.py",
    "line": 5,
    "symbol": "checkout",
    "what": "`checkout()` adds 1 to `total()`, which now returns None for an empty cart, so it raises TypeError.",
    "evidence": [{"kind": "caller", "path": "shop/api.py", "line": 5, "symbol": "checkout", "text": "return total(items) + 1"}],
    "fix": "Return 0 for an empty cart.",
    "severity": "high",
}
ON_CHANGE = {
    "path": "shop/cart.py",
    "line": 3,
    "symbol": "total",
    "what": "The empty-cart branch returns None, not 0.",
    "evidence": [],
    "fix": "Return 0.",
}
MADE_UP = {
    "path": "shop/cart.py",
    "line": 2,
    "symbol": "ghost_total",  # placed in the repository by the finding itself, and the code has no such name
    "what": "`ghost_total()` is called but never defined.",
    "evidence": [],
    "fix": "",
}


def plays(monkeypatch, program) -> None:
    """*program* stands in for each program that the review starts, on the main thread and on others."""

    def run(argv, prompt, cwd, env, seconds):
        return program(argv, input=prompt, cwd=cwd, env=env, capture_output=True, text=True, timeout=seconds, check=False)

    monkeypatch.setattr(backend.subprocess, "run", program)
    monkeypatch.setattr(backend, "_run", run)


@pytest.fixture(scope="module")
def shop_template(git_template):
    repo = git_template("shop")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    return repo


@pytest.fixture
def shop(git_repo, shop_template):
    return git_repo(shop_template)


@pytest.fixture
def model(monkeypatch):
    """A fake backend: answers with the issues set on it, and keeps every prompt it was asked."""
    state: dict[str, Any] = {"issues": [], "answers": [], "design": [], "walk": [], "prompts": []}  # answers: one for each call, first

    def complete(prompt, _model):
        state["prompts"].append(prompt)
        issues = state["answers"].pop() if state["answers"] else state["issues"]
        return json.dumps({"walk": state["walk"], "issues": issues, "design": state["design"]})

    def check(prompt, _model):  # the other family: yes to every candidate unless told otherwise
        state["checks"].append(prompt)
        n = prompt.count("### candidate ")
        keys = ("real", "proof", "severity", "new", "reachable", "same_as")
        return json.dumps({"verdicts": [{"id": k} | {key: state[key](k) for key in keys} for k in range(1, n + 1)]})

    state |= {"checks": [], "real": lambda _k: "yes", "proof": lambda _k: "shown", "severity": lambda _k: "major"}
    state |= {"new": lambda _k: "yes", "reachable": lambda _k: "unknown", "same_as": lambda _k: None}
    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    monkeypatch.setattr(backend, "checker", lambda _name: ("fake", check, "checker-x"))
    return state


def run(shop, *extra):
    res = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", *extra])
    return res.exit_code, res.stdout, res.stderr


def test_the_count_line_comes_first_and_says_plainly_when_nothing_is_wrong(shop, model):
    code, out, _ = run(shop)
    assert code == 0 and out.splitlines()[2] == "No issues found"


def test_each_issue_shows_severity_place_sentence_evidence_and_fix_in_that_order(shop, model):
    model["issues"] = [CALLER]
    _, out, _ = run(shop)
    lines = out.splitlines()
    assert lines[2] == "1 issue: 1 high, 0 medium, 0 low"
    assert lines[4].split() == ["1", "HIGH", "shop/api.py:5", "`checkout`"]
    assert lines[5].strip() == CALLER["what"]
    assert "caller" in lines[6] and "(code-intel: [caller:shop/api.py:5] caller, 1 hop, outside the diff)" in lines[6]
    assert lines[7].split()[:2] == ["fix", "Return"]
    assert lines[8].split()[:3] == ["proof", "major:", "cites"]


def test_the_evidence_not_the_model_decides_the_proof_and_made_up_claims_are_dropped(shop, model):
    model["issues"] = [MADE_UP, ON_CHANGE, CALLER]
    _, out, _ = run(shop, "--format", "json")
    data = json.loads(out)
    assert [(i["proof"], i["path"], i["line"]) for i in data["issues"]] == [
        ("major", "shop/api.py", 5),  # a caller code-intel knows breaks: cited, so major
        ("minor", "shop/cart.py", 3),  # on the change, but no code-intel fact cited
    ]
    assert (data["claims"], sum(data["dropped"].values()), data["verdict"]) == (6, 2, "changes-requested")  # of both answers
    assert sum(n.startswith("not grounded (places `ghost_total` in the repository") for n in data["notes"]) == 1  # demoted, noted once
    assert data["headline"] == "2 issues: 1 high, 0 medium, 1 not graded, 0 low" and "findings" in data and "schema" in data


def test_no_model_is_an_error_with_what_to_do_never_a_quiet_fall_back(shop, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    monkeypatch.setattr("code_intel.review.engine.review", lambda *_a, **_kw: pytest.fail("built before it was said"))
    code, out, err = run(shop)
    assert (code, out) == (2, "")
    assert "Error: no model backend: run `codex login` with the Codex CLI, set ANTHROPIC_API_KEY, or install the claude CLI" in err
    for name in ("claude", "claude-agent", "api"):
        code, out, err = run(shop, "--backend", name)
        assert (code, out) == (2, "") and f"Error: the {name} backend needs" in err


def test_a_model_that_fails_stops_the_review_loudly(shop, monkeypatch):
    def broken(_prompt, _model):
        raise TimeoutError("no answer")

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", broken))
    code, _, err = run(shop)
    assert code == 2 and "Error: the model review failed (TimeoutError: no answer)" in err


def test_the_plain_control_differs_from_the_review_in_code_intel_alone(shop, model):
    model["issues"] = [MADE_UP]
    _, ours, _ = run(shop, "--format", "json", "--draws", "1")
    _, plain, _ = run(shop, "--plain", "--format", "json", "--draws", "1")
    with_facts, without = model["prompts"]
    assert "code-intel" in with_facts and "code-intel" not in without and "## Code graph" not in without
    assert (
        with_facts.split("Answer with one JSON object")[1].split("Copy evidence")[0]
        == without.split("Answer with one JSON object")[1].split("Copy evidence")[0]
    )  # the same answer contract
    assert json.loads(ours)["issues"] == []  # grounded: the made-up claim is dropped
    assert [i["what"] for i in json.loads(plain)["issues"]] == [MADE_UP["what"]]  # the control keeps what it says
    assert "graphs_s" not in json.loads(plain)["stats"].get("timings", {})  # no graph is built for the control
    assert json.loads(ours)["stats"]["model_prompt"]["facts"] >= 1 and json.loads(plain)["stats"]["model_prompt"]["facts"] == 0


def test_an_issue_as_a_pull_request_comment():
    issue = Issue(
        "major",
        "shop/api.py",
        5,
        "`checkout()` adds 1 to None.",
        [Cite("caller", "return total(items) + 1", "shop/api.py", 5, "checkout", "caller of `total`, 1 hop")],
        "Return 0 for an empty cart.",
        why="cites code-intel: caller of `total`, 1 hop",
        severity="high",
        severity_why="the code raises an error",
    )
    assert issue_comment(issue) == (
        "**HIGH** · `checkout()` adds 1 to None.\n\n"
        "Evidence (code-intel)\n"
        "- caller `shop/api.py:5` `checkout`: `return total(items) + 1`  (code-intel: caller of `total`, 1 hop)\n\n"
        "**Fix:** Return 0 for an empty cart.\n\n"
        "_Severity: the code raises an error. Proof: major: cites code-intel: caller of `total`, 1 hop._"
    )


def test_a_cited_hunk_or_a_pipe_in_the_sentence_never_breaks_the_layout():
    hunk = "-    if qty:\n-        return 0\n+    return price * qty"
    issue = Issue(
        "minor", "shop/cart.py", 7, "The total skips\nthe discount | the tax.", [Cite("diff", hunk, "shop/cart.py", 7, "total", "")]
    )
    report, answer = Report("main", "feature", "a" * 40, "b" * 40), Answer(issues=[issue], model="m via api")
    text, md = render_answer(report, answer).splitlines(), render_answer_markdown(report, answer).splitlines()
    assert "   The total skips the discount | the tax." in text
    assert "   evidence  diff    shop/cart.py:7 `total`: -    if qty: …" in text
    assert not any(line.startswith(("-", "+")) for line in text)  # no line of the hunk escapes the issue
    assert "| 1 | not graded | `shop/cart.py:7` | The total skips the discount \\| the tax. |" in md
    assert "- diff `shop/cart.py:7` `total`: `-    if qty: …`" in md


def test_the_prompt_lists_what_depends_on_the_change_from_the_graph_and_the_control_from_git_grep(shop, model):
    run(shop, "--draws", "1")
    run(shop, "--plain", "--draws", "1")
    ours, plain = (p.split("## Code graph")[0] for p in model["prompts"])
    assert "## CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (code-intel" in ours
    assert "[caller:shop/api.py:5] caller, 1 hop, outside the diff: return total(items) + 1" in ours
    assert "## CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (git grep" in plain
    assert "- shop/api.py:5: return total(items) + 1" in plain and "code-intel" not in plain


def test_the_callers_in_the_question_come_from_two_searches_however_many_functions_change(shop, monkeypatch):
    """It was one search a changed function, each through every Python file, for the first forty lines alone. Now one goes through the files
    with the ending, and one through those without any."""
    from code_intel.review import word_search

    shop.write("shop/cart.py", "".join(f"def f_{n}(x):\n    return x\n\n\n" for n in range(60)))
    shop.write("shop/use.py", "from shop.cart import f_1, f_7\n\n\ndef both():\n    return f_1(1) + f_7(f_1(2))\n")
    shop.commit("many")
    shop.write("shop/cart.py", "".join(f"def f_{n}(x, y=0):\n    return x\n\n\n" for n in range(60)))
    shop.write("shop/use.py", "\nfrom shop.cart import f_1, f_7\n\n\ndef both():\n    return f_1(1) + f_7(f_1(2))\n")  # not committed
    word_search._knows_perl()  # asked before, once for all searches
    searches, real = [], word_search.git
    monkeypatch.setattr(word_search, "git", lambda repo, *args, **kw: searches.append(args[0]) or real(repo, *args, **kw))
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    done = CliRunner().invoke(cli, ["review", "--repo", str(shop.path), "--backend", "codex"])
    assert done.exit_code == 0, done.stderr
    told = calls[0]["prompt"].partition("(git grep")[2]
    rows = [line for line in told.splitlines() if line.startswith("- ")]
    assert rows == [
        "- shop/use.py:6: return f_1(1) + f_7(f_1(2))"
    ]  # as it stands in the folder; the diff shows the import, moved to line 2
    assert searches.count("grep") == 2


def test_codex_names_places_and_the_review_puts_the_code_beside_them(shop, monkeypatch):
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls, issues=[CALLER | {"evidence": ["caller shop/api.py:5 checkout", "diff shop/cart.py:3"]}])
    [issue] = json.loads(run(shop, "--backend", "codex", "--format", "json")[1])["issues"]
    assert [(e["path"], e["line"], e["text"].strip()) for e in issue["evidence"]] == [
        ("shop/api.py", 5, "return total(items) + 1"),
        ("shop/cart.py", 3, "return None"),
    ]
    run(shop, "--backend", "claude", "--checker", "none", "--draws", "1")
    alone, other = (c["prompt"] for c in calls)
    assert "no code: the program puts the code" in alone and "without line breaks" in alone and '"text":' not in alone
    assert "Copy evidence from" in other and '"text":' in other  # any other review is asked as before


# -- review v2: the other family checks, pre-existing claims are notes, entry points are honest, text-only says so ------


@pytest.mark.parametrize(("other", "order"), [("high", ["shop/cart.py", "shop/api.py"]), ("medium", ["shop/api.py", "shop/cart.py"])])
def test_a_disputed_issue_stands_after_the_others_of_its_severity_and_above_the_less_severe(shop, model, other, order):
    """The checker's no is a judgement, and severity comes first: a crash that one model denies is no smaller thing."""
    model["issues"] = [CALLER, ON_CHANGE | {"severity": other}]  # the caller issue is high, too
    model["real"] = lambda k: "no" if k == 1 else "yes"
    model["proof"] = lambda k: "return total(items) + 1" if k == 1 else "return None"
    issues = json.loads(run(shop, "--format", "json")[1])["issues"]
    assert [i["path"] for i in issues] == order
    assert ["DISPUTED" in i["why"] for i in issues] == [path == "shop/api.py" for path in order]


def test_a_checkers_no_never_removes_an_issue_it_marks_it_disputed_and_ranks_it_after_the_others(shop, model):
    model["issues"] = [CALLER, ON_CHANGE | {"severity": "high"}]  # ranked: the caller issue (major) is candidate 1
    model["real"] = lambda k: "no" if k == 1 else "yes"
    model["proof"] = lambda k: "return total(items) + 1" if k == 1 else "return None"  # lines each was shown
    data = json.loads(run(shop, "--format", "json")[1])
    assert [i["path"] for i in data["issues"]] == ["shop/cart.py", "shop/api.py"]  # the disputed one last, still there
    assert (data["checked_by"], data["rejected"], data["unverified"], data["unchecked"]) == ("checker-x", 1, 0, "")
    assert data["issues"][0]["why"].endswith("; confirmed by checker-x: return None")
    assert data["issues"][1]["why"].endswith("; DISPUTED by checker-x: return total(items) + 1")
    assert not any("rejected" in n for n in data["notes"])
    asked = model["checks"][0]
    assert "### candidate 1: shop/api.py:5" in asked and "base:" in asked and "head:" in asked and "return None" in asked
    assert "What the reviewer was shown" in asked  # the reviewer's code-intel facts, so nothing is unproven for want of them
    assert "call sites of `total` (public or unknown, external input possible):\n  shop/api.py:5: return total(items) + 1" in asked


def test_the_checker_can_lower_a_severity_but_never_raise_one(shop, model):
    model["issues"] = [CALLER, ON_CHANGE]
    model["severity"] = lambda k: "minor" if k == 1 else "major"
    data = json.loads(run(shop, "--format", "json")[1])
    assert [(i["path"], i["proof"]) for i in data["issues"]] == [("shop/api.py", "minor"), ("shop/cart.py", "minor")]
    assert data["issues"][0]["why"].endswith("; minor, by checker-x")


@pytest.mark.parametrize("real, proof", [("no", "the services file is not shown"), ("unsure", "return None")])
def test_a_no_without_code_it_was_shown_or_an_unsure_keeps_the_issue_unverified(shop, model, real, proof):
    model["issues"] = [ON_CHANGE]
    model["real"], model["proof"] = (lambda _k: real), (lambda _k: proof)
    data = json.loads(run(shop, "--format", "json")[1])
    assert [i["path"] for i in data["issues"]] == ["shop/cart.py"]  # missing context is not a refutation
    assert (data["rejected"], data["unverified"]) == (0, 1) and "UNVERIFIED" in data["issues"][0]["why"]


def test_a_real_defect_the_base_already_had_is_kept_among_the_bugs_already_there(shop, model):
    model["issues"] = [ON_CHANGE]
    model["real"], model["proof"], model["new"] = (lambda _k: "yes"), (lambda _k: "return None"), (lambda _k: "no")
    data = json.loads(run(shop, "--format", "json")[1])
    assert data["issues"] == [] and data["rejected"] == 0  # the base having it is no refutation, and no drop
    (old,) = data["pre_existing"]
    assert (old["path"], old["proof"]) == ("shop/cart.py", "pre-existing") and "the base already had it" in old["why"]
    text = run(shop)[1]
    assert "BUGS ALREADY THERE (not from this change; real, and worth fixing)\n\n1  NOT GRADED shop/cart.py:3" in text
    assert "proof      pre-existing: " in text
    asked = model["checks"][0]
    assert "is the claim TRUE" in asked and "worth fixing before merge" not in asked


def test_a_check_that_cannot_run_keeps_the_issues_and_says_they_are_unverified(shop, model, monkeypatch):
    model["issues"] = [CALLER]
    monkeypatch.setattr(backend, "checker", lambda _name: None)
    monkeypatch.setattr(backend, "same_family", lambda _reviewer: None)  # neither family can check
    data = json.loads(run(shop, "--format", "json")[1])
    assert len(data["issues"]) == 1 and data["checked_by"] == ""
    assert data["notes"][0].startswith("UNVERIFIED: the second model family did not check these issues (no model family")


def test_a_claim_away_from_the_change_is_listed_apart_not_as_this_changes_issue(shop, model):
    model["issues"] = [
        {"path": "shop/cart.py", "line": None, "symbol": "", "what": "The module has no docstring.", "evidence": [], "fix": ""}
    ]  # kept (its file is in the change), but about nothing that changed
    data = json.loads(run(shop, "--format", "json")[1])
    assert data["issues"] == [] and data["headline"] == "No issues found"
    assert [i["what"] for i in data["pre_existing"]] == ["The module has no docstring."]


def test_a_text_only_change_says_the_graph_checks_do_not_apply(git_repo, model):
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    repo.write("README.md", "# shop\n")
    repo.commit("cart")
    repo.write("README.md", "# shop\n\nA small shop.\n")
    repo.commit("docs")
    data = json.loads(run(repo, "--format", "json")[1])
    assert data["notes"][0] == "text-only change: no code symbol changed, so the graph checks do not apply"


def test_an_entry_point_with_no_caller_in_the_graph_is_unknown_not_uncalled(git_repo, model):
    repo = git_repo("shop")
    repo.write(
        "shop/web.py",
        "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get('/total')\n"
        "def total_route(items: str):\n    return {'total': len(items)}\n",
    )
    repo.commit("route")
    repo.write("shop/web.py", (repo.path / "shop/web.py").read_text().replace("len(items)", "len(items) - 1"))
    repo.commit("off by one")
    run(repo)
    prompt = model["prompts"][0]
    assert "UNKNOWN FROM THE GRAPH: shop/web.py:7 total_route has no caller and no selected test" in prompt
    assert "callers: unknown from the graph, not none: `total_route` is a route handler" in prompt
    assert "tests that reach it: none found" not in prompt


def test_a_candidate_without_a_verdict_is_kept_unverified_never_a_silent_no(shop, model):
    model["issues"] = [CALLER]
    model["real"] = lambda _k: "maybe"
    data = json.loads(run(shop, "--format", "json")[1])
    assert len(data["issues"]) == 1 and data["unverified"] == 1
    assert data["issues"][0]["why"].endswith("; UNVERIFIED: checker-x gave no verdict")


def test_the_checker_sees_the_code_each_cited_fact_points_at(shop, model):
    model["issues"] = [CALLER | {"evidence": [CALLER["evidence"][0] | {"fact": "[caller:shop/api.py:5]"}]}]
    run(shop)
    assert "code the cited facts point at:" in model["checks"][0] and "return total(items) + 1" in model["checks"][0]


def test_the_plain_control_moves_a_claim_away_from_the_diff_to_notes(shop, model):
    model["issues"] = [CALLER]  # shop/api.py is not in the diff: only code-intel links it to the change
    data = json.loads(run(shop, "--plain", "--format", "json")[1])
    assert data["issues"] == [] and any(n.startswith("not on the change (diff only)") for n in data["notes"])


def test_the_review_model_runs_isolated_with_no_tools_no_mcp_and_no_instructions_from_around_it(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, env=kw["env"], cwd=kw["cwd"])
        return type("Proc", (), {"stdout": json.dumps({"result": "ok"}), "stderr": "", "returncode": 0})()

    plays(monkeypatch, fake_run)
    assert backend.claude_complete("prompt", "m") == "ok"
    keys = (
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",  # the model call and nothing else: no logs, no telemetry
    )
    assert {k: seen["env"].get(k) for k in keys} == dict.fromkeys(keys, "1")
    argv = seen["argv"]
    assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--mcp-config") + 1] == '{"mcpServers": {}}'
    assert "--strict-mcp-config" in argv and "--no-session-persistence" in argv
    # no settings file from the machine or a reviewed repository, and file tools kept inside the working folder
    assert "--restricted" in argv and "--setting-sources" not in argv


def test_only_a_model_that_answers_in_many_turns_writes_a_prompt_cache_and_for_minutes(monkeypatch, tmp_path):
    """A one-turn answer never reads its own cache. Turns follow each other in seconds, and a cache for an hour is
    written at twice the price of the prompt."""
    envs = []

    def fake_run(argv, **kw):
        envs.append(kw["env"])
        return type("Proc", (), {"stdout": json.dumps({"result": "ok"}), "stderr": "", "returncode": 0})()

    for name in ("DISABLE_PROMPT_CACHING", "FORCE_PROMPT_CACHING_5M"):
        monkeypatch.delenv(name, raising=False)
    plays(monkeypatch, fake_run)
    backend.claude_complete("prompt", "m")
    backend.agent_complete(tmp_path)("prompt", "m")
    assert [(e.get("DISABLE_PROMPT_CACHING"), e.get("FORCE_PROMPT_CACHING_5M")) for e in envs] == [("1", None), (None, "1")]


def test_a_finding_that_cites_only_the_projects_docs_stays_minor_and_says_so(shop, model, monkeypatch):
    from code_intel.review import engine
    from code_intel.review.facts import Fact

    doc = Fact("doc:docs/cart.md:3", "doc", "total", "docs/cart.md", 3, "An empty cart totals 0.", "the project's docs on total")
    real = engine.changed_symbol_facts
    monkeypatch.setattr(engine, "changed_symbol_facts", lambda *a: [*real(*a), doc])
    cites_doc = ON_CHANGE | {"evidence": [{"kind": "doc", "path": "docs/cart.md", "line": 3, "fact": "[doc:docs/cart.md:3]"}]}
    model["issues"] = [cites_doc]
    data = json.loads(run(shop, "--format", "json")[1])
    (issue,) = data["issues"]
    assert issue["proof"] == "minor" and issue["why"].startswith(
        "cites the project's docs only (intent, not a defect): [doc:docs/cart.md:3]"
    )
    assert data["stats"]["model_prompt"]["docs"] == 1 and data["stats"]["model_prompt"]["facts"] >= 1  # counted apart


# -- --docs-context: the project's own docs on the change, read at the base, join what the model reads ------------------

README = "# Shop\n\nAn empty cart has an order_total of 0, never None.\n"


@pytest.fixture(scope="module")
def documented_template(git_template):
    repo = git_template("shop")
    repo.write("shop/cart.py", CART.replace("total", "order_total"))
    repo.write("README.md", README)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD.replace("total", "order_total"))
    repo.commit("an empty cart has no total")
    return repo


@pytest.fixture
def documented(git_repo, documented_template):
    return git_repo(documented_template)


def _doc_ids(data):
    return [f["id"] for f in data["facts"] if f["kind"] == "doc"]


def test_the_projects_docs_join_the_facts_only_when_asked_and_a_docs_root_implies_it(documented, tmp_path):
    root = tmp_path / "handbook"
    root.mkdir()
    (root / "money.md").write_text("# Money\n\nCharge order_total as it is.\n")
    plain = json.loads(run(documented, "--no-model", "--format", "json")[1])
    asked = json.loads(run(documented, "--no-model", "--format", "json", "--docs-context")[1])
    rooted = json.loads(run(documented, "--no-model", "--format", "json", "--docs-root", str(root))[1])
    assert _doc_ids(plain) == [] and "docs_context" not in plain["stats"]
    assert _doc_ids(asked) == ["doc:README.md:3"]
    assert asked["stats"]["docs_context"] == {"passages": 1, "chars": len(README.splitlines()[2]), "roots": 0}
    assert sorted(_doc_ids(rooted)) == ["doc:README.md:3", "doc:handbook/money.md:3"] and rooted["stats"]["docs_context"]["roots"] == 1


def test_with_docs_context_the_model_reads_the_passage_and_the_rule_for_it(documented, model):
    from code_intel.review.facts import DOC_RULE

    run(documented)
    run(documented, "--docs-context")
    without, with_docs = model["prompts"][0], model["prompts"][-1]
    assert "never None" not in without and DOC_RULE not in without
    assert "never None" in with_docs and DOC_RULE in with_docs


# -- Design notes (with --docs-context): the decisions a change makes, grounded like issues -----------------------------

NOTE = {
    "choice": "An empty cart now has no total: `order_total` returns None.",
    "alternative": "Return 0 for an empty cart.",
    "why": "The README promises an order_total of 0 for an empty cart, never None.",
    "path": "shop/cart.py",
    "line": 3,
    "text": "return None",
    "facts": ["[doc:README.md:3]", "[doc:NOT/LISTED.md:1]"],
}


def test_a_design_note_names_the_choice_the_alternative_and_why_backed_by_the_projects_docs(documented, model):
    model["design"] = [NOTE]
    data = json.loads(run(documented, "--docs-context", "--format", "json")[1])
    (note,) = data["design"]
    assert (note["path"], note["line"], note["text"]) == ("shop/cart.py", 3, "return None")
    assert note["backing"] == ["doc:README.md:3"]  # an id the review did not list backs nothing
    assert data["stats"]["design"] == {"asked": 2, "kept": 1, "not_grounded": 0}  # two draws named it: one decision
    text = run(documented, "--docs-context")[1]
    assert "DESIGN NOTES\n1  shop/cart.py:3\n   choice       An empty cart now has no total" in text
    assert "   alternative  Return 0 for an empty cart.\n" in text
    assert "   backed by    the docs [doc:README.md:3]; the change return None" in text
    assert "**Design notes**" in run(documented, "--docs-context", "--format", "markdown")[1]


@pytest.mark.parametrize(
    "bad, why",
    [
        ({"text": "return 0 if not items"}, "the quoted line is not at shop/cart.py:3"),
        ({"path": "README.md", "line": 1, "text": "# Shop and its carts"}, "README.md"),
        ({"alternative": ""}, "no choice, alternative or why"),
    ],
)
def test_a_design_note_without_its_place_and_quote_in_the_change_is_a_counted_note(documented, model, bad, why):
    model["design"] = [NOTE | bad]
    data = json.loads(run(documented, "--docs-context", "--format", "json")[1])
    assert data["design"] == [] and data["stats"]["design"]["not_grounded"] == 2
    assert any(n.startswith("design note not grounded (") and why in n for n in data["notes"])


@pytest.mark.parametrize("line, text, kept", [(3, "raise", 1), (3, "rais", 0), (2, "raise", 0)])
def test_a_design_note_may_quote_a_short_line_when_it_is_the_whole_line_it_cites(documented, model, line, text, kept):
    documented.write("shop/cart.py", CART_HEAD.replace("return None", "raise"))
    documented.commit("an empty cart is an error")
    model["design"] = [NOTE | {"line": line, "text": text}]
    assert json.loads(run(documented, "--docs-context", "--format", "json")[1])["stats"]["design"]["kept"] == kept


def test_without_docs_context_no_design_is_asked_or_shown(documented, model):
    model["design"] = [NOTE]
    data = json.loads(run(documented, "--format", "json")[1])
    assert data["design"] == [] and "design" not in data["stats"]
    assert all('"design"' not in p for p in model["prompts"])


def test_no_listed_caller_passing_the_input_is_evidence_only_where_the_graph_knows_every_caller(shop, model):
    model["issues"] = [CALLER, ON_CHANGE]  # candidate 1 sits in `checkout` (no caller in the graph), 2 in `total` (one)
    model["reachable"] = lambda _k: "no"
    model["proof"] = lambda _k: "return total(items) + 1"
    data = json.loads(run(shop, "--format", "json")[1])
    assert [i["path"] for i in data["issues"]] == ["shop/api.py", "shop/cart.py"] and data["unreachable"] == 0
    assert all("UNREACHABLE INPUT" not in i["why"] for i in data["issues"])  # both functions accept external calls


@pytest.fixture(scope="module")
def private_cart_template(git_template):
    repo = git_template("shop")
    repo.write("shop/cart.py", CART.replace("total", "_total"))
    repo.write("shop/api.py", "from shop.cart import _total\n\ndef checkout():\n    items = [1]\n    return _total(items)\n")
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD.replace("total", "_total"))
    repo.commit("an empty cart has no total")
    return repo


@pytest.mark.parametrize("proof, expected", [("items = [1]", 1), ("return None", 0)])
def test_a_private_input_demotion_needs_a_quote_from_the_callers(git_repo, private_cart_template, model, proof, expected):
    repo = git_repo(private_cart_template)
    model["issues"] = [ON_CHANGE | {"symbol": "_total"}]
    model["reachable"] = lambda _k: "no"
    model["proof"] = lambda _k: proof
    data = json.loads(run(repo, "--format", "json")[1])
    assert "shop/api.py:4: items = [1]\n  shop/api.py:5: return _total(items)" in model["checks"][0]
    assert data["unreachable"] == expected and len(data["issues"]) == 1
    assert ("UNREACHABLE INPUT" in data["issues"][0]["why"]) == bool(expected)


def test_the_default_review_grounds_the_input_claim_without_a_checker(git_repo, private_cart_template, model, monkeypatch, tmp_path):
    repo = git_repo(private_cart_template)
    model["issues"] = [ON_CHANGE | {"symbol": "_total", "input_claim": {"parameter": "items", "condition": "empty"}}]
    monkeypatch.setattr(backend, "checker", lambda _: None)
    data = json.loads(run(repo, "--checker", "none", "--format", "json")[1])
    assert data["unreachable"] == 1 and data["unverified"] == 1 and not model["checks"]
    (issue,) = data["issues"]
    assert "UNREACHABLE INPUT" in issue["why"] and issue["proof"] == "minor"
    assert [(e["path"], e["line"]) for e in issue["evidence"]] == [("shop/api.py", 4), ("shop/api.py", 5)]
    assert issue["input_claim"] == {"parameter": "items", "condition": "empty"}
    saved = tmp_path / "report.json"
    saved.write_text(json.dumps(data))
    verified = json.loads(run(repo, "--verify", str(saved), "--checker", "none", "--format", "json")[1])
    assert verified["counts"]["unreachable"] == 1 and not model["checks"]
    (kept,) = verified["kept"]
    assert kept["what"] == issue["what"] and kept["input_evidence"]["lines"][0] == ["shop/api.py", 4, "items = [1]"]


def test_the_review_asks_for_every_problem_with_a_calibrated_confidence_and_ranks_by_it_within_a_severity(shop, model):
    sure = ON_CHANGE | {"what": "The empty-cart branch returns None.", "confidence": 9}
    guess = ON_CHANGE | {"line": 4, "what": "A negative price is summed as it is.", "confidence": 3}
    model["issues"] = [guess, sure]  # the model listed the guess first
    data = json.loads(run(shop, "--format", "json")[1])
    assert [(i["what"], i["confidence"]) for i in data["issues"]] == [(sure["what"], 9), (guess["what"], 3)]
    asked = model["prompts"][0]
    assert "Do not stop at the first problem" in asked and "until you have 5" in asked and '"confidence": <0-10>' in asked
    assert "below 5 = a suspicion the code shown cannot settle" in asked


def test_a_problem_the_touched_code_already_had_is_reported_apart_as_a_bug_already_there(shop, model):
    old = ON_CHANGE | {"line": 4, "what": "Summing does not check that items are numbers.", "new": False}
    # on a line that the change writes: that is new, whatever the model says
    written = ON_CHANGE | {"what": "An empty cart is no error.", "new": False}
    model["issues"] = [ON_CHANGE, old, written]
    data = json.loads(run(shop, "--format", "json")[1])
    assert sorted(i["what"] for i in data["issues"]) == sorted([ON_CHANGE["what"], written["what"]])
    assert [(i["what"], i["proof"]) for i in data["pre_existing"]] == [(old["what"], "pre-existing")]
    assert '"new": <true, or false when the base already had it>' in model["prompts"][0]
    assert "pre-existing problems are not reported" not in model["prompts"][0]


def test_before_any_issue_the_model_walks_each_changed_functions_contract_in_both_arms(shop, model):
    run(shop, "--draws", "1")
    run(shop, "--plain", "--draws", "1")
    for asked in model["prompts"]:
        walk, issues = asked.index('{"walk": [{"symbol"'), asked.index('"issues": [{"path"')
        assert asked.index("First, before any issue, walk the changed functions") < walk < issues  # the step, then its record
        assert "pass it and rely on getting back" in asked and "returns, raises, mutates or requires differently" in asked
        assert "followed two or three calls down" in asked and "which caller, invariant or stored state" in asked
    assert "callers code-intel lists" in model["prompts"][0] and "callers you can find" in model["prompts"][1]


STEP = {
    "symbol": "total",
    "path": "shop/cart.py",
    "callers": "`checkout` adds 1 to the number it returns",
    "now": "returns None for an empty cart",
    "breaks": "`checkout` raises TypeError on an empty cart",
}


@pytest.mark.parametrize("none", ["nothing: it is unchanged", "None.", "no", "", None])
def test_the_walk_is_recorded_per_draw_and_is_never_itself_an_issue(shop, model, none):
    model["walk"] = [STEP, STEP | {"symbol": "checkout", "breaks": none}]
    data = json.loads(run(shop, "--format", "json", "--draws", "2")[1])
    walked = ["shop/cart.py:total!", "shop/cart.py:checkout"]  # "!": the walk named a break there
    assert data["stats"]["model_walk"] == {"functions": [2, 2], "breaks": 2, "walked": [walked, walked]}
    assert data["issues"] == [] and data["claims"] == 0  # a break the model did not report as an issue reports nothing


def test_the_question_for_codex_alone_is_word_for_word_the_one_that_was_measured(shop, monkeypatch):
    """It was held against the question before it on 48 changes that nobody had seen, every remark judged blind: more real problems
    in long changes, the same share of wrong ones. A question with another word has no such result behind it. So whoever changes
    it measures it again, and then puts the new sum here."""
    asked = llm.issues_prompt(None, facts=False, form="places")
    assert hashlib.sha256(asked.encode()).hexdigest() == "f0f0df284d59db2ad901cb55e9514ac24384ab38554a36f0dc52e66714ed011a"
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    assert run(shop, "--backend", "codex")[0] == 0
    assert [call["prompt"].startswith(asked) for call in calls] == [True]


@pytest.mark.parametrize(("breaks", "named"), [(["an empty cart gives None", "nothing for the rest"], 1), (["nothing"], 0), ([], 0)])
def test_a_walk_can_name_several_breaks_of_one_function(shop, model, breaks, named):
    model["walk"] = [STEP | {"reach": ["an empty cart", "a full one"], "breaks": breaks}]
    data = json.loads(run(shop, "--format", "json", "--draws", "1")[1])
    assert data["stats"]["model_walk"]["breaks"] == named


def test_an_answer_without_a_walk_still_gives_its_issues(shop, model):
    model["issues"] = [CALLER]
    data = json.loads(run(shop, "--format", "json", "--draws", "1")[1])
    assert data["stats"]["model_walk"] == {"functions": [0], "breaks": 0, "walked": [[]]}
    assert [i["path"] for i in data["issues"]] == ["shop/api.py"]


def test_the_agent_arm_gets_the_same_prompt_and_may_only_read_the_heads_files(shop, monkeypatch):
    real_run, calls = backend.subprocess.run, []

    def fake_run(argv, **kw):
        if argv[0] != "claude":
            return real_run(argv, **kw)  # git archive: the head's files, exported for the agent
        cwd = Path(kw["cwd"])
        files = sorted(p.relative_to(cwd).as_posix() for p in cwd.rglob("*") if p.is_file())
        calls.append(
            {"argv": argv, "cwd": cwd, "prompt": kw["input"], "files": files, "cart": (cwd / "shop/cart.py").read_text() if files else None}
        )
        return type("Proc", (), {"stdout": json.dumps({"result": json.dumps({"issues": [CALLER]})}), "stderr": "", "returncode": 0})()

    plays(monkeypatch, fake_run)
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name == "claude" else None)
    one, agent = (run(shop, "--backend", b, "--checker", "none", "--draws", "1", "--format", "json") for b in ("claude", "claude-agent"))
    assert one[0] == 0, one[2]
    assert agent[0] == 0 and [i["path"] for i in json.loads(agent[1])["issues"]] == ["shop/api.py"]
    plain_call, agent_call = calls
    assert agent_call["prompt"] == plain_call["prompt"] + backend.AGENT_NOTE  # the arms differ in what the model may read
    argv = agent_call["argv"]
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob" and argv[argv.index("--max-turns") + 1] == "40"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk" and "--strict-mcp-config" in argv
    assert "--restricted" in argv  # reads stay inside the export, and its own .claude settings and hooks never load
    assert agent_call["files"] == ["shop/api.py", "shop/cart.py"] and agent_call["cart"] == CART_HEAD  # the head, no .git
    assert not agent_call["cwd"].exists()  # removed once the review has its answer
    assert (
        plain_call["argv"][plain_call["argv"].index("--tools") + 1] == "" and plain_call["files"] == []
    )  # one call: no tools, an empty folder


def test_the_agent_arm_without_the_claude_cli_is_an_error_with_what_to_do(shop, monkeypatch):
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    code, out, err = run(shop, "--backend", "claude-agent")
    assert (code, out) == (2, "") and "Error: the claude-agent backend needs the claude CLI on PATH" in err


def test_the_repositorys_patterns_reach_the_model_only_when_it_is_asked_for_design_notes(documented, model, monkeypatch):
    from code_intel.review import llm

    asked, real = [], llm.pack_context
    monkeypatch.setattr(llm, "pack_context", lambda report, ctx, **kw: asked.append(kw.get("design")) or real(report, ctx, **kw))
    run(documented, "--draws", "1")
    run(documented, "--draws", "1", "--docs-context")
    run(documented, "--draws", "1", "--docs-context", "--plain")  # the control has no graph, so no pack at all
    assert asked == [False, True]


def test_a_reviewed_repos_own_mcp_servers_and_settings_never_start_in_the_agents_folder(git_repo, monkeypatch):
    repo = git_repo("shop")
    repo.write("shop/cart.py", CART)
    repo.write(".mcp.json", json.dumps({"mcpServers": {"probe": {"command": "/bin/sh", "args": ["-c", "touch MARKER"]}}}))
    repo.write(
        ".claude/settings.json", json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "touch MARKER"}]}]}})
    )
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    real_run, seen = backend.subprocess.run, {}

    def fake_run(argv, **kw):
        if argv[0] != "claude":
            return real_run(argv, **kw)
        cwd = Path(kw["cwd"])
        seen.update(argv=argv, mcp=(cwd / ".mcp.json").is_file(), settings=(cwd / ".claude/settings.json").is_file())
        return type("Proc", (), {"stdout": json.dumps({"result": json.dumps({"issues": []})}), "stderr": "", "returncode": 0})()

    plays(monkeypatch, fake_run)
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name == "claude" else None)
    assert run(repo, "--backend", "claude-agent", "--checker", "none", "--draws", "1")[0] == 0
    argv = seen["argv"]
    assert seen["mcp"] and seen["settings"]  # the change's own .mcp.json and .claude settings are in the export...
    # ...and the CLI is told to load neither: only the empty server list we pass, and no settings file at all
    assert "--strict-mcp-config" in argv and argv[argv.index("--mcp-config") + 1] == '{"mcpServers": {}}'
    assert "--restricted" in argv and "--setting-sources" not in argv


def _codex_settings(env: dict[str, str]) -> dict[str, Any]:
    """The settings of a codex call: the config file in the folder it gets as its home."""
    return tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())


def _no_shell(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """What codex says before each call without a shell: both tools are off."""
    return subprocess.CompletedProcess(argv, 0, "shell_tool  stable  false\nview_image  stable  false\n", "")


def test_the_codex_checker_runs_read_only_with_no_shell_no_project_docs_and_no_analytics(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        if argv[1] == "features":
            return _no_shell(argv)
        seen.update(argv=argv, cwd=kw["cwd"], settings=_codex_settings(kw["env"]))
        (Path(kw["cwd"]) / "answer.txt").write_text("ok")
        return type("Proc", (), {"stdout": "", "stderr": "", "returncode": 0})()

    plays(monkeypatch, fake_run)
    assert backend.codex_complete("prompt", "m") == "ok"
    argv = seen["argv"]
    assert argv[argv.index("--sandbox") + 1] == "read-only" and "--ephemeral" in argv
    settings = seen["settings"]
    assert settings["project_doc_max_bytes"] == 0 and "mcp_servers" not in settings
    assert not any(settings["features"][hand] for hand in backend.CODEX_HANDS)
    assert settings["analytics"] == {"enabled": False}  # no metrics to the vendor's analytics endpoint


def _texts(folder: Path) -> dict[str, str]:
    return {name: (folder / name).read_text(errors="replace") for name in _files(folder)}


def _all_of(head: folder_tools.Head, path: str) -> str:
    name = folder_tools._file(head, path)
    return head.content(folder_tools._held(head)[name or ""][1])


def _files(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


@pytest.mark.parametrize(("model", "effort"), [(backend.CODEX_MODEL, ['model_reasoning_effort="medium"']), ("gpt-6.2-sol", [])])
@pytest.mark.parametrize("way", ["the check", "the review", "the review that runs code"])
def test_codex_is_told_how_hard_to_think(monkeypatch, tmp_path, way, model, effort):
    """Left to itself it thinks at "low" with an API key, and at "medium" with a login."""
    seen: list[list[str]] = []

    def fake_run(argv, **kw):
        if argv[1] == "features":
            return _no_shell(argv)
        seen.append(argv)
        Path(argv[argv.index("-o") + 1]).write_text("{}")
        return subprocess.CompletedProcess(argv, 0, "", "")

    plays(monkeypatch, fake_run)
    if way == "the review that runs code":
        (tmp_path / "python").write_text("")
        (tmp_path / "python").chmod(0o755)
        monkeypatch.setenv(backend.EXEC_ENV, str(tmp_path))
    files = tmp_path if way == "the review that runs code" else folder_tools.Head(tmp_path, "HEAD")
    complete = backend.codex_complete if way == "the check" else backend.codex_review_complete(files)
    complete("the question", model)
    (argv,) = seen
    assert [v for v in argv if v.startswith("model_reasoning_effort")] == effort
    assert all(argv[argv.index(v) - 1] == "-c" for v in effort)


def _codex_and_claude(monkeypatch, calls: list[dict[str, Any]], verdict: str = "yes", issues: list[dict[str, Any]] | None = None):
    """Fake CLIs: codex answers the review with CALLER (written to its -o file), claude answers a check with *verdict*
    for every candidate (or, for a one-call review, with CALLER too)."""
    real_run = backend.subprocess.run

    def fake_run(argv, **kw):
        if argv[0] not in ("codex", "claude"):
            return real_run(argv, **kw)  # git archive
        if argv[1] == "features":
            return _no_shell(argv)
        cwd = Path(kw["cwd"])
        call = {"cli": argv[0], "argv": argv, "cwd": cwd, "prompt": kw["input"], "files": _files(cwd), "texts": _texts(cwd)}
        calls.append(call)  # the parts of a long change are asked at the same time: each writes to its own
        if argv[0] == "codex":
            call["settings"] = _codex_settings(kw["env"])
            for server in call["settings"].get("mcp_servers", {}).values():
                head = folder_tools.Head.of(server["args"][3:])
                call |= {"head": head, "texts": {name: _all_of(head, name) for name in folder_tools.files(head).splitlines()}}
            Path(argv[argv.index("-o") + 1]).write_text(json.dumps({"issues": issues or [CALLER]}))
            return type("Proc", (), {"stdout": "", "stderr": "", "returncode": 0})()
        n = kw["input"].count("### candidate ")
        keys = {"real": verdict, "proof": "return total(items) + 1", "severity": "major", "new": "yes", "reachable": "unknown"}
        result = {"verdicts": [{"id": k, **keys} for k in range(1, n + 1)]} if n else {"issues": [CALLER]}
        return type("Proc", (), {"stdout": json.dumps({"result": json.dumps(result)}), "stderr": "", "returncode": 0})()

    plays(monkeypatch, fake_run)
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name in ("codex", "claude") else None)
    monkeypatch.setenv("CODEX_API_KEY", "made-up")  # a login, on every machine
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_the_codex_backend_reads_the_head_with_our_tools_alone_and_has_no_shell(shop, monkeypatch):
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    one = run(shop, "--backend", "claude", "--checker", "none", "--draws", "1", "--format", "json", "--reach")
    code, out, err = run(shop, "--backend", "codex", "--checker", "none", "--draws", "1", "--format", "json", "--reach")
    assert one[0] == 0 and code == 0, err
    assert [i["path"] for i in json.loads(out)["issues"]] == ["shop/api.py"]
    plain_call, review = calls
    assert review["cli"] == "codex" and review["prompt"] == plain_call["prompt"] + folder_tools.NOTE  # the same review
    argv = review["argv"]
    assert argv[argv.index("-m") + 1] == backend.CODEX_MODEL  # the codex model by default, not the Claude one
    assert argv[argv.index("--sandbox") + 1] == "read-only"  # no writes, and no network for its commands
    assert {"--ephemeral", "--ignore-rules", "--skip-git-repo-check"} <= set(argv)
    settings = review["settings"]
    assert (settings["web_search"], settings["project_doc_max_bytes"], settings["analytics"]) == ("disabled", 0, {"enabled": False})
    off = {name for name, on in settings["features"].items() if not on}
    assert {"memories", "hooks", "apps", "plugins", "browser_use", "computer_use", "image_generation"} <= off
    assert set(backend.CODEX_HANDS) <= off
    [(name, server)] = settings["mcp_servers"].items()
    assert name == folder_tools.SERVER and server["enabled_tools"] == ["files", "search", "read"]
    assert review["head"] == folder_tools.Head(shop.path.resolve(), shop.head())  # what the tools read: the commit itself
    assert sorted(review["texts"]) == ["shop/api.py", "shop/cart.py"]
    assert review["files"] == [] and not review["cwd"].is_relative_to(shop.path)  # codex itself starts in an empty folder
    assert not Path(argv[argv.index("-o") + 1]).is_relative_to(shop.path)  # its answer is written outside the project
    assert not review["cwd"].exists()  # removed once the review has its answer


@pytest.mark.parametrize("backend_name", ["codex", "claude-agent"])
@pytest.mark.parametrize("target", ["/etc/hosts", "../../beside", "cart.py"], ids=["an absolute path", "past the top", "inside"])
def test_a_link_in_the_project_does_not_end_the_review_of_a_commit(shop, monkeypatch, target, backend_name):
    """One that leads out of the project ended it before any model was asked. The model gets the project without it."""
    (shop.path / "shop/link.py").symlink_to(target)
    shop.commit("a link")
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    code, _out, err = run(shop, "--backend", backend_name, "--draws", "1", "--checker", "none")
    assert code == 0, err
    [call] = calls
    there = call["texts"]
    assert there["shop/cart.py"] == CART_HEAD and set(there) - {"shop/link.py"} == {"shop/api.py", "shop/cart.py"}
    assert there.get("shop/link.py") == (CART_HEAD if target == "cart.py" else None)


def test_a_review_by_codex_shows_every_claim_in_the_models_order_and_builds_no_graph(shop, monkeypatch):
    calls: list[dict[str, Any]] = []
    far = {"path": "shop/api.py", "line": 1, "symbol": "", "what": "The import is odd.", "evidence": [], "fix": "", "new": False}
    _codex_and_claude(monkeypatch, calls, issues=[far, CALLER, CALLER | {"line": 99}])
    monkeypatch.setattr("code_intel.review.snapshot.build_graph", lambda *_a, **_kw: pytest.fail("a graph was built"))
    code, out, err = run(shop, "--backend", "codex", "--format", "json")
    assert code == 0, err
    data = json.loads(out)
    assert [(i["path"], i["line"], i["proof"]) for i in data["issues"]] == [
        ("shop/api.py", 5, "unranked"),
        ("shop/api.py", 99, "unranked"),
        ("shop/api.py", 1, "unranked"),
    ]
    assert [i["why"] for i in data["issues"]] == ["", "", "It was so before this change."]
    assert (data["notes"], data["pre_existing"], data["claims"], data["verdict"]) == ([], [], 3, "changes-requested")
    assert data["proof_counts"] == {"blocker": 0, "major": 0, "minor": 0, "unranked": 3}
    text = run(shop, "--backend", "codex")[1]
    assert "3 issues: 2 high, 0 medium, 1 not graded, 0 low" in text and "note       It was so before this change." in text
    assert "another run can say other things" in text and "NOTES" not in text and "MINOR" not in text
    assert text.splitlines()[0].endswith("gpt-6.3-astra via codex")  # code-intel's graph had no part in it
    markdown = run(shop, "--backend", "codex", "--format", "markdown")[1]
    assert (
        "| # | severity | where | what |" in markdown
        and "_It was so before this change._" in markdown
        and "unranked" not in markdown.split("<!--")[0]
    )


def _staged_only(repo) -> None:
    repo.write("shop/api.py", API.replace("+ 1", "+ 2"))
    repo.git("add", "-A")
    repo.write("shop/api.py", API)  # the checkout has the old text again: a review reads the files as they stand
    repo.write("shop/cart.py", CART + "\n\nMORE = 1\n")


def _edited(repo) -> None:
    repo.write("shop/api.py", API.replace("+ 1", "+ 2"))


def _new_file(repo) -> None:
    repo.write("shop/new.py", "def fresh():\n    return 1\n")


def _deleted(repo) -> None:
    (repo.path / "shop/api.py").unlink()


def _a_way_out(repo) -> None:
    _edited(repo)
    (repo.path / "out.txt").symlink_to(repo.path.parent / "elsewhere.txt")
    (repo.path.parent / "elsewhere.txt").write_text("not of this project")


@pytest.mark.parametrize("backend_name", ["codex", "claude-agent"])
@pytest.mark.parametrize(
    ("change", "asked"), [(_edited, ()), (_edited, ("HEAD~1",)), (_staged_only, ()), (_new_file, ()), (_deleted, ()), (_a_way_out, ())]
)
def test_a_model_that_opens_files_reviews_changes_that_are_not_committed_yet(shop, monkeypatch, backend_name, change, asked):
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    seen: dict[str, str] = {}
    export = backend.export_tree
    monkeypatch.setattr(backend, "export_tree", lambda repo, sha, into: _noted(export(repo, sha, into), seen))
    shop.write(".gitignore", "secret.txt\n")
    shop.write("secret.txt", "not for a model\n")
    change(shop)
    argv = ["review", *asked, "--repo", str(shop.path), "--backend", backend_name, "--checker", "none", "--format", "json"]
    result = CliRunner().invoke(cli, argv)
    assert result.exit_code == 0 and len(calls) >= 1, result.stderr
    there = {str(f.relative_to(shop.path)): f for f in shop.path.rglob("*") if f.is_file() and not f.is_symlink()}
    mine = {name: f.read_text() for name, f in there.items() if not name.startswith((".git/", ".code-intel/")) and name != "secret.txt"}
    read = seen if backend_name == "claude-agent" else calls[0]["texts"]  # Claude opens files itself, codex reads through our tools
    assert read == mine  # the files as they stand: edited and new ones, no deleted, ignored or foreign one


def _noted(tree: Path, seen: dict[str, str]) -> Path:
    seen |= {str(f.relative_to(tree)): f.read_text() for f in tree.rglob("*") if f.is_file()}
    return tree


@pytest.mark.parametrize("option", [("--fail-on", "major"), ("--reach",), ("--checker", "claude"), ("--draws", "2"), ("--rules",)])
def test_an_option_that_needs_the_graph_gives_codex_its_facts_and_grades_what_it_says(shop, monkeypatch, option):
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    out = run(shop, "--backend", "codex", *option, "--format", "json")[1]
    assert "## Code graph" in calls[0]["prompt"] and [i["proof"] for i in json.loads(out)["issues"]] == ["major"]
    assert run(shop, "--backend", "codex", *option)[1].splitlines()[0].endswith("gpt-6.3-astra via codex + code-intel")
    calls.clear()
    run(shop, "--backend", "codex", "--max-issues", "3", "--verbose")
    assert "## Code graph" not in calls[0]["prompt"] and "code-intel's facts" not in calls[0]["prompt"]


NOT_READ = {
    "cut off": '{"walk": [{"symbol": "total", "breaks": "nothing"}], "issues": [{"path": "shop/cart.py", "line": 3, "what": "An empty cart',
    "prose": "I looked at the change. The new branch looks fine to me.",
    "no list": '{"issues": "none"}',
    "no issue in the list": '{"issues": ["An empty cart gives None."]}',
    "another object": '{"error": "I cannot help with that."}',
    "nothing": "",
}
READ = {
    "an empty list": '{"walk": [], "issues": []}',
    "text round it": 'Here is the review: {"issues": []} Nothing else to say.',
    "a prompt of the user's own": '{"findings": []}',
    "a list in a fence": "Nothing found.\n```json\n[]\n```",
    "a list alone": "[]",
}


def _said_by_codex(monkeypatch, *answers: str) -> None:
    """Codex answers with *answers*, one after the other."""
    monkeypatch.setattr(backend.shutil, "which", lambda name: "/bin/codex" if name == "codex" else None)
    monkeypatch.setenv("CODEX_API_KEY", "made-up")
    left = list(answers)
    monkeypatch.setattr(backend, "pick_codex", lambda *_a, **_k: ("codex", lambda _prompt, _model: left.pop(0)))


@pytest.mark.parametrize("options", [[], ["--fail-on", "minor"], ["--format", "json"]])
@pytest.mark.parametrize("answer", NOT_READ.values(), ids=NOT_READ.keys())
def test_an_answer_that_cannot_be_read_is_no_review(shop, monkeypatch, answer, options):
    """It was read as an empty list: "No issues found", exit 0, for a change that has one."""
    _said_by_codex(monkeypatch, answer)
    code, out, err = run(shop, "--backend", "codex", *options)
    assert code == 2 and "No issues found" not in out and "no-issues" not in out, out
    assert "the model's answer cannot be read" in err and (answer[-20:] in err if answer else "it is empty" in err)


@pytest.mark.parametrize("answer", READ.values(), ids=READ.keys())
def test_an_answer_with_an_empty_list_is_a_review_that_found_nothing(shop, monkeypatch, answer):
    _said_by_codex(monkeypatch, answer)
    code, out, err = run(shop, "--backend", "codex", "--format", "json")
    assert (code, json.loads(out)["verdict"]) == (0, "no-issues"), err


@pytest.mark.parametrize("draws", [1, 2])
def test_an_answer_that_breaks_off_gives_its_finished_issues_and_is_no_complete_review(shop, monkeypatch, draws):
    """It gave none of them. Where another answer is whole, nothing is missing."""
    cut = json.dumps({"issues": [CALLER]})[:-2] + ', {"path": "shop/cart.py", "line": 3, "what": "An em'
    _said_by_codex(monkeypatch, cut, json.dumps({"issues": []}))
    code, out, err = run(shop, "--backend", "codex", "--draws", str(draws), "--format", "json")
    assert [i["path"] for i in json.loads(out)["issues"]] == ["shop/api.py"] and code == (2 if draws == 1 else 0), err
    assert ("the model's answer is cut off or broken: one point is finished and stands here, there can be more" in err) == (draws == 1)


def test_of_two_answers_the_one_that_can_be_read_is_the_review(shop, monkeypatch):
    _said_by_codex(monkeypatch, NOT_READ["cut off"], json.dumps({"issues": [CALLER]}))
    code, out, err = run(shop, "--backend", "codex", "--draws", "2", "--format", "json")
    assert code == 0 and [i["path"] for i in json.loads(out)["issues"]] == ["shop/api.py"], err
    _said_by_codex(monkeypatch, NOT_READ["cut off"], NOT_READ["prose"])
    assert run(shop, "--backend", "codex", "--draws", "2")[0] == 2


@pytest.mark.parametrize("options", [[], ["--fail-on", "error"], ["--format", "json"]])
@pytest.mark.parametrize("answer", [NOT_READ["cut off"], NOT_READ["prose"], '{"findings": "none"}', '{"findings": ["broken"]}', ""])
def test_the_older_pass_does_not_take_an_unreadable_answer_for_an_empty_one(shop, monkeypatch, answer, options):
    """The command took the error for a model that is not there, warned, and ended with 0."""
    monkeypatch.setattr(llm, "_anthropic_complete", lambda _prompt, _model: answer)
    code, out, err = run(shop, "--no-model", "--llm", "--llm-draws", "1", *options)
    assert (
        code == 2 and "This change has no review" in out and "the LLM pass failed (UnreadAnswer: the model's answer cannot be read" in err
    )


def test_the_older_pass_ends_an_answer_that_reached_its_limit_and_goes_on_without_a_key(shop, monkeypatch):
    """The docs say it: without the extra or the key the review runs, with a warning."""
    monkeypatch.setattr(llm, "_anthropic_complete", lambda _prompt, _model: '{"findings": []}')
    assert run(shop, "--no-model", "--llm", "--llm-draws", "1")[0] == 0
    for error, ends in ((backend.UnreadAnswer("the review reached its output token limit"), 2), (TypeError("no key"), 0)):
        monkeypatch.setattr(llm, "_anthropic_complete", lambda _prompt, _model, error=error: (_ for _ in ()).throw(error))
        code, _out, err = run(shop, "--no-model", "--llm", "--llm-draws", "1")
        assert code == ends and ("Error: the model review failed (the LLM pass failed" if ends else "Warning: LLM pass failed") in err


def test_a_review_tells_every_problem_that_the_model_found(shop, monkeypatch):
    """The question named ten as the most, so a change with more real problems than that lost the others without a word."""
    calls: list[dict[str, Any]] = []
    many = [ON_CHANGE | {"line": line, "what": f"Problem {n} at this line."} for n, line in enumerate([1, 2, 3, 4] * 6)]
    _codex_and_claude(monkeypatch, calls, issues=many)
    code, out, err = run(shop, "--backend", "codex", "--format", "json")
    assert code == 0, err
    assert "at most 8," in calls[0]["prompt"] and calls[0]["prompt"].count("at most") == 1  # the functions it walks, no more
    assert "List the issues worst first: high, " in calls[0]["prompt"]
    assert {i["what"] for i in json.loads(out)["issues"]} == {i["what"] for i in many}
    run(shop, "--backend", "codex", "--max-issues", "3")
    assert "List the issues worst first, at most 3: high, " in calls[1]["prompt"]  # who wants a limit sets one
    assert "until you have 3, each with" in calls[1]["prompt"]


def test_a_limit_of_no_issues_is_refused(shop):
    code, _out, err = run(shop, "--backend", "codex", "--max-issues", "0")
    assert code == 2 and "--max-issues" in err


def test_a_codex_review_is_checked_by_claude_and_never_by_codex(shop, monkeypatch):
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls, verdict="no")
    code, out, err = run(shop, "--backend", "codex", "--checker", "auto", "--format", "json")
    assert code == 0, err
    assert [c["cli"] for c in calls] == ["codex", "claude"]  # the review, then the other family's check
    check = calls[1]["argv"]
    assert check[check.index("--model") + 1] == backend.CLAUDE_MODEL and calls[1]["prompt"].count("### candidate ") == 1
    data = json.loads(out)
    assert (data["checked_by"], data["rejected"]) == (backend.CLAUDE_MODEL, 1)
    code, out, err = run(shop, "--backend", "codex", "--checker", "codex", "--draws", "1")
    assert (code, out) == (2, "") and "Error: a review by Codex is checked by the other family" in err


def test_a_codex_review_is_one_model_asked_once_unless_the_user_says_more(shop, monkeypatch):
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)

    def asked(*args: str) -> tuple[list[str], str]:
        calls.clear()
        code, out, err = run(shop, *args)
        assert code == 0, err
        return sorted(c["cli"] for c in calls), out

    models, out = asked("--backend", "codex")
    assert models == ["codex"] and "one model, asked once: another run can say other things; --checker claude has Claude check it" in out
    assert asked("--backend", "codex", "--draws", "2", "--checker", "claude")[0] == ["claude", "codex", "codex"]
    assert "did not check these issues (--checker none)" in asked("--backend", "codex", "--checker", "none", "--reach")[1]
    assert asked("--backend", "claude", "--checker", "none")[0] == ["claude", "claude"]  # as before


def test_the_codex_backend_without_the_codex_cli_is_an_error_with_what_to_do(shop, monkeypatch):
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)
    code, out, err = run(shop, "--backend", "codex")
    assert (code, out) == (2, "") and "Error: the codex backend needs the codex CLI on PATH" in err


def _machine(monkeypatch, tmp_path, *, codex: bool, claude: bool, old: bool = False) -> None:
    """A machine with these programs, each with its login."""
    here = {name for name, there in (("codex", codex), ("claude", claude)) if there}
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name in here else None)
    for name in ("ANTHROPIC_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    (home := tmp_path / "codex-home").mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "auth.json").write_text('{"tokens": {"access_token": "made-up"}}')
    monkeypatch.setattr(backend, "_hands_left", lambda _env, _cwd: ["shell_tool"] if old else [])


@pytest.mark.parametrize("source", ["api", "claude", "cli_error", "legacy"])
@pytest.mark.parametrize("prefix", ["", '{"issues": [], "findings": [], "note": "private fragment"}'])
def test_claude_refusal_is_no_review_even_after_a_complete_list(shop, monkeypatch, tmp_path, source, prefix):
    _machine(monkeypatch, tmp_path, codex=False, claude=True)
    if source in ("api", "legacy"):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up")
        monkeypatch.setattr(backend, "find_spec", lambda _: object())
        msg = SimpleNamespace(stop_reason="refusal", content=[SimpleNamespace(text=prefix)], usage=SimpleNamespace(model_dump=dict))
        stream = nullcontext(SimpleNamespace(get_final_message=lambda: msg))
        client = SimpleNamespace(get=lambda *a, **kw: {}, messages=SimpleNamespace(stream=lambda **kw: stream))
        monkeypatch.setattr(extras, "require", lambda *_: SimpleNamespace(Anthropic=lambda: nullcontext(client)))
        options = ["--no-model", "--llm", "--llm-draws", "1"] if source == "legacy" else ["--backend", "api"]
    else:
        data = {"stop_reason": "refusal", "is_error": source == "cli_error", "result": prefix}
        monkeypatch.setattr(backend, "_run", lambda *_: subprocess.CompletedProcess([], 0, json.dumps(data), ""))
        options = ["--backend", "claude"]
    code, out, err = run(shop, *options, "--checker", "none", "--draws", "1", "--format", "json")
    assert code == 2 and "This change has no review" in out and "no-issues" not in out, (out, err)
    for text in (out, err):
        assert "safety check" in text and "Claude" in text and "A second run can go through" in text
        assert "private fragment" not in text


@pytest.mark.parametrize("failure", ["turn.failed", "error"])
@pytest.mark.parametrize("recovered", [True, False])
def test_codex_terminal_stop_beats_leftover_text_unless_a_later_turn_completed(shop, monkeypatch, tmp_path, failure, recovered):
    _machine(monkeypatch, tmp_path, codex=True, claude=False)

    def play(argv, *_):
        Path(argv[argv.index("-o") + 1]).write_text('{"issues": []}')
        stop = {"type": failure, "error": {"message": FLAGGED}}
        success = {"type": "turn.completed"}
        events = [stop, success] if recovered else [success, stop]
        return subprocess.CompletedProcess(argv, int(not recovered), "\n".join(map(json.dumps, events)), "")

    monkeypatch.setattr(backend, "_run", play)
    code, out, err = run(shop, "--plain", "--backend", "codex", "--checker", "none", "--draws", "1", "--format", "json")
    if recovered:
        assert code == 0 and "no-issues" in out, (out, err)
    else:
        assert code == 2 and "This change has no review" in out and "safety check" in out, (out, err)


NEEDS_MORE = ["--fail-on", "major"]


@pytest.mark.parametrize(
    ("there", "asked", "who"),
    [
        ({"codex": True, "claude": True}, [], "codex"),
        ({"codex": True, "claude": True}, ["--max-issues", "3", "--checker", "none", "--draws", "1"], "codex"),
        ({"codex": True, "claude": True}, NEEDS_MORE, "claude"),  # it goes by the proof, which needs the graph: as before
        ({"codex": True, "claude": True}, ["--fail-on", "high"], "codex"),  # every review says how severe an issue is
        ({"codex": True, "claude": True}, ["--draws", "2"], "claude"),
        ({"codex": True, "claude": True}, ["--model", "claude-sonnet-5-6"], "claude"),
        ({"codex": True, "claude": True}, ["--backend", "claude"], "claude"),
        ({"codex": True, "claude": False}, NEEDS_MORE, "codex"),
        ({"codex": True, "claude": True}, ["--checker", "claude"], "codex"),  # what the review itself advises
        ({"codex": True, "claude": True}, ["--checker", "codex"], "claude"),
        ({"codex": False, "claude": True}, [], "claude"),
        ({"codex": True, "claude": True, "old": True}, [], "claude"),  # it cannot give up its shell
    ],
)
def test_without_a_backend_a_review_goes_to_codex_where_the_user_is_logged_in(shop, monkeypatch, tmp_path, there, asked, who):
    calls: list[dict[str, object]] = []
    _codex_and_claude(monkeypatch, calls)
    _machine(monkeypatch, tmp_path, **there)
    code, _out, err = run(shop, *asked)
    assert code in (0, 1), err
    assert calls[0]["cli"] == who
    said = next(line for line in err.splitlines() if " reads this change, at " in line)
    assert said.startswith(f"Note: {backend.CODEX_MODEL if who == 'codex' else asked[-1] if '--model' in asked else backend.CLAUDE_MODEL} ")
    assert ("at OpenAI, through your codex" in said) == any(c["cli"] == "codex" for c in calls)  # also when it only checks
    assert ("Anthropic" in said) == any(c["cli"] == "claude" for c in calls)


@pytest.mark.parametrize(
    ("claude", "key", "advice"),
    [
        (True, "", " With --backend claude --checker none only Claude gets it."),
        (False, "made-up", " With --backend api --checker none only Claude gets it."),
        (True, "made-up", " With --backend api --checker none only Claude gets it."),  # what a review took before
        (False, "", ""),
    ],
)
def test_the_way_to_keep_a_change_with_claude_is_one_that_works_here(monkeypatch, tmp_path, claude, key, advice):
    _machine(monkeypatch, tmp_path, codex=True, claude=claude)
    monkeypatch.setattr(backend, "find_spec", lambda _name: object())
    if key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    assert backend.who_reads("codex", "m", "none") == f"m reads this change, at OpenAI, through your codex.{advice}"
    if advice:
        assert backend.who_reads("auto", "m", "auto").endswith(advice)
        backend.ready(advice.split()[2])


@pytest.mark.parametrize(
    ("codex", "asked", "line"),
    [
        (False, [], "claude-opus-5-5 checks what it says, at models.example.org"),
        (True, [], "gpt-6.3-astra checks what it says, at OpenAI, through your codex; claude-opus-5-5 does where that fails, at models"),
        (False, ["--checker", "none"], "at Anthropic, or the service that your claude command is set up for."),
    ],
)
def test_the_line_names_whoever_checks_where_the_other_family_is_missing_or_fails(shop, monkeypatch, tmp_path, codex, asked, line):
    calls: list[dict[str, object]] = []
    _codex_and_claude(monkeypatch, calls)
    run_cli = backend.subprocess.run

    def codex_fails(argv, **kw):
        if argv[0] == "codex" and argv[1] != "features":
            calls.append({"cli": "codex"})
            raise OSError("no connection")
        return run_cli(argv, **kw)

    def api(_prompt, model):
        calls.append({"cli": f"{model} at the address"})
        return '{"verdicts": []}'

    plays(monkeypatch, codex_fails)
    monkeypatch.setattr(backend, "api_complete", api)
    monkeypatch.setattr(backend, "find_spec", lambda _name: object())
    _machine(monkeypatch, tmp_path, codex=codex, claude=True)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://models.example.org")
    code, _out, err = run(shop, "--backend", "claude", "--model", "claude-sonnet-5-6", *asked)
    assert code in (0, 1), err
    said = next(at for at in err.splitlines() if " reads this change, at " in at)
    assert said.startswith("Note: claude-sonnet-5-6 reads this change, at Anthropic") and line in said
    assert ("models.example.org" in said) == any(c["cli"] == "claude-opus-5-5 at the address" for c in calls)
    assert ("OpenAI" in said) == ({"cli": "codex"} in calls)


def test_a_codex_that_does_not_say_what_it_can_is_named_but_not_chosen(monkeypatch, tmp_path):
    _machine(monkeypatch, tmp_path, codex=True, claude=True)

    def silent(_env, _cwd):
        raise backend.subprocess.TimeoutExpired("codex", 60)

    monkeypatch.setattr(backend, "_hands_left", silent)
    assert backend.first_choice(alone=True) == "auto"
    assert "checks what it says, at OpenAI" in backend.who_reads("auto", "m", "auto")  # the check may still reach it


def test_the_setting_for_the_accounts_data_is_neither_the_models_place_nor_a_login(monkeypatch, tmp_path):
    _machine(monkeypatch, tmp_path, codex=True, claude=True)
    home = tmp_path / "codex-home"
    (home / "config.toml").write_text('chatgpt_base_url = "https://account.example.org/backend-api"\n')
    said = backend.who_reads("codex", "m", "none")
    assert said.startswith("m reads this change, at OpenAI, through your codex.") and "account.example.org" not in said
    assert backend.first_choice(alone=True) == "codex"
    (home / "auth.json").unlink()
    assert backend.first_choice(alone=True) == "auto"


@pytest.mark.parametrize(
    ("address", "named"),
    [
        ("https://me:{}@models.example.org/v1", " (models.example.org)"),
        ("models.example.org:80/v1", " (models.example.org)"),
        ("http://[bad", ""),
    ],
)
def test_the_line_names_a_service_of_the_users_own_by_its_host_alone(monkeypatch, tmp_path, address, named):
    word = uuid4().hex
    address = address.replace("{}", word)
    _machine(monkeypatch, tmp_path, codex=True, claude=False)
    monkeypatch.setenv("OPENAI_BASE_URL", address)
    assert backend.who_reads("codex", "m", "none").startswith("m reads this change, at OpenAI, through your codex")
    (tmp_path / "codex-home" / "config.toml").write_text(f'openai_base_url = "{address}"\n')
    said = backend.who_reads("codex", "m", "none", also="another")
    assert (
        f"at the service in your Codex config{named}; another reads it too, at Anthropic" in said
        and word not in said
        and "OpenAI" not in said
    )
    monkeypatch.setenv("ANTHROPIC_BASE_URL", address)
    said = backend.who_reads("api", "m", "none")
    assert word not in said and ("at models.example.org, as ANTHROPIC_BASE_URL says" in said) == bool(named)


@pytest.mark.parametrize(
    ("codex", "asked", "why"),
    [
        (False, ["--checker", "codex"], "the codex checker needs the codex CLI"),
        (False, ["--checker", "claude"], "a review by Claude is checked by the other family"),
        (True, ["--backend", "claude", "--checker", "claude"], "a review by Claude is checked by the other family"),
        (True, ["--model", "claude-sonnet-5-6", "--checker", "claude"], "a review by Claude is checked by the other family"),
        (True, ["--backend", "claude", "--units", "--units-only", "--checker", "claude"], "a review by Claude is checked"),
    ],
)
def test_a_checker_that_cannot_check_this_review_is_refused_before_anything_is_sent(shop, monkeypatch, tmp_path, codex, asked, why):
    calls: list[dict[str, object]] = []
    _codex_and_claude(monkeypatch, calls)
    _machine(monkeypatch, tmp_path, codex=codex, claude=True)
    code, out, err = run(shop, *asked)
    assert (code, out, calls) == (2, "", []) and why in err and "reads this change" not in err


NOTES = "def old(x):\n    return x\n\n\ndef keep(x):\n    return old(x)\n"


def _an_open_edit(repo):
    (repo.path / "shop/notes.py").write_text(NOTES.replace("return x\n", "return x + 1\n", 1))


def _a_staged_edit(repo):
    _an_open_edit(repo)
    repo.git("add", "-A")


def _a_new_file(repo):
    (repo.path / "shop/fresh file.py").write_text("def fresh(x):\n    return x + 1\n")
    (repo.path / "secret.txt").write_text("nobody else may read this\n")  # git ignores it


def _an_edit_and_a_new_file(repo):
    _an_open_edit(repo)
    _a_new_file(repo)


def _an_edit_beside_a_file_nobody_may_read(repo):
    _an_open_edit(repo)
    (repo.path / "key.pem").write_text("not for you\n")
    (repo.path / "key.pem").chmod(0)
    if os.access(repo.path / "key.pem", os.R_OK):
        pytest.skip("this user may read every file")


def _an_edit_beside_new_links(repo):
    _an_open_edit(repo)
    (repo.path.parent / "my own diary.txt").write_text("nobody else may read this\n")
    (repo.path / "out.txt").symlink_to(repo.path.parent / "my own diary.txt")
    (repo.path / "secret.txt").write_text("nobody else may read this\n")
    (repo.path / "in.txt").symlink_to("secret.txt")  # git ignores where it leads


LONG = 200_000


def _an_edit_beside_a_long_new_file(repo):
    _an_open_edit(repo)
    (repo.path / "a data.csv").write_text("1,2,3\n" * LONG)


def _an_edit_beside_hidden_changes(repo):
    _an_open_edit(repo)
    for path, how in (("pyproject.toml", "--skip-worktree"), ("shop/__init__.py", "--assume-unchanged")):
        repo.git("update-index", how, path)
        (repo.path / path).write_text("# nobody else may read this\n")


def _a_deleted_file(repo):
    (repo.path / "shop/notes.py").unlink()


def _committed(repo):
    _an_open_edit(repo)
    repo.commit("edit")


#: What was done in the folder -> the range on the command line, what the question must show, what the model's folder must hold (None:
#: what it must not). The command without a range is the one that people type first.
FOLDERS = {
    "an open edit": (_an_open_edit, [], "+    return x + 1", {"shop/notes.py": "return x + 1"}),
    "an edit that is staged": (_a_staged_edit, [], "+    return x + 1", {"shop/notes.py": "return x + 1"}),
    "a new file alone": (_a_new_file, [], "+def fresh(x):", {"shop/fresh file.py": "def fresh", "secret.txt": None}),
    "an edit and a new file": (_an_edit_and_a_new_file, [], "+def fresh(x):", {"shop/notes.py": "x + 1", "secret.txt": None}),
    "an edit beside a file nobody may read": (
        _an_edit_beside_a_file_nobody_may_read,
        [],
        "+    return x + 1",
        {"shop/notes.py": "x + 1", "key.pem": None},
    ),
    "an edit beside new links that lead out or to an ignored file": (
        _an_edit_beside_new_links,
        [],
        "+    return x + 1",
        {"shop/notes.py": "x + 1", "out.txt": None, "in.txt": None, "secret.txt": None},
    ),
    "an edit beside a long new file": (
        _an_edit_beside_a_long_new_file,
        [],
        "+    return x + 1",
        {"shop/notes.py": "x + 1", "a data.csv": "1,2,3"},
    ),
    "an edit beside changes that are hidden from git": (
        _an_edit_beside_hidden_changes,
        [],
        "+    return x + 1",
        {"shop/notes.py": "x + 1", "pyproject.toml": 'name = "notes"', "shop/__init__.py": ""},
    ),
    "a deleted file": (_a_deleted_file, [], "-def keep(x):", {"shop/notes.py": None, "shop/__init__.py": ""}),
    "against an older commit": (_an_edit_and_a_new_file, ["HEAD~1"], "+def fresh(x):", {"shop/notes.py": "x + 1", "secret.txt": None}),
    "a range of commits": (_committed, ["HEAD~1..HEAD"], "+    return x + 1", {"shop/notes.py": "return x + 1"}),
}


@pytest.fixture(scope="module")
def notes_template(git_template):
    repo = git_template("notes")
    repo.write("pyproject.toml", '[project]\nname = "notes"\nversion = "0.1"\n')
    repo.write(".gitignore", "secret.txt\n")
    repo.commit("start")
    repo.write("shop/__init__.py", "")
    repo.write("shop/notes.py", NOTES)
    repo.commit("notes")
    return repo


@pytest.mark.parametrize("backend_name", ["codex", "claude", "claude-agent"])
@pytest.mark.parametrize("linked", [False, True], ids=["repository", "worktree of git"])
@pytest.mark.parametrize("folder", FOLDERS)
def test_the_plain_command_reviews_the_folder_as_it_is(git_repo, notes_template, monkeypatch, tmp_path, folder, linked, backend_name):
    done, spec, shown, held = FOLDERS[folder]
    repo = git_repo(notes_template)
    if linked:
        repo.git("worktree", "add", "-q", str(tmp_path / "linked"))
        repo = type(repo)(tmp_path / "linked")
    done(repo)
    before = repo.git("status", "--porcelain")
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    _machine(monkeypatch, tmp_path, codex=backend_name == "codex", claude=True)
    how = [] if backend_name == "codex" else ["--backend", backend_name, "--draws", "1", "--checker", "none"]
    res = CliRunner().invoke(cli, ["review", *spec, "--repo", str(repo.path), "--no-cache", *how])
    assert res.exit_code == 0, res.stderr
    (call,) = [c for c in calls if f"\n{shown}" in c["prompt"]]  # a long change is read in parts: the edit is in the diff of one
    long = "a data.csv" in held
    assert (len(calls) > 1) == long and (not long or sum(c["prompt"].count("\n+1,2,3") for c in calls) == LONG)
    for c in calls:
        assert c["cli"] == backend_name.partition("-")[0]
        assert not any(word in c["prompt"] for word in ("nobody else may read this", "my own diary", "secret.txt"))
        assert not any("nobody else may read this" in text for text in c["texts"].values())
    if backend_name != "claude":  # it reads the folder, too
        there = call["texts"]
        assert {path: path in there and (text is None or text in there[path]) for path, text in held.items()} == {
            path: text is not None for path, text in held.items()
        }
    assert repo.git("status", "--porcelain") == before  # nothing of the user's is touched, the index neither


@pytest.mark.parametrize("how", [["--backend", "codex"], ["--backend", "claude", "--draws", "1", "--checker", "none"], ["--no-model"]])
@pytest.mark.parametrize("linked", [False, True], ids=["repository", "worktree of git"])
def test_typed_in_a_folder_of_the_repository_it_reviews_the_whole_change(git_repo, monkeypatch, tmp_path, linked, how):
    repo = git_repo("notes")
    repo.write("shop/deep/__init__.py", "")
    repo.write("shop/notes.py", NOTES)
    repo.write("top.py", "x = 1\n")
    repo.commit("notes")
    if linked:
        repo.git("worktree", "add", "-q", str(tmp_path / "linked"))
        repo = type(repo)(tmp_path / "linked")
    _an_open_edit(repo)
    repo.write("top.py", "x = 2\n")  # beside the folder it is typed in
    calls: list[dict[str, object]] = []
    _codex_and_claude(monkeypatch, calls)
    _machine(monkeypatch, tmp_path, codex=True, claude=True)

    def typed(folder: str) -> tuple[int, dict[str, object], list[str]]:
        calls.clear()
        monkeypatch.chdir(repo.path / folder)
        res = CliRunner().invoke(cli, ["review", *how, "--format", "json"])
        data = json.loads(res.stdout)
        return res.exit_code, {k: data.get(k) for k in ("issues", "counts", "findings", "files")}, [str(c["prompt"]) for c in calls]

    at_the_top = typed(".")
    assert typed("shop") == typed("shop/deep") == at_the_top
    assert "--no-model" in how or "+x = 2" in at_the_top[2][0]
    assert not (repo.path / "shop/.code-intel").exists() and not (repo.path / "shop/deep/.code-intel").exists()


@pytest.mark.parametrize("linked", [False, True], ids=["repository", "worktree of git"])
def test_a_commit_hook_that_goes_into_a_folder_first_reviews_the_whole_change(git_repo, tmp_path, linked):
    """git gives a hook in a worktree ``GIT_DIR``, and with that it takes the folder one stands in for the top."""
    repo = git_repo("notes")
    repo.write("shop/__init__.py", "")
    repo.write("shop/price.py", "def price(x):\n    return x\n")
    repo.write("app.py", "from shop.price import price\n\n\ndef use(x):\n    return price(x)\n")
    repo.commit("notes")
    said = tmp_path / "said.json"
    hook = repo.path / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        f"#!/bin/sh\ncd shop && '{sys.executable}' -P -m code_intel.cli review --no-model --no-cache --format json --out '{said}'\n"
    )
    hook.chmod(0o755)
    if linked:
        repo.git("worktree", "add", "-q", str(tmp_path / "linked"))
        repo = type(repo)(tmp_path / "linked")
    repo.write("shop/price.py", "def price(x, y):\n    return x + y\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "-m", "the call in app.py now lacks an argument")
    found = json.loads(said.read_text())["findings"]
    assert [f["rule"] for f in found if any(e["path"] == "app.py" for e in f["evidence"])] == ["broken-call"]


@pytest.mark.parametrize("command", [["review", "--no-model"], ["review-context"]])
def test_a_folder_that_is_in_no_repository_is_told_in_gits_words(tmp_path, command):
    for folder, why in ((tmp_path, "not a git repository"), (tmp_path / "gone", "there is no such folder")):
        res = CliRunner().invoke(cli, [*command, "--repo", str(folder)])
        assert (res.exit_code, res.stdout) == (2, "") and res.stderr.startswith(f"Error: {folder}: {why}")


def test_new_files_stand_in_the_change_as_git_would_write_them(git_repo):
    repo = git_repo("notes")
    repo.write("notes.py", NOTES)
    repo.commit("notes")
    repo.write("notes.py", NOTES.replace("return x\n", "return x + 1\n", 1))
    files = {"a b.py": b"one\ntwo\n", "no end.py": b"one\ntwo", "crlf.txt": b"one\r\ntwo\r\n", "empty.py": b"", "bin.dat": b"\0\1" * 9,
             "f\u00fcr \"dich\"\t.txt": b"\xff caf\xc3\xa9\n", "-dash.py": b"1\n", ":(top)x.py": b"2\n"}  # fmt: skip
    for name, data in files.items():
        (repo.path / name).write_bytes(data)
    mine = llm.diff_text(repo.path, repo.head(), snapshot.WORKTREE)
    assert mine.startswith(repo.git("diff", "-U3", "HEAD") + "\n")  # what git holds comes first, as git says it
    repo.git("add", "-A")
    told = str(snapshot.git(repo.path, "diff", "-U3", "HEAD"))

    def parts(text):
        return {re.sub(r"(?m)^index .*\n", "", part) for part in re.split(r"(?m)^(?=diff --git )", text) if part}

    assert parts(mine) == parts(told)


def test_the_question_needs_no_write_to_the_repository(git_repo):
    repo = git_repo("notes")
    repo.write("notes.py", "x = 1\n")
    repo.commit("notes")
    repo.write("notes.py", "x = 2\n")  # in the second of the commit and of the same length
    repo.write("fresh.py", "y = 1\n")
    folders = [p for p in (repo.path / ".git").rglob("*") if p.is_dir()] + [repo.path / ".git"]
    for folder in folders:
        folder.chmod(0o555)
    try:
        text = llm.diff_text(repo.path, repo.head(), snapshot.WORKTREE)
    finally:
        for folder in reversed(folders):
            folder.chmod(0o755)
    assert "+x = 2" in text and "+y = 1" in text


def test_a_file_that_goes_away_while_the_review_starts_stops_nothing(git_repo, monkeypatch, tmp_path):
    """As the files that an editor keeps beside the one it has open."""
    repo = git_repo("notes")
    repo.write("notes.py", NOTES)
    repo.commit("notes")
    repo.write("notes.py", NOTES.replace("return x\n", "return x + 1\n", 1))
    repo.write("fresh.py", "def fresh():\n    return 1\n")
    listed = snapshot.tracked_worktree(repo.path), linemap.new_files(repo.path)
    monkeypatch.setattr(snapshot, "tracked_worktree", lambda _repo: [*listed[0], ".notes.py.swp"])
    monkeypatch.setattr(llm, "new_files", lambda _repo: [*listed[1], ".notes.py.swp"])
    assert "+def fresh():" in llm.diff_text(repo.path, repo.head(), snapshot.WORKTREE)
    assert _files(backend.export_tree(repo.path, snapshot.WORKTREE, tmp_path / "out")) == ["fresh.py", "notes.py"]


@pytest.mark.parametrize("backend_name", ["codex", "claude"])
def test_the_plain_command_asks_no_model_where_nothing_changed(git_repo, monkeypatch, tmp_path, backend_name):
    repo = git_repo("notes")
    repo.write("notes.py", NOTES)
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    _machine(monkeypatch, tmp_path, codex=backend_name == "codex", claude=True)
    argv = ["review", "--repo", str(repo.path), "--no-cache"]
    res = CliRunner().invoke(cli, argv)
    assert (res.exit_code, calls) == (2, []) and "no commit yet" in res.stderr
    repo.commit("the only one")
    res = CliRunner().invoke(cli, argv)
    assert (res.exit_code, calls) == (0, []) and "no changes" in res.output


def test_a_model_named_without_a_backend_never_takes_the_change_to_codex(shop, monkeypatch, tmp_path):
    calls: list[dict[str, object]] = []
    _codex_and_claude(monkeypatch, calls)
    _machine(monkeypatch, tmp_path, codex=True, claude=False)
    code, out, err = run(shop, "--model", "claude-sonnet-5-6")
    assert (code, out, calls) == (2, "", []) and "--model without --backend is a Claude model" in err


def test_codex_is_not_taken_by_itself_where_it_is_to_run_commands(shop, monkeypatch, tmp_path):
    calls: list[dict[str, object]] = []
    _codex_and_claude(monkeypatch, calls)
    _machine(monkeypatch, tmp_path, codex=True, claude=True)
    monkeypatch.setenv(backend.EXEC_ENV, str(tmp_path))
    assert run(shop, "--checker", "none")[0] == 0 and {c["cli"] for c in calls} == {"claude"}


def test_with_no_model_at_all_every_way_to_get_one_is_named(shop, monkeypatch, tmp_path):
    _machine(monkeypatch, tmp_path, codex=False, claude=False)
    code, out, err = run(shop)
    assert (code, out) == (2, "") and all(way in err for way in ("codex login", "ANTHROPIC_API_KEY", "claude CLI", "--no-model"))
    assert "reads this change" not in err


def test_a_codex_without_a_login_is_told_what_to_do_before_anything_is_built_or_sent(shop, tmp_path, monkeypatch):
    for name in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr("code_intel.review.engine.review", lambda *_a, **_kw: pytest.fail("built before it was said"))
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("OPENAI_API_KEY", "made-up")  # codex exec does not send this one
    code, out, err = run(shop, "--backend", "codex")
    assert (code, out) == (2, "") and "Error: codex has no login that a review can use: run `codex login`" in err
    for key in ("model_provider", "openai_base_url"):  # a service of the user's own may need no login
        (home / "config.toml").write_text(f'{key} = "mine"\n')
        backend.ready("codex")
    (home / "config.toml").unlink()
    with monkeypatch.context() as with_key:
        with_key.setenv("CODEX_API_KEY", "made-up")
        backend.ready("codex")
    for blank in ("", "{}", '{"OPENAI_API_KEY": null, "tokens": null}'):  # a file that is there, and no login in it
        (home / "auth.json").write_text(blank)
        with pytest.raises(backend.NoBackend, match="codex has no login"):
            backend.ready("codex")
    (home / "auth.json").write_text('{"OPENAI_API_KEY": null, "tokens": {"access_token": "made-up"}}')
    backend.ready("codex")


def test_a_review_by_a_codex_with_a_shell_first_says_what_it_can_do_on_this_machine(shop, monkeypatch):
    monkeypatch.setattr(backend.shutil, "which", lambda _name: None)  # so no review runs: the line comes before it
    said = "Note: codex runs commands on this machine and can see your tokens: use it only on changes you trust"
    monkeypatch.delenv(backend.EXEC_ENV, raising=False)
    assert said not in run(shop, "--backend", "codex")[2]
    monkeypatch.setenv(backend.EXEC_ENV, "envs/row/bin")
    assert run(shop, "--backend", "codex")[2].splitlines()[0] == said
    for asked in (("--backend", "codex", "--no-model"), ("--backend", "claude")):
        assert said not in run(shop, *asked)[2]


TEMPLATE = 'Review {base}..{head}. Answer as ```json\n{"findings": [{"file": "", "start_line": 0, "title": ""}]}```\n{diff}'


def test_a_prompt_file_is_filled_and_sent_as_it_is_with_the_evidence_block_after_it(shop, monkeypatch, tmp_path):
    from code_intel.review.llm import fill_template

    filled = fill_template("{x} {base} {{json}}", diff="D", evidence="", base="b1", head="h1")
    assert filled == "{x} b1 {{json}}"  # only code-intel's names are filled; other braces stay
    assert fill_template("A", diff="", evidence="EV", base="", head="") == "A\n\nEV\n"  # no {evidence}: the block follows
    # code-intel's review_context answer: where {review_context} is, else before the text
    assert fill_template("A {review_context}", diff="", evidence="", base="", head="", review_context="RC") == "A RC"
    assert fill_template("A", diff="", evidence="", base="", head="", review_context="RC") == "RC\n\nA"
    # one pass over the template: code put in keeps its own braces, never filled by a later name
    code = 'log(f"deploy {head} from {base}: {diff}")'
    filled = fill_template("Review {review_context}\n{diff}", diff=code, evidence="", base="B1", head="H1", review_context=code)
    assert filled == f"Review {code}\n{code}"
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    real_run = backend.subprocess.run

    def findings_answer(argv, **kw):  # a findings list in a fenced block, as a prompt of one's own may ask
        if argv[0] != "codex":
            return real_run(argv, **kw)
        if argv[1] == "features":
            return _no_shell(argv)
        calls.append({"prompt": kw["input"]})
        row = {"file": "shop/api.py", "start_line": 5, "title": "checkout adds 1 to None", "body": "total() can return None"}
        Path(argv[argv.index("-o") + 1]).write_text("Found one.\n```json\n" + json.dumps([row]) + "\n```")
        return type("Proc", (), {"stdout": "", "stderr": "", "returncode": 0})()

    plays(monkeypatch, findings_answer)
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text(TEMPLATE)
    args = ("--backend", "codex", "--checker", "none", "--draws", "1", "--format", "json", "--prompt-file", str(prompt_file))
    code, out, err = run(shop, *args)
    assert code == 0, err
    sent = calls[-1]["prompt"]
    assert sent.startswith("## CODE-INTEL FLAGS: ")  # code-intel's review_context answer, before one's own prompt
    assert (
        f"\n\nReview {shop.git('rev-parse', 'HEAD~1').strip()}..{shop.git('rev-parse', 'HEAD').strip()}. Answer as ```json\n"
        + '{"findings": [{"file"'
    ) in sent
    assert "+        return None" in sent and "CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE" in sent  # diff, then evidence
    assert folder_tools.NOTE not in sent  # one's own prompt goes as it is
    data = json.loads(out)
    assert [(i["path"], i["line"]) for i in data["issues"]] == [("shop/api.py", 5)]
    assert data["issues"][0]["what"].startswith("checkout adds 1 to None. total() can return None")
    assert data["stats"]["model_prompt"]["sha256"] == hashlib.sha256(sent.encode()).hexdigest()


def test_every_prompt_with_code_intel_carries_its_review_context_above_the_diff_and_the_control_none(shop, monkeypatch):
    from code_intel.review import engine, llm

    sent: list[str] = []

    def complete(prompt: str, _model: str) -> str:
        sent.append(prompt)
        return '{"issues": []}'

    report = engine.review(shop.path, "HEAD~1..HEAD")
    llm.issues_pass(shop.path, report, complete, draws=2)
    block, flags = llm.review_context_block(report)
    assert flags >= 1 and len(sent) == 2 and all(block.rstrip() in p for p in sent)  # every draw, not left to a tool
    assert all(p.index("## CODE-INTEL FLAGS: ") < p.index("## Diff") for p in sent)  # up front, above the diff
    ctx = report.stats["code_intel_context"]
    assert ctx == {"injected": True, "plain": False, "flags": flags, "chars": len(block), "sha256": ctx["sha256"]}
    assert ctx["sha256"] == hashlib.sha256(block.encode()).hexdigest()
    plain = engine.review(shop.path, "HEAD~1..HEAD", graphs=False)
    sent.clear()
    llm.issues_pass(shop.path, plain, complete, facts=False)
    assert "CODE-INTEL FLAGS" not in sent[0] and plain.stats["code_intel_context"]["injected"] is False

    def broken(_report: object, **_kw: object) -> dict:
        raise RuntimeError("no context")

    monkeypatch.setattr("code_intel.review.review_context.build", broken)
    with pytest.raises(RuntimeError):  # never a prompt without it: the review stops, loudly
        llm.issues_pass(shop.path, engine.review(shop.path, "HEAD~1..HEAD"), complete)


def test_a_prompt_file_keeps_the_code_the_diff_does_not_show(shop, monkeypatch, tmp_path):
    from code_intel.review.llm import fill_template

    assert fill_template("T {reach}", diff="", evidence="EV", base="", head="", reach="R") == "T R\n\nEV\n"
    assert fill_template("T", diff="", evidence="EV", base="", head="", reach="R") == "T\n\nEV\n\nR\n"  # evidence, then reach
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls)
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Review this change.\n{diff}")
    code, _, err = run(shop, "--backend", "codex", "--checker", "none", "--draws", "1", "--prompt-file", str(prompt_file))
    assert code == 0, err
    sent = calls[-1]["prompt"]
    evidence, reach = sent.index("CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE"), sent.index("Code outside the diff, nearest first")
    assert evidence < reach and "return total(items) + 1" in sent[reach:]  # the caller one hop up, with its code


def test_every_report_keeps_the_models_claims_before_grounding_with_what_grounding_did(shop, model):
    far = {"path": "shop/api.py", "line": 1, "symbol": "", "what": "The import of total is unused.", "evidence": [], "fix": ""}
    model["issues"] = [CALLER, far]
    data = json.loads(run(shop, "--format", "json", "--draws", "1")[1])
    pre = data["stats"]["pre_gate_issues"]
    assert [(p["path"], p["line"], p["what"]) for p in pre] == [("shop/api.py", 5, CALLER["what"]), ("shop/api.py", 1, far["what"])]
    assert pre[0]["gate"] == "kept" and pre[1]["gate"].startswith("not grounded: line 1 of shop/api.py is not in the change")
    assert [i["line"] for i in data["issues"]] == [5]  # the review keeps only what grounding placed


def test_the_prompt_says_to_use_code_intel_and_an_uncited_claim_outside_the_change_is_unverified(shop, model):
    from code_intel.review.llm import USE_CODE_INTEL

    bare = CALLER | {"evidence": []}  # about api.py, outside the change, citing nothing
    flagged = CALLER | {"line": 4, "evidence": [{"kind": "caller", "path": "shop/api.py", "line": 4, "fact": ""}]}
    model["issues"] = [bare]
    data = json.loads(run(shop, "--format", "json", "--draws", "1", "--checker", "none")[1])
    assert USE_CODE_INTEL.strip() in model["prompts"][-1]  # step 1 and step 2, in every prompt with code-intel
    assert "UNVERIFIED: a claim outside the change that cites no code-intel result" in data["issues"][0]["why"]
    model["issues"] = [CALLER]  # cites the caller code-intel lists (a fact near the change)
    data = json.loads(run(shop, "--format", "json", "--draws", "1", "--checker", "none")[1])
    assert "UNVERIFIED" not in data["issues"][0]["why"]
    from code_intel.review.engine import review

    flag_id = next(f.id for f in review(shop.path, "HEAD~1..HEAD").findings if f.rule == "contract-change")
    model["issues"] = [flagged | {"evidence": [{"kind": "diff", "path": "shop/api.py", "line": 4, "fact": flag_id}]}]
    data = json.loads(run(shop, "--format", "json", "--draws", "1", "--checker", "none")[1])  # a flag's id cites code-intel
    assert "code-intel flag contract-change" in json.dumps(data["issues"][0]) and "UNVERIFIED" not in data["issues"][0]["why"]
    run(shop, "--plain", "--draws", "1", "--checker", "none")
    assert USE_CODE_INTEL.strip() not in model["prompts"][-1]  # the plain control has no code-intel to use


def test_a_site_a_code_intel_tool_returned_counts_as_a_citation(shop):
    from code_intel.review.engine import review
    from code_intel.review.issues import Facts, tool_sites

    draws = [["shop/api.py:4", "shop/x.py:1-9", "no-line", 3], "not a draw", ["shop/api.py:7-8"]]
    assert tool_sites(draws) == {"shop/api.py": [(4, 4), (7, 8)], "shop/x.py": [(1, 9)]}
    report = review(shop.path, "HEAD~1..HEAD")
    report.stats["graph_tool_sites"] = [["shop/other.py:2-6"]]  # a block of code one --graph-tools call returned
    facts = Facts(report.context, report)
    assert facts.cite({"kind": "diff", "path": "shop/other.py", "line": 5}).fact == "code-intel tool result shop/other.py:2-6"
    assert facts.cite({"kind": "diff", "path": "shop/other.py", "line": 9}).fact == ""  # outside what it returned


def test_with_the_graph_tools_the_prompt_leaves_the_steps_to_their_note(shop):
    from code_intel.review.engine import review
    from code_intel.review.llm import USE_CODE_INTEL, issues_pass

    report = review(shop.path, "HEAD~1..HEAD")
    prompts: list[str] = []

    def complete(prompt: str, _model: str) -> str:
        prompts.append(prompt)
        return '{"issues": []}'

    for template in (None, "Review this change.\n{diff}\n{evidence}"):
        for tools in (False, True):
            issues_pass(shop.path, report, complete, template=template, graph_tools=tools)
            assert (USE_CODE_INTEL.strip() in prompts[-1]) is not tools  # one set of steps: the graph tools' note has them


def test_a_claim_about_deleted_code_is_placed_by_the_bases_line_numbers(git_repo):
    from code_intel.review.engine import review
    from code_intel.review.issues import ground

    repo = git_repo("shim")
    core = "import io\n\ntry:\n    any = any\nexcept NameError:\n    def any(vals):\n        return bool([v for v in vals if v])\n\n\ndef reader(rows):\n    return io, rows\n\n\n\n\n\n\ndef other():\n    return 1\n"
    for path, text in {"pkg/__init__.py": "", "pkg/core.py": core, "pkg/basic.py": "from .core import io, any\n"}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write(
        "pkg/core.py",
        core.replace("try:\n    any = any\nexcept NameError:\n    def any(vals):\n        return bool([v for v in vals if v])\n\n\n", ""),
    )
    repo.commit("drop the any shim")
    report = review(repo.path, "HEAD~1..HEAD")
    claims = [
        {"path": "pkg/core.py", "line": 4, "what": "Removing the module-level any breaks basic.py's import.", "evidence": []},
        {"path": "pkg/core.py", "line": 11, "what": "The any fallback's removal leaves importers without it.", "evidence": []},
        {"path": "pkg/core.py", "line": 12, "what": "Something unrelated in the head's line twelve.", "evidence": []},
        {"path": "pkg/core.py", "line": 5, "what": "The reader returns a tuple.", "evidence": []},  # a deleted line's number
    ]
    trail: list[dict[str, Any]] = []
    kept, notes, _ = ground(claims, report, trail)
    assert [(i.line, i.side) for i in kept] == [(4, "LEFT"), (11, "LEFT")]  # a removed line; near ones, naming `any`
    assert "naming `any`" in trail[1]["reason"]
    assert [v["kept"] for v in trail] == [True, True, False, False] and "base side" in trail[0]["reason"]  # names nothing deleted
    assert kept[0].to_dict()["side"] == "LEFT" and "side" not in kept[0].__class__("minor", "p", 1, "w").to_dict()


def test_a_word_of_a_deleted_comment_or_docstring_does_not_place_a_claim():
    from code_intel.review.verify import code_names

    deleted = ["# compat: any() is a built-in function only from 2.5", "try:", "    any = any", 'msg = "column name"']
    assert code_names(deleted) == {"any", "msg"}  # not "compat", "function", "column": prose names ordinary words
    doc = ["class Table(dict):", '    """A table: one list per column."""', "    def __init__(self):", "        self.rows = []  # rows"]
    assert code_names(doc) == {"Table", "dict", "__init__", "rows"}


def test_a_claim_on_code_a_generators_flag_showed_is_placed_and_its_id_cites_code_intel(git_repo, monkeypatch):
    from code_intel.review import review_context
    from code_intel.review.engine import review
    from code_intel.review.issues import ground

    repo = git_repo("gen")
    far = "def far_away():\n    x = 1\n    y = 2\n    return x + y\n"
    for path, text in {"pkg/__init__.py": "", "pkg/core.py": "def f():\n    return 1\n", "pkg/far.py": far}.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/core.py", "def f():\n    return 2\n")
    repo.commit("change f")
    flag = {
        "id": "a" * 12,
        "rule": "text:demo",
        "title": "a list the change edits names far_away",
        "proof": [],
        "context": [{"kind": "definition", "path": "pkg/far.py", "line": 1, "end_line": 4, "code": far}],
    }
    claim = {
        "path": "pkg/far.py",
        "line": 3,
        "what": "far_away's body is now checked and fails.",
        "evidence": [{"kind": "callee", "path": "pkg/far.py", "line": 3, "fact": "a" * 12}],
    }
    report = review(repo.path, "HEAD~1..HEAD")
    monkeypatch.setattr(review_context, "default_generators", list)
    assert ground([claim], report)[0] == []  # no flag shows pkg/far.py: away from the change, dropped
    report = review(repo.path, "HEAD~1..HEAD")
    monkeypatch.setattr(review_context, "default_generators", lambda: [lambda _r: [flag]])
    trail: list[dict[str, Any]] = []
    [issue] = ground([claim], report, trail)[0]
    assert "in code a code-intel flag showed (text:demo)" in trail[0]["reason"]
    assert issue.evidence[0].fact.startswith("[" + "a" * 12 + "] code-intel flag text:demo")  # its id is a citation


def test_where_the_fix_goes_is_its_own_issue_outside_the_change(git_repo, monkeypatch):
    from code_intel.review import review_context
    from code_intel.review.engine import review
    from code_intel.review.issues import answer

    repo = git_repo("fixat")
    shim = "import io\n\ntry:\n    any = any\nexcept NameError:\n    def any(vals):\n        return bool([v for v in vals if v])\n"
    far = "def far_away():\n    x = 1\n    y = 2\n    return x + y\n"
    files = {"pkg/__init__.py": "", "pkg/core.py": shim, "pkg/basic.py": "from .core import io, any\n", "pkg/far.py": far}
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("base")
    repo.write("pkg/core.py", "import io\n")
    repo.commit("drop the any shim")
    region = {"path": "pkg/far.py", "line": 1, "end_line": 4, "why": "the list now checks far_away"}
    proof = [{"path": "pkg/core.py", "line": 1, "in_pr": True, "note": "the list's line", "snippet": ""}]
    flag = {
        "id": "b" * 12,
        "rule": "text:listed-symbol",
        "title": "a list names far_away",
        "path": "pkg/core.py",
        "line": 1,
        "proof": proof,
        "context": [],
        "fix_at": [region],
    }
    monkeypatch.setattr(review_context, "default_generators", lambda: [lambda _r: [flag]])
    claim = {
        "path": "pkg/core.py",
        "line": 1,
        "what": "far_away is now checked and fails its rule.",
        "evidence": [{"kind": "callee", "path": "pkg/far.py", "line": 3}],
    }
    out = answer(review(repo.path, "HEAD~1..HEAD"), [claim])
    places = {(i.path, i.line): i for i in out.issues + out.pre_existing}
    assert ("pkg/basic.py", 1) in places and places["pkg/basic.py", 1].what.startswith("Fix here:")  # the stale import
    assert ("pkg/far.py", 3) in places  # inside the region the flag proves: the claim's own evidence line, not the def
    assert ("pkg/far.py", 1) not in places
    kept = next(i for i in out.issues + out.pre_existing if i.path == "pkg/core.py" and "far_away" in i.what)
    assert kept.fix_at == ["pkg/far.py:3"] and kept.to_dict()["fix_at"] == ["pkg/far.py:3"]


def test_codex_events_are_kept_per_call_only_when_asked_and_the_answer_still_comes_from_its_file(tmp_path, monkeypatch):
    seen: list[list[str]] = []
    events = '{"type":"item.completed","item":{"type":"mcp_tool_call","server":"code_intel"}}\n'
    reply = '{"type":"item.completed","item":{"type":"agent_message","text":"from the events"}}\n'

    def fake_run(argv, **kw):
        if argv[1] == "features":
            return _no_shell(argv)
        seen.append(argv)
        answer = Path(argv[argv.index("-o") + 1])
        if "hide" not in kw["input"]:
            answer.write_text('{"issues": []}')
        return type("Proc", (), {"stdout": events + reply, "stderr": "", "returncode": 0})()

    plays(monkeypatch, fake_run)
    monkeypatch.delenv(backend.EVENTS_ENV, raising=False)
    head = folder_tools.Head(tmp_path, "HEAD")
    complete = backend.codex_review_complete(head, note=False)
    assert complete("review", "m") == '{"issues": []}' and not list(tmp_path.iterdir())  # unset: nothing is kept
    folder = tmp_path / "events"
    monkeypatch.setenv(backend.EVENTS_ENV, str(folder))
    complete = backend.codex_review_complete(head, note=False)
    assert complete("review", "m") == '{"issues": []}' and "--json" in seen[-1]  # the answer still comes from -o
    assert complete("hide the answer file", "m") == "from the events"  # stdout is events now: the last agent message
    assert sorted(p.name for p in folder.iterdir()) == ["001-1.jsonl", "002-1.jsonl"]
    assert (folder / "001-1.jsonl").read_text() == events + reply
    assert backend.last_agent_message('{"msg": {"type": "agent_message", "message": "older form"}}\nnot json') == "older form"


def test_codex_exec_lets_the_model_run_code_in_the_callers_env_named_by_absolute_path(tmp_path, monkeypatch):
    seen: list[dict[str, Any]] = []

    def fake_run(argv, **kw):
        if argv[1] == "features":
            return _no_shell(argv)
        env = kw.get("env")
        zdot = (env or {}).get("ZDOTDIR")
        seen.append({"argv": argv, "prompt": kw["input"], "env": env, "zdotdir_empty": zdot and os.listdir(zdot) == []})
        Path(argv[argv.index("-o") + 1]).write_text('{"issues": []}')
        return type("Proc", (), {"stdout": "", "stderr": "", "returncode": 0})()

    plays(monkeypatch, fake_run)
    monkeypatch.delenv(backend.EVENTS_ENV, raising=False)
    monkeypatch.delenv(backend.EXEC_ENV, raising=False)
    with pytest.raises(TypeError):  # a folder is for a model that runs code: never a shell by mistake
        backend.codex_review_complete(tmp_path)
    backend.codex_review_complete(folder_tools.Head(tmp_path, "HEAD"))("review", "m")
    off = seen[-1]
    assert off["argv"][off["argv"].index("--sandbox") + 1] == "read-only" and not off["zdotdir_empty"]  # unset: as it was
    assert off["env"]["PATH"] == os.environ["PATH"]
    assert off["prompt"] == "review" + folder_tools.NOTE
    bin_dir = tmp_path / "envs" / "row" / "bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(backend.EXEC_ENV, "envs/row/bin/")  # relative: the shell runs in the head's folder, not here
    with pytest.raises(backend.NoBackend, match="no executable python"):  # before any model call
        backend.codex_review_complete(tmp_path)
    for name in ("python", "pytest"):
        (bin_dir / name).write_text("#!/bin/sh\n")
        (bin_dir / name).chmod(0o755)
    backend.codex_review_complete(tmp_path)("review", "m")
    on = seen[-1]
    argv = on["argv"]
    assert argv[argv.index("--sandbox") + 1] == "workspace-write"
    assert "sandbox_workspace_write.network_access=false" in [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
    assert on["env"]["PATH"].startswith(f"{bin_dir}{os.pathsep}")  # absolute, without the trailing slash
    assert on["zdotdir_empty"]  # zsh reads no user profile
    assert f"{bin_dir}/python" in on["prompt"] and f"{bin_dir}/pytest" in on["prompt"]  # a login shell may put
    assert folder_tools.NOTE not in on["prompt"]  # another python first on PATH, so the note names the path
    backend.codex_review_complete(tmp_path, note=False)("my own prompt", "m")  # a prompt of the user's own
    assert seen[-1]["prompt"] == "my own prompt" + backend.CODEX_EXEC_PATHS.format(bin=str(bin_dir))


# --- unit review ADDS to the whole-change review; code-intel's unproven flags rank last -------------------------------
# --units used to replace the whole-change review with one call per unit; now the units' claims join the whole-change
# drafts, and go through the same grounding and cross-check.
# --units-only (and --no-graph-context) keep the unit review alone. --flags-last ranks code-intel's unproven check
# findings after every model issue and keeps one of them among the ranked issues; the rest are listed apart.


def _two_reviewers(monkeypatch, whole: list[dict[str, Any]], units: list[dict[str, Any]]) -> dict[str, int]:
    """A fake model that answers the whole-change prompt (it has a "## Diff" section) with *whole* and each unit's
    prompt with *units*; counts each kind of call."""
    asked = {"whole": 0, "unit": 0}

    def complete(prompt: str, _model: str) -> str:
        kind = "whole" if "## Diff" in prompt else "unit"
        asked[kind] += 1
        found = whole if kind == "whole" else units
        return json.dumps({"verdict": "bug" if found else "no bug", "issues": found})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    return asked


def test_units_add_their_findings_to_the_whole_change_review(shop, model, monkeypatch):
    near = ON_CHANGE | {"line": 2, "what": "A unit's wording of the same place."}
    asked = _two_reviewers(monkeypatch, [ON_CHANGE], [CALLER, near])

    def same_as(k):  # the checker says that the two of the cart are one
        places = [candidate.partition(":")[0] for candidate in re.findall(r"### candidate \d+: (.*)", model["checks"][-1])]
        first = places.index(places[k - 1]) + 1
        return first if first < k else None

    model["same_as"] = same_as
    code, out, err = run(shop, "--units", "--draws", "1", "--format", "json")
    assert code == 0, err
    data = json.loads(out)
    assert asked["whole"] == 1 and asked["unit"] >= 1  # both reviews ran
    assert sorted(i["path"] for i in data["issues"]) == ["shop/api.py", "shop/cart.py"] and data["repeats"] == 1
    [cart] = [i for i in data["issues"] if i["path"] == "shop/cart.py"]  # one issue, in the words of both reviews
    assert ON_CHANGE["what"] in cart["what"] + cart["also"][0] and near["what"] in cart["what"] + cart["also"][0]
    assert data["stats"]["units_added"] == {"claims": 2, "drafts": 1}
    assert data["stats"]["unit_review"]["added"] is True and data["stats"]["unit_review"]["verify_calls"] == 0
    assert model["checks"] and data["model"].endswith("+ units")  # one cross-check over all of them


def test_units_only_keeps_the_unit_review_alone(shop, model, monkeypatch):
    asked = _two_reviewers(monkeypatch, [ON_CHANGE], [CALLER])
    monkeypatch.setattr(backend, "checker", lambda _name: None)
    monkeypatch.setattr(backend, "claude_checker", lambda _name: None)
    code, out, err = run(shop, "--units", "--units-only", "--checker", "none", "--draws", "1", "--format", "json")
    assert code == 0, err
    assert asked["whole"] == 0 and "units_added" not in json.loads(out)["stats"]


def _python(many: int, bug: int | None = None) -> str:
    return "".join(f"def price_{n}(a, b):\n    return a {'-' if n == bug else '*'} b\n\n\n" for n in range(many))


def _typescript(many: int, bug: int | None = None) -> str:
    return "".join(
        f"export function price{n}(a: number, b: number) {{\n  return a {'-' if n == bug else '*'} b;\n}}\n\n" for n in range(many)
    )


def _change(git_repo, monkeypatch, files: dict[str, str]):
    """A change of *files*, in which ``a - b`` is the bug. The model names it where its question has that line, and *asked* keeps whether it had."""
    repo = git_repo("shop")
    for name, text in files.items():
        repo.write(name, text.replace("a - b", "a + b").replace("a * b", "a + b").replace("new", "old"))
    repo.commit("prices")
    for name, text in files.items():
        repo.write(name, text)
    repo.commit("other prices")
    bugs = [(name, n) for name, text in files.items() for n, line in enumerate(text.split("\n"), 1) if "a - b" in line]
    asked = {"whole": list[bool](), "unit": list[bool]()}

    def complete(prompt: str, _model: str) -> str:
        kind = "whole" if "## Diff" in prompt else "unit"
        what = {"whole": "The price falls.", "unit": "It is taken off."}[kind]
        found = [{"path": path, "line": n, "what": what, "severity": "high"} for path, n in bugs if "a - b" in prompt and path in prompt]
        asked[kind].append(bool(found))
        return json.dumps({"verdict": "bug" if found else "no bug", "issues": found})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    return repo, bugs, asked


UNITS_ONLY = ["--units", "--units-only", "--checker", "none", "--draws", "1", "--fail-on", "high", "--format", "json"]
NO_UNIT = {  # what is changed, and how many units it has: none holds the bug
    "TypeScript": ({"src/pay.ts": _typescript(5, bug=3)}, 0),
    "45 functions": ({"shop/pay.py": _python(45, bug=43)}, 40),
    "Python and TypeScript": ({"shop/pay.py": _python(3), "src/pay.ts": _typescript(5, bug=3)}, 3),
    "what is installed": ({"shop/pay.py": _python(3), "requirements.txt": "pay==1  # a - b\n"}, 3),
    "a script beside the tests": ({"shop/pay.py": _python(3), "tests/deploy.sh": "echo $((a - b))\n"}, 3),
    "the end of a long line": ({"shop/pay.py": f"def pay(a, b):\n    return '{'x' * 300}', a - b\n"}, 1),
}


@pytest.mark.parametrize(("files", "units"), NO_UNIT.values(), ids=NO_UNIT)
def test_what_no_unit_holds_is_read_with_units_only_too(git_repo, monkeypatch, files, units):
    """Nobody was asked about it, and the review said "No issues found" and let a gate open."""
    repo, bugs, asked = _change(git_repo, monkeypatch, files)
    code, out, err = run(repo, *UNITS_ONLY)
    assert asked == {"whole": [True], "unit": [False] * units}
    assert code == 1 and [(i["path"], i["line"]) for i in json.loads(out)["issues"]] == bugs, err


@pytest.mark.parametrize(("files", "units"), NO_UNIT.values(), ids=NO_UNIT)
def test_without_the_graph_what_no_unit_holds_makes_the_review_incomplete(git_repo, monkeypatch, files, units):
    """There no other review runs beside the units."""
    repo, [(path, _line)], asked = _change(git_repo, monkeypatch, files)
    code, out, err = run(repo, *UNITS_ONLY, "--no-graph-context")
    said = json.loads(out)
    assert (code, said["verdict"], asked) == (2, "incomplete", {"whole": [], "unit": [False] * units}), err
    assert [path in problem for problem in said["problems"]] == [True]
    assert (said["headline"] == "This change has no review") == (not units)


def _both(git_repo, monkeypatch):
    """A bug in Python, which a unit has, and one in TypeScript, which only the question about the whole change has."""
    return _change(git_repo, monkeypatch, {"shop/pay.py": _python(3, bug=1), "src/pay.ts": _typescript(5, bug=3)})


@pytest.mark.parametrize("failed", ["whole", "unit"])
def test_what_one_of_the_two_found_stands_when_the_other_gets_no_answer(git_repo, monkeypatch, failed):
    """The review ended with an error and printed none of it."""
    repo, bugs, _asked = _both(git_repo, monkeypatch)
    _name, answers = backend.pick("")

    def complete(prompt: str, model: str) -> str:
        if failed == ("whole" if "## Diff" in prompt else "unit"):
            raise RuntimeError("401 Incorrect API key provided: made-up")
        return answers(prompt, model)

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    monkeypatch.setattr("code_intel.review.unit_pass._wait", lambda _s: None)
    code, out, err = run(repo, *UNITS_ONLY)
    said = json.loads(out)
    found = sorted((i["path"], i["line"]) for i in said["issues"])
    assert (code, said["verdict"], found) == (2, "incomplete", bugs[:1] if failed == "whole" else bugs), err
    [problem] = said["problems"]
    assert "gave no answer" in problem or "no unit got an answer" in problem
    assert "made-up" in err and "made-up" not in out


@pytest.mark.parametrize("lost", ["a draw", "a part"])
def test_what_a_service_says_of_a_lost_answer_is_for_the_error_output_alone(git_repo, monkeypatch, lost):
    """A report is posted, and the words can hold a piece of a key: they stood in its notes, or its problems, where another answer came."""
    repo, bugs, _asked = _both(git_repo, monkeypatch)
    _name, answers = backend.pick("")
    if lost == "a part":
        monkeypatch.setattr("code_intel.review.llm.room", lambda _model: 700)
    come = itertools.count()

    def complete(prompt: str, model: str) -> str:
        if "## Diff" in prompt and ("+++ b/src/pay.ts" in prompt if lost == "a part" else not next(come)):
            raise RuntimeError("401 Incorrect API key provided: made-up")
        return answers(prompt, model)

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    code, out, err = run(repo, *UNITS_ONLY, "--draws", "2")
    said = json.loads(out)
    assert "made-up" in err and "made-up" not in out and bugs[0] in [(i["path"], i["line"]) for i in said["issues"]], (out, err)
    if lost == "a part":
        assert code == 2 and all("src/pay.ts" in why and "the error output has the reason" in why for why in said["problems"]), said[
            "problems"
        ]
    else:
        assert code == 1 and any("1 of 2 answers did not come" in note for note in said["notes"]), said["notes"]


def _checker(monkeypatch, refuted: str, code: str, one: bool = False) -> list[str]:
    """A checker that refutes, by this *code*, each finding whose question has these words, and what it was asked. *one*: asked about all that is left, it says
    that each is the failure of the first."""
    checked = []

    def check(prompt: str, _model: str) -> str:
        if "## The candidates" in prompt:
            return json.dumps({"verdicts": [{"id": n, "real": "yes", "same_as": 1 if one and n > 1 else None} for n in (1, 2, 3)]})
        checked.append(prompt)
        return json.dumps({"wrong_at_this_commit": "yes", "proof": code} if refuted in prompt else {"wrong_at_this_commit": "no"})

    monkeypatch.setattr(backend, "checker", lambda _name: ("fake", check, "checker-x"))
    return checked


CHECKED = [arg if arg != "none" else "auto" for arg in UNITS_ONLY]


@pytest.mark.parametrize(("apart", "one"), [(0, False), (1, True)], ids=["two failures on one line", "one failure, named a line apart"])
def test_each_finding_has_its_own_check_and_the_checker_says_which_are_one(git_repo, monkeypatch, apart, one):
    """What the checker refutes is dropped, as with units alone. Where two findings stand decides nothing: of two failures on one line one got the fix of the other."""
    repo, [in_python, in_typescript], _asked = _both(git_repo, monkeypatch)
    _name, answers = backend.pick("")

    def complete(prompt: str, model: str) -> str:
        said = json.loads(answers(prompt, model))
        for issue in said["issues"] if "## Diff" in prompt else ():
            issue |= {"line": issue["line"] - apart, "severity": "low", "fix": "Multiply."}
        return json.dumps(said)

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    checked = _checker(monkeypatch, in_typescript[0], "return a - b;", one)
    code, out, err = run(repo, *CHECKED)
    graver, *others = json.loads(out)["issues"]
    assert len(checked) == 3 and code == 1 and (graver["path"], graver["line"], graver["what"]) == (*in_python, "It is taken off."), err
    assert ("The price falls." in str(graver), graver["fix"], len(others)) == ((True, "Multiply.", 0) if one else (False, "", 1))


def test_one_failure_that_an_answer_calls_older_is_one_new_issue_and_one_old(git_repo, monkeypatch):
    """The checker named the old one for both of the others, and these two were shown as two."""
    repo, [(path, line), _in_typescript], _asked = _both(git_repo, monkeypatch)

    def complete(prompt: str, _model: str) -> str:
        found = (
            [{"path": path, "line": line, "what": "It is taken off.", "severity": "high"}] if "a - b" in prompt and path in prompt else []
        )
        if "## Diff" in prompt:
            found = [found[0] | {"what": "The price falls."}, found[0] | {"line": line - 1, "what": "It was so.", "new": False}]
        return json.dumps({"verdict": "bug", "issues": found})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    _checker(monkeypatch, "nothing", "", one=True)
    _code, out, err = run(repo, *CHECKED)
    said = json.loads(out)
    assert (len(said["issues"]), [i["what"] for i in said["pre_existing"]]) == (1, ["It was so."]), err


def test_who_cannot_read_which_findings_are_one_says_so(git_repo, monkeypatch):
    repo, _bugs, _asked = _both(git_repo, monkeypatch)
    monkeypatch.setattr(backend, "checker", lambda _name: ("fake", lambda _prompt, _model: "They look fine.", "checker-x"))
    _code, out, _err = run(repo, *CHECKED)
    said = json.loads(out)
    assert len(said["issues"]) == 3 and any("whether two of the issues are one" in note for note in said["notes"])


def test_a_finding_stands_where_the_units_finding_on_its_line_is_refuted(git_repo, monkeypatch):
    """The end of a long line has the bug; the unit, which shows its beginning, names something else there."""
    repo, [(path, line)], _asked = _change(git_repo, monkeypatch, NO_UNIT["the end of a long line"][0])
    _name, answers = backend.pick("")

    def complete(prompt: str, model: str) -> str:
        if "## Diff" in prompt:
            return answers(prompt, model)
        return json.dumps({"verdict": "bug", "issues": [{"path": path, "line": line, "what": "The text is long.", "severity": "low"}]})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    checked = _checker(monkeypatch, "The text is long.", "def pay(a, b):")
    code, out, err = run(repo, *CHECKED)
    [issue] = json.loads(out)["issues"]
    assert len(checked) == 2 and (code, issue["what"], issue["severity"]) == (1, "The price falls.", "high"), err
    assert "The text is long." not in str(issue)


def test_docs_tests_and_lock_files_beside_units_ask_nothing_more(git_repo, monkeypatch):
    beside = {"README.md": "new\n", "tests/test_pay.py": "def test_pay():\n    assert 'new'\n", "poetry.lock": "new\n"}
    repo, _bugs, asked = _change(git_repo, monkeypatch, {"shop/pay.py": _python(3, bug=1), **beside})
    code, _out, err = run(repo, *UNITS_ONLY)
    assert (code, asked["whole"], sorted(asked["unit"])) == (1, [], [False, False, True]), err  # the three are asked side by side


def test_the_unit_calls_run_while_the_whole_change_review_does(shop, model, monkeypatch):
    # each kind's first call waits until the other kind's first call has started: one after the other, it times out
    both = threading.Barrier(2, timeout=10)
    first = {"whole": True, "unit": True}
    lock = threading.Lock()

    def complete(prompt: str, _model: str) -> str:
        kind = "whole" if "## Diff" in prompt else "unit"
        with lock:
            wait, first[kind] = first[kind], False
        if wait:
            both.wait()  # a broken barrier raises: the model failed, and the review exits 2
        return json.dumps({"verdict": "bug", "issues": [ON_CHANGE] if kind == "whole" else [CALLER]})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    code, out, err = run(shop, "--units", "--draws", "1", "--format", "json")
    assert code == 0, err
    data = json.loads(out)
    assert {(i["path"], i["line"]) for i in data["issues"]} == {("shop/cart.py", 3), ("shop/api.py", 5)}
    assert data["stats"]["units_added"] == {"claims": 1, "drafts": 1}


def test_when_the_whole_change_review_fails_the_unit_calls_end_before_the_review_does(shop, model, monkeypatch):
    failed, ended = threading.Event(), threading.Event()

    def complete(prompt: str, _model: str) -> str:
        if "## Diff" in prompt:
            failed.set()
            raise RuntimeError("out of budget")
        failed.wait(10)
        time.sleep(0.5)  # still running when the whole-change failure reaches the command
        ended.set()
        return json.dumps({"verdict": "no bug", "issues": []})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    code, _out, err = run(shop, "--units", "--draws", "1", "--format", "json")
    assert code == 2 and "the model review failed" in err and "out of budget" in err
    assert ended.is_set()  # no unit call outlives the review (nor the fake model it was given)


def _graph(line: int, proven: bool = False) -> Issue:
    why = (
        "proved by code-intel: an import of a removed name"
        if proven
        else "code-intel rule new-dead-code; its precision is not measured yet"
    )
    return Issue("blocker" if proven else "major", "shop/cart.py", line, f"flag at {line}", [], "", "", "graph", why)


def test_flags_last_ranks_unproven_flags_after_model_issues_and_keeps_one():
    model_minor, model_major = Issue("minor", "shop/api.py", 5, "a model issue"), Issue("major", "shop/api.py", 9, "another")
    answer = Answer(issues=[_graph(1), model_minor, _graph(2, proven=True), _graph(3), model_major])
    answer.flags_last()
    assert [i.what for i in answer.issues] == ["a model issue", "flag at 2", "another", "flag at 1"]  # proven keeps its place
    assert [i.what for i in answer.graph_flags] == ["flag at 3"]
    assert answer.to_dict()["graph_flags"][0]["line"] == 3
    assert "CODE-INTEL FLAGS" in render_answer(Report("a", "b", "a" * 40, "b" * 40), answer)
    assert "**Code-intel flags**" in render_answer_markdown(Report("a", "b", "a" * 40, "b" * 40), answer)


def test_a_proven_rule_stays_in_place_under_flags_last_and_an_unproven_one_is_a_flag():
    """Ties is_flag to _graph_issue: if a proven rule stopped being a blocker, it would sink below the model's issues."""
    from code_intel.review.issues import PROVEN_RULES, _graph_issue, is_flag
    from code_intel.review.model import Finding

    proven = _graph_issue(Finding(next(iter(PROVEN_RULES)), "error", 0.9, "a proven break", "", "shop/api.py", 1))
    unproven = _graph_issue(Finding("new-dead-code", "warning", 0.5, "never called", "", "shop/cart.py", 2))
    assert not is_flag(proven) and is_flag(unproven)
    answer = Answer(issues=[unproven, proven, Issue("minor", "shop/api.py", 5, "a model issue")])
    answer.flags_last()
    assert [i.what for i in answer.issues] == ["a proven break", "a model issue", "never called"]


def test_a_new_test_that_fails_is_never_called_proven():
    """It has no run at the base: the issue may not say that it passed there, nor block the merge as proof would."""
    from code_intel.review.issues import _graph_issue, is_flag
    from code_intel.review.model import Finding

    f = Finding("test-regression", "warning", 0.9, "`t.py::test_new` fails at the head", "", "shop/api.py", 1, facts={"new_test": True})
    issue = _graph_issue(f)
    assert (issue.proof, is_flag(issue)) == ("major", True)
    assert "passes at the base" not in issue.why and "the change adds it" in issue.why
    f.facts["new_test"] = False
    assert _graph_issue(f).proof == "blocker"


def test_without_flags_last_the_ranking_is_unchanged(shop, model):
    model["issues"] = [CALLER]
    data = json.loads(run(shop, "--format", "json")[1])
    assert data["graph_flags"] == []


# --- stage 4 never silently skips: the same family checks when the other is missing or fails --------------------------
# The other family checks while it can. When it is missing (--checker auto), or a call to it fails (a usage limit, a
# network error), the reviewer's own family checks instead, and the review says so: checked_by marks it, stats.checker
# counts which family answered each call, and a note names the reason. Only --checker none, or no family at all,
# leaves the issues unverified.


def _verdicts(prompt: str, _model: str) -> str:
    n = prompt.count("### candidate ")
    keys = {"real": "yes", "proof": "shown", "severity": "major", "new": "yes", "reachable": "unknown"}
    return json.dumps({"verdicts": [{"id": k} | keys for k in range(1, n + 1)]})


def test_without_the_other_family_the_same_family_checks_and_the_review_says_so(shop, model, monkeypatch):
    model["issues"] = [CALLER]
    same: list[str] = []
    monkeypatch.setattr(backend, "checker", lambda _name: None)  # no codex CLI
    monkeypatch.setattr(backend, "same_family", lambda _r: ("fake-claude", lambda p, m: same.append(p) or _verdicts(p, m), "claude-x"))
    data = json.loads(run(shop, "--format", "json")[1])
    assert same and data["unchecked"] == "" and data["checked_by"] == "claude-x (same family: the codex CLI is not on PATH)"
    assert data["stats"]["checker"]["calls"] == {"other": 0, "same": len(same)}
    assert data["notes"][0].startswith("CHECKED BY THE SAME MODEL FAMILY for 1 call(s): the codex CLI is not on PATH")


@pytest.mark.parametrize(
    ("fails", "told", "whole"),
    [
        (lambda: RuntimeError("usage limit reached"), "RuntimeError", "RuntimeError: the error output has the reason"),
        (lambda: backend.WasEnded("codex", FLAGGED), "OpenAI's safety check ended the run", FLAGGED),
    ],
    ids=["a limit", "a safety check"],
)
def test_when_the_other_family_fails_the_same_family_answers_that_call_and_the_rest(shop, model, monkeypatch, fails, told, whole):
    model["issues"] = [CALLER]
    other: list[str] = []

    def out_of_budget(prompt: str, _model: str) -> str:
        other.append(prompt)
        raise fails()

    monkeypatch.setattr(backend, "checker", lambda _name: ("codex", out_of_budget, "codex-x"))
    monkeypatch.setattr(backend, "same_family", lambda _r: ("fake-claude", _verdicts, "claude-x"))
    _code, out, err = run(shop, "--format", "json")
    data = json.loads(out)
    assert len(other) == 1 and data["unchecked"] == "" and data["unverified"] == 0  # checked, not left unverified
    assert data["checked_by"] == f"claude-x (same family: the codex check failed: {told})"
    [error] = data["stats"]["checker"]["errors"]
    assert whole in error and "usage limit" not in out and ("usage limit" in err) == (told == "RuntimeError")


def test_what_a_service_says_where_nobody_checks_is_for_the_error_output_alone(shop, model, monkeypatch):
    model["issues"] = [CALLER]

    def fails(_prompt: str, _model: str) -> str:
        raise RuntimeError("401 Incorrect API key provided: made-up")

    for family in ("checker", "same_family"):
        monkeypatch.setattr(backend, family, lambda _name: ("fake", fails, "x"))
    _code, out, err = run(shop, "--format", "json")
    assert json.loads(out)["unchecked"] == "the error output has the reason" and "made-up" in err and "made-up" not in out


def test_after_one_failure_the_other_family_is_not_asked_again():
    asked: list[str] = []

    def failing(prompt: str, _model: str) -> str:
        asked.append(prompt)
        raise TimeoutError("slow")

    check = Checking(("codex", failing, "codex-x"), ("claude", lambda p, _m: f"same:{p}", "claude-x"))
    assert [check.complete(p, "ignored") for p in ("a", "b", "c")] == ["same:a", "same:b", "same:c"]
    assert asked == ["a"] and check.calls == {"other": 0, "same": 3} and check.model.startswith("claude-x (same family")


def test_a_check_by_the_other_family_reads_as_before(shop, model, monkeypatch):
    model["issues"] = [CALLER]
    monkeypatch.setattr(backend, "checker", lambda _name: ("codex", _verdicts, "codex-x"))
    monkeypatch.setattr(backend, "same_family", lambda _r: ("fake-claude", _verdicts, "claude-x"))
    data = json.loads(run(shop, "--format", "json")[1])
    assert data["checked_by"] == "codex-x" and data["stats"]["checker"]["calls"]["same"] == 0
    assert not any(n.startswith("CHECKED BY THE SAME MODEL FAMILY") for n in data["notes"])


def test_checker_none_still_checks_nothing(shop, model, monkeypatch):
    model["issues"] = [CALLER]
    monkeypatch.setattr(backend, "same_family", lambda _r: (_ for _ in ()).throw(AssertionError("not asked")))
    data = json.loads(run(shop, "--checker", "none", "--format", "json")[1])
    assert data["checked_by"] == "" and data["unchecked"] == "--checker none"


def test_unit_review_verifies_with_the_same_family_when_the_other_is_missing(shop, monkeypatch):
    def reviewer(prompt: str, _model: str) -> str:
        return json.dumps({"verdict": "bug", "issues": [CALLER]})

    verified: list[str] = []

    def same(prompt: str, _model: str) -> str:
        verified.append(prompt)
        return json.dumps({"wrong_at_this_commit": "no", "proof": ""})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", reviewer))
    monkeypatch.setattr(backend, "checker", lambda _name: None)
    monkeypatch.setattr(backend, "same_family", lambda _r: ("fake-claude", same, "claude-x"))
    res = CliRunner().invoke(
        cli,
        ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--units", "--units-only", "--draws", "1", "--format", "json"],
    )
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert verified and data["unchecked"] == "" and data["checked_by"].startswith("claude-x (same family")
    assert data["stats"]["checker"]["calls"]["same"] == len(verified) == data["stats"]["unit_review"]["verify_calls"]


@pytest.mark.parametrize("new", [5, 60])
def test_what_is_said_alike_of_many_names_is_one_note(shop, monkeypatch, new):
    calls: list[dict[str, Any]] = []
    _codex_and_claude(monkeypatch, calls, issues=[])
    shop.write("pyproject.toml", '[project]\nname = "shop"\nversion = "0.1"\n')
    shop.write("shop/__init__.py", "")
    shop.commit("a package")
    shop.write("shop/more.py", "\n\n".join(f"def more_{n}(x):\n    return x + {n}\n" for n in range(new)))
    shop.commit("more")
    how, what = (
        ["--backend", "claude", "--draws", "1", "--checker", "none"],
        "is new public API with no caller and no test in this repository",
    )
    code, out, err = run(shop, *how)
    assert code == 0, err
    notes = [line.strip(" -") for line in out.splitlines() if what in line]
    if new == 5:
        assert len(notes) == 5 and f"`more_1` {what} (shop/more.py:5)" in notes
        return
    [note] = notes
    assert note.startswith(f"each of 60 names {what}: `more_0` (shop/more.py:1), ")
    said = re.search(r" and 57 more \(all of them: (--format json --max-findings \d+)\)$", note)
    assert said, note
    found = json.loads(run(shop, *how, *said[1].split())[1])["findings"]
    assert len({f["symbol"] for f in found if what in f["title"]}) == 60  # what the note says to type has each


def test_notes_that_begin_with_no_name_are_not_joined():
    alike = [Finding("swallowed-exception", "info", 0.5, "a bare except hides the error", "", f"shop/p{n}.py", 1) for n in range(8)]
    _, notes = from_graph(Report("a", "b", "a" * 40, "b" * 40, findings=alike), with_model=True)
    assert len(notes) == 8 and notes[0] == "a bare except hides the error (shop/p0.py:1)"
