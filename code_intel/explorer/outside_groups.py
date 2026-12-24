"""What the graph holds outside the groups that the explorer's galaxy draws, as JSON (bridge branch ``outside_groups``).

A star is a community of some members. A function that calls nothing and that nothing calls is in a community of its own,
and a small project may have no larger one at all. So what the stars leave out is drawn itself: every definition by name
while there is room, else the files that hold them, else folders, of which the largest is opened as long as there is room.
Whatever the size, each definition is in a star or in a node that is drawn, and a node that stands for files can be asked for
what is in them, down to the names.

Why a module and not cypher from the page: the choice between the three needs all definitions at once, and the bridge gives
the page at most 1,000 rows a query.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable
from pathlib import Path, PurePosixPath
from typing import Any

from code_intel.constants import SCOPE_KINDS, EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.freshness.revisions import graph_dir

#: The links that are drawn: between code and code (STRUCTURAL_EDGES of the page's useGraphData.ts).
DRAWN_LINKS = (
    EdgeType.CALLS,
    EdgeType.IMPORTS,
    EdgeType.EXTENDS,
    EdgeType.IMPLEMENTS,
    EdgeType.USES_TYPE,
    EdgeType.RENDERS,
    EdgeType.USES_HOOK,
    EdgeType.ROUTES_TO,
    EdgeType.CALLS_ENDPOINT,
)


def outside_groups(
    adapter: KuzuAdapter, repo: Path, state_dir: Path, min_members: int, room: int, inside: Collection[str] = ()
) -> dict[str, Any]:
    """The nodes and links to draw beside the communities of ``min_members`` and more, at most ``room`` nodes.

    With *inside* only of these files: what a node with ``files`` opens to. The names of a single file are given whatever the room.
    ``count`` is how many definitions they stand for, each node's ``count`` its own share. ``looked_at`` is there only for a
    graph without any definition: what the build of ``repo`` had before it, so that the page can say why nothing came of it.
    """
    found = adapter.query(
        "MATCH (n:CodeNode) WHERE n.kind IN $kinds RETURN n.id, n.name, n.kind, n.file_path, n.start_line ORDER BY n.file_path, n.start_line, n.id",
        {"kinds": sorted(SCOPE_KINDS)},
    )
    group_of = dict(
        adapter.query(
            "MATCH (m:CodeNode)-[r:CodeRelation]->(c:CodeNode) WHERE r.type = $type RETURN m.id, c.id", {"type": EdgeType.MEMBER_OF}
        )
    )
    sizes = Counter(group_of.values())
    wanted = set(inside)
    outside = [row for row in found if sizes[group_of.get(row[0], "")] < min_members and (not wanted or row[3] in wanted)]
    by_file: dict[str, list[list[Any]]] = defaultdict(list)
    for row in outside:
        by_file[row[3]].append(row)

    places = {
        path: node_id
        for node_id, path in adapter.query(
            "MATCH (n:CodeNode) WHERE n.kind IN $kinds RETURN n.id, n.file_path", {"kinds": [NodeKind.FILE, NodeKind.FOLDER]}
        )
    }
    named = len(by_file) == 1 or len(outside) + len(by_file) <= room
    parts = (
        {path: [path] for path in by_file}
        if len(by_file) <= room
        else folders_that_fit({p: len(rows) for p, rows in by_file.items()}, room)
    )
    ids = {part: places.get(part) or f"files:{_key(paths)}" for part, paths in parts.items()}
    nodes = [
        {
            "id": ids[part],
            "name": PurePosixPath(part).name if part != REST else f"{len(paths):,} more files",
            "kind": NodeKind.FILE if part in by_file else NodeKind.FOLDER,
            "file_path": part,
            "start_line": None,
            "count": sum(len(by_file[path]) for path in paths),
            "files": [] if part in by_file else paths,
        }
        for part, paths in parts.items()
    ]
    drawn_as = {
        i: ids[part]
        for part, paths in parts.items()
        for path in paths
        for i in (places.get(path, path), *(row[0] for row in by_file[path]))
    }
    links: Counter[tuple[str, str, str]] = Counter()
    if named:
        nodes += [
            {"id": i, "name": name, "kind": kind, "file_path": path, "start_line": line, "count": 1, "files": []}
            for i, name, kind, path, line in outside
        ]
        links.update((drawn_as[row[0]], row[0], str(EdgeType.DEFINES)) for row in outside)
        drawn_as |= {row[0]: row[0] for row in outside}
    drawn_as |= {member: group for member, group in group_of.items() if sizes[group] >= min_members}
    beside = {node["id"] for node in nodes}
    for source, target, kind in adapter.query(
        "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type IN $types RETURN a.id, b.id, r.type", {"types": list(DRAWN_LINKS)}
    ):
        a, b = drawn_as.get(source), drawn_as.get(target)
        if a and b and a != b and (a in beside or b in beside):  # between two stars: the page's own query
            links[a, b, kind] += 1
    return {
        "count": len(outside),
        "nodes": nodes,
        "edges": [{"source": a, "target": b, "type": kind, "weight": n} for (a, b, kind), n in sorted(links.items())],
        "looked_at": None if found else looked_at(adapter, repo, state_dir),
    }


#: The part for what is left when the first folder holds more than there is room for.
REST = ""


def _key(paths: list[str]) -> str:
    """The same for the same files only: a part is asked for by its id, and two of them may begin with the same file."""
    return hashlib.sha256("\n".join(paths).encode()).hexdigest()[:16]


def folders_that_fit(counts: dict[str, int], room: int) -> dict[str, list[str]]:
    """The files of ``counts`` in at most ``room`` parts (two at least), each a file or a folder, and the files it stands for.

    Begins with one part for everything and opens the largest as long as the parts fit. Where the first one holds too much for
    that, its largest files and folders are parts and REST is the others, so that there is always more than one.
    """
    parts, closed = {".": sorted(counts)}, set[str]()
    while folders := [part for part in parts if part not in counts and part not in closed]:
        largest = max(folders, key=lambda part: (sum(counts[path] for path in parts[part]), part))
        inside: dict[str, list[str]] = defaultdict(list)
        depth = 0 if largest == "." else len(PurePosixPath(largest).parts)
        for path in parts[largest]:
            inside["/".join(PurePosixPath(path).parts[: depth + 1])].append(path)
        if len(parts) - 1 + len(inside) <= room:
            del parts[largest]
            parts |= inside
        elif len(parts) > 1:
            closed.add(largest)
        else:
            first = sorted(inside, key=lambda part: (-sum(counts[path] for path in inside[part]), part))
            parts = {part: inside[part] for part in first[: room - 1]}
            parts[REST] = sorted(path for part in first[room - 1 :] for path in inside[part])
            closed.add(REST)
    return parts


def looked_at(adapter: KuzuAdapter, repo: Path, state_dir: Path) -> dict[str, Any]:
    """What a build without a definition had before it: the project's files by ending, how many files of code it read and how many
    it skipped, and what git ignores, without the graph's own folder *state_dir*. The graph itself has no node for a file of text."""
    from pipeline.languages import load_plugins
    from pipeline.scan import Scanner

    def foreign(paths: Iterable[str]) -> list[str]:
        return [path for path in paths if not (repo / path).resolve().is_relative_to(state_dir.resolve())]

    scanner, ignored = Scanner(), list[str]()
    try:
        files, ignored = foreign(scanner.files(repo)), sorted(foreign(scanner.ignored(repo)))
    except (OSError, subprocess.CalledProcessError):  # no repository here (any more): what the graph has
        files = [path for (path,) in adapter.query("MATCH (n:CodeNode) WHERE n.kind = $kind RETURN n.file_path", {"kind": NodeKind.FILE})]
    manifest = graph_dir(Path(adapter.path)) / "manifest.json"
    record = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    plugins = [plugin for plugin in load_plugins() if plugin.available()]
    off = set(record.get("languages_off") or ())
    code = [path for path in files if any(plugin.owns(path) for plugin in plugins)]
    read = [path for path in code if path in (record.get("read_files") or {}) and any(p.owns(path) and p.id not in off for p in plugins)]
    return {
        "files": len(files),
        "read": len(read),
        "skipped": len(code) - len(read),
        "endings": Counter(PurePosixPath(path).suffix or PurePosixPath(path).name for path in files).most_common(),
        "constants": adapter.query("MATCH (n:CodeNode) WHERE n.kind = $kind RETURN count(n)", {"kind": NodeKind.CONSTANT})[0][0],
        "ignored": ignored,
        "languages": sorted(plugin.display_name or plugin.id for plugin in plugins if plugin.id not in off),
        "languages_off": sorted(plugin.display_name or plugin.id for plugin in plugins if plugin.id in off),
        "left_out": sum(sum(counts.values()) for counts in (record.get("excluded") or {}).values()),
    }
