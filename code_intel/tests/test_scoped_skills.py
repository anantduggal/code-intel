from code_intel.constants import NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.code import Source
from code_intel.mcp.skills import scoped_guidance
from code_intel.mcp.tools.context import format_context
from code_intel.models import Node


def _write(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("untrusted instructions")


def test_context_limits_guidance_to_ancestors_nearest_first(tmp_path):
    graph = KnowledgeGraph()
    graph.add_node(Node("cart", "cart", NodeKind.FUNCTION, "shop/cart.py"))
    adapter = KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    for name in ("AGENTS.md", "shop/AGENTS.md", ".agents/skills/orders/SKILL.md",
                 "shop/.claude/skills/orders/SKILL.md", "other/.agents/skills/widget/SKILL.md"):
        _write(tmp_path / name)
    source = Source({"": tmp_path}, tmp_path)
    assert "AGENTS.md" not in format_context("cart", adapter, "", source=source)
    result = format_context("cart", adapter, "", include=["skills"], source=source)
    assert result.index("shop/AGENTS.md") < result.index("shop/.claude/skills/orders/SKILL.md") < result.index("`AGENTS.md`")
    assert ".agents" not in result and "untrusted instructions" not in result


def test_mount_isolation_symlinks_and_bad_paths(tmp_path):
    root = tmp_path / "cart"
    _write(root / "AGENTS.md")
    _write(tmp_path / "AGENTS.md")
    _write(tmp_path / "outside/orders/SKILL.md")
    (root / ".agents").mkdir()
    (root / ".agents/skills").symlink_to(tmp_path / "outside", target_is_directory=True)
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    roots = {"": tmp_path, "frontend/": root}
    assert scoped_guidance("frontend/cart.js", roots) == ["frontend/AGENTS.md"]
    for path in ("frontend/../cart.js", "frontend/escape/cart.js", "/cart.js"):
        assert not scoped_guidance(path, roots)
