"""What ``context`` and ``callers`` of a review say of a name is whole and true, or says what is left out."""

from __future__ import annotations

import json
import re
import subprocess
import sys

import pytest

from code_intel.review import code_of, word_search
from code_intel.review.engine import review
from code_intel.review.graph_tools import impact
from code_intel.review.snapshot import tracked_at
from code_intel.tests.lines_shown import opened


@pytest.fixture
def index(git_repo):
    def of(files: dict[str, str]):
        repo = git_repo("shop")
        for path, text in files.items():
            repo.write(path, text)
        repo.commit("a shop")
        repo.write("other_file.py", "X = 1\n")
        repo.commit("one file more")
        return review(repo.path, "HEAD~1..HEAD").context.hix

    return of


def _parts(text: str) -> tuple[str, str]:
    linked, _, named = text.partition("\nIts name stands in ")
    return linked, named


def test_a_dotted_name_is_never_something_else_in_silence(index):
    ix = index(
        {
            "util.py": "def join(a, b):\n    return a + b\n\n\ndef loads(text):\n    return text\n",
            "order.py": "import json\n\n\nclass Order:\n    def size(self):\n        return json.loads('1')\n",
            "src/Order.ts": "export class OrderLine {\n  total() {\n    return 1;\n  }\n}\n\nexport class Order {\n  size() {\n    return 2;\n  }\n}\n",
        }
    )
    for asked, other in (("Order.join", "util.py:join:Function  (util.py:1)"), ("json.loads", "util.py:loads:Function  (util.py:5)")):
        for tool in (code_of.context, code_of.callers):
            said = tool(ix, asked)
            assert (
                said.startswith(f"No symbol named `{asked}`")
                and f"`{asked.split('.')[1]}` is defined as {other}: if that is what you mean, ask by its id." in said
            )
    assert code_of.context(ix, "Order.total").startswith("No symbol named `Order.total`")


def test_a_go_package_with_another_name_than_its_folder_is_the_one_that_its_file_says(index):
    store = "package store\n\ntype Store struct{}\n\nfunc (s *Store) Get() int { return 1 }\n\nfunc Open() *Store { return nil }\n"
    ix = index(
        {
            "go.mod": "module shop\n",
            "internal/chunkstore/a.go": store,
            "internal/cache/b.go": "package cache\n\nfunc Close() int { return 1 }\n",
        }
    )
    assert code_of.context(ix, "store.Open").startswith("internal/chunkstore/a.go:Open:Function  (internal/chunkstore/a.go:7), the code at")
    assert code_of.context(ix, "store.Store.Get").startswith("internal/chunkstore/a.go:Store.Get:Method")
    assert code_of.context(ix, "store.Close").startswith("No symbol named `store.Close`")


def test_an_id_with_a_space_in_its_path_is_an_id(index):
    ix = index({"My App/cart.py": "def total(items):\n    return sum(items)\n"})
    for asked in ("My App/cart.py:total:Function", "My App/cart.py:total", "total of the cart"):
        assert "    2 |     return sum(items)" in code_of.context(ix, asked), asked
    assert code_of.context(ix, "My App/cart.py:2") == "The lines at My App/cart.py:2-2\n    2 |     return sum(items)"
    said = code_of.context(ix, "My App/cart.py:1-1")  # the function goes on behind them, and the rest is short
    assert (
        said == "The lines at My App/cart.py:1-2, of total, lines 1-2 in all\n    1 | def total(items):\n    2 |     return sum(items)"
    ), said


def test_lines_that_are_asked_for_say_where_what_they_use_is_defined(index):
    """A model was given such lines bare, took a function for the one that is written with another capital, and called the change broken."""
    files = {
        "models/access.py": "def level(user):\n    return 1\n",
        "models/rights.py": "from models.access import level\n\n\ndef Level(user):\n    return level(user)\n",
        "web.py": "from models import rights\n\n\ndef show(user):\n    return rights.Level(user) and rights.Level(user)\n\n\ndef page(user):\n    return show(user)\n",
    }
    ix = index(files)
    said = code_of.context(ix, "web.py:5-5")
    assert said.split("\n\n")[1] == "WHERE WHAT THEY USE IS DEFINED, by the graph:\n  models/rights.py  Level :4 (line 5)"
    assert opened(said, set(files)) == {"web.py": {5}}  # a place that is only named was not seen
    assert "DEFINED" not in code_of.context(ix, "web.py:1") and "show" not in code_of.context(ix, "web.py:4-9").split("\n\n")[-1]


