"""Unit review: one model call per unit with one generic question set, one verify call per finding, and what each did
kept in the report. The unit builder is a stand-in here (its own specs cover it); the models are fakes."""

from __future__ import annotations

import json
import sys
import types
from dataclasses import dataclass, field

import pytest
from click.testing import CliRunner

import code_intel.review as review_pkg
from code_intel.cli import cli
from code_intel.review import backend, unit_pass

CART = "def total(items):\n    return sum(items)\n\n\ndef count(items):\n    return len(items)\n"
CART_HEAD = (
    "def total(items):\n    if not items:\n        return None\n    return sum(items)\n\n\ndef count(items):\n    return len(items) + 0\n"
)


@dataclass
class StandIn:
    id: str
    path: str
    span: tuple[int, int]
    kind: str = "function"
    qual: str = ""
    tokens: int = 40
    cut: list[str] = field(default_factory=list)
    graph: bool = True
    old_body: str = ""

    def fields(self) -> dict[str, str]:
        callers = "shop/api.py:5  return total(items) + 1" if self.graph else ""
        return {
            "unit": f"{self.id} ({self.path}:{self.span[0]}-{self.span[1]})",
            "diff": f"+ changed in {self.id}",
            "body": "    1  def total(items):\n    2      if not items:\n    3          return None",
            "callers": callers,
        }

    def spans(self) -> list[tuple[str, int, int, str]]:
        return [(self.path, self.span[0], self.span[1], "body")]


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    return repo


@pytest.fixture
def units(monkeypatch):
    """The builder's stand-in: two units of shop/cart.py; ``graph`` is recorded as the run asked for it."""
    asked: list[bool] = []

    def review_units(_report, *, repo, graph=True, max_tokens=6000):
        asked.append(graph)
        return [StandIn("total", "shop/cart.py", (1, 4), graph=graph), StandIn("count", "shop/cart.py", (7, 8), graph=graph)], [
            {"path": "README.md", "reason": "not Python"}
        ]

    stub = types.ModuleType("code_intel.review.unit_review")
    stub.review_units = review_units  # pyright: ignore[reportAttributeAccessIssue]
    monkeypatch.setitem(sys.modules, "code_intel.review.unit_review", stub)
    monkeypatch.setattr(review_pkg, "unit_review", stub, raising=False)
    return asked


NONE_TOTAL = {
    "path": "shop/cart.py",
    "line": 3,
    "what": "total() returns None for an empty cart; a caller adding 1 raises TypeError.",
    "evidence": [{"path": "shop/cart.py", "line": 3, "text": "return None"}],
    "fix": "Return 0.",
    "confidence": 8,
}


def test_each_unit_is_asked_alone_with_its_own_fields_and_each_answer_is_marked(shop, units):
    from code_intel.review.engine import review

    prompts: list[str] = []

    def complete(prompt: str, _model: str) -> str:
        prompts.append(prompt)
        if "count (shop/cart.py" in prompt:
            return json.dumps({"verdict": "no bug", "issues": []})
        return json.dumps({"verdict": "bug", "issues": [NONE_TOTAL]})

    ran = unit_pass.run(review(shop.path, "HEAD~1..HEAD"), complete, "m", repo=shop.path, draws=2, workers=1)  # prompts in call order
    assert len(prompts) == 4 and ran.calls == 4  # one call per unit and draw
    assert "+ changed in total" in prompts[0] and "return total(items) + 1" in prompts[0]  # code-intel's callers, in it
    assert "count (shop/cart.py" not in prompts[0] and "total (shop/cart.py" not in prompts[2]  # each unit alone
    assert [(c["path"], c["line"], c["unit"]) for c in ran.issues] == [
        ("shop/cart.py", 3, "total")
    ] * 2  # the checker says that they are one
    assert [(r["id"], r["verdict"], len(r["issues"])) for r in ran.records] == [("total", "bug", 2), ("count", "no bug", 0)]
    assert ran.skipped == [{"path": "README.md", "reason": "not Python"}]


