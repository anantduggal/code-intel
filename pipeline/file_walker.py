"""Walk a git repository and produce File/Folder nodes with CONTAINS edges.

Uses ``git ls-files -z`` as the authoritative source for tracked files,
filters by configurable extensions and names, derives a pruned folder tree,
and returns a populated :class:`~code_intel.graph.KnowledgeGraph`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.languages.of_file import LANGUAGE, language_of, suffix
from pipeline.scan import tracked_files
from pipeline.source import is_left, was_there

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


def _folder_id(folder: str) -> str:
    return f"{folder}:{folder.rpartition('/')[2]}:Folder"


def walk_repo(
    repo_path: Path,
    extensions: frozenset[str] | None = None,
    names: frozenset[str] | None = None,
    *,
    files: list[str] | None = None,
    path_filter: Callable[[str], bool] | None = None,
    counted: Mapping[str, tuple[int, int]] | None = None,
    language: Callable[[str], str | None] | None = None,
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
        counted: Size and number of lines of files that did not change since: these are not opened.
        language: The language of a file without an ending (:func:`pipeline.languages.of_file.language_of`); a File node is made for
            one that has any. Defaults to those of all plug-ins.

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

    # 2. Filter by extension or exact name, and the programs without an ending
    if language is None:
        from pipeline.languages import load_plugins  # the plug-ins import this module

        language = language_of(repo_path, load_plugins())
    programs = {f: found for f in all_tracked if (found := language(f)) is not None}
    matched_files = [f for f in all_tracked if f in programs or is_walked(f, extensions, names)]

    # 3. Build pruned folder set (only folders containing matched files that are there: git lists a deleted one until that is committed)
    counted = counted or {}
    paths = ((f, repo_path / f) for f in matched_files)
    matched_files = [f for f, path in paths if f in counted or (was_there(path) if is_left(path) else path.is_file())]
    folders: set[str] = set()
    for file_path in matched_files:
        folder = file_path.rpartition("/")[0]
        while folder and folder not in folders:
            folders.add(folder)
            folder = folder.rpartition("/")[0]

    # 4. Create graph and add Folder nodes
    graph = KnowledgeGraph()
    for folder in sorted(folders):
        graph.add_node(
            Node(
                id=_folder_id(folder),
                name=folder.rpartition("/")[2],
                kind=NodeKind.FOLDER,
                file_path=folder,
            )
        )

    # 5. Create File nodes with metadata
    for file_path in matched_files:
        if (known := counted.get(file_path)) is not None:
            size_bytes, line_count = known
        else:
            abs_path = repo_path / file_path
            if not abs_path.is_file():
                continue  # an update that leaves it as it was has its node
            size_bytes = abs_path.stat().st_size
            try:
                line_count = count_lines(abs_path)
            except OSError:
                line_count = 0
        name = file_path.rpartition("/")[2]
        graph.add_node(
            Node(
                id=f"{file_path}:{name}:File",
                name=name,
                kind=NodeKind.FILE,
                file_path=file_path,
                size_bytes=size_bytes,
                line_count=line_count,
                metadata={LANGUAGE: programs[file_path]} if file_path in programs else None,
            )
        )

    # 6. Create CONTAINS edges (Folder -> File)
    for file_path in matched_files:
        parent_dir, _, name = file_path.rpartition("/")
        if not parent_dir:
            continue  # Top-level files have no parent folder node
        graph.add_edge(
            Edge(
                source_id=_folder_id(parent_dir),
                target_id=f"{file_path}:{name}:File",
                type=EdgeType.CONTAINS,
            )
        )

    # 6b. Create CONTAINS edges (Folder -> Folder)
    for folder in folders:
        folder_parent = folder.rpartition("/")[0]
        if folder_parent:
            graph.add_edge(
                Edge(
                    source_id=_folder_id(folder_parent),
                    target_id=_folder_id(folder),
                    type=EdgeType.CONTAINS,
                )
            )

    return graph