def test_a_line_that_has_a_link_is_not_said_to_have_none(index):
    ix = index(
        {
            "cart.py": "class Cart:\n    def weigh(self):\n        return 1\n\n\nclass Big(Cart):\n    pass\n\n\ndef total(items):\n    return sum(items)\n",
            "pay.py": "from cart import (\n    Cart,\n    total,\n)\n\n\ndef pay(cart: Cart):\n    return total([cart])\n",
            "run.py": "from cart import Cart\n\n\ndef weighed(run, bill, cart: Cart):\n    return run(Cart.weigh, bill) + cart.weigh()\n",
            "boot.ts": "import { Repo } from './repo';\n\nexport async function boot(repo: Repo) { return repo.save(3) }\n",
            "repo.ts": "export class Repo {\n  save(x: number) {\n    return x;\n  }\n}\n",
        }
    )
    linked, named = _parts(code_of.callers(ix, "Cart"))
    assert "cart.py:Big:Class  (cart.py:6)  extends it\n    6 | class Big(Cart):" in linked and "    7 | def pay(cart: Cart):" in linked, (
        linked
    )
    assert "class Big" not in named and "    Cart," not in named, named
    assert "pay.py:3" not in code_of.callers(ix, "total")
    assert "boot.ts:boot:Function  (boot.ts:3)\n    3 | export async function boot" in code_of.callers(ix, "Repo.save")
    linked, named = _parts(code_of.callers(ix, "Cart.weigh"))
    assert linked.count("    5 |     return run(Cart.weigh, bill) + cart.weigh()") == 1 and "run.py" not in named, linked


def test_a_call_that_only_may_be_one_is_told_beside_a_sure_use(index):
    ix = index(
        {
            "cart.py": "class Cart:\n    def weigh(self):\n        return 1\n\n    def total(self):\n        return 2\n",
            "pay.py": "from cart import Cart\n\n\ndef pay(run, bill):\n    a = run(Cart.weigh, bill)\n    return a + bill.weigh() + bill.total()\n",
        }
    )
    linked, named = _parts(code_of.callers(ix, "Cart.weigh"))
    assert ": 0 callers, 1 that use it otherwise, 1 that may call it\n" in linked and not named, (linked, named)
    assert (
        linked.index("    5 |     a = run(Cart.weigh, bill)")
        < linked.index("may call it: nothing says")
        < linked.index("    6 |     return a + bill.weigh()")
    )


def test_the_whole_code_has_its_decorators_and_its_long_lines(index):
    long = "x" * 300
    ix = index(
        {
            "app.py": f"def route(path):\n    return lambda f: f\n\n\n@route('/cart')\ndef cart():\n    return '{long}' + tail()\n\n\ndef tail():\n    return ''\n"
        }
    )
    text = code_of.context(ix, "cart")
    assert "the code at app.py:5-7\n    5 | @route('/cart')\n    6 | def cart():" in text and f"{long}' + tail()" in text, text
    ix.snap._lines["app.py"] = [*ix.snap.lines("app.py")[:6], "    return '" + "x" * 5_000 + "'", *ix.snap.lines("app.py")[7:]]
    assert "… 4,013 more characters of this line".replace(",", "") in code_of.context(ix, "cart")


def test_a_value_is_whole_or_says_how_to_get_its_rest(index):
    rows = "".join(f"        {n},\n" for n in range(200))
    ix = index(
        {
            "data.py": f"def f():\n    ROWS = [\n{rows}    ]\n    query_text = '''\nselect 1\nfrom t\n'''\n    LIMIT = 3\n    return ROWS, query_text, LIMIT\n"
        }
    )
    text = code_of.context(ix, "ROWS")
    assert (
        "It is given its value at data.py:2-81\n    2 |     ROWS = [" in text and '… 122 more lines: ask context("data.py:82-203")' in text
    ), text
    assert "  205 | select 1\n  206 | from t\n  207 | '''\n" in code_of.context(ix, "query_text")
    assert "  208 |     LIMIT = 3\n`LIMIT` stands in 2 lines" in code_of.context(ix, "LIMIT")


