"""A large pull request is read in parts, side by side: each has its own files whole, the diff of all of them or, where that is long, of its own, and the names of
all the rest. The model is a stand-in."""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import replace

import pytest

from code_intel.review import alone, flows
from code_intel.review import shares as share_out
from code_intel.review.backend import CODEX_MODEL
from code_intel.review.engine import review
from code_intel.review.llm import diff_text, in_parts, issues_prompt, unread_in
from code_intel.review.price import Use
from code_intel.review.shares import File, is_nobodys, shares
from code_intel.review.too_large import Read

PRICE = "TAX = 2\n\n\ndef price_of(item):\n    return item.cost + TAX\n"
PAGE = "from core.price import price_of\n\n\ndef page_of(item):\n    return price_of(item)\n"
STOCK = "def stock_of(shelf):\n    return shelf.count\n"
MAIL = "def mail_to(person):\n    return person.mail\n"
FILES = {
    "core/price.py": PRICE,
    "core/stock.py": STOCK,
    "web/mail.py": MAIL,
    "web/page.py": PAGE,
    "tests/test_price.py": "from core.price import price_of\n\n\ndef test_price():\n    assert price_of(1) == 3\n",
    "README.md": "A shop.\n",
    "uv.lock": "one\n",
}
ONE_POINT = "One cause that shows at several places is one point: name the places in its sentence."
SMALL_OLD_ONES = "A smaller one of these is not written at all"
FILLER = "".join(f"# what stands here is only long, line {n}\n" for n in range(12))


@pytest.fixture
def shop(git_repo):
    """A shop in which every file changes; the one that says the price and the one that shows it stand in two folders."""
    repo = git_repo("shop")
    for path, text in FILES.items():
        repo.write(path, text + (FILLER if path.endswith(".py") else ""))
    repo.commit("a shop")
    for path, text in FILES.items():
        new = text.replace("return ", "return 1 + ").replace("== 3", "== 4").replace("A shop", "The shop").replace("one", "two")
        repo.write(path, new + (FILLER if path.endswith(".py") else ""))
    repo.commit("one more of everything")
    return repo


def _asked(repo, model: str = "gpt-6.2-sol"):
    report, change = review(repo.path, "HEAD~1..HEAD", graphs=False), diff_text(repo.path, "HEAD~1", "HEAD")
    return alone.questions(repo.path, report, change, "One more.", model), report, change


def _part_with(asked: alone.Questions, path: str) -> str:
    [n] = [n for n, paths in enumerate(asked.whole.paths) if path in paths]
    return asked.texts[n]


def test_a_change_that_one_reader_goes_through_is_asked_about_as_before(shop):
    asked, _report, change = _asked(shop)
    [text] = asked.texts
    files = sorted((path for path in FILES if path != "uv.lock"), key=lambda path: len(_numbered(shop, path)))
    code = "".join(f"\n## {path}, whole, after the change\n{_numbered(shop, path)}\n" for path in files)
    prompt = issues_prompt(facts=False, form="brief")
    rows = re.split(r"(?m)^(?=diff --git )", change)
    diff = "".join(sorted(rows, key=lambda row: "a/uv.lock" in row))  # what no person wrote stands last
    assert text == f"{prompt}\n\n## What the author says\nOne more.\n\n## The diff\n{diff}\n{code}" and asked.in_one == asked.texts
    assert "the riskiest first, at most 8:" in prompt and prompt.count("fewer than 5") == 2 and "until you have 5," in prompt
    assert "made an existing problem reachable. A problem the code this change touches already had is reported too, marked " in prompt
    assert SMALL_OLD_ONES not in prompt


def _numbered(repo, path: str) -> str:
    return "\n".join(f"{n} | {line}" for n, line in enumerate((repo.path / path).read_text().split("\n")[:-1], 1))


def test_each_part_reads_all_that_people_changed_where_that_is_short_and_only_its_own_files_whole(shop, monkeypatch):
    """What one file says and another one no longer does is seen by a reader who has both, and by each of them."""
    monkeypatch.setattr(alone, "ROOM", 1_400)
    change = diff_text(shop.path, "HEAD~1", "HEAD")
    by_people = "".join(row for row in re.split(r"(?m)^(?=diff --git )", change) if row and "a/uv.lock" not in row)
    monkeypatch.setattr(alone, "FOR_ALL", len(by_people))
    asked, _report, _change = _asked(shop)
    assert len(asked.texts) == 2
    for text, own in zip(asked.texts, asked.whole.paths, strict=True):
        assert f"\n## The diff\n{by_people}\n" in text and "+two" not in text and "- uv.lock (no person wrote it)\n" in text
        assert set(re.findall(r"\n## (\S+), whole, after the change\n", text)) == {*own} & asked.shown
        assert "2 readers look at this change at the same time, each at the whole diff above and at some of its files." in text
        yours = text.rpartition("\n## Your part\n")[
            2
        ]  # the worst point of the change belongs to nobody alone: each looks for it, and then at its own files
        assert (
            "First answer one question on the whole diff above, whatever files are yours: what is the worst that" in yours
            and "Then walk the changed functions of THESE files" in yours
        )
        assert "\n## From other files of this change\n" not in text
    monkeypatch.setattr(alone, "FOR_ALL", len(by_people) - 1)
    assert not any(by_people in text for text in _asked(shop)[0].texts)


