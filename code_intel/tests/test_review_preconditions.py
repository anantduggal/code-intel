"""Public synthetic package. No network or live model calls."""

from __future__ import annotations

from dataclasses import replace

import pytest

from code_intel.review.crosscheck import _sites, crosscheck, recheck, unchecked
from code_intel.review.engine import review
from code_intel.review.issues import Issue
from code_intel.review.llm import issues_prompt


def _input(git_repo, body, *, name="_decode", condition="none", param="value", extra="", decoration=""):
    repo = git_repo("reader")
    repo.write("reader/__init__.py", "")
    prefix = f"{decoration}def {name}(value):\n"
    repo.write("reader/conversion.py", prefix + "    return value\n" + extra)
    repo.write("reader/api.py", f"from reader.conversion import {name}\n\ndef parse(raw):\n" + body.replace("_decode", name))
    repo.commit("base")
    repo.write("reader/conversion.py", prefix + "    return value.strip()\n" + extra)
    repo.commit("strip inputs")
    report = review(repo.path, "HEAD~1..HEAD")
    claim = {"parameter": param, "condition": condition}
    issue = Issue("major", "reader/conversion.py", prefix.count("\n") + 1, "Input fails", symbol=name, input_claim=claim)
    view = _sites(report, issue)
    assert view is not None
    result = unchecked(report, [issue], "disabled")
    assert result.kept == [issue] and result.unreachable == int(bool(view.reason))
    assert ("UNREACHABLE INPUT" in issue.why) == bool(view.reason)
    return issue, view, report, repo.path


def test_input_proof_keeps_the_finding_with_builder_and_caller(git_repo):
    issue, view, _, _ = _input(git_repo, '    value = "ready"\n    return _decode(value=value)\n')
    assert issue.proof == "minor" and view.closed
    assert [(e.path, e.line) for e in issue.evidence] == [("reader/api.py", 4), ("reader/api.py", 5)]
    assert issue.evidence[0].text == 'value = "ready"'
    assert issue.to_dict()["input_claim"] == {"parameter": "value", "condition": "none"}


@pytest.mark.parametrize(
    ("condition", "test"), [("none", "raw is None"), ("empty", "not raw"), ("negative", "raw < 0"), ("zero", "raw == 0")]
)
def test_terminating_guard_is_evidence(git_repo, condition, test):
    issue, _, _, _ = _input(git_repo, f"    if {test}:\n        return\n    return _decode(raw)\n", condition=condition)
    assert issue.proof == "minor" and test in issue.evidence[0].text
    assert issue.evidence[1].text == "return"


@pytest.mark.parametrize(
    "body",
    [
        "    return _decode(None)\n",
        "    if raw is None:\n        print(raw)\n    return _decode(raw)\n",
        "    return _decode(*raw)\n",
        "    value = raw.get('field')\n    return _decode(value)\n",
        "    if raw:\n        return _decode('ok')\n    return _decode(None)\n",
        "    return raw\n",
        "    value: str = raw\n    return _decode(value)\n",
        "    value = 'ok'\n    return _decode(value := raw)\n",
    ],
)
def test_possible_or_uncertain_inputs_keep_the_proof(git_repo, body):
    assert _input(git_repo, body)[0].proof == "major"


@pytest.mark.parametrize("kwargs", [{"name": "decode"}, {"decoration": "@register\n"}])
def test_public_or_decorated_entry_preserves_external_input(git_repo, kwargs):
    issue, view, _, _ = _input(git_repo, "    return _decode('ready')\n", **kwargs)
    assert issue.proof == "major" and view.public


def test_bare_function_reference_prevents_demotion(git_repo):
    issue, view, _, _ = _input(git_repo, "    return _decode('ready')\n", extra="\ncallback = _decode\n")
    assert issue.proof == "major" and not view.closed


@pytest.mark.parametrize(("param", "condition"), [("wrong", "none"), ("value", ["none"]), ("value", "malformed")])
def test_unknown_argument_or_unproved_condition_is_never_demotion(git_repo, param, condition):
    issue, _, _, _ = _input(git_repo, "    return _decode('ready')\n", condition=condition, param=param)
    assert issue.proof == "major"


def test_show_multiline_builder_without_inferring_its_value(git_repo):
    issue, view, _, _ = _input(git_repo, "    value = raw.get(\n        'field'\n    )\n    return _decode(value)\n")
    assert issue.proof == "major" and "'field'" in view.prompt()


def test_annotated_literal_survives_an_unrelated_constant_assignment(git_repo):
    issue, _, _, _ = _input(git_repo, "    value: str = 'ok'\n    count = 1\n    return _decode(value)\n")
    assert issue.proof == "minor" and issue.evidence[0].line == 4


def test_unshown_arguments_cannot_support_a_demotion(git_repo):
    issue, view, _, _ = _input(git_repo, "    return _decode('" + "x" * 300 + "')\n")
    assert not view.closed and issue.proof == "major"


def test_checker_failure_preserves_the_static_proof_and_marks_the_issue_unverified(git_repo):
    issue, _, report, repo = _input(git_repo, "    return _decode('ok')\n")
    fresh = replace(issue, proof="major", why="", evidence=[])

    def fail(*_):
        raise RuntimeError("unavailable")

    result = crosscheck(repo, report, [fresh], fail, "checker", "")
    assert result.unreachable == result.unverified == 1 and result.kept == [fresh]
    assert "UNREACHABLE INPUT" in fresh.why and "unavailable" in result.error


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
