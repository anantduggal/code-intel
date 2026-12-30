"""What the author has said already is left out of the findings: who makes the rules, which of them may block, what the decider's answers do, and what the record says of each step. The model is a
stand-in; the decider is a program of its own."""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from functools import reduce
from typing import Any

import pytest

from code_intel.review import around, author_rules, engine, flows, one_reader, render, stored_findings
from code_intel.review import graph_tools as gt
from code_intel.review.author_rules import (
    BLOCKED,
    CHOSE,
    HELD,
    MAY_NOT,
    NO_RULE,
    NOT_ASKED,
    NOT_READ,
    NOT_SAID,
    OUTCOMES,
    SHOWN,
    UNDER,
    Comment,
    Piece,
    Said,
)
from code_intel.review.children import Children
from code_intel.review.issues import Cite, Issue, as_one
from code_intel.review.model import Report
from code_intel.review.price import Reply, Use
from code_intel.review.scratch import stop_is_heard
from code_intel.tests.test_review_flows import CART, FILES, HOW

DECIDER = """import json, os, subprocess, sys, time
plays = json.load(open(sys.argv[1]))
rows = [json.loads(line) for line in sys.stdin]
asked = next(iter(rows[0]["questions"]))
how = plays["own" if asked == "guard" else "how" if asked.startswith("quick") else "last" if asked == "said" else "then" if asked.endswith(" back") else "full"]
with open(sys.argv[1] + ".asked", "a") as f:
    f.writelines(json.dumps(row) + "\\n" for row in rows)
def chances(row):
    said = next((one for part, one in plays["of"].items() if part in row["state"].partition("# finding")[2].partition("# author")[0]), {})
    out = {}
    for name, asked in row["questions"].items():
        kind = name.split()[-1 if name.endswith("back") else 0]
        kind = "which" if name.startswith(("quick", "which")) and kind not in said else kind
        given = said.get(kind, 0.95 if kind == "said" else {})
        given = {"true": given} if isinstance(given, float) else given
        rest = "none" if "none" in asked["criteria"] else "false"
        out[name] = {one: given.get(one, 0.0) for one in asked["criteria"]}
        out[name][rest] = given.get(rest, 1 - sum(given.values()))
    return out
if how == "rubbish":
    print("I would say yes.\\n[1]\\n{\\"id\\": 1, \\"p\\": {}}\\n{\\"id\\": \\"1\\"}")
    sys.exit()
for n, row in enumerate(rows):
    said = {"id": row["id"], "p": chances(row), "seconds": 2.5}
    which = next(iter(said["p"]))
    if how == "half" and n == 0:
        del said["p"][which]
    if how == "one option less" and n == 0:
        said["p"][which].pop("f2")
    if how == "no number" and n == 0:
        said["p"][which]["r1"] = float("nan")
    print(json.dumps(said), flush=True)
    if how == "dies":
        print("no more memory", file=sys.stderr)
        os._exit(3)
    if how == "hangs":
        child = subprocess.Popen(["sleep", "60"])
        open(sys.argv[1] + ".pids", "a").write(f"{os.getpid()} {child.pid} ")
        time.sleep(20)
if how == "says all and dies":
    os._exit(3)
"""
NOW = """class Cart:
    def __init__(self):
        self.paid = False
        self.items = []

    def close(self):
        self.items = []


def total(items):
    # An empty cart is refused
    # from now on.
    if not items:
        raise ValueError('empty')
    return sum(items)
"""
DOCS = "# Carts of the shop\n\n- An empty cart is refused with an error.\n- Old carts stay as they are.\n"
SAYS = "Refuse empty carts\n\nClosing a cart takes longer now. We tested it by hand.\n"
#: The pieces of all that: 1 to 3 the description, 4 to 6 the document, 7 the comment.
REFUSES = {
    "from": 7,
    "kind": "wants",
    "done": "An empty cart is refused with an error",
    "seen": ["My empty cart was turned down.", "total raises where nothing is in the cart."],
    "border": "A full cart is refused.",
    "names_harm": False,
    "quote": "An empty cart is refused from now on.",
}
SLOWER = REFUSES | {
    "from": 2,
    "kind": "knows",
    "done": "Closing takes longer.",
    "seen": ["I wait when I close my cart.", "close is slower than before."],
    "border": "Closing never ends.",
    "names_harm": True,
    "quote": "Closing a cart takes longer now.",
}
STAYS = REFUSES | {
    "from": 6,
    "kind": "leaves",
    "done": "Old carts are not touched.",
    "seen": ["My old cart looks as before.", "old carts are never moved."],
    "border": "Old carts are lost.",
    "quote": "Old carts stay as they are.",
}
EMPTY = {
    "path": "shop/cart.py",
    "line": 14,
    "what": "Paying an empty cart ends with a ValueError.",
    "chain": "nothing in the cart -> shop/cart.py:14 raises",
    "severity": "high",
    "confidence": 8,
    "evidence": ["diff raise ValueError('empty')"],
}
UNPAID = {
    "path": "shop/cart.py",
    "line": 7,
    "what": "Nobody is marked as paid any more.",
    "chain": "a cart is closed -> paid stays False -> the shop asks for the money twice",
    "severity": "medium",
    "confidence": 8,
    "evidence": ["diff self.items = []"],
}
ALONE, FIRST_ALONE = "in the quick question (it was not asked in full)", "in the first order (the second was not asked)"
YES, SAYS_IT = {"r1": 0.9}, {"r2": 0.9}


@pytest.fixture
def shop(committed_repo):
    """The made shop."""
    was = FILES | {"shop/cart.py": CART}
    return committed_repo("shop", ("a shop", was), ("refuse empty carts", {"shop/cart.py": NOW, "docs/cart.md": DOCS}))


@pytest.fixture
def decider(tmp_path) -> list[str]:
    """The small model's program, as a list of words."""
    (tmp_path / "decider.py").write_text(DECIDER)
    return [sys.executable, "-I", str(tmp_path / "decider.py"), str(tmp_path / "plays.json")]