def test_of_a_long_diff_each_part_has_that_of_its_own_files_and_the_names_of_the_rest(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 1_400)
    monkeypatch.setattr(alone, "FOR_ALL", 0)
    asked, _report, change = _asked(shop)
    assert len(asked.texts) == 2
    owned = [path for paths in asked.whole.paths for path in paths]
    assert sorted(owned) == sorted(FILES.keys() - {"uv.lock"})  # each file in one part, and what no person wrote in none
    for path in owned:
        text = _part_with(asked, path)
        [hunk] = re.findall(rf"^diff --git a/{re.escape(path)} (?:.*\n)+?(?=diff --git |\Z)", change, re.M)
        assert hunk in text and all(f"diff --git a/{path} " not in other for other in asked.texts if other is not text)
        assert (f"\n## {path}, whole, after the change\n{_numbered(shop, path)}\n" in text) == (path in asked.shown)
        for other in (one for one in asked.texts if one is not text):  # what else changed is named, with its functions
            name = re.search(r"def (\w+)", FILES[path])
            assert f"\n- {path}{f': {name[1]}' if name else ''}\n" in other.partition("\n## What else this change alters")[2]
    for text in asked.texts:
        assert "- uv.lock (no person wrote it)\n" in text and "+two" not in text
        assert "the riskiest first, each of them:" in text and "at most 8" not in text and text.count("fewer than 2") == 2
        assert (
            "report only those that are high by the rule of severity below, at most three, the worst, marked the same: " in text
            and SMALL_OLD_ONES in text
        )
        assert "where they did the same, the problem is an old one, and its sentence does not say that it happens now" in text
        yours = text.rpartition("\n## Your part\n")[2]
        assert "2 readers look at this change at the same time" in yours and ONE_POINT in yours
        assert "First answer one question" not in text and "Walk the changed functions of THESE files" in yours  # it has not the whole diff
    assert "+two" in asked.in_one[0] and ONE_POINT not in asked.in_one[0]


def test_each_part_is_told_which_changed_files_nobody_reads_and_that_they_are_there(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 1_400)
    _asked_all, report, change = _asked(shop)
    told = "nobody reads them in this step: docs/a.rst (30 changed lines), b.py (it says the same in another place or layout). They are there: say of none of them that it is missing"
    unread = {"docs/a.rst": "30 changed lines", "b.py": "it says the same in another place or layout"}
    asked = alone.questions(shop.path, report, change, "", "gpt-6.2-sol", unread)
    assert len(asked.texts) == 2 and all(told in text for text in [*asked.texts, *asked.in_one])
    assert not any("nobody reads them" in text for text in alone.questions(shop.path, report, change, "", "gpt-6.2-sol").texts)


def test_the_dearer_model_gets_a_large_change_in_one_question_as_before(shop, monkeypatch):
    small, _report, _change = _asked(shop, CODEX_MODEL)
    monkeypatch.setattr(alone, "ROOM", 1_400)
    asked, _report, _change = _asked(shop, CODEX_MODEL)
    assert asked.texts == asked.in_one == small.texts and len(_asked(shop)[0].texts) == 2


def test_the_changed_functions_are_named_each_in_one_part(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 1_400)
    yours = [text.rpartition("\n## Your part\n")[2] for text in _asked(shop)[0].texts]
    for name in ("price_of", "page_of", "stock_of", "mail_to", "test_price"):
        assert (
            sum(re.search(rf"\b{name}\b(?!\.py)", text.partition("The changed functions in them: ")[2]) is not None for text in yours) == 1
        )


def test_a_hunk_of_another_part_that_belongs_to_this_one_stands_there_to_compare(shop, monkeypatch):
    """The two have no room together, so who shows the price sees what became of it, and who says it sees who asks."""
    monkeypatch.setattr(alone, "ROOM", 800)
    monkeypatch.setattr(alone, "FOR_ALL", 0)
    monkeypatch.setattr(share_out, "TO_COMPARE", 2)
    asked, _report, _change = _asked(shop)
    head = "\n## From other files of this change\n"
    price, page, stock = (_part_with(asked, path) for path in ("core/price.py", "web/page.py", "core/stock.py"))
    assert "+    return 1 + item.cost + TAX\n" in page.partition(head)[2].partition("\n### core/price.py\n")[2]
    assert "+    return 1 + price_of(item)\n" in price.partition(head)[2].partition("\n### web/page.py\n")[2]
    assert head not in stock and "price_of" not in stock.partition("\n## What else")[0]
    monkeypatch.setattr(share_out, "TO_COMPARE", 5)  # no hunk has room in a fifth of it: then what it changes is only named
    asked, _report, _change = _asked(shop)
    page = _part_with(asked, "web/page.py")
    assert head not in page and "\n- core/price.py: price_of\n" in page


