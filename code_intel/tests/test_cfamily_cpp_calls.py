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
from code_intel.tests.hermetic_git import GIT_SETTINGS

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
    "cc/log.h": """
        #pragma once
        namespace kv {
        class Log {
         public:
          Log(int level) {}
          int Stream() { return 0; }
        };
        class Sink {  // a second class with `Stream`: no fallback finds it
         public:
          int Stream() { return 1; }
        };
        }  // namespace kv
        #define KV_LOG(level) ::kv::Log(level).Stream()
    """,
    "cc/report.cc": """
        #include "log.h"
        namespace kv {
        void Report() { KV_LOG(2); }
        }  // namespace kv
    """,
    "cc/types.h": """
        #pragma once
        namespace kv {
        class MutexLock {
         public:
          explicit MutexLock(int* mu) {}
        };
        class Slice {
         public:
          Slice(const char* d) {}
          Slice(const Slice& other) {}
          void clear() {}
        };
        class Maker {
         public:
          Maker(int n) {}
        };
        class Impl {
         public:
          int count() { return 0; }
        };
        class Other {  // a second class with both names: no fallback finds them
         public:
          Impl* impl() { return nullptr; }
          int count() { return 1; }
        };
        class Registry {
         public:
          Impl* impl() { return impl_; }
          static auto Instance() -> Registry* { return nullptr; }
         private:
          Impl* impl_;
        };
        template <typename Char> class BasicView {
         public:
          int width() const { return 0; }
        };
        using View = BasicView<char>;
        typedef View ShortView;
        class Other2 {  // a second class with `width`: no fallback finds it
         public:
          int width() const { return 1; }
        };
        int Seed();
        class Child : public Maker {
         public:
          Child() : Maker(Seed()), size_(0) {}
         private:
          int size_;
        };
        }  // namespace kv
    """,
    "cc/open.cc": """
        #include <string>
        #include "types.h"
        namespace kv {
        int Seed() { return 1; }
        int Measure(ShortView v) { return v.width(); }
        int Total() { return Registry::Instance()->impl()->count(); }
        void Open(int* mu) {
          MutexLock l(mu);
          Slice("tmp");
          Maker* m = new Maker(3);
          std::string s;
          s.clear();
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
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS})
    db = root / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    graph = load_graph(db.parent)
    nodes = {n.id: n for n in graph.iter_nodes()}

    def written(node_id: str) -> str:
        n = nodes[node_id]
        return f"{(n.qualified_name or n.name).split('#')[0]}{' '.join((n.parameters or '').split())}"  # strip the overload number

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


def test_a_construction_calls_the_constructor_and_a_copy_constructor_comes_last(calls) -> None:
    """`T x(..)`, `T(..)` and `new T(..)` call T's constructor; of two taking one argument, `Slice("tmp")` converts a
    string rather than copying a Slice."""
    assert callees(calls, "kv::Open(int* mu)") == {
        "kv::MutexLock::MutexLock(int* mu)",
        "kv::Slice::Slice(const char* d)",
        "kv::Maker::Maker(int n)",
    }


def test_a_receiver_declared_with_a_type_from_outside_the_repository_gets_no_edge(calls) -> None:
    """`s.clear()` on a std::string is not `Slice::clear`, though Slice is the one repository class with a clear."""
    assert not any("clear" in callee for callee in callees(calls, "kv::Open(int* mu)"))


def test_a_constructor_s_initializers_call_the_base_constructor_and_what_their_arguments_call(calls) -> None:
    """`Child() : Maker(Seed()), size_(0)`: the base class's constructor, and `Seed`; a member's initializer names no
    class."""
    assert callees(calls, "kv::Child::Child()") == {"kv::Maker::Maker(int n)", "kv::Seed()"}


def test_a_call_s_result_is_typed_by_the_return_type_its_signature_writes(calls) -> None:
    """`Registry::Instance()->impl()->count()`: a trailing `-> Registry*`, then `Impl* impl()`."""
    assert callees(calls, "kv::Total()") == {"kv::Registry::Instance()", "kv::Registry::impl()", "kv::Impl::count()"}


def test_a_receiver_declared_through_an_alias_is_the_class_the_alias_names(calls) -> None:
    """`typedef View ShortView;` and `using View = BasicView<char>;`: `v.width()` is BasicView's."""
    assert callees(calls, "kv::Measure(ShortView v)") == {"kv::BasicView::width()"}


def test_a_macro_s_body_is_read_as_cpp_where_it_is_expanded(calls) -> None:
    """`KV_LOG(2)` expands to `::kv::Log(level).Stream()`: the constructor, and `Stream` on the temporary it makes."""
    assert callees(calls, "kv::Report()") == {"KV_LOG(level)", "kv::Log::Log(int level)", "kv::Log::Stream()"}
