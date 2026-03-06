"""Core data models for the knowledge graph.

Defines the two primitives that all pipeline stages produce:
  - ``Node``: a code entity (function, class, file, endpoint, etc.)
  - ``Edge``: a directed relationship between two nodes (calls, imports, extends, etc.)
"""

from dataclasses import dataclass, field
from typing import Any

from code_intel.constants import EdgeType, NodeKind


@dataclass
class Node:
    """A node in the knowledge graph representing a code entity."""

    id: str  # Composite: {file_path}:{symbol_name}:{kind}
    name: str
    kind: NodeKind
    file_path: str
    start_line: int | None = None
    end_line: int | None = None
    docstring: str | None = None
    size_bytes: int | None = None
    line_count: int | None = None
    # Phase 3: Symbol-specific fields
    qualified_name: str | None = None
    decorators: list[str] | None = None
    parameters: str | None = None  # Raw parameter string e.g. "(self, url: str, timeout: int = 30)"
    is_async: bool | None = None
    is_test: bool | None = None
    source: str | None = None  # Signature+docstring always; full body only for <=10 lines
    metadata: dict[str, Any] | None = None  # Extensible: Pydantic fields, dataclass info, etc.


@dataclass
class Edge:
    """A directed edge in the knowledge graph representing a relationship between code entities."""

    source_id: str
    target_id: str
    type: EdgeType
    confidence: float = 1.0  # 0.0-1.0, defaults to 1.0
    metadata: dict[str, Any] = field(default_factory=dict)
