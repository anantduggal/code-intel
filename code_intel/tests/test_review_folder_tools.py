"""The three tools of a reviewer that has no shell: they read one folder and nothing else."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from code_intel.review import folder_tools as ft


@pytest.fixture
def folder(tmp_path) -> Path:
    tree = tmp_path / "tree"
    for name, text in {
        "shop/cart.py": "def total(items):\n    return sum(items)\n",
        "shop/api.py": "from shop.cart import total\n\n\ndef checkout(cart):\n    return total(cart.items)\n",
        "tests/test_cart.py": "from shop.cart import total\n",
        "tests/__init__.py": "",
        "it's a name.txt": "caf\u00e9: total\n",
    }.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    (tree / "logo.png").write_bytes(b"\x89PNG\x00\x00total(")
    (tmp_path / "private").mkdir()
    (tmp_path / "private/token.txt").write_text("total(token)\n")
    (tree / "out").symlink_to(tmp_path / "private")
    (tree / "token").symlink_to(tmp_path / "private/token.txt")
    (tree / "same.py").symlink_to(tree / "shop/cart.py")
    ft._names.cache_clear()
    return tree


def test_nothing_outside_the_folder_is_read_or_searched_also_not_behind_a_link(folder):
    outside = folder.parent / "private/token.txt"
    for path in ("../private/token.txt", str(outside), "token", "out/token.txt", "shop/../../private/token.txt", "out", "."):
        assert ft.read(folder, path).startswith("no file"), path
    assert "token)" not in ft.search(folder, "total")
    for path in ("../private", str(outside.parent), "out", "token", ":/", ":(top)..", "shop/../../private"):
        assert "token)" not in ft.search(folder, "total", path), path
    assert "token.txt" not in ft.files(folder)
    assert ft.read(folder, "same.py") == ft.read(folder, "shop/cart.py")  # a link that stays inside is a file like any other


def test_a_search_takes_what_a_model_writes_and_names_each_place(folder):
    assert ft.search(folder, r"\btotal\(").splitlines() == [
        "shop/api.py:5:     return total(cart.items)",
        "shop/cart.py:1: def total(items):",
    ]
    assert ft.search(folder, r"(?<!def )total\(") == "shop/api.py:5:     return total(cart.items)"
    assert (
        ft.search(folder, "total", "tests")
        == ft.search(folder, "total", "*/test_*.py")
        == "tests/test_cart.py:1: from shop.cart import total"
    )
    assert ft.search(folder, "caf\u00e9") == "it's a name.txt:1: caf\u00e9: total"
    assert ft.search(folder, "no such text") == "nothing matches"
    assert "parenthesis" in ft.search(folder, "total(")  # what is wrong with the pattern, so the model can write it anew
    assert ft.search(folder, "--help") == "nothing matches"  # a pattern, never an option


def test_a_file_is_read_by_its_lines_and_the_list_takes_folders_and_patterns(folder):
    assert ft.read(folder, "shop/cart.py") == "1: def total(items):\n2:     return sum(items)"
    assert ft.read(folder, "./shop/cart.py", first=2) == "2:     return sum(items)" == ft.read(folder, "shop/cart.py", 2, 2)
    assert ft.read(folder, "shop/cart.py", first=9) == "shop/cart.py has 2 lines"
    assert ft.files(folder, "shop") == ft.files(folder, "shop/") == "shop/api.py\nshop/cart.py"
    assert ft.files(folder, "*/test_*.py") == "tests/test_cart.py" and "tests/__init__.py" in ft.files(folder)
    assert ft.files(folder, "nowhere") == "no file matches 'nowhere'"


def test_a_line_has_the_number_that_git_and_the_diff_give_it(folder):
    """Python also ends a line at a form feed, a line separator or a lone carriage return."""
    (folder / "odd.c").write_bytes("one\x0c\ntwo\u2028still two\rand still\r\nthree\n".encode())
    assert [row[0] for row in ft.read(folder, "odd.c").split("\n")] == ["1", "2", "3"]
    assert ft.read(folder, "odd.c", first=3) == "3: three" == ft.search(folder, "three").removeprefix("odd.c:").replace(":3:", "3:")
    assert ft.search(folder, "still").startswith("odd.c:2: two")


def test_a_long_reply_is_cut_and_says_how_to_read_on(folder):
    (folder / "long.txt").write_text("".join(f"line {n}\n" for n in range(1, 2001)))
    (folder / "wide.txt").write_text("x" * 5000 + "\n")
    reply = ft.read(folder, "long.txt").splitlines()
    assert len(reply) == ft.MAX_LINES + 1 and reply[-1] == "... 1200 more lines: read on with `first` (the file has 2000)"
    assert ft.read(folder, "long.txt", first=801).startswith("801: line 801")
    assert ft.read(folder, "wide.txt").endswith("... (4003 more characters)")
    assert ft.search(folder, "line").splitlines()[-1] == "... 1200 more lines: narrow the pattern or name a folder"


def test_the_server_offers_the_three_tools_as_read_only(folder):
    listed = asyncio.run(ft.serve(folder).list_tools())
    assert [t.name for t in listed] == list(ft.TOOLS) == ft.server(folder)["enabled_tools"]
    for tool in listed:
        hints = tool.annotations
        assert hints is not None and hints.readOnlyHint and not hints.destructiveHint and not hints.openWorldHint, tool.name
