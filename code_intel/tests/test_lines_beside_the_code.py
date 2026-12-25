"""`impact` names a line of settings, a script or a page where it may use the symbol, and says nothing of one that only has the word."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.skills import beside
from code_intel.skills.beside import Home, by_form
from code_intel.skills.source import Match
from code_intel.tests.differential import Repo, build

FILES = {
    "lib.py": "".join(
        f"def {name}(x=1):\n    return x\n\n\n"
        for name in ("set", "run", "test", "title", "duty", "tax", "add_item", "sweep", "nightly", "often", "push", "settle")
    )
    + "class Cart:\n    rate: int = 3\n",
    "shop.ts": "export class Shop {\n  addItem() {\n    return 1\n  }\n}\n",
    "stock.go": "package shop\n\nfunc fill() int { return 1 }\n\nfunc Empty() int { return 2 }\n",
    **{f"bin/{n}.sh": "#!/bin/sh\nset -e\n" for n in range(5)},
    ".github/workflows/ci.yml": "on: [pull_request]\njobs:\n  test:\n    steps:\n      - run: ruff check\n      - run: |\n          set -x\n",
    "Makefile": "test:\n\tpytest -q\n",
    "locales/en.json": '{\n  "title": "The title of the shop",\n  "cart.title": "Your cart"\n}\n',
    "hooks.toml": '[hooks]\nbefore = "lib:duty"\n',
    "job.sh": "python -c 'import lib; lib.tax(3)'\n",
    "events.yml": "on_pay: add_item\nschema:\n  $ref: '#/$defs/Cart'\n",
    "page.html": '<button (click)="addItem()">fill</button>\n{{ Empty }}\n',
    "crontab.txt": "0 3 * * * python -c 'import lib; lib.sweep()'\n",
    "notes.txt": "We sweep and test each night.\n",
    "prices.json": '{"rate": 4}\n',
    "pyproject.toml": '[project.scripts]\nnightly = "lib:nightly"\n',
    "all.sh": "nightly --all\n",
    "tasks.py": "import nox\n\n\n@nox.session\ndef lint(session):\n    return 1\n\n\ndef ship(c):\n    return 2\n",
    "ci.yml": "steps:\n  - name: nothing\n  - run: nox -s lint\n",
    "Makefile.ship": "ship:\n\tfab ship\n",
    "order.xml": '<form>\n  <button name="settle" type="object"/>\n  <hook>settle</hook>\n  <p>We settle each night.</p>\n</form>\n',
    **{f"steps/{n}.yml": "name: step\ndoes: often\n" for n in range(60)},
    "flow.go.s": "// fill the shelf\nTEXT ·fill(SB), $0-8 // and fill it\n",
    "go.mod": "module shop\n\ngo 1.22\n",
    "shelf.go": (
        "package shop\n\ntype Shelf struct{}\n\nfunc (s Shelf) sort() bool { return true }\n\nfunc (s Shelf) Pay() {}\n\nfunc (s Shelf) open() {}\n\n"
        'var Addresses = []string{\n\t"example.com/kit/sort",\n\t"/shop.Shelf/Pay",\n\t"shop.Shelf.open",\n}\n'
    ),
}


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Repo(tmp_path_factory.mktemp("beside") / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("all")
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
    return repo.path


def _asked(project: Path, symbol: str, *options: str) -> str:
    db = str(project / ".code-intel/graph.db")
    result = CliRunner().invoke(cli, ["impact", symbol, "--db", db, "--repo", str(project), *options], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize(
    ("symbol", "lines", "only_the_word"),
    [
        ("lib.py:set:Function", [], 6),
        ("lib.py:run:Function", [], 3),
        ("lib.py:test:Function", [], 2),
        ("lib.py:title:Function", [], 2),
        ("lib.py:push:Function", [], 0),
        ("stock.go:fill:Function", [["flow.go.s", 2]], 2),
        ("lib.py:duty:Function", [["hooks.toml", 2]], 0),
        ("lib.py:tax:Function", [["job.sh", 1]], 0),
        ("lib.py:add_item:Function", [["events.yml", 1]], 0),
        ("lib.py:Cart:Class", [["events.yml", 3]], 0),
        ("shop.ts:Shop.addItem:Method", [["page.html", 1]], 0),
        ("stock.go:Empty:Function", [["page.html", 2]], 0),
        ("lib.py:sweep:Function", [["crontab.txt", 1]], 0),
        ("lib.py:Cart.rate:Field", [["prices.json", 1]], 0),
        ("lib.py:nightly:Function", [["all.sh", 1], ["pyproject.toml", 2]], 0),
        ("lib.py:settle:Function", [["order.xml", 2], ["order.xml", 3]], 1),
        ("tasks.py:lint:Function", [["ci.yml", 3]], 0),
        ("tasks.py:ship:Function", [["Makefile.ship", 2]], 1),
    ],
)
def test_a_line_is_named_where_it_may_use_the_symbol(project: Path, symbol: str, lines: list[list[str | int]], only_the_word: int) -> None:
    """And where it only has the word, the answer says so with the number and the command that lists the lines: no line goes in silence."""
    data, name = json.loads(_asked(project, symbol, "--json")), symbol.split(":")[1].split(".")[-1]
    assert data["lines_beside_the_code"] == ({name: lines} if lines else {})
    assert data["only_have_its_name"] == ({name: only_the_word} if only_the_word else {})
    assert data["whole"] == (not lines)
    said = " ".join(_asked(project, symbol).split())
    assert ("in settings, scripts or pages name" in said) == bool(lines) and "set -e" not in said
    assert ("no other line of code, settings or scripts names one of these" in said) == (not lines and not only_the_word)
    many, command = f"{only_the_word} more line{'s' if only_the_word > 1 else ''}", f"code-intel sites --name {name} --beside"
    assert (f"Before you rename or delete `{name}`: {many} in settings and scripts" in said and command in said) == bool(only_the_word)
    listed = CliRunner().invoke(
        cli, ["sites", "--name", name, "--beside", "--db", str(project / ".code-intel/graph.db"), "--repo", str(project)]
    )
    assert listed.exit_code == 0 and all(f"{path}:{line} | " in listed.stdout for path, line in lines if not str(path).endswith(".txt"))
    assert len(listed.stdout.splitlines()) >= only_the_word


@pytest.mark.parametrize(
    ("symbol", "lines"),
    [
        ("shelf.go:Shelf.sort:Method", {}),  # the address of a package: what Go tells or finds of it has a dot before the name
        ("shelf.go:Shelf.Pay:Method", {"Pay": [["shelf.go", 13]]}),  # as gRPC asks for a method
        ("shelf.go:Shelf.open:Method", {"open": [["shelf.go", 14]]}),  # as a stack has it
    ],
)
def test_a_text_of_go_that_ends_in_the_name(project: Path, symbol: str, lines: dict[str, list[list[str | int]]]) -> None:
    data = json.loads(_asked(project, symbol, "--json"))
    assert (data["lines_without_a_link"], data["whole"]) == (lines, not lines)


def test_many_lines_of_one_name_are_told_as_a_few_and_a_number(project: Path) -> None:
    said = " ".join(_asked(project, "lib.py:often:Function").split())  # a terminal breaks the long line
    told = re.search(
        r"60 lines in settings, scripts or pages name one of these, and only reading tells whether it is meant: - `often`: "
        r"((?:steps/\d+\.yml: 2; )+)and (\d+) more lines in \2 files",
        said,
    )
    assert told and told[1].count(";") + int(told[2]) == 60 and "Whole" not in said, said


@pytest.mark.parametrize(
    ("path", "text", "uses"),
    [
        ("a.yml", "handler: pay", True),
        ("a.yml", "handlers: [log, pay]", True),
        ("a.yml", "  - pay", True),
        ("a.yml", "  - 'pay'  # each night", True),
        ("a.json", '  "pay",', True),
        ("a.json", '{"does":"pay"}', True),
        ("a.toml", "does = 'pay'", True),
        ("Makefile", "TARGET := pay", True),
        ("a.toml", 'does = "shop.till:pay"', True),
        ("a.yml", "app: till:pay", True),
        ("a.sh", "python -m till pay", True),
        ("a.toml", 'does = "other:pay"', False),
        ("a.yml", "pay: 3", False),
        ("a.json", '  "pay": {', False),
        ("a.toml", "[pay]", False),
        ("a.toml", "[shop.pay]", False),
        ("a.sh", "pay=3", False),
        ("a.sh", "pay --now", False),
        ("a.sh", "cd till && pay --now", False),
        ("a.sh", "cat till/pay/one", False),
        ("a.sh", "echo we pay today", True),  # by its form an argument of a command
        ("a.yml", "text: when you pay at the till", False),
        ("a.kt", "val x = pay(3)", True),
        ("a.ipynb", '    "pay(3)\\n",', True),
        ("a.xml", '<button name="pay" type="object"/>', True),
        ("a.xml", "<view onClick='pay'>", True),
        ("a.xml", '    onClick="pay" />', True),
        ("a.xml", "<hook>pay</hook>", True),
        ("a.xml", '    kind="object">pay</hook>', True),
        ("a.xml", "  <hook> pay", True),
        ("a.xml", "  pay</hook>", True),
        ("a.xml", "    pay", True),
        ("setup.cfg", "    pay", True),
        ("a.sh", "  pay", False),
        ("Makefile", "\tpay", False),
        ("a.yml", "          pay", False),
        ("a.xml", "<p>the pay is high</p>", False),
        ("a.xml", '<pay kind="3"/>', False),
        ("a.xml", '<cart pay="3">', False),
        ("a.sh", "echo done > pay", False),
        ("a.sh", 'HOOK="pay" ./run.sh', True),
        ("a.xml", '<field name="code">model.pay()</field>', True),
        ("a.yml", "on_click: pay(3)", True),
        ("a.sh", "pay() {", False),
        ("a.cmake", "pay(X 3)", False),
        ("a.S", "# define TRAP call pay", True),
        ("a.S", "# we pay here", False),
        # who runs a function by its name from a script, a workflow, a crontab or the settings
        ("ci.yml", "      - run: nox -s pay", True),
        ("ci.yml", "          nox --session=pay --no-venv", True),
        ("ci.yml", "      - run: invoke pay", True),
        ("ci.yml", "      - run: cargo test pay", True),
        ("deploy/crontab", "0 3 * * * storectl pay", True),
        ("Makefile", "\tfab pay", True),
        ("a.sh", "pytest -k pay", True),
        ("a.sh", 'bash -c "gulp pay"', True),
        ("package.json", '    "build": "gulp pay",', True),
        ("package.json", '    "check": "tsc && invoke pay --strict"', True),
        ("tox.ini", "commands = invoke pay", True),
        ("a.ini", "hooks = pay tax", True),
        ("a.new", "model pay {", True),  # a form that nobody told us of
        # what is something else by its form
        ("ci.yml", "      - name: Set up pay", False),
        ("ci.yml", "      - name: Install and pay", False),
        ("ci.yml", "    # we pay later", False),
        ("a.toml", 'version = "1"  # pay it later', False),
        ("a.sh", 'echo "Run this and pay."', False),
        ("a.json", '  "hint": "you can pay at the till",', False),
        ("ci.yml", "      - uses: shop/pay@v4", False),
        ("ci.yml", "    id: pre-pay", False),
        ("a.sh", "cargo build --pay", False),
        ("ci.yml", "    if: matrix.pay == 3", False),
    ],
)
def test_how_the_word_stands_on_its_line_tells(path: str, text: str, uses: bool) -> None:
    place = Match(path, 1, text.rindex("pay"), text, "pay")
    assert by_form([place], {Home.of("shop/till.py", "pay", "Function")}) == (([place], []) if uses else ([], [place]))


@pytest.mark.parametrize(
    ("path", "text", "name", "home", "uses"),
    [
        ("a.yml", "does: null", "null", Home.of("a/lib.py", "null", "Function"), False),
        ("a.yml", "does: 'null'", "null", Home.of("a/lib.py", "null", "Function"), True),
        ("a.yml", "does: pay", "pay", Home.of("a/lib.go", "pay", "Function"), False),
        ("a.yml", "does: Pay", "Pay", Home.of("a/lib.go", "Pay", "Function"), True),
        ("Makefile", 'go build -ldflags "-X main.version=$(V)"', "version", Home.of("cmd/main.go", "version", "Constant"), True),
        ("a.sh", "go run src/pay.go", "pay", Home.of("src/pay.go", "pay", "Constant"), False),
        ("a.xml", '<cart id="1" rate="4"/>', "rate", Home.of("lib.py", "Cart.rate", "Field"), True),
        ("a.xml", "<x:rate>4</x:rate>", "rate", Home.of("lib.py", "Cart.rate", "Field"), True),
        ("a.xml", '<Cart t-if="full"/>', "Cart", Home.of("cart.js", "Cart", "Class"), True),
        ("a.xml", "<x:Cart>", "Cart", Home.of("cart.tsx", "Cart", "Component"), True),
        ("a.xml", '<a Cart="3"/>', "Cart", Home.of("cart.js", "Cart", "Class"), False),
        ("a.yml", "code: cart.total + 3", "total", Home.of("cart.py", "Cart.total", "Method"), True),  # an object has any name
    ],
)
def test_what_a_name_is_decides_too(path: str, text: str, name: str, home: Home, uses: bool) -> None:
    place = Match(path, 1, text.rindex(name), text, name)
    assert by_form([place], {home}) == (([place], []) if uses else ([], [place]))


def test_a_line_as_long_as_a_file_is_read_near_each_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """The word stands in it thousands of times, and each time the whole line was read: some minutes for a file of half a megabyte."""
    one = '{"id": "pay", "pay": "x", "text": "You can pay here, too.", "run": "nox -s pay"}, '
    text = one * 200
    places = [Match("a.json", 1, at.start(), text, "pay") for at in re.finditer(r"\bpay\b", text)]
    monkeypatch.setattr(beside, "_COMMENT_BEFORE", _Short(beside._COMMENT_BEFORE))
    uses, others = by_form(places, {Home.of("shop/till.py", "pay", "Function")})
    assert [len(uses), len(others)] == [400, 400]
    assert uses[:2] == [places[0], places[3]] and others[:2] == [places[1], places[2]]


class _Short:
    """A pattern that is asked of nothing long."""

    def __init__(self, pattern: re.Pattern[str]) -> None:
        self._pattern = pattern

    def search(self, text: str) -> re.Match[str] | None:
        assert len(text) <= 1_000
        return self._pattern.search(text)


def test_docs_are_neither() -> None:
    assert by_form([Match("a.md", 1, 6, "`till.pay()`", "pay")], {Home.of("shop/till.py", "pay", "Function")}) == ([], [])


def test_a_command_is_the_projects_own_where_its_settings_declare_it() -> None:
    home, run = {Home.of("jobs.js", "nightly", "Function")}, Match("a.sh", 1, 0, "nightly --all", "nightly")
    text = '  "bin": {"nightly": "./jobs.js"},'
    declared, other = Match("package.json", 1, text.index("nightly"), text, "nightly"), '  "scripts": {"nightly": "sh all.sh"},'
    assert by_form([declared, run], home) == ([declared, run], [])
    assert by_form([Match("package.json", 1, other.index("nightly"), other, "nightly"), run], home)[0] == []
