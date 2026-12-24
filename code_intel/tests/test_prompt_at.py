"""eval/review/prompt_at.py: what each unit's prompt showed at each missed gold. Model-free, counts only."""

from __future__ import annotations

import json
import os

import pytest

from eval.review import prompt_at as pa

pytestmark = pytest.mark.measuring

CART = "shop/cart.py"
GOLD = pa.gold_of({"gold": [CART, 40, 41], "defect": "g1", "arm": "now4f", "stage": "never-drafted"})


def unit(uid="u1", *, symbol="Cart.total", start=30, end=60, shown=(), context=(), own=(), parts=("prompt",)):
    return pa.UnitView(
        uid,
        symbol,
        CART,
        start,
        end,
        list(shown),
        [dict(c) for c in context],
        [dict(o) for o in own],
        None if parts is None else list(parts),
    )


def item(kind, line, end=None, code="x = 1", path=CART, side="head"):
    return {"kind": kind, "path": path, "line": line, "end_line": end or line, "side": side, "code": code}


def test_where_the_units_own_diff_and_body_showed_the_gold():
    """The diff beats the body; a capped body that kept only lines near the gold is near-only; a unit that holds the
    gold and shows none of it is not-shown; no unit holding it is no-unit. A base line's number is not a head line's."""
    assert pa.shown_at(unit(shown=[(CART, 41, 41, "diff"), (CART, 30, 60, "body")]), GOLD, 10) == "diff"
    assert pa.shown_at(unit(shown=[(CART, 30, 60, "body")]), GOLD, 10) == "body"
    assert pa.shown_at(unit(shown=[(CART, 30, 32, "body"), (CART, 48, 50, "body")]), GOLD, 10) == "near-only"
    assert pa.shown_at(unit(shown=[(CART, 55, 60, "body"), (CART, 40, 41, "base-body")]), GOLD, 10) == "not-shown"
    rows = [pa.gold_row([unit(shown=[(CART, 30, 60, "body")])], None, GOLD, ("Cart.total", "function"))]
    rows.append(pa.gold_row([unit(shown=[(CART, 40, 41, "diff")], parts=[])], None, GOLD, ("Cart.total", "function")))
    rows.append(pa.gold_row([unit(start=1, end=10)], None, GOLD, ("Cart.total", "function")))
    assert [r["shown"] for r in rows] == ["body", "not-sent", "no-unit"]  # a prompt that never went out showed nothing


def test_code_intels_context_at_and_near_the_gold_is_counted_by_kind():
    """A callee item spanning the gold is at it; a caller 6 lines off is near; a base item and a far one are neither.
    Another unit that shows the gold as its callee is counted apart (elsewhere); one whose call never went out is not."""
    holding = unit(context=[item("callee", 38, 44), item("caller", 47), item("caller", 41, side="base"), item("test", 200)])
    other = unit("u2", symbol="Cart.pay", start=100, end=120, context=[item("callee", 39, 42)])
    unsent = unit("u3", symbol="Cart.refund", start=200, end=220, context=[item("callee", 40, 41)], parts=[])
    row = pa.gold_row([holding, other, unsent], None, GOLD, ("Cart.total", "function"))
    assert (row["context_at"], row["context_near"], row["elsewhere"]) == ({"callee": 1}, {"caller": 1}, {"callee": 1})


