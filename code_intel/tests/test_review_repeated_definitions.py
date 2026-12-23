"""A header edit must not rename a later definition of the same symbol."""

import pytest

from code_intel.review.engine import review
from code_intel.review.snapshot import build_graph

# Both JVM overloads use the simple name Date. Keep the Int overload when removing
# the second Date so the remaining methods still have overload keys.
CASES = [
    (
        "src/lib.rs",
        "rust",
        "pub struct Box2<T>(T);\nimpl Box2<i32> { pub fn total(&self) -> i32 { self.0 } }\n",
        "impl Box2<u8> { pub fn total(&self) -> u8 { self.0 } }\n",
        "",
    ),
    (
        "Box2.java",
        "java",
        "public class Box2 {\n public int total(int x) { return x; }\n public int total(java.util.Date d) { return 1; }\n",
        " public int total(java.sql.Date d) { return 2; }\n",
        "}\n",
    ),
    (
        "Box2.kt",
        "kotlin",
        "class Box2 {\n fun total(x: Int) = x\n fun total(d: java.util.Date) = 1\n",
        " fun total(d: java.sql.Date) = 2\n",
        "}\n",
    ),
    (
        "box.c",
        "c",
        "#if LARGE\nint total(void) { return 1; }\n",
        "#else\nint total(void) { return 2; }\n",
        "#endif\n",
    ),
    (
        "box.cpp",
        "cpp",
        "int total(int x) { return x; }\n",
        "double total(double x) { return x; }\n",
        "",
    ),
]


@pytest.mark.parametrize(("path", "grammar", "before", "second", "after"), CASES, ids=[c[1] for c in CASES])
def test_shift_then_remove_repeated_definition(git_repo, path, grammar, before, second, after):
    pytest.importorskip("tree_sitter_" + grammar)
    repo = git_repo()
    if grammar == "rust":
        repo.write("Cargo.toml", '[package]\nname = "boxes"\nversion = "0.1.0"\nedition = "2021"\n')
    original = before + second + after
    repo.write(path, original)
    repo.commit("two definitions")
    header = "// boxes\n// and their totals\n"
    repo.write(path, header + original)
    repo.commit("add two comment lines")
    shifted = review(repo.path, "HEAD~1..HEAD")
    assert not shifted.problems
    assert not [f for f in shifted.findings if f.rule == "public-api-break"]
    assert not [c for c in shifted.changed if c.name == "total" and c.change != "modified"]
    nodes = [n for n in build_graph(repo.path, None).iter_nodes() if n.name == "total"]
    (repeated,) = [n for n in nodes if "#2:" in n.id]
    assert repeated.qualified_name and repeated.qualified_name.endswith("#2")

    repo.write(path, header + before + after)
    repo.commit("drop only the second definition")
    removal = review(repo.path, "HEAD~1..HEAD")
    assert not removal.problems
    assert [c.id for c in removal.changed if c.change == "removed" and c.name == "total"] == [repeated.id]
    if grammar == "rust":
        assert any(f.rule == "public-api-break" and f.symbol == repeated.id for f in removal.findings)
