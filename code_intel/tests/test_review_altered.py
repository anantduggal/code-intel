"""What the model says is other now is looked for in the whole project, and each place that comes back wants an answer. The model is a stand-in."""

from __future__ import annotations

import asyncio
import io
import json

import pytest

from code_intel.review import altered, flows
from code_intel.review import graph_tools as gt
from code_intel.review.engine import review
from code_intel.review.start import Lead, once_more
from code_intel.tests.test_review_flows import EMPTY, _model, _run

API = "def pay(request):\n    save(request.form)\n    return redirect('/orders')\n\n\ndef save(form):\n    return form\n"
FILES = {
    "shop/api.py": API,
    "shop/urls.py": "from shop.api import pay\n\nROUTES = {'/cart/pay': pay}\n",
    "templates/cart.html": '<h1>Cart</h1>\n<form method="post" action="/cart/pay">\n  <button>Pay</button>\n</form>\n',
    "config/shop.toml": "[shop]\nretry_after = 3\n",
    "shop/retry.py": "import os\n\n\ndef wait():\n    return int(os.environ['RETRY_AFTER'])\n",
    "web/order.js": "export function order() {\n  return fetch('/cart/pay', { method: 'POST' })\n}\n",
    "tests/test_pay.py": "def test_pay(client):\n    assert client.post('/cart/pay').status == 302\n",
}
ROW = {"at": "shop/api.py:3", "before": "it answers with a redirect", "now": "it answers with JSON", "words": ["/cart/pay"]}


@pytest.fixture
def change(git_repo):
    repo = git_repo("forms")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("a shop")
    repo.write("shop/api.py", API.replace("redirect('/orders')", "{'go': '/orders'}"))
    repo.commit("paying answers with JSON")
    return repo, review(repo.path, "HEAD~1..HEAD")


def _hands_in(*rows: dict, answers: tuple[dict, ...] = (), issues: tuple[dict, ...] = ()):
    return _model(json.dumps({"leads": list(answers), "issues": list(issues)}), [("changed", {"rows": list(rows)})])


FINE = [{"places": "1", "why": "It only names the route."}, {"places": [3], "why": "It hands the answer on."}]
BROKEN = {"n": 1, "breaks": [2], "fine": FINE, "why": "The browser shows raw JSON."}
RAW = {
    "path": "templates/cart.html",
    "line": 2,
    "what": "Who pays sees raw JSON.",
    "severity": "high",
    "confidence": 9,
    "chain": "a -> b",
}


def test_everybody_who_says_the_words_comes_back_with_the_code_around_a_template_too_and_tests_are_counted(change, monkeypatch, capsys):
    repo, _ = change
    ask, seen = _hands_in(ROW, answers=(BROKEN | {"issue": "templates/cart.html:2"},), issues=(RAW,))
    _run(repo, monkeypatch, capsys, ask)
    [reply] = seen["replies"]
    at = [reply.index(place) for place in ("(shop/urls.py:3)", "(templates/cart.html:2)", "(web/order.js:2)")]
    assert "LEAD 1. it answers with JSON" in reply and at == sorted(at)
    assert "    3 |   <button>Pay</button>" in reply and "1 are in tests" in reply and "tests/test_pay.py" not in reply


def test_who_has_a_link_in_the_graph_is_counted_and_only_the_others_want_an_answer(change):
    """What is linked ``callers`` gives with its code; no tool names a word in a table, so it stood among sixty calls and nobody saw it."""
    repo, _ = change
    repo.write("shop/again.py", "from shop.api import save\n\n\ndef again(form):\n    return save(form)\n")
    repo.write(
        "tools/docs.py",
        "LOOKS_FOR = [\n    'save',\n]\n\n\ndef calls(text):\n    return [name for name in LOOKS_FOR if text.startswith(name + '(')]\n",
    )
    repo.commit("who saves")
    repo.write("shop/api.py", API.replace("    return form", "    return [form]"))
    repo.commit("a list comes back")
    ctx = review(repo.path, "HEAD~1..HEAD").context
    said, [lead] = altered.take(ctx, [{"now": "it gives a list", "words": ["save"]}], 1)
    assert (
        lead.places == [("tools/docs.py", 2)]
        and "text.startswith(name + '(')" in said
        and "4 more lines are uses that the graph knows" in said
    )
    said, leads = altered.take(ctx, [{"now": "it gives a list", "words": ["again"]}], 1)
    assert not leads and "Nobody says `again` without a link." in said