@pytest.fixture
def review(shop, decider, monkeypatch, capsys, tmp_path):
    """One review: what the writer answers (rules, or its text), what each of the two readers says of each quote, the issues of the reviewer, and how the decider behaves,
    also when it is asked for the other order and about the author's words alone."""

    def run(
        rules: Sequence[Mapping[str, Any]] | str | Exception = (REFUSES, SLOWER),
        of: Mapping[str, Any] | None = None,
        *,
        rows: Sequence[Mapping[str, Any]] = (EMPTY, UNPAID),
        says: str = SAYS,
        yes: Sequence[Mapping[str, str] | str | Exception] = ({}, {}),
        how: str = "answers",
        full: str = "answers",
        then: str = "answers",
        last: str = "answers",
        own: str = "answers",
        command: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        seen: dict[str, Any] = {"asked": [], "writer": [], "readers": []}
        (tmp_path / "plays.json").write_text(json.dumps({"how": how, "full": full, "then": then, "last": last, "own": own, "of": of or {}}))
        (tmp_path / "says.md").write_text(says)

        def ask(prompt, model, *, timeout, mcp, events, record=None):
            assert timeout() > 0
            if prompt.startswith(author_rules.BRIEF):
                seen["writer"].append(prompt)
                if isinstance(rules, Exception):
                    raise rules
                looked = {"looked_at": [1, 2, 3, 4, 5, 6, 7]}
                return Reply(rules if isinstance(rules, str) else json.dumps({"rules": rules, **looked}), Use(model, input=500, output=9))
            if prompt.startswith(author_rules.READER):
                said = yes[len(seen["readers"])]
                seen["readers"].append(prompt)
                if isinstance(said, Exception):
                    raise said
                entries = [one.split("\n")[:2] for one in prompt.split("\n## ")[1:]]
                words = {name: said.get(quote.removeprefix("QUOTE: "), "yes") for name, quote in entries} if isinstance(said, dict) else {}
                return Reply(said if isinstance(said, str) else json.dumps({"answers": words}), Use(model, input=50, output=2))
            seen["asked"].append(prompt)
            args = next(json.loads(value.partition("=")[2]) for value in mcp if ".args=" in value)
            for tool, given in [("changes", {}), *(("found", row) for row in rows)]:
                gt._ask(args[args.index("--socket") + 1], 1, tool, given)
            return Reply('{"issues": [], "withdrawn": [], "ruled_out": []}', Use(model, input=5_000, output=300))

        monkeypatch.setattr(one_reader, "_without_a_shell", ask)
        out = tmp_path / f"out{len(list(tmp_path.glob('out*')))}"
        args = ["--repo", str(shop.path), *HOW, "--says", str(tmp_path / "says.md"), "--out", str(out)]
        args += [f"--decider={json.dumps(list(command if command is not None else decider))}"] if command != () else []
        flows.main(args, one_reader.review, one_reader.questions)
        seen["said"] = json.loads(capsys.readouterr().out.splitlines()[-1])
        seen["record"] = json.loads(path.read_text()) if (path := out / "author-rules.json").exists() else None
        seen["out"] = out
        asked = tmp_path / "plays.json.asked"
        seen["decider"] = [json.loads(line) for line in asked.read_text().splitlines()] if asked.exists() else []
        asked.unlink(missing_ok=True)
        return seen

    return run


def _outcomes(seen: Mapping[str, Any]) -> list[tuple[int, str, int | None]]:
    return [(row["n"], row["outcome"], row["rule"]) for row in seen["record"]["findings"]]


# -- the ordinary case ----------------------------------------------------------------------------------------------------


def test_a_finding_that_the_author_answers_at_its_place_is_moved_out_and_one_answered_elsewhere_has_the_words_beside_it(review):
    seen = review([REFUSES, STAYS], {"empty cart": {"which": YES, "guard": 0.05}, "paid": {"which": SAYS_IT}})
    said, record = seen["said"], seen["record"]
    [left] = said["issues"]
    assert (left["what"], left["author_says"]) == (UNPAID["what"], "\u201cOld carts stay as they are.\u201d (docs/cart.md:4)")
    [row] = said["dropped"]
    assert (row["by"], row["what"], row["severity"]) == ("the author", EMPTY["what"], "high") and "author_says" not in row
    assert (row["at"], row["why"]) == ("shop/cart.py:11", REFUSES["quote"]) and row["rule"] == "1. An empty cart is refused with an error"
    assert _outcomes(seen) == [(1, BLOCKED, 1), (2, SHOWN, 2)]
    first, second = record["findings"]
    assert (first["together"], first["guard"], first["seconds"]) == ({"can": 0.9, "beside": 0.9, "said": 0.9}, 0.05, 10.0)
    assert (first["by"], first["at"]) == ("beside the finding", "shop/cart.py:11")
    assert first["chances"].keys() == {"quick 1", "which 1", "which 1 back"} and first["mean"] == {
        "r1": 0.9,
        "f1": 0,
        "r2": 0,
        "f2": 0,
        "none": pytest.approx(0.1),
    }
    assert first["both"]["r1"] == [0.9, 0.9] and first["places"]["r1"] == {
        "at": "shop/cart.py:11",
        "same_function": True,
        "lines_away": 2,
        "beside": True,
    }
    assert (second["together"], second["seconds"]) == ({"can": 0, "beside": 0, "said": 0.9}, 7.5)
    assert first["second_order"] == second["second_order"] == {"which 1": "asked"}
    assert second["places"]["r2"] == {"at": "docs/cart.md:4", "same_function": False, "lines_away": None, "beside": False}
    assert (
        said["notes"][-1]
        == record["sums"]
        == (
            "The author's words as rules: 7 pieces, 2 rules, 2 of them may block; 2 findings: shown beside the finding 1, blocked 1 (1 beside the finding)"
        )
    )
    assert record["limits"] == {"together": 0.5, "alone": 0.5, "guard": 0.3, "lines": 6}


def test_a_finding_that_the_description_answers_outright_is_moved_out_too(review):
    seen = review(of={"empty cart": {"which": YES}, "paid": {"which": SAYS_IT}})
    first, second = seen["said"]["dropped"]
    assert not seen["said"]["issues"] and (first["at"], second["at"]) == ("shop/cart.py:11", "description")
    assert (second["by"], second["what"], second["why"], second["rule"]) == (
        "the author",
        UNPAID["what"],
        SLOWER["quote"],
        "2. Closing takes longer.",
    )
    row = seen["record"]["findings"][1]
    assert (row["outcome"], row["rule"], row["by"], row["at"]) == (BLOCKED, 2, "in the description", "description")
    assert row["together"] == {"can": 0.9, "beside": 0, "said": 0.9} and [rule["described"] for rule in seen["record"]["rules"]] == [
        False,
        True,
    ]
    assert seen["said"]["notes"][-1].endswith("; 2 findings: blocked 2 (1 beside the finding, 1 in the description)")


@pytest.mark.parametrize(
    ("what", "guard", "yes"),
    [
        ("A guest can open the carts of others.", 0.9, "yes"),
        ("The page waits for the close.", 0.0, "no"),
    ],
    ids=["the guard", "the deed alone"],
)
def test_the_description_does_not_take_out_what_the_guard_holds_back_or_what_it_only_leads_to(review, what, guard, yes):
    seen = review(of={what: {"which": SAYS_IT, "guard": guard}}, rows=[UNPAID | {"what": what}], yes=({}, {SLOWER["quote"]: yes}))
    assert _outcomes(seen) == [(1, HELD if guard else MAY_NOT, 2)]
    assert (
        [one["what"] for one in seen["said"]["issues"]] == [what]
        and not seen["said"]["dropped"]
        and "author_says" not in seen["said"]["issues"][0]
    )


def test_a_comment_of_another_place_blocks_only_where_the_description_says_the_same():
    def chances(_n: int, name: str, one: Mapping[str, Any]) -> Mapping[str, float]:
        return {
            option: float(
                option == ("false" if name == "guard" else "true" if name == "said" else "r5" if "r5" in one["criteria"] else "none")
            )
            for option in one["criteria"]
        }

    said, issues, _ = _held_against(5, 2, chances, lambda _: True)  # the second finding is far from each comment
    assert [(row["outcome"], row["by"], row["at"]) for row in said.findings] == [(BLOCKED, "in the description", "description")] * 2
    for rule in said.rules:
        rule.described = False
    said.findings.clear()
    said.hold(
        issues,
        lambda rows: (
            {row["id"]: {"p": {name: chances(0, name, one) for name, one in row["questions"].items()}, "seconds": 1} for row in rows},
            "",
        ),
    )
    assert [row["outcome"] for row in said.findings] == [SHOWN, SHOWN]


def test_the_writer_gets_the_pieces_and_the_change_once_and_nobody_sees_more_than_their_part(review):
    seen = review(of={"empty cart": {"which": YES}})
    [writer] = seen["writer"]
    assert (
        "\n## The author's words, in pieces\n[1] Refuse empty carts\n[2] Closing a cart takes longer now.\n[3] We tested it by hand.\n"
        "\nLINES THAT THE CHANGE ADDS TO DOCUMENTS\n[4] (docs/cart.md:1) # Carts of the shop\n[5] (docs/cart.md:3) - An empty cart is refused with an error.\n"
        "[6] (docs/cart.md:4) - Old carts stay as they are.\n"
        "\nCOMMENTS THAT THE CHANGE ADDS\n[7] (shop/cart.py:11) An empty cart is refused from now on.\n\n## The change\ndiff --git "
    ) in writer
    assert "+14 |         raise ValueError('empty')\n" in writer and EMPTY["what"] not in writer
    first, second = seen["readers"]
    assert first == second and REFUSES["quote"] in first
    for word in (REFUSES["done"], REFUSES["border"], "wants", "knows", "names_harm", EMPTY["what"], "diff --git"):
        assert word not in first.removeprefix(author_rules.READER)
    [reader] = seen["asked"]
    assert author_rules.BRIEF not in reader and REFUSES["seen"][0] not in reader


def test_the_decider_gets_each_finding_alone(review):
    rows = review(of={"empty cart": {"which": YES}})["decider"]
    assert [(row["id"], list(row["questions"])) for row in rows] == [
        ("1", ["quick 1"]),
        ("2", ["quick 1"]),
        ("1", ["which 1"]),
        ("1", ["which 1 back", "guard"]),
        ("1", ["said"]),
    ]
    assert rows[2]["state"].startswith(f"# finding\n{EMPTY['what']}\n") and rows[3]["state"] == rows[2]["state"]
    which, back = rows[2]["questions"]["which 1"]["criteria"], rows[3]["questions"]["which 1 back"]["criteria"]
    assert list(which) == ["r1", "f1", "r2", "f2", "none"] and list(back) == ["none", "f2", "r2", "f1", "r1"] and which == back
    assert which["r1"] == (
        "An empty cart is refused with an error. Somebody may say: My empty cart was turned down. Or: total raises where nothing is in the cart."
    )
    assert which["f1"] == "A full cart is refused."


def test_for_the_quick_question_the_rules_stand_once_above_every_finding(review):
    """So a decider can read them once for all findings. They are the words of the question in full, and its options are their numbers."""
    first, second, full, *_ = review(of={"empty cart": {"which": YES}})["decider"]
    assert all("\n\n".join(row["blocks"]) == row["state"] for row in (first, second)) and first["blocks"][0] == second["blocks"][0]
    assert first["blocks"][1] == full["state"] and "blocks" not in full
    words = full["questions"]["which 1"]["criteria"]
    assert first["blocks"][0].split("\n") == [
        "# author",
        author_rules.LIST,
        *(f"{name}: {said}" for name, said in words.items() if name != "none"),
    ]
    assert first["questions"]["quick 1"]["criteria"] == dict.fromkeys(words, "") | {"none": words["none"]}


@pytest.mark.parametrize(
    ("which", "outcome", "asked", "line"),
    [
        ({"quick": YES, "which": {"r1": 0.5}}, UNDER, 3, f"rule 1, 0.50 together {FIRST_ALONE}"),
        ({"quick": {"r1": 0.5}, "which": YES}, UNDER, 2, f"rule 1, 0.50 together {ALONE}"),
        ({"quick": YES, "which": YES}, BLOCKED, 6, "blocked by rule 1 beside the finding, 0.90 together"),
    ],
    ids=["the quick one alone", "the full one alone", "both"],
)
def test_a_finding_goes_only_where_the_question_in_full_says_so_and_the_quick_one_too(review, which, outcome, asked, line):
    """The quick question sometimes takes a rule for the fault beside it: it only says of which finding the other one is asked."""
    seen = review(of={"empty cart": which}, rows=[EMPTY, UNPAID])
    assert _outcomes(seen)[0] == (1, outcome, 1) and line in author_rules.shown(seen["record"])[1]
    assert (EMPTY["what"] in [one["what"] for one in seen["said"]["issues"]]) is (outcome != BLOCKED)
    assert sum(len(row["questions"]) for row in seen["decider"]) == asked


def test_where_the_question_in_full_is_not_answered_the_quick_one_blocks_nothing(review):
    seen = review(of={"empty cart": {"which": YES}}, full="rubbish")
    assert [outcome for _, outcome, _ in _outcomes(seen)] == [NOT_ASKED, CHOSE] and len(seen["said"]["issues"]) == 2
    why = "its question in full was not answered: the decider gave no answer, or not all of one"
    assert f" not asked: {why} | " in author_rules.shown(seen["record"])[1] and len(seen["decider"]) == 3


def test_a_finding_that_no_rule_can_take_out_is_not_asked_for_the_guard(review):
    seen = review(of={"empty cart": {"which": YES}})
    assert [row["guard"] for row in seen["record"]["findings"]] == [0.0, None]


def test_what_both_readers_of_a_long_change_name_is_held_by_each_statement_and_goes_once(review, monkeypatch):
    whole = one_reader._asked

    def in_two(*of: Any) -> Any:
        read, sure, leads, asked, links = whole(*of)
        asked.texts, asked.whole.parts, asked.whole.paths = asked.texts * 2, asked.whole.parts * 2, asked.whole.paths * 2
        return read, sure, leads, asked, links

    monkeypatch.setattr(one_reader, "_asked", in_two)
    seen = review(of={"empty cart": {"which": YES}})
    assert [one["what"] for one in seen["said"]["issues"]] == [UNPAID["what"]]
    assert [one["what"] for one in seen["said"]["dropped"]] == [EMPTY["what"]]
    told = [row.get("merged") for row in seen["record"]["findings"]]
    assert told[:2] == [{"with": [2], "statement": 1, "of": 2}, {"with": [1], "statement": 2, "of": 2}]
    assert "(statement 1 of 2 in one finding) " in author_rules.shown(seen["record"])[1]


def _merged(*said: tuple[str, str]) -> Issue:
    """One finding of several statements, each with its grade, as the review makes it: its place and its evidence are its own."""
    of = [
        Issue("unranked", "a.py", 9, what, [Cite("diff", what, "a.py", n)], severity=severity, how=f"how {n}")
        for n, (what, severity) in enumerate(said, 1)
    ]
    return reduce(as_one, of)


def _leave_out(
    tmp_path, monkeypatch, issues: list[Issue], goes: Callable[[str], bool], rules: int = 1
) -> tuple[flows.Flows, Said, list[dict[str, Any]]]:
    """Those *issues* held against so many rules of a comment beside them, of which the first speaks of each statement that *goes*."""
    held, asked = one_reader._AuthorRules(["decider"], "m", 1, None, Children(), tmp_path), list[dict[str, Any]]()
    held.said.pieces = [Piece(1, "comment", "a.py:9", REFUSES["quote"], (REFUSES["quote"],), "")]
    held.said.take(json.dumps({"rules": [REFUSES | {"from": 1}] * rules, "looked_at": [1]}))
    for rule in held.said.rules:
        rule.readers = ["yes", "yes"]

    def decide(_command: Any, rows: list[dict[str, Any]], **_more: Any) -> tuple[dict[str, Any], str]:
        asked.extend(rows)

        def chances(state: str, name: str, one: Mapping[str, Any]) -> dict[str, float]:
            best = {"guard": "false", "said": "true"}.get(name) or ("r1" if goes(state) and "r1" in one["criteria"] else "none")
            return {option: float(option == best) for option in one["criteria"]}

        return {
            row["id"]: {"p": {name: chances(row["state"], name, one) for name, one in row["questions"].items()}, "seconds": 1}
            for row in rows
        }, ""

    monkeypatch.setattr(author_rules, "decide", decide)
    found = flows.Flows(issues, [], 0.0, 0, [])
    held.leave_out(found, Report("a", "b", "a", "b"), "")
    return found, held.said, asked


@pytest.mark.parametrize(
    ("goes", "left"),
    [
        ("", ("own", "high", ["first", "second"], [1, 2, 3])),
        ("first", ("own", "high", ["second"], [1, 3])),
        ("second", ("own", "high", ["first"], [1, 2])),
        ("own", ("first", "medium", ["second"], [2, 3])),
        ("own first", ("second", "low", [], [3])),
        ("first second", ("own", "high", [], [1])),
        ("own first second", None),
    ],
)
def test_what_is_left_of_a_merged_finding_is_what_it_had_been_without_the_ones_that_went(tmp_path, monkeypatch, goes, left):
    merged, alone = (
        _merged(("own", "high"), ("first", "medium"), ("second", "low")),
        Issue("unranked", "a.py", 9, "Alone.", severity="medium"),
    )
    before = merged.to_dict()
    found, said, _ = _leave_out(tmp_path, monkeypatch, [merged, alone], lambda state: any(f"\n{one}\n" in state for one in goes.split()))
    assert [row["what"] for row in found.dropped] == goes.split() and all(row["rule"].startswith("1. ") for row in found.dropped)
    rest = [one for one in found.issues if one is not alone]
    assert alone in found.issues and len(rest) == (left is not None)
    for one in rest:
        what, severity, also, rows = left
        assert (one.what, one.severity, [text.partition(" (")[0] for text in one.also]) == (what, severity, also)
        assert [cite.line for cite in one.evidence] == rows and one.how == f"how {rows[0]}"
        assert (one.to_dict() == before) is (not goes)


def test_a_statement_that_goes_changes_the_place_of_the_finding_in_the_list(tmp_path, monkeypatch):
    issues = [_merged(("own", "high"), ("first", "low")), Issue("unranked", "a.py", 9, "Alone.", severity="medium")]
    found, _, _ = _leave_out(tmp_path, monkeypatch, issues, lambda state: "\nown\n" in state)
    assert [(one.what, one.severity) for one in found.issues] == [("Alone.", "medium"), ("first", "low")]


@pytest.mark.parametrize(
    ("which", "finding", "piece", "alone", "goes"),
    [
        (YES, EMPTY, REFUSES["quote"], 0.51, True),
        (YES, EMPTY, REFUSES["quote"], 0.5, False),
        (YES, EMPTY, REFUSES["quote"], 0.12, False),
        (SAYS_IT, UNPAID, SLOWER["quote"], 0.51, True),
        (SAYS_IT, UNPAID, SLOWER["quote"], 0.5, False),
    ],
)
def test_a_finding_goes_only_where_the_words_of_the_author_alone_speak_of_it(review, which, finding, piece, alone, goes):
    seen = review(of={finding["what"]: {"which": which, "said": alone}}, rows=[finding])
    assert (len(seen["said"]["issues"]), len(seen["said"]["dropped"])) == ((0, 1) if goes else (1, 0))
    row, line = seen["record"]["findings"][0], author_rules.shown(seen["record"])[1]
    assert row["alone"] == {"piece": 7 if which is YES else 2, "said": alone} and row["seconds"] == 10.0
    assert (row["outcome"], row["rule"]) == (BLOCKED if goes else NOT_SAID, 1 if which is YES else 2) and f"{row['outcome']} 1" in seen[
        "said"
    ]["notes"][-1]
    if not goes:
        assert (
            f" the author's sentence alone: {alone:.2f}, so it stays: rule " in line and piece in seen["said"]["issues"][0]["author_says"]
        )


def test_the_last_question_has_the_whole_piece_and_nothing_that_the_writer_added(review):
    part = REFUSES | {"quote": "An empty cart is refused"}
    seen = review([part, SLOWER], {"empty cart": {"which": YES}})
    [last] = [row for row in seen["decider"] if "said" in row["questions"]]
    assert last["id"] == "1" and last["questions"] == {"said": author_rules.SAID}
    finding, author = last["state"].split("\n\n# author\n")
    assert finding.startswith(f"# finding\n{EMPTY['what']}\n") and author == "An empty cart is refused from now on."
    assert not any(words in last["state"] for words in (part["done"], part["border"], *part["seen"]))
    kept = (seen["out"] / "author-rules" / "decider" / "answered.jsonl").read_text().splitlines()
    assert json.loads(kept[-1])["p"] == {"said": {"true": 0.95, "false": pytest.approx(0.05)}}


@pytest.mark.parametrize(
    ("last", "why"),
    [
        ("rubbish", "the decider gave no answer, or not all of one"),
        ("half", "the decider gave no answer, or not all of one"),
        ("says all and dies", "the decider ended with 3"),
    ],
)
def test_without_an_answer_to_the_last_question_the_finding_stays(review, last, why):
    seen = review(of={"empty cart": {"which": YES}}, last=last)
    assert _outcomes(seen) == [(1, NOT_ASKED, 1), (2, CHOSE, None)] and len(seen["said"]["issues"]) == 2 and not seen["said"]["dropped"]
    assert f" not asked: the author's sentence alone was not answered: {why} |" in author_rules.shown(seen["record"])[1]
    assert seen["said"]["notes"][-1].endswith(f"held against them: {why}")


# -- where a finding gets through -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("chances", "yes", "outcome", "rule", "line"),
    [
        (
            {"which": YES, "guard": 0.29},
            ({}, {}),
            BLOCKED,
            1,
            "blocked by rule 1 beside the finding, 0.90 together, guard 0.29, the author's sentence alone 0.95 | ",
        ),
        (
            {"which": YES, "guard": 0.3},
            ({}, {}),
            HELD,
            1,
            "held back by the guard, 0.30 (limit 0.30): rule 1 beside the finding, 0.90 together | ",
        ),
        (
            {"which": SAYS_IT, "guard": 0.29},
            ({}, {}),
            BLOCKED,
            2,
            "blocked by rule 2 in the description, 0.90 together, guard 0.29, the author's sentence alone 0.95 | rule 2 0.90/0.90 ",
        ),
        (
            {"which": SAYS_IT, "guard": 0.3},
            ({}, {}),
            HELD,
            2,
            "held back by the guard, 0.30 (limit 0.30): rule 2 in the description, 0.90 together | ",
        ),
        (
            {"which": {"r1": 0.3, "r2": 0.35}},
            ({}, {}),
            BLOCKED,
            2,
            "blocked by rule 2 in the description, 0.65 together, guard 0.00, the author's sentence alone 0.95 | ",
        ),
        (
            {"which": SAYS_IT, "back": {"r2": 0.5}},
            ({}, {}),
            UNDER,
            2,
            "under the limit (limit 0.50): rule 2, 0.50 together | rule 2 0.90/0.50 ",
        ),
        (
            {"which": SAYS_IT},
            ({}, {SLOWER["quote"]: "no"}),
            MAY_NOT,
            2,
            f"rule may not block: rule 2 0.90 {ALONE}, the two readers say yes and no | ",
        ),
        (
            {"which": {"r1": 0.52, "r2": 0.45}, "back": {"r1": 0.3, "r2": 0.65}},
            ({}, {SLOWER["quote"]: "no"}),
            MAY_NOT,
            2,
            "rule may not block: rule 2 0.45/0.65, the two readers say yes and no | ",
        ),
        ({"which": {"r1": 0.5}}, ({}, {}), UNDER, 1, f"under the limit (limit 0.50): rule 1, 0.50 together {ALONE} | rule 1 0.50 {ALONE} "),
        (
            {"which": {"r1": 0.95}, "back": {"r1": 0.3}},
            ({}, {}),
            UNDER,
            1,
            "under the limit (limit 0.50): rule 1, 0.30 together | rule 1 0.95/0.30 ",
        ),
        (
            {"which": {"r1": 0.3}, "back": {"r1": 0.95}},
            ({}, {}),
            CHOSE,
            None,
            f"the small model chose none or another: none 0.70 {ALONE} | rule 1 0.30 {ALONE} ",
        ),
        (
            {"which": {"r1": 0.3, "r3": 0.3}},
            ({}, {}),
            SHOWN,
            1,
            "shown beside the finding: rule 1, 0.60 together, 0.30 of it where it can block | ",
        ),
        (
            {"which": {"r3": 0.9}, "guard": 0.9},
            ({}, {}),
            SHOWN,
            3,
            "shown beside the finding: rule 3, 0.90 together, 0.00 of it where it can block | ",
        ),
        (
            {"which": YES},
            ({}, {REFUSES["quote"]: "no"}),
            MAY_NOT,
            1,
            f"rule may not block: rule 1 0.90 {ALONE}, the two readers say yes and no | ",
        ),
        (
            {"which": YES},
            ({REFUSES["quote"]: "no"}, {}),
            MAY_NOT,
            1,
            f"rule may not block: rule 1 0.90 {ALONE}, the two readers say no and yes | ",
        ),
        (
            {"which": {"f1": 0.9}},
            ({}, {}),
            CHOSE,
            None,
            f"the small model chose none or another: the unsaid fault of rule 1 0.90 {ALONE} | ",
        ),
        ({}, ({}, {}), CHOSE, None, f"the small model chose none or another: none 1.00 {ALONE} | rule 1 0.00 {ALONE} "),
    ],
    ids=[
        "blocked",
        "guard",
        "description",
        "description and guard",
        "beside and description",
        "description in one order",
        "description of the deed",
        "description of the deed, asked twice for another rule",
        "at the limit",
        "one order",
        "the other order",
        "half in a document",
        "document",
        "the second",
        "the first",
        "unsaid",
        "none",
    ],
)
def test_each_outcome_has_its_name_and_its_numbers(review, chances, yes, outcome, rule, line):
    seen = review([REFUSES, SLOWER, STAYS], {"empty cart": chances}, yes=yes, rows=[EMPTY])
    assert _outcomes(seen) == [(1, outcome, rule)]
    assert (len(seen["said"]["issues"]), len(seen["said"]["dropped"])) == ((0, 1) if outcome == BLOCKED else (1, 0))
    assert [("author_says" in one) for one in seen["said"]["issues"]] == [outcome == SHOWN] * (outcome != BLOCKED)
    told = author_rules.shown(seen["record"])[1]
    assert told.startswith("1. shop/cart.py:14 ") and line in told and told.endswith(f"| {EMPTY['what']}")
    assert f"{outcome} 1" in seen["said"]["notes"][-1]


