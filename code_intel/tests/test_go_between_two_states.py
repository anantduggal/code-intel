"""What the review says of a Go change that breaks nothing: who a symbol is, and who uses it, before and after."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from code_intel.review.engine import review
from code_intel.tests.go_fixture import link_module

MOD = {"go.mod": "module example.com/shop\n\ngo 1.24\n"}
HANDLER = "package shop\n\ntype Handler struct{ level int }\n\nfunc (h *Handler) Level() int { return h.level }\n\nfunc (h *Handler) SetLevel(n int) { h.level = n }\n"
RUN = """package shop

func run(h any) int {
	ctrl, ok := h.(interface {
		Level() int
		SetLevel(int)
	})
	if !ok {
		return 0
	}
	ctrl.SetLevel(ctrl.Level() + 1)
	return ctrl.Level()
}
"""
NAMED = "type levels interface {\n\tLevel() int\n\tSetLevel(int)\n}\n\n"


def _told(git_repo, before: dict[str, str], after: Mapping[str, str | None]) -> list[str]:
    repo = git_repo("shop")
    for path, text in (MOD | before).items():
        repo.write(path, text)
    repo.commit("before")
    for path, text in after.items():
        repo.write(path, text) if text is not None else (repo.path / path).unlink()
    repo.commit("after")
    return [f.title for f in review(repo.path, "HEAD~1..HEAD").findings if f.rule in ("removed-still-referenced", "removed-override")]


@pytest.mark.parametrize(
    "after",
    [
        {"run.go": RUN.replace("package shop\n", "package shop\n\n// Two lines more\n// above it.\n")},
        {"run.go": RUN.replace("func run(h any) int {\n", "func run(h any) int {\n\tif h == nil {\n\t\treturn 0\n\t}\n")},
        {"run.go": RUN.replace("\tctrl, ok := h.(", "\t_, _ = h.(interface{ Close() error })\n\tctrl, ok := h.(")},
        {"run.go": RUN.replace("run(h any)", "runs(h any)")},
        {"run.go": None, "other.go": RUN},
        {
            "run.go": RUN.replace("package shop\n", "package shop\n\n" + NAMED, 1).replace(
                "h.(interface {\n\t\tLevel() int\n\t\tSetLevel(int)\n\t})", "h.(levels)"
            )
        },
        {"run.go": "package shop\n\nfunc run(h any) int { return 0 }\n"},
        {"run.go": None},
    ],
    ids=[
        "lines above it",
        "lines above it in the function",
        "another one before it",
        "the function gets another name",
        "in another file",
        "one with a name instead",
        "no longer asked for",
        "all of it gone",
    ],
)
def test_who_only_has_the_methods_does_not_use_the_interface(git_repo, after: dict[str, str | None]) -> None:
    """Go spec, "Implementing an interface": a type fits by its methods alone, it names no interface."""
    assert _told(git_repo, {"handler.go": HANDLER, "run.go": RUN}, after) == []


@pytest.mark.parametrize("name", ["row", "total", "Limit"])
def test_a_name_may_move_to_another_file_of_its_package(git_repo, name: str) -> None:
    """Go spec, "Declarations and scope": the scope of a name that is declared outside a function is the package, in all its files."""
    said = {"row": "type row struct{ n int }", "total": "func total() int { return 1 }", "Limit": "type Limit int"}[name]
    use = {
        "row": "func use() int { return row{1}.n }",
        "total": "func use() int { return total() }",
        "Limit": "func use(l Limit) Limit { return l }",
    }[name]
    before = {"bill.go": f"package shop\n\n{said}\n", "use.go": f"package shop\n\n{use}\n"}
    assert _told(git_repo, before, {"bill.go": "package shop\n", "other.go": f"package shop\n\n{said}\n"}) == []


def test_a_name_that_moved_to_another_package_is_lost_to_its_own(git_repo) -> None:
    before = {"bill.go": "package shop\n\ntype row struct{ n int }\n", "use.go": "package shop\n\nfunc use() int { return row{1}.n }\n"}
    [said] = _told(git_repo, before, {"bill.go": "package shop\n", "till/bill.go": "package till\n\ntype row struct{ n int }\n"})
    assert "`row` was moved but 1 reference(s) still use `row`" in said


@pytest.mark.parametrize(
    ("use", "to", "lost"),
    [
        ("use.go", "bill_windows.go", True),
        ("use_windows.go", "bill_windows.go", False),
        ("use_linux.go", "bill_windows.go", True),
        ("use_linux.go", "bill_unix.go", False),
    ],
    ids=["all builds use it, one has it", "the same build", "another build", "one of the builds that have it"],
)
def test_a_name_that_moves_to_other_builds_is_lost_to_the_rest(git_repo, use: str, to: str, lost: bool) -> None:
    constraint = "//go:build unix\n\n" if to == "bill_unix.go" else ""
    before = {"bill.go": "package shop\n\ntype row struct{ n int }\n", use: "package shop\n\nfunc use() int { return row{1}.n }\n"}
    after = {"bill.go": "package shop\n", to: f"{constraint}package shop\n\ntype row struct{{ n int }}\n"}
    assert bool(_told(git_repo, before, after)) == lost


def test_a_name_may_be_split_into_one_for_each_build(git_repo) -> None:
    row = "package shop\n\ntype row struct{ n int }\n"
    before = {"bill.go": row, "use.go": "package shop\n\nfunc use() int { return row{1}.n }\n"}
    after = {"bill.go": "package shop\n", "bill_windows.go": row, "bill_other.go": "//go:build !windows\n\n" + row}
    assert _told(git_repo, before, after) == []


@pytest.mark.parametrize("released", [False, True])
def test_nothing_at_all_is_said_of_a_public_name_that_is_split(git_repo, released: bool) -> None:
    cart = "package shop\n\ntype Cart struct{ n int }\n\nfunc (c Cart) Fee() int { return c.n }\n"
    repo = git_repo("shop")
    for path, text in (MOD | {"bill.go": cart, "use.go": "package shop\n\nfunc Total(c Cart) int { return c.Fee() }\n"}).items():
        repo.write(path, text)
    repo.commit("before")
    if released:
        repo.git("tag", "v1.0.0")
    repo.write("bill.go", "package shop\n")
    repo.write("bill_windows.go", cart)
    repo.write("bill_other.go", "//go:build !windows\n\n" + cart)
    repo.commit("after")
    assert [f.title for f in review(repo.path, "HEAD~1..HEAD").findings if f.path.endswith(".go")] == []


def test_a_name_that_only_the_tests_declare_now_is_lost_to_the_others(git_repo) -> None:
    before = {"bill.go": "package shop\n\ntype row struct{ n int }\n", "use.go": "package shop\n\nfunc use() int { return row{1}.n }\n"}
    [said] = _told(git_repo, before, {"bill.go": "package shop\n", "bill_test.go": "package shop\n\ntype row struct{ n int }\n"})
    assert "`row` was moved but 1 reference(s) still use `row`" in said


def test_an_interface_with_a_name_may_lose_a_method_that_types_keep(git_repo) -> None:
    before = RUN.replace("package shop\n", "package shop\n\n" + NAMED, 1).replace(
        "h.(interface {\n\t\tLevel() int\n\t\tSetLevel(int)\n\t})", "h.(levels)"
    )
    after = before.replace("\tSetLevel(int)\n", "").replace("\tctrl.SetLevel(ctrl.Level() + 1)\n", "")
    assert _told(git_repo, {"handler.go": HANDLER, "run.go": before}, {"run.go": after}) == []


@pytest.mark.parametrize("named", [False, True], ids=["in place", "with a name"])
def test_a_call_of_a_method_that_the_interface_lost_is_told(git_repo, named: bool) -> None:
    before = (
        RUN
        if not named
        else RUN.replace("package shop\n", "package shop\n\n" + NAMED, 1).replace(
            "h.(interface {\n\t\tLevel() int\n\t\tSetLevel(int)\n\t})", "h.(levels)"
        )
    )
    after = before.replace("\t\tSetLevel(int)\n", "").replace("\tLevel() int\n\tSetLevel(int)\n}", "\tLevel() int\n}")
    [said] = _told(git_repo, {"handler.go": HANDLER, "run.go": before}, {"run.go": after})
    assert "SetLevel` was removed but 1 reference(s) still use `SetLevel`" in said


@pytest.mark.parametrize("above", ["", "// One line.\n// Another.\n\n"])
def test_no_name_in_the_graph_depends_on_a_line(tmp_path: Path, above: str) -> None:
    """Each kind of thing that shares its name, or has none, is known by where it is declared and by its turn there."""
    source = f"""package app

{above}func init() {{}}

func init() {{}}

func f() {{ type row struct{{}} }}

func g(x interface{{ Close() }}, y interface{{ Open(interface{{ Close() }}) }}) {{ type row struct{{}} }}

type box[T any] struct{{ c interface{{ Close() }} }}

func (b *box[T]) h(x any) {{ _ = x.(interface{{ Close() }}) }}

var _, a = 1, any(nil).(interface{{ Close() }})
"""
    ids = {n.id for n in link_module(tmp_path, {"f.go": source}).nodes() if n.file_path == "f.go"}
    named = {i.removeprefix("f.go:").rsplit(":", 1)[0] for i in ids}
    assert {n for n in named if "#" in n} == {
        "init#2",
        "row#2",
        "interface#g-1.Close",
        "interface#g-2.Open",
        "interface#g-3.Close",
        "interface#box-1.Close",
        "interface#box-h-1.Close",
        "interface#_-1.Close",
    }
