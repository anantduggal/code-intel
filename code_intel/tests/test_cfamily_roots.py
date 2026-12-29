"""C dead code (pipeline/languages/cfamily_roots.py, decision 0060): a C function is alive when a linker keeping each
function in its own section would keep it. That holds when it is reached from the program's entry or a library's API,
by a call or a use as a value; else it is dead. Macros, types and globals are not judged."""

from __future__ import annotations

import os
import subprocess
import textwrap

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph_diff import load_graph
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.hermetic_git import GIT_SETTINGS
from pipeline.languages import cfamily_roots

FILES = {
    "Makefile": "all:\n\tcc -o server app/*.c\n",
    "app/main.c": """
        #include <signal.h>
        #include "util.h"
        #include "../lib/pub.h"
        #define REGISTER(name) register_api(#name, api_##name)
        #define print_now real_print
        void register_api(const char *n, int (*f)(void));
        int api_alloc(void) { return 1; }
        int api_unused(void) { return 2; }
        static void on_signal(int s) { (void)s; }
        static void only_in_dead(int s) { (void)s; }
        static int helper(void) { return 3; }
        static int unused(void) { return 4; }
        static int chain_a(void);
        static int chain_b(void) { return chain_a(); }
        static int chain_a(void) { return 5; }
        static int orphan(void) { return chain_b(); }
        static int ping(int n);
        static int pong(int n) { return n ? ping(n - 1) : 0; }
        static int ping(int n) { return n ? pong(n - 1) : 0; }
        static void dead_user(void) { signal(SIGTERM, only_in_dead); }
        void print_now(void) {}
        __attribute__((constructor)) static void early(void) {}
        #if defined(_WIN32)
        static int windows_only(void) { return 6; }
        #endif
        int main(void) {
            signal(SIGINT, on_signal);
            REGISTER(alloc);
            real_print();
            dispatch();
            return helper() + lib_open() + util_twice(1) + ae_start() + fp_start();
        }
    """,
    "app/util.h": """
        #ifndef UTIL_H
        #define UTIL_H
        #define MYLIB_API extern
        #define MYLIB_FUNC __attribute__((visibility("hidden"))) extern
        #define LIMIT 8
        MYLIB_API int api_entry(void);
        MYLIB_FUNC int internal_entry(void);
        int util_twice(int v);
        int ae_start(void);
        int fp_start(void);
        void dispatch(void);
        struct point { int x; };
        extern int counter;
        #endif
    """,
    "app/util.c": """
        #include "util.h"
        int counter = 0;
        int api_entry(void) { return 7; }
        int internal_entry(void) { return 8; }
        int util_twice(int v) { return v * 2; }
    """,
    "app/table.c": """
        struct cmd { const char *name; int (*run)(void); };
        static int get_cmd(void) { return 9; }
        static int set_cmd(void) { return 10; }
        static int never_listed(void) { return 11; }
        static const struct cmd table[] = {{"get", get_cmd},
        #include "commands.def"
        };
        const struct cmd *commands(void) { return table; }
    """,
    "app/commands.def": '{"set", set_cmd},\n',
    "app/ae.c": """
        #ifdef HAVE_EPOLL
        #include "ae_epoll.c"
        #else
        #include "ae_select.c"
        #endif
        int ae_start(void) { return api_create(); }
    """,
    "app/fp.h": "#ifdef USE_INTERNAL_FP\nstatic inline void fp_init(void) {}\n#else\nextern void fp_init(void);\n#endif\n",
    "app/fp.c": "void fp_init(void) {}\n",
    "app/fp_user.c": '#include "fp.h"\nint fp_start(void) { fp_init(); return 0; }\n',
    "app/events.h": "#define ALL_EVENTS E(gc) E(prof)\n",
    "app/events.c": """
        #include "events.h"
        void gc_handler(void) {}
        void prof_handler(void) {}
        void stale_handler(void) {}
        void dispatch(void) {
        #define E(ev) ev##_handler();
          ALL_EVENTS
        #undef E
        }
    """,
    "app/ae_epoll.c": "static int api_create(void) { return 12; }\n",
    "app/ae_select.c": "static int api_create(void) { return 13; }\n",
    "lib/Makefile": "install:\n\t$(INSTALL) pub.h $(PREFIX)/include\n",
    "lib/pub.h": "int lib_open(void);\nint lib_spare(void);\n",
    "lib/priv.h": "int lib_internal(void);\n",
    "lib/lib.c": """
        #include "pub.h"
        #include "priv.h"
        int lib_open(void) { return 14; }
        int lib_spare(void) { return 15; }
        int lib_internal(void) { return 16; }
    """,
    "plugin/Makefile": "SHOBJ_LDFLAGS ?= -shared\nmod.so: mod.c\n\t$(CC) $(SHOBJ_LDFLAGS) -o $@ $<\n",
    "plugin/mod.c": """
        static int on_call(void) { return 17; }
        void host_register(int (*f)(void));
        int Module_OnLoad(void) { host_register(on_call); return 0; }
    """,
}


