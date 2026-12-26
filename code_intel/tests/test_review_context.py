"""code-intel review-context (code_intel/review/review_context.py): every flag code-intel raises about a change, with
its proof and the code behind it, ranked and fitted to a token budget, in one model-free call."""

from __future__ import annotations

from code_intel.review import review_context
from code_intel.review.certain import certain
from code_intel.review.engine import _merge, review
from code_intel.review.issues import from_graph
from code_intel.review.model import Evidence, Finding

CART = "def total(items):\n    return sum(items)\n"
CART_HEAD = "def total(items):\n    if not items:\n        return None\n    return sum(items)\n"
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) + 1\n"


def _report(git_repo):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    return review(repo.path, "HEAD~1..HEAD")


def test_a_flag_carries_its_proof_outside_the_change_and_the_code_behind_it(git_repo):
    out = review_context.build(_report(git_repo))
    assert out["schema"] == review_context.SCHEMA and out["changed"][0]["symbol"] == "total"
    flag = next(f for f in out["flags"] if f["rule"] == "contract-change")
    assert (flag["kind"], flag["section"], flag["rank"]) == ("contract", "in-pr", 1)
    assert any(p["path"] == "shop/api.py" and not p["in_pr"] for p in flag["proof"])  # a caller the diff does not show
    site = next(i for i in flag["context"] if i["kind"] == "site" and i["path"] == "shop/api.py")
    assert "    5 |     return total(items) + 1" in site["code"]
    assert any(i["kind"] == "definition" and "    3 |         return None" in i["code"] for i in flag["context"])
    assert "context_s" in out["timings"] and out["omitted"] == {"flags": 0, "context_items": 0}
    md = review_context.markdown(out)
    assert f"### [{flag['id']}] WARNING contract-change (contract):" in md and "proof, OUTSIDE the PR: (shop/api.py:5)" in md
    assert f"site ({site['path']}:{site['line']}-{site['end_line']})," in md  # a block of code, as a tool relay keeps it


def test_what_does_not_fit_the_budget_is_counted_and_a_flag_pages_its_context(git_repo):
    report = _report(git_repo)
    full = review_context.build(report)["flags"]
    items = sum(len(f["context"]) + f["more"]["remaining"] for f in full)
    heads = sum(review_context._cost(f | {"context": []}) for f in full)
    mid = review_context.build(report, tokens=heads + 5)  # every flag's head and proof, no code
    assert mid["budget"]["cut"] and [f["id"] for f in mid["flags"]] == [f["id"] for f in full]
    assert all(f["context"] == [] for f in mid["flags"]) and mid["omitted"] == {"flags": 0, "context_items": items} and items > 0
    none = review_context.build(report, tokens=10)  # not even one flag: all counted
    assert none["flags"] == [] and none["omitted"] == {"flags": len(full), "context_items": items}
    first = review_context.build(report)["flags"][0]
    paged = review_context.build(report, flag=first["id"], page=1)["flags"]
    assert [f["id"] for f in paged] == [first["id"]] and paged[0]["context"] == first["context"][: review_context.PAGE]


def test_a_name_that_is_gone_and_used_hundreds_of_times_is_told_with_its_first_places(git_repo):
    """With every place as its proof the flag alone was longer than the whole answer may be, and nobody was told of it. The review looks at each."""
    repo, uses = git_repo("shop"), 400
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART + "\n\ndef weight(items):\n    return 1\n")
    repo.write(
        "shop/api.py",
        "from shop.cart import total\n" + "".join(f"\n\ndef checkout_{n}(items):\n    return total(items) + {n}\n" for n in range(uses)),
    )
    for n in range(25):
        repo.write(f"shop/page_{n}.py", "from shop.cart import total\n")
    repo.commit("cart")
    repo.write("shop/cart.py", "def weight(items):\n    return 1\n")
    repo.commit("nobody adds up")
    report = review(repo.path, "HEAD~1..HEAD")
    for everything in (False, True):
        out = review_context.build(report, every=everything)
        [flag] = [f for f in out["flags"] if f["rule"] == "removed-still-referenced"]
        assert len(flag["proof"]) == 20 and out["omitted"]["flags"] == 0 and f"{uses + 26} reference(s)" in flag["title"]
    [told] = [f for f in report.to_dict()["findings"] if f["rule"] == "removed-still-referenced"]
    assert len(told["evidence"]) == 20 and not {"more", "doubtful"} & {*told, *told["facts"]}
    [issue] = [issue for issue in from_graph(report, with_model=False)[0] if issue.symbol == "total"]
    assert len(issue.fix_at) <= 20  # without a model each import is an issue of its own
    [sure] = certain(report.context)
    pages = {(f"shop/page_{n}.py", 1) for n in range(25)}
    assert {(c.path, c.line) for c in sure.evidence} == {("shop/api.py", 1), *(("shop/api.py", 5 + 4 * n) for n in range(uses))} | pages


