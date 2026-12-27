"""What stands below a pull request when a model reads it with the code graph: what is altered and new, and the code of the places that this touches,
each with the question that it raises. One test for each way that leads from a change to such a place."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

from code_intel.advanced.budget import estimate_tokens
from code_intel.pr import fields
from code_intel.review import code_of, flows, graph_tools, unread
from code_intel.review.code_view import View, in_the_change
from code_intel.review.start import altered, front, start
from code_intel.review.ways import relying


@pytest.fixture
def start_of(git_repo):
    """The text for a change of *old* to *new* (None: the file goes), with what stands in the change itself left out."""

    def of(old: dict[str, str], new: dict[str, str | None], tokens: int = 20_000, *, bare: bool = False, numbers: bool = False) -> str:
        repo = git_repo("shop")
        for path, text in old.items():
            repo.write(path, text)
        repo.commit("before")
        for path, text in new.items():
            repo.write(path, text) if text is not None else repo.remove(path)
        repo.commit("after")
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
            assert report.context is not None
            made = start(report.context, None if bare else in_the_change(change), tokens)
            text = made.text
            for n, lead in enumerate(
                made.leads if not numbers else (), 1
            ):  # its question stands in the list in front, and here only its number
                text = text.replace(f"    > lead {n}\n", f"    > {lead.asks}\n")
            return text

    return of


TOTAL = "def total(items):\n    if not items:\n        return None\n    return sum(items)\n"
RAISES = TOTAL.replace("return None", "raise ValueError('empty')")
PAY = "from cart import total\n\n\ndef pay(items):\n    due = total(items)\n    if due is None:\n        return 'nothing'\n    return due\n"
API = "from fastapi import FastAPI\n\nfrom pay import pay\n\napp = FastAPI()\n\n\n@app.get('/pay')\ndef pay_route():\n    return pay([])\n"
TEST = "from cart import total\n\n\ndef test_total():\n    assert total([1]) == 1\n"


def test_who_relies_on_it_stands_there_with_its_code_and_its_question(start_of):
    text = start_of({"cart.py": TOTAL, "pay.py": PAY, "api.py": API, "test_cart.py": TEST}, {"cart.py": RAISES})
    assert "- total (cart.py:1), lines 3\n" in text and "now raises ValueError" in text and "relied on at pay.py:5\n" in text, text
    assert "reached from  [GET /pay] pay_route (api.py:9) -> pay (pay.py:4) -> total (cart.py:1)" in text, text
    assert "### pay.py\n    4 | def pay(items):\n    > calls total (" in text and "does it still hold here" in text, text
    assert "    5 |     due = total(items)\n    6 |     if due is None:" in text and "test_cart.py" not in text


def test_what_stands_in_the_change_is_not_shown_again(start_of):
    text = start_of({"cart.py": TOTAL, "pay.py": PAY}, {"cart.py": RAISES})
    assert "### cart.py" not in text
    long = "def total(items):\n" + "".join(f"    items = [*items, {n}]\n" for n in range(20)) + "    return sum(items)\n"
    text = start_of({"cart.py": long, "pay.py": PAY}, {"cart.py": long.replace("return sum(items)", "return 2")})
    assert "### cart.py\n    1 | def total(items):" in text and "   18 |     items = [*items, 16]" in text and "   20 | " not in text, text


def test_what_has_no_room_is_named(start_of):
    users = {f"pay_{n}.py": PAY.replace("def pay", f"def pay_{n}") for n in range(12)}
    text = start_of({"cart.py": TOTAL} | users, {"cart.py": RAISES}, tokens=450)
    assert "relied on at pay_0.py:5, " in text and " and 4 more: callers(name)" in text, text
    assert "NO ROOM for the code at " in text and "pay_11.py:5" in text and "### pay_0.py" in text and len(text) < 4 * 700


def test_who_makes_a_class_relies_on_its_constructor(start_of):
    pattern = "class Pattern:\n    def __init__(self, text):\n        self.text = text\n"
    client = "from pattern import Pattern\n\n\ndef client(hosts):\n    return [Pattern(host) for host in hosts]\n"
    text = start_of({"pattern.py": pattern, "client.py": client}, {"pattern.py": pattern.replace("= text\n", "= text.split('://')[1]\n")})
    assert "    > makes one Pattern.__init__" in text and "relied on at client.py:5" in text, text
    assert "    5 |     return [Pattern(host) for host in hosts]" in text


BASE = "class Job:\n    def run(self, what):\n        return what\n"
SUB = "from job import Job\n\n\nclass Night(Job):\n    def run(self, what):\n        return 'night'\n"


def test_an_override_of_what_is_changed_is_asked_whether_it_still_fits(start_of):
    text = start_of({"job.py": BASE, "night.py": SUB}, {"job.py": BASE.replace("(self, what)", "(self, what, when)")})
    assert "relied on at night.py:5" in text and "    > runs in place of Job.run (" in text and "does it still fit?" in text, text
    assert "    5 |     def run(self, what):" in text


CART = "class Cart:\n    def __init__(self):\n        self.paid = False\n        self.items = []\n\n    def close(self):\n        self.paid = True\n"
MAIL = "from cart import Cart\n\n\ndef remind(cart: Cart):\n    cart.paid = cart.paid or False\n    if cart.paid:\n        return 'thanks'\n    return 'pay'\n"


def test_of_a_shared_field_the_line_that_does_the_other_end_is_shown(start_of):
    text = start_of(
        {"cart.py": CART, "mail.py": MAIL}, {"cart.py": CART.replace("        self.paid = True\n", "        self.items = []\n")}
    )
    asks = "    > reads Cart.paid, which Cart.close no longer sets now: is that still what this one means by it?"
    assert f"{asks}\n    6 |     if cart.paid:" in text, text


def test_who_carries_the_siblings_of_a_new_field_is_asked_whether_it_knows_that_one(start_of):
    """It copies them by hand, and nobody reads the new name there: that is the fault."""
    options = "class Options:\n    def __init__(self):\n        self.host = ''\n        self.port = 1\n        self.quiet = False\n"
    copy = "from options import Options\n\n\ndef copy(old: Options):\n    new = Options()\n    new.host = old.host\n    new.port = old.port\n    return new\n"
    one = "from options import Options\n\n\ndef quiet(options: Options):\n    return options.quiet\n"
    knows = copy.replace("copy(", "copy_all(").replace("    return new", "    new.notes = old.notes\n    return new")
    text = start_of(
        {"options.py": options, "copy.py": copy, "one.py": one, "knows.py": knows}, {"options.py": f"{options}        self.notes = ''\n"}
    )
    asks = "    > has to do with host, port of Options, and not with its new notes: does it have to know that?\n"
    assert text.count("not with its new notes") == 1 and f"{asks}    6 |     new.host = old.host" in text, text
    assert "    7 |     new.port = old.port" in text


def test_what_claims_nothing_is_no_lead_and_a_part_of_a_function_says_so(git_repo):
    """``pay`` calls ``total`` without what that asks for now: a lead. That it is called at all, has a sister, or raises where it gave ``None``, is none:
    that is asked beside the code. The place lies deep in a long function."""
    long = "from cart import total\n\n\ndef pay(items):\n" + "".join(f"    n{n} = {n}\n" for n in range(60)) + "    due = total(items)\n"
    long += "".join(f"    m{n} = {n}\n" for n in range(60)) + "    return due\n"
    for n, (new, leads) in enumerate(
        ((TOTAL.replace("(items)", "(items, day)", 1), 1), (RAISES, 0), (TOTAL.replace("sum(items)", "sum(items) + 0"), 0))
    ):
        repo = git_repo(f"shop{n}")
        repo.write("cart.py", TOTAL)
        repo.write("pay.py", long)
        repo.commit("before")
        repo.write("cart.py", new)
        repo.commit("after")
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
            assert report.context is not None
            made = start(report.context, in_the_change(change), 500)
        unfit = "does not fit `total` any more: missing required argument 'day'"
        assert [(lead.places, lead.what) for lead in made.leads] == [([("pay.py", 65)], unfit)] * leads
        assert ("    > lead 1\n   65 |     due = total(items)" in made.text) == bool(leads), made.text
        assert re.search(r"\n\.\.\. \[pay: lines 4, \d+-\d+ of 4-126\](\n|$)", made.text), made.text


def test_what_is_only_laid_out_anew_and_what_a_function_calls_its_own_is_no_lead(git_repo):
    repo = git_repo("shop")
    repo.write("cart.py", "LIMIT = 3\n\n\ndef total(items, day):\n    ids = list(items)\n    return sum(ids)\n")
    repo.write("pay.py", "from cart import LIMIT, total\n\n\ndef pay(items):\n    ids = [LIMIT]\n    return total(items, ids)\n")
    repo.commit("before")
    repo.write("cart.py", "def total(\n    items,\n    day,\n):\n    return sum(items)\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        assert report.context is not None
        made = start(report.context, in_the_change(change), sure=[])
    assert [lead.what.partition(",")[0] for lead in made.leads] == ["still says `LIMIT`"], made.leads


def test_only_a_definition_or_a_key_that_went_is_a_name_that_is_gone(git_repo):
    """A new file of settings with a licence in it had 32,426 lines "still say" the words of the licence."""
    text = "# THE SOFTWARE IS PROVIDED AS_IS, see due_date and paidAt\nTHE SOFTWARE COMES WITHOUT ANY WARRANTY OF THE AUTHOR OR due_date\nretries: 3  # due_date\n"
    repo = git_repo("shop")
    repo.write("app.py", "THE = SOFTWARE = due_date = paidAt = 1\nWAIT = {'wait_days': 1, 'retries': 2}\n")
    repo.write("conf.yml", "wait_days: 3  # due_date\nname: x\n")
    repo.commit("before")
    repo.write("conf.yml", "name: x\n")
    repo.write("new.yml", text)
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        assert report.context is not None
        made = start(report.context, in_the_change(change))
    assert [lead.what for lead in made.leads] == ["still says `wait_days`, gone from conf.yml: it may find nothing now, or something else"]
    assert not any(word in place.question for place in made.places for word in ("SOFTWARE", "due_date", "paidAt")), made.places


def test_a_question_that_stands_for_many_places_stands_once(start_of):
    users = {f"pay_{n}.py": PAY.replace("def pay", f"def pay_{n}") for n in range(4)}
    text = start_of({"cart.py": TOTAL} | users, {"cart.py": TOTAL.replace("sum(items)", "sum(items) + 1")})
    assert text.count("does it still hold here") == 1 and "by their number there:\nQ1. calls total, which is changed" in text, text
    assert text.count("    > Q1\n    5 |     due = total(items)") == 4


def test_a_sister_is_who_reads_the_same_field_or_calls_the_same_function(start_of):
    http = "class Transport:\n    def __init__(self):\n        self.tls = False\n        self.plain = []\n\n    def scheme(self, port):\n        return 'https' if self.tls else 'http'\n"
    health = "from transport import Transport\n\n\ndef check(transport: Transport):\n    return 'https' if transport.tls else 'http'\n"
    new = http.replace("if self.tls else", "if self.tls and port not in self.plain else")
    text = start_of({"transport.py": http, "health.py": health}, {"transport.py": new})
    assert "    > a sister of Transport.scheme, not changed (reads Transport.tls, too): does it have to follow?" in text
    tool = "def browser(name):\n    return name\n"
    flow = "from tool import browser\n\n\ndef login():\n    return browser('a')\n"
    main = "from tool import browser\n\n\ndef main(chosen):\n    return browser('a')\n"
    text = start_of(
        {"tool.py": tool, "flow.py": flow, "main.py": main}, {"main.py": main.replace("browser('a')", "browser(chosen or 'a')")}
    )
    assert (
        "a sister of main, not changed (calls browser, too): does it have to follow?" in text and "    5 |     return browser('a')" in text
    ), text


@pytest.mark.parametrize(
    ("ending", "steps", "app", "at"),
    [
        (
            "py",
            "def first(world):\n    return world.a\n\n\ndef second(world):\n    return world.b\n",
            "from steps import first, second\n\n\ndef build(app):\n    app.add((first, second))\n",
            5,
        ),
        (
            "ts",
            "export function first(world: any) {\n  return world.a;\n}\n\nexport function second(world: any) {\n  return world.b;\n}\n",
            'import { first, second } from "./steps";\n\nexport function build(app: any) {\n  app.add([first, second]);\n}\n',
            4,
        ),
    ],
    ids=["python", "typescript"],
)
def test_who_hands_a_function_over_and_what_stands_beside_it_in_the_list(start_of, ending, steps, app, at):
    text = start_of(
        {f"steps.{ending}": steps, f"app.{ending}": app}, {f"steps.{ending}": steps.replace("return world.b", "return world.c")}, bare=True
    )
    assert f"relied on at app.{ending}:{at}" in text and f"\n{at:>5} | {app.splitlines()[at - 1]}" in text, text
    asks = f"    > a sister of second, not changed (handed over beside it at app.{ending}:{at}): does it have to follow?"
    assert f"{asks}\n    1 | " in text, text


def test_a_name_that_is_gone_and_still_imported_is_told(start_of):
    """Who imports a name that nobody defines has a node of that name in the graph: it is no definition."""
    kinds = "Money = int\n\n\ndef one():\n    return 1\n"
    use = "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from kinds import Money\n\n\ndef pay(due: 'Money'):\n    return due\n"
    text = start_of({"kinds.py": kinds, "pay.py": use}, {"kinds.py": kinds.partition("\n\n\n")[2]})
    assert "    > still says `Money`, gone from kinds.py:1: what does it find now?\n    4 |     from kinds import Money" in text, text


def test_a_function_that_is_only_named_in_a_list_is_shown_with_what_stands_beside_it(start_of):
    """The graph has no caller of it: another language than its own registers it, or the graph does not follow a function that is handed over."""
    passes = "pub fn draw(on: bool) -> bool {\n    on\n}\n"
    files = {
        "src/late.rs": passes.replace("draw", "late_pass"),
        "src/early.rs": passes.replace("draw", "early_pass"),
        "src/lib.rs": "mod early;\nmod late;\nuse early::early_pass;\n\npub fn build(app: &mut App) {\n    app.add((early_pass, late_pass).chain());\n}\n",
    }
    text = start_of(
        files, {"src/late.rs": files["src/late.rs"].replace("    on\n", "    if !on {\n        return false;\n    }\n    on\n")}
    )
    assert "names late_pass, and the graph knows no caller of it" in text and "app.add((early_pass, late_pass).chain());" in text, text
    assert "stands beside late_pass at src/lib.rs:6" in text and "pub fn early_pass(on: bool)" in text, text


def test_a_text_that_the_change_brings_and_somebody_says_already(start_of):
    main = "import os\n\n\ndef main():\n    return os.environ.get('HOST')\n"
    flow = "import os\n\n\ndef login():\n    return os.environ.get('BROWSER', os.environ.get('HOST'))\n"
    text = start_of({"main.py": main, "flow.py": flow}, {"main.py": main.replace("'HOST'", "'BROWSER'")})
    assert "    > says `BROWSER`, which main.py says now, too: do both mean the same by it?\n" in text, text
    assert "`HOST`, gone from main.py: what does it find now?" in text


def test_what_the_changed_lines_call_and_what_the_function_calls_elsewhere(start_of):
    rate = "def rate(kind):\n    if kind == 'gold':\n        return None\n    return 3\n\n\ndef publish(kind):\n    return {'kind': kind}\n"
    pay = "from rate import publish, rate\n\n\ndef pay(kind):\n    due = 1\n    a = 1\n    b = 2\n    c = 3\n    d = 4\n    return publish(kind)\n"
    text = start_of({"rate.py": rate, "pay.py": pay}, {"pay.py": pay.replace("due = 1", "due = 2 * rate(kind)")})
    assert "it calls: rate can give None" in text and "    3 |         return None" in text, text
    assert "    > called by pay, on a line that is not changed: does it get what is new?\n    7 | def publish(kind):" in text, text


@pytest.mark.parametrize(
    ("more", "said"),
    [
        ("LIMIT = 3\n", "- LIMIT (cart.py:6), lines 6: NEW, and no reader of it in the graph"),
        ("def half(items):\n    return total(items) / 2\n", "- half (cart.py:6), lines 6-7: NEW, and no caller of it in the graph"),
        ("def half(items):\n    return total(items) / 2\n\n\nprint(half([1]))\n", "- half (cart.py:6), lines 6-7: NEW\n"),
    ],
    ids=["a constant", "a function", "a function that is called"],
)
def test_of_what_is_new_the_end_that_is_missing_is_said(start_of, more, said):
    assert said in (text := start_of({"cart.py": TOTAL, "pay.py": PAY}, {"cart.py": f"{TOTAL}\n{more}"}, bare=True)), text


def test_a_class_of_the_same_shape_that_lacks_the_new_member_is_named(start_of):
    def request(name: str, more: str = "") -> str:
        fields = "".join(f"        self.{f} = None\n" for f in ("method", "path", "headers", "body", "version"))
        return f"class {name}:\n    def __init__(self):\n{fields}{more}"

    cart = "class Cart:\n    def __init__(self):\n        self.path = 1\n"
    files = {"http.py": request("Request"), "uwsgi.py": request("OtherRequest"), "cart.py": cart}
    text = start_of(files, {"http.py": request("Request", "        self.expects = False\n")})
    lacks = "uwsgi.py:OtherRequest:Class (uwsgi.py:1) has 5 members of http.py:Request:Class (http.py:1) and lacks its new expects"
    assert f"### uwsgi.py\n    > {lacks}: is it met where that one is?\n    1 | class OtherRequest:" in text, text
    assert "Cart:Class" not in text


APP = """import yaml
from kinds import Money