def test_the_users_that_do_not_fit_are_counted_by_file(index):
    many = "".join(f"\n\ndef use_{n}():\n    return total({n})\n" for n in range(100))
    ix = index(
        {"cart.py": "def total(x):\n    return x\n", "a.py": f"from cart import total\n{many}", "b.py": f"from cart import total\n{many}"}
    )
    text = code_of.callers(ix, "total")
    assert ": 200 callers\n" in text and "\n... 120 more, by file: b.py (100), a.py (20). search(" in text, text[-300:]


def test_only_the_lines_that_are_shown_are_looked_up_in_the_graph(index, monkeypatch):
    """A pattern can match nearly every line of a project."""
    ix = index(
        {"a.py": "def f():\n" + "    total = 1\n" * 3_000, "tests/test_a.py": "total = 2\n" * 9, "b.py": "def total():\n    return 1\n"}
    )
    looked: list[int] = []
    real = code_of._inside
    monkeypatch.setattr(code_of, "_inside", lambda ix, path, line: looked.append(line) or real(ix, path, line))
    text = code_of.search(ix, "total")
    assert text.startswith("3010 lines match, in 3 files: a.py (3000), b.py (1), tests/test_a.py (9)\n  (a.py:2)  total = 1   [in f]\n")
    assert "  (b.py:1)  def total():" in text and "  (tests/test_a.py:1)" in text and text.endswith("name a folder, or narrow the pattern")
    assert len(looked) == 30  # 20 of the one file that has nearly all, and every line of the others
    looked.clear()
    named = code_of.callers(ix, "b.py:total")
    assert "Its name stands in 3009 more lines" in named and named.endswith(
        "more lines in these files: search(the name, a file) shows them"
    )
    assert len(looked) == 19


def test_a_question_in_plain_words_reads_each_path_once(index, monkeypatch):
    """A file can hold hundreds of functions, and a project thousands of files."""
    ix = index(
        {"shop/orders.py": "".join(f"def step_{n}():\n    return {n}\n\n\n" for n in range(200)) + "def cancel_order():\n    return 0\n"}
    )
    read: list[str] = []
    real = code_of.words
    monkeypatch.setattr(code_of, "words", lambda text: read.append(text) or real(text))
    text = code_of.context(ix, "where is an order cancelled")
    first = text.split("\n")[1]
    assert first.startswith("  shop/orders.py:cancel_order:Function"), text[:300]
    assert read.count("shop/orders.py") == 1


def test_the_relay_that_codex_starts_loads_no_graph():
    """It starts anew for each answer of the model and only hands questions on."""
    code = "import sys, json, code_intel.review.graph_tools; print(json.dumps(sorted(m for m in sys.modules if m.startswith(('code_intel', 'pipeline', 'search')))))"
    loaded = json.loads(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60).stdout)
    assert not {"code_intel.review.checks", "code_intel.review.names", "code_intel.mcp.resolve", "code_intel.graph"} & set(loaded), loaded


@pytest.mark.parametrize(
    ("files", "asked"),
    [
        (
            {"till.py": "class Till:\n    def close(self):\n        return 1\n\n\ndef shut(till: Till):\n    return till.close()\n"},
            ["Till.close", "till.shut"],
        ),
        ({"till.ts": "export class Till {\n  close() {\n    return 1;\n  }\n}\n"}, ["Till.close"]),
        (
            {
                "go.mod": "module shop\n",
                "till/till.go": "package till\n\ntype Till struct{}\n\nfunc (t *Till) Close() int { return 1 }\n\nfunc Shut() int { return 2 }\n",
            },
            ["Till.Close", "till.Shut"],
        ),
    ],
    ids=["python", "typescript", "go"],
)
def test_an_answer_does_not_deny_the_name_that_it_answers(index, files, asked):
    ix = index(files)
    for name in asked:
        for tool in (code_of.context, code_of.callers, impact):
            said = tool(ix, name)
            assert name.rpartition(".")[2] in said.partition("\n")[0] and "No symbol named" not in said, said


