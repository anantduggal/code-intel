"""Walk the Frontend TS/TSX repository and produce File/Folder nodes with CONTAINS edges.

Uses ``git ls-files -z`` as the authoritative source for tracked files,
filters to TypeScript/TSX sources under a configurable subdirectory,
and returns a populated :class:`~code_intel.graph.KnowledgeGraph`.

All node IDs use the ``frontend/{relative_path}`` prefix so that KuzuDB
queries can scope to the frontend repo via ``WHERE n.id STARTS WITH 'frontend/'``.
"""

from __future__ import annotations

import glob as globmod
import json
import logging
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import yaml

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import repo_files
from pipeline.file_walker import count_lines
from pipeline.scan import tracked_files

logger = logging.getLogger(__name__)

# TypeScript and plain JavaScript (ES modules, CommonJS, JSX) share one walker, parser and resolver.
TS_ONLY_EXTENSIONS: frozenset[str] = frozenset({".ts", ".tsx", ".mts", ".cts"})
JS_EXTENSIONS: frozenset[str] = frozenset({".js", ".jsx", ".mjs", ".cjs"})
_TS_EXTENSIONS: frozenset[str] = TS_ONLY_EXTENSIONS | JS_EXTENSIONS

# Patterns to exclude after git ls-files returns results. Test files are NOT excluded: they are walked and marked
# is_test, so "which tests exercise X" has an answer and code only tests call stops looking dead. On TanStack
# query-core + react-query, 38 % of src functions are called from tests and 12.9 % only from tests. Mocks stay out:
# a `__mocks__/x.ts` would compete with the real `x.ts` for the same import.
_EXCLUDE_SUFFIXES = (
    ".d.ts", ".d.mts", ".d.cts",
    ".stories.ts", ".stories.tsx", ".stories.js", ".stories.jsx",
    ".min.js", ".min.mjs",
)  # fmt: skip
_EXCLUDE_DIR_RE = re.compile(r"(?:^|/)(?:(?:dist|build)/|(?:__mocks__|node_modules)(?:/|$))")
# Test files by the JS ecosystem's conventions (jest, vitest, mocha): a .test/.spec/.test-d suffix, a folder named
# __tests__, or a test / tests folder outside src/ (a package's or repository's test root, as in jotai's tests/).
# Inside src/, a folder named test is a feature module as often as not (src/modules/test/components/Page.tsx).
_TEST_PATH_RE = re.compile(r"(?:^|/)__tests__/|\.(?:test|spec|test-d)\.[cm]?[jt]sx?$")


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


def _should_exclude(rel_path: str) -> bool:
    """Apply the suffix tuple and directory exclusions without per-path loops."""
    return rel_path.endswith(_EXCLUDE_SUFFIXES) or bool(_EXCLUDE_DIR_RE.search(rel_path))


# Minified JavaScript named like source, which `.min.js` does not catch: a bundler's output (Vite's
# `assets/index-<hash>.js`) or a vendored library's locale files. Its names are the minifier's (`Be`, `Z`), not the
# code's. Minified means long lines with the whitespace taken out: more than 110 bytes a line on average (the line
# rule GitHub's linguist uses for minified JS) and under a tenth of the bytes spaces or tabs. Hand-written code is
# about a fifth whitespace, a file of long SVG paths included. Only the suffixes a bundler writes are read for it.
_MINIFIED_SUFFIXES = (".js", ".mjs", ".cjs")


def is_minified(path: Path) -> bool:
    """True for a minified JavaScript file, which the walk leaves out like a ``.min.js``."""
    if not path.name.endswith(_MINIFIED_SUFFIXES):
        return False
    try:
        data = path.read_bytes()
    except OSError:
        return False
    lines = len(data.splitlines()) or 1
    return len(data) > 110 * lines and (data.count(b" ") + data.count(b"\t")) * 10 < len(data)


