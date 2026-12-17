"""C++ calls (L3, pipeline/languages/cfamily_cpp_calls.py): which function or method a call reaches, through the
caller's scopes, a receiver's declared type, a base class, or an overload's arity."""

from __future__ import annotations

import os
import subprocess
import textwrap

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import write_repo

FILES = {
    "cc/iter.h": """
        #pragma once
        namespace kv {
        class Iter {
         public:
          virtual void Next() = 0;
          bool Valid() const { return true; }
        };
        class Base {
         public:
          void Log(const char* m) {}
        };
        }  // namespace kv
    """,
    "cc/db.h": """
        #pragma once
        #include <memory>
        #include "iter.h"
        namespace kv {
        class DB : public Base {
         public:
          void Get(int k);
          void Get(int k, int v);
          void Scan();
         private:
          Iter* iter_;
          std::unique_ptr<Iter> owned_;
        };
        int Free(int x);
        }  // namespace kv
    """,
    "cc/db.cc": """
        #include "db.h"
        namespace kv {
        int Free(int x) { return x; }
        void DB::Get(int k) { Get(k, 0); }
        void DB::Get(int k, int v) { Free(k + v); }
        void DB::Scan() {
          iter_->Next();
          owned_->Next();
          Iter* local = iter_;
          local->Valid();
          this->Get(1);
          Log("scan");
          kv::Free(2);
          unknown_->Run();
        }
        }  // namespace kv
    """,
}


@pytest.fixture(scope="module")
def calls(tmp_path_factory) -> set[tuple[str, str]]:
    """Each CALLS edge as (caller, callee), each written as its qualified name and parameters."""
    pytest.importorskip("tree_sitter_cpp")
    from code_intel.graph_diff import load_graph

    root = tmp_path_factory.mktemp("cpp_calls")
    repo = write_repo(root / "repo", {rel: textwrap.dedent(text).lstrip() for rel, text in FILES.items()})
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
    db = root / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    graph = load_graph(db.parent)
    nodes = {n.id: n for n in graph.iter_nodes()}

    def written(node_id: str) -> str:
        n = nodes[node_id]
        return f"{(n.qualified_name or n.name).split('#')[0]}{' '.join((n.parameters or '').split())}"  # an overload's id has #line

    return {(written(e.source_id), written(e.target_id)) for e in graph.get_edges(edge_type=EdgeType.CALLS)}


def callees(calls, caller: str) -> set[str]:
    return {callee for c, callee in calls if c == caller}


def test_a_name_is_looked_up_from_the_caller_s_scopes_inward_out(calls) -> None:
    """`Free(..)` in `kv::DB::Get` is `kv::Free`; `kv::Free(..)` is too, written qualified."""
    assert "kv::Free(int x)" in callees(calls, "kv::DB::Get(int k, int v)")
    assert "kv::Free(int x)" in callees(calls, "kv::DB::Scan()")


def test_of_overloads_the_one_taking_as_many_arguments_is_called(calls) -> None:
    assert callees(calls, "kv::DB::Get(int k)") == {"kv::DB::Get(int k, int v)"}
    assert "kv::DB::Get(int k)" in callees(calls, "kv::DB::Scan()")  # this->Get(1)


def test_a_method_is_found_by_its_receiver_s_declared_type(calls) -> None:
    """A field (`iter_`), a field holding a smart pointer (`owned_`) and a local (`local`) are typed by their
    declarations; a virtual call reaches the method of the declared type, as the compiler resolves it."""
    scan = callees(calls, "kv::DB::Scan()")
    assert {"kv::Iter::Next()", "kv::Iter::Valid()"} <= scan


def test_an_inherited_method_is_found_in_the_base_class(calls) -> None:
    assert "kv::Base::Log(const char* m)" in callees(calls, "kv::DB::Scan()")


def test_a_receiver_of_unknown_type_with_a_name_no_class_has_gets_no_edge(calls) -> None:
    assert not any("Run" in callee for callee in callees(calls, "kv::DB::Scan()"))