def _rule(**more: Any) -> author_rules.Rule:
    of: dict[str, Any] = {name: REFUSES[name] for name in ("kind", "done", "seen", "border", "names_harm", "quote")}
    return author_rules.Rule(
        **{
            "n": 1,
            "piece": 1,
            **of,
            "source": "comment",
            "at": "shop/cart.py:20",
            "comments": [Comment("shop/cart.py:20", 22, "total")],
            **more,
        }
    )


@pytest.mark.parametrize(
    ("rule", "of", "place"),
    [
        ({}, {"line": 90, "symbol": "total"}, (True, 68, True)),
        ({}, {"line": 28}, (False, 6, True)),
        ({}, {"line": 29}, (False, 7, False)),
        ({}, {"line": 14}, (False, 6, True)),
        ({}, {"line": 13}, (False, 7, False)),
        ({}, {"line": 21}, (False, 0, True)),
        ({}, {"line": None}, (False, None, False)),
        ({"comments": [Comment("shop/cart.py:20", 22, "")]}, {"line": 90, "symbol": ""}, (False, 68, False)),
        ({}, {"line": 21, "path": "shop/pay.py", "symbol": "total"}, (False, None, False)),
        ({}, {"line": 21, "side": "LEFT"}, (False, None, False)),
        ({}, {"line": 90, "side": "LEFT", "symbol": "total"}, (True, None, True)),
        ({"source": "document", "at": "shop/cart.md:20", "comments": []}, {"line": 21, "path": "shop/cart.md"}, (False, None, False)),
        ({"source": "description", "at": "description", "comments": []}, {"line": 21}, (False, None, False)),
        ({"source": "description", "at": "description"}, {"line": 21}, (False, 0, True)),
        ({"comments": [Comment("shop/cart.py:20", 22, "total"), Comment("shop/cart.py:50", 51, "pay")]}, {"line": 52}, (True, 1, True)),
    ],
)
def test_only_a_comment_in_the_function_or_within_six_lines_is_said_at_that_place(rule, of, place):
    """A number of the old file says nothing of a line of the new one."""
    said = _rule(**rule).place(Issue("unranked", **{"path": "shop/cart.py", "what": "It stops.", "symbol": "pay", **of}))
    assert tuple(said.values())[1:] == place and list(said) == ["at", "same_function", "lines_away", "beside"]


