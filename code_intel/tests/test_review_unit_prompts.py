"""The prompts of a unit review (code_intel/review/unit_prompts.py): one unit, one general question set, an answer
whose shape the review reads; and one verification call per finding."""

from __future__ import annotations

import json
import re

import pytest

from code_intel.review import unit_prompts as up

UNIT = {
    "unit": "shop.cart.total (shop/cart.py:1-4)",
    "diff": "@@ -1,2 +1,4 @@\n def total(items):\n+    if not items:\n+        return None\n     return sum(items)",
    "body": "1 | def total(items):\n2 |     if not items:\n3 |         return None\n4 |     return sum(items)",
    "description": "An empty cart has no total.",
}
BASE_BODY = "    1 | def total(items):\n    2 |     return sum(items)"  # the unit before the change
GRAPH = {"callers": "shop/api.py:5 in checkout:  return total(items) + 1", "callees": "", "tests": "", "linked": ""}


def _schema(prompt: str) -> dict:
    line = prompt.split('"answers" first:\n', 1)[1].splitlines()[0]
    filled = re.sub(r"<[^>]*>", "0", line).replace('"bug" | "no bug"', '"bug"')
    return json.loads(filled)


def test_a_unit_prompt_asks_every_question_and_the_answer_has_one_line_per_question_then_the_issues():
    prompt = up.unit_prompt(**UNIT, **GRAPH)

    assert all(f"{n}. {text}" in prompt for n, (_, text) in enumerate(up.UNIT_QUESTIONS, 1))
    schema = _schema(prompt)
    assert list(schema) == ["answers", "verdict", "issues"]
    assert list(schema["answers"]) == [key for key, _ in up.UNIT_QUESTIONS]
    assert set(schema["issues"][0]) == {"path", "line", "symbol", "what", "confidence", "severity", "evidence", "fix"}
    assert set(schema["issues"][0]["evidence"][0]) == {"kind", "path", "line", "text"}


def test_with_the_graph_an_empty_part_reads_none_found_and_without_it_the_context_is_one_fixed_sentence():
    with_graph = up.unit_prompt(**UNIT, **GRAPH)
    without = up.unit_prompt(**UNIT, callers=None, callees=None, tests=None, linked=None)  # the ablation, on purpose

    assert GRAPH["callers"] in with_graph and with_graph.count(up.NONE_FOUND) == 3
    assert up.NO_CONTEXT in without and "Callers, each" not in without and up.NONE_FOUND not in without
    assert with_graph.replace(up.CONTEXT.split("\n", 1)[0], "").count("\n") > without.count("\n")  # the block alone differs
    assert without.split(up.NO_CONTEXT)[0] == with_graph.split("What code-intel shows")[0]


def test_code_with_braces_is_shown_as_it_is_and_an_empty_description_says_so():
    prompt = up.unit_prompt(**{**UNIT, "body": "1 | x = {'a': f'{y}'}", "description": " "}, **GRAPH)

    assert "1 | x = {'a': f'{y}'}" in prompt and "(none given)" in prompt


def test_the_verify_prompt_asks_if_the_finding_is_wrong_at_the_head_and_at_the_base_with_code_intels_evidence():
    finding = {"finding": "total returns None for an empty cart (shop/cart.py:3)", "code": "3 | return None"}
    cited = "shop/api.py:5 in checkout:  return total(items) + 1"

    prompt = up.verify_prompt(**finding, body=UNIT["body"], base_body=BASE_BODY, diff=UNIT["diff"], evidence=cited)
    ablation = up.verify_prompt(**finding, body=UNIT["body"], base_body=BASE_BODY, diff=UNIT["diff"], evidence=None)

    example = prompt.split("nothing else:\n", 1)[1]
    answer = json.loads(re.sub(r"<[^>]*>", "", example).replace('"yes" | "no" | "unsure"', '"no"'))
    assert answer == {"wrong_at_this_commit": "no", "proof": "", "at_base": "no"}  # at the head, and paired at the base
    assert cited in prompt and "shop/cart.py:3" in prompt and up.NO_EVIDENCE in ablation and cited not in ablation
    assert BASE_BODY in prompt and BASE_BODY in ablation  # the base is the change's own code: both arms see it


def test_a_unit_new_in_the_change_says_its_base_is_not_shown():
    prompt = up.verify_prompt(finding="f", code="c", body=UNIT["body"], base_body="", diff=UNIT["diff"], evidence="")

    assert up.NO_BASE_BODY in prompt


def test_code_intels_context_cannot_be_left_out_by_omission():
    with pytest.raises(TypeError):
        up.unit_prompt(**UNIT)  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError):
        up.verify_prompt(finding="f", code="c", body="b", base_body="", diff="d")  # pyright: ignore[reportCallIssue]


#: one row of each optional part, as its builder writes it
ROWS = {
    "callee_contracts": "total (shop/cart.py:1), called at shop/api.py:5:\n    def total(items):\n    returns at 3: return None",
    "contracts": "pkg.fetch (site-packages/pkg/api.py:62)\n    def fetch(url, params=None, **kwargs)\n    raises: ValueError",
    "fields": "shop/jobs.py:6 in fill_thumbnail writes .thumbnail_url:  video.thumbnail_url = url",
    "siblings": "shop/report.py:9 in summary calls total:  value = total(items) or 0",
}


def _with(**parts: str | None) -> str:
    """The unit's prompt with the given optional parts and code-intel's context."""
    return up.unit_prompt(
        **UNIT,
        **GRAPH,
        callee_contracts=parts.get("callee_contracts"),
        contracts=parts.get("contracts"),
        fields=parts.get("fields"),
        siblings=parts.get("siblings"),
    )


@pytest.mark.parametrize("key", sorted(ROWS))
def test_an_optional_part_is_shown_only_when_it_holds_rows_and_otherwise_changes_nothing(key):
    plain = up.unit_prompt(**UNIT, **GRAPH)
    shown = _with(**{key: ROWS[key]})
    title, rule = next((t, r) for k, t, r in up.EXTRA_PARTS if k == key)

    assert _with(**{key: None}) == plain == _with(**{key: " "})
    assert title in shown and ROWS[key] in shown and rule in shown and title not in plain
    assert shown.index(GRAPH["callers"]) < shown.index(title) < shown.index(ROWS[key]) < shown.index("Answer each question")


def test_all_optional_parts_follow_the_context_in_one_fixed_order():
    shown = _with(**ROWS)

    at = [shown.index(ROWS[key]) for key, _, _ in up.EXTRA_PARTS]
    assert at == sorted(at) and len(up.EXTRA_PARTS) == len(ROWS)