def test_numbered_facts_near_the_gold_say_whether_a_call_carried_them():
    """E1 sits at the gold and is in u1's call; E2 is u1's, near the gold, but its call never went out (u1's other
    part did not carry it); E3 is u2's and u2's call carried it; E6 is u2's and its call did not; E4 is no unit's; E5
    is far. None when the run numbered no facts."""
    facts = {
        "E1": {"n": "E1", "kind": "fact:callers", "path": CART, "line": 41},
        "E2": {"n": "E2", "kind": "fact:raises", "path": CART, "line": 45},
        "E3": {"n": "E3", "kind": "fact:writes", "path": CART, "line": 33},
        "E4": {"n": "E4", "kind": "fact:reads", "path": CART, "line": 50},
        "E5": {"n": "E5", "kind": "fact:reads", "path": CART, "line": 300},
        "E6": {"n": "E6", "kind": "fact:reads", "path": CART, "line": 36},
    }
    holding = unit(own=[facts["E1"], facts["E2"]], parts=["frame\nE1 [id] callers of total (shop/cart.py:41)"])
    other = unit("u2", symbol="Cart.pay", start=100, end=120, own=[facts["E3"], facts["E6"]], parts=["E3 [id] writes (shop/cart.py:33)"])
    assert pa.facts_at(facts, [holding, other], GOLD, 10) == (
        {"sent": 1, "not-sent": 1, "sent-elsewhere": 1, "other-unit": 1, "no-unit": 1},
        {"fact:callers": 1, "fact:writes": 1},
    )
    assert pa.facts_at(None, [holding], GOLD, 10) is None


def test_a_split_prompt_says_which_part_carried_what_sat_near_the_gold():
    """u1's prompt went out in 3 parts: part 2 carries the callee item at the gold, part 3 the numbered fact."""
    callee = item("callee", 39, 42, code="\n    def rate(self):\n        return self.base * 2")
    holding = unit(
        context=[callee],
        own=[{"n": "E1", "kind": "fact:callers", "path": CART, "line": 41}],
        parts=["frame part 1", "frame part 2\n    def rate(self):", "frame part 3\nE1 [id] callers (shop/cart.py:41)"],
    )
    assert pa.parts_at([holding], GOLD, 10) == (3, [2, 3])
    row = pa.gold_row([holding], None, GOLD, ("Cart.total", "function"))
    assert pa.counts([row])["now4f"]["golds_near_in_a_later_part"] == 1


def test_a_gold_no_unit_holds_takes_its_parts_from_the_calls_that_carried_something_near_it():
    """The gold sits in a caller of u2 (no unit holds it): u2's prompt went out in 2 parts and part 2 carried that
    caller; u3 went out whole and carried nothing near the gold."""
    caller = item("caller", 38, 43, code="    subtotal = total(items) + fee")
    carrier = unit(
        "u2", symbol="Cart.pay", start=100, end=120, context=[caller], parts=["frame 1", "frame 2\n    subtotal = total(items) + fee"]
    )
    bystander = unit("u3", symbol="Cart.refund", start=200, end=220, parts=["frame"])
    row = pa.gold_row([carrier, bystander], None, GOLD, ("Cart.checkout", "function"))
    assert (row["shown"], row["elsewhere"], row["parts"], row["near_parts"]) == ("no-unit", {"caller": 1}, 2, [2])


def test_the_private_rows_name_the_units_and_the_exact_prompts_of_each_gold():
    """For a read of the very prompts the model saw: the units holding the gold first (sent or not), then the sent
    units whose calls carried something near it, each with its calls' prompt hashes in order. A unit with nothing at
    the gold is not listed."""
    held = unit("u1", parts=["p1", "p2"])
    unsent = unit("u4", symbol="Cart.tax", start=35, end=50, parts=[])
    carrier = unit(
        "u2", symbol="Cart.pay", start=100, end=120, context=[item("caller", 41, code="    x = total()")], parts=["    x = total()"]
    )
    bystander = unit("u3", symbol="Cart.refund", start=200, end=220, parts=["frame"])
    got = pa.private_row([bystander, carrier, held, unsent], GOLD)
    assert [(u["unit"], u["holds"], u["sent"], len(u["prompts"])) for u in got["units"]] == [
        ("u1", True, True, 2),
        ("u4", True, False, 0),
        ("u2", False, True, 1),
    ]
    assert got["units"][0]["prompts"][0] == pa._sha("p1") and got["stage"] == "never-drafted"