def _commit(repo) -> None:
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True, env={**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS})


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """The fixture repository and its graph database."""
    pytest.importorskip("tree_sitter_c")

    root = tmp_path_factory.mktemp("roots")
    repo = write_repo(root / "repo", {rel: textwrap.dedent(text).lstrip() for rel, text in FILES.items()})
    _commit(repo)
    db = root / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    return repo, db


@pytest.fixture(scope="module")
def nodes(built) -> dict[str, dict]:
    """The C symbols' metadata, by `path:symbol` (a macro's symbol ends in `!`)."""
    out: dict[str, dict] = {}
    for n in load_graph(built[1].parent).iter_nodes():
        if (n.metadata or {}).get("language") == "c":
            out[":".join(n.id.split(":")[:2])] = n.metadata or {}
    return out


def status(nodes, *names: str) -> dict[str, str | None]:
    return {name: nodes[name].get("dead_status") for name in names}


def test_what_main_reaches_by_call_is_alive_and_the_rest_dead(nodes) -> None:
    assert status(nodes, "app/main.c:main", "app/main.c:helper", "app/util.c:util_twice") == dict.fromkeys(
        ("app/main.c:main", "app/main.c:helper", "app/util.c:util_twice"), "alive"
    )
    assert nodes["app/main.c:main"]["dead_code_root"].startswith("alive_entry: main")
    dead = ("app/main.c:unused", "app/main.c:orphan", "app/main.c:chain_b", "app/main.c:chain_a", "app/main.c:ping", "app/main.c:pong")
    assert status(nodes, *dead) == dict.fromkeys(dead, "dead")  # unused, an orphan chain, a cycle


def test_a_function_used_as_a_value_lives_by_its_user(nodes) -> None:
    """`signal(SIGINT, on_signal)` in main keeps on_signal; the same use in a dead function keeps nothing."""
    assert status(nodes, "app/main.c:on_signal", "app/main.c:only_in_dead", "app/main.c:dead_user") == {
        "app/main.c:on_signal": "alive",
        "app/main.c:only_in_dead": "dead",
        "app/main.c:dead_user": "dead",
    }


def test_a_macro_body_pastes_the_name_it_uses(nodes) -> None:
    """`REGISTER(alloc)` expands to `register_api("alloc", api_alloc)`."""
    assert status(nodes, "app/main.c:api_alloc", "app/main.c:api_unused") == {
        "app/main.c:api_alloc": "alive",
        "app/main.c:api_unused": "dead",
    }


def test_an_x_macro_passes_its_arguments_to_the_macro_it_invokes(nodes) -> None:
    """`ALL_EVENTS` writes `E(gc) E(prof)`; in dispatch's body `E(ev)` pastes `ev##_handler()`."""
    assert status(nodes, "app/events.c:gc_handler", "app/events.c:prof_handler", "app/events.c:stale_handler") == {
        "app/events.c:gc_handler": "alive",
        "app/events.c:prof_handler": "alive",
        "app/events.c:stale_handler": "dead",
    }


def test_names_at_file_scope_and_in_an_included_non_c_file_are_roots(nodes) -> None:
    assert status(nodes, "app/table.c:get_cmd", "app/table.c:set_cmd", "app/table.c:never_listed") == {
        "app/table.c:get_cmd": "alive",
        "app/table.c:set_cmd": "alive",
        "app/table.c:never_listed": "dead",
    }
    assert nodes["app/table.c:set_cmd"]["dead_code_root"] == "alive_reference: named in commands.def, which app/table.c includes"


