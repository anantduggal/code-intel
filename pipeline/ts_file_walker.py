"""Walk the Frontend TS/TSX repository and produce File/Folder nodes with CONTAINS edges.

Uses ``git ls-files -z`` as the authoritative source for tracked files,
leaves out what is no source (``source_files``) and returns a populated :class:`~code_intel.graph.KnowledgeGraph`.

All node IDs use the ``frontend/{relative_path}`` prefix so that
queries can scope to the frontend repo by the start of the id.
"""

from __future__ import annotations

import contextlib
import logging
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Container, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.file_walker import count_lines
from pipeline.languages.of_file import LANGUAGE, language_of, suffix
from pipeline.scan import ScanContext, tracked_files
from pipeline.source import is_left, read_source, was_there
from pipeline.ts_components import COMPONENT_EXTENSIONS

logger = logging.getLogger(__name__)

# TypeScript and plain JavaScript (ES modules, CommonJS, JSX) share one walker, parser and resolver, also in a Vue or Svelte component.
TS_ONLY_EXTENSIONS: frozenset[str] = frozenset({".ts", ".tsx", ".mts", ".cts"})
JS_EXTENSIONS: frozenset[str] = frozenset({".js", ".jsx", ".mjs", ".cjs"})
_TS_EXTENSIONS: frozenset[str] = TS_ONLY_EXTENSIONS | JS_EXTENSIONS | COMPONENT_EXTENSIONS

# Test files by the JS ecosystem's conventions (jest, vitest, mocha): a .test/.spec/.test-d suffix, a folder named
# __tests__ or __mocks__, or a test / tests folder outside src/ (a package's or repository's test root, as in jotai's tests/).
# Inside src/, a folder named test is a feature module as often as not (src/modules/test/components/Page.tsx).
_TEST_PATH_RE = re.compile(r"(?:^|/)__(?:tests|mocks)__/|\.(?:test|spec|test-d)\.[cm]?[jt]sx?$")


def is_ts_test_path(rel_path: str) -> bool:
    """True for a TS/JS test file (path relative to the frontend root, or with the frontend/ prefix)."""
    if _TEST_PATH_RE.search(rel_path):
        return True
    for part in rel_path.split("/")[:-1]:
        if part == "src":
            return False
        if part in ("test", "tests"):
            return True
    return False


def ts_programs(root: Path, tracked: list[str]) -> set[str]:
    """The files without an ending that are TS/JS by their first line, as ``bin/www`` is."""
    from pipeline.languages import load_plugins  # the plug-in is built on this module

    program = language_of(root, [plugin for plugin in load_plugins() if plugin.id == "typescript"])
    return {f for f in tracked if program(f) is not None}


def is_ts(node: Node) -> bool:
    """Whether a file, or the file of a symbol, is TS/JS: by its path, or by its first line."""
    return is_ts_path(node.file_path) or (node.metadata or {}).get(LANGUAGE) == "typescript"


def is_ts_path(rel_path: str) -> bool:
    """Whether a path can be TS/JS source: not a declaration file, which holds types and no code, and not in
    ``node_modules``, where Node's module resolution looks for installed packages."""
    name = rel_path.rpartition("/")[2]  # not by pathlib: an update asks this of every symbol
    stem, _, suffix = name.rpartition(".")
    return bool(stem) and f".{suffix}" in _TS_EXTENSIONS and not _is_declaration(name) and "node_modules" not in rel_path.split("/")


def _is_declaration(name: str) -> bool:
    """``x.d.ts``, ``x.d.mts``, ``x.d.cts`` and ``x.d.css.ts`` (the tsconfig reference, ``allowArbitraryExtensions``).
    ``x.d.js`` is JavaScript like any other."""
    return name.endswith((".d.ts", ".d.mts", ".d.cts")) or (name.endswith(".ts") and ".d." in name)


