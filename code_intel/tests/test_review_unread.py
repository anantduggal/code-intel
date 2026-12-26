"""That nothing breaks outside of a pull request is said only when every place that relies on it was looked at. Which were not is counted by the
program, from the text that the model had in front and the answers it got; the model is played here, the graph and its tools are real."""

from __future__ import annotations

import itertools
import json

import pytest

from code_intel.review import flows, unread
from code_intel.review import graph_tools as gt
from code_intel.review.code_of import callers, search
from code_intel.review.ways import Place

CART = "def total(items):\n    if not items:\n        return 0\n    return sum(items)\n"
USER = "from cart import total\n\n\ndef pay_{n}(items):\n    return total(items) + {n}\n"


@pytest.fixture
def left_open(git_repo, monkeypatch):
    """What is not looked at after a change of *files* and these questions of the model; *tokens*: the room in front of it."""

    number = itertools.count()

    def after(files, new, asked=(), *, tokens=None, seconds=60.0):
        repo = git_repo(f"shop{next(number)}")
        for path, text in files.items():
            repo.write(path, text)
        repo.commit("before")
        for path, text in new.items():
            repo.write(path, text)
        repo.commit("after")
        monkeypatch.setattr(
            flows,
            "start",
            lambda ctx, there, room, of, sure: START(ctx, there, room if tokens is None else tokens, of, sure),
        )

        def played(_question, _model, *, mcp, **_more):
            given = json.loads(next(value for value in mcp if ".args=" in value).partition("=")[2])
            for tool, args in asked:
                gt._ask(given[given.index("--socket") + 1], 1, tool, args)
            return '{"issues": []}'

        monkeypatch.setattr(flows, "_without_a_shell", played)
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
            question = flows.question(report, change)
            assert not question.first.failed, question.first.failed
            return [one for one in flows.look(report, repo.path, question, "m", seconds=seconds).open if NO_ROOM not in one]

    return after


NO_ROOM = (
    "had no room in the list that has to be answered"  # said of a lead where a test leaves next to no room, beside what this file is about
)
LONG = "".join(f"    items = [*items, {k}]\n" for k in range(15))  # more than there is room for, when there is next to none
START = flows.start
SHOP = {
    "cart.py": CART,
    **{f"pay_{n}.py": USER.format(n=n) for n in range(3)},
    "test_cart.py": "from cart import total\n\n\ndef test_it():\n    assert total([]) == 0\n",
}
WIDE = {path: text.replace("(items):\n", f"(items):\n{LONG}") if path != "cart.py" else text for path, text in SHOP.items()}
NONE = {"cart.py": CART.replace("return 0", "return None")}


def test_nothing_is_open_when_every_user_stood_in_front_with_its_code(left_open):
    assert left_open(SHOP, NONE) == []


def test_users_without_room_are_open_until_their_code_was_shown(left_open):
    three = "3 places relying on what is changed were not opened: pay_0.py:20, pay_1.py:20, pay_2.py:20"
    assert left_open(WIDE, NONE) == [] and left_open(WIDE, NONE, tokens=10) == [three]
    assert (
        left_open(WIDE, NONE, [("context", {"symbol": ["pay_0", "pay_1.py"]})], tokens=10)
        == [
            "2 places relying on what is changed were not opened: pay_1.py:20, pay_2.py:20"  # what is in a file is a list of names, not its code
        ]
    )
    assert left_open(WIDE, NONE, [("callers", {"symbol": "total"})], tokens=10) == []


@pytest.mark.parametrize(("letters", "is_open"), [(15, False), (1_150, True)])
def test_a_line_that_is_cut_before_what_decides_is_open(left_open, letters, is_open):
    user = f"from cart import total\n\n\ndef pay(items):\n    return '{'x' * letters}' + str(total(items))\n"
    said = left_open({"cart.py": CART, "pay.py": user}, NONE)
    assert said == (["1 place relying on what is changed was not opened: pay.py:5"] if is_open else [])


def test_an_answer_that_came_too_late_opens_nothing(left_open):
    said = left_open(WIDE, NONE, [("callers", {"symbol": "total"})], tokens=10, seconds=-1.0)
    assert said[0].startswith("its -1 seconds were used up, with 1 question still open") and said[1].startswith("3 places relying")


def test_a_user_in_a_changed_file_that_did_not_fit_is_open(left_open):
    files = {"cart.py": CART + "\n\ndef twice(items):\n    return 2 * total(items)\n"}
    new = {"cart.py": files["cart.py"].replace("return 0", "return None")}
    assert left_open(files, new) == []
    assert left_open(files, new, tokens=10) == ["1 place relying on what is changed was not opened: cart.py:8"]


