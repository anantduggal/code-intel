"""The explorer in a real browser without a window: real projects, built by `build`, and what a person finds on the first view.

Needs Chrome or Chromium. Where there is none the tests are skipped, except in CI: GitHub's machines have one.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.explorer.app import create_serve_app
from code_intel.freshness.ask import up_to_date
from code_intel.mcp.tools.diff_impact import format_diff_impact
from code_intel.tests import browser
from code_intel.tests.browser import Browser, Page

pytestmark = pytest.mark.skipif(not browser.PROGRAM and not os.getenv("CI"), reason="no Chrome or Chromium here")


@pytest.fixture(scope="module")
def chrome(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Browser]:
    with Browser(tmp_path_factory.mktemp("browser") / "profile") as one:
        yield one


def _project(folder: Path, files: dict[str, str], *settings: str) -> Path:
    """A git repository with these files and its graph, built with these options."""
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text, encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(folder)]
    for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "start"]):
        subprocess.run([*git, *command], check=True)
    db = folder / ".code-intel" / "graph.db"
    built = CliRunner().invoke(cli, ["build", "--repo", str(folder), "--db", str(db), *settings])
    assert built.exit_code == 0, built.output
    return db


@contextmanager
def _served(db: Path) -> Iterator[str]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_serve_app(db), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until = time.monotonic() + browser.WAIT_S
        while not server.started and time.monotonic() < until:
            time.sleep(0.05)
        assert server.started
        yield f"http://127.0.0.1:{port}/explorer/"
    finally:
        server.should_exit = True
        thread.join(browser.WAIT_S)


READY = "document.querySelector('main:not([aria-busy=true]) :is([data-testid=row], [data-testid=empty], [data-testid=names], .ends)')"


@contextmanager
def _opened(chrome: Browser, db: Path, address: str = "", width: int = 1440) -> Iterator[Page]:
    """The page of this graph once it is drawn."""
    with _served(db) as url:
        page = chrome.open(url + address, width=width, height=900)
        try:
            page.until(READY)
            yield page
        finally:
            page.close()


def _go(page: Page, name: str, title: str, part: str = "body *") -> None:
    """Click *name* and wait for the page with this title."""
    page.click(name, part)
    page.until(f"document.querySelector('h1').innerText === {title!r} && {READY}")


def _rows(page: Page) -> list[str]:
    return page.js("[...document.querySelectorAll('[data-testid=row] .name > :first-child')].map((e) => e.innerText)")


SHOP = "def price(item):\n    return item['price']\n\n\ndef total(cart):\n    return sum(price(item) for item in cart)\n"
LOOSE = [f"helper_{a}{b}" for a in "abcde" for b in "stuvwxyz"]


@pytest.mark.parametrize(
    ("files", "rows"),
    [
        pytest.param({"hello.py": "def hello():\n    return 'hello'\n"}, ["hello"], id="one function"),
        pytest.param({"shop.py": SHOP}, ["total", "price"], id="four nodes and five edges"),
        pytest.param(
            {
                "cart.py": SHOP + "\n\ndef receipt(cart):\n    return total(cart), price(cart[0])\n",
                **{f"util/part{i}.py": "\n\n".join(f"def {name}(x):\n    return x\n" for name in LOOSE[i::4]) for i in range(4)},
            },
            ["cart.py", *(f"7 more in util/part{i}.py" for i in range(4))],
            id="a group of three beside forty others",
        ),
    ],
)
def test_the_first_view_shows_what_the_graph_holds(chrome: Browser, tmp_path: Path, files: dict[str, str], rows: list[str]) -> None:
    with _opened(chrome, _project(tmp_path, files)) as page:
        assert sorted(name for name in _rows(page) if name not in LOOSE) == sorted(rows)
        if "cart.py" in rows:
            found = []
            for k in range(4):
                _go(page, f"7 more in util/part{k}.py", f"part{k}.py")
                found += _rows(page)
                _go(page, tmp_path.name, tmp_path.name, "header a")
            assert sorted(found) == sorted(LOOSE)


CODE = {"unit.py": "def hello():\n    return 1\n"}


@pytest.mark.parametrize(
    ("files", "settings", "said"),
    [
        pytest.param(
            {"README.md": "# Notes\n", "todo.txt": "buy milk\n"},
            [],
            "The build looked at 2 files (1 .md, 1 .txt). None is in a language that it knows. code-intel reads ",
            id="text only",
        ),
        pytest.param(
            {"unit.py": "LIMIT = 3\n"},
            [],
            "The build read 1 file of code. No function and no class is defined there, only 1 constant.",
            id="constants",
        ),
        pytest.param(
            CODE,
            ["--exclude", "unit.py"],
            "The build read no code: a setting kept 1 file from it. Left out by the project's own settings: 1 file.",
            id="left out",
        ),
        pytest.param(
            CODE,
            ["--no-language", "python"],
            "The build read no code: a setting kept 1 file from it. Switched off for this build: Python.",
            id="language off",
        ),
    ],
)
def test_a_graph_without_a_function_says_why(
    chrome: Browser, tmp_path: Path, files: dict[str, str], settings: list[str], said: str
) -> None:
    with _opened(chrome, _project(tmp_path, files, *settings)) as page:
        text = page.text("[data-testid=empty]")
    assert text.startswith(f"This graph holds no function and no class. {said}"), text


APP = {
    "app/cart.py": SHOP + "\n\nclass Cart:\n    '''What a customer has picked.'''\n\n    def pay(self):\n        return total(self)\n",
    "app/web/page.py": "from app.cart import Cart\n\n\ndef checkout(cart: Cart):\n    return cart.pay()\n\n\ndef forgotten():\n    return 1\n",
    **{f"app/tools/t{i}.py": f"def tool_{i}():\n    return {i}\n" for i in range(20)},
    "tests/test_cart.py": "from app.cart import total\n\n\ndef test_total():\n    assert total([]) == 0\n",
}


def test_a_click_opens_a_part_down_to_a_function_and_its_users(chrome: Browser, tmp_path: Path) -> None:
    with _opened(chrome, _project(tmp_path, APP)) as page:
        assert "app/tools" in _rows(page)
        assert "Change pay: checkout can break. directly" in page.text("[data-testid=marked]")
        page.click(next(row for row in _rows(page) if row in ("app, files in it", "app/cart.py")))
        page.until(f"document.querySelector('h1').innerText !== {tmp_path.name!r} && {READY}")
        if "Cart.pay" not in _rows(page):
            _go(page, "cart.py", "cart.py")
        assert _rows(page).index("total") < _rows(page).index("price")
        _go(page, "total", "total")
        assert _rows(page) == ["Cart.pay", "total", "price"]
        said = page.text()
        assert "return total(self)" in said and "app/cart.py, line 13" in said and "calls it" in said
        assert "1 test file reaches it." in said
        _go(page, "Cart.pay", "Cart.pay")
        page.js("history.back()")
        page.until(f"document.querySelector('h1').innerText === 'total' && {READY}")


def test_a_row_opens_the_same_question_that_it_answers(chrome: Browser, tmp_path: Path) -> None:
    """The number in a row of the first view is the number of the page behind it: the function that the page chose goes along."""
    more = {
        f"app/tools/u{i}.py": f"from app.cart import price\n\n\ndef use_{i}():\n    return price({{}}), own_{i}()\n\n\ndef own_{i}():\n    return 1\n"
        for i in range(5)
    }
    row = "[...document.querySelectorAll('[data-testid=row]')].find((r) => r.querySelector('.name a')?.innerText === 'app/tools')"
    with _opened(chrome, _project(tmp_path, APP | more)) as page:
        assert page.js(f"{row}.querySelector('.says .n').innerText") == "5"
        said = page.text("[data-testid=marked]").split(":")[0]
        _go(page, "app/tools", "tools")
        assert page.text("[data-testid=marked]").startswith(f"{said}: 5 of them can break.")
        page.js("history.back()")
        page.until(f"{row} && {READY}")
        page.js(f"{row}.querySelector('.more').click()")
        page.until("document.querySelectorAll('[data-testid=names] a').length === 5")


def test_search_goes_to_a_function_and_to_a_folder(chrome: Browser, tmp_path: Path) -> None:
    with _opened(chrome, _project(tmp_path, APP)) as page:
        for typed, chosen, title in (("checkout", "checkout", "checkout"), ("tools", "app/tools/", "tools")):
            page.js("document.querySelector('[data-testid=search] input').focus()")
            page.type(typed)
            _go(page, chosen, title, "[data-testid=search-results] b")


def test_dead_code_is_named_in_the_commands_grades_also_after_an_update(chrome: Browser, tmp_path: Path) -> None:
    tested = {"app/tested.py": "def only_tested():\n    return 1\n"}
    tested["tests/test_tested.py"] = "from app.tested import only_tested\n\n\ndef test_it():\n    assert only_tested() == 1\n"
    db = _project(tmp_path, APP | tested)

    def named(page: Page) -> set[str]:
        """All names of the list. Its numbers are those of `code-intel dead`."""
        said = CliRunner().invoke(cli, ["dead", "--json", "--repo", str(tmp_path), "--db", str(db)])
        counts = json.loads(said.stdout)["counts"]
        page.until("document.querySelector('[data-testid=marked]').innerText.startsWith('Nothing uses')")
        assert f"Nothing uses {counts['confirmed']} things here." in page.text("[data-testid=marked]")
        assert not counts["unreachable"] or f"Only dead code uses {counts['unreachable']} more." in page.text("[data-testid=marked]")
        page.click("Show all by name")
        page.until("document.querySelector('[data-testid=names]')")
        found = page.js("[...document.querySelectorAll('[data-testid=names] a')].map((e) => e.innerText)")
        assert len(found) == sum(counts.values())
        return set(found)

    with _opened(chrome, db) as page:
        page.click("Dead code")
        assert "forgotten" in named(page)
        assert "app/web/page.py, line 8 0 callers" in page.text()
        for name, said, red in (("forgotten", "The build found that nothing uses it", True), ("only_tested", "It may be unused", False)):
            _go(page, name, name, "[data-testid=names] a")
            assert said in page.text(".claims")
            assert page.js(f"[...document.querySelectorAll('.claims .red')].some((e) => e.innerText.includes({said!r}))") is red
            page.js("history.back()")
            page.until("document.querySelector('[data-testid=names]')")
    (tmp_path / "app/web/page.py").write_text(APP["app/web/page.py"] + "\n\ndef forgotten_too():\n    return 2\n", encoding="utf-8")
    updated = CliRunner().invoke(cli, ["build", "--incremental", "--repo", str(tmp_path), "--db", str(db)])
    assert updated.exit_code == 0, updated.output
    with _opened(chrome, db, "#/?dead") as page:
        assert {"forgotten", "forgotten_too"} <= named(page)


def test_changes_show_what_a_diff_touches(chrome: Browser, tmp_path: Path) -> None:
    db = _project(tmp_path, APP)
    (tmp_path / "app/cart.py").write_text(APP["app/cart.py"].replace("item['price']", "item['price'] * 2"), encoding="utf-8")
    with _opened(chrome, db) as page:
        page.click("Changes")
        page.until("document.querySelector('[data-testid=marked]').innerText.startsWith('1 change: ')")
        page.click("Show all by name")
        page.until("document.querySelector('[data-testid=names]')")
        said = page.text("[data-testid=names]")
        assert "price app/cart.py, line 1 changed" in said and "total" in said
        page.js("document.querySelector('.ref input').focus()")
        page.type("no-such-ref\n")
        page.until("document.querySelector('[data-testid=marked]').innerText.includes('This cannot be compared.')")


@pytest.mark.parametrize(("gone", "count"), [("Gift.total", 1), ("main", 0), ("alone", 1)])
def test_of_what_a_diff_removes_the_page_says_what_the_tool_says(chrome: Browser, tmp_path: Path, gone: str, count: int) -> None:
    """One whose name something may still mean, one that nothing uses while another one of its name is there, and one that is used."""
    files = {
        "cart.py": "class Cart:\n    def total(self):\n        return 1\n\n\nclass Gift:\n    kind = 1\n\n    def total(self):\n        return 2\n",
        "run.py": "from use import alone\n\n\ndef main():\n    return alone()\n",
        "use.py": "def show(x):\n    return x.total()\n\n\ndef main():\n    return 3\n\n\ndef alone():\n    return 4\n",
    }
    db = _project(tmp_path, files)
    path, text = {
        "Gift.total": ("cart.py", "\n    def total(self):\n        return 2\n"),
        "main": ("use.py", "\n\ndef main():\n    return 3\n"),
        "alone": ("use.py", "\n\ndef alone():\n    return 4\n"),
    }[gone]
    (tmp_path / path).write_text(files[path].replace(text, ""), encoding="utf-8")
    with _opened(chrome, db, "#/?changes=") as page:
        page.until("document.querySelector('[data-testid=marked]').innerText.includes('in the diff')")
        said = page.text("[data-testid=marked]")
    with GraphStore(up_to_date(db)) as store:
        store.init_db(read_only=True)
        tool = format_diff_impact(store, str(tmp_path), None, 3, "")
    titles = ("Removed, but still used", "Removed, and another definition answers now", "Unclear uses of removed names")
    assert re.findall(rf"({'|'.join(titles)}): (\d+)", said) == re.findall(rf"## ({'|'.join(titles)}) \((\d+)\)", tool)
    assert len(re.findall(rf"{'|'.join(titles)}", said)) == count
    assert ("No changed function, method or class in the graph." in said) == (gone != "alone")


def test_a_changed_constant_leads_to_what_the_tool_says_of_it(chrome: Browser, tmp_path: Path) -> None:
    """Nothing is marked then, and the way to the note is there all the same."""
    db = _project(tmp_path, {"shop.py": "MOST = 1\n\n\ndef left(k):\n    return MOST - k\n"})
    (tmp_path / "shop.py").write_text("MOST = 2\n\n\ndef left(k):\n    return MOST - k\n", encoding="utf-8")
    with _opened(chrome, db, "#/?changes=") as page:
        page.until("document.querySelector('[data-testid=marked]').innerText.includes('1 file in the diff.')")
        assert "No changed function, method or class in the graph." in page.text("[data-testid=marked]")
        page.click("Show all by name")
        page.until("document.querySelector('[data-testid=names]')")
        assert "Note: shop.py:MOST changed: read at shop.py:5." in page.text("[data-testid=names]")


def test_a_page_that_cannot_be_drawn_says_so_and_the_next_one_is_drawn(chrome: Browser, tmp_path: Path) -> None:
    with _opened(chrome, _project(tmp_path, APP)) as page:
        page.js("window.real = window.fetch; window.fetch = async () => new Response(JSON.stringify({result: {content: [{text: '{}'}]}}))")
        page.js("window.location.hash = '#/?dead'")
        page.until("document.body.innerText.includes('This page could not be drawn')")
        page.js("window.fetch = window.real")
        page.click("The whole project")
        page.until("document.querySelector('[data-testid=row]')")


def test_a_path_leads_from_one_function_to_another(chrome: Browser, tmp_path: Path) -> None:
    with _opened(chrome, _project(tmp_path, APP), "#/?path=checkout&to=price") as page:
        page.until("document.querySelector('[data-testid=row]')")
        assert _rows(page) == ["checkout", "Cart.pay", "total", "price"]
        assert "checkout reaches price in 3 steps." in page.text()
        page.click("The other way")
        page.until("document.body.innerText.includes('No way from price to checkout was found.')")


def test_a_route_is_found_and_a_way_that_only_may_be_says_so(chrome: Browser, tmp_path: Path) -> None:
    more = {
        "app/gift.py": "from app.cart import Cart\n\n\ndef wrap():\n    return 1\n\n\nclass GiftCart(Cart):\n    def pay(self):\n        return wrap()\n",
        "app/api.py": "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get('/members/{member}')\ndef read(member):\n    return member\n",
    }
    with _opened(chrome, _project(tmp_path, APP | more), "#/?path=checkout&to=wrap") as page:
        page.until("document.querySelector('[data-testid=row]')")
        assert _rows(page) == ["checkout", "GiftCart.pay", "wrap"]
        assert "checkout may reach wrap in 2 steps." in page.text() and "may call the next" in page.text()
        page.js("document.querySelector('[data-testid=search] input').focus()")
        page.type("/members")
        _go(page, "GET /members/{member}", "GET /members/{member}", "[data-testid=search-results] b")
        assert _rows(page) == ["GET /members/{member}", "read"]
        assert "it routes to this" in page.text()
        _go(page, "read", "read")
        assert "routes to it" in page.text()
        page.js("location.hash = '#/?at=app/cart.py:sum_up:Function'")
        page.until("document.querySelector('[data-testid=gone]')")


def test_the_groups_and_the_first_explorers_links_are_still_there(chrome: Browser, tmp_path: Path) -> None:
    with _opened(chrome, _project(tmp_path, APP)) as page:
        page.click("Groups")
        page.until("document.querySelector('main').dataset.level === 'group'")
        assert "in no group" in _rows(page)
        name = next(row for row in _rows(page) if row != "in no group")
        _go(page, name, name, "[data-testid=row] a")
        assert page.js("[...document.querySelectorAll('header .where a')].at(-1).innerText") == "groups"
        group = page.js("new URLSearchParams(location.hash.split('?')[1]).get('group')")
        page.js(f"location.hash = '#/community/' + encodeURIComponent({group!r}) + '?node=app/cart.py:total:Function'")
        page.until(f"document.querySelector('h1').innerText === 'total' && {READY}")


@pytest.mark.parametrize(
    "address", ["", "#/?in=app/cart.py", "#/?at=app/cart.py:total:Function", "#/?dead&names", "#/?path=checkout&to=price"]
)
def test_nothing_sticks_out_at_any_width(chrome: Browser, long_names: Path, address: str) -> None:
    with _opened(chrome, long_names, address) as page:
        for width in (1440, 1000, 700, 360):
            page.resize(width, 900)
            page.js("new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
            out = page.js(
                "[...document.querySelectorAll('#root *')].filter((e) => e.getBoundingClientRect().right > innerWidth + 1 && !e.closest('pre, .name, .names'))"
                ".map((e) => e.outerHTML.slice(0, 200))"
            )
            assert not out, width
            assert page.js("document.documentElement.scrollWidth <= innerWidth"), width


@pytest.fixture(scope="module")
def long_names(tmp_path_factory: pytest.TempPathFactory) -> Path:
    more = {
        f"app/a_folder_with_quite_a_long_name_{i}/m.py": f"def a_function_whose_name_says_all_that_it_does_{i}():\n    return {i}\n"
        for i in range(9)
    }
    return _project(tmp_path_factory.mktemp("long") / "a-project-with-a-long-name", APP | more)


def test_a_browser_that_nobody_can_talk_to_is_ended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_: object, **__: object) -> None:  # the address that the stand-in names may be somebody else's: nothing is sent there
        raise ConnectionRefusedError

    monkeypatch.setattr(browser, "connect", refused)
    # No Chrome: it can be asked to close only over the connection, and ended from outside it leaves a copy of its whole app on a Mac
    deaf = tmp_path / "chrome"
    deaf.write_text("#!/bin/sh\necho 'DevTools listening on ws://127.0.0.1:1/' >&2\nexec sleep 60\n")
    deaf.chmod(0o755)
    monkeypatch.setattr(browser, "PROGRAM", str(deaf))
    one = Browser(tmp_path / "profile")
    with pytest.raises(ConnectionRefusedError), one:
        pass
    assert one._process.poll() is not None