LANGUAGES = {
    "py": (
        "def price_of(item):\n    return item.cost\n",
        "from core.price import price_of\n\n\ndef page(item):\n    return price_of(item)\n",
    ),
    "ts": (
        "export const priceOf = (item: Item) => {\n  return item.cost;\n};\n",
        'import { priceOf } from "../core/price";\n\nexport function page(item: Item) {\n  return priceOf(item);\n}\n',
    ),
    "js": (
        "export class Price {\n  of(item) {\n    return item.cost;\n  }\n}\n",
        'import { Price } from "../core/price";\n\nexport function page(item) {\n  return new Price().of(item);\n}\n',
    ),
    "go": (
        "package core\n\nconst PriceTax = 2\n",
        'package web\n\nimport "shop/core"\n\nfunc Page(n int) int {\n\treturn n + core.PriceTax\n}\n',
    ),
    "rs": (
        "impl Shop {\n    pub fn price_of(&self) -> i32 {\n        self.cost\n    }\n}\n",
        "pub fn page(shop: &Shop) -> i32 {\n    shop.price_of()\n}\n",
    ),
}


@pytest.mark.parametrize("ending", LANGUAGES)
def test_who_defines_a_name_and_who_uses_it_stand_in_one_part_before_what_only_shares_a_folder(ending):
    says, shows = LANGUAGES[ending]
    other = {"go": "package {0}\n\nfunc {1}() int {{\n\treturn 1\n}}\n", "rs": "pub fn {1}() -> i32 {{\n    1\n}}\n"}.get(ending, "")
    texts = {
        f"core/price.{ending}": says,
        f"core/stock.{ending}": other.format("core", "Stock"),
        f"web/mail.{ending}": other.format("web", "Mail"),
        f"web/page.{ending}": shows,
    }
    files = [_file(path, text) for path, text in texts.items()]
    parts = [[piece.path for piece in part.pieces] for part in shares(files, room=len(says) + len(shows) + 60).parts]
    assert [f"core/price.{ending}", f"web/page.{ending}"] in parts, parts


def test_a_rare_name_links_two_files_more_than_one_that_many_use():
    asks = "from {0} import {1}\n\n\ndef {2}():\n    return {1}()\n"
    texts = {
        "web/log.py": "def log_it():\n    return 1\n" + "# long\n" * 5,
        "web/page.py": asks.format("web.log", "log_it", "page") + "\n\ndef price():\n    return price_of()\n",
        "core/price.py": "def price_of():\n    return 1\n" + "# long\n" * 5,
        "a/one.py": asks.format("web.log", "log_it", "one") + "# long\n" * 9,
        "b/two.py": asks.format("web.log", "log_it", "two") + "# long\n" * 9,
    }
    parts = [[piece.path for piece in part.pieces] for part in shares([_file(path, text) for path, text in texts.items()], room=280).parts]
    assert ["web/page.py", "core/price.py"] in parts, parts  # not with the file of its own folder, which everybody asks


def _file(path: str, text: str, altered: int = 1) -> File:
    lines = text.split("\n")[:-1]
    row = lines[altered - 1] if lines else ""
    return File(path, lines, lines, f"diff --git a/{path} b/{path}\n@@ -{altered} +{altered} @@\n-{row}\n+{row}\n")


def test_a_file_longer_than_a_part_is_cut_between_its_functions_only():
    small = "".join(f"@seen\ndef small_{n}(a):\n    b = a + {n}\n\n    return b\n\n\n" for n in range(30))
    giant = "def giant(a):\n" + "".join(f"    a = a + {n}\n" for n in range(300)) + "    return a\n\n\n"
    text = f"import os\n\n\n{small}class Shop:\n    def open(self):\n        return 1\n\n    # it is late\n    def close(self):\n        return 2\n\n\n{giant}LAST = 1\n"
    file, late = _file("shop.py", text, altered=5), text.split("\n").index("        return 2") + 1
    file = replace(file, diff=f"{file.diff}@@ -{late} +{late} @@\n-        return 3\n+        return 2\n")
    shared = shares([file], room=1_000)
    pieces = sorted([*(piece for part in shared.parts for piece in part.pieces), *shared.unchanged], key=lambda piece: piece.first)
    rows = [row for piece in pieces for row in piece.code.split("\n")]
    assert rows == [f"{n} | {line}" for n, line in enumerate(text.split("\n")[:-1], 1)]  # each line once, with its own number
    assert len(pieces) > 5 and all(len(piece.code) <= 1_000 or "def giant" in piece.code for piece in pieces)
    for piece in pieces:
        assert piece.code.startswith(f"{piece.first} | ") and piece.code.rpartition("\n")[2].startswith(f"{piece.last} | ")
        assert piece.of == len(rows)
    texts = ["\n".join(row.partition(" | ")[2] for row in piece.code.split("\n")) for piece in pieces]
    functions = [
        one.rstrip("\n")
        for one in (*re.split(r"(?=@seen\n)", small)[1:], "    # it is late\n    def close(self):\n        return 2", giant)
    ]
    assert len(functions) == 32 and all(sum(one in text for text in texts) == 1 for one in functions)  # with what stands above it
    [giant_alone] = [piece for piece in pieces if "def giant" in piece.code]
    assert "small_" not in giant_alone.code and "    # it is late\n" not in giant_alone.code
    first, second = (piece for piece in pieces if piece.diff)
    assert first.functions == ("small_0",) and "small_0" in first.code and "return 3" not in first.diff
    assert second.functions == ("Shop.close",) and "def close" in second.code and "@@ -5 " not in second.diff


