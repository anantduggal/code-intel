"""``code-intel build --scip INDEX``: precise mode on the build command. ``code_intel/commands.py`` adds the option.

The option installs :func:`code_intel.scip.overlay.apply_scip_overlay` as a post-calls overlay for that one build
(``pipeline.build.POST_CALLS``). The overlay runs after the language plug-ins have traced their calls and before
communities, processes and dead code, so every one of those reads the precise edges. Light imports only: this module
loads with every build.
"""

from __future__ import annotations

import functools
from pathlib import Path

import click


def add_scip_option(build: click.Command) -> None:
    if any(p.name == "scip_indexes" for p in build.params):
        return  # added already
    build.params.append(
        click.Option(
            ["--scip", "scip_indexes"],
            multiple=True,
            metavar="INDEX",
            type=click.Path(exists=True, dir_okay=False, path_type=Path),
            help="Precise mode: lay this SCIP index's call edges over the graph (repeatable). Index the repository root, "
            "or the --frontend repository or one of its packages, with scip-python, scip-java, scip-typescript or "
            "rust-analyzer first; edges get tier 'scip'. rust-analyzer and scip-java run the project's own code to make one: "
            "use them only on a project you trust.",
        )
    )
    original = build.callback
    assert original is not None, "the build command has a callback"

    @functools.wraps(original)
    def callback(*args, scip_indexes: tuple[Path, ...] = (), **kwargs):
        if not scip_indexes:
            return original(*args, **kwargs)
        if kwargs.get("incremental"):
            raise click.UsageError("--scip needs a full build: leave out --incremental")
        from code_intel.scip.overlay import apply_scip_overlay
        from pipeline.build import POST_CALLS

        repo = Path(kwargs.get("repo") or ".").resolve()

        def overlay(graph, _symtab, plans):
            # each index lands in the repository it was made in: `--frontend`'s is mounted at frontend/
            mounts = {plan.ctx.root: plan.ctx.mount for plan in plans} or {repo: ""}
            for index in scip_indexes:
                stats = apply_scip_overlay(graph, index, repo, mounts)
                click.echo(f"  {stats.summary()}")
            return graph

        token = POST_CALLS.set((overlay,))
        try:
            return original(*args, **kwargs)
        finally:
            POST_CALLS.reset(token)

    build.callback = callback