# Minified JavaScript, whatever it is called: a bundler's output (Vite's
# `assets/index-<hash>.js`) or a vendored library's locale files. Its names are the minifier's (`Be`, `Z`), not the
# code's. Minified means long lines with the whitespace taken out: more than 110 bytes a line on average (the line
# rule GitHub's linguist uses for minified JS) and under a tenth of the bytes spaces or tabs. Hand-written code is
# about a fifth whitespace, a file of long SVG paths included. Only the suffixes a bundler writes are read for it.
_MINIFIED_SUFFIXES = (".js", ".mjs", ".cjs")


def _is_minified(path: Path) -> bool:
    if path.suffix and not path.name.endswith(_MINIFIED_SUFFIXES):  # a program without an ending can be a bundle, too
        return False
    try:
        data = read_source(path)
    except OSError:
        return False
    lines = len(data.splitlines()) or 1
    return len(data) > 110 * lines and (data.count(b" ") + data.count(b"\t")) * 10 < len(data)


@dataclass(frozen=True)
class SourceFiles:
    """The TS/JS files of a repository that are read, and for each tracked one that is not, why."""

    kept: list[str]
    left_out: dict[str, str]

    def summary(self) -> str:
        counts = Counter(self.left_out.values())
        return ", ".join(f"{n} {why}" for why, n in counts.most_common())


def source_files(root: Path, tracked: list[str], known: Container[str] = ()) -> SourceFiles:
    """Every tracked TS/JS file is source, whatever its folder is called and whoever wrote it, except a minified one: the
    names in it are the minifier's. Those that are ``known`` to be source are not opened to see it."""
    programs = ts_programs(root, tracked)
    paths = [f for f in tracked if f in programs or Path(f).suffix in _TS_EXTENSIONS]
    left_out: dict[str, str] = {}
    for f in paths:
        if "node_modules" in PurePosixPath(f).parts:
            left_out[f] = "in node_modules"
        elif f not in programs and not is_ts_path(f):
            left_out[f] = "with types only (.d.ts)"
        elif f not in known and _is_minified(root / f):
            left_out[f] = "minified"
    return SourceFiles([f for f in paths if f not in left_out], left_out)


def has_source(root: Path, tracked: list[str]) -> bool:
    """Whether :func:`source_files` keeps any of them. One that shows it is enough, and most show it by their name."""
    paths = [f for f in tracked if is_ts_path(f)]
    if any(not f.endswith(_MINIFIED_SUFFIXES) for f in paths) or any(not _is_minified(root / f) for f in paths):
        return True
    return any("node_modules" not in PurePosixPath(f).parts and not _is_minified(root / f) for f in ts_programs(root, tracked))


def reads_its_own(repo: Path, scan: ScanContext) -> bool:
    """Whether a build reads TS/JS of the repository itself: a file of it that the repository's patterns keep. A question asks this, too, so
    it stands here and not beside the build."""
    keep = scan.source_predicate("be", lambda _path: True)
    return has_source(repo, [f for f in scan.scanner.files(repo) if keep(f)])


def _measured(path: Path) -> tuple[int, int]:
    """Size and number of lines of a file, 0 for what cannot be read."""
    size = lines = 0
    with contextlib.suppress(OSError):
        size = path.stat().st_size
        lines = count_lines(path)
    return size, lines