def _discover_packages(frontend_root: Path) -> list[str]:
    """Discover all package source directories from pnpm-workspace.yaml.

    Reads the workspace config, expands ``packages/*`` globs, and determines
    per-package source roots by inspecting each package's ``tsconfig.json``.

    Returns a list of relative subdirectory paths to walk (e.g.,
    ``["packages/app/src", "packages/core/lib", ...]``).
    """
    workspace_file = frontend_root / "pnpm-workspace.yaml"
    if not repo_files.is_file(frontend_root, workspace_file):
        logger.info("pnpm-workspace.yaml not found at %s -- walking the whole repository", frontend_root)
        return []

    ws = yaml.safe_load(repo_files.read_text(frontend_root, workspace_file))

    globs = ws.get("packages", [])

    # Expand globs to find package directories
    pkg_dirs: list[Path] = []
    for pattern in globs:
        matches = sorted(globmod.glob(str(frontend_root / pattern)))
        for m in matches:
            p = Path(m)
            if p.is_dir() and repo_files.is_file(frontend_root, p / "package.json"):
                pkg_dirs.append(p)
    repo_files.look_for_listed(frontend_root, "package.json")

    # Determine source roots for each package
    subdirs: list[str] = []
    for pkg_dir in pkg_dirs:
        pkg_rel = str(pkg_dir.relative_to(frontend_root))
        tsconfig_file = pkg_dir / "tsconfig.json"

        source_roots = _determine_source_roots(frontend_root, pkg_rel, pkg_dir, tsconfig_file)
        subdirs.extend(source_roots)

    logger.info("Discovered %d source directories from %d packages", len(subdirs), len(pkg_dirs))
    return subdirs


def _determine_source_roots(frontend_root: Path, pkg_rel: str, pkg_dir: Path, tsconfig_file: Path) -> list[str]:
    """Determine the source root directories for a single package.

    Uses tsconfig.json ``include`` patterns, ``compilerOptions.paths``, and
    ``compilerOptions.rootDir`` to infer which directories contain source files.
    Falls back to walking the entire package root (excluding node_modules/dist/build).
    """
    if not repo_files.is_file(frontend_root, tsconfig_file):
        # No tsconfig -- walk entire package root
        return [pkg_rel]

    try:
        raw = repo_files.read_text(frontend_root, tsconfig_file)
        # Strip // line comments (tsconfig.json is JSONC)
        stripped = re.sub(r"//.*$", "", raw, flags=re.MULTILINE)
        # Strip trailing commas before } or ]
        stripped = re.sub(r",\s*([}\]])", r"\1", stripped)
        tsconfig = json.loads(stripped)
    except (OSError, json.JSONDecodeError):
        return [pkg_rel]

    compiler_opts = tsconfig.get("compilerOptions", {})
    paths = compiler_opts.get("paths", {})
    include = tsconfig.get("include", [])

    # Strategy 1: Derive from include patterns (highest priority -- covers multi-dir packages)
    if include:
        roots: list[str] = []
        seen: set[str] = set()
        for pattern in include:
            # Extract the top-level directory from include patterns like "types/**/*"
            top = pattern.split("/")[0]
            # Skip patterns like "index.ts" (single file, not a directory)
            if "." in top or top in ("*", "**"):
                continue
            if top not in seen:
                candidate = pkg_dir / top
                if candidate.is_dir():
                    roots.append(f"{pkg_rel}/{top}")
                    seen.add(top)
        if len(roots) >= 2:
            # Multi-dir packages (canvas, types-shared) -- use all include dirs
            return roots
        # Single include dir: fall through to other strategies for a cleaner result

    # Strategy 2: Check @/* path alias -> source mapping
    at_mapping = paths.get("@/*", [])
    if at_mapping:
        # e.g., ["src/*"] -> source root is "src"
        source_dir = at_mapping[0].rstrip("/*").rstrip("/")
        candidate = pkg_dir / source_dir
        if candidate.is_dir():
            return [f"{pkg_rel}/{source_dir}"]

    # Strategy 3: Check rootDir (e.g., design-system uses rootDir: "src")
    root_dir = compiler_opts.get("rootDir")
    if root_dir and root_dir not in (".", "./"):
        candidate = pkg_dir / root_dir
        if candidate.is_dir():
            return [f"{pkg_rel}/{root_dir}"]

    # Strategy 4: Single include dir (from strategy 1 fallthrough)
    if include:
        roots_single: list[str] = []
        seen_single: set[str] = set()
        for pattern in include:
            top = pattern.split("/")[0]
            if "." in top or top in ("*", "**"):
                continue
            if top not in seen_single:
                candidate = pkg_dir / top
                if candidate.is_dir():
                    roots_single.append(f"{pkg_rel}/{top}")
                    seen_single.add(top)
        if roots_single:
            return roots_single

    # Fallback: walk entire package root
    return [pkg_rel]


