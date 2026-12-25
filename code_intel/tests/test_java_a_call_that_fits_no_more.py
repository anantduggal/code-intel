"""Java: a call that gives another number of arguments than the one method of its name takes is linked to it, since Java looks for the name first
and refuses the call then (JLS 15.12.1): whoever changes a method finds who has to change with it. Where a type can have another method of the
name that no file of the project shows, nothing is linked."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_java_plugin import needs_grammar

pytestmark = needs_grammar

LINKED = {
    "a method": "class P { int f(int a, int b) { return a; } }\nclass U { int go(P p) { return p.f(1); } }",
    "a static one": "class P { static int f(int a, int b) { return a; } }\nclass U { int go() { return P.f(1); } }",
    "its own": "class U { int f(int a, int b) { return a; } int go() { return f(1); } }",
    "of the class around": "class P { int f(int a, int b) { return a; } class U { int go() { return f(1); } } }",
    "of a base": "class B { int f(int a, int b) { return a; } }\nclass P extends B { }\nclass U { int go(P p) { return p.f(1); } }",
    "one by a static import of all": "import static q.Q.*;\nclass U { int go() { return f(1); } }",
    "one by a static import": "import static q.Q.f;\nclass U { int go() { return f(1); } }",
    "a constructor": "class P { P(int a, int b) { } }\nclass U { P go() { return new P(1); } }",
}
NOT_LINKED = {
    "two of the name": "class P { int f(int a, int b) { return a; } int f() { return 1; } }\nclass U { int go(P p) { return p.f(1); } }",
    "a base outside the project": "class P extends lib.Base { int f(int a, int b) { return a; } }\nclass U { int go(P p) { return p.f(1); } }",
    "an interface outside the project": "class P implements lib.Has { int f(int a, int b) { return a; } }\nclass U { int go(P p) { return p.f(1); } }",
    "two in the class within, one around": "class P { int f(int a, int b) { return a; } class U { int f() { return 1; } int f(int a, int b, int c) { return 1; } "
    "int go() { return f(1, 2, 3, 4); } } }",
    "a base outside the project, within a class that has the name": "class P { int f(int a, int b) { return a; } class U extends lib.Base { "
    "int go() { return f(1); } } }",
    "an unnamed class of a type outside the project": "class P { int f(int a, int b) { return a; } Object go() { return new lib.Listener() { "
    "int gone() { return f(1); } }; } }",
    "a static import beside a base outside the project": "import static q.Q.f;\nclass U extends lib.Base { int go() { return f(1); } }",
    "a class of the JDK without a name, within a class that has the name": "class P { void f(int a, int b) { } Object go() { return new "
    "javax.swing.JFrame() { void going() { f(); } }; } }",
    "a record's own constructor": "record P(int a, int b) { P(int a) { this(a, 0); } }\nclass U { P go() { return new P(1, 2); } }",
    "a record's own reader": "record P(int a) { int a(int more) { return more; } }\nclass U { int go(P p) { return p.a(); } }",
    "an enum's own": 'enum P { A; static P valueOf(String s, int n) { return A; } }\nclass U { P go() { return P.valueOf("A"); } }',
    "one that every object has": "class P { boolean equals(int a, int b) { return true; } }\nclass U { boolean go(P p) { return p.equals(p); } }",
    "a constructor that Lombok writes": "import lombok.AllArgsConstructor;\n@AllArgsConstructor\nclass P { int a; int b; P(int a) { this.a = a; } }\n"
    "class U { P go() { return new P(1, 2); } }",
    "a reader that Lombok writes": "import lombok.*;\nclass P { @Getter int a; int getA(int more) { return more; } }\nclass U { int go(P p) { return p.getA(); } }",
    "one that a syntax error hides": "class U { int go(P p) { return p.f(1); } }\nclass P { int f(int a, int b) { return a; } int f int a) { return 1; } }",
    "Lombok without an import": "@lombok.Data\nclass P { int a; int getA(int more) { return more; } }\nclass U { int go(P p) { return p.getA(); } }",
}


def _callers(tmp_path: Path, code: str) -> list[tuple[str, str]]:
    other = "package q;\npublic class Q { public static int f(int a, int b) { return a; } }\n"
    graph = build_graph(tmp_path, {"src/main/java/P.java": code + "\n", "src/main/java/q/Q.java": other})
    return [
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in graph.iter_edges()
        if e.type == EdgeType.CALLS and ".go" in e.source_id
    ]


@pytest.mark.parametrize("case", LINKED)
def test_the_one_method_of_the_name_is_linked(tmp_path: Path, case: str) -> None:
    assert len(_callers(tmp_path, LINKED[case])) == 1


def test_a_constructor_that_calls_the_other_one_is_linked_to_it(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {"src/main/java/P.java": "class P { P(int a, int b) { } P() { this(1); } }\n"})
    calls = [(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == EdgeType.CALLS]
    assert len(calls) == 1 and calls[0][0] != calls[0][1], calls


@pytest.mark.parametrize("case", NOT_LINKED)
def test_nothing_is_linked_where_another_one_can_be_meant(tmp_path: Path, case: str) -> None:
    assert _callers(tmp_path, NOT_LINKED[case]) == []