def test_a_stretch_without_a_change_opens_no_part_and_stands_only_beside_what_it_is_tied_to():
    first = "".join(f"def part_{n}(a):\n    return a + {n}\n\n\n" for n in range(12))
    long = _file("core/long.py", first + "def rare_one(a):\n    return a\n" + "# long\n" * 40)
    user = _file("web/page.py", "from core.long import rare_one\n\n\ndef page(a):\n    return rare_one(a)\n", altered=5)
    other = _file("x/y.py", "y = 1\n" * 5)

    def names(*files: File) -> tuple[list[list[str]], list[str]]:
        shared = shares(files, room=650)
        shown = [[f"{piece.path}:{piece.first}" if piece.of else piece.path for piece in part.pieces] for part in shared.parts]
        return shown, [f"{piece.path}:{piece.first}" for piece in shared.unchanged]

    assert names(long) == ([["core/long.py:1"]], ["core/long.py:49"])  # a small fix in a long file is one part
    assert names(long, other) == ([["core/long.py:1"], ["x/y.py"]], ["core/long.py:49"])  # room alone is no reason
    assert names(long, user) == ([["core/long.py:1"], ["core/long.py:49", "web/page.py"]], [])


def test_tests_and_prose_go_to_the_code_that_they_belong_to_and_open_no_part():
    says, shows = LANGUAGES["py"]
    other = "def other_{0}():\n    return {0}\n" + "# long\n" * 12
    long_test = "from core.price import price_of\n\n\ndef test_it():\n    assert price_of(1)\n" + "# long\n" * 40
    files = [
        _file("a/one.py", other.format(1)),
        _file("core/price.py", says + "# long\n" * 12),
        _file("tests/test_price.py", "from core.price import price_of\n\n\ndef test_price():\n    assert price_of(1)\n", altered=5),
        _file("tests/test_long.py", long_test, altered=5),
        _file("a/README.md", "Two words.\n"),
        _file("poetry.lock", "x\n"),
        _file("made.py", "x = 1\n"),
    ]
    parts = {
        part.pieces[0].path: part.pieces for part in shares(files, {"made.py": "generated", "poetry.lock": "a lock file"}, room=320).parts
    }
    assert {first: [piece.path for piece in pieces] for first, pieces in parts.items()} == {
        "a/one.py": ["a/one.py", "a/README.md"],
        "core/price.py": ["core/price.py", "tests/test_price.py", "tests/test_long.py"],
    }
    long = parts["core/price.py"][-1]  # there is no room for it whole, and it has an owner
    assert long.code == "" and long.diff and long.functions == ("test_it",)
    assert shares(files[2:6]).parts == []  # no code is changed: nothing is shared out
    assert [len(part.pieces) for part in shares([_file("docs/build.py", shows), _file("docs/shop.html", "x\n")]).parts] == [
        2
    ]  # code, wherever it stands


def test_a_file_that_is_too_large_to_be_shown_has_an_owner_and_so_has_one_that_is_gone():
    says, shows = LANGUAGES["py"]
    diff = f"diff --git a/core/price.py b/core/price.py\n@@ -1,2 +0,0 @@\n-{says[:-1]}\n".replace("\n    ", "\n-    ")
    gone = File("core/price.py", [], says.split("\n"), diff)
    large = "from core.price import price_of\n\n\ndef page(item):\n" + "    item = item + 1\n" * 900 + "    return price_of(item)\n"
    files = [_file("web/large.py", large, altered=5), gone, _file("web/page.py", shows, altered=5), _file("x/y.py", "y = 1\n" * 40)]
    parts = [
        [(piece.path, bool(piece.code), piece.functions) for piece in part.pieces] for part in shares(files, room=500, in_all=1_000).parts
    ]
    [large] = [part for part in parts if ("web/large.py", False, ("page",)) in part]
    assert ("core/price.py", False, ("price_of",)) in large and ("web/page.py", True, ("page",)) in large  # who still asks for what is gone
    moved = [gone, _file("x/costs.py", says + "# long\n" * 20), _file("core/stock.py", "y = 1\n" * 10), _file("x/z.py", "z = 1\n" * 40)]
    assert ["core/price.py", "x/costs.py"] in [[piece.path for piece in part.pieces] for part in shares(moved, room=470).parts]