def test_what_the_user_hides_from_git_does_not_end_the_questions_about_open_edits(git_repo):
    """The copy that the graph was built from is gone when the review has ended; the questions come after that."""
    repo = git_repo("shop")
    repo.write("cart.py", "def total(items):\n    return sum(items)\n")
    repo.write("pay.py", "from cart import total\n\n\ndef pay(items):\n    return total(items)  # as git has it\n")
    repo.commit("a shop")
    repo.git("update-index", "--skip-worktree", "pay.py")
    repo.write("pay.py", "from cart import total\n\n\ndef pay(items):\n    return total(items)  # mine alone\n")
    repo.write("cart.py", "def total(items):\n    return 2 * sum(items)\n")
    ix = review(repo.path, None).context.hix
    assert not ix.snap.root.exists()
    for said in (code_of.callers(ix, "total"), code_of.search(ix, "as git"), code_of.context(ix, "a word that is no symbol")):
        assert "mine alone" not in said
    assert "    5 |     return total(items)  # as git has it" in code_of.callers(ix, "total")
    assert (
        "(pay.py:5)  return total(items)  # as git has it" in code_of.search(ix, "as git")
        and code_of.search(ix, "mine alone") == "Nothing matches."
    )


def test_a_name_that_several_files_have_is_a_question_back(index):
    ix = index({"a/utils.py": "A = 1\n", "b/utils.py": "B = 1\n"})
    for asked in ("utils.py", "utils.py:1"):
        assert code_of.context(ix, asked) == "2 files are called utils.py; ask again with one of them:\na/utils.py\nb/utils.py"
    assert "1 | B = 1" in code_of.context(ix, "b/utils.py:1")


def test_search_shows_the_place_in_a_long_line_and_says_what_it_leaves_out(index):
    ix = index({"min.js": f"var a = 1;{'x();' * 700}hiddenCall();{'y();' * 700}\n", "menu.py": "NAME = 'café'\nOTHER = 'cafe'\n"})
    said = code_of.search(ix, r"hidden\w+")
    assert "hiddenCall();" in said and "(2750 more characters) … " in said and " more characters)" in said.rpartition("…")[2], said
    assert code_of.search(ix, "x", "nowhere") == "No file of the project is at 'nowhere'."
    assert "(menu.py:1)  NAME = 'café'" in code_of.search(ix, "caf.'", "*.py")
    assert code_of.search(ix, "caf[é]").startswith("1 lines match, in 1 files: menu.py (1)\n  (menu.py:1)")
    assert code_of.search(ix, "").startswith("Give a pattern")
    assert code_of.search(ix, r"^(?!.*cafe)").startswith("3 lines match, in 3 files")  # it matches an empty line, too, and is of use
    assert "hiddenCall();" in code_of.search(ix, "hidden[[:alpha:]]+") and "hiddenCall();" in code_of.context(ix, "hiddenCall")


def test_a_member_of_self_is_each_that_has_its_name(index):
    ix = index(
        {
            "stack.py": "class Stack:\n    def pop(self):\n        return self.pop\n",
            "text.py": "def join(a, b):\n    return a + b\n",
            "none.py": "class Nothing:\n    def pop(self):\n        return None\n\n    def last(self):\n        return 1\n",
        }
    )
    said = code_of.context(ix, "self.pop")
    assert said.startswith("`self.pop` names 2 symbols; ask again with one id:") and "Stack.pop" in said and "Nothing.pop" in said, said
    assert code_of.context(ix, "self.last").startswith("none.py:Nothing.last:Method")
    assert code_of.context(ix, "self.join").startswith("No symbol named `self.join`")  # a function of a module is no member


