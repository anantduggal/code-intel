"""Public synthetic package. No network or live model calls."""

from __future__ import annotations

from dataclasses import replace

from code_intel.review.crosscheck import _sites, crosscheck, recheck, unchecked
from code_intel.review.engine import review
from code_intel.review.issues import Issue
from code_intel.review.llm import issues_prompt


def _inputs(git_repo, cases):
    """One change of a function for each of the *cases* (the body of its caller, and what is claimed of its input), each in a
    package of its own: the issue of each and what is known of its callers, and the review."""
    repo = git_repo("reader")
    cases = [
        (f"reader_{n}", body, {"name": "_decode", "condition": "none", "param": "value", "extra": "", "decoration": ""} | how)
        for n, (body, how) in enumerate(cases)
    ]
    for does in ("value", "value.strip()"):
        for folder, body, how in cases:
            repo.write(f"{folder}/__init__.py", "")
            repo.write(f"{folder}/conversion.py", f"{how['decoration']}def {how['name']}(value):\n    return {does}\n{how['extra']}")
            uses = f"from {folder}.conversion import {how['name']}\n\ndef parse(raw):\n" + body.replace("_decode", how["name"])
            repo.write(f"{folder}/api.py", uses)
        repo.commit("strip inputs")
    report = review(repo.path, "HEAD~1..HEAD")
    found = []
    for folder, _, how in cases:
        claim = {"parameter": how["param"], "condition": how["condition"]}
        line = how["decoration"].count("\n") + 2
        issue = Issue("major", f"{folder}/conversion.py", line, "Input fails", symbol=how["name"], input_claim=claim)
        view = _sites(report, issue)
        assert view is not None
        result = unchecked(report, [issue], "disabled")
        assert result.kept == [issue] and result.unreachable == int(bool(view.reason))
        assert ("UNREACHABLE INPUT" in issue.why) == bool(view.reason)
        found.append((issue, view))
    return found, report, repo.path


def _input(git_repo, body, **how):
    [(issue, view)], report, path = _inputs(git_repo, [(body, how)])
    return issue, view, report, path


def test_input_proof_keeps_the_finding_with_builder_and_caller(git_repo):
    issue, view, _, _ = _input(git_repo, '    value = "ready"\n    return _decode(value=value)\n')
    assert issue.proof == "minor" and view.closed
    assert [(e.path, e.line) for e in issue.evidence] == [("reader_0/api.py", 4), ("reader_0/api.py", 5)]
    assert issue.evidence[0].text == 'value = "ready"'
    assert issue.to_dict()["input_claim"] == {"parameter": "value", "condition": "none"}


GUARDS = {"none": "raw is None", "empty": "not raw", "negative": "raw < 0", "zero": "raw == 0"}


def test_terminating_guard_is_evidence(git_repo):
    cases = [(f"    if {test}:\n        return\n    return _decode(raw)\n", {"condition": condition}) for condition, test in GUARDS.items()]
    for (issue, _), test in zip(_inputs(git_repo, cases)[0], GUARDS.values(), strict=True):
        assert issue.proof == "minor" and test in issue.evidence[0].text
        assert issue.evidence[1].text == "return"


READY = "    return _decode('ready')\n"
#: What a caller passes, and what is claimed: the input may come, or nobody can say that it does not.
KEPT = [
    ("    return _decode(None)\n", {}),
    ("    if raw is None:\n        print(raw)\n    return _decode(raw)\n", {}),
    ("    return _decode(*raw)\n", {}),
    ("    value = raw.get('field')\n    return _decode(value)\n", {}),
    ("    if raw:\n        return _decode('ok')\n    return _decode(None)\n", {}),
    ("    return raw\n", {}),
    ("    value: str = raw\n    return _decode(value)\n", {}),
    ("    value = 'ok'\n    return _decode(value := raw)\n", {}),
    (READY, {"param": "wrong"}),
    (READY, {"condition": ["none"]}),
    (READY, {"condition": "malformed"}),
]


