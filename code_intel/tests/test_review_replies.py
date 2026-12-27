"""One bad character in a model's answer costs no finding."""

from __future__ import annotations

import json
import subprocess

import pytest

from code_intel.review import backend
from code_intel.review.accepted import _rows
from code_intel.review.after import _object
from code_intel.review.backend import UnreadAnswer
from code_intel.review.crosscheck import _verdicts
from code_intel.review.design import parse_design
from code_intel.review.llm import parse_findings, parse_issues, parse_walk
from code_intel.review.verify import load_findings
from code_intel.tests.test_review_issues import plays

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


ROW = '{"issues":[{"path":"a.py","line":3,"what":"a \\"b\\" ]","evidence":["x"]}'


@pytest.mark.parametrize(
    ("answer", "many"),
    [
        (f"{ROW}]}}", 1),
        (ROW, 1),  # two of sixteen real answers ended one bracket too early
        (f"{ROW}]", 1),
        (f"Here: {ROW}]}} done", 1),
        (f"{ROW},{ROW[11:]}", 2),
        ('{"issues":[]}', 0),
        ('{"issues":[', 0),
        (ROW[:20], 0),
        (f'{ROW},{{"what":"cut', 1),
        (f"{ROW},", 1),
        ('{"issues":[{"what":"a","line":12', 0),  # of 123, say
        ("", 0),
        ("no", 0),
    ],
)
def test_an_answer_that_lacks_only_its_last_brackets_is_read(answer, many):
    """Of one that breaks off inside of a sentence or behind a comma, the finished ones are read: nobody knows how many it lacks."""
    assert len(parse_issues(answer)) == many


def test_every_reader_of_an_answer_takes_one_without_its_last_bracket_and_with_a_bad_escape():
    assert _rows(r'{"answers": [{"id": 1, "named": "yes", "words": "it is \d"}]') == {1: ("yes", r"it is \d")}
    assert _object(r'{"problems": [{"id": 1, "how": "by \d"}]') == {"problems": [{"id": 1, "how": r"by \d"}]}
    assert _verdicts(r'{"verdicts": [{"id": 1, "real": "no", "proof": "\d"}]')[1].real == "no"
    assert parse_design(r'{"design": [{"choice": "\d"}]') == [{"choice": r"\d"}]
    for read in (_rows, _object):
        with pytest.raises(UnreadAnswer):
            read('{"answers": [{"id": 1')


@pytest.mark.parametrize("quoted", [r"DIGITS = re.compile(r'\d+')", HALF])
def test_a_line_that_the_checking_model_quotes_costs_no_verdict(quoted):
    answer = f'{{"verdicts": [{{"id": 1, "real": "no", "proof": "{quoted}"}}, {{"id": 2, "real": "yes", "proof": "x"}}]}}'
    verdicts = _verdicts(answer)
    assert {n: v.real for n, v in verdicts.items()} == {1: "no", 2: "yes"} and verdicts[1].proof.encode()


@pytest.mark.parametrize("stopped", ["end_turn", "max_tokens", None])
def test_an_answer_of_the_claude_program_that_reached_its_limit_is_a_cut_one(monkeypatch, stopped):
    """It can end behind a closed bracket, and then its text alone does not say so."""
    said = {"result": f"{ROW}", "stop_reason": stopped, "usage": {}}
    ran = subprocess.CompletedProcess([], 0, json.dumps(said), "")
    plays(monkeypatch, lambda *_a, **_k: ran)
    if stopped == "max_tokens":
        with pytest.raises(UnreadAnswer, match="output token limit"):
            backend.claude_complete("a question", "claude-opus-5-6")
    else:
        assert len(parse_issues(backend.claude_complete("a question", "claude-opus-5-6"))) == 1
