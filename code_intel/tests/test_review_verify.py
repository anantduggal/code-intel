"""`code-intel review --verify FINDINGS.json`: keep another reviewer's findings the graph supports, drop the rest."""

from __future__ import annotations

import json

import pytest

from code_intel.review.engine import review
from code_intel.review.verify import load_findings, verify_findings
from code_intel.tests.test_review_reach import API, CART, DB, PRICING, TEST


@pytest.fixture
def shop(git_repo):
    """`total` (shop/cart.py:4-5) changes. It calls `price`, which calls `run_query` (shop/db.py:1-2); `checkout`
    (shop/api.py:4-5) calls it, and `admin_checkout` (shop/api.py:8-9) calls `checkout`. `vacuum` (shop/db.py:5-6)
    calls only `run_query`."""
    repo = git_repo("shop")
    for path, text in {
        "shop/__init__.py": "",
        "shop/db.py": DB,
        "shop/pricing.py": PRICING,
        "shop/cart.py": CART,
        "shop/api.py": API,
        "tests/test_cart.py": TEST,
    }.items():
        repo.write(path, text)
    repo.commit("shop")
    repo.write("shop/cart.py", CART.replace("sum(price(i) for i in items)", "sum(price(i) for i in items if i)"))
    repo.commit("skip empty items")
    return repo


def _verdicts(shop, findings):
    result = verify_findings(findings, review(shop.path, "HEAD~1..HEAD"), shop.path)
    return {f["title"]: f["verify"]["reason"] for f in result["kept"]}, {f["title"]: f["verify"]["reason"] for f in result["dropped"]}


def _at(path, line, title):
    return {"path": path, "line": line, "title": title}


def test_a_finding_is_kept_where_the_change_is_or_reaches(shop):
    kept, dropped = _verdicts(
        shop,
        [
            _at("shop/cart.py", 5, "on the change"),
            _at("shop/cart.py", 3, "two lines above it"),
            _at("shop/api.py", 5, "in a caller"),
            _at("shop/db.py", 2, "in a callee of a callee"),
            _at("tests/test_cart.py", 5, "in a test of it"),
            {"file": "shop/cart.py", "title": "about the changed file"},
        ],
    )
    assert dropped == {}
    assert kept == {
        "on the change": "on a changed line",
        "two lines above it": "2 line(s) from a changed line",
        "in a caller": "in `checkout`, a caller of the change (1 hop)",
        "in a callee of a callee": "in `run_query`, a callee of the change (2 hop)",
        "in a test of it": "in a test that names changed `total`",
        "about the changed file": "a file in the change",
    }


def test_a_finding_the_graph_cannot_support_is_dropped_with_the_reason(shop):
    kept, dropped = _verdicts(
        shop,
        [
            _at("shop/nowhere.py", 1, "no such file"),
            _at("shop/cart.py", 99, "past the end"),
            _at("shop/api.py", 9, "two callers up"),
            _at("shop/cart.py", 5, "`shop.cart.apply_coupon` is skipped"),
            _at("shop/cart.py", 5, "called from `vacuum` with no items"),
            {"title": "no place at all"},
        ],
    )
    assert kept == {}
    assert dropped == {
        "no such file": "no file shop/nowhere.py at either side",
        "past the end": "shop/cart.py has no line 99 at either side",
        "two callers up": "line 9 of shop/api.py is not in the change, near it, or in code it reaches (callers 1 hop up, callees 2 down)",
        "`shop.cart.apply_coupon` is skipped": "places `apply_coupon` in the repository, and the code has no such name at either side",
        "called from `vacuum` with no items": "says `vacuum` calls the changed code, but `vacuum` reaches no changed symbol within 3 calls",
        "no place at all": "no line, and its file is not in the change",
    }


def test_real_names_callers_and_literals_pass(shop):
    kept, _ = _verdicts(
        shop,
        [
            _at("shop/cart.py", 5, "`checkout` calls `total`, which now drops `None` and `0` items via `items`"),
        ],
    )
    assert list(kept) == ["`checkout` calls `total`, which now drops `None` and `0` items via `items`"]