def test_possible_or_uncertain_inputs_and_unproved_claims_keep_the_proof(git_repo):
    found = _inputs(git_repo, [*KEPT, (READY, {})])[0]
    assert [issue.proof for issue, _ in found] == ["major"] * len(KEPT) + ["minor"]


def test_public_or_decorated_entry_preserves_external_input(git_repo):
    for issue, view in _inputs(git_repo, [(READY, {"name": "decode"}), (READY, {"decoration": "@register\n"})])[0]:
        assert issue.proof == "major" and view.public


def test_bare_function_reference_prevents_demotion(git_repo):
    issue, view, _, _ = _input(git_repo, "    return _decode('ready')\n", extra="\ncallback = _decode\n")
    assert issue.proof == "major" and not view.closed


def test_show_multiline_builder_without_inferring_its_value(git_repo):
    issue, view, _, _ = _input(git_repo, "    value = raw.get(\n        'field'\n    )\n    return _decode(value)\n")
    assert issue.proof == "major" and "'field'" in view.prompt()


def test_annotated_literal_survives_an_unrelated_constant_assignment(git_repo):
    issue, _, _, _ = _input(git_repo, "    value: str = 'ok'\n    count = 1\n    return _decode(value)\n")
    assert issue.proof == "minor" and issue.evidence[0].line == 4


def test_unshown_arguments_cannot_support_a_demotion(git_repo):
    issue, view, _, _ = _input(git_repo, "    return _decode('" + "x" * 300 + "')\n")
    assert not view.closed and issue.proof == "major"


def test_checker_failure_preserves_the_static_proof_and_marks_the_issue_unverified(git_repo, capsys):
    issue, _, report, repo = _input(git_repo, "    return _decode('ok')\n")
    fresh = replace(issue, proof="major", why="", evidence=[])

    def fail(*_):
        raise RuntimeError("unavailable")

    result = crosscheck(repo, report, [fresh], fail, "checker", "")
    assert result.unreachable == result.unverified == 1 and result.kept == [fresh]
    assert "UNREACHABLE INPUT" in fresh.why and result.error == "the error output has the reason"
    assert "unavailable" in capsys.readouterr().err


def test_verify_routes_through_the_same_static_proof_without_a_checker(git_repo):
    issue, _, report, repo = _input(git_repo, "    return _decode('ok')\n")
    raw = {"path": issue.path, "line": issue.line, "title": issue.what, "input_claim": issue.input_claim}
    result = recheck({"kept": [raw], "counts": {}, "dropped": []}, repo, report, "", lambda _: None)
    assert result["counts"]["unreachable"] == 1 and result["kept"][0]["input_evidence"]["lines"]
    for proven in ({"proof": "blocker", "severity": "low"}, {"severity": "blocker"}):  # a saved review, and one from before `proof`
        result = recheck({"kept": [raw | proven], "counts": {}, "dropped": []}, repo, report, "", lambda _: None)
        assert result["counts"]["unreachable"] == 0


def test_only_the_graph_review_requests_entry_conditions():
    assert "input_claim" in issues_prompt(3)
    assert "input_claim" not in issues_prompt(3, facts=False)


def test_a_checker_cannot_overrule_a_call_that_passes_the_claimed_input(git_repo):
    issue, _, report, repo = _input(git_repo, "    return _decode(None)\n")
    reply = '{"verdicts":[{"id":1,"real":"yes","reachable":"no","proof":"return _decode(None)"}]}'
    result = crosscheck(repo, report, [issue], lambda *_: reply, "checker", "")
    assert not result.unreachable and issue.proof == "major"


def test_proved_blocker_is_never_demoted_by_an_input_claim(git_repo):
    issue, _, report, _ = _input(git_repo, "    return _decode('ok')\n")
    blocker = replace(issue, proof="blocker", why="proved", evidence=[])
    result = unchecked(report, [blocker], "disabled")
    assert result.unreachable == 0 and result.kept == [blocker]
    assert blocker.proof == "blocker" and blocker.why == "proved"