def test_all_parts_are_asked_at_once_each_once_and_one_without_an_answer_leaves_the_others(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 800)
    asked, report, _change = _asked(shop)
    together, prompts = threading.Barrier(len(asked.texts)), list[str]()
    assert len(asked.texts) == 4

    def complete(prompt: str, _model: str) -> str:
        prompts.append(prompt)
        together.wait(30)  # nobody is answered before all are asked
        if prompt == _part_with(asked, "web/page.py"):
            return "I cannot say."
        path = asked.whole.paths[asked.texts.index(prompt)][0]
        return json.dumps({"issues": [{"path": path, "line": 5, "what": f"It fails in {path}."}]})[:-2]  # without its last brackets

    said = alone.answers(asked, "m", complete)
    assert sorted(prompts) == sorted(asked.texts)
    problems, notes = unread_in(asked.whole, [said])
    [unread] = [paths for paths in asked.whole.paths if "web/page.py" in paths]
    assert [one.partition(" (the model could not")[0] for one in problems] == [f"not read: {', '.join(unread)}"] and notes == []
    found = alone.issues(said, report, shop.path, "m")
    assert sorted(one.path for one in found) == sorted(paths[0] for paths in asked.whole.paths if paths != unread)


def _long(git_repo, *altered: int):
    """A file of sixty functions, and a commit that alters some of them."""
    repo = git_repo("shop")
    text = "".join(f"def part_{n}(a):\n    return a + {n}\n\n\n" for n in range(60))
    repo.write("long.py", text)
    repo.commit("a shop")
    for n in altered:
        text = text.replace(f"return a + {n}\n", f"return a - {n}\n")
    repo.write("long.py", text)
    repo.commit("less")
    return repo


def test_what_of_a_cut_file_nobody_read_is_told_by_its_lines(git_repo, monkeypatch):
    repo = _long(git_repo, 1, 59)
    monkeypatch.setattr(alone, "FOR_ALL", 0)
    monkeypatch.setattr(alone, "ROOM", 1_500)
    asked, _report, _change = _asked(repo)
    first, last = asked.texts  # and the lines between them, which are as they were, open no part
    here, there = (re.fullmatch(r"(\d+)-(\d+) of 240", asked.whole.lines[n, "long.py"]) for n in (0, 1))
    assert here is not None and there is not None and here[1] == "1" and there[2] == "240" and int(here[2]) + 1 < int(there[1])
    between = f"\n- long.py, lines {int(here[2]) + 1}-{int(there[1]) - 1} of 240: not changed\n"
    assert "+    return a - 1\n" in first and f"\n## long.py, lines {here[0]}, after the change\n1 | def part_0(a):\n" in first
    assert "return a - 59" not in first and between in first and between in last
    assert f"\n- long.py, lines {there[0]}: part_59\n" in first and "@@" not in first.partition("\n## long.py")[2]
    problems, _notes = unread_in(asked.whole, [["{}", ValueError("no")]])
    assert [one.partition(" (the model")[0] for one in problems] == [f"not read: long.py lines {there[0]}"]
    assert in_parts(asked.whole, "m")[0].endswith("m reads it in 2 parts, each asked by itself")


def test_a_small_fix_in_a_long_file_is_one_question_with_the_whole_file_as_before(git_repo, monkeypatch):
    repo = _long(git_repo, 30)
    monkeypatch.setattr(alone, "ROOM", 1_500)
    asked, _report, _change = _asked(repo)
    assert asked.texts == asked.in_one and asked.shown == {"long.py"} and "\n240 | \n" in asked.texts[0] and asked.whole.lines == {}


def test_a_change_that_stays_one_question_has_its_tests_whole_however_long_they_are(git_repo):
    """Little code with long tests: they opened no part, had no room in the one that there was, and stood there by their diff alone, which nobody gained by."""
    repo = git_repo("shop")
    for n in (1, 2):
        repo.write("price.py", f"def price():\n    return {n}\n")
        repo.write("tests/test_price.py", f"def test_price():\n    assert price() == {n}\n" + "# a long table\n" * 4_000)
        repo.commit(f"price {n}")
    asked, _report, _change = _asked(repo)
    assert asked.texts == asked.in_one and asked.shown == {"price.py", "tests/test_price.py"}
    assert len(asked.texts[0]) > alone.ROOM and "\n## tests/test_price.py, whole" in asked.texts[0]