def test_names_from_outside_the_repo_or_a_cut_off_summary_are_unknown_not_missing(shop):
    """A name only mentioned in the text may come from the standard library, a dependency or another language, and a
    summary cut off mid-span ends in a fragment: none of them is evidence that the finding is made up."""
    kept, dropped = _verdicts(
        shop,
        [
            _at("shop/cart.py", 5, "`super().find_class` walks a dotted name through `_getattribute` in pickle.py"),
            _at("shop/cart.py", 5, "on Node's `http.ServerResponse` `statusCode` is a number"),
            _at("shop/cart.py", 5, "a query argument such as a `$var` reference replaces the default"),
            _at("shop/cart.py", 5, "`mergeDeep([[1, 2], [undefined, 3]])` keeps `1` while `{ a: undefi"),
        ],
    )
    assert dropped == {} and len(kept) == 4


def test_a_caller_claimed_two_calls_away_holds_and_its_path_is_given(shop):
    kept, _ = _verdicts(shop, [_at("shop/cart.py", 5, "`admin_checkout` calls the changed code with an empty cart")])
    assert kept == {"`admin_checkout` calls the changed code with an empty cart": "on a changed line; admin_checkout → checkout → total"}


@pytest.mark.parametrize("shape", ["list", "comments", "bot-style keys"])
def test_any_reviewers_json_is_read(shop, shape):
    one = {"path": "shop/cart.py", "line": 5, "title": "t"}
    text = {
        "list": json.dumps([one]),
        "comments": json.dumps({"comments": [one]}),
        "bot-style keys": json.dumps([{"file": "b/shop/cart.py", "start_line": "5", "body": "t"}]),
    }[shape]
    result = verify_findings(load_findings(text), review(shop.path, "HEAD~1..HEAD"), shop.path)
    assert result["counts"] == {"findings": 1, "kept": 1, "dropped": 0}


def test_the_cli_verifies_a_file_and_keeps_each_finding_whole(shop, tmp_path):
    from click.testing import CliRunner

    from code_intel.cli import cli

    findings = tmp_path / "findings.json"
    findings.write_text(json.dumps([_at("shop/cart.py", 5, "kept") | {"severity": "high"}, _at("x.py", 1, "gone")]))
    run = CliRunner().invoke(
        cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--format", "json", "--verify", str(findings)]
    )
    out = json.loads(run.output)
    assert out["schema"] == "code-intel.verify/1" and out["counts"] == {"findings": 2, "kept": 1, "dropped": 1}
    assert out["kept"][0]["severity"] == "high" and out["dropped"][0]["verify"]["reason"].startswith("no file x.py")


# -- stage 4 on another reviewer's findings: the family that did not write a finding checks it --------------------


@pytest.fixture
def checkers(monkeypatch):
    """Fake checkers, keeping every prompt: Codex says no to each candidate, Claude says yes."""
    import shutil
    import types

    from code_intel.review import backend, cli

    seen: dict[str, list[str]] = {"codex": [], "claude": []}

    def answering(who, verdict):
        def complete(prompt, _model):
            seen[who].append(prompt)
            n = prompt.count("### candidate ")
            proof = "sum(price(i) for i in items if i)" if verdict == "no" else f"{who} says {verdict}"  # a no quotes shown code
            return json.dumps({"verdicts": [{"id": k, "real": verdict, "proof": proof} for k in range(1, n + 1)]})

        return complete

    monkeypatch.setattr(backend, "codex_complete", answering("codex", "no"))
    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", answering("claude", "yes")))
    monkeypatch.setattr(cli, "shutil", types.SimpleNamespace(which=lambda n: "/bin/codex" if n == "codex" else shutil.which(n)))
    return seen


def _verify(shop, tmp_path, findings, *extra):
    from click.testing import CliRunner

    from code_intel.cli import cli

    path = tmp_path / "findings.json"
    path.write_text(json.dumps(findings))
    argv = ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--format", "json", "--verify", str(path), *extra]
    run = CliRunner().invoke(cli, argv)
    assert run.exit_code == 0, run.output
    return json.loads(run.stdout)


BY_CLAUDE = _at("shop/cart.py", 5, "by claude") | {"reviewer": "claude-opus"}
BY_CODEX = _at("shop/api.py", 5, "by codex: [caller:shop/api.py:5] adds 1 to None") | {"arm": "codex-prompt"}
NO_FAMILY = _at("shop/cart.py", 4, "no family")


