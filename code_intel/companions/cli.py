"""Click interface for the pre-commit companion check."""

from pathlib import Path
from typing import TYPE_CHECKING

import click

from code_intel.repo_top import CODE

if TYPE_CHECKING:
    from code_intel.companions.ranking import Change, Companion


@click.command()
@click.argument("paths", nargs=-1, type=CODE)
@click.option(
    "--repo",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    show_default=True,
    help="Git checkout to read; no graph needed.",
)
@click.option("--limit", type=click.IntRange(1, 20), default=3, show_default=True, help="Most files to suggest.")
@click.option("--min-shared", type=click.IntRange(0, 500), default=0, show_default=True, help="Require this many shared changes.")
@click.option("--identifiers", is_flag=True, help="Scan HEAD for words in staged edits. Use with --limit 1 to 3 and no PATHS.")
@click.option("--json", "as_json", is_flag=True, help="Print structured evidence.")
def companions(paths: tuple[str, ...], repo: Path, limit: int, min_shared: int, identifiers: bool, as_json: bool) -> None:
    """Suggest files to check alongside staged changes or named repo-relative PATHS."""
    from code_intel.advanced.gitutil import GitError, run_git
    from code_intel.companions.history import history, index_paths

    _validate_options(identifiers, paths, limit, min_shared)

    try:
        staged, tracked = index_paths(repo)
        seeds = set(paths) or staged
        if unknown := seeds - tracked - staged:
            raise click.UsageError(f"Unknown repository-relative path: {min(unknown)!r}")
        head = (run_git(repo, "rev-parse", "--revs-only", "HEAD").strip() or None) if seeds else None
        changes = history(repo, head) if head else []
        results, counts = _suggest(repo, head if identifiers else None, seeds, tracked - staged, changes, limit, min_shared)
    except GitError as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        _print_json(head, seeds, len(changes), results, counts if identifiers else None)
    else:
        _print_results(head, len(changes), results, bool(seeds), counts)


def _validate_options(identifiers: bool, paths: tuple[str, ...], limit: int, min_shared: int) -> None:
    if identifiers and (paths or min_shared or limit > 3):
        raise click.UsageError("--identifiers requires staged edits, --limit 1 to 3 and --min-shared 0.")


def _print_json(head: str | None, seeds: set[str], commits: int, results: list["Companion"], counts: dict[str, int] | None) -> None:
    import json
    from dataclasses import asdict

    suggestions = [asdict(row) for row in results]
    if counts is not None:
        for item in suggestions:
            item["identifier_matches"] = counts.get(item["path"], 0)
    click.echo(json.dumps({"head": head, "seeds": sorted(seeds), "commits": commits, "suggestions": suggestions}))


def _suggest(
    repo: Path, scan_head: str | None, seeds: set[str], candidates: set[str], changes: list["Change"], limit: int, min_shared: int
) -> tuple[list["Companion"], dict[str, int]]:
    from code_intel.companions.ranking import Companion, rank

    if not seeds:
        return [], {}
    if not scan_head:
        return rank(seeds, candidates, changes, limit, min_shared=min_shared), {}

    from code_intel.companions.identifiers import combine, identifier_matches

    # Retain the history evidence even when a word match promotes a lower-ranked path.
    history_rows = {row.path: row for row in rank(seeds, candidates, changes, len(candidates))}
    counts = identifier_matches(repo, scan_head, candidates)
    paths = combine(list(history_rows), list(counts))
    return [history_rows.get(path, Companion(path, [], 0, None, [])) for path in paths[:limit]], counts


def _print_results(head: str | None, count: int, results: list["Companion"], has_seeds: bool, counts: dict[str, int]) -> None:
    if not has_seeds:
        click.echo("No staged changes. Stage a file or pass repository-relative paths.")
        return
    window = f"{count} commits at {head[:12]}" if head else "no commits yet"
    click.echo(f"Files to check ({window}). Suggestions only.")
    for row in results:
        click.echo(f"  {row.path!r}")
        if row.example:
            unit = "change" if row.together == 1 else "changes"
            click.echo(f"    {row.together} shared {unit} with {row.sources!r} · git show --stat {row.example[:12]}")
        if row.same_name:
            click.echo(f"    Similar filename to {row.same_name!r}")
        if row.path in counts:
            click.echo(f"    Shared identifiers in staged edits: {counts[row.path]}")
    if not results:
        click.echo("No matching files found. History may be incomplete.")