def test_the_code_that_is_altered_most_stands_whole_first(git_repo, monkeypatch):
    """One question has the shortest files first: of a large change the longest one, its heart, was there by its diff alone."""
    repo = git_repo("shop")
    heart = "".join(f"def heart_{n}(a):\n    return a + {n}\n\n\n" for n in range(20))
    little = dict.fromkeys(("a/one.py", "b/two.py", "tests/test_it.py"), f"def f(a):\n    return a\n{FILLER}")
    for path, text in {"core/heart.py": heart, **little}.items():
        repo.write(path, text)
    repo.commit("a shop")
    repo.write("core/heart.py", heart.replace("a + ", "a - "))
    for path, text in little.items():
        repo.write(path, text.replace("return a", "return -a"))
    repo.commit("less")
    says, has = len(diff_text(repo.path, "HEAD~1", "HEAD")), {path: len(_numbered(repo, path)) for path in ("core/heart.py", *little)}
    monkeypatch.setattr(alone, "ROOM", 1_300)
    monkeypatch.setattr(alone, "IN_ALL", 0)  # then there is the room of one question
    monkeypatch.setattr(
        alone, "room", lambda _model: says + has["core/heart.py"] + has["a/one.py"] + 20
    )  # as much as before, for all parts together
    asked, _report, _change = _asked(repo)
    assert (
        has["core/heart.py"] > has["a/one.py"] and "\n## core/heart.py" not in asked.in_one[0] and "\n## b/two.py, whole" in asked.in_one[0]
    )
    assert asked.shown == {"core/heart.py", "a/one.py"} and len(asked.texts) == 2
    alone_by_diff = [text.partition("these, of which the diff alone is here: ")[2] for text in asked.texts]
    assert all(any(path in said for said in alone_by_diff) for path in ("b/two.py", "tests/test_it.py"))


def test_all_the_changed_code_stands_whole_or_cut_where_one_question_had_no_room_for_it(shop, monkeypatch):
    code = {path for path in FILES if path.endswith(".py") and not path.startswith("tests/")}
    says = len(diff_text(shop.path, "HEAD~1", "HEAD"))
    monkeypatch.setattr(alone, "ROOM", 1_400)
    monkeypatch.setattr(alone, "FOR_ALL", 0)
    monkeypatch.setattr(alone, "room", lambda _model: says + 1_000)
    asked, _report, _change = _asked(shop)
    assert code <= asked.shown and sum(f"\n## {path}, whole" in asked.in_one[0] for path in code) == 1
    monkeypatch.setattr(alone, "WITH_THE_DIFF", says + 1_300)  # the diff takes its part of the room, and what one question has is the least
    assert len(code & _asked(shop)[0].shown) == 2
    monkeypatch.setattr(alone, "FOR_ALL", says)  # each part has it: then it counts as often as there can be parts
    assert len(code & _asked(shop)[0].shown) == 1
    monkeypatch.setattr(alone, "FOR_ALL", 0)
    monkeypatch.setattr(alone, "WITH_THE_DIFF", 0)
    assert len(code & _asked(shop)[0].shown) == 1


def test_a_change_has_six_parts_at_most_and_every_altered_line_is_in_one_of_them():
    """Where there would be more, each gets more room: nothing is left out for it."""
    texts = {f"f{n}/a.py": f"def only_{n}(a):\n    return a\n" + "# long\n" * 60 for n in range(12)}
    texts["core/long.py"] = "".join(f"def part_{n}(a):\n    return a + {n}\n\n\n" for n in range(60))
    files = [_file(path, text, altered=2) for path, text in texts.items()]
    late = 4 * 59 + 2
    files[-1] = replace(files[-1], diff=f"{files[-1].diff}@@ -{late} +{late} @@\n-    return a\n+    return a + 59\n")
    assert len(shares(files, room=900, most=100).parts) > 12
    pieces = [[piece for piece in part.pieces if piece.diff] for part in shares(files, room=900).parts]
    assert 1 < len(pieces) <= 6
    altered = {(piece.path, row) for part in pieces for piece in part for row in re.findall(r"@@ -(\d+)", piece.diff)}
    assert len(altered) == 14 == sum(piece.diff.count("\n@@ ") for part in pieces for piece in part)
    assert all(f"\n{row} | " in piece.code for part in pieces for piece in part for row in re.findall(r"@@ -(\d+)", piece.diff))


def test_the_questions_of_a_change_that_no_question_holds_share_the_six(git_repo, monkeypatch):
    repo = git_repo("shop")
    for state in ("return 1\n", "return 2\n"):
        for n in range(12):
            repo.write(f"f{n:02}/a.py", f"def only_{n}():\n    {state}{FILLER}")
        repo.commit(state)
    change = diff_text(repo.path, "HEAD~1", "HEAD")
    monkeypatch.setattr(alone, "ROOM", 600)
    for files, texts, most in ((12, 1, 6), (6, 2, 6), (4, 3, 6), (3, 4, 4), (1, 12, 12)):
        size = 20_000 if texts == 1 else int(len(change) / 12 * (files + 0.5))  # so many files fit in one question
        monkeypatch.setattr(alone, "room", lambda _model, size=size: size)
        asked, _report, _change = _asked(repo)
        assert len(asked.in_one) == texts < len(asked.texts) <= most if texts < 4 else asked.texts == asked.in_one, (
            texts,
            len(asked.texts),
        )


@pytest.mark.parametrize(("many", "at_once"), [(6, 6), (30, 4)])
def test_six_questions_run_at_the_same_time_and_of_more_four_as_before(many, at_once):
    lock, now, most = threading.Lock(), [0], [0]
    together = threading.Barrier(at_once)

    def complete(prompt: str, _model: str) -> str:
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        if int(prompt) < at_once:
            together.wait(30)
        time.sleep(0.02)
        with lock:
            now[0] -= 1
        return json.dumps({"issues": [{"what": prompt}]})

    said = alone.answers(alone.Questions([str(n) for n in range(many)]), "m", complete)
    assert [json.loads(str(one))["issues"][0]["what"] for one in said] == [str(n) for n in range(many)] and most[0] == at_once