def test_the_owner_of_a_line_is_cut_as_the_units_are():
    """The outermost def owns its nested defs; a class owns only its body outside its members; decorators belong to
    their def; anything else is the module's."""
    src = "import os\n\n\nclass Cart:\n    TAX = 2\n\n    @property\n    def total(self):\n        def inner():\n            return 1\n        return inner()\n"
    assert [pa.owner_at(src, n) for n in (1, 5, 7, 10)] == [
        ("<module>", "module"),
        ("Cart", "class"),
        ("Cart.total", "function"),
        ("Cart.total", "function"),
    ]
    assert pa.owner_at("def broken(:\n", 1) is None


def test_whether_the_golds_function_was_named():
    owner = ("Cart.total", "function")
    assert pa.named([unit()], owner, CART) == "own-unit"
    assert pa.named([unit(parts=[])], owner, CART) == "own-unit-not-sent"  # its prompt alone passed the line: no call
    caller = unit("u2", symbol="Cart.pay", start=100, end=120, parts=["    return self.total() + fee"])
    assert pa.named([caller], owner, CART) == "named-elsewhere"
    assert pa.named([unit("u2", symbol="Cart.pay", parts=["totally"])], owner, CART) == "not-named"  # a whole word only
    assert (pa.named([], ("<module>", "module"), CART), pa.named([], None, CART)) == ("module-level", "unknown")


def test_the_counts_are_per_arm_split_by_stage_and_an_invalid_draw_is_apart():
    bad = pa.gold_of({"gold": [CART, 40, 41], "id": "g2", "arm": "now4f", "valid": False, "stage": "never-drafted"})
    rows = [pa.gold_row([unit(shown=[(CART, 40, 41, "diff")])], None, g, ("Cart.total", "function")) for g in (GOLD, bad)]
    rows.append({"id": "g3", "arm": "now4f", "error": "RuntimeError"})
    got = pa.counts(rows)
    assert sorted(got) == ["now4f", "now4f (INVALID)"]
    arm = got["now4f"]
    assert (arm["golds"], arm["errors"], arm["shown"], arm["named"]) == (2, {"RuntimeError": 1}, {"diff": 1}, {"own-unit": 1})
    assert arm["by_stage"] == {"never-drafted": {"golds": 1, "shown": {"diff": 1}}} and arm["golds_with_numbered_facts"] == 0


HELPERS = "def rate(base):\n    factor = 2\n    return base * factor\n"
CART_BASE = "from shop.helpers import rate\n\n\ndef total(items):\n    return sum(items)\n"
CART_HEAD = "from shop.helpers import rate\n\n\ndef total(items):\n    if not items:\n        return None\n    return rate(sum(items))\n"


def test_a_real_review_is_read_model_free_and_writes_no_text(git_repo, tmp_path, capsys):
    """The change makes total() return None for an empty cart and call rate(). A gold at that line had its own unit and
    was in its diff; a gold in the unchanged rate() had no unit, and total()'s prompt names it. Nothing is sent to a
    model, and the rows and the printed counts hold no code, path or name."""
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/helpers.py", HELPERS)
    repo.write("shop/cart.py", CART_BASE)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    runs = [
        {"repo": str(repo.path), "range": "HEAD~1..HEAD", "gold": ["shop/cart.py", 6, 6], "defect": "d1", "arm": "t"},
        {"repo": str(repo.path), "range": "HEAD~1..HEAD", "gold": ["shop/helpers.py", 3, 3], "defect": "d2", "arm": "t"},
    ]
    (tmp_path / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs))
    out = tmp_path / "rows.jsonl"
    private, prompts = tmp_path / "private.jsonl", tmp_path / "prompts"
    argv = ["--runs", str(tmp_path / "runs.jsonl"), "--extra", "--units --units-only --no-cache", "--out", str(out)]
    assert pa.main([*argv, "--private", str(private), "--prompt-dir", str(prompts)]) == 0
    printed = capsys.readouterr().out
    rows = {r["id"]: r for r in map(json.loads, out.read_text().splitlines())}
    assert all("error" not in r for r in rows.values()), rows
    assert (rows["d1"]["shown"], rows["d1"]["named"], rows["d1"]["parts"]) == ("diff", "own-unit", 1)
    assert (rows["d2"]["shown"], rows["d2"]["named"]) == ("no-unit", "named-elsewhere")
    secret = {r["id"]: r for r in map(json.loads, private.read_text().splitlines())}
    own = secret["d1"]["units"][0]
    assert own["holds"] and own["unit"].startswith("shop/cart.py:total")  # PRIVATE: the unit's id, for the read
    assert "return None" in (prompts / f"{own['prompts'][0]}.txt").read_text()  # the very prompt its call carried
    for text in (printed, out.read_text()):
        assert "shop/" not in text and "total" not in text and "rate(" not in text and "return" not in text