def walk_ts_repo(
    frontend_root: Path,
    *,
    files: list[str] | None = None,
    path_filter: Callable[[str], bool] | None = None,
    counted: Mapping[str, tuple[int, int]] | None = None,
) -> KnowledgeGraph:
    """Walk the Frontend TS repository and build a KnowledgeGraph of File/Folder nodes.

    Args:
        frontend_root: Path to the Frontend repository root.
        files: Tracked files already listed by ``pipeline.scan`` (skips the ``git ls-files`` call).
        path_filter: Predicate on repo-relative paths; files it rejects are left out.
        counted: Size and number of lines of source files that did not change since: these are not opened.

    Returns:
        A :class:`KnowledgeGraph` populated with File and Folder nodes
        linked by CONTAINS edges. All node IDs are prefixed with ``frontend/``.
    """
    graph = KnowledgeGraph()

    if not frontend_root.exists():
        logger.warning("Frontend repository not found at %s, returning empty graph", frontend_root)
        return graph

    # 1. Discover tracked files via git ls-files (or use the build's single scan)
    if files is None:
        try:
            files = tracked_files(frontend_root)
        except subprocess.CalledProcessError:
            logger.warning("git ls-files failed in %s, returning empty graph", frontend_root)
            return graph

    all_tracked = files if path_filter is None else [f for f in files if path_filter(f)]

    # 2. Leave out what is no source
    matched_files = source_files(frontend_root, all_tracked, known=counted or ()).kept

    # 3. Build pruned folder set (only folders containing matched files that are there, as `pipeline.file_walker.walk_repo` does)
    paths = ((f, frontend_root / f) for f in matched_files)
    matched_files = [f for f, path in paths if f in (counted or ()) or (was_there(path) if is_left(path) else path.is_file())]
    folders: set[str] = set()
    for file_path in matched_files:
        for parent in Path(file_path).parents:
            s = str(parent)
            if s != ".":
                folders.add(s)

    # 4. Create Folder nodes with frontend/ prefix, under a root Folder for the mount itself, so
    #    top-level folders and root files have a CONTAINS parent like every other nested path.
    root_id = "frontend:frontend:Folder"
    if matched_files:
        graph.add_node(Node(id=root_id, name="frontend", kind=NodeKind.FOLDER, file_path="frontend"))
    for folder in sorted(folders):
        folder_id = f"frontend/{folder}:{Path(folder).name}:Folder"
        graph.add_node(
            Node(
                id=folder_id,
                name=Path(folder).name,
                kind=NodeKind.FOLDER,
                file_path=f"frontend/{folder}",
            )
        )

    # 5. Create File nodes with frontend/ prefix and repo metadata
    for file_path in matched_files:
        abs_path = frontend_root / file_path
        if counted is not None and file_path in counted:
            size_bytes, line_count = counted[file_path]
        elif abs_path.is_file():
            size_bytes, line_count = _measured(abs_path)
        else:
            continue
        prefixed_path = f"frontend/{file_path}"
        file_name = file_path.rpartition("/")[2]
        file_id = f"{prefixed_path}:{file_name}:File"

        graph.add_node(
            Node(
                id=file_id,
                name=file_name,
                kind=NodeKind.FILE,
                file_path=prefixed_path,
                is_test=True if is_ts_test_path(file_path) else None,
                size_bytes=size_bytes,
                line_count=line_count,
                metadata={"repo": "fe"} if suffix(file_path) else {"repo": "fe", LANGUAGE: "typescript"},
            )
        )

    # 6. Create CONTAINS edges (Folder -> File)
    for file_path in matched_files:
        parent_dir, _, file_name = file_path.rpartition("/")
        file_id = f"frontend/{file_path}:{file_name}:File"
        if graph.get_node(file_id) is None:
            continue
        graph.add_edge(
            Edge(
                source_id=f"frontend/{parent_dir}:{parent_dir.rpartition('/')[2]}:Folder" if parent_dir else root_id,
                target_id=file_id,
                type=EdgeType.CONTAINS,
            )
        )

    # 6b. Create CONTAINS edges (Folder -> Folder)
    for folder in folders:
        folder_parent = str(Path(folder).parent)
        if folder_parent == ".":
            graph.add_edge(Edge(source_id=root_id, target_id=f"frontend/{folder}:{Path(folder).name}:Folder", type=EdgeType.CONTAINS))
        elif folder_parent in folders:
            graph.add_edge(
                Edge(
                    source_id=f"frontend/{folder_parent}:{Path(folder_parent).name}:Folder",
                    target_id=f"frontend/{folder}:{Path(folder).name}:Folder",
                    type=EdgeType.CONTAINS,
                )
            )

    return graph