def test_a_line_that_begins_as_an_import_comes_last_and_leaves_its_room_to_the_others(change):
    """Such a line can do more, so it is a place like any other: no form of it is taken for one that the graph knows."""
    repo, _ = change
    forms = [
        "import('/cart/pay')",
        "import /* late */ ('./send.js').then(({ send }) => send('/cart/pay'))",
        "import.meta.resolve('/cart/pay')",
        "import x from './x.js'; x('/cart/pay')",
    ]
    for n, form in enumerate(forms):
        repo.write(f"a/{n}.js", f"let before = {n}\n{form}\nlet after = {n}\n")
    repo.commit("some that bring something in")
    repo.write("shop/api.py", API)
    repo.commit("back again")
    said, [lead] = altered.take(review(repo.path, "HEAD~1..HEAD").context, [ROW], 1)
    assert [path for path, _ in lead.places] == ["shop/urls.py", "templates/cart.html", "web/order.js", *(f"a/{n}.js" for n in range(4))]
    assert "<button>Pay</button>" in said and "let before" not in said


def test_no_line_of_code_stands_twice_and_each_place_has_its_share_of_the_room(change):
    repo, _ = change
    repo.write("web/long.html", "".join("<a href='/cart/pay'>pay</a>\n" if n in (20, 22, 300) else f"<p>{n}</p>\n" for n in range(1, 400)))
    repo.commit("a long page")
    repo.write("shop/api.py", API)
    repo.commit("back again")
    said, [lead] = altered.take(review(repo.path, "HEAD~1..HEAD").context, [ROW], 1, 6_000)
    numbers = [
        line.partition(" |")[0].strip() for line in said.partition("(web/long.html:20)")[2].splitlines() if " | " in line and "<p>" in line
    ]
    assert len(lead.places) == 6 and len(numbers) == len(set(numbers)) and {"19", "21", "23", "299", "301"} <= set(numbers)
    assert len(said) < 6_000 + 1_000


@pytest.mark.parametrize("word", ["retry_after", "RETRY_AFTER", "retryAfter"])
def test_a_name_is_found_in_whatever_way_it_is_written(change, monkeypatch, capsys, word):
    repo, _ = change
    ask, seen = _hands_in(ROW | {"words": [word]}, answers=({"n": 1, "fine": [{"places": "1-9", "why": "Nothing reads it."}]},))
    _run(repo, monkeypatch, capsys, ask)
    assert "(config/shop.toml:2)" in seen["replies"][0] and "(shop/retry.py:5)" in seen["replies"][0]


def _holds(said: dict) -> dict[str, bool | None]:
    return {place["at"]: place["holds"] for place in said["leads"][0]["places"]}


def _in_turn(first, *answers: dict):
    """The model of *first*, and what it says when it is asked for what is still open."""
    asked: list[str] = []

    def ask(prompt, model, **kw):
        if any(".args=" in one for one in kw["mcp"]):
            asked.append(prompt)
            if len(asked) > 1:
                return json.dumps(answers[min(len(asked) - 2, len(answers) - 1)])
        return first(prompt, model, **kw)

    return ask, asked


def test_each_place_has_its_own_answer_and_the_broken_one_an_issue(change, monkeypatch, capsys):
    repo, _ = change
    ask, asked = _in_turn(_hands_in(ROW, answers=(BROKEN | {"issue": "templates/cart.html:2"},), issues=(RAW,))[0])
    said = _run(repo, monkeypatch, capsys, ask)
    assert _holds(said) == {"shop/urls.py:3": False, "templates/cart.html:2": True, "web/order.js:2": False}
    assert [one["path"] for one in said["issues"]] == ["templates/cart.html"] and len(asked) == 1