BOX = "class Box:\n    def __init__(self):\n        self.full = False\n\n    def fill(self):\n        return 1\n"
READER = "from box import Box\n\n\ndef send_{n}(box: Box):\n    return box.full\n"


def test_who_reads_what_is_set_now_is_open_until_it_is_shown(left_open):
    files = {"box.py": BOX, **{f"send_{n}.py": READER.format(n=n) for n in range(6)}}
    new = {"box.py": BOX.replace("        return 1", "        self.full = True\n        return 1")}
    assert left_open(files, new) == []
    assert left_open(files, new, tokens=10) == [
        "6 places reading what the changed lines set were not opened, such as send_0.py:5, send_1.py:5, send_2.py:5"
    ]
    assert left_open(files, new, [("callers", {"symbol": "Box.full"})], tokens=10) == []


def test_what_is_called_in_another_way_is_open_and_what_is_called_for_the_first_time_is_not(left_open):
    long = "def rate(kind, day=0):\n" + "".join(f"    kind += {n}\n" for n in range(60)) + "    return kind\n"
    files = {
        "rate.py": long + "\n\ndef other(kind):\n" + long.partition("\n")[2],
        "job.py": "from rate import other, rate\n\n\ndef job():\n    return rate(1)\n",
    }
    new = {"job.py": files["job.py"].replace("rate(1)", "rate(1, 2) + other(3)")}
    assert left_open(files, new, tokens=10) == ["1 place called in another way now was not opened: rate.py:1"]
    assert left_open(files, new, [("context", {"symbol": "rate.py:1-62"})], tokens=10) == []


def test_a_name_that_is_gone_and_stands_elsewhere_is_open_where_it_was_not_shown(left_open):
    files = {"conf.py": "OLD_LIMIT = 3\nOTHER = 1\n", **{f"deploy_{n}.yaml": f"a: {n}\nlimit: OLD_LIMIT\n" for n in range(8)}}
    new = {"conf.py": "OTHER = 1\n"}
    said = "8 places saying a name or a text that the change takes away were not opened, such as deploy_0.yaml:2, deploy_1.yaml:2, deploy_2.yaml:2"
    assert left_open(files, new) == [] and left_open(files, new, tokens=10) == [said]
    assert left_open(files, new, [("search", {"pattern": "OLD_LIMIT"})], tokens=10) == []


def test_what_a_search_found_and_had_no_room_for_is_open(left_open):
    many = {f"data_{n:03}.py": "".join(f"wide_{k} = {n}\n" for k in range(3)) for n in range(30)}
    [said] = left_open(SHOP | many, NONE, [("search", {"pattern": "wide_"})])
    assert said == "30 places found by a search of the model were not opened, such as data_000.py:3, data_001.py:3, data_002.py:3"
    assert left_open(SHOP | many, NONE, [("search", {"pattern": "wide_"}), ("search", {"pattern": "wide_2"})]) == []


def test_a_file_that_is_no_source_and_what_the_graph_does_not_know_stay_open(left_open):
    assert left_open(SHOP | {"app.yaml": "port: 1\n", "notes.md": "a\n"}, {"app.yaml": "port: 2\n", "notes.md": "b\n"}) == [
        "who relies on app.yaml is not in the graph"
    ]
    broken = left_open(SHOP, {"cart.py": "def total(items:\n"})
    assert any(line.startswith("the graph lacks a part of the change: ") and "cart.py" in line for line in broken), broken
    files = {
        "src/limits.kt": "package shop\n\nconst val LIMIT = 3\n\nfun over(n: Int): Boolean {\n    return n > LIMIT\n}\n",
    }
    new = {"src/limits.kt": files["src/limits.kt"].replace("= 3", "= 4")}
    assert left_open(files, new) == ["who uses `LIMIT` is not in the graph"]
    assert left_open(files, new, [("search", {"pattern": r"\bLIMIT\b"})]) == []


def test_a_question_without_an_answer_is_said(left_open):
    assert left_open(SHOP, NONE, [("search", {"pattern": "("})]) == ["1 question of the model got no answer"]


def test_an_override_that_was_not_shown_is_open(left_open):
    files = {
        "job.py": "class Job:\n    def run(self, what):\n        return what\n",
        "night.py": "from job import Job\n\n\nclass Night(Job):\n    def run(self, what):\n        return 1\n",
    }
    new = {"job.py": files["job.py"].replace("return what", "return [what]")}
    assert left_open(files, new) == []
    assert left_open(files, new, tokens=10) == ["1 place overriding what is changed was not opened: night.py:5"]