# -- --units-out: every unit verbatim, the whole-change call, and why callers were not shown --------------------------


def test_why_a_units_prompt_showed_no_callers_is_named():
    """Callers shown, some shown with more left out, all left out by the unit's budget or cap, none found by the graph,
    or no context attached at all."""
    from dataclasses import replace

    base = replace(unit(), graph=True)
    caller = [item("caller", 41)]
    assert pa.caller_cut(replace(unit(), graph=False)) == "no_graph"
    assert pa.caller_cut(replace(base, context=caller)) == "shown"
    assert pa.caller_cut(replace(base, context=caller, more={"callers": 3})) == "shown_some_cut"
    assert pa.caller_cut(replace(base, more={"callers": 2})) == "budget_or_cap"
    assert pa.caller_cut(base) == "none_found"


def test_a_units_record_carries_what_its_prompt_showed_verbatim():
    """The shown runs and the items (with their code) as the unit had them, its calls by hash, what it left out, and its
    own numbered items: None on a pin that numbers none, a list on one that does."""
    from dataclasses import replace

    u = replace(
        unit(
            shown=[(CART, 41, 41, "diff"), (CART, 30, 60, "body"), (CART, 12, 12, "base-diff")],
            context=[item("callee", 70, 72, code="def rate(x):")],
            own=[{"n": "E3"}],
            parts=["p1", "p2"],
        ),
        kind="method",
        more={"callers": 4},
        cut=["body: 20 of 31 lines shown"],
        graph=True,
    )
    rec = pa.unit_record(u, numbered=True)
    assert rec["shown"] == [[CART, 41, 41, "diff"], [CART, 30, 60, "body"], [CART, 12, 12, "base-diff"]]
    assert rec["items"] == [item("callee", 70, 72, code="def rate(x):")] and rec["parts"] == [pa._sha("p1"), pa._sha("p2")]
    assert (rec["kind"], rec["sent"], rec["more"], rec["cut"], rec["asked"], rec["caller_cut"]) == (
        "method",
        True,
        {"callers": 4},
        ["body: 20 of 31 lines shown"],
        ["E3"],
        "budget_or_cap",
    )
    assert pa.unit_record(u, numbered=False)["asked"] is None


def test_the_whole_change_call_is_every_prompt_no_unit_sent_and_its_hash_is_checked():
    u = unit(parts=["unit part"])
    got = pa.Capture([u], None, "", calls=["whole one", "unit part", "whole one", "whole two"], rebuilt_sha256="abc")
    assert pa.whole_record(got, "abc") == {
        "parts": [pa._sha("whole one"), pa._sha("whole two")],
        "recorded_sha256": "abc",
        "rebuilt_sha256": "abc",
        "match": True,
    }
    assert pa.whole_record(got, "def")["match"] is False
    assert pa.whole_record(got, None)["match"] is None


def _numbered(n: str, kind: str) -> dict:
    return {"n": n, "kind": kind, "id": f"id-{n}", "path": CART, "line": 4, "unit": "u", "text": f"text {n}"}


SENT = "\n".join(["E2 [body:a.py:4] x (a.py:4)", "### C3 [4b5c1189891a] WARNING r (k): t (a.py:4)", "E10 [caller:b.py:9] y"])


