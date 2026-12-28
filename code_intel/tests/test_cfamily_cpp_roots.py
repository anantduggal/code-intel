"""C++ dead code (pipeline/languages/cfamily_cpp_roots.py, decision 0060): a function or method is alive when a root
or a live use reaches it. The roots are virtual methods, overrides, a library's API and `main`. A use is any name a
live body writes, since a receiver's type is often unknown. Constructors, destructors, operators and templates, which
the language calls where no name is written, are not judged."""

from __future__ import annotations

import os
import subprocess
import textwrap

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.hermetic_git import GIT_SETTINGS

FILES = {
    "ctor.cpp": """
        static void target() {}
        struct S {
          S() try : a(0) {
            struct L { void inner() { target(); } };
          } catch (...) {}
          int a;
        };
        static void called() {}
        auto factory = [] {
          struct Local {
            Local() try : a(0) {
              struct Nested { void use() { called(); } };
            } catch (...) {}
            int a;
          };
        };
    """,
    "include/lib/api.h": """
        #pragma once
        namespace lib {
        class Api {
         public:
          Api();
          void Used();
          void Unused();
          bool operator==(const Api& o) const;
         private:
          void Hidden();
        };
        int lib_entry();
        }
    """,
    "src/impl.cc": """
        #include "lib/api.h"
        namespace lib {
        Api::Api() {}
        void Api::Used() {}
        void Api::Unused() {}
        void Api::Hidden() {}
        bool Api::operator==(const Api& o) const { return true; }
        int lib_entry() { return 1; }
        }
    """,
    "src/engine.h": """
        #pragma once
        #define EXPORT __attribute__((visibility("default")))
        class Base {
         public:
          virtual void Run() = 0;
          virtual void Stop();
          void Helper();
        };
        class Impl : public Base {
         public:
          void Run() override;
        };
        class EXPORT Exported {
         public:
          void Pub();
        };
        struct Worker {
          static void Entry(void* arg);
          static void Spare(void* arg);
        };
        template <typename T> T Twice(T v) { return v + v; }
    """,
    "src/engine.cc": """
        #include "engine.h"
        void Base::Stop() {}
        void Base::Helper() {}
        void Impl::Run() {}
        void Exported::Pub() {}
        void Worker::Entry(void* arg) {}
        void Worker::Spare(void* arg) {}
    """,
    "src/main.cc": """
        #include <thread>
        #include "engine.h"
        #include "lib/api.h"
        static int unused_static() { return 2; }
        namespace {
        int unused_in_anonymous() { return 3; }
        }
        static void Go(Base* b) { b->Stop(); }
        int main() {
          std::thread t(Worker::Entry, nullptr);
          lib::Api api;
          api.Used();
          Impl impl;
          Go(&impl);
          return 0;
        }
    """,
}


@pytest.fixture(scope="module")
def nodes(tmp_path_factory) -> dict[str, dict]:
    """The C++ symbols' metadata, by `path:qualified name`."""
    pytest.importorskip("tree_sitter_cpp")
    from code_intel.graph_diff import load_graph

    root = tmp_path_factory.mktemp("cpp_roots")
    repo = write_repo(root / "repo", {rel: textwrap.dedent(text).lstrip() for rel, text in FILES.items()})
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS})
    db = root / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    graph = load_graph(db.parent)
    return {n.id.rsplit(":", 1)[0]: n.metadata or {} for n in graph.iter_nodes() if (n.metadata or {}).get("language") == "cpp"}


def status(nodes, *names: str) -> dict[str, str | None]:
    return {name: nodes[name].get("dead_status") for name in names}


def test_unused_functions_and_methods_nothing_exports_are_dead(nodes) -> None:
    dead = ("src/main.cc:unused_static", "src/main.cc:unused_in_anonymous", "src/engine.cc:Base::Helper", "src/impl.cc:lib::Api::Hidden")
    assert status(nodes, *dead) == dict.fromkeys(dead, "dead")


def test_main_and_what_it_uses_by_any_name_are_alive(nodes) -> None:
    """`api.Used()` and `b->Stop()` are calls on receivers; `std::thread t(Worker::Entry, ..)` reads, to the grammar,
    as a function `t` whose parameter has the type `Worker::Entry`: each keeps the method of that name."""
    alive = ("src/main.cc:main", "src/main.cc:Go", "src/impl.cc:lib::Api::Used", "src/engine.cc:Worker::Entry")
    assert status(nodes, *alive) == dict.fromkeys(alive, "alive")
    assert status(nodes, "src/engine.cc:Worker::Spare") == {"src/engine.cc:Worker::Spare": "dead"}


def test_virtual_methods_and_overrides_are_roots(nodes) -> None:
    assert nodes["src/engine.cc:Base::Stop"]["dead_code_root"] == "alive_protocol: virtual in Base, held by its vtable"
    assert status(nodes, "src/engine.cc:Impl::Run") == {"src/engine.cc:Impl::Run": "alive"}  # it overrides Base::Run


