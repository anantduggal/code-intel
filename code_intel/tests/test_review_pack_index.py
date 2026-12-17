"""Rule eligibility depends on the committed graph, including imports outside the changed files."""

from pathlib import Path
from unittest.mock import patch

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.review.checks import build_context
from code_intel.review.coverage import Coverage
from code_intel.review.linemap import Diff
from code_intel.review.resident import PreparedSide
from code_intel.review.rulepacks import enabled_packs
from code_intel.review.snapshot import Snapshot


def test_rule_selection_keeps_registry_order_and_excludes_local_packages(tmp_path: Path):
    graph = KnowledgeGraph()
    for name in ("celery/tasks", "fastapi.routing", "fastapi", "temporalio/workflow", "pydantic"):
        graph.add_node(Node(name, name, NodeKind.EXTERNAL_MODULE, ""))
    for path in ("packages/jobs/src/celery/app.py", "pydantic/__init__.py"):
        graph.add_node(Node(path, path, NodeKind.FILE, path))
    sha = "b" * 40
    side = PreparedSide(Snapshot("head", sha, tmp_path, graph))
    for _ in range(2):
        ix = side.for_revision(sha)
        ctx = build_context(ix, ix, Diff(sha, sha), Coverage(set(), set(), [], []))
        with patch.object(ix, "nodes") as nodes:
            keys = [pack.key for pack in enabled_packs(ctx)]
            nodes.values.assert_not_called()
        assert keys == [
            "workflow-determinism",
            "lifespan-events",
            "yield-dependency-cleanup",
        ]