def test_numbered_lists_every_item_verbatim_in_item_order():
    facts = {"E10": _numbered("E10", "fact:caller"), "E2": _numbered("E2", "fact:body")}
    items = {"F1": _numbered("F1", "finding"), "C3": _numbered("C3", "check")}
    got = pa.Capture([], facts, "", calls=[SENT, "Fragment 1 of 2 of F1. Answer F1 for this fragment.\nF1 piece"], items=items)
    assert pa.numbered_record(got) == [facts["E2"], facts["E10"], items["C3"], items["F1"]]
    assert pa.numbered_record(pa.Capture([], None, "")) == []


def test_numbered_keeps_only_items_a_sent_prompt_shows():
    """A prompt fitted to the window is built again with fewer items: the first build's extra numbers never went out."""
    facts = {n: _numbered(n, "fact:caller") for n in ("E1", "E2", "E3")}
    rule = "ADDRESS EVERY NUMBERED CODE-INTEL ITEM: E1..E2 (2 in all).\nE3 SAFE: why this change cannot break there"
    got = pa.Capture([], facts, "", calls=["E1 [caller:b.py:1] y\nE2 [caller:b.py:2] y\n\n" + rule])
    assert [i["n"] for i in pa.numbered_record(got)] == ["E1", "E2"]


def test_change_record_carries_the_numbered_items(tmp_path):
    got = pa.Capture([], {"E1": _numbered("E1", "fact:test")}, "", calls=["E1 [test:t.py:4] reaches it"])
    rec = pa.change_record([{"gold": [CART, 4, 4], "defect": "d1"}], got, "a...b", tmp_path)
    assert rec["numbered"] == [_numbered("E1", "fact:test")]


def test_the_own_items_seam_passes_on_any_further_argument():
    """A pin whose _own_items takes more than (report, units), e.g. the units' prompts, still reviews through the seam."""

    class Unit:
        id = "u1"

    seen = pa._Seen()
    wrapped = pa._record_own(seen, lambda report, units, prompts, *, ranked=False: [[{"n": "E1", "p": prompts[0]}] for _ in units])
    assert wrapped(None, [Unit()], ["the prompt"], ranked=True) == [[{"n": "E1", "p": "the prompt"}]]
    assert seen.own == {"u1": [{"n": "E1", "p": "the prompt"}]}


def test_the_flag_and_finding_numbering_is_recorded_through_its_seam():
    class Address:
        @staticmethod
        def fact_items(facts):
            return [_numbered("E1", "fact:caller")]

        @staticmethod
        def flag_items(flags):
            return [_numbered(f"C{f['rank']}", "check") for f in flags]

        @staticmethod
        def finding_items(findings):
            return [_numbered("F1", "finding")]

    seen = pa._Seen()
    done = pa._hooks(seen, {"backend": None, "unit_review": None, "unit_pass": None, "address": Address})
    try:
        assert Address.flag_items([{"rank": 2}]) == [_numbered("C2", "check")]  # the seam returns what it made
        Address.finding_items([{}])
        Address.fact_items([])
    finally:
        for module, name, old in reversed(done):
            setattr(module, name, old)
    assert sorted(seen.items) == ["C2", "F1"] and sorted(seen.facts or {}) == ["E1"]
    assert Address.flag_items([{"rank": 5}]) == [_numbered("C5", "check")] and "C5" not in seen.items  # restored


