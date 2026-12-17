"""C and C++ imports (L2): each ``#include`` as an IMPORTS edge, to the repository file it lands on or to one
ExternalModule per header from outside the repository (``<stdio.h>``).

A build's include paths live in its build system, which code-intel does not run, so the search is the one most
builds set up:
- A quoted include first looks beside the including file, as every compiler does.
- A C standard or POSIX header (``<stdint.h>``, ``<sys/types.h>``) is the platform's. A repository file with its name
  is a shim for another platform or a test helper, which ordinary builds do not put on their include path. In redis,
  jemalloc's ``msvc_compat/C99/stdint.h`` and ``test/math.h`` drew 92 includes that clang resolved to the system.
- Any other include looks for the repository file whose path ends with what is written. Between several such files,
  the nearest to the includer wins (redis's ``"sds.h"`` from ``deps/hiredis/`` is hiredis's own). The exception is an
  angle include, which the compiler does not look up beside the includer: it takes a file from elsewhere when there is
  one. redis-cli.c's ``<sds.h>`` is commented "use sds.h from hiredis", not ``src/sds.h`` beside it.
Every ``#if`` branch is read, as for symbols. ``#include NAME`` lands where NAME's path would: the repository must
define NAME once, as a path, with no condition but its own default guard (redis's rax.c has
``#ifndef RAX_MALLOC_INCLUDE`` / ``#define RAX_MALLOC_INCLUDE "rax_malloc.h"``), which a build that passes no ``-D``
includes. Graded against clang's own record of each directive (eval/oracle/clang_includes.py).
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline.languages.cfamily_text import SKIP

# comments and literals are skipped whole, so a directive is only ever a real preprocessor line
_TOKENS = re.compile(SKIP, re.DOTALL | re.MULTILINE)
_DIRECTIVE = re.compile(rb'[ \t]*#[ \t]*(?:include_next|include|import)[ \t]*(?:"([^"\n]*)"|<([^>\n]*)>|([A-Za-z_]\w*))')
_PATH_MACRO = re.compile(r'#[ \t]*define[ \t]+([A-Za-z_]\w*)[ \t]+(?:"([^"\n]*)"|<([^>\n]*)>)[ \t]*$')
# The headers of the C standard library (C17) and of POSIX.1-2017's base, as written in an include
_SYSTEM_HEADERS = frozenset(
    """
    assert.h complex.h ctype.h errno.h fenv.h float.h inttypes.h iso646.h limits.h locale.h math.h setjmp.h signal.h
    stdalign.h stdarg.h stdatomic.h stdbool.h stddef.h stdint.h stdio.h stdlib.h stdnoreturn.h string.h tgmath.h
    threads.h time.h uchar.h wchar.h wctype.h
    aio.h arpa/inet.h cpio.h dirent.h dlfcn.h fcntl.h fmtmsg.h fnmatch.h ftw.h glob.h grp.h iconv.h langinfo.h libgen.h
    monetary.h mqueue.h ndbm.h net/if.h netdb.h netinet/in.h netinet/tcp.h nl_types.h poll.h pthread.h pwd.h regex.h
    sched.h search.h semaphore.h spawn.h strings.h stropts.h sys/ipc.h sys/mman.h sys/msg.h sys/resource.h sys/select.h
    sys/sem.h sys/shm.h sys/socket.h sys/stat.h sys/statvfs.h sys/time.h sys/times.h sys/types.h sys/uio.h sys/un.h
    sys/utsname.h sys/wait.h syslog.h tar.h termios.h trace.h ulimit.h unistd.h utime.h utmpx.h wordexp.h
    """.split()
)


@dataclass(frozen=True)
class Include:
    """One ``#include`` directive as written."""

    line: int
    spelled: str  # the path between the quotes or the angle brackets
    angle: bool  # written ``<...>``: the compiler does not look beside the includer first


def includes(src: bytes, named: Callable[[str], tuple[str, bool] | None] | None = None) -> Iterator[Include]:
    """The ``#include`` directives of a file with a path, in order: written, or the one ``named`` gives the macro of an
    ``#include MACRO`` (none without it)."""
    line, last = 1, 0
    for token in _TOKENS.finditer(src):
        m = _DIRECTIVE.match(token.group())
        if m is None:
            continue
        line += src.count(b"\n", last, token.start())
        last = token.start()
        quoted, angled, macro = m.group(1), m.group(2), m.group(3)
        if macro is not None:
            path, angle = (named and named(macro.decode())) or ("", False)
        else:
            path, angle = (quoted if quoted is not None else angled).strip().decode("utf-8", "replace"), angled is not None
        if path:
            yield Include(line, path, angle)