@pytest.mark.parametrize(
    ("files", "build"),
    [
        (
            {
                "steps.py": "def first(world):\n    return 1\n\n\ndef second(world):\n    return 2\n",
                "app.py": "from steps import first, second\n\n\ndef build(app):\n    app.add((first, second))\n",
            },
            "app.py:build:Function  (app.py:4)",
        ),
        (
            {
                "steps.ts": "export function first() {\n  return 1;\n}\n\nexport function second() {\n  return 2;\n}\n",
                "app.ts": 'import { first, second } from "./steps";\n\nexport function build(app: any) {\n  app.add([first, second]);\n}\n',
            },
            "app.ts:build:Function  (app.ts:3)",
        ),
    ],
    ids=["python", "typescript"],
)
def test_who_hands_a_function_over_in_a_list_is_named_with_the_line(index, files, build):
    ix = index(files)
    said = code_of.callers(ix, "second")
    assert "0 callers, 1 that use it otherwise" in said and f"{build}  hands it on" in said and "first, second" in said, said
    assert f"1  {build}" in impact(ix, "second") and f"used by {build}: app.add(" in code_of.context(ix, "second")


def test_only_git_reads_the_pattern_of_a_search(index, monkeypatch):
    """git ends a pattern that does not come to an end; Python's would go on for minutes in a line like this, and no thread beside it."""
    ix = index({"key.js": f"var a='{'0123456789abcdef' * 6_000}';b = secret;\n"})
    pattern, compiled = r"\w+\s*=\s*secret", re.compile

    def only_ours(text, *flags):
        assert pattern not in str(text), "Python was given the pattern"
        return compiled(text, *flags)

    monkeypatch.setattr(re, "compile", only_ours)
    assert "b = secret;" in code_of.search(ix, pattern)


def test_a_pattern_of_which_too_much_is_found_gets_the_files(index, monkeypatch):
    monkeypatch.setattr(code_of, "_MOST_MATCHES", 5)
    ix = index({"a.py": "x = 1\n" * 4, "test_b.py": "x = 1\n" * 9})
    assert code_of.search(ix, "x = 1") == "13 lines match, in 2 files: too many to show, narrow the pattern: a.py (4), test_b.py (9)"


def test_a_folder_is_said_in_every_way_that_people_say_it(index):
    ix = index({"cart.py": "total = 1\n", "src/pay.py": "total = 2\n", "src/deep/tax.py": "total = 3\n"})
    for path, files in ((".", 3), ("./", 3), ("./src", 2), ("src/", 2), ("**/*.py", 3), ("src/**/*.py", 2), ("./cart.py", 1), ("*.py", 3)):
        assert f"in {files} files" in code_of.search(ix, "total", path), path
    assert code_of.search(ix, "nowhere", "*.py") == "Nothing matches in *.py."
    for path in ("*.go", "lib"):
        assert code_of.search(ix, "total", path) == f"No file of the project is at {path!r}."


@pytest.mark.parametrize("path", ["app/[post-id]/*.tsx", "app/[z-a].tsx", "{,}/{,}"])
def test_a_path_that_can_mean_nothing_means_no_file(index, path):
    ix = index({"app/page.tsx": "total = 1\n"})
    assert code_of.search(ix, "total", path) == f"No file of the project is at {path!r}."


@pytest.mark.parametrize(
    ("path", "files"), [("*_" * 10 + "*.py", 1), ("*_" * 10 + "*.go", 0), ("**/" * 6 + "x.ts", 1), ("**/" * 6 + "y.ts", 0)]
)
def test_a_path_of_many_stars_is_answered(index, path, files):
    """A search that tries each way to share a long name out among the stars does not end."""
    ix = index({f"{'_' * 240}.py": "total = 1\n", f"{'a/' * 200}x.ts": "total = 2\n"})
    said = code_of.search(ix, "total", path)
    assert said.startswith("1 lines match, in 1 files") if files else said == f"No file of the project is at {path!r}.", said


@pytest.mark.parametrize("path", ["src", "src/*.py", "pay.py"])
def test_a_file_that_is_too_much_for_git_does_not_end_the_search_elsewhere(index, monkeypatch, path):
    asked, real = [], word_search.git
    monkeypatch.setattr(word_search, "git", lambda folder, *args, **kw: asked.append(args) or real(folder, *args, **kw))
    ix = index({"src/pay.py": "routed = 1\n", "long.txt": f"{'a' * 26}! aab\n"})  # "match limit exceeded", says a git with Perl's patterns
    asked.clear()
    said, _, besides = code_of.search(ix, "(a+)+b|routed", path).rpartition("\n")
    assert said == "1 lines match, in 1 files: src/pay.py (1)\n  (src/pay.py:1)  routed = 1" and "nobody has looked there" in besides
    assert {args[args.index("--") + 1 :] for args in asked if "--" in args} == {(":(glob)src/pay.py",), ()}, (
        "the rest is asked for by itself"
    )


