"""One bad character in a model's answer costs no finding."""

from __future__ import annotations

import json

import pytest

from code_intel.review.crosscheck import _verdicts
from code_intel.review.design import parse_design
from code_intel.review.llm import parse_findings, parse_issues, parse_walk
from code_intel.review.verify import load_findings

PARSERS = [
    ("issues", parse_issues),
    ("findings", parse_findings),
    ("walk", parse_walk),
    ("design", parse_design),
    ("issues", load_findings),
]
HALF = r"`s[:1]` is `\ud83d`, `\uDE00` alone, whole \ud83d\ude00"


@pytest.mark.parametrize(("key", "parse"), PARSERS)
@pytest.mark.parametrize("quoted", [r"`\x1b[31m\d+`", HALF])
def test_code_quoted_with_an_escape_that_json_refuses_or_nothing_can_print_costs_no_finding(key, parse, quoted):
    """``ensure_ascii=False`` and ``encode`` are what printing and sending do."""
    found = parse(f'{{"{key}": [{{"what": "{quoted}", "title": "{quoted}", "path": "a.py", "line": 1}}]}}')
    assert len(found) == 1 and json.dumps(found, ensure_ascii=False).encode()


def test_the_code_is_read_as_the_model_wrote_it():
    assert parse_issues(r'{"issues": [{"what": "`\x1b[31m\tb` and `\d+`, a real \\ and \u00e9"}]}')[0]["what"] == (
        "`\\x1b[31m\tb` and `\\d+`, a real \\ and é"
    )
    assert parse_issues(f'```json\n[{{"what": "{HALF}"}}]\n```')[0]["what"] == "`s[:1]` is `\\ud83d`, `\\uDE00` alone, whole \U0001f600"


@pytest.mark.parametrize("quoted", [r"DIGITS = re.compile(r'\d+')", HALF])
def test_a_line_that_the_checking_model_quotes_costs_no_verdict(quoted):
    answer = f'{{"verdicts": [{{"id": 1, "real": "no", "proof": "{quoted}"}}, {{"id": 2, "real": "yes", "proof": "x"}}]}}'
    verdicts = _verdicts(answer)
    assert {n: v.real for n, v in verdicts.items()} == {1: "no", 2: "yes"} and verdicts[1].proof.encode()
