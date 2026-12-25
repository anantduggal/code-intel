"""C calls (L3, pipeline/languages/cfamily_calls.py): which function a `name(args)` in a C body is linked to, by the
rules a linker follows from the calling file, and which calls get no edge."""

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
from pipeline.languages.cfamily_text import taken_back

FILES = {
    "src/util.h": """
        #ifndef UTIL_H
        #define UTIL_H
        #define TWICE(x) ((x) * 2)
        static inline int clamp(int v) { return v < 0 ? 0 : v; }
        int scale(int v);
        #endif
    """,
    "src/util.c": """
        #include "util.h"
        static int helper(int v) { return v + 1; }
        int scale(int v) { return helper(clamp(v)) * 2; }
    """,
    "src/main.c": """
        #include <stdio.h>
        #include "util.h"
        typedef int (*op)(int);
        int run(op f, int v) {
            printf("%d\\n", v);
            return f(v) + scale(TWICE(v));
        }
    """,
    "src/gc.h": """
        #define marked(p) ((p) != 0)
        #define objbarrier(p) barrier_(p)  /* barrier(p) calls barrier_ through objbarrier */
        #define barrier(p) (marked(p) ? objbarrier(p) : (void)0)
        void barrier_(int *p);
    """,
    "src/gc.c": """
        #include "gc.h"
        void barrier_(int *p) { (void)p; }
        void touch(int *p) { barrier(p); }
    """,
    "lib/compat.h": "#define sdsfree hi_sdsfree\n",
    "lib/sds.c": "void hi_sdsfree(char *s) { (void)s; }\n",
    "lib/client.c": '#include "compat.h"\nvoid drop(char *s) { sdsfree(s); }\n',
    "src/sds.c": "void sdsfree(char *s) { (void)s; }\n",
    "src/server.c": "void sdsfree(char *s);\nvoid release(char *s) { sdsfree(s); }\n",
    # a macro that is taken back: generated headers rename the functions of another header so, and then define their own
    "gen/gen.h": '#define fetch fetch_orig\n#include "real.h"\n#undef fetch\nstatic inline int fetch(int v) { return v; }\n',
    "gen/real.h": "int fetch(int v);\n",
    "gen/use.c": '#include "gen.h"\nint used(int v) { return fetch(v); }\n',
    "gen/own.c": """
        static int low(int v) { return v; }
        #define step(v) low(v)
        int before(int v) { return step(v); }
        #undef step
        static int step(int v) { return v + 1; }
        int after(int v) { return step(v); }
    """,
    "gen/maybe.h": "#define pick(v) (v)\n#ifdef _WIN32\n#undef pick\n#endif\n",
    "gen/pick.c": "int pick(int v) { return v; }\n",
    "gen/maybe.c": '#include "maybe.h"\nint chosen(int v) { return pick(v); }\n',
    "src/limits.h": "#define lock(l) ((void)(l))\n",
    "src/ltests.h": "#define lock(l) check(l)\nint check(int l);\n",
    "src/state.c": '#include "limits.h"\nvoid enter(int l) { lock(l); }\n',
    "srv/server.h": "void panic_(const char *m);\n",
    "srv/debug.c": '#include "server.h"\nvoid panic_(const char *m) { (void)m; }\n',
    "srv/cliassert.c": "void panic_(const char *m) { (void)m; }\n",
    "srv/cmd.c": '#include "server.h"\nvoid run_cmd(void) { panic_("x"); }\n',
    "src/order.h": """
        #if defined(ORDER_DEBUG)
        #define order_check(x) order_debug_check(x)
        #else
        #define order_check(x) ((void)(x))
        #endif
        #if BYTE_ORDER == LITTLE_ENDIAN
        #define swap32(v) (v)
        #else
        #define swap32(v) swap32_slow(v)
        #endif
        #define ORDER_MAX 8
    """,
    "src/order.c": """
        #include "order.h"
        int order_debug_check(int x) { return x; }
        int swap32_slow(int v) { return v; }
        int place(int v) { order_check(v); return swap32(v); }
    """,
    "tools/a/main.c": "int start(void) { return 1; }\nint main(void) { return start(); }\n",
    "tools/a/extra.c": "int start(void);\nint more(void) { return start(); }\n",
    "tools/b/main.c": "int start(void) { return 2; }\nint go(void) { return start(); }\n",
    "apps/use.c": "int start(void);\nint use(void) { return start(); }\n",
    "ev/ev.h": "#define die(m) die_(m)\nvoid die_(const char *m);\n",
    "ev/die.c": '#include "ev.h"\nvoid die_(const char *m) { (void)m; }\n',
    "ev/loop.c": '#include "ev.h"\n#include "poll_impl.c"\nint loop(void) { return wait_once(); }\n',
    "ev/poll_impl.c": 'static int wait_once(void) { die("no events"); return 0; }\n',
    "amal/quiet.h": "#define say(x) ((void)(x))\n",
    "amal/one.c": '#include "quiet.h"\n#include "part.c"\n',
    "amal/part.c": "void say(int x) { (void)x; }\nint part(void) { say(1); return 0; }\n",
    "cxx/quiet.h": "namespace q {}\n#define say(x) ((void)(x))\n",  # C++ syntax: a C++ header
    "lp/lparser.c": """
        #define QL(x) "'" x "'"
        void syntax_error(const char *m);
        void next_token(void);
        static void forstat(int t) {
          switch (t) {
            case 1: next_token(); break;
            default: syntax_error(QL("=") " or " QL("in") " expected");
          }
          next_token();
        }
        static void ifstat(void) { next_token(); }
        static void retstat(void) { ifstat(); }
    """,
    "lp/parse.cc": """
        #define QL(x) "'" x "'"
        void syntax_error(const char *m);
        void next_token();
        static void forstat2(int t) {
          switch (t) {
            case 1: next_token(); break;
            default: syntax_error(QL("=") " or " QL("in") " expected");
          }
          next_token();
        }
        static void ifstat2() { next_token(); }
        static void retstat2() { ifstat2(); }
    """,
    "cxx/all.cc": '#include "quiet.h"\n#include "part.cc"\n',
    "cxx/part.cc": "namespace p {\nvoid say(int x) { (void)x; }\nint part() { say(1); return 0; }\n}\n",
}