def test_what_a_file_or_folder_is_called_is_no_pattern(index):
    names = [
        "lit{a,b}/r.py",
        "lita/r.py",
        "app/[id]/p.tsx",
        "app/i/p.tsx",
        "back\\slash.py",
        "caf\u00e9/r.py",
        "w*/r.py",
        "wide/r.py",
    ]
    ix = index(dict.fromkeys(names, "total = 1\n"))
    for path, files in {
        "lit{a,b}/*.py": ["lit{a,b}/r.py"],
        "lit{a,c}/*.py": ["lita/r.py"],
        "app/[id]/*.tsx": ["app/[id]/p.tsx"],
        "app/[id]*": ["app/[id]/p.tsx"],
        "app/[ij]": ["app/i/p.tsx"],
        "app/[^j]/*": ["app/i/p.tsx"],
        "back\\*": ["back\\slash.py"],
        "caf\u00e9/*.py": ["caf\u00e9/r.py"],
        "w*/*.py": ["w*/r.py"],
        "app/**.tsx": ["app/[id]/p.tsx", "app/i/p.tsx"],
        "{lita,wide/}/*.{py, go}": ["lita/r.py", "wide/r.py"],
    }.items():
        said = code_of.search(ix, "total", path).partition("\n")[0]
        assert said == f"{len(files)} lines match, in {len(files)} files: {', '.join(f'{file} (1)' for file in files)}", path


def test_a_name_that_git_holds_in_other_bytes_is_found_by_its_folder(index):
    ix = index({"src/pay.py": "total = 1\n"})
    folder = ix.snap.repo
    held = subprocess.run(["git", "rev-parse", "HEAD:src/pay.py"], cwd=folder, capture_output=True, check=True).stdout.strip()
    # in latin-1, and with the accent apart from its letter; not every disk takes such names, so only git gets them
    rows = b"".join(b"100644 " + held + b"\tsrc/" + name + b"\n" for name in (b"caf\xe9.py", "cafe\u0301.py".encode()))
    subprocess.run(["git", "update-index", "--add", "--index-info"], cwd=folder, input=rows, check=True)
    tree = subprocess.run(["git", "write-tree"], cwd=folder, capture_output=True, text=True, check=True).stdout.strip()
    ix.snap.sha, ix.snap.files = tree, tracked_at(folder, tree)
    assert "in 3 files: src/cafe\u0301.py (1), src/caf\ufffd.py (1), src/pay.py (1)" in code_of.search(ix, "total", "src/*.py")


def test_a_value_in_a_file_that_nothing_but_the_search_can_read_is_named_with_its_line(index):
    """The search finds it by git's own bytes, and no path of ours leads there. The question ended with an IndexError, and the review with it."""
    ix = index({"limits.toml": "LIMIT_OF_ALL = 1\n"})
    folder = ix.snap.repo
    held = subprocess.run(["git", "rev-parse", "HEAD:limits.toml"], cwd=folder, capture_output=True, check=True).stdout.strip()
    rows = b"0 " + b"0" * 40 + b"\tlimits.toml\n" + b"100644 " + held + b"\tcaf\xe9.toml\n"
    subprocess.run(["git", "update-index", "--add", "--index-info"], cwd=folder, input=rows, check=True)
    ix.snap.sha = subprocess.run(["git", "write-tree"], cwd=folder, capture_output=True, text=True, check=True).stdout.strip()
    text = code_of.context(ix, "LIMIT_OF_ALL")
    assert "(caf\ufffd.toml:1)  LIMIT_OF_ALL = 1" in text and "It is given its value" not in text, text


