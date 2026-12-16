"""Opt-in wall-time and resident-memory measurements for a single build."""

from __future__ import annotations

import json
import sys
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from time import perf_counter

import click


def peak_rss_bytes() -> int | None:
    """Return the process high-water mark, in bytes (not a per-stage delta)."""
    try:
        import resource
    except ImportError:
        return None
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if sys.platform == "darwin" else rss * 1024


class BuildProfile:
    def __init__(self, incremental: bool):
        self.started = self.last = perf_counter()
        self.stage = "setup"
        self.mode = "incremental" if incremental else "full"
        self.stages: list[dict] = []
        self.work: dict[str, int] = {}

    def mark(self, name: str) -> None:
        now = perf_counter()
        self.stages.append({
            "stage": self.stage,
            "wall_s": now - self.last,
            "peak_rss_bytes": peak_rss_bytes(),
        })
        if self.work:
            self.stages[-1]["work"] = self.work
            self.work = {}
        self.stage = name
        self.last = now

    def finish(self, success: bool) -> dict:
        self.mark("end")
        return {
            "version": 1, "mode": self.mode, "success": success,
            "wall_s": self.last - self.started, "peak_rss_bytes": peak_rss_bytes(),
            "stages": self.stages,
        }


_current: ContextVar[BuildProfile | None] = ContextVar("build_profile", default=None)


def stage(name: str) -> None:
    """Start the next non-overlapping stage. No clock reads in ordinary builds."""
    profile = _current.get()
    if profile is not None:
        profile.mark(name)


def count_work(name: str, amount: int = 1) -> None:
    """Accumulate a work counter in this occurrence of the active build stage.

    Pass counts already available to the caller. Do not walk a collection to measure it.
    """
    profile = _current.get()
    if profile is not None:
        profile.work[name] = profile.work.get(name, 0) + amount


def full_fallback() -> None:
    profile = _current.get()
    if profile is not None:
        profile.mode = "fallback"


def no_op() -> None:
    """Mark the build as the no-op fast path: nothing changed, so nothing was written."""
    profile = _current.get()
    if profile is not None:
        profile.mode = "noop"


def reused() -> None:
    """Mark the build as a switch back to a kept revision: CURRENT was pointed at it again, nothing was built."""
    profile = _current.get()
    if profile is not None:
        profile.mode = "reuse"


def profile_build(build):
    @click.option("--profile", type=click.Path(path_type=Path, dir_okay=False), metavar="NEW_FILE",
                  help="Write stage times and peak RSS as JSON to a new file.")
    @wraps(build)
    def wrapped(*args, profile: Path | None = None, **kwargs):
        if profile is None:
            return build(*args, **kwargs)
        try:
            output = profile.open("x", encoding="utf-8")
        except OSError as exc:
            raise click.ClickException(f"Cannot create profile {profile}: {exc}") from exc
        with output:
            stats = BuildProfile(kwargs.get("incremental", False))
            token = _current.set(stats)
            success = False
            try:
                result = build(*args, **kwargs)
                success = True
                return result
            finally:
                _current.reset(token)
                json.dump(stats.finish(success), output, indent=2)
    return wrapped
