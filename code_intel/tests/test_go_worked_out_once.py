"""What a type or a name means is worked out once for all the places that ask, and separately for each build that has it otherwise."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.go_fixture import link_module
from pipeline.languages.go import GoPlugin

pytest.importorskip("tree_sitter_go")


def test_the_work_on_types_does_not_grow_with_the_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = [0]
    declared_as = GoPlugin._declared_as

    def counted(plugin: GoPlugin, *args, **more):
        asked[0] += 1
        return declared_as(plugin, *args, **more)

    monkeypatch.setattr(GoPlugin, "_declared_as", counted)
    shop = "package shop\ntype Bag []Row\ntype Row struct{}\nfunc (r Row) add() {}\n"
    work = []
    for calls in (1, 30):
        root = tmp_path / f"{calls}"
        root.mkdir()
        body = "".join(f"\tb[{n}].add()\n" for n in range(calls))
        graph = link_module(root, {"a.go": shop, "b.go": f"package shop\nfunc use(b Bag) {{\n{body}}}\n"})
        assert graph.calls("b.go:use") == ["a.go:Row.add"] * calls
        work.append(asked[0])
        asked[0] = 0
    assert work[0] == work[1]


@pytest.mark.parametrize("first", ["linux", "windows"])
def test_a_method_that_each_build_has_in_a_file_of_its_own_is_that_in_each(tmp_path: Path, first: str) -> None:
    """The files are followed in the order of their names, so the answer for one build is there when the other one asks."""
    last = {"linux": "windows", "windows": "linux"}[first]
    files = {
        "device.go": "package shop\ntype Device struct{}\n",
        "device_linux.go": "package shop\nfunc (d Device) Open() {}\n",
        "device_windows.go": "package shop\nfunc (d Device) Open() {}\n",
        f"a_{first}.go": "package shop\nfunc useA(d Device) { d.Open() }\n",
        f"z_{last}.go": "package shop\nfunc useZ(d Device) { d.Open() }\n",
    }
    graph = link_module(tmp_path, files)
    assert graph.calls(f"a_{first}.go:useA") == [f"device_{first}.go:Device.Open"]
    assert graph.calls(f"z_{last}.go:useZ") == [f"device_{last}.go:Device.Open"]


def test_a_name_that_a_block_declares_hides_the_package_only_there(tmp_path: Path) -> None:
    """`store.New` means the package again where the variable of that name has ended."""
    files = {
        "store/store.go": "package store\ntype Store struct{}\nfunc New() *Store { return nil }\nfunc (s *Store) New() {}\n",
        "use.go": 'package shop\nimport "shop/store"\nfunc use() {\n\t{\n\t\tstore := store.New()\n\t\tstore.New()\n\t}\n\tstore.New()\n}\n',
    }
    assert link_module(tmp_path, files).calls("use.go:use") == ["store/store.go:New", "store/store.go:Store.New", "store/store.go:New"]