def test_without_the_graph_a_unit_is_its_diff_and_body_alone(shop, units):
    from code_intel.review.engine import review

    prompts: list[str] = []
    unit_pass.run(
        review(shop.path, "HEAD~1..HEAD", graphs=False),
        lambda p, _m: prompts.append(p) or '{"verdict": "no bug"}',
        "m",
        repo=shop.path,
        graph=False,
        workers=1,  # prompts[0] is the first unit's
    )
    assert units == [False] and all("return total(items) + 1" not in p for p in prompts) and "+ changed in total" in prompts[0]


@pytest.mark.parametrize(
    "said, proof, outcome, kept",
    [
        ("yes", "return sum(items)", "dropped", False),  # wrong at this commit, quoting code it was shown
        ("yes", "a line it was not shown", "unquoted-yes", True),
        ("no", "return None", "confirmed", True),
        ("maybe", "", "unsure", True),
    ],
)
def test_one_verify_call_per_finding_drops_it_only_on_a_yes_that_quotes_shown_code(shop, units, said, proof, outcome, kept):
    from code_intel.review.engine import review
    from code_intel.review.issues import Issue

    report = review(shop.path, "HEAD~1..HEAD")
    asked: list[str] = []

    def check(prompt: str, _model: str) -> str:
        asked.append(prompt)
        return json.dumps({"wrong_at_this_commit": said, "proof": proof})

    issue = Issue("minor", "shop/cart.py", 3, NONE_TOTAL["what"])
    made, _ = unit_pass.build_units(report, graph=True, repo=shop.path)
    out, records = unit_pass.verify(shop.path, report, [issue], made, check, "checker-x")
    assert len(asked) == 1 and "shop/cart.py:3: total() returns None" in asked[0]
    assert "    3          return None" in asked[0]  # the head's lines around it, numbered
    assert "shop/api.py:5  return total(items) + 1" in asked[0]  # code-intel's evidence for it: its unit's caller
    assert (len(out) == 1) is kept
    answer = {"wrong_at_this_commit": said, "proof": proof, "at_base": ""}  # as the verify call said it
    assert records == [
        {"unit": "total", "path": "shop/cart.py", "line": 3, "outcome": outcome, "kept": kept, "at_base": "", "answer": answer}
    ]


def test_a_finding_the_verify_call_says_the_base_already_had_is_listed_apart_as_pre_existing(shop, units, monkeypatch):
    def complete(prompt: str, _model: str) -> str:
        found = [NONE_TOTAL] if "total (shop/cart.py" in prompt else []
        return json.dumps({"verdict": "bug" if found else "no bug", "issues": found})

    def check(prompt: str, _model: str) -> str:
        return json.dumps({"wrong_at_this_commit": "no", "proof": "return None", "at_base": "yes"})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    monkeypatch.setattr(backend, "checker", lambda _name: ("fake", check, "checker-x"))
    res = CliRunner().invoke(
        cli,
        ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--units", "--units-only", "--draws", "1", "--format", "json"],
    )
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert [(i["path"], i["line"]) for i in data["pre_existing"]] == [("shop/cart.py", 3)]  # real, not this change's
    assert ("shop/cart.py", 3) not in [(i["path"], i["line"]) for i in data["issues"]]
    total = next(r for r in data["stats"]["units"] if r["id"] == "total")
    assert total["verify"][0]["at_base"] == "yes" and total["verify"][0]["kept"] is True


def test_the_review_command_runs_units_verifies_and_records_each(shop, units, monkeypatch):
    def complete(prompt: str, _model: str) -> str:
        found = [NONE_TOTAL] if "total (shop/cart.py" in prompt else []
        return json.dumps({"verdict": "bug" if found else "no bug", "issues": found})

    def check(prompt: str, _model: str) -> str:
        return json.dumps({"wrong_at_this_commit": "no", "proof": "return None"})

    monkeypatch.setattr(backend, "pick", lambda _name: ("fake", complete))
    monkeypatch.setattr(backend, "checker", lambda _name: ("fake", check, "checker-x"))
    res = CliRunner().invoke(
        cli,
        ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--units", "--units-only", "--draws", "1", "--format", "json"],
    )
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert [(i["path"], i["line"]) for i in data["issues"] if not i.get("candidate")] == [("shop/cart.py", 3)]
    stats = data["stats"]
    assert stats["unit_review"] == stats["unit_review"] | {"graph": True, "units": 2, "skipped": 1, "model_calls": 2, "verify_calls": 1}
    total = next(r for r in stats["units"] if r["id"] == "total")
    assert total["verdict"] == "bug"
    answer = {"wrong_at_this_commit": "no", "proof": "return None", "at_base": ""}
    assert total["verify"] == [{"path": "shop/cart.py", "line": 3, "outcome": "confirmed", "kept": True, "at_base": "", "answer": answer}]


