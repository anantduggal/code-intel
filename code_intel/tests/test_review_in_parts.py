"""A large pull request is read in parts, side by side: each has its own files whole and their diff, and the names of all the rest. The model is a stand-in."""

from __future__ import annotations

import json
import re
import threading
from dataclasses import replace

import pytest

from code_intel.review import alone, flows
from code_intel.review import shares as share_out
from code_intel.review.engine import review
from code_intel.review.llm import diff_text, issues_prompt, unread_in
from code_intel.review.price import Use
from code_intel.review.shares import File, shares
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


def _asked(repo, says: str = "One more."):
    report, change = review(repo.path, "HEAD~1..HEAD", graphs=False), diff_text(repo.path, "HEAD~1", "HEAD")
    return alone.questions(repo.path, report, change, says, "gpt-6.2-sol"), report, change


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


def _numbered(repo, path: str) -> str:
    return "\n".join(f"{n} | {line}" for n, line in enumerate((repo.path / path).read_text().split("\n")[:-1], 1))


def test_each_part_has_the_diff_and_the_text_of_its_own_files_and_the_names_of_the_rest(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 1_400)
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
        yours = text.rpartition("\n## Your part\n")[2]
        assert "2 readers look at this change at the same time" in yours and ONE_POINT in yours
    assert "+two" in asked.in_one[0] and ONE_POINT not in asked.in_one[0]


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
    parts = [[piece.path for piece in part.pieces] for part in shares(files, room=len(says) + len(shows) + 60)]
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
    parts = [[piece.path for piece in part.pieces] for part in shares([_file(path, text) for path, text in texts.items()], room=280)]
    assert ["web/page.py", "core/price.py"] in parts, parts  # not with the file of its own folder, which everybody asks


def _file(path: str, text: str, altered: int = 1, *, is_shown: bool = True) -> File:
    lines = text.split("\n")[:-1]
    row = lines[altered - 1] if lines else ""
    return File(path, lines, lines, f"diff --git a/{path} b/{path}\n@@ -{altered} +{altered} @@\n-{row}\n+{row}\n", is_shown)


def test_a_file_longer_than_a_part_is_cut_between_its_functions_only():
    small = "".join(f"@seen\ndef small_{n}(a):\n    b = a + {n}\n\n    return b\n\n\n" for n in range(30))
    giant = "def giant(a):\n" + "".join(f"    a = a + {n}\n" for n in range(300)) + "    return a\n\n\n"
    text = f"import os\n\n\n{small}class Shop:\n    def open(self):\n        return 1\n\n    # it is late\n    def close(self):\n        return 2\n\n\n{giant}LAST = 1\n"
    file, late = _file("shop.py", text, altered=5), text.split("\n").index("        return 2") + 1
    file = replace(file, diff=f"{file.diff}@@ -{late} +{late} @@\n-        return 3\n+        return 2\n")
    parts = shares([file], room=1_000)
    pieces = sorted((piece for part in parts for piece in part.pieces), key=lambda piece: int(piece.lines.partition("-")[0]))
    rows = [row for piece in pieces for row in piece.code.split("\n")]
    assert rows == [f"{n} | {line}" for n, line in enumerate(text.split("\n")[:-1], 1)]  # each line once, with its own number
    assert len(pieces) > 5 and all(
        sum(map(len, (p.code for p in part.pieces))) <= 1_000 or "def giant" in part.pieces[0].code for part in parts
    )
    for piece in pieces:
        first, last, _of, many = re.split(r"-| ", piece.lines)
        assert piece.code.startswith(f"{first} | ") and piece.code.rpartition("\n")[2].startswith(f"{last} | ") and int(many) == len(rows)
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
    parts = {part.pieces[0].path: part.pieces for part in shares(files, {"made.py": "generated"}, room=320)}
    assert {first: [piece.path for piece in pieces] for first, pieces in parts.items()} == {
        "a/one.py": ["a/one.py", "a/README.md"],
        "core/price.py": ["core/price.py", "tests/test_price.py", "tests/test_long.py"],
    }
    long = parts["core/price.py"][-1]  # there is no room for it whole, and it has an owner
    assert long.code == "" and long.diff and long.functions == ("test_it",)
    assert shares(files[2:6]) == []  # no code is changed: nothing is shared out
    assert [len(part.pieces) for part in shares([_file("docs/build.py", shows), _file("docs/shop.html", "x\n")])] == [
        2
    ]  # code, wherever it stands