@pytest.fixture(scope="module")
def edges(tmp_path_factory) -> dict[tuple[str, str], dict]:
    """Each CALLS edge as (caller, callee) written `path:name`, with its metadata."""
    pytest.importorskip("tree_sitter_c")
    from code_intel.graph_diff import load_graph

    root = tmp_path_factory.mktemp("calls")
    repo = write_repo(root / "repo", {rel: textwrap.dedent(text).lstrip() for rel, text in FILES.items()})
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS})
    db = root / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output

    def where(node_id: str) -> str:
        path, name = node_id.split(":")[:2]
        return f"{path}:{name}"

    found = load_graph(db.parent).get_edges(edge_type=EdgeType.CALLS)
    return {(where(e.source_id), where(e.target_id)): e.metadata or {} for e in found}


@pytest.fixture(scope="module")
def calls(edges) -> set[tuple[str, str]]:
    return set(edges)


def test_a_function_of_the_calling_file_comes_first(calls) -> None:
    assert ("src/util.c:scale", "src/util.c:helper") in calls
    assert ("tools/a/main.c:main", "tools/a/main.c:start") in calls
    assert ("tools/b/main.c:go", "tools/b/main.c:start") in calls


def test_the_one_function_another_file_offers_is_linked_a_static_inline_header_helper_too(calls) -> None:
    assert ("src/main.c:run", "src/util.c:scale") in calls
    assert ("src/util.c:scale", "src/util.h:clamp") in calls


def test_a_function_like_macro_call_is_a_call_of_the_macro(calls) -> None:
    assert ("src/main.c:run", "src/util.h:TWICE!") in calls


def test_of_two_programs_definitions_the_one_beside_the_caller_wins_and_elsewhere_none(calls) -> None:
    """Two folders each define `start`: a caller beside one of them gets that one; a caller in a third folder gets
    neither, since a guess would link the wrong program's function."""
    assert ("tools/a/extra.c:more", "tools/a/main.c:start") in calls
    assert not any(caller == "apps/use.c:use" for caller, _ in calls)


def test_libc_and_calls_through_a_pointer_get_no_edge(calls) -> None:
    assert {callee for caller, callee in calls if caller == "src/main.c:run"} == {"src/util.c:scale", "src/util.h:TWICE!"}


def test_the_functions_a_macro_s_body_calls_are_called_by_the_function_invoking_it(edges) -> None:
    """The expansion runs in the caller: `barrier(p)` calls `barrier_` through the macro `objbarrier` within it. The
    macros invoked inside the body are that body's own calls, so the caller is linked to the one it wrote only."""
    assert edges[("src/gc.c:touch", "src/gc.c:barrier_")]["via_macro"] == "barrier"
    assert ("src/gc.c:touch", "src/gc.h:barrier!") in edges
    assert ("src/gc.c:touch", "src/gc.h:marked!") not in edges
    assert ("src/gc.c:touch", "src/gc.h:objbarrier!") not in edges


def test_a_macro_the_calling_file_includes_comes_before_a_function_of_that_name(edges) -> None:
    """The preprocessor replaces the name before the linker sees it: `sdsfree(s)` in a file including compat.h is the
    macro, and calls what the macro stands for. A file without compat.h calls the function."""
    assert ("lib/client.c:drop", "lib/compat.h:sdsfree!") in edges
    assert edges[("lib/client.c:drop", "lib/sds.c:hi_sdsfree")]["via_macro"] == "sdsfree"
    assert ("lib/client.c:drop", "src/sds.c:sdsfree") not in edges
    assert ("src/server.c:release", "src/sds.c:sdsfree") in edges