def test_dump_units_prints_every_unit_and_calls_no_model(shop, units, monkeypatch):
    monkeypatch.setattr(backend, "pick", lambda _name: pytest.fail("no model for a dump"))
    res = CliRunner().invoke(
        cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--units", "--dump-units", "--no-graph-context"]
    )
    assert res.exit_code == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["graph"] is False and [u["id"] for u in data["units"]] == ["total", "count"]
    assert data["units"][0]["spans"] == [["shop/cart.py", 1, 4, "body"]] and data["skipped"] == [
        {"path": "README.md", "reason": "not Python"}
    ]


def test_the_unit_flags_need_units_and_units_refuses_the_other_arms(shop):
    for extra in (["--dump-units"], ["--no-graph-context"], ["--units", "--plain"]):
        res = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", *extra])
        assert res.exit_code != 0 and ("needs --units" in res.output or "unit review has its own" in res.output)


def test_the_prompt_module_renders_both_arms_and_the_arm_without_the_graph_passes_none(monkeypatch):
    seen: list[dict] = []
    mod = types.ModuleType("code_intel.review.unit_prompts")
    mod.unit_prompt = lambda **kw: seen.append(kw) or "rendered"  # pyright: ignore[reportAttributeAccessIssue]
    mod.verify_prompt = lambda **kw: f"verify {kw['finding']} {kw['evidence']}"  # pyright: ignore[reportAttributeAccessIssue]
    monkeypatch.setitem(sys.modules, "code_intel.review.unit_prompts", mod)
    monkeypatch.setattr(review_pkg, "unit_prompts", mod, raising=False)
    unit = StandIn("total", "shop/cart.py", (1, 4))
    assert unit_pass.render_unit(unit, graph=True) == "rendered" and unit_pass.render_unit(unit, graph=False) == "rendered"
    with_graph, without = seen
    assert with_graph["callers"].startswith("shop/api.py:5") and with_graph["tests"] == ""  # "" = code-intel found none
    assert [without[k] for k in ("callers", "callees", "tests", "linked")] == [None] * 4  # the other arm: not given
    assert unit_pass.render_verify(finding="f", code="", body="", diff="", evidence="e") == "verify f e"
    assert unit_pass.render_verify(finding="f", code="", body="", diff="", evidence=None) == "verify f None"  # the ablation


def _verify_module(monkeypatch, verify_prompt):
    mod = types.ModuleType("code_intel.review.unit_prompts")
    mod.verify_prompt = verify_prompt  # pyright: ignore[reportAttributeAccessIssue]
    monkeypatch.setitem(sys.modules, "code_intel.review.unit_prompts", mod)
    monkeypatch.setattr(review_pkg, "unit_prompts", mod, raising=False)


def test_the_verify_call_gets_the_units_base_body_and_a_quote_of_it_alone_drops_nothing(shop, monkeypatch):
    from code_intel.review.engine import review
    from code_intel.review.issues import Issue

    seen: list[dict] = []

    def v4(*, finding, code, body, base_body, diff, evidence):  # a prompt module that asks for the base body
        seen.append({"base_body": base_body})
        return f"verify {finding}\nBASE:\n{base_body}"

    _verify_module(monkeypatch, v4)
    report = review(shop.path, "HEAD~1..HEAD")
    changed = StandIn("total", "shop/cart.py", (1, 4), old_body="    1  def total(items):\n    2      return sum(items)")
    new = StandIn("count", "shop/cart.py", (7, 8))  # a new unit: no body before the change
    issues = [Issue("minor", "shop/cart.py", 3, "total() returns None."), Issue("minor", "shop/cart.py", 8, "count is off by one.")]
    said = json.dumps({"wrong_at_this_commit": "yes", "proof": "return sum(items)  # base only"})
    out, records = unit_pass.verify(shop.path, report, issues, [changed, new], lambda _p, _m: said, "checker-x")
    assert [s["base_body"] for s in seen] == [changed.old_body, ""]  # the changed unit's base body; "" for a new one
    # the base body is shown, never quoted from: a "yes" quoting a line only it has keeps the finding
    assert [r["outcome"] for r in records] == ["unquoted-yes", "unquoted-yes"] and len(out) == 2


