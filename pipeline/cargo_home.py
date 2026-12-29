"""Which installation a Rust build or update reads crates from."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path


def cargo_home(environ: Mapping[str, str]) -> Path | None:
    """CARGO_HOME, else `~/.cargo` (The Cargo Book, Cargo Home)."""
    if home := environ.get("CARGO_HOME"):
        return Path(home) if Path(home).is_absolute() else None
    try:
        return Path.home() / ".cargo"
    except RuntimeError:  # nobody's home
        return None


@dataclass
class CheckedCrate:
    """The answer and the paths an editor must watch for the next question."""

    state: str = "missing"
    folders: set[Path] = field(default_factory=set)
    files: set[Path] = field(default_factory=set)


checks: ContextVar[dict[tuple[Path | None, str, str], CheckedCrate] | None] = ContextVar("cargo_checks", default=None)


@contextmanager
def checking_crates() -> Iterator[None]:
    """Share checks between the stages of one build or question, never with the next question in the same server."""
    token = checks.set({})
    try:
        yield
    finally:
        checks.reset(token)