def test_a_file_that_is_too_large_to_be_shown_has_an_owner_and_so_has_one_that_is_gone():
    says, shows = LANGUAGES["py"]
    gone = File(
        "core/price.py",
        [],
        says.split("\n"),
        f"diff --git a/core/price.py b/core/price.py\n@@ -1,2 +0,0 @@\n-{says[:-1]}\n".replace("\n    ", "\n-    "),
        True,
    )
    files = [
        _file("web/large.py", shows + "# long\n" * 900, altered=5, is_shown=False),
        gone,
        _file("web/page.py", shows, altered=5),
        _file("x/y.py", "y = 1\n" * 40),
    ]
    parts = [[(piece.path, bool(piece.code), piece.functions) for piece in part.pieces] for part in shares(files, room=500)]
    [large] = [part for part in parts if ("web/large.py", False, ("page",)) in part]
    assert ("core/price.py", False, ("price_of",)) in large and ("web/page.py", True, ("page",)) in large  # who still asks for what is gone
    moved = [gone, _file("x/costs.py", says + "# long\n" * 20), _file("core/stock.py", "y = 1\n" * 10), _file("x/z.py", "z = 1\n" * 40)]
    assert ["core/price.py", "x/costs.py"] in [[piece.path for piece in part.pieces] for part in shares(moved, room=470)]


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


def test_what_of_a_cut_file_nobody_read_is_told_by_its_lines(git_repo, monkeypatch):
    repo = git_repo("shop")
    text = "".join(f"def part_{n}(a):\n    return a + {n}\n\n\n" for n in range(40))
    repo.write("long.py", text)
    repo.commit("a shop")
    repo.write("long.py", text.replace("return a + 1\n", "return a - 1\n"))
    repo.commit("less")
    monkeypatch.setattr(alone, "ROOM", 1_500)
    asked, _report, _change = _asked(repo)
    first, *others = asked.texts
    assert (
        "+    return a - 1\n" in first
        and f"\n## long.py, lines {asked.whole.lines[0, 'long.py']}, after the change\n1 | def part_0(a):\n" in first
    )
    assert "## What else" not in first  # the rest of the file is as it was
    assert others and all(alone.NOTHING in text and "\n- long.py, lines 1-" in text for text in others)
    problems, _notes = unread_in(asked.whole, [["{}", *(ValueError("no") for _ in others)]])
    told = [re.match(r"not read: long\.py lines (\d+)-(\d+) of 160 ", one) for one in problems]
    assert len(told) == len(others) and all(told) and told[-1] is not None and told[-1][2] == "160"


def test_the_same_fault_of_two_parts_is_one_and_two_faults_two_lines_apart_are_two(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 1_400)
    _questions, report, _change = _asked(shop)

    def answer(*rows: tuple[int, str]) -> str:
        return json.dumps({"issues": [{"path": "core/price.py", "line": line, "what": what} for line, what in rows]})

    both = [answer((5, "The price is wrong."), (3, "The tax is new.")), answer((5, "The price is wrong."), (5, "Nobody pays."))]
    found = [(one.line, one.what) for one in alone.issues(both, report, shop.path, "m")]
    assert sorted(found) == [(3, "The tax is new."), (5, "Nobody pays."), (5, "The price is wrong.")]


@pytest.mark.parametrize(
    "use", [Use("m"), Use("m", 9_000, output=400), Use("m", 30_000, output=9_000), Use("m", 90_000, 8_000, output=9_000)]
)
def test_parts_leave_the_second_step_what_one_question_would_have_left_it(shop, monkeypatch, use):
    def left(asked: alone.Questions, uses: list[Use]) -> flows.Limits:
        return flows.left_by(flows.First(Read(""), asked, [], uses, [], [], []))

    whole = left(_asked(shop)[0], [Use("m")])
    monkeypatch.setattr(alone, "ROOM", 800)
    asked, _report, _change = _asked(shop)
    assert len(asked.texts) == 4 and asked.in_one != asked.texts
    assert left(asked, [use] * len(asked.texts)) >= whole
    text = "x" * 200_000  # as one that costs more than the smallest review
    large = alone.Questions([text[:40_000]] * 6, in_one=[text])
    assert left(large, [use] * 6) >= left(alone.Questions([text], in_one=[text]), [Use("m")])


def test_a_review_in_parts_shows_what_all_of_them_found_and_is_incomplete_where_one_was_not_read(shop, monkeypatch):
    monkeypatch.setattr(alone, "ROOM", 1_400)
    asked, seen = _asked(shop)[0], list[str]()

    def ask(prompt: str, _model: str, **_how: object) -> str:
        seen.append(prompt)
        if prompt not in asked.texts:
            return '{"issues": [], "answers": []}'
        if "diff --git a/web/page.py" not in prompt:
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