def test_the_same_fault_of_two_parts_is_one_and_two_faults_two_lines_apart_are_two(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 1_400)
    _questions, report, _change = _asked(shop)

    def answer(*rows: tuple[int, str]) -> str:
        return json.dumps({"issues": [{"path": "core/price.py", "line": line, "what": what} for line, what in rows]})

    both = [answer((5, "The price is wrong."), (3, "The tax is new.")), answer((5, "The price is wrong."), (5, "Nobody pays."))]
    found = [(one.line, one.what) for one in alone.issues(both, report, shop.path, "m")]
    assert sorted(found) == [(3, "The tax is new."), (5, "Nobody pays."), (5, "The price is wrong.")]


def _left(asked: alone.Questions, uses: list[Use]) -> flows.Limits:
    return flows.left_by(flows.First(Read(""), asked, [], uses, [], [], []))


@pytest.mark.parametrize("answer", [600, 3_000, 9_000])
@pytest.mark.parametrize("size", [120_000, 360_000])
def test_parts_leave_the_second_step_what_one_question_really_leaves_it(size, answer):
    """The service counted some 26 tokens for a hundred characters, and answers of 3,000 tokens; an estimate has 10,000, and left twice the room."""
    text = "x" * size
    of_all = Use("m", 8_704 + size * 26 // 100, 8_704, output=answer)
    whole = _left(alone.Questions([text], in_one=[text]), [of_all])
    parts = alone.Questions([text[: size // 6 + 6_000]] * 6, in_one=[text])  # each has some text that the others have, too
    use = Use("m", 8_704 + len(parts.texts[0]) * 26 // 100, 8_704, output=answer)
    assert all(abs(one - other) < 20 for one, other in zip(_left(parts, [use] * 6), whole, strict=True))
    assert _left(parts, [use] * 5 + [Use("m")]) == _left(parts, [use] * 6)  # one that ended without an answer says nothing of the others
    assert _left(parts, [of_all]) == whole  # the answer to the one question was given, and nobody asked the parts


def test_where_the_service_does_not_say_what_it_took_the_parts_leave_what_one_question_would(shop, monkeypatch):
    whole = _left(_asked(shop)[0], [Use("m")])
    monkeypatch.setattr(alone, "ROOM", 800)
    asked, _report, _change = _asked(shop)
    assert len(asked.texts) == 4 and asked.in_one != asked.texts and _left(asked, [Use("m")] * 4) == whole


def test_code_is_read_whatever_its_name_begins_with(shop, monkeypatch):
    """``license.py`` was taken for a license, so no part of a large change had it."""
    monkeypatch.setattr(alone, "ROOM", 800)
    shop.write("web/license.py", MAIL.replace("mail_to", "license_of") + FILLER)
    shop.commit("a license")
    owned = [
        path
        for paths in alone.questions(
            shop.path, review(shop.path, "HEAD~2..HEAD", graphs=False), diff_text(shop.path, "HEAD~2", "HEAD"), "", "m"
        ).whole.paths
        for path in paths
    ]
    assert owned.count("web/license.py") == 1
    for path in ("src/changelog.ts", "pkg/licenses.go", "docs/conf.py", "scripts/license-check", "web/license.html", "LICENSE"):
        assert not is_nobodys(path, ())
    for path in ("uv.lock", "web/package-lock.json", "web/app.min.js", "data/cities.csv"):
        assert is_nobodys(path, ())


def test_the_second_step_gets_nothing_that_no_person_wrote_at_any_size(shop, monkeypatch):
    shop.write(".gitattributes", "web/mail.py linguist-generated\n")
    shop.commit("mail is generated")
    shop.write("web/mail.py", MAIL.replace("return ", "return 2 + "))
    shop.write("uv.lock", "three\n")
    shop.write("core/price.py", PRICE.replace("TAX = 2", "TAX = 7"))
    shop.commit("a new tax")
    text = flows.questions(shop.path, "HEAD~1", "HEAD", "gpt-6.2-sol")[-1]
    assert "+TAX = 7\n" in text and "+three" not in text and "+    return 2 + person.mail" not in text
    assert "\n## The pull request, without what no person wrote: uv.lock, web/mail.py\n" in text
    shop.write("uv.lock", "four\n")
    shop.commit("only the lock file")  # then it is the change
    text = flows.questions(shop.path, "HEAD~1", "HEAD", "gpt-6.2-sol")[-1]
    assert "+four\n" in text and "without what no person wrote" not in text


def test_a_line_of_data_that_somebody_altered_is_read_and_a_table_is_named(shop, monkeypatch):
    """A data file was left out by its name alone, and nobody heard of it: no reader had the one line of a settings table that the code beside it reads."""
    for state, code, rows in ((3, "fast", 0), (4, "slow", 900)):
        for path in (path for path in FILES if path.endswith(".py")):
            shop.write(path, FILES[path].replace("return ", f"return {state} + ") + FILLER)
        shop.write("conf/runtime.csv", f"mode,kind\n{code},1\n")
        shop.write("conf/towns.csv", f"0,{code}\n" + "".join(f"{n},town\n" for n in range(1, 40 + rows)))
        shop.write("conf/rivers.csv", "".join(f"{n},river\n" for n in range(rows)))
        shop.commit(code)
    [one] = _asked(shop)[0].texts  # one reader has all of it, as before
    assert "+slow,1\n" in one and "+0,slow\n" in one and "+899,river\n" in one
    monkeypatch.setattr(alone, "ROOM", 1_400)
    for most in (alone.FOR_ALL, 0):
        monkeypatch.setattr(alone, "FOR_ALL", most)
        asked, _report, _change = _asked(shop)
        has = len(asked.texts) if most else 1  # the diff of all is in each part, or each file's in one
        assert len(asked.texts) > 1 and [sum(row in text for text in asked.texts) for row in ("+slow,1\n", "+0,slow\n")] == [has, has]
        for text in asked.texts:
            assert "+899,river" not in text and "+899,town" not in text and "conf/rivers.csv (no person wrote it)" not in text
            assert "nobody reads them in this step: conf/rivers.csv (900 changed lines of data). They are there" in text
            assert "nobody reads the rest of what changed in them: conf/towns.csv (900 changed lines of data). Judge" in text
        problems, notes = unread_in(asked.whole, [["{}"] * len(asked.texts)])
        assert problems == [] and all(f"{path} (900 changed lines of data)" in notes[0] for path in ("conf/rivers.csv", "conf/towns.csv"))
    text = flows.questions(shop.path, "HEAD~1", "HEAD", "gpt-6.2-sol")[-1]
    assert "+slow,1\n" in text and "+0,slow\n" in text and "+899,river" not in text and "+899,town" not in text
    assert "\n## The pull request, without what no person wrote: conf/rivers.csv\n" in text
    assert "a part stands in a question, context(file) shows the rest: conf/towns.csv (900 changed lines of data)\n" in text


def test_one_cause_that_several_parts_name_at_their_own_files_is_one_issue_with_the_worst_harm_first(shop, monkeypatch):
    assert "each with other files of the change" not in flows.questions(shop.path, "HEAD~1", "HEAD", "gpt-6.2-sol")[-1]
    monkeypatch.setattr(alone, "ROOM", 800)
    asked, second = _asked(shop)[0], list[str]()
    says = {"core/price.py": ("medium", "The price is one too much."), "core/stock.py": ("high", "The shelf is sold twice.")}

    def ask(prompt: str, _model: str, **_how: object) -> str:
        if prompt in asked.texts:
            own = asked.whole.paths[asked.texts.index(prompt)]
            rows = [{"path": path, "line": 5, "what": what, "severity": how} for path, (how, what) in says.items() if path in own]
            return json.dumps({"issues": rows})
        second.append(prompt)
        cured = {"points": [1, 2], "at": "core/stock.py:2", "code": "return 1 + shelf.count", "fix": "Take the 1 away, in both."}
        return json.dumps({"same": [cured], "issues": [], "answers": []})

    monkeypatch.setattr(flows, "_without_a_shell", ask)
    [found] = flows.review(shop.path, "HEAD~1", "HEAD", "gpt-6.2-sol", says="One more.").issues
    assert (found.severity, found.path, found.what) == ("high", "core/stock.py", "The shelf is sold twice.")
    assert [text.partition(" (core/price.py:5")[0] for text in found.also] == ["The price is one too much."]
    assert "Here the points come from 4 readers, each with other files of the change" in second[0]


def test_a_review_in_parts_shows_what_all_of_them_found_and_is_incomplete_where_one_was_not_read(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 1_400)
    asked, seen = _asked(shop)[0], list[str]()

    def ask(prompt: str, _model: str, **_how: object) -> str:
        seen.append(prompt)
        if prompt not in asked.texts:
            return '{"issues": [], "answers": []}'
        if "web/page.py" not in asked.whole.paths[asked.texts.index(prompt)]:
            raise TimeoutError("no answer")
        return json.dumps({"issues": [{"path": "web/page.py", "line": 5, "what": "The page shows too much.", "severity": "high"}]})

    monkeypatch.setattr(flows, "_without_a_shell", ask)
    found = flows.review(shop.path, "HEAD~1", "HEAD", "gpt-6.2-sol", says="One more.")
    assert [one.what for one in found.issues] == ["The page shows too much."] and found.steps == 2
    assert sorted(prompt for prompt in seen if prompt in asked.texts) == sorted(asked.texts)  # each once
    [problem] = found.problems
    assert problem.startswith("not read: ") and "core/stock.py" in problem and "web/page.py" not in problem
    told = flows.questions(shop.path, "HEAD~1", "HEAD", "gpt-6.2-sol", says="One more.")
    assert told[:-1] == asked.texts