def test_a_long_list_is_asked_in_two_questions_and_the_second_can_block(review):
    """The local model knows 26 options: twelve rules, the fault of each, and none."""
    pieces = [
        Piece(
            1, "comment", "shop/cart.py:11", "An empty cart is refused from now on.", ("An empty cart is refused", "from now on."), "total"
        )
    ]
    said = Said(pieces=pieces)
    said.take(json.dumps({"rules": [REFUSES | {"from": 1}] * 13, "looked_at": [1]}))
    for rule in said.rules:
        rule.readers = ["yes", "yes"]
    asked = said._quick() | said._in_full() | said._in_full(back=True)
    assert [(name, len(one["criteria"])) for name, one in asked.items()] == [
        ("quick 1", 25),
        ("quick 2", 3),
        ("which 1", 25),
        ("which 2", 3),
        ("which 1 back", 25),
        ("which 2 back", 3),
    ]

    def decide(rows):
        def chances(name, one):
            best = {"guard": "false", "said": "true"}.get(name) or ("r13" if "r13" in one["criteria"] else "none")
            return {option: float(option == best) for option in one["criteria"]}

        return {row["id"]: {"p": {name: chances(name, one) for name, one in row["questions"].items()}, "seconds": None} for row in rows}, ""

    blocked = said.hold([Issue("unranked", "shop/cart.py", 14, "It stops.", symbol="total")], decide)
    assert blocked == {0: said.rules[12]} and said.findings[0]["mean"]["none"] == 0


