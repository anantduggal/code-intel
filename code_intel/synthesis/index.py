"""Feature documentation JSON index and _index.md generator.

Maintains a ``.feature_index.json`` file alongside the feature docs directory,
providing deterministic listing, filtering, and a human-readable markdown index.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from code_intel.agent.setup import _write
from code_intel.synthesis.frontmatter import parse_frontmatter

logger = logging.getLogger(__name__)

FEATURES_DIR = "docs/features"  # where the feature docs of a repository stand


class FeatureIndex:
    """JSON-backed index of synthesized feature documents.

    Stores metadata for each feature keyed by slug, enabling
    deterministic listing, filtering by tags/scope/date, and
    regeneration of ``_index.md``.
    """

    def __init__(self, base_dir: Path) -> None:
        self._path = base_dir / ".feature_index.json"
        self._base_dir = base_dir

    def _load(self) -> dict[str, dict[str, Any]]:
        """Load the JSON index from disk, or return an empty dict."""
        if not self._path.exists():
            return {}
        try:
            return json.loads(self._path.read_text())
        except (json.JSONDecodeError, OSError):
            logger.warning("Failed to read feature index at %s, starting fresh", self._path)
            return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        """Write the JSON index to disk."""
        _write(self._path, json.dumps(data, indent=2, default=str) + "\n", dry_run=False)

    def update(self, slug: str, entry: dict[str, Any]) -> None:
        """Add or update an entry in the index."""
        data = self._load()
        data[slug] = entry
        self._save(data)

    def remove(self, slug: str) -> None:
        """Remove an entry from the index if it exists."""
        data = self._load()
        if slug in data:
            del data[slug]
            self._save(data)

    def get(self, slug: str) -> dict[str, Any] | None:
        """Return an entry by slug, or None if not found."""
        data = self._load()
        return data.get(slug)

    def items(self) -> list[tuple[str, dict[str, Any]]]:
        """Return all index entries as a list of ``(slug, metadata)`` tuples."""
        data = self._load()
        return list(data.items())

    def list_features(
        self,
        tags: list[str] | None = None,
        scope_type: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict[str, Any]]:
        """List features with optional filtering and date-descending sort.

        Args:
            tags: If provided, only include features whose tags intersect.
            scope_type: If provided, exact match on ``scope_type``.
            date_from: If provided, only features with ``date >= date_from``.
            date_to: If provided, only features with ``date <= date_to``.

        Returns:
            Sorted list of feature dicts (each includes a ``slug`` key).
        """
        data = self._load()
        results: list[dict[str, Any]] = []

        for slug, entry in data.items():
            # Tag filter: intersection
            if tags:
                entry_tags = entry.get("tags", [])
                if not set(tags) & set(entry_tags):
                    continue

            # Scope type filter: exact match
            if scope_type and entry.get("scope_type") != scope_type:
                continue

            # Date range filters: string comparison (ISO dates)
            entry_date = entry.get("date", "")
            if date_from and entry_date < date_from:
                continue
            if date_to and entry_date > date_to:
                continue

            results.append({"slug": slug, **entry})

        # Sort by date descending
        results.sort(key=lambda x: x.get("date", ""), reverse=True)
        return results

    def generate_index_md(self, docs_dir: Path) -> None:
        """Generate ``_index.md`` grouped by month/year from the JSON index.

        Writes to ``docs_dir/_index.md``.
        """
        data = self._load()
        if not data:
            content = "# Feature Documentation Index\n\nNo features documented yet.\n"
            _write(docs_dir / "_index.md", content, dry_run=False)
            return

        # Group by month/year
        groups: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for slug, entry in data.items():
            date_str = entry.get("date", "")
            if len(date_str) >= 7:
                month_key = date_str[:7]  # YYYY-MM
            else:
                month_key = "Unknown"
            groups.setdefault(month_key, []).append((slug, entry))

        # Sort groups by month descending
        sorted_months = sorted(groups.keys(), reverse=True)

        lines = ["# Feature Documentation Index", ""]
        for month_key in sorted_months:
            # Format as "Month Year"
            try:
                year, month = month_key.split("-")
                month_names = [
                    "",
                    "January",
                    "February",
                    "March",
                    "April",
                    "May",
                    "June",
                    "July",
                    "August",
                    "September",
                    "October",
                    "November",
                    "December",
                ]
                month_label = f"{month_names[int(month)]} {year}"
            except (ValueError, IndexError):
                month_label = month_key

            lines.append(f"## {month_label}")
            lines.append("")

            # Sort entries within month by date descending
            entries = sorted(groups[month_key], key=lambda x: x[1].get("date", ""), reverse=True)
            for slug, entry in entries:
                title = entry.get("title", slug)
                scope = entry.get("scope", "")
                date = entry.get("date", "")
                lines.append(f"- [{title}]({slug}.md) -- {scope} ({date})")

            lines.append("")

        _write(docs_dir / "_index.md", "\n".join(lines), dry_run=False)
        logger.info("Generated _index.md with %d features", len(data))

    def rebuild_from_markdown(self, docs_dir: Path) -> int:
        """Rebuild the JSON index from markdown files in the given directory.

        Globs all ``*.md`` files except ``_index.md``, parses frontmatter,
        and rebuilds the index data.

        Returns:
            Count of features indexed.
        """
        data: dict[str, dict[str, Any]] = {}

        for md_file in sorted(docs_dir.glob("*.md")):
            if md_file.name == "_index.md":
                continue

            try:
                content = md_file.read_text()
            except OSError:
                logger.warning("Failed to read %s, skipping", md_file)
                continue

            fm, body = parse_frontmatter(content)
            if not fm:
                logger.warning("No frontmatter in %s, skipping", md_file)
                continue

            slug = fm.get("slug", md_file.stem)

            # Extract summary from body (first non-heading, non-empty line)
            summary = ""
            for line in body.split("\n"):
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    summary = stripped[:200]
                    break

            data[slug] = {
                "title": fm.get("title", slug),
                "date": fm.get("date", ""),
                "scope": fm.get("scope", ""),
                "scope_type": fm.get("scope_type", ""),
                "tags": fm.get("tags", []),
                "changed_files": fm.get("changed_files", []),
                "key_symbols": fm.get("key_symbols", []),
                "summary": summary,
            }

        self._save(data)
        logger.info("Rebuilt feature index with %d features from %s", len(data), docs_dir)
        return len(data)