def test_a_prompt_module_without_a_base_body_is_still_served(shop, monkeypatch):
    from code_intel.review.engine import review
    from code_intel.review.issues import Issue

    def v3(*, finding, code, body, diff, evidence):  # the prompt module before the base body
        return f"verify {finding}"

    _verify_module(monkeypatch, v3)
    report = review(shop.path, "HEAD~1..HEAD")
    unit = StandIn("total", "shop/cart.py", (1, 4), old_body="    1  def total(items):")
    said = json.dumps({"wrong_at_this_commit": "no", "proof": "return None"})
    out, records = unit_pass.verify(shop.path, report, [Issue("minor", "shop/cart.py", 3, "x")], [unit], lambda _p, _m: said, "c")
    assert len(out) == 1 and records[0]["outcome"] == "confirmed"


@dataclass
class Shown:
    """A unit by the lines it shows: (path, first, last, part) as the builder's spans() gives them."""

    id: str
    shown: list[tuple[str, int, int, str]]
    kind: str = "function"

    def fields(self) -> dict[str, str]:
        return {"unit": self.id, "diff": "", "body": ""}

    def spans(self) -> list[tuple[str, int, int, str]]:
        return self.shown


def test_a_finding_is_placed_in_the_unit_that_shows_its_line_on_its_side():
    from code_intel.review.issues import Issue

    gone = Shown("gone", [("pkg/m.py", 3, 6, "base-body"), ("pkg/m.py", 4, 4, "base-diff"), ("pkg/uses.py", 5, 5, "caller")], "removed")
    user = Shown("use", [("pkg/uses.py", 1, 9, "body"), ("pkg/uses.py", 2, 2, "diff")])
    caller_of_user = Shown("other", [("pkg/uses.py", 7, 7, "caller")])
    place = lambda path, line, side="": unit_pass._unit_of([gone, caller_of_user, user], Issue("minor", path, line, "x", side=side))  # noqa: E731
    assert place("pkg/m.py", 4, "LEFT") is gone  # a removed line: the unit that shows it at the base
    assert place("pkg/m.py", 4) is None  # the same number at the head is another line
    assert place("pkg/uses.py", 7) is user  # its own body wins over a neighbour that shows the line as a caller
    assert place("pkg/uses.py", 5) is user and unit_pass._unit_of([gone], Issue("minor", "pkg/uses.py", 5, "x")) is gone
    assert place("pkg/uses.py", 20) is None


def test_the_verify_call_of_a_finding_on_a_removed_line_reads_the_base_numbered_as_base(git_repo):
    from code_intel.review.engine import review
    from code_intel.review.issues import Issue

    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", "def total(items):\n    items = [i for i in items if i]\n    return sum(items)\n")
    repo.commit("cart")
    repo.write("shop/cart.py", "def total(items):\n    return sum(items)\n")
    repo.commit("a falsy item counts again")
    report = review(repo.path, "HEAD~1..HEAD")
    made, _ = unit_pass.build_units(report, graph=True, repo=repo.path)
    asked: list[str] = []

    def check(prompt: str, _model: str) -> str:
        asked.append(prompt)
        return json.dumps({"wrong_at_this_commit": "yes", "proof": "return sum(items)"})

    issue = Issue("minor", "shop/cart.py", 2, "The filter of falsy items is gone.", side="LEFT")
    out, records = unit_pass.verify(repo.path, report, [issue], made, check, "checker-x")
    assert "[base: " in asked[0] and "   b2      items = [i for i in items if i]" in asked[0]  # the base's line 2
    assert records[0]["unit"] == "shop/cart.py:total:Function"  # placed through the unit's base-diff span
    assert records[0]["outcome"] == "dropped"  # "return sum(items)" is shown (base line 3 and the head body)