def test_what_the_author_says_elsewhere_is_printed_with_the_finding():
    issue = Issue(
        "unranked",
        "shop/cart.py",
        7,
        "It is slow.",
        also=["It waits (shop/cart.py:7, low)"],
        author_says="\u201cClosing takes longer.\u201d (description)",
    )
    [read] = around._issues([issue.to_dict()])[0]
    assert read.author_says == issue.author_says
    printed = "\n".join(render._issue_text(1, read))
    saved = stored_findings.markdown([issue.to_dict() | {"id": "F1"}])
    assert "    the author says: \u201cClosing takes longer.\u201d (description)" in saved
    assert "also       It waits" in printed and "the author says: \u201cClosing takes longer.\u201d (description)" in printed


def test_the_line_of_a_finding_names_each_rule_that_was_seen_in_it_and_where_the_author_says_it(review):
    """In the function of the finding, in another one, or in the description, which stands nowhere in the code. It decides nothing."""
    record = review(of={"empty cart": {"which": {"r2": 0.25, "r1": 0.22}}, "paid": {"which": {"r1": 0.15}}})["record"]
    _, first, second = author_rules.shown(record)
    refuses = '"An empty cart is refused from now on." (shop/cart.py:11, {} lines away)'
    assert (
        f' | rule 2 0.25 {ALONE} "Closing a cart takes longer now." (description); rule 1 0.22 {ALONE} {refuses.format("the same function, 2")} |'
        in first
    )
    assert f" | rule 1 0.15 {ALONE} {refuses.format('not the same function, 4')} |" in second
    assert [row["function"] for row in record["findings"]] == ["total", "Cart.close"]


def test_a_comment_right_above_a_function_is_said_of_it(shop):
    shop.write("shop/pay.py", "# Whoever pays nothing gets a word.\n" + FILES["shop/pay.py"].partition("\n\n\n")[2])
    shop.write(
        "shop/late.py",
        "# Late carts are kept for a day.\n\nLATE = 1\n\n\nclass Late:\n    # Nobody is told of a late cart.\n    def tell(self):\n        return None\n",
    )
    shop.commit("more words")
    pieces = author_rules.pieces_of(engine.review(shop.path, "HEAD~1..HEAD").context, "")
    assert [(one.at, one.function) for one in pieces] == [("shop/late.py:1", ""), ("shop/late.py:7", "Late.tell"), ("shop/pay.py:1", "pay")]


def test_the_writers_own_flag_is_written_down_and_decides_nothing(review):
    """The rule that blocks has false there, and the one with true does nothing without the two."""
    seen = review(of={"empty cart": {"which": YES}, "paid": {"which": {"r2": 0.9}}}, yes=({}, {SLOWER["quote"]: "no"}))
    assert _outcomes(seen) == [(1, BLOCKED, 1), (2, MAY_NOT, 2)]
    rules = [(rule["names_harm"], rule["readers"], rule["may_block"]) for rule in seen["record"]["rules"]]
    assert rules == [(False, ["yes", "yes"], True), (True, ["yes", "no"], False)]


@pytest.mark.parametrize(
    "silent", [ValueError("no model today"), "I think so.", '{"answers": {"q001": "yes"}}', '{"answers": {"q001": "yes", "q002": "maybe"}}']
)
def test_where_one_of_the_two_gives_no_answer_no_rule_blocks_and_that_is_told(review, silent):
    seen = review(of={"empty cart": {"which": YES}}, yes=({}, silent))
    assert _outcomes(seen)[0] == (1, MAY_NOT, 1) and len(seen["said"]["issues"]) == 2 and not seen["said"]["dropped"]
    assert ". No rule may block: one of the two who say which can gave no answer (" in seen["said"]["notes"][-1]
    assert [rule["readers"] for rule in seen["record"]["rules"]] == [["yes", ""]] * 2


def test_what_can_be_blocked_is_asked_first(review):
    """The time of the decider is bounded, and what it has said by then counts."""
    assert [row["id"] for row in review(rows=(UNPAID | {"line": 3, "severity": "high"}, EMPTY | {"severity": "low"}))["decider"]] == [
        "2",
        "1",
    ]