def test_an_export_macro_makes_api_and_a_hiding_one_does_not(nodes) -> None:
    assert nodes["app/util.c:api_entry"]["dead_code_root"] == "alive_public_api: declared MYLIB_API in app/util.h"
    assert status(nodes, "app/util.c:internal_entry") == {"app/util.c:internal_entry": "dead"}


def test_a_header_the_build_installs_is_a_library_api(nodes) -> None:
    assert nodes["lib/lib.c:lib_spare"]["dead_code_root"] == "alive_public_api: declared in lib/pub.h, which lib/Makefile installs"
    assert status(nodes, "lib/lib.c:lib_internal") == {"lib/lib.c:lib_internal": "dead"}


def test_a_shared_object_without_main_exports_its_functions(nodes) -> None:
    assert nodes["plugin/mod.c:Module_OnLoad"]["dead_code_root"] == "alive_exported: exported by the shared object plugin/Makefile links"
    assert status(nodes, "plugin/mod.c:on_call") == {"plugin/mod.c:on_call": "alive"}


def test_each_if_twin_a_call_may_reach_is_alive_and_code_a_default_build_skips_is_not_judged(nodes) -> None:
    assert status(nodes, "app/ae_epoll.c:api_create", "app/ae_select.c:api_create") == dict.fromkeys(
        ("app/ae_epoll.c:api_create", "app/ae_select.c:api_create"), "alive"
    )
    assert status(nodes, "app/main.c:windows_only") == {"app/main.c:windows_only": None}


def test_when_the_only_definition_a_file_sees_is_skipped_by_default_the_linker_supplies_another_files(nodes) -> None:
    """fp.h's inline `fp_init` is under `USE_INTERNAL_FP`, which nothing defines: fp_user.c's call links fp.c's."""
    assert status(nodes, "app/fp.c:fp_init", "app/fp.h:fp_init") == {"app/fp.c:fp_init": "alive", "app/fp.h:fp_init": None}


def test_a_constructor_and_a_function_defined_under_an_alias_macro_are_alive(nodes) -> None:
    assert nodes["app/main.c:early"]["dead_code_root"].startswith("alive_entry: run by the C runtime (constructor)")
    assert status(nodes, "app/main.c:print_now") == {"app/main.c:print_now": "alive"}  # main calls real_print


def test_macros_types_and_globals_are_not_judged(nodes) -> None:
    for name in ("app/util.h:LIMIT!", "app/util.h:MYLIB_API!", "app/main.c:REGISTER!", "app/util.c:counter", "app/util.h:struct point"):
        assert "dead_status" not in nodes[name], name


def test_code_intel_dead_lists_c_functions_and_filters_by_language(built) -> None:
    repo, db = built
    shown = CliRunner().invoke(cli, ["dead", "app/", "--language", "c", "--repo", str(repo), "--db", str(db)])
    assert shown.exit_code == 0, shown.output
    assert "unused" in shown.output and "lib_internal" not in shown.output  # lib/ is outside app/
    other = CliRunner().invoke(cli, ["dead", "--language", "python", "--repo", str(repo), "--db", str(db)])
    assert other.exit_code == 0 and "unused" not in other.output


def test_what_other_files_offer_under_a_name_is_not_judged_for_each_user(tmp_path, monkeypatch) -> None:
    """Which definitions of a name the linker can supply does not depend on the file that uses it. Each file asked
    about all of them again, and generated headers define some names very often (cpython's ``KWTUPLE``)."""
    from pipeline.languages.cfamily_calls import Functions

    judged: list[str] = []
    real = Functions._linkable
    monkeypatch.setattr(Functions, "_linkable", staticmethod(lambda n: judged.append(n.id) or real(n)))

    def judgements(users: int) -> int:
        files = {f"src/define{i}.c": f"int shared(void) {{ return {i}; }}\n" for i in range(5)}
        files |= {f"src/use{i}.c": f"int shared(void);\nint use{i}(void) {{ return shared(); }}\n" for i in range(users)}
        repo = write_repo(tmp_path / str(users), files | {"Makefile": "all:\n\tcc -shared src/*.c\n"})
        _commit(repo)
        judged.clear()
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(tmp_path / f"out{users}" / "graph.db")])
        assert result.exit_code == 0, result.output
        return sum("define" in node for node in judged)

    assert judgements(users=1) == judgements(users=6) > 0