def ttl(text):
    return yaml.safe_load(text)['ttl_seconds']


def total(db):
    return db.execute('SELECT sum(amount) FROM orders')


def cents(x):
    return Money(x)


def listen(bus):
    bus.on('order.paid', print)
"""


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ({"config.yaml": "ttl_seconds: 60\n"}, {"config.yaml": "ttl_ms: 60000\n"}, ("`ttl_seconds`, gone from config.yaml", 5)),
        ({}, {"migrations/2.sql": "ALTER TABLE orders RENAME COLUMN amount TO cents;\n"}, ("`amount`, named by migrations/2.sql", 9)),
        ({"kinds.py": "if True:\n    Money = int\n"}, {"kinds.py": None}, ("`Money`, gone from kinds.py:2", 13)),
        (
            {"bus.py": "def send(bus):\n    bus.emit('order.paid')\n"},
            {"bus.py": "def send(bus):\n    bus.emit('order_paid')\n"},
            ("`order.paid`, gone from bus.py", 17),
        ),
    ],
    ids=["a setting", "a column", "a file and its names", "an event"],
)
def test_what_goes_and_somebody_still_says_is_found_by_the_word(start_of, old, new, said):
    text, (word, line) = start_of({"app.py": APP} | old, new), said
    assert f"    > still says {word}: what does it find now?\n" in text and f"\n{line:>5} | {APP.splitlines()[line - 1]}" in text, text


def test_changed_lines_outside_of_any_function_are_a_place_too(start_of):
    rate = "def rate(kind):\n    if kind == 'gold':\n        return None\n    return 3\n"
    job = "from rate import rate\n\nprint(1)\n"
    text = start_of({"rate.py": rate, "job.py": job}, {"job.py": job.replace("print(1)", "print(2 * rate('gold'))")})
    assert "- the top of the file (job.py:1), lines 3\n  it calls: rate can give None" in text and "    3 |         return None" in text, (
        text
    )


def test_the_view_takes_the_first_rank_first_and_goes_on_with_what_fits(git_repo):
    repo = git_repo("shop")
    repo.write("a.py", "".join(f"a_{n} = {n}\n" for n in range(1, 41)))
    repo.write("b.py", "b_1 = 1\nb_2 = 2\n")
    repo.commit("before")
    repo.write("b.py", "b_1 = 1\nb_2 = 3\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _change):
        assert report.context is not None
        view = View(report.context.hix, {"b.py": {2}})
        view.want((2,), "a.py", range(1, 41))
        view.want((1,), "a.py", (7, 8, 11, 99))
        view.want((3,), "b.py", (1, 2))
        view.note("a.py", 8, "why")
        view.fill(100)
        assert view.text() == "### a.py\n    7 | a_7 = 7\n    > why\n    8 | a_8 = 8\n...\n   11 | a_11 = 11\n\n### b.py\n    1 | b_1 = 1"


def test_the_lines_that_stand_in_a_change():
    change = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -3,3 +3,4 @@ def f():\n x\n-old\n+new\n+more\n y\n@@ -9 +10 @@\n-a\n+b\n"
    assert dict(in_the_change(change + "diff --git a/n.py b/n.py\n--- /dev/null\n+++ b/n.py\n@@ -0,0 +1,2 @@\n+a\n+b\n")) == {
        "a.py": {3, 4, 5, 6, 10},
        "n.py": {1, 2},
    }


def test_who_makes_an_object_without_what_is_read_of_it_now(start_of):
    """Of three that make one, the one that sets the field is not asked; nor is anybody when the field was read before."""
    options = "class Options:\n    def __init__(self):\n        self.host = 'a'\n        self.timeout: int\n"
    send = "from options import Options\n\n\ndef send(options: Options):\n    return options.host\n"
    plain = "from options import Options\nfrom send import send\n\n\ndef plain():\n    options = Options()\n    return send(options)\n"
    sets = plain.replace("plain", "sets").replace("    return", "    options.timeout = 3\n    return")
    files = {"options.py": options, "send.py": send, "plain.py": plain, "sets.py": sets}
    text = start_of(files, {"send.py": send.replace("return options.host", "return options.host, options.timeout")})
    asks = "    > makes a Options and does not set its timeout, which send reads now: what does that find?"
    assert text.count(asks) == 1 and "    6 |     options = Options()" in text[text.index(asks) :].partition("###")[0], text
    reads = {**files, "send.py": send.replace("return options.host", "return options.host, options.timeout")}
    assert "does not set its timeout" not in start_of(reads, {"send.py": reads["send.py"].replace("options.host, ", "")})


def test_the_declaration_of_what_a_changed_line_uses_stands_there(start_of):
    kinds = "from dataclasses import dataclass, field\n\nLIMIT = 30  # seconds\n\n\n@dataclass\nclass Order:\n    notes: list = field(default_factory=list)\n    paid: bool = False\n"
    use = "from kinds import LIMIT, Order\n\n\ndef send(order: Order):\n    return 1\n"
    text = start_of({"kinds.py": kinds, "use.py": use}, {"use.py": use.replace("return 1", "return LIMIT if order.paid else 0")})
    asks = "on a changed line of send: what is it when it is empty or not set, and how is it written out?"
    assert (
        f"    > LIMIT, {asks}\n    3 | LIMIT = 30  # seconds" in text and f"    > paid, {asks}\n    9 |     paid: bool = False" in text
    ), text


def test_who_works_with_the_interface_that_the_changed_class_is_one_of(start_of):
    ways = "from abc import ABC, abstractmethod\n\n\nclass Transport(ABC):\n    @abstractmethod\n    def scheme(self):\n        ...\n"
    http = "from ways import Transport\n\n\nclass Http(Transport):\n    def scheme(self):\n        return 'http'\n"
    check = "from ways import Transport\n\n\ndef check(transport: Transport):\n    return transport.scheme() == 'http'\n"
    text = start_of({"ways.py": ways, "http.py": http, "check.py": check}, {"http.py": http.replace("'http'", "'https'")})
    assert (
        "### check.py\n" in text
        and "works with any Transport, and Http.scheme, which is changed, is of one: does it still hold for that?" in text
    ), text


@pytest.mark.parametrize(
    ("path", "old", "new", "asked"),
    [
        ("cart.py", "return None", "return None  # nothing to pay", False),
        ("cart.py", "def total(items):\n", 'def total(items: list[int]) -> int | None:\n    """What is due."""\n', False),
        ("cart.py", "return None", "return 0", True),
        ("cart.ts", "  return 1;", "  // what is due\n  return 1;", False),
        ("cart.ts", "  return 1;", "  return 2;", True),
    ],
    ids=["a comment", "a docstring and hints", "a value", "typescript: a comment", "typescript: a value"],
)
def test_who_uses_what_runs_as_before_is_not_asked(start_of, path, old, new, asked):
    files = {
        "cart.py": TOTAL,
        "pay.py": PAY,
        "cart.ts": "export function total() {\n  return 1;\n}\n",
        "pay.ts": 'import { total } from "./cart";\n\nexport function pay() {\n  return total();\n}\n',
    }
    text = start_of(files, {path: files[path].replace(old, new)})
    assert ("does it still hold here" in text) is asked, text


def test_the_same_change_has_the_same_question_each_time(git_repo):
    """Python gives a set another order in each process; what comes first and what still fits must not hang on that."""
    repo = git_repo("shop")
    names = [f"name_{n}" for n in range(12)]
    repo.write("a.py", "".join(f"{name} = '{name}.key'\n" for name in names) + "\n\ndef use():\n    return 1\n")
    for n in range(6):
        repo.write(f"b_{n}.py", "import a\n\n\ndef b():\n" + "".join(f"    print(a.{name}, '{name}.key')\n" for name in names))
    repo.commit("before")
    repo.write("a.py", "".join(f"new_{name} = '{name}.other'\n" for name in names) + "\n\ndef use():\n    return new_name_1, new_name_2\n")
    repo.commit("after")
    ask = [
        sys.executable,
        "-P",
        "-m",
        "code_intel.review.flows",
        "--repo",
        str(repo.path),
        "--base",
        "HEAD~1",
        "--head",
        "HEAD",
        "--model",
        "m",
    ]
    here = str(Path(__file__).resolve().parents[2])
    said = {
        subprocess.run(
            [*ask, "--question-only", "--stays"],
            capture_output=True,
            env=os.environ | {"PYTHONHASHSEED": seed, "PYTHONPATH": here},
            check=True,
        ).stdout
        for seed in ("1", "2", "3")
    }
    assert len(said) == 1 and b"still says `name_3`" in said.pop()


def test_every_place_has_its_line_before_any_has_more(start_of):
    """Three users of a hundred lines each in little room: each is there with the line that decides, and none at length."""
    filler = "".join(f"    x_{n} = {n}\n" for n in range(100))
    users = {f"pay_{n}.py": f"from cart import total\n\n\ndef pay_{n}(items):\n{filler}    return total(items)\n" for n in range(3)}
    text = start_of({"cart.py": TOTAL} | users, {"cart.py": RAISES}, tokens=700)
    assert text.count("  105 |     return total(items)") == 3 and "NO ROOM" not in text and len(text) < 4 * 700, text
    assert "   40 |" not in text
    text = start_of({"cart.py": TOTAL} | users, {"cart.py": RAISES}, tokens=6_000)
    assert text.count("   40 |     x_35 = 35") == 3, text  # and where there is room, the whole of it


def test_the_ninth_place_with_the_same_question_is_named_and_not_shown(start_of):
    users = {f"pay_{n}.py": PAY.replace("def pay", f"def pay_{n}") for n in range(10)}
    text = start_of({"cart.py": TOTAL} | users, {"cart.py": RAISES})
    assert (
        text.count("### pay_") == 8 and " and 2 more: callers(name)" in text and "NO ROOM for the code at pay_8.py:5, pay_9.py:5" in text
    ), text


def _listed(repo) -> list[str]:
    """The rows of LEADS in the text that the model reads: each with its number, what may be wrong, and the places."""
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        assert report.context is not None
        text = flows.question(report, change, sure=flows.certain(report.context)).text
    return text.partition("## LEADS\n")[2].partition("\n\n## ")[0].split("\n")


def test_an_interface_of_go_that_asks_for_more_is_told_at_the_values_without_it(git_repo) -> None:
    """One function hands over three: the line of the one that has the new method fits, and each of the others names its own type."""
    pytest.importorskip("tree_sitter_go")
    asks = "type Totaler interface{ Total() int }"
    has = "func ({0}) Total() int {{ return 1 }}\n"
    shop = f"package shop\n\n{asks}\n\ntype Order struct{{}}\ntype Cart struct{{}}\ntype Gift struct{{}}\n\n{''.join(map(has.format, ('Order', 'Cart', 'Gift')))}"
    use = 'package use\n\nimport "tiny/shop"\n\nfunc All() []shop.Totaler {\n\treturn []shop.Totaler{\n\t\tshop.Order{},\n\t\tshop.Cart{},\n\t\tshop.Gift{},\n\t}\n}\n'
    repo = git_repo("tiny")
    for path, text in {"go.mod": "module tiny\n\ngo 1.24\n", "shop/shop.go": shop, "use/use.go": use}.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("shop/shop.go", shop.replace(asks, asks.replace(" }", "; Shut() error }")) + "func (Cart) Shut() error { return nil }\n")
    repo.commit("after")
    told = [re.search(r"no such method: (.*) At (.*?)(?: in \w+)?$", row) for row in _listed(repo)]
    assert [found.groups() for found in told if found] == [("`Order`", "use/use.go:7"), ("`Gift`", "use/use.go:9")]


def test_every_line_that_does_not_fit_any_more_is_told_with_what_is_wrong(git_repo):
    """More than eight with one reason, more than four of one certain finding, more than one in a function, and one that the change itself shows, for it stands right
    below an edit: none is left out, for there is room."""
    calls = {
        f"shop/pay_{n:02}.py": f"from shop.core import price\n\n\ndef pay_{n}(x):\n    y = x + {n}\n    return price(y)\n"
        for n in range(15)
    }
    takes = {f"shop/tax_{n}.py": f"from shop.core import rate\n\n\ndef tax_{n}(x):\n    return rate(x)\n" for n in range(7)}
    often = (
        "from shop import core\n\n\ndef often(x):\n    a = core.fee(x)\n"
        + "    x += 1\n" * 5
        + "    b = core.fee(x)\n"
        + "    x += 1\n" * 5
        + "    return a + b + core.fee(x)\n"
    )
    core = "def price(a):\n    return a * 2\n\n\ndef rate(a):\n    return a + 1\n\n\ndef fee(a):\n    return a - 1\n"
    repo = git_repo("shop")
    cart, near = (
        "class Cart:\n    def __init__(self):\n        self.size = 2\n",
        "from shop.cart import Cart\n\nLIMIT = {}\n\n\ndef near(c: Cart):\n    return c.weight\n",
    )
    lost = cart + "        self.weight = 1\n"
    old = {
        "shop/__init__.py": "",
        "shop/core.py": core,
        "shop/often.py": often,
        "shop/cart.py": lost,
        "shop/near.py": near.format(1),
        **calls,
        **takes,
    }
    for path, text in old.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("shop/core.py", "def price(a, b):\n    return a * b\n")
    repo.write("shop/cart.py", cart)
    repo.write("shop/near.py", near.format(2))
    repo.commit("after")
    rows = _listed(repo)
    for word, at in {
        "price": [f"{path}:6" for path in calls],
        "rate": [f"{path}:5" for path in takes],
        "fee": [f"shop/often.py:{n}" for n in (5, 11, 17)],
        "weight": ["shop/near.py:7"],
    }.items():
        said = re.findall(r"([\w/]+\.py):(\d+(?:, \d+)*)", " ".join(row for row in rows if f"`{word}`" in row))
        assert set(at) <= {f"{path}:{line}" for path, lines in said for line in lines.split(", ")}, (word, rows)


def test_a_line_that_a_check_is_sure_of_stands_in_no_other_lead(git_repo):
    """A constant of Go that goes: its check is certain, and the search for the word finds the same lines, in a test, too. The model gets each of
    them, more than a finding shows without it."""
    repo = git_repo("shop")
    core = "package shop\n\nconst Limit = 5\n\nvar other = 6\n"
    for path, text in {
        "go.mod": "module example.com/shop\n\ngo 1.24\n",
        "core.go": core,
        "pay.go": "package shop\n\nfunc pay() (sum int) {\n" + "\tsum += Limit\n" * 25 + "\treturn\n}\n",
        "pay_test.go": 'package shop\n\nimport "testing"\n\nfunc TestPay(t *testing.T) {\n\tif pay() != Limit+1 {\n\t\tt.Fail()\n\t}\n}\n',
    }.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("core.go", core.replace("const Limit = 5\n\n", ""))
    repo.commit("after")
    rows = _listed(repo)
    said = Counter(
        f"{path}:{line}" for path, lines in re.findall(r"(\w+\.go):(\d+(?:, \d+)*)", "\n".join(rows)) for line in lines.split(", ")
    )
    assert said == Counter([*(f"pay.go:{n}" for n in range(4, 29)), "pay_test.go:6"]) and "does not give `Limit`" in rows[0], rows


def test_a_name_that_all_the_project_uses_is_told_in_part_and_counted(git_repo):
    """The code before the tests, and the text stays within its room."""
    calls = "from shop.core import price\n\n\ndef pay(x):\n" + "    price(x)\n" * 20
    repo = git_repo("shop")
    files = {"shop/__init__.py": "", "shop/core.py": "def price(a):\n    return a\n", "a/test_pay.py": calls} | {
        f"shop/pay_{n}.py": calls for n in range(9)
    }
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("shop/core.py", "def price(a, b):\n    return a * b\n")
    repo.commit("after")
    rows = _listed(repo)
    [row] = [row for row in rows if "`price`" in row and "pay_0.py" in row]
    assert re.search(r"and 50 more in \d files: callers\(name\) has them", row) and "test_pay" not in row and row.count(".py:") < 12, row


CORE, COST = "def price(a):\n    return a\n\n\n", "def cost(b):\n    return -b\n"


@pytest.mark.parametrize(
    ("given_by", "beside", "after"),
    [
        ("shop.core", [], {"shop/core.py": COST}),
        ("shop.core", ["other/tax.py"], {"shop/core.py": CORE.replace("price", "amount") + COST}),
        ("shop.core", ["other/tax.py", "other/vat.py"], {"shop/core.py": COST}),
        ("shop", [], {"shop/__init__.py": ""}),
    ],
    ids=["gone", "renamed, and another of that name", "gone, and two more of that name", "handed on no more"],
)
def test_who_asks_for_the_rest_of_a_long_lead_gets_each_place_of_a_name_that_is_gone(git_repo, given_by, beside, after):
    """No graph has a link to it any more, and a search for the word stops long before. What the lead only speaks of is not gone."""
    repo = git_repo("shop")
    users = {f"shop/pay_{n}.py": f"from {given_by} import price\n\n\ndef pay(x):\n" + "    price(x)\n" * 20 for n in range(9)}
    for path, text in {
        "shop/__init__.py": "from shop.core import price\n" if given_by == "shop" else "",
        "shop/core.py": CORE + COST,
        "notes.txt": "The price is net.\n",
        **users,
        **dict.fromkeys(beside, "def price():\n    return 1\n"),
    }.items():
        repo.write(path, text)
    repo.commit("before")
    for path, text in after.items():
        repo.write(path, text)
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        assert "callers(name) has them" in flows.question(report, change, sure=flows.certain(report.context)).text
        for asked in ("price", "shop.core.price", "shop/core.py:price:Function"):
            said = graph_tools.answer(report, repo.path, "callers", {"symbol": asked})
            seen = unread.opened(said, users)
            assert all(set(range(5, 25)) <= seen[path] for path in users), said
            # of a bare name that two others have it asks which is meant, as it does without the places
            rest = "ask again with one id" if beside[1:] and asked == "price" else "The price is net."
            assert rest in said and all(path in said for path in beside), said
        assert "gone from" not in graph_tools.answer(report, repo.path, "callers", {"symbol": "amount"})


def test_no_place_of_what_is_gone_lies_where_no_line_is_any_more(git_repo):
    """One file that used it goes, another keeps two of its forty lines, and a third gets another path: the places are those of the code as it is now."""
    repo = git_repo("shop")
    use = "from shop.core import price\n\n\ndef pay(x):\n" + "    price(x)\n" * 36
    for path, text in {
        "shop/__init__.py": "",
        "shop/core.py": CORE + COST,
        "shop/gone.py": use,
        "shop/short.py": use,
        "shop/was.py": use + "    x()\n",
    }.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("shop/core.py", COST)
    repo.write("shop/short.py", "from shop.core import price\nk = price(1)\n")
    repo.remove("shop/gone.py")
    repo.remove("shop/was.py")
    repo.write("shop/now.py", use + "    x()\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        flows.question(report, change, sure=flows.certain(report.context))
        said = graph_tools.answer(report, repo.path, "callers", {"symbol": "price"})
        lines = {"shop/short.py": {1, 2}, "shop/now.py": {1, *range(5, 41)}}
        seen = unread.opened(said, [*lines, "shop/gone.py", "shop/was.py"])
        assert {path: at for path, at in seen.items() if at} == lines, said


def test_who_asks_for_the_rest_of_a_lead_on_a_constant_gets_it_too(git_repo):
    """In TypeScript and Rust a constant is no symbol of the graph, and what uses it is found by the word."""
    repo = git_repo("shop")
    repo.write("core.ts", "export const LIMIT = 5;\nexport const OTHER = 6;\n")
    for n in range(9):
        repo.write(
            f"pay_{n}.ts",
            'import { LIMIT } from "./core";\n\nexport function pay(x: number) {\n' + "  x += LIMIT;\n" * 20 + "  return x;\n}\n",
        )
    repo.commit("before")
    repo.write("core.ts", "export const OTHER = 6;\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        assert "callers(name) has them" in flows.question(report, change, sure=flows.certain(report.context)).text
        assert graph_tools.answer(report, repo.path, "callers", {"symbol": "LIMIT"}).count("x += LIMIT;") == 180


def test_a_name_with_a_dollar_that_is_gone_has_its_own_places(git_repo):
    """``users$`` is a name of JavaScript (ECMAScript, "Names and Keywords"), and another one than ``users``."""
    repo = git_repo("shop")
    repo.write("core.ts", "export const LIMIT = 5;\nexport const LIMIT$ = 6;\nexport const OTHER = 7;\n")
    for n in range(9):
        lines = "  x += LIMIT;\n" * 20 + "  x -= LIMIT$;\n" * 20
        repo.write(
            f"pay_{n}.ts", f'import {{ LIMIT, LIMIT$ }} from "./core";\n\nexport function pay(x: number) {{\n{lines}  return x;\n}}\n'
        )
    repo.commit("before")
    repo.write("core.ts", "export const OTHER = 7;\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        flows.question(report, change, sure=flows.certain(report.context))
        for asked, use in {
            "LIMIT": "x += LIMIT;",
            "LIMIT$": "x -= LIMIT$;",
            "core.ts:LIMIT$": "x -= LIMIT$;",
            "core.ts:LIMIT$:Constant": "x -= LIMIT$;",
        }.items():
            assert graph_tools.answer(report, repo.path, "callers", {"symbol": asked}).count(use) == 180, asked


def test_each_file_that_uses_what_is_gone_is_named(git_repo):
    """Nobody can ask for the lines of a file that is not named. Where there are too many, for a folder of them."""
    repo = git_repo("shop")
    repo.write("core.py", CORE + COST)
    users = [f"{'part_a' if n % 2 else 'part_b'}/pay_{n:03}.py" for n in range(240)]
    for path in users:
        repo.write(path, "from core import price\n\n\ndef pay(x):\n    return price(x)\n")
    repo.commit("before")
    repo.write("core.py", COST)
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        flows.question(report, change, sure=flows.certain(report.context))
        said = graph_tools.answer(report, repo.path, "callers", {"symbol": "price"})
        assert all(path.rpartition("/")[2] in said for path in users) and len(said) < 30_000, said[:9_000]
    many = code_of._by_folder({f"{top}/{n}/a_file_with_a_long_name_{n}.py": [0] for top in ("lib", "app") for n in range(400)})
    assert len(many) < 9_000 and re.search(r"\d+ more files in lib/; 400 more files in app/$", many), many[-200:]


def test_what_callers_says_beside_the_places_of_what_is_gone(git_repo):
    """All that it says without them stays: what the owner is, that the name is a file's. And several names asked at once have room for theirs."""
    repo = git_repo("shop")
    names = ("price", "json", "tax", "fee")
    methods = "".join(f"    def {name}(self):\n        return 1\n\n" for name in names)
    uses = "".join(f"    cart.{name}()\n" * 45 for name in names)
    repo.write("shop/__init__.py", "")
    repo.write("shop/core.py", f"class Order:\n    pass\n\n\nclass Cart:\n{methods}    def cost(self):\n        return 2\n")
    repo.write("shop/pay.py", f"from shop.core import Cart\n\n\ndef pay(cart: Cart):\n{uses}")
    repo.write("package.json", "{}\n")
    repo.commit("before")
    repo.write("shop/core.py", "class Order:\n    pass\n\n\nclass Cart:\n    def cost(self):\n        return 2\n")
    repo.commit("after")
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
        flows.question(report, change, sure=flows.certain(report.context))

        def said(symbol):
            return graph_tools.answer(report, repo.path, "callers", {"symbol": symbol})

        assert said("package.json") == code_of.callers(report.context.hix, "package.json")
        assert "it defines no symbol named `price`" in said("Order.price") and "`Cart.price`, gone from shop/core.py" in said("Order.price")
        assert set(range(5, 185)) <= unread.opened(said(list(names)), ["shop/pay.py"])["shop/pay.py"], said(list(names))