def _held_against(
    rules: int, findings: int, chances: Callable[[int, str, Mapping[str, Any]], Mapping[str, float]], may: Callable[[int], bool]
):
    """So many made-up findings held against so many rules: of each what became of it, and the rows that the decider got."""
    said, asked = Said(pieces=[Piece(1, "comment", "a.py:9", REFUSES["quote"], (REFUSES["quote"],), "")]), list[dict[str, Any]]()
    said.take(json.dumps({"rules": [REFUSES | {"from": 1}] * rules, "looked_at": [1]}))
    for rule in said.rules:
        rule.readers = ["yes", "yes" if may(rule.n) else "no"]
        rule.described = rule.n % 5 == 0
        rule.comments = [Comment(f"a.py:{9 if rule.n % 2 else 900}", 9 if rule.n % 2 else 900, "")]

    def decide(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
        asked.extend(rows)
        return {
            row["id"]: {
                "p": {name: chances(int(row["id"]), name.replace("quick", "which"), one) for name, one in row["questions"].items()},
                "seconds": 1,
            }
            for row in rows
        }, ""

    issues = [Issue("unranked", "a.py", (9, 900, 5_000)[n % 3], f"Finding {n}.") for n in range(1, findings + 1)]
    blocked = said.hold(issues, decide)
    assert blocked.keys() == {n for n, row in enumerate(said.findings) if row["outcome"] == BLOCKED}
    return said, issues, asked


def test_two_findings_alike_are_each_held_and_each_told(review):
    twin = EMPTY | {"line": 13}
    seen = review(of={"empty cart": {"which": YES}}, rows=[EMPTY, twin, UNPAID])
    assert [outcome for _, outcome, _ in _outcomes(seen)] == [BLOCKED, BLOCKED, CHOSE] and len(seen["said"]["dropped"]) == 2


NAMED = EMPTY | {"meant": REFUSES["quote"], "severity": "medium"}


@pytest.mark.parametrize(
    ("answers", "own", "goes", "why"),
    [
        ({}, "answers", True, "named by the reader, the author's sentence alone 0.95, guard 0.00"),
        ({"said": 0.5}, "answers", False, ""),
        ({"guard": 0.3}, "answers", False, ""),
        ({}, "rubbish", False, ""),
        ({}, "says all and dies", False, ""),
    ],
    ids=["they speak of it", "of another case", "somebody reaches what they should not", "no answer", "it ends with an error"],
)
def test_what_the_reader_hands_in_with_the_authors_words_goes_where_the_small_model_says_so_too(review, answers, own, goes, why):
    """The program sees that the words stand there, and not whether they are about this. No rule is needed: the writer has found none."""
    seen = review([], {"empty cart": answers}, rows=[NAMED, UNPAID], own=own)
    [first, second] = seen["record"]["findings"]
    assert [one["what"] for one in seen["said"]["issues"]] == [one["what"] for one in (NAMED, UNPAID) if one is not NAMED or not goes]
    assert (first["outcome"] == BLOCKED) is goes and first["reader"]["quote"] == REFUSES["quote"] and "reader" not in second
    assert f"1. shop/cart.py:14 {BLOCKED}: {why} | " in author_rules.shown(seen["record"])[1] if goes else "outcome" in first
    assert [(row["id"], list(row["questions"])) for row in seen["decider"]] == [("1 guard", ["guard"]), ("1", ["said"])]
    if goes:
        [left_out] = seen["said"]["dropped"]
        assert (left_out["by"], left_out["at"], left_out["why"]) == (
            "the author",
            "shop/cart.py:11",
            REFUSES["quote"],
        ) and "rule" not in left_out
        assert "blocked 1 (1 named by the reader)" in seen["record"]["sums"]
    else:
        assert (
            seen["said"]["issues"][0]["author_says"] == f"\u201c{REFUSES['quote']}\u201d (shop/cart.py:11)" and not seen["said"]["dropped"]
        )


def test_what_the_reader_named_is_held_against_no_rule_where_it_goes_and_against_all_where_it_stays(review):
    goes, stays = (review(of={"empty cart": {"which": YES} | more}, rows=[NAMED, UNPAID]) for more in ({}, {"guard": 0.29, "said": 0.5}))
    assert [row["id"] for row in goes["decider"] if "quick 1" in row["questions"]] == ["2"]
    assert [row["id"] for row in stays["decider"] if "quick 1" in row["questions"]] == ["1", "2"]
    assert (goes["record"]["findings"][0]["rule"], stays["record"]["findings"][0]["rule"]) == (None, 1)


@pytest.mark.parametrize("ends", ["says all and dies", "dies"])
def test_a_call_that_ends_with_an_error_decides_nothing_and_the_other_one_stands(review, ends):
    """The decider is asked of the words that the reader named, and then of the rules. Each call counts for itself, and the record says which did not."""
    of, why = {"empty cart": {}, "marked as paid": {"which": SAYS_IT}}, "the decider ended with 3"
    both, of_the_reader, of_the_rules = (review(of=of, rows=[NAMED, UNPAID], **how) for how in ({}, {"own": ends}, {"how": ends}))
    assert [[one["what"] for one in seen["said"]["issues"]] for seen in (both, of_the_reader, of_the_rules)] == [
        [],
        [NAMED["what"]],
        [UNPAID["what"]],
    ]
    first, second = of_the_reader["record"]["findings"]
    assert (first["outcome"], second["outcome"]) == (CHOSE, BLOCKED) and first["reader"]["why"] == f"not answered: {why}"
    first, second = of_the_rules["record"]["findings"]
    assert (first["outcome"], second["outcome"], second["why"]) == (BLOCKED, NOT_ASKED, why) and "why" not in first["reader"]
    assert of_the_reader["record"]["not_held"] == of_the_rules["record"]["not_held"] == why and not both["record"]["not_held"]


# -- the author's words ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"quote": "An empty cart is turned down."}, "its quote does not stand in piece 7"),
        ({"quote": "an empty cart is refused from now on."}, "its quote does not stand in piece 7"),
        ({"quote": "cart"}, "its quote is too short to tell"),
        ({"quote": "--------------"}, "its quote is too short to tell"),
        ({"quote": "  "}, "a part is missing or another one"),
        ({"seen": ["Only one."]}, "a part is missing or another one"),
        ({"names_harm": "true"}, "a part is missing or another one"),
        ({"kind": "hopes"}, "a part is missing or another one"),
        ({"more": 1}, "a part is missing or another one"),
    ],
)
def test_a_rule_whose_words_nobody_wrote_is_refused_and_takes_no_other_with_it(review, change, why):
    seen = review([REFUSES | change, SLOWER], {"empty cart": {"which": YES}})
    record = seen["record"]
    assert [rule["quote"] for rule in record["rules"]] == [SLOWER["quote"]] and [row["why"] for row in record["refused"]] == [why]
    told = {piece["n"]: piece["became"] for piece in record["pieces"]}
    assert told[1] == "passed over" and (told[7] == f"refused: {why}" if "from" not in change else told[7] == "passed over")


def test_a_wrong_number_is_put_right_where_the_words_stand_in_one_piece_alone(review):
    seen = review([REFUSES | {"from": 2}, SLOWER], {"empty cart": {"which": YES}})
    assert _outcomes(seen)[0] == (1, BLOCKED, 1) and seen["record"]["rules"][0]["piece"] == 7 and not seen["record"]["refused"]


def test_words_that_stand_in_two_pieces_need_the_right_number():
    """And a number: True counts as 1 in Python, and "2" is a text."""
    said = Said(pieces=[Piece(n, "description", "description", "Closing a cart takes longer now.") for n in (1, 2)])
    said.take(json.dumps({"rules": [SLOWER | {"from": n} for n in (2, 3, True, "2")], "looked_at": [1, 2]}))
    assert [rule.piece for rule in said.rules] == [2]
    assert [row["why"] for row in said.refused] == [f"its quote does not stand in piece {n}, but in 1, 2" for n in (3, True, 2)]


def test_what_the_description_says_as_well_as_a_comment_is_said_where_the_comment_stands(review):
    says = SAYS + "\nAn empty cart is refused from now on.\n"
    seen = review([REFUSES | {"from": 4}, SLOWER], {"empty cart": {"which": YES}}, says=says)
    rule = seen["record"]["rules"][0]
    assert (rule["source"], rule["at"], [one["at"] for one in rule["comments"]]) == ("description", "description", ["shop/cart.py:11"])
    assert rule["described"] and seen["said"]["dropped"][0]["at"] == seen["record"]["findings"][0]["at"] == "shop/cart.py:11"
    assert (
        _outcomes(seen)[0] == (1, BLOCKED, 1)
        and "(shop/cart.py:11, the same function, 2 lines away)" in author_rules.shown(seen["record"])[1]
    )