def test_a_place_without_a_word_stays_open_and_only_it_is_asked_for_again(change, monkeypatch, capsys):
    repo, _ = change
    later = {"leads": [{"n": 1, "breaks": "1", "why": "The browser shows raw JSON.", "issue": "templates/cart.html:2"}], "issues": [RAW]}
    ask, asked = _in_turn(_hands_in(ROW, answers=({"n": 1, "breaks": [], "fine": FINE},))[0], later)
    said = _run(repo, monkeypatch, capsys, ask)
    [again] = asked[1:]
    assert "NOW: it answers with JSON Its places: 1. templates/cart.html:2" in again and '<form method="post" action="/cart/pay">' in again
    assert _holds(said) == {"shop/urls.py:3": False, "templates/cart.html:2": True, "web/order.js:2": False}
    assert [one["path"] for one in said["issues"]] == ["templates/cart.html"]


def test_what_breaks_and_is_in_no_issue_is_asked_for_again(change, monkeypatch, capsys):
    repo, _ = change
    ask, asked = _in_turn(_hands_in(ROW, answers=(BROKEN,))[0], {"issues": [RAW]})
    said = _run(repo, monkeypatch, capsys, ask)
    assert len(asked) == 2 and "no issue says so" in asked[1] and [one["path"] for one in said["issues"]] == ["templates/cart.html"]


def test_what_nobody_answers_for_is_told(change, monkeypatch, capsys):
    repo, _ = change
    said = _run(repo, monkeypatch, capsys, _in_turn(_hands_in(ROW)[0], {"issues": []})[0])
    assert any("3 places" in one and "got no answer" in one for one in said["open"]), said["open"]


def test_who_has_no_room_is_counted_and_nobody_answers_for_him(change, monkeypatch, capsys):
    repo, _ = change
    monkeypatch.setattr("code_intel.review.altered._PLACES", 1)
    said = _run(repo, monkeypatch, capsys, _hands_in(ROW, answers=(BROKEN | {"breaks": [], "fine": FINE[:1]},))[0])
    assert _holds(said) == {"shop/urls.py:3": False} and any("2 more places" in one for one in said["open"]), said["open"]


@pytest.mark.parametrize(
    ("rows", "says"),
    [
        ([], "Nothing was handed in"),
        ([ROW | {"words": []}], "nobody was looked for"),
        ([ROW | {"words": ["nobody_says_this"]}], "Nobody else in the project says"),
        ("not a list", "Nothing was handed in"),
    ],
)
def test_what_leads_nowhere_says_so_and_is_no_lead(change, monkeypatch, capsys, rows, says):
    repo, _ = change
    ask, seen = _model(EMPTY, [("changed", {"rows": rows})])
    said = _run(repo, monkeypatch, capsys, ask)
    assert says in seen["replies"][0] and not said["leads"]


def test_it_takes_no_room_from_the_questions_of_the_reader(change):
    """The same question gets the same answer, whether or not something was handed in before it, and what was handed in goes out whole."""
    repo, report = change
    twice = [ROW, ROW | {"now": "it takes a form no more", "words": ["retry_after"]}]
    asks = ("context", {"symbol": "shop/api.py:1-7"})
    said = []
    for rows in ([], twice):
        with gt.GraphTools(report, repo.path, (gt.CHANGED, "context"), gt.Clock(tokens=130)) as tools:
            draw = tools.next_draw()
            whole = gt._served(tools, draw, gt.CHANGED, {"rows": rows}) if rows else ""
            said.append(gt._served(tools, draw, *asks))
            leads = tools.leads.get(draw, [])
    assert said[0] == said[1] and "def pay(request)" in said[0]
    assert len(leads) == 2 and all(f"({path}:{line})" in whole for lead in leads for path, line in lead.places)


