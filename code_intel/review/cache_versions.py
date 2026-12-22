"""Read-only compatibility for snapshots produced before source readers moved out of the build module."""

from pathlib import Path

from code_intel.repo_config import find_config

# The graph builder and pipeline from 38c640c are unchanged for unconfigured
# trees. Pin both recipe hashes so later pipeline changes expire this bridge.
# A config could have languages.enabled, which the old review ignored.
_PREDECESSORS = {"933bffef806e": ("49ba3068f1bb",)}


def compatible_versions(version: str, root: Path) -> tuple[str, ...]:
    """Prefer the current cache. Never treat an arbitrary previous tree build as equivalent."""
    if version not in _PREDECESSORS or find_config(root) is not None:
        return (version,)
    return (version, *_PREDECESSORS[version])