def test_more_than_24_rules_are_refused_and_a_piece_that_was_not_looked_at_is_told():
    said = Said(pieces=[Piece(n, "description", "description", f"The cart number {n} is refused.") for n in range(1, 28)])
    rows = [REFUSES | {"from": n, "quote": f"The cart number {n} is refused."} for n in range(1, 26)]
    said.take(json.dumps({"rules": rows, "looked_at": [*range(1, 27)]}))
    assert len(said.rules) == 24 and [row["why"] for row in said.refused] == ["there are 24 before it"]
    assert [said.became(piece) for piece in said.pieces[23:]] == [
        "rule 24",
        "refused: there are 24 before it",
        "passed over",
        "not looked at",
    ]


def test_a_cut_answer_keeps_the_rules_that_are_whole(review):
    answer = json.dumps({"rules": [REFUSES, SLOWER]})
    assert [rule["quote"] for rule in review(answer[: answer.index("Closing takes")])["record"]["rules"]] == [REFUSES["quote"]]


@pytest.mark.parametrize("rules", [ValueError("no model today"), "There is nothing to say.", '{"looked_at": [1]}'])
def test_words_that_were_not_read_block_nothing_and_the_reason_is_told(review, rules):
    seen = review(rules)
    assert [outcome for _, outcome, _ in _outcomes(seen)] == [NOT_READ, NOT_READ] and len(seen["said"]["issues"]) == 2
    assert "words not read 2. The words were not read: " in seen["said"]["notes"][-1] and not seen["readers"]
    assert seen["record"]["pieces"][0]["became"].startswith("not read: ")


def test_where_the_words_became_no_rule_the_record_says_what_became_of_them(review):
    seen = review([REFUSES | {"quote": "Nobody has written this down."}])
    [why] = {row["why"] for row in seen["record"]["findings"]}
    assert _outcomes(seen)[0] == (1, NO_RULE, None) and why == "6 of 7 pieces passed over, 1 of 7 pieces refused" and not seen["readers"]


def test_an_author_who_says_nothing_costs_no_question(review, shop):
    shop.write("shop/cart.py", NOW.replace("    # An empty cart is refused\n    # from now on.\n", ""))
    shop.git("rm", "-q", "--cached", "docs/cart.md")
    (shop.path / "docs/cart.md").unlink()
    shop.git("commit", "-q", "-a", "--amend", "--no-edit")
    seen = review(rows=[EMPTY | {"line": 12}], says="\n<!-- Say what the change does. -->\n")
    assert not (seen["writer"] or seen["readers"] or seen["decider"]) and seen["said"]["steps"] == 1 and len(seen["said"]["issues"]) == 1
    assert [(one["outcome"], one["why"]) for one in seen["record"]["findings"]] == [(NO_RULE, "the author has said nothing")]


def test_a_change_without_comments_has_the_words_of_the_description(review, shop):
    shop.write("shop/cart.py", NOW.replace("    # An empty cart is refused\n    # from now on.\n", ""))
    shop.git("commit", "-q", "-a", "--amend", "--no-edit")
    seen = review([SLOWER], {"paid": {"which": YES}}, rows=[UNPAID])
    assert "COMMENTS THAT THE CHANGE ADDS\n" not in seen["writer"][0] and {one["source"] for one in seen["record"]["pieces"]} == {
        "description",
        "document",
    }
    assert _outcomes(seen) == [(1, BLOCKED, 1)] and seen["said"]["dropped"][0]["at"] == "description"


# -- the decider ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("how", "why", "outcomes"),
    [
        ("dies", "the decider ended with 3", [NOT_ASKED, NOT_ASKED]),
        ("says all and dies", "the decider ended with 3", [NOT_ASKED, NOT_ASKED]),
        ("half", "the decider gave no answer, or not all of one", [NOT_ASKED, CHOSE]),
        ("one option less", "the decider gave no answer, or not all of one", [NOT_ASKED, CHOSE]),
        ("no number", "the decider gave no answer, or not all of one", [NOT_ASKED, CHOSE]),
        ("rubbish", "the decider gave no answer, or not all of one", [NOT_ASKED, NOT_ASKED]),
    ],
)
def test_an_answer_that_is_missing_or_not_whole_blocks_nothing_and_is_told(review, how, why, outcomes):
    seen = review(of={"empty cart": {"which": YES}}, how=how)
    assert [outcome for _, outcome, _ in _outcomes(seen)] == outcomes and len(seen["said"]["issues"]) == 2 - outcomes.count(BLOCKED)
    assert seen["said"]["notes"][-1].endswith(f"Not every finding was held against them: {why}")
    assert f"not asked: {why}" in "\n".join(author_rules.shown(seen["record"]))


@pytest.mark.parametrize(
    ("then", "why", "blocked"),
    [
        ("dies", "the decider ended with 3", 0),
        ("says all and dies", "the decider ended with 3", 0),
        ("half", "the decider gave no answer, or not all of one", 1),
        ("one option less", "the decider gave no answer, or not all of one", 1),
        ("no number", "the decider gave no answer, or not all of one", 1),
        ("rubbish", "the decider gave no answer, or not all of one", 0),
    ],
)
def test_where_the_other_order_is_not_answered_nothing_is_blocked_and_the_first_number_is_not_told_as_both(review, then, why, blocked):
    """Of two findings over the limit the other one stands as the decider answered it."""
    twin = EMPTY | {"line": 13}
    seen = review(of={"empty cart": {"which": YES}}, rows=[UNPAID, twin, EMPTY], then=then)
    assert Counter(outcome for _, outcome, _ in _outcomes(seen)) == Counter({BLOCKED: blocked, NOT_ASKED: 2 - blocked, CHOSE: 1})
    [row, *_] = [row for row in seen["record"]["findings"] if row["outcome"] == NOT_ASKED]
    assert (
        row["why"] == f"its second order was not answered: {why}" and row["chances"].keys() == {"quick 1", "which 1"} and "both" not in row
    )
    line = author_rules.shown(seen["record"])[row["n"]]
    assert f" not asked: its second order was not answered: {why} | Paying an empty cart" in line and "0.90" not in line
    assert row["what"] in [one["what"] for one in seen["said"]["issues"]] and seen["said"]["notes"][-1].endswith(
        f"held against them: {why}"
    )


def test_one_order_alone_blocks_and_shows_nothing():
    orders = [({"r1": 0.9, "f1": 0.0, "none": 0.1}, None)]
    assert author_rules.verdict(orders, {"r1"}, {"r1"}, 0.0) == author_rules.verdict(orders, {"r1"}, set(), 0.0) == (UNDER, "r1")


def test_all_rounds_share_one_bound_and_each_leaves_a_part_of_it_for_the_next(review, monkeypatch):
    decide, given, took = author_rules.decide, list[float](), list[float]()

    def timed(*of: Any, seconds: float, **more: Any) -> tuple[dict[str, Any], str]:
        given.append(seconds)
        begun = time.monotonic()
        try:
            return decide(*of, seconds=seconds, **more)
        finally:
            took.append(time.monotonic() - begun)

    monkeypatch.setattr(author_rules, "decide", timed)
    review(of={"empty cart": {"which": YES}})
    all_ = 3 * author_rules.EACH  # of two findings, and of the rules that are read for them
    assert given[0] == pytest.approx(all_ * author_rules.FIRST, abs=1)
    assert given[1] == pytest.approx((all_ - took[0]) * author_rules.FIRST, abs=1)
    assert given[2] == pytest.approx((all_ - sum(took[:2])) * author_rules.FIRST, abs=1) and all_ - 60 < given[3] <= all_ - sum(took[:3])


def test_the_kept_files_have_all_rounds(review):
    seen = review(of={"empty cart": {"which": YES}})
    kept = {name: (seen["out"] / "author-rules" / "decider" / name).read_text().splitlines() for name in ("asked.jsonl", "answered.jsonl")}
    asked, answered = (
        [(row["id"], list(row[part])) for row in map(json.loads, kept[name])]
        for name, part in (("asked.jsonl", "questions"), ("answered.jsonl", "p"))
    )
    assert (
        asked
        == answered
        == [
            ("1", ["quick 1"]),
            ("2", ["quick 1"]),
            ("1", ["which 1"]),
            ("1", ["which 1 back", "guard"]),
            ("1", ["said"]),
        ]
    )


