"""Go: what still uses a name that a change took away, in ``code-intel diff-impact`` from end to end."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.cli_graph.render import Out, render_report
from code_intel.mcp.tools.diff_impact import _removed_lines
from code_intel.pr.markdown import render_markdown
from code_intel.pr.report import build_report
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_tier_rule import _built

pytest.importorskip("tree_sitter_go")

MOD = {"go.mod": "module tiny\n\ngo 1.24\n"}


def _report(tmp_path: Path, before: dict[str, str], after: dict[str, str]) -> dict:
    root = tmp_path / "repo"
    write_repo(root, before)
    git(root, "commit", "-q", "-m", "before")
    for path in before.keys() - after.keys():
        (root / path).unlink()
    return build_report(_built(tmp_path, after), str(root), "HEAD~1..HEAD")


def _told(
    tmp_path: Path, files: dict[str, str], edit: tuple[str, str] = ("Price", "Cost"), in_file: str = "lib/lib.go"
) -> dict[str, dict[str, set]]:
    """What the report says of the lines that name what is gone from a file: by file, those that break and those that are unclear."""
    return _lines(_report(tmp_path, {**MOD, **files}, {**MOD, **files, in_file: files[in_file].replace(*edit)}))


def _lines(report: dict) -> dict[str, dict[str, set]]:
    out: dict[str, dict[str, set]] = {"breaks": {}, "unclear": {}}
    for gone in report["removed"]:
        for said, key in (("breaks", "referenced_by"), ("unclear", "unclear")):
            for ref in gone[key]:
                out[said].setdefault(ref["file_path"], set()).update((line, ref.get("where", "")) for line in ref["lines"])
    return out


@pytest.mark.parametrize("declared", ["func Price() int { return 2 }", "type Price int", "type Price struct{ n int }"])
def test_each_place_that_uses_it_breaks(tmp_path: Path, declared: str) -> None:
    """In its package, in its tests, in those from outside, and where another package takes it, under whatever name."""
    use = "Price()" if declared.startswith("func") else "Price{}" if "struct" in declared else "Price(1)"
    files = {
        "lib/lib.go": f"package lib\n\n{declared}\n",
        "lib/near.go": f"package lib\n\nfunc near() {{ _ = {use} }}\n",
        "lib/near_test.go": f"package lib\n\nfunc tested() {{ _ = {use} }}\n",
        "lib/far_test.go": f'package lib_test\n\nimport "tiny/lib"\n\nfunc tested() {{ _ = lib.{use} }}\n',
        "main.go": f'package main\n\nimport "tiny/lib"\n\nfunc main() {{ _ = lib.{use} }}\n',
        "named/named.go": f'package named\n\nimport own "tiny/lib"\n\nfunc Use() {{ _ = own.{use} }}\n',
    }
    told = _told(tmp_path, files)
    assert told["breaks"] == {
        "lib/near.go": {(3, "")},
        "lib/near_test.go": {(3, "")},
        "lib/far_test.go": {(5, "")},
        "main.go": {(5, "")},
        "named/named.go": {(5, "")},
    }
    assert not told["unclear"]


@pytest.mark.parametrize(
    ("also", "use"),
    [
        ("func Cost() int { return 2 }\n\nvar Price = Cost", "Price()"),  # held by a variable
        ("func Cost() int { return 2 }\n\nfunc Price() int { return 3 }", "Price()"),  # in another file of the package
        ("", "func(Price func() int) int { return Price() }(nil)"),  # a name of the function itself
        ("type box struct{ Price int }", "box{Price: 1}.Price"),
    ],
)
def test_a_line_that_goes_on_working_is_not_told(tmp_path: Path, also: str, use: str) -> None:
    files = {
        "lib/lib.go": "package lib\n\nfunc Price() int { return 2 }\n",
        "lib/more.go": "package lib\n",
        "lib/near.go": f"package lib\n\nfunc near() {{ _ = {use} }}\n",
    }
    after = {**files, "lib/lib.go": "package lib\n", "lib/more.go": f"package lib\n\n{also}\n"}
    removed = _report(tmp_path, {**MOD, **files}, {**MOD, **after})["removed"]
    assert not [ref for gone in removed for key in ("referenced_by", "unclear") for ref in gone[key]]


def test_a_type_that_is_a_function_now_breaks_who_uses_it(tmp_path: Path) -> None:
    files = {
        "lib/lib.go": "package lib\n\ntype Price struct{ N int }\n",
        "lib/near.go": "package lib\n\nfunc near(p Price) int { return p.N }\n",
    }
    told = _told(tmp_path, files, ("type Price struct{ N int }", "func Price(n int) int { return n }"))
    assert told == {"breaks": {"lib/near.go": {(3, "")}}, "unclear": {}}


def test_a_type_that_goes_on_under_its_old_name_is_not_told(tmp_path: Path) -> None:
    files = {
        "lib/lib.go": "package lib\n\ntype Price struct{ n int }\n",
        "lib/near.go": "package lib\n\ntype basket struct{ Price }\n",
    }
    assert _told(tmp_path / "alias", files, ("type Price struct", "type Price = Cost\n\ntype Cost struct")) == {"breaks": {}, "unclear": {}}
    assert _told(tmp_path / "gone", files)["breaks"] == {"lib/near.go": {(3, "")}}, "and one that embeds it breaks"


def test_a_name_that_one_system_loses_says_which(tmp_path: Path, capsys) -> None:
    files = {
        "lib/lib_linux.go": "package lib\n\nfunc Price() int { return 2 }\n",
        "lib/lib_windows.go": "package lib\n\nfunc Price() int { return 3 }\n",
        "main.go": 'package main\n\nimport "tiny/lib"\n\nfunc main() { _ = lib.Price() }\n',
        "on_linux.go": 'package main\n\nimport "tiny/lib"\n\nfunc also() { _ = lib.Price() }\n',
    }
    after = {**files, "lib/lib_windows.go": files["lib/lib_windows.go"].replace("Price", "Cost")}
    report = _report(tmp_path, {**MOD, **files}, {**MOD, **after})
    assert _lines(report) == {"breaks": {"main.go": {(5, " on windows")}}, "unclear": {}}
    render_report(Out(), report, 20)
    for shown in (capsys.readouterr().out, render_markdown(report), "\n".join(_removed_lines(report["removed"], True))):
        assert "main.go:5 on windows" in shown.replace("`", "")


LIB = {"lib/lib.go": "package lib\n\nfunc Price() int { return 2 }\n"}
GONE = {"lib/lib.go": "package lib\n"}


def _main(path: str = "tiny/lib") -> str:
    return f'package main\n\nimport "{path}"\n\nfunc main() {{ _ = lib.Price() }}\n'


def test_a_module_that_gets_a_new_path_in_the_same_change(tmp_path: Path) -> None:
    """As with every major version: who imports it by the new path uses the name as well."""
    before = {**MOD, **LIB, "main.go": _main()}
    after = {"go.mod": "module tiny/v2\n\ngo 1.24\n", **GONE, "main.go": _main("tiny/v2/lib")}
    assert _lines(_report(tmp_path, before, after)) == {"breaks": {"main.go": {(5, "")}}, "unclear": {}}


def test_a_package_that_moves_to_another_folder_in_the_same_change(tmp_path: Path) -> None:
    near = "package lib\n\nfunc near() { _ = Price() }\n"
    rest = "".join(f"\nfunc other{n}() int {{ return {n} }}\n" for n in range(9))  # so that git sees one file that moved
    before = {**MOD, "lib/lib.go": LIB["lib/lib.go"] + rest, "lib/near.go": near + rest.replace("other", "more"), "main.go": _main()}
    after = {**MOD, "in/lib/lib.go": "package lib\n" + rest, "in/lib/near.go": before["lib/near.go"], "main.go": _main("tiny/in/lib")}
    assert _lines(_report(tmp_path, before, after))["breaks"] == {"main.go": {(5, "")}, "in/lib/near.go": {(3, "")}}


def test_without_a_go_mod_a_use_from_outside_is_unclear(tmp_path: Path) -> None:
    files = {**LIB, "main.go": _main("example.com/tiny/lib"), "lib/near.go": "package lib\n\nfunc near() { _ = Price() }\n"}
    assert _lines(_report(tmp_path, files, {**files, **GONE})) == {"breaks": {"lib/near.go": {(3, "")}}, "unclear": {"main.go": {(5, "")}}}


@pytest.mark.parametrize(
    ("beside", "said"),
    [
        ({"tools/go.mod": "module tools\n\ngo 1.24\n\nrequire tiny v1.2.0\n"}, "unclear"),  # it goes on with the one that is published
        ({"tools/go.mod": "module tools\n\ngo 1.24\n\nrequire tiny v1.2.0\n\nreplace tiny => ../\n"}, "breaks"),
        ({"tools/go.mod": "module tools\n\ngo 1.24\n\nrequire tiny v1.2.0\n\nreplace tiny v1.2.0 => ./..\n"}, "breaks"),
        ({"tools/go.mod": "module tools\n\ngo 1.24\n\nrequire tiny v1.2.0\n\nreplace tiny => ../fork\n"}, "unclear"),
        ({"tools/go.mod": "module tools\n\ngo 1.24\n", "go.work": "go 1.24\n\nuse (\n\t.\n\t./tools\n)\n"}, "breaks"),
        ({"tools/go.mod": "module tools\n\ngo 1.24\n", "go.work": "go 1.24\n\nuse ./tools\nuse .\n"}, "breaks"),
        ({"tools/go.mod": "module tools\n\ngo 1.24\n\nrequire tiny v1.2.0\n", "go.work": "go 1.24\n\nuse ./tools\n"}, "unclear"),
    ],
    ids=["published", "replaced", "that version replaced", "by a fork", "a workspace", "in single lines", "a workspace without it"],
)
def test_another_module_of_the_project_breaks_where_it_reads_these_files(tmp_path: Path, beside: dict[str, str], said: str) -> None:
    files = {**MOD, **LIB, **beside, "tools/main.go": _main()}
    told = _lines(_report(tmp_path, files, {**files, **GONE}))
    assert told == {"breaks": {}, "unclear": {}, said: {"tools/main.go": {(5, "")}}}


def test_a_system_that_gets_the_function_of_the_others(tmp_path: Path) -> None:
    """That one did not change, so nobody else tells of it."""
    files = {
        **MOD,
        "lib/price_linux.go": "package lib\n\nfunc Price() int { return 2 }\n",
        "lib/price_other.go": "//go:build !linux\n\npackage lib\n\nfunc Price(n int) int { return n }\n",
        "main_linux.go": _main(),
        "main_other.go": "//go:build !linux\n\n" + _main().replace("Price()", "Price(1)"),
    }
    after = {**files, "lib/price_other.go": files["lib/price_other.go"].partition("\n\n")[2]}
    del after["lib/price_linux.go"]
    assert _lines(_report(tmp_path, files, after)) == {"breaks": {"main_linux.go": {(5, "")}}, "unclear": {}}


def test_a_function_that_takes_something_else_now_is_told_once(tmp_path: Path) -> None:
    """Among those whose parameters changed, not among the names that went."""
    files = {**MOD, **LIB, "main.go": _main()}
    after = {**files, "lib/lib.go": "package lib\n", "lib/more.go": "package lib\n\nfunc Price(n int) int { return n }\n"}
    report = _report(tmp_path, files, after)
    assert _lines(report) == {"breaks": {}, "unclear": {}}
    assert [row["name"] for row in report["tiers"]["will_break"]] == ["main"]