def test_a_value_in_a_file_that_the_releases_leave_out_is_shown(index):
    ix = index({".gitattributes": "tools export-ignore\n", "tools/limits.toml": "LIMIT_OF_ALL = 5\n", "pay.py": "x = 1\n"})
    assert "It is given its value at tools/limits.toml:1-1\n    1 | LIMIT_OF_ALL = 5" in code_of.context(ix, "LIMIT_OF_ALL")


def test_braces_that_stand_for_too_many_paths_are_said_to_be_ours(index):
    said = code_of.search(index({"a/b.py": "total = 1\n"}), "total", "{a,b}" * 13)
    assert said == "The braces of this path stand for more than 100 paths: name fewer."


def test_a_name_that_an_import_has_too_is_one_name(index):
    ix = index({"clock.py": "def time():\n    return 1\n", "use.py": "import time\n\n\ndef use():\n    return time.time()\n"})
    said = code_of.context(ix, "time")
    assert said.startswith("clock.py:time:Function") and "names 2 symbols" not in said, said


def test_who_asks_callers_of_a_file_hears_that_it_is_one(index):
    ix = index({"a/utils.py": "A = 1\n", "b/utils.py": "B = 1\n"})
    for tool in (code_of.callers, impact):
        assert tool(ix, "utils.py").startswith("`utils.py` is a file, and no function or class") and "a/utils.py, b/utils.py" in tool(
            ix, "utils.py"
        )


def test_a_file_that_git_takes_for_text_can_have_a_zero_byte(index):
    """git looks into the first 8,000 bytes alone; what comes behind the zero is a part of the line."""
    text = "plain text\n" * 900
    ix = index(
        {
            "logo.ai": f"{text}needle one\0 and more\nneedle two\n",
            "z.py": "NEEDLE = 'needle'\n",
            "wide.ai": f"{text}hay \0{'y' * 200_000}\n",
        }
    )
    said = code_of.search(ix, "needle")
    assert said.startswith("3 lines match, in 2 files: logo.ai (2), z.py (1)\n") and "(logo.ai:902)  needle two" in said, said
    assert code_of.search(ix, "hay").startswith("1 lines match, in 1 files: wide.ai (1)")
    assert "files" in code_of.search(ix, r"\w+") and code_of.search(ix, "[A-Z]{3}", "z.py").startswith("1 lines match")

    assert code_of.search(ix, "nowhere", "*.py") == "Nothing matches in *.py.\nNowhere else in the project."
    for path in ("*.go", "lib"):
        assert code_of.search(ix, "total", path) == f"No file of the project is at {path!r}."


def test_a_long_line_is_shown_around_the_name_and_not_around_a_longer_one(index):
    ix = index({"cart.ts": "export function total() {\n  return 1;\n}\n", "min.txt": f"var subtotal=1;{'x();' * 300}total(9)\n"})
    assert "total(9)" in code_of.callers(ix, "total"), code_of.callers(ix, "total")


def test_a_function_inside_of_a_function_is_no_member(index):
    ix = index({"a.py": "def outer():\n    def nested():\n        return 1\n\n    return nested()\n"})
    assert code_of.context(ix, "self.nested").startswith("No symbol named `self.nested`")


def test_a_search_in_one_folder_says_where_else_the_name_stands(index):
    """The agent looked five times for the name that broke, each time in a folder that it had guessed, and read "nothing matches"."""
    files = {
        "core/meta.ts": "export const Host = makeParam('Host');\n",
        "core/meta.spec.ts": "makeParam('A');\n",
        "aio/docs.js": "// finds them by the call\nconst CALL = /makeParam/;\n",
    }
    ix = index(files | {f"locales/{n}.ts": "export const day = 1;\n" for n in range(30)})
    assert code_of.search(ix, "makeParam", "locales") == (
        "Nothing matches in locales.\nAlso outside of it: aio/docs.js:2, core/meta.ts:1, core/meta.spec.ts:1"
    )
    said = code_of.search(ix, "makeParam", "core/meta.ts")
    assert said.startswith("1 lines match") and said.endswith("\nAlso outside of it: aio/docs.js:2, core/meta.spec.ts:1")
    assert code_of.search(ix, "const", "core").endswith("\nAlso in 31 files outside of it, the loneliest first: aio/docs.js, locales/ (30)")
    assert "outside" not in code_of.search(ix, "makeParam")
