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
from code_intel.db import KuzuAdapter
from code_intel.explorer.app import create_serve_app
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


@contextmanager
def _first_view(chrome: Browser, db: Path, address: str = "") -> Iterator[Page]:
    """The page of this graph once its first view is drawn."""
    with _served(db) as url:
        page = chrome.open(url + address)
        try:
            page.until("document.querySelector('[data-testid=hud]') && !document.body.innerText.includes('Mapping the galaxy')")
            assert "Could not load the graph" not in page.text(), page.text()
            yield page
        finally:
            page.close()


def _missing(names: list[str], text: str) -> list[str]:
    return [name for name in names if not re.search(rf"(?<![\w.]){re.escape(name)}(?![\w.])", text)]


#: How many points of the scene are lit: the stars in its background give a few hundred at most.
LIT = """(() => { const c = document.querySelector("canvas"), k = document.createElement("canvas"); k.width = c.width; k.height = c.height;
const x = k.getContext("2d"); x.drawImage(c, 0, 0); const d = x.getImageData(0, 0, k.width, k.height).data; let n = 0;
for (let i = 0; i < d.length; i += 4) if (d[i] + d[i + 1] + d[i + 2] > 300) n++; return n; })()"""
SHOP = "def price(item):\n    return item['price']\n\n\ndef total(cart):\n    return sum(price(item) for item in cart)\n"
LOOSE = [f"helper_{a}{b}" for a in "abcde" for b in "stuvwxyz"]


@pytest.mark.parametrize(
    ("files", "there"),
    [
        pytest.param({"hello.py": "def hello():\n    return 'hello'\n"}, ["hello.py", "hello"], id="one function"),
        pytest.param({"shop.py": SHOP}, ["shop.py", "price", "total"], id="four nodes and five edges"),
        pytest.param(
            {
                "cart.py": SHOP + "\n\ndef receipt(cart):\n    return total(cart), price(cart[0])\n",
                **{f"util/part{i}.py": "\n\n".join(f"def {name}(x):\n    return x\n" for name in LOOSE[i::4]) for i in range(4)},
            },
            ["1 communities", "40 definitions outside", *LOOSE],
            id="a group of three beside forty others",
        ),
    ],
)
def test_the_first_view_names_what_the_graph_holds(chrome: Browser, tmp_path: Path, files: dict[str, str], there: list[str]) -> None:
    with _first_view(chrome, _project(tmp_path, files)) as page:
        assert not _missing(there, page.text()), page.text()
        assert "Run `code-intel build`" not in page.text()
        page.until(f"{LIT} > 400")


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
    with _first_view(chrome, _project(tmp_path, files, *settings)) as page:
        text = page.text("[data-testid=empty]")
    assert text.startswith(f"This graph holds no function and no class {said}"), text


def test_many_files_side_by_side_open_to_the_last_one(chrome: Browser, tmp_path: Path) -> None:
    """There is room for 80 files and folders, the largest first. The first file is the smallest here: each "more files" begins with it."""
    files = {f"step_{i:03}.py": f"def run_{i:03}():\n    return {i}\n" * (1 + bool(i)) for i in range(160)}
    files = {path: text.replace("def run", "def also", 1) if text.count("def ") > 1 else text for path, text in files.items()}
    with _first_view(chrome, _project(tmp_path, files)) as page:
        for more in ("81 more files", "2 more files"):
            assert not _missing(["step_001.py", more], page.text()), page.text()
            page.click(more, "[data-testid=outside] *")
            page.until(f"!document.querySelector('[data-testid=outside]').innerText.includes({more!r})")
        said = page.text("[data-testid=outside]")
    assert not _missing([*files, "run_000", "run_159", "also_159"], said), said
    assert "more files" not in said


def test_a_browser_that_nobody_can_talk_to_is_ended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_: object, **__: object) -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(browser, "connect", refused)
    one = Browser(tmp_path / "profile")
    with pytest.raises(ConnectionRefusedError), one:
        pass
    assert one._process.poll() is not None


def _flagged(db: Path) -> list[tuple[str, str]]:
    """Name and status of what the build flagged, counted node by node."""
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    try:
        rows = adapter.query("MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Class', 'Method'] RETURN n.name, n.metadata")
    finally:
        adapter.close()
    known = [(name, json.loads(metadata or "{}")) for name, metadata in rows]
    return [
        (name, at["dead_status"])
        for name, at in known
        if at.get("dead_reason") and at["dead_status"] in ("dead", "suspected", "deprecated")
    ]


def _dead_code_is_named(chrome: Browser, db: Path, names: set[str]) -> None:
    """The number on top of the list is what the build flagged; each of *names* stands in it with its place, and a click selects it."""
    flagged = _flagged(db)
    assert names <= {name for name, _ in flagged}, flagged
    with _first_view(chrome, db, "#/?dead") as page:
        page.until("document.querySelector('[data-testid=dead-panel]')?.innerText.includes('confirmed dead')")
        page.until("!document.querySelector('[data-testid=dead-panel]').innerText.includes('Finding dead code')")
        said = page.text("[data-testid=dead-panel]")
        sure = sum(status == "dead" for _, status in flagged)
        assert f"{sure} confirmed dead {len(flagged) - sure} possibly dead" in said
        assert not [name for name in names if not re.search(rf"\b{name} \w+\.py:\d+ ", said)], said
        one = min(names)
        page.click(one, "[data-testid=dead-panel] button span")
        page.until(f"decodeURIComponent(location.hash).includes(':{one}:Function')")


def test_dead_code_is_named_where_the_project_has_no_star(chrome: Browser, tmp_path: Path) -> None:
    _dead_code_is_named(chrome, _project(tmp_path, {"shop.py": SHOP}), {"price", "total"})


def test_dead_code_beside_a_star_is_named_also_after_an_update(chrome: Browser, tmp_path: Path) -> None:
    used = SHOP + "\n\ndef receipt(cart):\n    return total(cart), price(cart[0])\n\n\nprint(receipt([]))\n"
    db = _project(tmp_path, {"cart.py": used, "util.py": "def forgotten():\n    return 1\n"})
    _dead_code_is_named(chrome, db, {"forgotten"})
    (tmp_path / "util.py").write_text("def forgotten():\n    return 2\n\n\ndef also_forgotten():\n    return 3\n", encoding="utf-8")
    updated = CliRunner().invoke(cli, ["build", "--incremental", "--repo", str(tmp_path), "--db", str(db)])
    assert updated.exit_code == 0, updated.output
    _dead_code_is_named(chrome, db, {"forgotten", "also_forgotten"})
