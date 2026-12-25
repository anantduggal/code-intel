"""The header of a method names its type, and a field can have the type that it is in: no user, and no line of which nobody knows what is meant."""

from __future__ import annotations

import json

import pytest

from code_intel.tests.differential import Repo, build
from code_intel.tests.test_every_call_place import _asked, _db, _told

FILES = {
    "go.mod": "module shop\n\ngo 1.22\n",
    "crate.go": (
        "package shop\n\ntype Crate struct {\n\tnext *Crate\n\tkg   int\n}\n\nfunc (c *Crate) Weigh() int { return c.kg }\n\n"
        "func use(c Crate) int { return c.Weigh() }\n"
    ),
    "more.go": "package shop\n\nfunc (c Crate) Empty() bool { return c.kg == 0 }\n",
    "load.go": (
        'package shop\n\nimport "example.com/gone"\n\ntype Load struct{}\n\nfunc (l *Load) Same(x gone.Load) bool { return true }\n\n'
        "func (l *Load) Lift() {}\n\nfunc far(x gone.Load) {}\n"
    ),
    "disk_linux.go": "package shop\n\ntype Disk struct{}\n\nfunc (d *Disk) Spin() {}\n",
    "disk_windows.go": "package shop\n\ntype Disk struct{}\n\nfunc (d *Disk) Spin() {}\n",
    "port_linux.go": "package shop\n\ntype Port struct{}\n",
    "port_windows.go": "package shop\n\ntype Port struct{}\n",
    "port_linux_arm64.go": "package shop\n\nfunc (p *Port) Open() {}\n",
    "leaf.py": "from __future__ import annotations\n\n\nclass Leaf:\n    parent: Leaf | None = None\n",
    "package.json": '{"name": "shop"}\n',
    "branch.ts": "export class Branch {\n  parent: Branch | null = null\n}\n",
    "twig.ts": (
        "export function cut(n: number) {\n  return n\n}\nclass Twig {\n  long = cut(1)\n}\nclass Bough {\n  long = cut(2)\n  first: Twig | null = null\n}\n"
    ),
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub struct Link {\n    pub next: Option<Box<Link>>,\n}\n",
}


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Repo:
    repo = Repo(tmp_path_factory.mktemp("itself") / "repo")
    for name, text in FILES.items():
        repo.write(name, text)
    repo.commit("shop")
    build(repo.path, _db(repo), incremental=False)
    return repo


@pytest.mark.parametrize(
    ("asked", "inside", "open_"),
    [
        ("crate.go:Crate:Class", [["crate.go", 4], ["crate.go", 8], ["more.go", 3]], []),
        ("load.go:Load:Class", [["load.go", 9]], [["load.go", 7], ["load.go", 11]]),  # beside its own the header of `Same` has another one
        ("disk_linux.go:Disk:Class", [["disk_linux.go", 5]], []),  # the other header is of the type for Windows
        ("port_linux.go:Port:Class", [], [["port_linux_arm64.go", 3]]),  # the graph has the method at one of the two, by chance
        ("port_windows.go:Port:Class", [], [["port_linux_arm64.go", 3]]),
        ("leaf.py:Leaf:Class", [["leaf.py", 5]], []),
        ("branch.ts:Branch:Class", [["branch.ts", 2]], []),
        ("src/lib.rs:Link:Class", [["src/lib.rs", 2]], []),
    ],
    ids=[
        "Go",
        "another one in the header",
        "one for each system",
        "its method in a third file",
        "of the other system",
        "Python",
        "TypeScript",
        "Rust",
    ],
)
def test_where_its_own_method_or_field_begins_is_inside_itself(
    shop: Repo, asked: str, inside: list[list[str | int]], open_: list[list[str | int]]
) -> None:
    impact, callers = (json.loads(_asked(shop, command, asked, "--json")) for command in ("impact", "callers"))
    assert (impact["inside_itself"], list(impact["lines_without_a_link"].values()), impact["whole"]) == (
        inside,
        [open_] if open_ else [],
        not open_,
    )
    assert (callers["inside_itself"], [[each["file_path"], each["line"]] for each in callers["lines_without_a_link"]]) == (inside, open_)


def test_both_tools_tell_it_in_the_same_words(shop: Repo) -> None:
    told = "\nInside itself: crate.go: 4, 8; more.go: 3"
    for said in (_told(shop, tool, symbol="Crate") for tool in ("callers", "impact")):
        assert told in said and "no link says" not in said
    assert "Whole" in _told(shop, "impact", symbol="Crate")
    alone = _told(shop, "impact", symbol="Leaf")  # nobody uses it
    assert "Inside itself: leaf.py: 5" in alone and "No other line of code, settings or scripts in the project names it" in alone


def test_a_field_of_another_type_in_the_answer_hides_no_user(shop: Repo) -> None:
    """Both classes use ``cut``, and the field of the one has the type of the other: its line is one that may use ``Twig``."""
    impact = json.loads(_asked(shop, "impact", "twig.ts:cut:Function", "--json"))
    assert impact["lines_without_a_link"] == {"Twig": [["twig.ts", 9]]} and not impact["whole"]