def test_a_library_api_is_a_root_public_header_or_export_macro(nodes) -> None:
    assert nodes["src/impl.cc:lib::Api::Unused"]["dead_code_root"].startswith("alive_public_api: a public method of lib::Api")
    assert nodes["src/impl.cc:lib::lib_entry"]["dead_code_root"] == "alive_public_api: named in include/lib/api.h, a public header"
    assert nodes["src/engine.cc:Exported::Pub"]["dead_code_root"] == "alive_public_api: a public method of Exported, exported with EXPORT"


def test_constructors_operators_and_templates_are_not_judged(nodes) -> None:
    for name in ("src/impl.cc:lib::Api::Api", "src/impl.cc:lib::Api::operator==", "src/engine.h:Twice"):
        assert "dead_status" not in nodes[name], name


@pytest.mark.parametrize(("name", "line"), [("target", 4), ("called", 12)])
def test_nested_method_in_a_constructor_try_block_keeps_its_use(nodes, name, line) -> None:
    """The outer constructor can be a symbol (S) or local to a lambda (Local)."""
    assert "ctor.cpp:S::S" in nodes and "ctor.cpp:Local::Local" not in nodes
    target = nodes[f"ctor.cpp:{name}"]
    assert target["dead_status"] == "alive"
    assert target["alive_reason"] == f"alive_reference: named at file scope, ctor.cpp:{line}"


def test_generated_table_keeps_callbacks_without_climbing_back_from_every_row(tmp_path, monkeypatch) -> None:
    """With #line between rows the grammar nests the table and inserts missing identifiers."""
    pytest.importorskip("tree_sitter_cpp")
    from tree_sitter import Node as SyntaxNode

    from code_intel.constants import NodeKind
    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Node
    from pipeline.languages.base import RepoCtx
    from pipeline.languages.cfamily import CppPlugin
    from pipeline.languages.cfamily_roots import Collector
    from pipeline.symbol_table import SymbolTable

    getter = vars(SyntaxNode)["parent"]
    seen = set()

    def parent(node):
        # Even one lookup for a missing name can search the whole tree. A real use needs at most its immediate parent.
        assert node.start_byte < node.end_byte
        assert node not in seen
        seen.add(node)
        return getter.__get__(node)

    collect = Collector.file

    def count_parents(self, f):
        seen.clear()
        with monkeypatch.context() as patch:
            patch.setattr(SyntaxNode, "parent", property(parent))
            collect(self, f)
        if f.rel == "words.cpp":
            assert not seen

    monkeypatch.setattr(Collector, "file", count_parents)
    (tmp_path / "main.cpp").write_text(
        "struct S {\n  STDMETHOD_ { return 4; }\n};\n#define JOIN(a,b) a ## b\n#define NOTHING() JOIN(,)\nvoid ignore() { NOTHING(); }\n"
        "void other() {}\n#if flag\n#define A(f) f\n#define B(f) f\n#define C(f) f\n#define D(f) f\n"
        "#elif other\nvoid (*after)() = other;\n#endif\n"
    )
    for n in (32, 64):
        rows = [f'#line {i} "words.gperf"\n{{"w{i}", keep}},' if i % 7 == 6 else '{"", keep},' for i in range(n)]
        (tmp_path / "words.cpp").write_text(
            "void keep() {}\nvoid flag() {}\nvoid guard() {}\nvoid branch() {}\n"
            "#if flag && 1\nvoid (*cb)() = branch;\n#elif guard\n#endif\n#ifdef guard\n#endif\n"
            "void use_last() {}\n#define PICK(x) use_##x\nstruct W { const char *name; void (*cb)(); };\nstatic const W words[] = {\n"
            + "\n".join(rows)
            + '\n{"end", PICK(last)},\n};\n'
        )
        graph, symbols, ctx, cpp = KnowledgeGraph(), SymbolTable(), RepoCtx("app", tmp_path), CppPlugin()
        for path in ("main.cpp", "words.cpp"):
            graph.add_node(Node(path, path, NodeKind.FILE, path))
        cpp.parse(graph, symbols, ctx)
        assert any(node.kind == NodeKind.METHOD and not node.name for node in graph.iter_nodes())
        cpp.trace_calls(graph, symbols, ctx)
        roots = {node.name: (node.metadata or {}).get("dead_code_root") for node in graph.iter_nodes()}
        assert roots["keep"] == "alive_reference: named at file scope, words.cpp:15"
        assert roots["use_last"] == f"alive_reference: named at file scope, words.cpp:{15 + n + n // 7}"
        assert roots["branch"] == "alive_reference: named at file scope, words.cpp:6"
        assert roots["other"] == "alive_reference: named at file scope, main.cpp:14"
        assert roots["flag"] is roots["guard"] is None
        # Pasting two empty arguments does not refer to the method whose name the parser missed.
        ignored = next(node for node in graph.iter_nodes() if node.name == "ignore")
        assert not (ignored.metadata or {}).get("dead_code_refs")