def test_a_name_that_the_language_reads_is_not_said_to_have_no_reader(start_of):
    text = start_of({"cart.py": TOTAL, "pay.py": PAY}, {"cart.py": f"__all__ = ['total']\n__version__ = '1'\n{TOTAL}"}, bare=True)
    assert "no reader of it" not in text, text


def test_what_others_rely_on_comes_first_in_what_is_said(start_of):
    new = "".join(f"def a_{n}(x):\n    return x + {n}\n\n\n" for n in range(60))
    text = start_of({"zebra.py": TOTAL, "pay.py": PAY.replace("cart", "zebra")}, {"zebra.py": RAISES, "apple.py": new}, tokens=900)
    assert text.startswith("- total (zebra.py:1)") and "Also altered, no room to say more: " in text, text


def test_a_function_in_a_file_with_a_new_name_is_not_new_and_what_is_other_in_it_is_told(start_of):
    more = "\n\ndef more(items):\n    return [*items, 1]\n" * 1
    text = start_of(
        {"cart.py": TOTAL + more, "pay.py": PAY},
        {"cart.py": None, "till.py": RAISES.replace("total(items)", "total(items, day=1)") + more, "pay.py": PAY.replace("cart", "till")},
        bare=True,
    )
    assert "- total (till.py:1)" in text and "before: it takes (items); now: (items, day=1)" in text, text
    assert "till.py says now" not in text and ": NEW" not in text and "- more (till.py" not in text, text