def test_units_out_lists_every_unit_and_the_whole_change_call_of_a_real_review(git_repo, tmp_path, capsys, request):
    """Whole change plus units: every unit the run built, once per change; the whole-change prompt by hash, with every
    prompt in --prompt-dir; the arm's recorded hash checked against the rebuilt review's own."""
    old_umask = os.umask(0o022)  # a permissive umask, so the owner-only modes below come from prompt_at, not the shell
    request.addfinalizer(lambda: os.umask(old_umask))
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/helpers.py", HELPERS)
    repo.write("shop/cart.py", CART_BASE)
    repo.commit("cart")
    repo.write("shop/cart.py", CART_HEAD)
    repo.commit("an empty cart has no total")
    gold = {"repo": str(repo.path), "range": "HEAD~1..HEAD", "gold": ["shop/cart.py", 6, 6], "defect": "d1", "arm": "t", "pr": 7}

    def run(review: dict | None) -> dict:
        row = gold | ({"review": "arm.json"} if review is not None else {})
        if review is not None:
            (tmp_path / "arm.json").write_text(json.dumps(review))
        (tmp_path / "runs.jsonl").write_text(json.dumps(row) + "\n")
        argv = ["--runs", str(tmp_path / "runs.jsonl"), "--extra", "--units --no-cache"]
        assert pa.main([*argv, "--units-out", str(tmp_path / "units.jsonl"), "--prompt-dir", str(tmp_path / "p")]) == 0
        printed = capsys.readouterr().out
        assert "shop/" not in printed and "return" not in printed  # the counts on stdout never carry a path or code
        (change,) = [json.loads(x) for x in (tmp_path / "units.jsonl").read_text().splitlines()]
        return change

    change = run(None)
    assert (tmp_path / "units.jsonl").stat().st_mode & 0o777 == 0o600 and (tmp_path / "p").stat().st_mode & 0o777 == 0o700
    assert all(f.stat().st_mode & 0o777 == 0o600 for f in (tmp_path / "p").iterdir())
    assert (change["range"], change["pr"], change["ids"], change["error"]) == ("HEAD~1..HEAD", 7, ["d1"], None)
    total = next(u for u in change["units"] if u["id"].startswith("shop/cart.py:total"))
    assert total["sent"] and total["kind"] == "function" and any(s[3] == "diff" for s in total["shown"]) and total["asked"] is None
    assert change["numbered"] == []  # nothing is numbered unless every item must be answered
    assert change["whole"]["parts"], "the whole-change call went out"
    for sha in [*total["parts"], *change["whole"]["parts"]]:
        assert (tmp_path / "p" / f"{sha}.txt").is_file()
    assert change["whole"]["match"] is None  # no arm review named
    rebuilt = change["whole"]["rebuilt_sha256"]
    if rebuilt is not None:  # the review records its whole-change prompt's hash
        assert run({"stats": {"model_prompt": {"sha256": rebuilt}}})["whole"]["match"] is True
        assert run({"stats": {"model_prompt": {"sha256": "0" * 64}}})["whole"]["match"] is False


def test_private_outputs_are_owner_only_also_when_the_file_existed(tmp_path):
    old = tmp_path / "old.jsonl"
    old.write_text("before")
    old.chmod(0o644)
    pa._private(old, "after")
    pa._private(tmp_path / "new.jsonl", "fresh")
    assert old.read_text() == "after" and old.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "new.jsonl").stat().st_mode & 0o777 == 0o600


def test_an_existing_private_file_is_narrowed_before_any_byte_is_written(tmp_path, monkeypatch):
    old = tmp_path / "old.jsonl"
    old.write_text("before")
    old.chmod(0o644)
    modes: list[int] = []
    real = os.fdopen

    class Spy:
        """The opened file, noting its mode at each write."""

        def __init__(self, fd: int, *args: object, **kwargs: object) -> None:
            self.f = real(fd, *args, **kwargs)  # type: ignore[call-overload]

        def fileno(self) -> int:
            return self.f.fileno()

        def write(self, text: str) -> int:
            modes.append(os.fstat(self.f.fileno()).st_mode & 0o777)
            return self.f.write(text)

        def __enter__(self) -> Spy:
            return self

        def __exit__(self, *exc: object) -> None:
            self.f.close()

    monkeypatch.setattr(pa.os, "fdopen", Spy)
    pa._private(old, "after")
    assert modes == [0o600]  # never a byte of the new text while the old, wider mode is still on the file
    assert old.read_text() == "after"