@pytest.mark.parametrize(
    "proof, quoted",
    [
        ("return None", True),  # a whole shown line
        ("if not items:", True),  # a whole line of the diff, its numbering left out
        ("return  sum(items)", True),  # whitespace aside, eight characters and more of a line
        ("pass", True),  # short, but a whole shown line
        ("return", False),  # a fragment of a line quotes nothing
        ("3", False),  # nor a line number
        (")", False),
        ("return None\nreturn sum(items)", False),  # one line, not two
        ("total(items) + 1", True),  # code-intel's evidence line is quotable too
        ("    3          return None", True),  # copied from the window with its number, "exactly as shown"
        ("4 |     return sum(items)", True),  # from the body, with its number
        ("2 +      if not items:", True),  # from the diff, with its number and mark
        ("3          return", False),  # a numbered fragment is still a fragment
        ("9          return None", True),  # the number is not checked, the code is
        ("1 + offset", True),  # code that starts with a number, quoted bare: a whole shown line
        ("7  1 + offset", True),  # the same line copied with its own number
    ],
)
def test_a_proof_quotes_shown_code_only_as_a_whole_line_or_eight_characters_of_one(proof, quoted):
    shown = "\n".join(
        [
            "    2      if not items:\n    3          return None\n    4      pass\n    7  1 + offset",  # the window
            "shop/api.py:5 in checkout:  return total(items) + 1",  # the evidence
            "    1 | def total(items):\n    4 |     return sum(items)",  # the body
            "     2 +      if not items:",  # the diff
        ]
    )
    assert unit_pass._quoted(" ".join(proof.split()), shown) is quoted  # as verify() passes it: whitespace joined


@pytest.mark.parametrize(
    "proof",
    [
        "return compute(items, rate)",  # the code alone
        "12      return compute(items, rate)",  # the window's line, copied with its number
        "12  return compute(items, rate)",
        "12 return compute(items, rate)",
        "12 +      return compute(items, rate)",  # a diff line, with its number and mark
    ],
)
def test_a_proof_copied_exactly_as_shown_with_its_numbering_counts_as_quoted(proof):
    shown = "\n".join(
        [
            "   12      return compute(items, rate)",  # the window, as _around writes it
            "  b12 |     return compute(items)",  # a base body line
            "   12 +      return compute(items, rate)",  # a diff line
        ]
    )
    assert unit_pass._quoted(" ".join(proof.split()), shown)


@pytest.mark.parametrize(
    "proof",
    [
        "b12 |     return compute(items)",  # a base body line, with its number
        "return compute(items)",  # the same, bare
        "b12 -      return compute(items)",  # a removed diff line
        "b12  return compute(items)",  # a LEFT finding's base window line
    ],
)
def test_a_proof_quoting_only_base_rows_quotes_nothing_at_this_commit(proof):
    shown = "\n".join(
        [
            "[base: these lines as they were before the change; the change removed the finding's line]",
            "  b12  return compute(items)",  # a LEFT finding's window, as _around writes it
            "  b12 |     return compute(items)",  # a removed unit's body
            "  b12 -      return compute(items)",  # the diff's removed line
            "   12 +      return compute(items, rate)",  # the head line that replaced it
        ]
    )
    assert not unit_pass._quoted(" ".join(proof.split()), shown)  # the code before the change proves nothing now


def test_a_yes_quoting_the_window_line_with_its_number_drops_the_finding(shop, units):
    from code_intel.review.engine import review
    from code_intel.review.issues import Issue

    report = review(shop.path, "HEAD~1..HEAD")
    made, _ = unit_pass.build_units(report, graph=True, repo=shop.path)
    said = json.dumps({"wrong_at_this_commit": "yes", "proof": "    3          return None"})  # copied as shown
    out, records = unit_pass.verify(shop.path, report, [Issue("minor", "shop/cart.py", 3, "x")], made, lambda _p, _m: said, "c")
    assert out == [] and records[0]["outcome"] == "dropped"


def test_a_units_claim_names_its_unit_unless_the_model_named_a_symbol():
    unit = StandIn("shop/cart.py:total:Function", "shop/cart.py", (1, 4), qual="total")
    module = StandIn("shop/cart.py:<module>", "shop/cart.py", (1, 2), qual="<module>")
    claim = {"path": "shop/api.py", "line": 5, "what": "checkout adds 1 to None"}
    assert unit_pass._claim(claim, unit) == claim | {"symbol": "total", "unit": unit.id}  # about the change, by its unit
    assert unit_pass._claim(claim | {"symbol": "checkout"}, unit)["symbol"] == "checkout"  # the model's own stands
    assert "symbol" not in unit_pass._claim(claim, module)  # a module block names no symbol


