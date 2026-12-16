"""Click interface for the pre-commit companion check."""

from pathlib import Path
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from code_intel.companions.ranking import Companion


@click.command()
@click.argument("paths", nargs=-1)
@click.option("--repo", type=click.Path(exists=True, file_okay=False, path_type=Path), default=".", show_default=True)
@click.option("--limit", type=click.IntRange(1, 20), default=3, show_default=True)
@click.option("--min-shared", type=click.IntRange(0, 500), default=0, show_default=True, help="Require this many shared changes.")
@click.option("--json", "as_json", is_flag=True, help="Print structured evidence.")
def companions(paths: tuple[str, ...], repo: Path, limit: int, min_shared: int, as_json: bool) -> None:
    """Suggest files to check alongside staged changes or named repo-relative PATHS."""
    import json
    from dataclasses import asdict

    from code_intel.advanced.gitutil import GitError, run_git
    from code_intel.companions.history import history, index_paths
    from code_intel.companions.ranking import rank

    try:
        staged, tracked = index_paths(repo)
        seeds = set(paths) or staged
        if unknown := seeds - tracked - staged:
            raise click.UsageError(f"Unknown repository-relative path: {min(unknown)!r}")
        head = (run_git(repo, "rev-parse", "--revs-only", "HEAD").strip() or None) if seeds else None
        changes = history(repo, head) if head else []
    except GitError as exc:
        raise click.ClickException(str(exc)) from exc

    results = rank(seeds, tracked - staged, changes, limit, min_shared=min_shared) if seeds else []
    if as_json:
        click.echo(
            json.dumps({"head": head, "seeds": sorted(seeds), "commits": len(changes), "suggestions": [asdict(row) for row in results]})
        )
        return
    _print_results(head, len(changes), results, bool(seeds))


def _print_results(head: str | None, count: int, results: list["Companion"], has_seeds: bool) -> None:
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
    if not results:
        click.echo("No matching files found. History may be incomplete.")