def test_a_macro_that_is_taken_back_hides_no_function(calls) -> None:
    assert {callee for caller, callee in calls if caller == "gen/use.c:used"} == {"gen/gen.h:fetch"}
    assert {callee for caller, callee in calls if caller == "gen/own.c:before"} == {"gen/own.c:step!", "gen/own.c:low"}
    assert {callee for caller, callee in calls if caller == "gen/own.c:after"} == {"gen/own.c:step"}


def test_a_macro_that_is_taken_back_under_a_condition_may_still_be_there(calls) -> None:
    assert {callee for caller, callee in calls if caller == "gen/maybe.c:chosen"} == {"gen/maybe.h:pick!"}


def test_the_lines_are_counted_once_for_all_the_macros_of_a_file() -> None:
    counted = 0

    class Source(bytes):
        def count(self, sub, start=0, end=None, /):
            nonlocal counted
            counted += len(self[start:end])
            return super().count(sub, start, end)

    names = [f"step{n}" for n in range(100)]
    text = "".join(f"#define {name} other\n#undef {name}\n" for name in names)
    line_of = taken_back(Source(text.encode()))
    assert [line_of(name, text.index(f"#define {name} ")) for name in names] == list(range(2, 202, 2))
    assert counted <= len(text)


def test_a_macro_in_a_header_the_caller_does_not_include_is_not_called(edges) -> None:
    """Two headers of one folder define `lock`; state.c includes limits.h only, so its `lock` is that one."""
    assert {callee for caller, callee in edges if caller == "src/state.c:enter"} == {"src/limits.h:lock!"}


def test_of_two_definitions_beside_the_caller_the_one_implementing_the_prototype_it_includes_wins(edges) -> None:
    """The server and a command-line tool each define `panic_` in one folder. The caller includes server.h, which
    declares it, and debug.c includes server.h too: a file implements the prototypes it includes."""
    assert ("srv/cmd.c:run_cmd", "srv/debug.c:panic_") in edges
    assert ("srv/cmd.c:run_cmd", "srv/cliassert.c:panic_") not in edges


def test_of_a_macro_s_definitions_in_if_branches_the_one_a_default_build_compiles_is_called(calls) -> None:
    """A default build passes no option (`ORDER_DEBUG` is in the repository's namespace, never defined) on a
    little-endian host: `order_check` is the `#else` one, `swap32` the first, and neither calls a function."""
    assert {callee for caller, callee in calls if caller == "src/order.c:place"} == {
        "src/order.h:order_check!#2",
        "src/order.h:swap32!",
    }


def test_a_source_file_compiled_inside_its_includer_sees_the_includer_s_headers(edges) -> None:
    """redis's ae.c includes ae_epoll.c, whose functions are all static: nothing links to it, so it is compiled only
    inside ae.c, and its `panic()` is the macro of redisassert.h, which ae.c includes."""
    assert ("ev/loop.c:loop", "ev/poll_impl.c:wait_once") in edges
    assert ("ev/poll_impl.c:wait_once", "ev/ev.h:die!") in edges
    assert edges[("ev/poll_impl.c:wait_once", "ev/die.c:die_")]["via_macro"] == "die"


def test_an_amalgamation_s_parts_keep_their_own_view(calls) -> None:
    """lua's onelua.c includes every source file, but those define functions other files link to, and a build compiles
    them on their own: a part does not see the headers the amalgamation includes."""
    assert ("amal/part.c:part", "amal/part.c:say") in calls
    assert not any(callee == "amal/quiet.h:say!" for _, callee in calls)


def test_a_cpp_source_file_is_never_read_as_compiled_inside_its_includer(calls) -> None:
    """C++ functions and methods link across files whatever their file's `static`s (fmt's os.cc, which fmt.cc and a
    test both include, is compiled on its own), so an included C++ file keeps its own view."""
    pytest.importorskip("tree_sitter_cpp")
    assert any(caller.startswith("cxx/part.cc:") and callee.startswith("cxx/part.cc:") for caller, callee in calls)
    assert not any(callee == "cxx/quiet.h:say!" for _, callee in calls)


def test_a_call_after_a_body_the_grammar_ran_past_belongs_to_the_function_holding_it(calls) -> None:
    """lua 5.1's lparser.c writes `syntax_error(LUA_QL("=") " or " ...)`: the grammar reads forstat's body on past its
    closing brace, over the functions after it. Their calls are theirs, where the symbols put their spans."""
    assert ("lp/lparser.c:retstat", "lp/lparser.c:ifstat") in calls
    assert ("lp/lparser.c:forstat", "lp/lparser.c:ifstat") not in calls


def test_a_cpp_call_after_a_body_the_grammar_ran_past_is_not_the_overrun_function_s(calls) -> None:
    """The same body in C++: a call the grammar put inside forstat2 but written after its end is not forstat2's (C++
    resolves a call in its caller's scope, so it is left out rather than moved)."""
    pytest.importorskip("tree_sitter_cpp")
    assert not any(caller.startswith("lp/parse.cc:") and "forstat2" in caller and "ifstat2" in callee for caller, callee in calls)
