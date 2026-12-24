"""Write every search artifact for a built graph into the index directory (``.code-intel/``)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code_intel.freshness.delta import StorageDelta

from code_intel.graph import KnowledgeGraph
from search.bm25 import build_bm25_index
from search.neighbours import NEIGHBOURS_FILE, write_neighbours
from search.segments import write_segments
from search.symbols import SYMBOLS_FILE, SymbolIndex
from search.text_repr import generate_body_representations
from search.tokenizer import TOKENIZER_VERSION

logger = logging.getLogger(__name__)

BODY_INDEX_FILE = "bm25_body.json"
MANIFEST_FILE = "search_manifest.json"
#: Lower-cased definition name -> number of definitions; small and fast to load (the hook's gate reads only this).
NAMES_FILE = "names.json"
TEXTS_FILE = "text_representations.json"
_MANIFEST_FORMAT = 1


def default_source_roots(repo_root: str | Path | None, frontend_root: str | Path | None = None) -> dict[str, Path]:
    """Graph ``file_path`` prefix -> directory on disk. Frontend files carry the ``frontend/`` prefix in the graph."""
    roots: dict[str, Path] = {}
    if repo_root is not None:
        roots[""] = Path(repo_root)
    if frontend_root is not None:
        roots["frontend/"] = Path(frontend_root)
    return roots


def write_search_indexes(
    graph: KnowledgeGraph,
    output_dir: str | Path,
    text_reprs: dict[str, str],
    build_bm25: Callable[[dict[str, str]], Any] = build_bm25_index,
    source_roots: dict[str, Path] | None = None,
    delta: StorageDelta | None = None,
    embedder: Any = None,
) -> None:
    """Write the lexical search artifacts for ``graph``.

    - ``bm25_index.json``: BM25 over the per-node metadata representations (``text_reprs``).
    - ``text_representations.json``: those representations (result snippets).
    - ``symbols.json``: identity, location and filter fields for every node, plus exact-name lookup.
    - ``bm25_body.json`` (when ``source_roots`` is given): BM25 over body records -- graph header + metadata + source.
      Dirty IDs include neighboring callers and callees whose headers changed.
    - ``search_manifest.json``: where the source lives (for the literal retriever at query time).
    - ``names.json``: definition name -> count, the agent hook's cheap "is this a symbol?" gate.
    - ``neighbours.npz``: one-hop CALLS neighbours per symbol, for expanding the names a query mentions.

    - ``embedding_local.*`` + ``embedding_manifest.json`` (when ``embedder`` is given and ``source_roots`` too): the
      body records of non-test symbols embedded by a local model (``search.local_embed``). ``"auto"`` uses the
      configured model when the extra and its files are present, and skips quietly otherwise. Only records whose
      text changed since the last build are embedded again.

    The Gemini embedding index is built separately because it needs a cloud provider.  ``build_bm25`` is injectable
    so callers (and their tests) control how the keyword indexes are built.
    """
    from code_intel.mcp.hubs import save_hubs

    output_dir = Path(output_dir)
    save_hubs(graph, output_dir)

    def write_index(filename: str, render=None) -> None:
        if build_bm25 is not build_bm25_index:
            build_bm25(render(None) if render else text_reprs).save(output_dir / filename)
            return
        incremental = delta is not None and not delta.full
        count = write_segments(
            output_dir / filename, text_reprs, incremental=incremental,
            dirty=delta.search_dirty if incremental else None, render=render,
        )
        logger.info("%s: indexed %d of %d documents", filename, count, len(text_reprs))

    write_index("bm25_index.json")
    with open(output_dir / TEXTS_FILE, "w") as f:
        json.dump(text_reprs, f)
    symbols = SymbolIndex.from_graph(graph)
    symbols.save(output_dir / SYMBOLS_FILE)
    write_neighbours(graph, list(symbols.entries), output_dir / NEIGHBOURS_FILE)
    (output_dir / NAMES_FILE).write_text(json.dumps({"format": 1, "names": symbols.name_counts()}))
    if source_roots:
        rendered: dict[str, str] = {}

        def render_body(only):
            records = generate_body_representations(graph, source_roots, metadata=text_reprs, only=only)
            if only is None:
                rendered.update(records)  # a full render: the embedding step reuses it instead of rendering again
            return records

        write_index(BODY_INDEX_FILE, render_body)
        incremental = delta is not None and not delta.full
        _embed_locally(graph, output_dir, embedder, rendered, render_body,
                       dirty=delta.search_dirty if incremental else None)
    manifest = {
        "format": _MANIFEST_FORMAT,
        "tokenizer": TOKENIZER_VERSION,
        "source_roots": {prefix: str(Path(root).resolve()) for prefix, root in (source_roots or {}).items()},
    }
    (output_dir / MANIFEST_FILE).write_text(json.dumps(manifest, indent=2))


def write_embedding_index(text_reprs: dict[str, str], output_dir: Path, log: Callable[[str], None]) -> bool:
    """Build and save the cloud embedding index (``embedding_index``) when credentials are set; True if it was saved.

    Embeddings are optional, so without credentials the build is quiet: one verbose line (``log``) when the extra is
    installed, and a full build's note names the local route instead (``cli._semantic_search_step``). With
    credentials, a failure (a malformed key, the extra not installed) warns on stderr and names the way out: BM25 and
    exact-name search do not need the index.
    """
    from code_intel.extras import has_extra
    from search.embeddings import build_embedding_index, embeddings_configured

    if not embeddings_configured():
        if has_extra("embeddings"):
            log("Embedding index skipped (no embedding credentials configured)")
        return False
    log("Building embedding index...")
    try:
        build_embedding_index(text_reprs, cache_dir=output_dir).save(output_dir / "embedding_index")
    except Exception as exc:  # noqa: BLE001 - optional output: any backend failure is reported and the build goes on
        import click  # the CLI's own writer: it strips colour codes off a non-terminal and handles a missing stderr

        click.echo(f"  Warning: Embedding index skipped ({exc})", err=True)
        click.echo("  Next: fix what the warning names, or unset GCP_CREDENTIALS_JSON: BM25 and exact-name search "
                   "work without it", err=True)
        return False
    log("Embedding index saved")
    return True


def _embed_locally(
    graph: KnowledgeGraph, output_dir: Path, embedder: Any, rendered: dict[str, str],
    render: Callable[[set[str] | None], dict[str, str]], dirty: frozenset[str] | set[str] | None,
) -> None:
    """Embed body records with the local model (search.local_embed), touching only what changed.

    On an incremental build, ids outside ``dirty`` (the delta's search-dirty set, which already includes callers and
    callees whose headers changed) keep last build's vectors without being rendered. That keeps ``update`` at the
    cost of the edit instead of the repo's size.
    """
    if embedder is None:
        return
    from search.local_embed import build_local_embedding_index, embeddable_ids, load_local_embedder

    if embedder == "auto":
        embedder = load_local_embedder()
        if embedder is None:
            return
    ids = embeddable_ids(graph)
    unchanged = () if dirty is None else [i for i in ids if i not in dirty]
    stats = build_local_embedding_index(rendered, ids, output_dir, embedder, unchanged=unchanged, render=render)
    logger.info("Local embeddings (%s): %d records, %d rendered, %d embedded, %d reused, %.1f s",
                embedder.spec.name, stats.records, stats.rendered, stats.embedded, stats.reused, stats.seconds)


def load_source_roots(index_dir: str | Path, repo_root: str | Path | None = None) -> dict[str, Path]:
    """Source roots recorded at build time, keeping only those that still exist; ``repo_root`` fills a missing ``""``.

    The literal retriever reads source from these roots, so an index whose repo has moved still works when the
    server is told where the repo is now.
    """
    roots: dict[str, Path] = {}
    path = Path(index_dir) / MANIFEST_FILE
    if path.exists():
        try:
            recorded = json.loads(path.read_text()).get("source_roots", {})
            roots = {prefix: Path(root) for prefix, root in recorded.items() if Path(root).is_dir()}
        except (OSError, ValueError):
            logger.warning("Unreadable search manifest at %s", path, exc_info=True)
    if "" not in roots and repo_root is not None and Path(repo_root).is_dir():
        roots[""] = Path(repo_root)
    return roots