def test_who_hands_in_again_and_again_gets_places_until_their_room_is_used_up(change, monkeypatch):
    repo, report = change
    monkeypatch.setattr(altered, "ROOM", 1_000)
    with gt.GraphTools(report, repo.path, (gt.CHANGED,)) as tools:
        draw = tools.next_draw()
        for _ in range(6):
            gt._served(tools, draw, gt.CHANGED, {"rows": [ROW]})
        many = [len(lead.places) for lead in tools.leads[draw]]
    assert many[0] == 3 and many[-1] == 1 and all(lead.places for lead in tools.leads[draw])


def test_the_answer_is_whole_and_takes_nothing_from_what_the_reader_may_read(change):
    repo, report = change
    tools = gt.GraphTools(report, repo.path, (*gt.TOOLS, gt.CHANGED), gt.Clock(turns=8, tokens=9_000))
    draw = tools.next_draw()
    text = gt._served(tools, draw, gt.CHANGED, {"rows": [ROW]})
    assert (
        all(place in text for place in ("(shop/urls.py:3)", "(templates/cart.html:2)", "(web/order.js:2)"))
        and tools._room(draw, 9_000) == tools._left(draw, 9_000) == 9_000
    )


@pytest.mark.parametrize("each", [1, 2, 4])
def test_who_hands_in_what_is_other_now_asks_as_many_rounds_as_who_does_not(change, monkeypatch, each):
    repo, _ = change
    repo.write("shop/names.py", "".join(f"name_{n} = '/cart/pay of an ordinary line, number {n}'\n" for n in range(6_000)))
    repo.commit("a long file")
    repo.write("shop/other.py", "x = 1\n")
    repo.commit("another change")
    report, now = review(repo.path, "HEAD~1..HEAD"), [100.0]
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])

    def rounds(*rows: dict) -> int:
        tools = gt.GraphTools(report, repo.path, (*gt.TOOLS, gt.CHANGED), gt.Clock(9e9, 8, 70_000, 37_000, 0.04))
        draw, done = tools.next_draw(), 0
        with tools.a_call(draw, asks=False):
            assert not rows or len(gt._served(tools, draw, gt.CHANGED, {"rows": list(rows)})) > 15_000
        while done < 20:
            now[0] += 5
            with tools.a_call(draw):
                first = 200 * done * each
                said = [
                    gt._served(tools, draw, "context", {"symbol": f"shop/names.py:{first + 1 + 200 * k}-{first + 200 * (k + 1)}"})
                    for k in range(each)
                ]
            if gt.NO_MORE in said:
                break
            done += 1
        return done

    assert rounds(*[ROW | {"now": f"other {n}"} for n in range(8)]) == rounds()


def test_what_is_asked_about_the_change_takes_no_line_from_the_change_nor_from_its_code(change, monkeypatch):
    repo, report = change
    text = report.change + "".join(
        f"diff --git a/a{n}.py b/a{n}.py\n--- a/a{n}.py\n+++ b/a{n}.py\n@@ -1 +1 @@\n-x = 0\n+x = '{'y' * 400 * n}'\n" for n in range(1, 9)
    )
    words = flows._instructions

    def below(opens: int, *, plain: bool):
        with monkeypatch.context() as patched:
            if plain:
                patched.setattr(flows, "_instructions", lambda text, limits, *, plain=True, alters=False: words(text, limits, plain=plain))
            asked = flows.question(report, text, limits=flows.Limits(90_000, opens))
        return asked.text[asked.text.index(flows.MATERIAL) :], asked.counts

    least = flows.estimate_tokens(words(flows.QUESTION, flows.Limits(90_000, 0)))
    for opens in range(least + flows.LEAST, least + flows.LEAST + 8_000, 100):
        assert below(opens, plain=False) == below(opens, plain=True)