FILES = {"shop/pay.py", "app/(shop)/page.tsx", "b.py"}


@pytest.mark.parametrize(
    ("text", "seen"),
    [
        ("  calls: pay (shop/pay.py:4)\n    4 | def pay():\n...\n    9 |     total()", {"shop/pay.py": {4, 9}}),
        ("  uses it (this one, or another of that name): pay (shop/pay.py:4)\n    4 | def pay():", {"shop/pay.py": {4}}),
        ("x  (b.py:1), the code at shop/pay.py:4-5\n    4 | a\n    5 | b", {"shop/pay.py": {4, 5}}),
        ("Page  (app/(shop)/page.tsx:3)\n    3 | a", {"app/(shop)/page.tsx": {3}}),
        ("### shop/pay.py\n    1 | a\n    2 | b", {"shop/pay.py": {1, 2}}),
        ("  (shop/pay.py:7)  total()  [in pay]", {"shop/pay.py": {7}}),
        ("    reads it: pay  (shop/pay.py:4)  9 |     cart.paid", {"shop/pay.py": {9}}),
        ("  pay (Function)  (shop/pay.py:4-9)\n1  shop/pay.py:pay:Function  (shop/pay.py:4)", {}),
        ("  used by shop/pay.py:pay:Function  (shop/pay.py:4): total()", {}),
        ("x  (b.py:1)\nsomething else\n    4 | a", {}),
        ("x  (gone.py:1)\n    4 | a", {}),
    ],
)
def test_opened_is_what_stands_there_with_its_code(text, seen):
    assert {path: lines for path, lines in unread.opened(text, FILES).items() if lines} == seen


def test_callers_and_search_say_which_places_had_no_room(git_repo):
    repo = git_repo("shop")
    repo.write("cart.py", CART)
    for n in range(100):
        repo.write(f"pay_{n:03}.py", USER.format(n=n))
    repo.commit("before")
    repo.write("cart.py", NONE["cart.py"])
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _change):
        assert report.context is not None
        ix, every = report.context.hix, {f"pay_{n:03}.py" for n in range(100)}
        for ask in (lambda left: callers(ix, "total", left=left), lambda left: search(ix, r"return total\(", left=left)):
            left: list[tuple[str, int]] = []
            shown = {path for path, lines in unread.opened(ask(left), set(ix.snap.files)).items() if 5 in lines}
            missing = {path for path, _ in left}
            assert missing and shown and missing | shown == every and not missing & shown


def test_an_address_and_a_text_that_too_many_say_do_not_go_unseen(left_open):
    """Nothing in the graph leads from a route to a page that asks for it by its address, nor from an event to who hears it."""
    api = "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get('/orders/{id}')\ndef orders(id):\n    return []\n"
    page = "export async function load(id: string) {\n  return fetch(`/api/orders/${id}`);\n}\n"
    files, new = {"api.py": api, "page.ts": page}, {"api.py": api.replace("/orders/", "/bills/")}
    assert left_open(files, new, tokens=10) == ["1 place saying a name or a text that the change takes away was not opened: page.ts:2"]
    assert left_open(files, new) == []
    bus = "def send(bus):\n    bus.emit('order paid')\n"
    files = {"bus.py": bus, **{f"hears_{n}.py": "def hear(bus):\n    bus.on('order paid', print)\n" for n in range(13)}}
    new = {"bus.py": bus.replace("order paid", "order_paid")}
    assert left_open(files, new) == ["`order paid`, gone from bus.py, still stands in 13 lines"]
    assert left_open(files, new, [("search", {"pattern": "order paid"})]) == []


def test_a_name_of_two_letters_that_is_gone_is_looked_for(left_open):
    files = {"ids.py": "if True:\n    ID = int\n", "use.py": "import ids\n\n\ndef use():\n    return ids.ID\n"}
    said = left_open(files, {"ids.py": "Idea = int\n"}, tokens=10)
    assert said[-1:] == ["1 place saying a name or a text that the change takes away was not opened: use.py:5"]