def test_tests_are_no_sisters_and_carry_nothing(start_of):
    options = "class Options:\n    def __init__(self):\n        self.host = ''\n        self.port = 1\n"
    check = "from options import Options\n\n\ndef test_copy():\n    old, new = Options(), Options()\n    new.host = old.host\n    new.port = old.port\n"
    text = start_of({"options.py": options, "tests/test_options.py": check}, {"options.py": f"{options}        self.notes = ''\n"})
    assert "tests/test_options.py" not in text, text


def test_a_user_that_came_with_the_change_is_no_place_around_it(start_of):
    text = start_of(
        {"cart.py": TOTAL, "pay.py": "X = 1\n"},
        {
            "cart.py": RAISES,
            "pay.py": f"X = 1\n\n\n{PAY.partition(chr(10) * 3)[2]}".replace("X = 1\n", "from cart import total\n\nX = 1\n", 1),
        },
    )
    assert "relied on at" not in text and "does it still hold here" not in text, text


def test_a_name_that_is_gone_is_looked_for_where_code_is_and_not_in_tests_and_documents(start_of):
    kinds = "if True:\n    Money = int\n"
    use = "from kinds import Money\n\n\ndef cents(x):\n    return Money(x)\n"
    text = start_of(
        {
            "kinds.py": kinds,
            "docs/kinds.md": "Money\n",
            "README.md": "Money\n",
            "tests/test_kinds.py": use,
            "app.py": use,
            "yarn.lock": "Money\n",
        },
        {"kinds.py": "Coin = int\n"},
    )
    assert "### app.py" in text and not any(path in text for path in ("docs/", "README", "tests/", "yarn.lock")), text