def test_a_round_in_which_the_reader_only_says_what_is_other_now_is_none_of_its_questions(change, monkeypatch):
    repo, report = change
    now = [100.0]
    monkeypatch.setattr(gt.time, "monotonic", lambda: now[0])
    tools = gt.GraphTools(report, repo.path, (*gt.TOOLS, gt.CHANGED), gt.Clock(500, turns=2, tokens=60_000, question=2_000, again=0.04))
    draw = tools.next_draw()

    take = tools.take

    def slow(draw: int, args: dict) -> str:  # the whole project is looked through, and the next one of the same round follows at once
        now[0] += 3
        return take(draw, args)

    monkeypatch.setattr(tools, "take", slow)

    def ask(tool: str, args: dict, later: float) -> str:
        now[0] += later
        said = io.BytesIO()
        gt.serve_one(tools, io.BytesIO(json.dumps({"tool": tool, "args": args, "draw": draw}).encode() + b"\n"), said)
        return json.loads(said.getvalue())["text"]

    assert "Rounds of questions left: 2." in ask(gt.CHANGED, {"rows": [ROW]}, 10)
    assert "Rounds of questions left: 1." in ask("context", {"symbol": "shop/api.py:pay"}, 10)
    assert "Rounds of questions left: 1." in ask(gt.CHANGED, {"rows": [ROW]}, 0)
    assert "Rounds of questions left: 1." in ask("context", {"symbol": "shop/api.py:save"}, 0)
    assert "the last round" in ask("context", {"symbol": "shop/retry.py:wait"}, 10)
    assert ask("context", {"symbol": "shop/retry.py:wait"}, 10) == gt.NO_MORE


def test_the_model_is_shown_that_the_words_are_a_list(tmp_path):
    [changed] = [tool for tool in asyncio.run(gt.relay("no.sock", str(tmp_path / "log"), 1).list_tools()) if tool.name == gt.CHANGED]
    row = changed.inputSchema["properties"]["rows"]["items"]
    assert row["properties"]["words"] == {"type": "array", "items": {"type": "string"}} and row["required"] == ["now", "words"]


@pytest.mark.parametrize(
    "odd", [{"before": None}, {"at": 12}, {"words": None}, {"words": ["w", 8080]}, {"now": None}, {"more": "x"}], ids=str
)
def test_one_odd_row_does_not_have_the_others_refused(tmp_path, monkeypatch, odd):
    sent: list[dict] = []
    monkeypatch.setattr(gt, "_ask", lambda _sock, _draw, _tool, args: sent.append(args) or "")
    asyncio.run(gt.relay("no.sock", str(tmp_path / "log"), 1).call_tool(gt.CHANGED, {"rows": [ROW, ROW | odd]}))
    assert sent == [{"rows": [ROW, ROW | odd]}]


def test_words_that_come_as_one_text_are_looked_for_one_by_one(change):
    _, report = change
    said, [lead] = altered.take(report.context, [ROW | {"words": "/cart/pay, retry_after"}], 1)
    assert (
        "`/cart/pay`, `retry_after` and have no link" in said
        and ("config/shop.toml", 2) in lead.places
        and ("templates/cart.html", 2) in lead.places
    )


def test_all_that_is_handed_in_is_looked_for_however_much_it_is(change):
    _, report = change
    many = [ROW | {"now": f"it answers in way {n}", "words": [word]} for n in range(8) for word in ("/cart/pay", "retry_after")]
    said, leads = altered.take(report.context, many, 1)
    assert len(leads) == len(many) == said.count("LEAD ") and all(lead.places and not lead.more for lead in leads)


def test_what_the_reader_opened_itself_keeps_its_code_beside_many_places_without_an_answer(change):
    _, report = change
    many = Lead("it is other", [("shop/api.py", 1), ("shop/api.py", 6), ("templates/cart.html", 2), ("tests/test_pay.py", 2)], each=True)
    own = Lead("it was opened", [("shop/retry.py", 5)])
    ctx, line = report.context, "os.environ['RETRY_AFTER']"
    assert ctx is not None
    alone = [tokens for tokens in range(20, 800, 20) if line in once_more(ctx, [own], tokens).text]
    assert alone and alone == [tokens for tokens in range(20, 800, 20) if line in once_more(ctx, [many, own], tokens).text]