def test_code_intels_own_findings_are_not_put_to_the_verifier(shop, units):
    from code_intel.review.engine import review
    from code_intel.review.issues import Issue

    report = review(shop.path, "HEAD~1..HEAD")
    made, _ = unit_pass.build_units(report, graph=True, repo=shop.path)
    proved = Issue("blocker", "shop/cart.py", 3, "a removed name is still imported", source="graph")
    merged = Issue("major", "shop/cart.py", 2, "the model's sentence on a graph finding", source="model+graph")
    asked: list[str] = []
    said = json.dumps({"wrong_at_this_commit": "yes", "proof": "return None"})  # would drop a model claim
    out, records = unit_pass.verify(shop.path, report, [proved, merged], made, lambda p, _m: asked.append(p) or said, "c")
    assert asked == [] and out == [proved, merged]  # no call; a model's judgement never removes code-intel's own
    assert [(r["outcome"], r["kept"]) for r in records] == [("graph", True), ("graph", True)]


@pytest.mark.parametrize(
    "proof, quoted",
    [
        ("shop/cart.py", False),  # the body's path line
        ("ITS DIRECT CALLERS:", False),  # a heading
        ("… 3 lines …", False),  # a gap row
        ("flag [4b5c1189891a] contract-change (shop/cart.py:3): `total` now returns None", False),  # a flag row
        ("[base: these lines as they were before the change]", False),  # the base window's heading
        ("return total(items) + 1", True),  # the code of a caller row
        ("total = compute(items)", True),  # either side of a callee row
        ("def compute(items):", True),
    ],
)
def test_a_proof_quotes_code_rows_only_never_a_path_heading_flag_or_gap(proof, quoted):
    shown = "\n".join(
        [
            "[base: these lines as they were before the change]",
            "   b2  return sum(items)",
            "ITS DIRECT CALLERS:",
            "shop/api.py:5 in checkout:  return total(items) + 1",
            "ITS DIRECT CALLEES:",
            "shop/cart.py:3:  total = compute(items)  ->  shop/calc.py:9:  def compute(items):",
            "flag [4b5c1189891a] contract-change (shop/cart.py:3): `total` now returns None",
            "shop/cart.py",
            "    1 | def total(items):",
            "      … 3 lines …",
        ]
    )
    assert unit_pass._quoted(" ".join(proof.split()), shown) is quoted


def test_the_flags_a_verify_call_is_shown_are_those_on_the_findings_side():
    from code_intel.review.issues import Issue
    from code_intel.review.model import Finding, Report

    def flag(line: int, side: str, rule: str) -> Finding:
        return Finding(rule, "warning", 0.9, rule, "", "shop/m.py", line, side)

    flags = [flag(5, "LEFT", "removed-still-referenced"), flag(5, "RIGHT", "contract-change")]
    report = Report("base", "head", "a" * 40, "b" * 40, findings=flags)
    gone = Shown("gone", [("shop/m.py", 5, 6, "base-body")], "removed")
    gone.span = (5, 6)  # pyright: ignore[reportAttributeAccessIssue]
    at_base = unit_pass.evidence(report, gone, Issue("minor", "shop/m.py", 5, "x", side="LEFT"), graph=True) or ""
    assert "removed-still-referenced" in at_base and "contract-change" not in at_base  # base lines: base flags only
    at_head = unit_pass.evidence(report, None, Issue("minor", "shop/m.py", 5, "x"), graph=True) or ""
    assert "contract-change" in at_head and "removed-still-referenced" not in at_head