@pytest.mark.parametrize(("many", "shown"), [(20, True), (31, False)])
def test_a_name_is_shown_in_more_places_than_a_text_and_told_where_there_are_too_many(start_of, many, shown):
    users = {f"use_{n:02}.py": "from kinds import Money\n" for n in range(many)}
    text = start_of({"kinds.py": "if True:\n    Money = int\n"} | users, {"kinds.py": "Coin = int\n"})
    assert ("still says `Money`" in text) is shown and (
        f"`Money`, gone from kinds.py:2, still stands in {many} lines" in text
    ) is not shown, text


def test_what_was_not_looked_for_is_told(start_of, monkeypatch):
    monkeypatch.setattr("code_intel.review.ways.relying._MOST_WORDS", 2)
    kinds = "if True:\n" + "".join(f"    Money_{n} = int\n" for n in range(5))
    text = start_of({"kinds.py": kinds, "app.py": "def use(x):\n    return Money_4(x)\n"}, {"kinds.py": "Coin = int\n"})
    assert "3 more names and texts that the change takes away were not looked for" in text, text


def test_what_changed_itself_is_no_sister(start_of):
    steps = "def first(world):\n    return world.a\n\n\ndef second(world):\n    return world.b\n"
    app = "from steps import first, second\n\n\ndef build(app):\n    app.add((first, second))\n"
    text = start_of({"steps.py": steps, "app.py": app}, {"steps.py": steps.replace("world.", "world.new.")}, bare=True)
    assert "- first (steps.py:1)" in text and "- second (steps.py:5)" in text and "a sister of" not in text, text


