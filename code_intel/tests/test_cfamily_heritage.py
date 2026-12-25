"""C++ heritage (L4, pipeline/languages/cfamily_heritage.py): which classes a class derives from, and which base
method each method overrides; and the oracle's heritage truth (eval/oracle/cfamily_scip.py)."""

from __future__ import annotations

import os
import subprocess
import textwrap

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.scip.decode import Document, ScipIndex, SymbolInfo
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.hermetic_git import GIT_SETTINGS
from eval.oracle.cfamily_scip import heritage

SHAPES = """
    #pragma once
    namespace geo {
    class Shape {
     public:
      virtual ~Shape() {}
      virtual double Area() const = 0;
      virtual void Draw(int scale) {}
      void Name() {}
    };
    class Square : public Shape {
     public:
      ~Square() override {}
      double Area() const override { return 1; }
      void Draw(int scale) { Shape::Draw(scale); }
      void Name() {}
    };
    using Base = Shape;
    class Circle : public Base {
     public:
      double Area() const { return 2; }
    };
    double Total(const Shape& s) { return s.Area(); }
    }  // namespace geo
"""


@pytest.fixture(scope="module")
def edges(tmp_path_factory) -> dict[str, set[tuple[str, str]]]:
    """EXTENDS and IMPLEMENTS edges by type, each end written as its qualified name."""
    pytest.importorskip("tree_sitter_cpp")
    from code_intel.graph_diff import load_graph

    root = tmp_path_factory.mktemp("heritage")
    files = {
        "geo/shapes.h": textwrap.dedent(SHAPES).lstrip(),
        "geo/main.cc": '#include "shapes.h"\n',
        "geo/a_shape_test.cc": "namespace geo {\nstruct Shape { int sides; };  // the test's own\n}  // namespace geo\n",
    }
    repo = write_repo(root / "repo", files)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS})
    db = root / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    graph = load_graph(db.parent)
    qual = {n.id: n.qualified_name or n.name for n in graph.iter_nodes()}
    found = {
        kind.value: {(qual[e.source_id], qual[e.target_id]) for e in graph.get_edges(edge_type=kind)}
        for kind in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS)
    }
    found["base files"] = {(e.target_id.split(":")[0], "") for e in graph.get_edges(edge_type=EdgeType.EXTENDS)}
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        tier = (e.metadata or {}).get("resolution_tier")
        found.setdefault("dispatch" if tier == "override_dispatch" else "calls", set()).add((qual[e.source_id], qual[e.target_id]))
    return found


def test_a_class_extends_the_classes_it_derives_from_through_aliases_too(edges) -> None:
    assert edges["EXTENDS"] == {("geo::Square", "geo::Shape"), ("geo::Circle", "geo::Shape")}


def test_a_method_implements_the_virtual_base_method_it_overrides(edges) -> None:
    """`override`, a name virtual in the base, `= 0` above, and destructors whatever their names; a non-virtual
    `Name` is hidden, not overridden."""
    assert edges["IMPLEMENTS"] == {
        ("geo::Square::~Square", "geo::Shape::~Shape"),
        ("geo::Square::Area", "geo::Shape::Area"),
        ("geo::Square::Draw", "geo::Shape::Draw"),
        ("geo::Circle::Area", "geo::Shape::Area"),
    }


def test_the_oracle_reads_heritage_from_the_implementation_relationships() -> None:
    """scip-clang records (class, base) and (method, overridden) as implementation relationships; a plain
    reference relationship is no heritage."""
    p = "cxx . . $ "
    doc = Document(
        "a.h",
        symbols=[
            SymbolInfo(p + "geo/Square#", relationships=[(p + "geo/Shape#", 2)]),
            SymbolInfo(p + "geo/Square#Area(1).", relationships=[(p + "geo/Shape#Area(1).", 3)]),
            SymbolInfo(p + "geo/Square#Name(2).", relationships=[(p + "geo/Shape#Name(2).", 1)]),
        ],
    )
    classes, methods = heritage(ScipIndex(documents=[doc]))
    assert classes == {(p + "geo/Square#", p + "geo/Shape#")}
    assert methods == {(p + "geo/Square#Area(1).", p + "geo/Shape#Area(1).")}


def test_a_base_named_like_a_source_file_s_own_class_is_the_header_s(edges) -> None:
    """A test file's local `struct Shape` shares the name; the header's class is the one other files derive from."""
    assert edges["base files"] == {("geo/shapes.h", "")}


def test_a_call_through_a_base_also_reaches_the_overrides(edges) -> None:
    """`s.Area()` on a `const Shape&` calls Shape::Area, and at run time any override: those edges are marked
    `override_dispatch`. `Shape::Draw(scale)` names its class and calls that method only."""
    assert ("geo::Total", "geo::Shape::Area") in edges["calls"]
    assert {(c, t) for c, t in edges["dispatch"] if c == "geo::Total"} == {
        ("geo::Total", "geo::Square::Area"),
        ("geo::Total", "geo::Circle::Area"),
    }
    assert ("geo::Square::Draw", "geo::Shape::Draw") in edges["calls"]
    assert not any(c == "geo::Square::Draw" for c, _ in edges["dispatch"])
