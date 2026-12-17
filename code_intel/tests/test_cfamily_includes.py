"""C and C++ imports (L2): which `#include` lines are read, and the file each lands on. No grammar is needed."""

from __future__ import annotations

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.languages.cfamily_includes import Include, IncludeResolver, add_include_edges, include_macros, includes

REPO = [
    "src/server.c",
    "src/sds.h",
    "src/util/strings.c",
    "deps/hiredis/sds.h",
    "deps/hiredis/hiredis.c",
    "include/kv/db.h",
    "db/db_impl.cc",
    "db/db_impl.h",
]


def _paths(src: str) -> list[str]:
    return [i.spelled for i in includes(src.encode())]


def _resolve(includer: str, spelled: str, *, angle: bool = False) -> str | None:
    return IncludeResolver(REPO).resolve(includer, Include(1, spelled, angle))


def test_quoted_and_angle_includes_are_read_with_their_lines() -> None:
    found = list(includes(b'#include "a.h"\nint x;\n#  include <sys/types.h>\n'))
    assert found == [Include(1, "a.h", False), Include(3, "sys/types.h", True)]


def test_an_include_in_a_comment_or_a_string_is_not_read() -> None:
    assert _paths('/* #include "old.h" */\n// #include "older.h"\nconst char *s = "#include \\"x.h\\"";\n') == []


def test_includes_in_every_preprocessor_branch_are_read() -> None:
    assert _paths("#ifdef _WIN32\n#include <windows.h>\n#else\n#include <unistd.h>\n#endif\n") == ["windows.h", "unistd.h"]


def test_a_computed_include_has_no_path() -> None:
    assert _paths("#include LUA_USER_H\n#include_next <limits.h>\n") == ["limits.h"]


def test_an_include_through_a_macro_reads_the_path_the_macro_names() -> None:
    named = {"RAX_MALLOC_INCLUDE": ("rax_malloc.h", False)}
    found = list(includes(b"#include RAX_MALLOC_INCLUDE /* the allocator */\n#include LUA_USER_H\n", named.get))
    assert found == [Include(1, "rax_malloc.h", False)]


def _macro(name: str, source: str, cfg: tuple[str, ...] = ()) -> Node:
    meta = {"language": "c", "macro": True, "cfg": list(cfg)}
    return Node(id=f"src/rax.c:{name}:Constant", name=name, kind=NodeKind.CONSTANT, file_path="src/rax.c", source=source, metadata=meta)


def test_a_macro_names_an_include_when_the_repository_gives_it_one_default_path() -> None:
    """redis's rax.c has `#ifndef RAX_MALLOC_INCLUDE` / `#define RAX_MALLOC_INCLUDE "rax_malloc.h"`, then
    `#include RAX_MALLOC_INCLUDE`: a build that passes no `-D` includes that default. A path chosen by the platform,
    or one of two, is not taken."""
    nodes = [
        _macro("RAX_MALLOC_INCLUDE", '#define RAX_MALLOC_INCLUDE "rax_malloc.h"', ("!defined(RAX_MALLOC_INCLUDE)",)),
        _macro("SYS_H", "#define SYS_H <sys/x.h>"),
        _macro("PLATFORM_H", '#define PLATFORM_H "mac.h"', ("defined(__APPLE__)",)),
        _macro("TWICE_H", '#define TWICE_H "a.h"'),
        _macro("TWICE_H", '#define TWICE_H "b.h"'),
        _macro("NOT_A_PATH", "#define NOT_A_PATH 3"),
    ]
    assert include_macros(nodes) == {"RAX_MALLOC_INCLUDE": ("rax_malloc.h", False), "SYS_H": ("sys/x.h", True)}


def test_a_quoted_include_lands_beside_the_includer_first() -> None:
    assert _resolve("deps/hiredis/hiredis.c", "sds.h") == "deps/hiredis/sds.h"
    assert _resolve("src/server.c", "sds.h") == "src/sds.h"


def test_an_include_lands_on_the_repository_file_ending_with_its_path() -> None:
    assert _resolve("db/db_impl.cc", "kv/db.h") == "include/kv/db.h"
    assert _resolve("src/util/strings.c", "../sds.h") == "src/sds.h"


def test_of_several_files_ending_with_the_path_the_nearest_wins() -> None:
    assert _resolve("src/util/strings.c", "sds.h") == "src/sds.h"


def test_a_header_from_outside_the_repository_resolves_to_nothing() -> None:
    assert _resolve("src/server.c", "stdio.h", angle=True) is None


def test_a_standard_or_posix_header_is_the_platforms_though_a_repository_file_has_its_name() -> None:
    # jemalloc's shims for MSVC and its test helpers are on no ordinary build's include path
    shims = IncludeResolver([*REPO, "deps/jemalloc/msvc_compat/C99/stdint.h", "deps/jemalloc/test/math.h", "net/sys/types.h"])
    assert shims.resolve("src/server.c", Include(1, "stdint.h", True)) is None
    assert shims.resolve("src/server.c", Include(1, "math.h", False)) is None
    assert shims.resolve("src/server.c", Include(1, "sys/types.h", True)) is None
    # beside the includer, a quoted one is still the compiler's first find
    assert shims.resolve("deps/jemalloc/msvc_compat/C99/inttypes.h", Include(1, "stdint.h", False)) == (
        "deps/jemalloc/msvc_compat/C99/stdint.h"
    )


def test_an_angle_include_takes_a_file_from_elsewhere_before_the_one_beside_its_includer() -> None:
    # redis-cli.c: `#include <sds.h> /* use sds.h from hiredis */`; written in quotes, it is the one beside
    assert _resolve("src/server.c", "sds.h", angle=True) == "deps/hiredis/sds.h"
    assert _resolve("src/server.c", "sds.h") == "src/sds.h"
    # the only file of that name is still found, beside or not
    assert _resolve("db/db_impl.cc", "db_impl.h", angle=True) == "db/db_impl.h"


def test_a_header_never_includes_itself() -> None:
    assert IncludeResolver(["src/version.h"]).resolve("src/version.h", Include(1, "version.h", True)) is None


def test_edges_go_to_files_and_to_one_external_module_per_header() -> None:
    graph = KnowledgeGraph()
    sources = {
        "src/server.c": b'#include "sds.h"\n#include <stdio.h>\n#include "sds.h"\n',
        "src/util/strings.c": b"#include <stdio.h>\n",
    }
    ids = {p: f"{p}:{p.rsplit('/', 1)[-1]}:File" for p in REPO}
    stats = add_include_edges(graph, ids, lambda p: sources.get(p, b""), sorted(sources), "c")
    edges = {(e.source_id.split(":")[0], e.target_id, e.metadata["line"]) for e in graph.get_edges()}
    assert edges == {
        ("src/server.c", "src/sds.h:sds.h:File", 1),
        ("src/server.c", "<external>:stdio.h:ExternalModule", 2),
        ("src/util/strings.c", "<external>:stdio.h:ExternalModule", 1),
    }
    stdio = graph.get_node("<external>:stdio.h:ExternalModule")
    assert stdio is not None and stdio.name == "stdio.h"
    assert stats == {"in_repository": 2, "external": 2, "edges": 3}