def test_eight_places_have_a_line_each_before_one_has_more_around_it(start_of):
    filler = "".join(f"    x_{n} = {n}\n" for n in range(20))
    users = {f"pay_{n}.py": f"from cart import total\n\n\ndef pay_{n}(items):\n{filler}    return total(items)\n" for n in range(8)}
    text = start_of({"cart.py": TOTAL} | users, {"cart.py": RAISES}, tokens=600)
    assert text.count("   25 |     return total(items)") == 8, text


def test_the_changed_function_itself_comes_before_the_whole_of_who_uses_it(start_of):
    filler = "".join(f"    x_{n} = {n}\n" for n in range(100))
    long = f"def total(items):\n{filler}    return sum(items)\n"
    users = {f"pay_{n}.py": f"from cart import total\n\n\ndef pay_{n}(items):\n{filler}    return total(items)\n" for n in range(3)}
    text = start_of({"cart.py": long} | users, {"cart.py": long.replace("return sum(items)", "return None")}, tokens=1_300)
    assert "### cart.py\n    1 | def total(items):\n    2 |     x_0 = 0" in text and "   40 |     x_38 = 38" in text, text
    assert "   40 |     x_35 = 35" not in text


def test_it_is_never_longer_than_its_room_however_much_has_none(start_of):
    folder = "a/folder/with/a/long/name/for/every/kind/of/payment"
    users = {
        f"{folder}/pay_{n:03}.py": f"from cart import total_{n}\n\n\ndef pay(items):\n    return total_{n}(items)\n" for n in range(150)
    }
    cart = "".join(f"def total_{n}(items):\n    return {n}\n\n\n" for n in range(150))
    for tokens in (1_500, 6_000):
        text = start_of({"cart.py": cart} | users, {"cart.py": cart.replace("(items):", "(items, day):")}, tokens=tokens, numbers=True)
        assert "NO ROOM for the code at " in text and " more: ask for what could decide something." in text
        assert estimate_tokens(text) <= tokens, (tokens, estimate_tokens(text))