def _is_there(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_decider_that_hangs_is_ended_in_time_with_all_that_it_started(review, monkeypatch, tmp_path):
    """What it had said by then counts, and a part of the time is left for the other order of that."""
    monkeypatch.setattr(author_rules, "MOST", 12)
    monkeypatch.setattr(author_rules, "FIRST", 0.3)
    seen = review(of={"empty cart": {"which": YES}}, how="hangs")
    assert _outcomes(seen) == [(1, BLOCKED, 1), (2, NOT_ASKED, None)]
    assert seen["said"]["notes"][-1].endswith("held against them: the decider was not through after 4 seconds")
    pids = [int(pid) for pid in (tmp_path / "plays.json.pids").read_text().split()]
    ends = time.monotonic() + 5
    while any(map(_is_there, pids)) and time.monotonic() < ends:
        time.sleep(0.05)
    assert len(pids) == 2 and not any(map(_is_there, pids))


def test_a_stop_of_the_review_ends_the_decider_too(tmp_path):
    (tmp_path / "decider.py").write_text(DECIDER)
    (tmp_path / "plays.json").write_text(json.dumps({"how": "hangs", "then": "answers", "of": {}}))
    pids, command = tmp_path / "plays.json.pids", [sys.executable, "-I", str(tmp_path / "decider.py"), str(tmp_path / "plays.json")]

    def stop_when_it_runs():
        while not (pids.exists() and len(pids.read_text().split()) == 2):
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    with stop_is_heard():
        threading.Thread(target=stop_when_it_runs, daemon=True).start()
        with pytest.raises(SystemExit):
            row = {"id": "1", "state": "# finding\nx", "questions": {"quick 1": author_rules.GUARD}}
            author_rules.decide(command, [row], scratch=tmp_path, seconds=30, keep=lambda _name, _text: None)
    ends = time.monotonic() + 5
    while any(_is_there(int(pid)) for pid in pids.read_text().split()) and time.monotonic() < ends:
        time.sleep(0.05)
    assert not any(_is_there(int(pid)) for pid in pids.read_text().split())


def test_a_decider_that_cannot_be_started_blocks_nothing_and_that_is_told(review):
    seen = review(of={"empty cart": {"which": YES}}, command=["/nowhere/decider"])
    assert [outcome for _, outcome, _ in _outcomes(seen)] == [NOT_ASKED, NOT_ASKED] and len(seen["said"]["issues"]) == 2
    assert seen["said"]["notes"][-1].endswith("the decider could not be started: No such file or directory")


def test_a_fault_of_our_own_takes_no_finding_away(review, monkeypatch):
    def breaks(*_of):
        raise KeyError("r9")

    monkeypatch.setattr(Said, "_verdict", breaks)
    seen = review(of={"empty cart": {"which": YES}})
    assert len(seen["said"]["issues"]) == 2 and seen["said"]["notes"][-1].startswith(
        "The findings were not held against the author's rules (KeyError"
    )
    assert seen["record"]["not_held"] == "KeyError: 'r9'"


# -- what stays as it was, and what it costs --------------------------------------------------------------------------------


def test_without_the_option_nobody_is_asked_and_the_review_is_the_same(review, shop):
    off = review(command=())
    on = review(how="rubbish")
    assert (
        not (off["writer"] or off["readers"] or off["decider"])
        and off["record"] is None
        and off["said"]["notes"] == on["said"]["notes"][:-1]
    )
    assert (
        off["asked"]
        == on["asked"]
        == [one.rstrip("\n") + "\n" for one in one_reader.questions(shop.path, "HEAD~1", "HEAD", "m", says=SAYS)]
    )
    others = {"seconds", "graph_seconds", "notes", "uses", "steps"}
    assert {name: one for name, one in off["said"].items() if name not in others} == {
        name: one for name, one in on["said"].items() if name not in others
    }
    assert not any(word in json.dumps(off["said"]) for word in ("rule", "decider", "went"))


def test_the_price_has_each_call(review):
    said = review()["said"]
    assert sorted(use["input"] for use in said["uses"]) == [50, 50, 500, 5_000] and said["steps"] == 4


def test_whoever_waits_hears_that_the_decider_is_still_at_work(monkeypatch, capsys):
    """The review by the graph takes a program that says nothing for sixteen minutes for one that hangs, and the decider can take longer for one round."""
    said, waits = threading.Event(), one_reader._say
    monkeypatch.setattr(one_reader, "SAYS_EVERY", 0.01)
    monkeypatch.setattr(one_reader, "_say", lambda what: (waits(what), what.startswith("still ") and said.set()))
    with one_reader._says_on("holds 70 findings against the author's rules"):
        assert said.wait(20)
    assert "still holds 70 findings against the author's rules" in capsys.readouterr().err


# -- who reads the record -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sentence", "of", "yes", "step"),
    [
        ("Nobody pays twice.", {}, ({}, {}), "words not read: the sentence stands in none of the 7 pieces"),
        ("We tested it by hand.", {}, ({}, {}), "no rule, because: piece 3 (description) passed over"),
        (
            "An empty cart is refused\nfrom now on.",
            {},
            ({}, {REFUSES["quote"]: "no"}),
            "rule may not block: rule 1, the two readers say yes and no",
        ),
        ("An empty cart is refused from now on.", {}, ({}, {}), f"chose none or another: none 1.00 {ALONE}; rule 1 0.00 {ALONE}"),
        (
            "An empty cart is refused from now on.",
            {"which": {"f1": 0.8}},
            ({}, {}),
            f"another: the unsaid fault of rule 1 0.80 {ALONE}; rule 1 0.00 {ALONE}",
        ),
        (
            "An empty cart is refused from now on.",
            {"which": {"r2": 0.5}},
            ({}, {}),
            f"chose none or another: rule 2 0.50 {ALONE}; rule 1 0.00 {ALONE}",
        ),
        ("An empty cart is refused from now on.", {"which": {"r1": 0.5}}, ({}, {}), "under the limit (limit 0.50): rule 1, 0.50 together"),
        ("An empty cart is refused from now on.", {"which": YES, "guard": 0.8}, ({}, {}), "held back by the guard, 0.80 (limit 0.30)"),
        (
            "Closing a cart takes longer now.",
            {"which": SAYS_IT},
            ({}, {}),
            "blocked by rule 2 in the description, 0.90 together, guard 0.00, the author's sentence alone 0.95, its rule",
        ),
        (
            "An empty cart is refused from now on.",
            {"which": YES},
            ({}, {}),
            "blocked by rule 1 beside the finding, 0.90 together, guard 0.00, the author's sentence alone 0.95, its rule",
        ),
        (
            "Closing a cart takes longer now.",
            {"which": YES},
            ({}, {}),
            "blocked by rule 1 beside the finding, 0.90 together, guard 0.00, the author's sentence alone 0.95, another rule",
        ),
    ],
)
def test_who_knows_the_sentence_hears_at_which_step_a_finding_got_through(review, capsys, sentence, of, yes, step):
    seen = review(of={"empty cart": of}, yes=yes, rows=[EMPTY])
    author_rules.main([str(seen["out"] / "author-rules.json"), "--says", "1", sentence])
    sums, line = capsys.readouterr().out.splitlines()
    assert sums == seen["record"]["sums"] and line.startswith("1. shop/cart.py:14 ")
    assert step in line


def test_the_record_has_every_piece_every_rule_and_what_was_asked(review):
    record = review(of={"empty cart": {"which": YES}})["record"]
    assert [(one["n"], one["source"], one["at"], one["became"]) for one in record["pieces"]] == [
        (1, "description", "description", "passed over"),
        (2, "description", "description", "rule 2"),
        (3, "description", "description", "passed over"),
        (4, "document", "docs/cart.md:1", "passed over"),
        (5, "document", "docs/cart.md:3", "passed over"),
        (6, "document", "docs/cart.md:4", "passed over"),
        (7, "comment", "shop/cart.py:11", "rule 1"),
    ]
    assert (
        record["rules"][0].items()
        >= {"n": 1, "piece": 7, "kind": "wants", "seen": REFUSES["seen"], "border": REFUSES["border"], "at": "shop/cart.py:11"}.items()
    )
    assert record["seconds"].keys() == {"writer", "reader1", "reader2", "decider"} and len(record["uses"]) == 3
    assert all(row["asked"].startswith(row["what"]) and row["outcome"] in OUTCOMES for row in record["findings"])
