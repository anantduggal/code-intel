"""Walk a git repository and produce File/Folder nodes with CONTAINS edges.

Uses ``git ls-files -z`` as the authoritative source for tracked files,
filters by configurable extensions and names, derives a pruned folder tree,
and returns a populated :class:`~code_intel.graph.KnowledgeGraph`.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Set as AbstractSet
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.scan import tracked_files

DEFAULT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".yaml",
        ".yml",
        ".toml",
        ".json",
        ".cfg",
        ".ini",
    }
)

DEFAULT_NAMES: frozenset[str] = frozenset(
    {
        "Dockerfile",
        "Makefile",
        "docker-compose.yml",
        "docker-compose.yaml",
        ".env.example",
    }
)


def suffix(path: str) -> str:
    """``PurePath(path).suffix``, for a list of every file: without an object for each one."""
    name = path.rpartition("/")[2]
    dot = name.rfind(".")
    return name[dot:] if 0 < dot < len(name) - 1 else ""


def is_walked(path: str, extensions: AbstractSet[str], names: AbstractSet[str] = DEFAULT_NAMES) -> bool:
    """Whether the walk makes a File node for a tracked file with this path."""
    return suffix(path) in extensions or path.rpartition("/")[2] in names


def count_lines(path: Path) -> int:
    """Match universal newlines, including mixed CR, LF and CRLF across chunks."""
    total = 0
    last = b""
    with path.open("rb") as stream:
        while data := stream.read(256 * 1024):
            total += data.count(b"\n") + data.count(b"\r") - data.count(b"\r\n")
            if last == b"\r" and data.startswith(b"\n"):
                total -= 1
            last = data[-1:]
    return total + int(last not in (b"", b"\n", b"\r"))


def walk_repo(
    repo_path: Path,
    extensions: frozenset[str] | None = None,
    names: frozenset[str] | None = None,
    *,
    files: list[str] | None = None,
    path_filter: Callable[[str], bool] | None = None,
) -> KnowledgeGraph:
    """Walk a git repository and build a KnowledgeGraph of File/Folder nodes.

    Args:
        repo_path: Path to the repository root.
        extensions: File extensions to include (e.g. ``{".py", ".yaml"}``).
            Defaults to :data:`DEFAULT_EXTENSIONS`.
        names: Exact filenames to include regardless of extension.
            Defaults to :data:`DEFAULT_NAMES`.
        files: Tracked files already listed by ``pipeline.scan`` (skips the ``git ls-files`` call).
        path_filter: Predicate on repo-relative paths; files it rejects are left out.

    Returns:
        A :class:`KnowledgeGraph` populated with File and Folder nodes
        linked by CONTAINS edges.

    Raises:
        subprocess.CalledProcessError: If *repo_path* is not a git repository.
    """
    if extensions is None:
        extensions = DEFAULT_EXTENSIONS
    if names is None:
        names = DEFAULT_NAMES

    # 1. Discover tracked files via git ls-files (or use the build's single scan)
    if files is None:
        files = tracked_files(repo_path)
    all_tracked = files if path_filter is None else [f for f in files if path_filter(f)]

    # 2. Filter by extension or exact name
    matched_files = [f for f in all_tracked if is_walked(f, extensions, names)]

    # 3. Build pruned folder set (only folders containing matched files)
    folders: set[str] = set()
    for file_path in matched_files:
        for parent in Path(file_path).parents:
            s = str(parent)
            if s != ".":
                folders.add(s)

    # 4. Create graph and add Folder nodes
    graph = KnowledgeGraph()
    for folder in sorted(folders):
        graph.add_node(
            Node(
                id=f"{folder}:{Path(folder).name}:Folder",
                name=Path(folder).name,
                kind=NodeKind.FOLDER,
                file_path=folder,
            )
        )

    # 5. Create File nodes with metadata
    for file_path in matched_files:
        abs_path = repo_path / file_path
        if not abs_path.is_file():
            continue  # Skip submodule directory entries
        stat = abs_path.stat()
        size_bytes = stat.st_size
        try:
            line_count = count_lines(abs_path)
        except OSError:
            line_count = 0
        graph.add_node(
            Node(
                id=f"{file_path}:{Path(file_path).name}:File",
                name=Path(file_path).name,
                kind=NodeKind.FILE,
                file_path=file_path,
                size_bytes=size_bytes,
                line_count=line_count,
            )
        )

    # 6. Create CONTAINS edges (Folder -> File)
    for file_path in matched_files:
        parent_dir = str(Path(file_path).parent)
        if parent_dir == ".":
            continue  # Top-level files have no parent folder node
        graph.add_edge(
            Edge(
                source_id=f"{parent_dir}:{Path(parent_dir).name}:Folder",
                target_id=f"{file_path}:{Path(file_path).name}:File",
                type=EdgeType.CONTAINS,
            )
        )

    # 6b. Create CONTAINS edges (Folder -> Folder)
    for folder in folders:
        folder_parent = str(Path(folder).parent)
        if folder_parent != "." and folder_parent in folders:
            graph.add_edge(
                Edge(
                    source_id=f"{folder_parent}:{Path(folder_parent).name}:Folder",
                    target_id=f"{folder}:{Path(folder).name}:Folder",
                    type=EdgeType.CONTAINS,
                )
            )

    return graph