def test_what_is_new_and_has_both_its_ends_in_the_change_is_named_too(start_of):
    """Who else has to know it is asked of every new thing, so none of them goes unsaid."""
    options = "class Options:\n    def __init__(self):\n        self.host = ''\n"
    send = "from options import Options\n\n\ndef send(options: Options):\n    return options.host\n"
    text = start_of(
        {"options.py": options, "send.py": send},
        {
            "options.py": f"{options}        self.quiet = False\n",
            "send.py": send.replace("return options.host", "return options.host, options.quiet"),
        },
    )
    assert (
        "- Options.quiet (options.py:4), lines 4: NEW, read, and given a value only where it is made (what is in it can change)" in text
    ), text
    more = "\n\ndef half(items):\n    return 2\n\n\ndef third(items):\n    return half(items) / 3\n"
    text = start_of({"cart.py": TOTAL}, {"cart.py": TOTAL + more})
    assert "Also new, and used inside of the change: half (cart.py:7)" in text, text
    assert "- third (cart.py:11), lines 11-12: NEW, and no caller of it in the graph" in text


@pytest.mark.parametrize(
    ("new", "asked"),
    [
        ("return -round(rate(kind) * LIMIT)", False),
        ("return round(rate(kind, 2) * LIMIT)", True),
        ("return round(rate(kind) * rate(LIMIT))", True),
    ],
    ids=["the same call and constant", "another argument", "a second call"],
)
def test_what_is_used_as_before_on_a_changed_line_is_not_asked_about(start_of, new, asked):
    rate = "LIMIT = 3\n\n\ndef rate(kind, more=0):\n    return kind + more\n"
    pay = "from rate import LIMIT, rate\n\n\ndef pay(kind):\n    return round(rate(kind) * LIMIT)\n"
    text = start_of({"rate.py": rate, "pay.py": pay}, {"pay.py": pay.replace("return round(rate(kind) * LIMIT)", new)})
    assert ("a changed line of pay calls it" in text) is asked and "LIMIT, on a changed line of pay" not in text, text