def test_a_unit_reply_with_no_answer_is_asked_once_more_and_twice_stops_the_review(shop, units, capsys):
    from code_intel.review.engine import review

    cut = '{"verdict": "bug", "issues": [{"path": "shop/cart.py", "line": 3, "what": "total() returns None"}, {"pa'
    replies = [cut, json.dumps({"verdict": "bug", "issues": [NONE_TOTAL]}), json.dumps({"verdict": "no bug", "issues": []})]
    ran = unit_pass.run(
        review(shop.path, "HEAD~1..HEAD"), lambda _p, _m: replies.pop(0), "m", repo=shop.path, workers=1
    )  # replies in call order
    assert (ran.calls, ran.retries) == (3, 1) and [c["line"] for c in ran.issues] == [3]  # the second reply is read
    with pytest.raises(RuntimeError, match="every unit failed; the first: its answer could not be read"):
        unit_pass.run(review(shop.path, "HEAD~1..HEAD"), lambda _p, _m: "I could not finish.", "m", repo=shop.path)
    assert "no readable answer for the unit total, asked twice: 'I could not finish.'" in capsys.readouterr().err
    with pytest.raises(RuntimeError, match="could not be read"):  # an object with neither a verdict nor issues is no answer
        unit_pass.run(review(shop.path, "HEAD~1..HEAD"), lambda _p, _m: '{"note": "see above"}', "m", repo=shop.path)


def test_one_replys_claims_a_line_apart_are_two(shop, units):
    from code_intel.review.engine import review

    near = NONE_TOTAL | {"line": 4, "what": "another bug, a line lower"}
    reply = json.dumps({"verdict": "bug", "issues": [NONE_TOTAL, near]})
    ran = unit_pass.run(review(shop.path, "HEAD~1..HEAD"), lambda _p, _m: reply, "m", repo=shop.path)
    total = next(r for r in ran.records if r["id"] == "total")
    assert {i["line"] for i in total["issues"]} == {3, 4}


def test_each_unit_records_the_models_answer_to_each_question_one_short_line_per_draw(shop, units, monkeypatch):
    """Recording only: a miss can then be read for whether the model answered the question that covers it. Each
    answered draw keeps its reply's "answers", one line per question key it answered, whitespace collapsed and capped,
    in draw order; a reply with no answers object records an empty one. A unit no draw answered records nothing new
    (its draws are in "failed"). The prompts sent are the same with the record or without it, and the run differs
    only by the new key."""
    from code_intel.review.engine import review

    def complete(prompt: str, _model: str) -> str:
        if "count (shop/cart.py" in prompt:
            raise RuntimeError("the model is down")  # every call of this unit fails
        draw = sum("total (shop/cart.py" in p for p in prompts)
        prompts.append(prompt)
        return json.dumps(
            [
                {
                    "answers": {"logic": "Checked the empty case:\n  it returns None.", "callers": "x" * 1000},
                    "verdict": "no bug",
                    "issues": [],
                },
                {"answers": {"logic": "fine", "state": ""}, "verdict": "no bug", "issues": []},
                {"answers": {f"q{n}": "a" for n in range(30)}, "verdict": "no bug", "issues": []},
                {"verdict": "no bug", "issues": []},
            ][draw]
        )

    monkeypatch.setattr(unit_pass, "UNIT_RETRY_WAIT", 0.0)
    prompts: list[str] = []
    ran = unit_pass.run(review(shop.path, "HEAD~1..HEAD"), complete, "m", repo=shop.path, draws=4, workers=1)
    total, count = (next(r for r in ran.records if r["id"] == u) for u in ("total", "count"))
    cap = unit_pass.UNIT_ANSWER_CHARS
    assert total["answers"] == [
        {"logic": "Checked the empty case: it returns None.", "callers": "x" * cap},
        {"logic": "fine", "state": ""},  # exactly the keys it answered
        {f"q{n}": "a" for n in range(unit_pass.UNIT_ANSWER_KEYS)},  # a bounded record, whatever the reply holds
        {},
    ]
    assert "answers" not in count and count["failed"]

    sent, recorded = prompts, ran.records
    prompts = []
    monkeypatch.setattr(unit_pass, "_answers", lambda _reply: {})  # as if nothing were recorded
    again = unit_pass.run(review(shop.path, "HEAD~1..HEAD"), complete, "m", repo=shop.path, draws=4, workers=1)
    assert prompts == sent  # the record changes nothing the model is asked
    strip = [{k: v for k, v in r.items() if k not in ("answers", "seconds")} for r in recorded]
    assert strip == [{k: v for k, v in r.items() if k not in ("answers", "seconds")} for r in again.records]