def test_macro_syntax_shared_but_static_targets_local(tmp_path, monkeypatch) -> None:
    header = """
#define JOIN(a,b) a##b()
#define OUTER(x) (JOIN(old_,x), "x", SELF())
#define SELF() SELF()
"""
    source = """
#include "use.h"
static void old_a(void) {}
static void old_b(void) {}
static void new_a(void) {}
static void new_b(void) {}
static void x(void) {}
void run_FILE(void) { OUTER(a); OUTER(b); }
"""
    files = {f"{name}.c": source.replace("FILE", name) for name in ("left", "right")}
    repo = write_repo(tmp_path / "repo", files | {"use.h": header, "Makefile": "all:\n\tcc -shared *.c\n"})
    db = tmp_path / "out" / "graph.db"
    reads: list[str] = []
    original = cfamily_roots._definition

    def count(macro):
        reads.append(macro.id)
        return original(macro)

    monkeypatch.setattr(cfamily_roots, "_definition", count)
    ids = []
    for i, prefix in enumerate(("old_", "new_", "old_")):
        (repo / "use.h").write_text(header.replace("old_", prefix))
        subprocess.run(["git", "add", "use.h"], cwd=repo, check=True)
        _commit(repo)
        reads.clear()
        args = ["build", "--repo", str(repo), "--db", str(db)]
        result = CliRunner().invoke(cli, args + (["--incremental"] if i else []))
        assert result.exit_code == 0, result.output
        graph = load_graph(db.parent)
        nodes = list(graph.iter_nodes())
        ids.append(next(n.id for n in nodes if n.name == "OUTER"))
        for path in files:
            local = {n.name: n for n in nodes if n.file_path == path}
            user = local[f"run_{path[:-2]}"]
            assert user.metadata is not None
            assert set(user.metadata["dead_code_refs"]) == {local[prefix + letter].id for letter in "ab"}
        assert len(reads) == len(set(reads)) == 3
    assert len(set(ids)) == 1


def test_only_known_body_names_are_sorted_and_plain_uses_are_local(tmp_path, monkeypatch) -> None:
    from pipeline import syntax_search

    source = """
static void local(void) {}
static void handler(void) {}
void (*keep)(void) = handler;
void run_FILE(int unknown) { local(); if (unknown) local(); }
"""
    files = {f"{name}.c": source.replace("FILE", name) for name in ("left", "right")}
    repo = write_repo(tmp_path / "repo", files | {"Makefile": "all:\n\tcc -shared *.c\n"})
    _commit(repo)
    db = tmp_path / "out" / "graph.db"
    ordered: list[bytes] = []
    calls: list[str] = []
    walk = cfamily_roots.Collector._identifiers
    resolve = cfamily_roots._Uses.at

    def count(self, f, ident, parent=None):
        if f.source[ident.start_byte : ident.end_byte] == b"local" and parent is None:
            calls.append(f.path)
        return resolve(self, f, ident, parent)

    def trace(self, f):
        def start(node):
            ordered.append(f.source[node.start_byte : node.end_byte])
            return node.start_byte

        with monkeypatch.context() as patch:
            patch.setattr(syntax_search, "_START", start)
            walk(self, f)

    monkeypatch.setattr(cfamily_roots.Collector, "_identifiers", trace)
    monkeypatch.setattr(cfamily_roots._Uses, "at", count)
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    nodes = list(load_graph(db.parent).iter_nodes())
    for path in files:
        local = {n.name: n for n in nodes if n.file_path == path}
        user = local[f"run_{path[:-2]}"]
        assert user.metadata and user.metadata["dead_code_refs"] == [local["local"].id]
        handler = local["handler"].metadata
        assert handler and handler["dead_code_root"].startswith("alive_reference:")
    assert (sorted(calls), ordered) == (sorted(files), [b"local"] * 4)