_UNSET = object()  # Sentinel for "subdirs not provided"


def walk_ts_repo(
    frontend_root: Path,
    subdir: str = "packages/app/src",
    *,
    subdirs: list[str] | None | object = _UNSET,
    files: list[str] | None = None,
    path_filter: Callable[[str], bool] | None = None,
) -> KnowledgeGraph:
    """Walk the Frontend TS repository and build a KnowledgeGraph of File/Folder nodes.

    Args:
        frontend_root: Path to the Frontend repository root.
        subdir: Single subdirectory to scope to (default: ``packages/app/src``).
            Only used when ``subdirs`` is not provided.
        subdirs: Controls multi-directory walking.
            - Not provided (default): uses ``subdir`` for backward compatibility.
            - ``None``: auto-discover all packages from ``pnpm-workspace.yaml``.
            - Explicit list: walk those specific directories.
        files: Tracked files already listed by ``pipeline.scan`` (skips the ``git ls-files`` call).
        path_filter: Predicate on repo-relative paths; files it rejects are left out.

    Returns:
        A :class:`KnowledgeGraph` populated with File and Folder nodes
        linked by CONTAINS edges. All node IDs are prefixed with ``frontend/``.
    """
    graph = KnowledgeGraph()

    if not frontend_root.exists():
        logger.warning("Frontend repository not found at %s, returning empty graph", frontend_root)
        return graph

    # Determine which directories to walk
    if subdirs is _UNSET:
        # Backward compatibility: single subdir
        dirs_to_walk = [subdir]
    elif subdirs is None:
        # Auto-discover from pnpm-workspace.yaml; without one (a plain JS/TS project), walk the whole repo
        dirs_to_walk = _discover_packages(frontend_root) or [""]
    else:
        dirs_to_walk = list(subdirs)  # type: ignore[arg-type]
    # git ls-files paths have no "./": a workspace whose root is itself a package lists "." ("./src" from its tsconfig)
    dirs_to_walk = ["" if (p := Path(d).as_posix()) == "." else p for d in dirs_to_walk]

    # 1. Discover tracked files via git ls-files (or use the build's single scan)
    if files is None:
        try:
            files = tracked_files(frontend_root)
        except subprocess.CalledProcessError:
            logger.warning("git ls-files failed in %s, returning empty graph", frontend_root)
            return graph

    all_tracked = files if path_filter is None else [f for f in files if path_filter(f)]

    # 2. Filter to requested subdirs, TS extensions, and apply exclude patterns
    matched_files: list[str] = []
    for f in all_tracked:
        # Check if file is under any of the requested subdirectories
        in_scope = False
        for d in dirs_to_walk:
            if d == "" or f.startswith(d + "/") or f == d:
                in_scope = True
                break
        if not in_scope:
            continue
        if Path(f).suffix not in _TS_EXTENSIONS:
            continue
        if _should_exclude(f) or is_minified(frontend_root / f):
            continue
        matched_files.append(f)

    # 3. Build pruned folder set (only folders containing matched files)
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
        if not abs_path.is_file():
            continue
        prefixed_path = f"frontend/{file_path}"
        file_name = Path(file_path).name
        file_id = f"{prefixed_path}:{file_name}:File"

        try:
            stat = abs_path.stat()
            size_bytes = stat.st_size
        except OSError:
            size_bytes = 0

        try:
            line_count = count_lines(abs_path)
        except OSError:
            line_count = 0

        graph.add_node(
            Node(
                id=file_id,
                name=file_name,
                kind=NodeKind.FILE,
                file_path=prefixed_path,
                is_test=True if is_ts_test_path(file_path) else None,
                size_bytes=size_bytes,
                line_count=line_count,
                metadata={"repo": "fe"},
            )
        )

    # 6. Create CONTAINS edges (Folder -> File)
    for file_path in matched_files:
        abs_path = frontend_root / file_path
        if not abs_path.is_file():
            continue
        parent_dir = str(Path(file_path).parent)
        prefixed_path = f"frontend/{file_path}"
        file_name = Path(file_path).name
        graph.add_edge(
            Edge(
                source_id=root_id if parent_dir == "." else f"frontend/{parent_dir}:{Path(parent_dir).name}:Folder",
                target_id=f"{prefixed_path}:{file_name}:File",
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
