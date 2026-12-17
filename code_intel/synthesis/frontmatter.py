"""Front matter of the markdown feature docs: the ``---`` block of simple YAML this package writes at their top."""

from __future__ import annotations

from typing import Any


def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """``(front matter, body)`` of a markdown doc. The front matter runs from the opening ``---`` to the next ``---``
    anywhere after it (even inside a value). Without one (the doc does not start with ``---``, or has no second one)
    the front matter is ``{}`` and the body is the whole doc."""
    parts = content.split("---", 2) if content.startswith("---") else []
    if len(parts) < 3:
        return {}, content
    return _frontmatter_fields(parts[1].strip()), parts[2].lstrip("\n")


def _frontmatter_fields(text: str) -> dict[str, Any]:
    """The simple YAML this package writes: ``key: value``, and ``key:`` followed by ``- item`` lines for a list (so
    ``key: []`` is the string ``"[]"``). Double, then single, quote characters are stripped from both ends of a value
    or an item, whether or not they pair up; a value of only quotes counts as empty and starts a list. Blank lines are
    skipped; any other line ends a list, and one without a colon is ignored."""
    fields: dict[str, Any] = {}
    items: list[str] | None = None  # the list being read, if any
    for line in filter(None, map(str.strip, text.split("\n"))):
        if items is not None and line.startswith("- "):
            # The unquoting is written out twice, not as a helper: a call per line made reading 6% slower.
            items.append(line[2:].strip().strip('"').strip("'"))
            continue
        items = None
        key, colon, value = line.partition(":")
        if not colon:
            continue
        if value := value.strip().strip('"').strip("'"):
            fields[key.strip()] = value
        else:
            items = fields[key.strip()] = []
    return fields