def test_what_another_changed_file_still_uses_is_open(left_open):
    """The change touches that file too, and not the line that still reads what is gone."""
    cart = "class Cart:\n    def __init__(self):\n        self.items = []\n        self.paid = False\n"
    show = "from cart import Cart\n\nNAME = 1\n" + "\n" * 12 + "\ndef show(cart: Cart):\n    return cart.paid\n"
    files = {"cart.py": cart, "show.py": show}
    new = {"cart.py": cart.replace("        self.paid = False\n", ""), "show.py": show.replace("NAME = 1", "NAME = 2")}
    said = left_open(files, new, tokens=10)
    assert any("saying a name or a text that the change takes away" in line and "show.py:18" in line for line in said), said


def test_a_flag_and_a_file_whose_name_only_looks_like_a_lock_file(left_open):
    files = {
        "tool.py": "def tool(option):\n    option('--fast')\n",
        "run.sh": "tool --fast\n",
        "clock.py": "def tick(tool):\n    tool('--fast')\n",
    }
    said = left_open(files, {"tool.py": files["tool.py"].replace("--fast", "--quick")}, tokens=10)
    assert said == ["2 places saying a name or a text that the change takes away were not opened: clock.py:2, run.sh:1"]


def test_a_file_that_no_parser_reads_says_so_and_only_its_names_are_looked_for(left_open):
    files = {
        "cart.rb": "def total(items)\n  items.sum\nend\n",
        "run.sh": "# asking for the total\nexport CART_LIMIT=3\n",
        "use.py": "asking = 'asking for the'\nLIMIT = 'CART_LIMIT'\n",
    }
    assert left_open(files, {"cart.rb": "def total(items)\n  nil\nend\n"}) == ["who relies on cart.rb is not in the graph"]
    said = left_open(files, {"run.sh": "export CART_MOST=3\n"}, tokens=10)
    assert said[:1] == ["1 place saying a name or a text that the change takes away was not opened: use.py:2"]


def test_a_class_that_loses_its_base_is_asked_about_at_its_subclass(left_open):
    files = {
        "base.py": "class Root:\n    def run(self):\n        return 1\n\n\nclass Base(Root):\n    pass\n\n\nclass Sub(Base):\n    pass\n"
    }
    assert left_open(files, {"base.py": files["base.py"].replace("class Base(Root)", "class Base")}, tokens=10) == [
        "1 place relying on what is changed was not opened: base.py:10"
    ]


def test_only_a_search_for_the_whole_name_settles_who_uses_it(left_open):
    files = {
        "src/limits.kt": "package shop\n\nconst val MAX = 3\n\nfun over(n: Int): Boolean {\n    return n > MAX\n}\n",
    }
    new = {"src/limits.kt": files["src/limits.kt"].replace("= 3", "= 4")}
    for asked in ({"pattern": "CLIMAX"}, {"pattern": "MAXIMUM"}, {"pattern": "MAX", "path": "src"}):
        assert left_open(files, new, [("search", asked)]) == ["who uses `MAX` is not in the graph"], asked
    assert left_open(files, new, [("search", {"pattern": r"\bMAX\b"})]) == []


def test_a_place_behind_a_path_that_git_quotes_is_not_taken_for_shown(left_open):
    long = CART + "\n" * 60 + "\ndef twice(items):\n    return 2 * total(items)\n"
    files = {"a.py": long.replace("def total", "def total"), "b/café.py": "\n" * 66 + "X = 1\n"}
    new = {"a.py": long.replace("return 0", "return None"), "b/café.py": "\n" * 66 + "X = 2\n"}
    assert left_open(files, new, tokens=10) == ["1 place relying on what is changed was not opened: a.py:67"]


def test_a_line_that_a_search_cut_is_not_opened():
    text = "  (b.py:7)  (90 more characters) … x = total(y) … (400 more characters)   [in pay]"
    assert not any(unread.opened(text, FILES).values())


def test_how_many_places_were_looked_at_is_counted(git_repo, monkeypatch):
    monkeypatch.setattr(flows, "_without_a_shell", lambda *a, **k: '{"issues": []}')
    repo = git_repo("shop")
    for path, text in SHOP.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("cart.py", NONE["cart.py"])
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        found = flows.look(report, repo.path, flows.question(report, change), "m").to_dict()
    assert (found["looked"], found["open"]) == (3, [])


def test_a_place_of_which_one_line_was_not_shown_is_not_looked_at():
    place = Place("pay.py", (3, 9), "", 1, relies=unread.RELIES)
    assert not unread.seen_in(place, {"pay.py": {3}}) and unread.seen_in(place, {"pay.py": {3, 9}})
    assert unread.not_opened([place], {"pay.py": {3}}) == ["1 place relying on what is changed was not opened: pay.py:3"]