def include_macros(macros: Iterable[Node]) -> dict[str, tuple[str, bool]]:
    """The macros an ``#include NAME`` can name, with their path and whether it is ``<...>``: those the repository
    defines once, as a path, with no condition but their own ``#ifndef NAME`` (the default a build without ``-D``
    takes)."""
    found: dict[str, list[tuple[str, bool] | None]] = defaultdict(list)
    for n in macros:
        found[n.name].append(_default_path(n))
    return {name: paths[0] for name, paths in found.items() if len(paths) == 1 and paths[0] is not None}


def _default_path(n: Node) -> tuple[str, bool] | None:
    """A macro's path, when its body is one and no condition but its own ``#ifndef`` guards it."""
    m = _PATH_MACRO.match((n.source or "").strip())
    if m is None or not all(c in (f"!defined({n.name})", f"!defined {n.name}") for c in (n.metadata or {}).get("cfg", ())):
        return None
    path = (m.group(2) or m.group(3) or "").strip()
    return (path, m.group(3) is not None) if path else None


class IncludeResolver:
    """Where an include lands among a repository's files (graph paths); None for a header from outside."""

    def __init__(self, paths: Iterable[str]) -> None:
        self.files = frozenset(paths)
        self.by_name: dict[str, list[str]] = defaultdict(list)
        for p in sorted(self.files):
            self.by_name[posixpath.basename(p)].append(p)

    def resolve(self, includer: str, inc: Include) -> str | None:
        """The file a compiler would most likely open: beside the includer for a quoted include; nothing in the
        repository for a standard or POSIX header; else the nearest repository file whose path ends with the written
        one, outside the includer's directory first for an angle include."""
        beside = None if inc.angle else self._beside(includer, inc.spelled)
        if beside is not None:
            return beside
        tail = _without_parents(inc.spelled)
        if tail in _SYSTEM_HEADERS:
            return None
        found = [p for p in self.by_name.get(posixpath.basename(tail), ()) if p != includer and (p == tail or p.endswith("/" + tail))]
        return min(found, key=_nearest_first(includer, inc.angle)) if found else None

    def _beside(self, includer: str, spelled: str) -> str | None:
        path = posixpath.normpath(posixpath.join(posixpath.dirname(includer), spelled))
        return path if path in self.files and path != includer else None


def _nearest_first(includer: str, angle: bool) -> Callable[[str], tuple[bool, int, int, str]]:
    """The order among the files an include could land on: for an angle include, those outside the includer's
    directory first; then the most leading directories shared with the includer, the shallowest, the first by path."""
    here = posixpath.dirname(includer)
    return lambda p: (angle and posixpath.dirname(p) == here, -_shared_dirs(p, includer), p.count("/"), p)


def add_include_edges(
    graph,
    file_ids: dict[str, str],
    read: Callable[[str], bytes],
    paths: list[str],
    language: str,
    named: Callable[[str], tuple[str, bool] | None] | None = None,
) -> Counter:
    """IMPORTS edges for the includes of ``paths`` (graph paths), one per (file, target); returns counts by kind.
    ``named`` gives the path of an ``#include MACRO`` (include_macros)."""
    resolver = IncludeResolver(file_ids)
    stats: Counter = Counter()
    seen: set[tuple[str, str]] = set()
    for path in paths:
        for inc in includes(read(path), named):
            target = resolver.resolve(path, inc)
            dst = file_ids[target] if target is not None else _external(graph, inc.spelled, language)
            stats["in_repository" if target is not None else "external"] += 1
            if (file_ids[path], dst) not in seen:
                seen.add((file_ids[path], dst))
                meta = {"language": language, "path": inc.spelled, "line": inc.line, **({"angle": True} if inc.angle else {})}
                graph.add_edge(Edge(source_id=file_ids[path], target_id=dst, type=EdgeType.IMPORTS, metadata=meta))
    stats["edges"] = len(seen)
    return stats


def _external(graph, spelled: str, language: str) -> str:
    """The ExternalModule node of a header from outside the repository, added on first use."""
    node_id = f"<external>:{spelled}:ExternalModule"
    if graph.get_node(node_id) is None:
        graph.add_node(
            Node(id=node_id, name=spelled, kind=NodeKind.EXTERNAL_MODULE, file_path="<external>", metadata={"language": language})
        )
    return node_id


def _without_parents(spelled: str) -> str:
    """The written path from its first named directory on (``../include/x.h`` -> ``include/x.h``)."""
    parts = [p for p in posixpath.normpath(spelled).split("/") if p not in ("..", ".")]
    return "/".join(parts)


def _shared_dirs(a: str, b: str) -> int:
    """How many leading directories two paths share."""
    n = 0
    for x, y in zip(a.split("/")[:-1], b.split("/")[:-1], strict=False):
        if x != y:
            break
        n += 1
    return n