def test_two_findings_of_one_name_have_each_place_once():
    def of(first, more):
        rows = ([Evidence("a.py", n, "") for n in some] for some in (first, more))
        return Finding("broken-call", "error", 0.9, "t", "m", "a.py", 1, symbol="a", evidence=next(rows), more=next(rows))

    [one] = _merge([of([1, 2], [3, 4]), of([2, 3], [4, 5])])
    assert ([e.line for e in one.evidence], sorted(e.line or 0 for e in one.more)) == ([1, 2, 3], [4, 5])


def test_the_cli_prints_the_review_context_as_json_or_markdown(git_repo):
    import json

    from click.testing import CliRunner

    from code_intel.cli import cli

    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    res = CliRunner().invoke(cli, ["review-context", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["schema"] == review_context.SCHEMA and any(f["rule"] == "contract-change" for f in data["flags"])
    res = CliRunner().invoke(cli, ["review-context", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--format", "markdown"])
    assert res.exit_code == 0 and res.stdout.startswith("## CODE-INTEL FLAGS: ")


def test_a_generator_adds_flags_and_folds_into_a_flag_by_id_without_repeating_its_proof(git_repo, monkeypatch):
    report = _report(git_repo)
    checks = review_context.build(report, generators=())["flags"]
    base = next(f for f in checks if f["rule"] == "contract-change")

    def wraps(_report):  # a flag that wraps the finding: its own proof again, plus one more context item
        extra = {"kind": "caller", "path": "shop/web.py", "line": 9, "end_line": 9, "symbol": "", "in_pr": False, "why": "w", "code": "x"}
        return [base | {"proof": list(base["proof"]), "context": [*base["context"][:1], extra]}]

    def new(_report):
        return [base | {"id": "f" * 12, "rule": "skill:demo", "kind": "demo", "severity": "info", "proof": [], "context": []}]

    def broken(_report):
        raise RuntimeError("boom")

    out = review_context.build(report, generators=(wraps, new, broken))
    merged = next(f for f in out["flags"] if f["id"] == base["id"])
    assert merged["proof"] == base["proof"] and merged["context"][-1]["path"] == "shop/web.py"
    assert len(merged["context"]) == len(base["context"]) + 1 and "f" * 12 in {f["id"] for f in out["flags"]}
    assert any("flag generator" in n and "RuntimeError: boom" in n for n in out["notes"])  # named, never silent
    monkeypatch.setattr(review_context, "DEFAULT_GENERATORS", ("code_intel.no_such_module:flags",))
    assert review_context.default_generators() == []  # a code-intel without the module still builds the checks' flags
    monkeypatch.setattr(review_context, "default_generators", lambda: [new])
    assert "f" * 12 in {f["id"] for f in review_context.build(report)["flags"]}  # no generators named: the defaults run
    assert "f" * 12 not in {f["id"] for f in review_context.build(report, generators=())["flags"]}


def test_a_generators_items_come_before_callers_and_a_text_item_names_no_site(git_repo):
    import re

    def sites(text):  # the sites a tool relay keeps from a reply: (path:line) or (path:first-last)
        return {f"{m[0]}:{m[1]}" + (f"-{m[2]}" if m[2] else "") for m in re.findall(r"\(([^()\s]+):(\d+)(?:-(\d+))?\)", text)}

    report = _report(git_repo)
    base = next(f for f in review_context.build(report, generators=())["flags"] if f["rule"] == "contract-change")
    caller = {"kind": "caller", "path": "shop/web.py", "line": 9, "end_line": 11, "symbol": "", "in_pr": False, "why": "w", "code": "c"}
    sibling = caller | {"kind": "sibling", "path": "shop/tax.py", "line": 3, "end_line": 8, "why": "a sibling that keeps the practice"}
    history = caller | {
        "kind": "history",
        "path": "shop/cart.py",
        "line": None,
        "end_line": None,
        "why": "the commits",
        "code": "2026-01-02 a fix",
    }

    def gen(_report):
        return [base | {"proof": [], "context": [caller, sibling, history]}]

    flag = next(f for f in review_context.build(report, generators=(gen,))["flags"] if f["id"] == base["id"])
    kinds = [c["kind"] for c in flag["context"]]
    assert kinds.index("sibling") < kinds.index("caller") and kinds.index("history") < kinds.index("caller")
    assert kinds[: len(base["context"])] == [c["kind"] for c in base["context"]]  # its own sites and definition first
    md = review_context.markdown(review_context.build(report, generators=(gen,)))
    assert "history (shop/cart.py), the commits:" in md and "sibling (shop/tax.py:3-8)," in md
    without = review_context.markdown(
        review_context.build(report, generators=(lambda r: [base | {"proof": [], "context": [caller, sibling]}],))
    )
    assert "shop/tax.py:3-8" in sites(md) and sites(md) == sites(without)  # the history item adds no site


def test_a_generator_runs_once_per_report_and_a_block_that_shows_a_site_replaces_it(git_repo):
    report = _report(git_repo)
    base = next(f for f in review_context.build(report, generators=())["flags"] if f["rule"] == "contract-change")
    site = next(c for c in base["context"] if c["kind"] == "site" and c["path"] == "shop/api.py")
    cited = next(p["line"] for p in base["proof"] if p["path"] == "shop/api.py")
    block = site | {"kind": "sibling", "line": cited - 1, "end_line": cited, "why": "its whole function"}  # shows the cited line
    alone = {**base, "id": "a" * 12, "rule": "skill:demo", "proof": [], "context": [], "rank": 0}
    before = {k: (list(v) if isinstance(v, list) else v) for k, v in alone.items()}
    calls: list[int] = []

    def gen(_report):
        calls.append(1)
        return [base | {"proof": [], "context": [block]}, alone]

    first = review_context.build(report, generators=(gen,))
    again = review_context.build(report, generators=(gen,), flag=base["id"])  # a second call: a page, another flag
    assert len(calls) == 1 and alone == before  # once per report; its flags are copied, never changed
    merged = next(f for f in first["flags"] if f["id"] == base["id"])
    assert block in merged["context"] and site not in merged["context"]  # the same lines are not sent twice
    assert [c for c in again["flags"][0]["context"] if c["kind"] == "site"] == [c for c in merged["context"] if c["kind"] == "site"]
    review_context.build(_report(git_repo), generators=(gen,))
    assert len(calls) == 2  # another report runs it again
    contract = next(f for f in report.findings if f.rule == "contract-change")
    assert review_context.flag_of(report, contract, context=False)["context"] == []
    elsewhere = block | {"line": cited + 40, "end_line": cited + 45}  # same file, not the cited line: the site stays
    kept = review_context.build(report, generators=(lambda _r: [base | {"proof": [], "context": [elsewhere]}],))
    assert site in next(f for f in kept["flags"] if f["id"] == base["id"])["context"]


def test_all_keeps_every_context_item_and_a_file_of_it_answers_as_the_review_does(git_repo):
    import json

    report = _report(git_repo)
    base = next(f for f in review_context.build(report, generators=())["flags"] if f["rule"] == "contract-change")
    many = [
        {"kind": "caller", "path": f"shop/m{n}.py", "line": 3, "end_line": 5, "symbol": "", "in_pr": False, "why": "w", "code": f"c{n}"}
        for n in range(review_context.PAGE + 3)
    ]

    def gen(_report):
        return [base | {"id": "many", "rule": "contract-change", "proof": [], "context": many}]

    every = review_context.build(report, generators=(gen,), every=True)
    flag = next(f for f in every["flags"] if f["id"] == "many")
    assert len(flag["context"]) == len(many) and flag["more"]["remaining"] == 0 and every["budget"]["every"]
    full = json.loads(json.dumps(every))  # as a server reads it from the file

    def same(answer, built):
        return (
            json.dumps(answer["flags"], sort_keys=True) == json.dumps(built["flags"], sort_keys=True)
            and answer["omitted"] == built["omitted"]
        )

    for tokens in (review_context.DEFAULT_TOKENS, 200):  # the first page as the review's call gives it, cut or not
        assert same(review_context.answer_from(full, tokens=tokens), review_context.build(report, generators=(gen,), tokens=tokens))
    page2 = review_context.answer_from(full, flag="many", page=2)
    assert same(page2, review_context.build(report, generators=(gen,), flag="many", page=2))
    assert [i["code"] for i in page2["flags"][0]["context"]] == [f"c{n}" for n in range(review_context.PAGE, len(many))]


def test_the_cli_writes_every_flag_whole_with_all_and_refuses_all_with_a_flag(git_repo):
    import json

    from click.testing import CliRunner

    from code_intel.cli import cli

    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    args = ["review-context", "HEAD~1..HEAD", "--repo", str(repo.path), "--no-cache", "--all"]
    res = CliRunner().invoke(cli, args)
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["budget"]["every"] and all(f["more"]["remaining"] == 0 for f in data["flags"])
    res = CliRunner().invoke(cli, [*args, "--flag", data["flags"][0]["id"]])
    assert res.exit_code == 2 and "--all" in res.output
