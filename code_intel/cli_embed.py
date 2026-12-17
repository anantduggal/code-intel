"""``code-intel models``: list the local embedding models and fetch one (the only command that downloads).

Registered on the main CLI by ``register(cli)`` at the end of code_intel/cli.py.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import click

from search.local_embed import DEFAULT_MODEL, DEFAULT_MODEL_DIR, MODEL_DIR_ENV, MODEL_ENV, MODELS, quiet_onnxruntime


def _model_dir() -> Path:
    return Path(os.environ.get(MODEL_DIR_ENV, DEFAULT_MODEL_DIR)).expanduser()


def _present(name: str, model_dir: Path) -> bool:
    """True when the model's weights are in ``model_dir`` (fastembed's Hugging Face cache layout).

    A file check, not a load: loading takes 0.4-19 s per model (measured: potion 0.4 s, granite 8.2 s, Qwen3 18.8 s),
    which `models list` should not spend.
    """
    try:
        from fastembed import TextEmbedding
    except ImportError:
        return False
    for desc in TextEmbedding.list_supported_models():
        if desc["model"] == name:
            repo = (desc.get("sources") or {}).get("hf")
            weights = desc.get("model_file")
            if not repo or not weights:
                return False
            snapshots = model_dir / f"models--{repo.replace('/', '--')}" / "snapshots"
            return any((snap / weights).exists() for snap in snapshots.glob("*"))
    return False


@click.group("models")
def models() -> None:
    """Local embedding models for semantic search (no API key; needs fastembed)."""


@models.command("list")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the model dir and the models as JSON")
def list_models(as_json: bool) -> None:
    """Show the supported models, the configured one, and which are on disk."""
    model_dir = _model_dir()
    configured = os.environ.get(MODEL_ENV, DEFAULT_MODEL)
    rows = [
        {"name": name, "dim": spec.dim, "max_chars": spec.max_chars, "configured": name == configured, "on_disk": _present(name, model_dir)}
        for name, spec in MODELS.items()
    ]
    if as_json:
        click.echo(json.dumps({"model_dir": str(model_dir), "configured": configured, "models": rows}, indent=2))
        return
    click.echo(f"model dir: {model_dir} (set {MODEL_DIR_ENV} to change)")
    for r in rows:
        mark = "*" if r["configured"] else " "
        state = "on disk" if r["on_disk"] else "not downloaded"
        click.echo(f"{mark} {r['name']}  dim {r['dim']}, {r['max_chars']} chars/record  [{state}]")
    click.echo(f"* = configured ({MODEL_ENV}); `code-intel models pull` fetches it")


@models.command("pull")
@click.argument("name", required=False)
def pull(name: str | None) -> None:
    """Download NAME (default: the configured model) from its public source into the model dir."""
    name = name or os.environ.get(MODEL_ENV, DEFAULT_MODEL)
    if name not in MODELS:
        raise click.BadParameter(f"unknown model {name!r}; choose from: {', '.join(MODELS)}")
    quiet_onnxruntime()
    try:
        import onnxruntime
        from fastembed import TextEmbedding
    except ImportError as exc:
        raise click.ClickException("install fastembed first: pip install 'fastembed>=0.10,<0.11' (Python 3.11-3.12)") from exc
    if hasattr(onnxruntime, "disable_telemetry_events"):
        onnxruntime.disable_telemetry_events()
    model_dir = _model_dir()
    model_dir.mkdir(parents=True, exist_ok=True)
    click.echo(f"downloading {name} into {model_dir} ...")
    TextEmbedding(name, cache_dir=str(model_dir))
    click.echo("done. The next `code-intel build` embeds with it.")


def register(cli: click.Group) -> None:
    cli.add_command(models)