def test_a_function_that_is_a_component_now_is_not_gone(start_of):
    label = "export function Label(props: { text: string }) {\n  return props.text\n}\n"
    files = {
        "tsconfig.json": "{}\n",
        "label.tsx": label,
        "page.tsx": "import { Label } from './label'\nexport const page = Label({ text: 'a' })\n",
    }
    text = start_of(files, {"label.tsx": label.replace("return props.text", "return <b>{props.text}</b>")})
    assert "- Label (label.tsx:1)" in text and "gone" not in text and "removed" not in text, text


def test_the_project_is_searched_once_for_a_name_and_never_for_what_no_review_tells(git_repo, monkeypatch) -> None:
    repo = git_repo("shop")
    cart = "from dataclasses import dataclass\n\n\n@dataclass\nclass Cart:\n    total: int\n\n\ndef rebate():\n    return 1\n"
    repo.write("cart.py", cart)
    repo.write("shop.py", "from cart import Cart, rebate\n\n\ndef pay(cart: Cart):\n    return cart.total + rebate()\n")
    repo.commit("a shop")
    repo.write("cart.py", cart.replace("total: int", "total: float").replace("rebate", "discount"))
    repo.commit("a cart")
    searched: list[str] = []

    def told(module: ModuleType, name: str) -> None:
        search = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *given, **named: (searched.append(name), search(*given, **named))[1])

    told(relying, "lines_with")  # who still says a name that is gone: three ways ask it
    told(fields, "find_sites")  # who says the name of a changed field: diff-impact tells it
    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        said = altered(report.context, front(report.context))
    assert "rebate (cart.py:9), renamed" in said and "now: total: float" in said and said.count("shop.py:5") == 2, said
    assert searched == ["lines_with"]