def test_each_finding_is_checked_by_the_family_that_did_not_write_it_and_a_no_only_ranks_it_last(shop, tmp_path, checkers):
    out = _verify(shop, tmp_path, [BY_CLAUDE, BY_CODEX, NO_FAMILY])
    assert [f["title"] for f in out["kept"]] == [BY_CODEX["title"], "by claude", "no family"]  # disputed after, never dropped
    assert out["kept"][0]["check"]["by"] == "claude-opus-5-5" and out["dropped"] == []
    disputed = [f for f in out["kept"] if f["disputed"]]
    assert [f["check"]["proof"] for f in disputed] == ["sum(price(i) for i in items if i)"] * 2
    assert out["counts"] == {
        "findings": 3,
        "grounded": 3,
        "rejected": 2,
        "unverified": 0,
        "pre_existing": 0,
        "unreachable": 0,
        "kept": 3,
        "dropped": 0,
    }
    (codex,), (claude,) = checkers["codex"], checkers["claude"]  # one batched call per checking model
    assert "by claude" in codex and "no family" in codex and "by codex" not in codex
    assert "by codex" in claude and "by claude" not in claude


@pytest.mark.parametrize(
    ("extra", "told"),
    [
        ([], ["claude-opus-5-5", "gpt-6.3-astra"]),
        (["--checker", "codex"], ["gpt-6.3-astra"]),
        (["--checker", "claude"], ["claude-opus-5-5"]),
        (["--checker", "none"], []),
        (["--no-model"], []),
    ],
)
def test_each_model_that_checks_findings_is_named_before_any_of_them_is_asked(shop, tmp_path, checkers, monkeypatch, extra, told):
    import click
    from click.testing import CliRunner

    from code_intel.cli import cli
    from code_intel.review import backend

    def marked(complete):
        return lambda *a: click.echo("ASKED", err=True) or complete(*a)

    codex, claude = backend.codex_complete, backend.pick("claude")[1]
    monkeypatch.setattr(backend, "codex_complete", marked(codex))
    monkeypatch.setattr(backend, "pick", lambda _name: ("claude", marked(claude)))
    path = tmp_path / "findings.json"
    path.write_text(json.dumps([BY_CLAUDE, BY_CODEX]))
    argv = ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--verify", str(path), *extra]
    lines = CliRunner().invoke(cli, argv).stderr.splitlines()
    named = [i for i, line in enumerate(lines) if " gets this change, at " in line]
    assert sorted(lines[i].split()[1] for i in named) == told and lines.count("ASKED") == len(told)
    assert all(("OpenAI" in lines[i]) == ("gpt" in lines[i]) and ("Anthropic" in lines[i]) == ("claude" in lines[i]) for i in named)
    assert not told or max(named) < lines.index("ASKED")


def test_a_finding_that_quotes_a_code_intel_fact_shows_the_checker_that_code(shop, tmp_path, checkers):
    _verify(shop, tmp_path, [BY_CODEX])
    assert "code the cited facts point at" in checkers["claude"][0]


@pytest.mark.parametrize("flag", [["--no-model"], ["--checker", "none"]])
def test_without_a_model_or_a_checker_grounding_alone_decides(shop, tmp_path, checkers, flag):
    out = _verify(shop, tmp_path, [BY_CLAUDE, BY_CODEX], *flag)
    assert out["counts"] == {"findings": 2, "kept": 2, "dropped": 0} and "check" not in out["kept"][0]
    assert checkers == {"codex": [], "claude": []}


def test_a_named_checker_checks_every_finding_and_the_kept_keep_their_order(shop, tmp_path, checkers):
    out = _verify(shop, tmp_path, [NO_FAMILY, BY_CLAUDE, BY_CODEX], "--checker", "claude")
    assert [f["title"] for f in out["kept"]] == ["no family", "by claude", BY_CODEX["title"]]
    assert {f["check"]["by"] for f in out["kept"]} == {"claude-opus-5-5"} and checkers["codex"] == []


def test_a_true_claim_the_base_already_had_is_kept_and_flagged_pre_existing(shop, tmp_path, checkers, monkeypatch):
    from code_intel.review import backend

    old = {"verdicts": [{"id": 1, "real": "yes", "new": "no", "severity": "minor", "proof": "return total(items) + 1"}]}
    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", lambda _p, _m: json.dumps(old)))
    out = _verify(shop, tmp_path, [BY_CODEX])
    (f,) = out["kept"]
    assert f["title"] == BY_CODEX["title"] and f["pre_existing"] and not f["disputed"]
    assert f["check"] == {
        "verdict": "yes",
        "by": "claude-opus-5-5",
        "proof": "return total(items) + 1",
        "severity": "minor",
        "new": "no",
        "reachable": "",
    }


def test_a_review_by_claude_is_never_checked_by_claude(shop, checkers):
    from click.testing import CliRunner

    from code_intel.cli import cli

    run = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--checker", "claude"])
    assert run.exit_code == 2 and "--checker claude is for --verify" in run.stderr
