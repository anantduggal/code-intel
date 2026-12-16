"""The core install works without any vendor SDK (optional extras).

Each check runs in a fresh interpreter with an import blocker on ``sys.meta_path`` that makes the
vendor SDKs look uninstalled, so the dev environment (which has every extra) cannot mask a stray import.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from code_intel.extras import MissingExtraError, has_extra, has_module, require

REPO_ROOT = Path(__file__).resolve().parents[2]

# Vendor SDKs that must never be needed by the core install.
BLOCKED = ("google.genai", "google.oauth2", "google.auth", "anthropic", "pinecone", "notion_client")

_BLOCKER = textwrap.dedent(
    """
    import sys
    from importlib.abc import MetaPathFinder

    BLOCKED = {blocked!r}

    class _Blocker(MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if any(name == b or name.startswith(b + ".") for b in BLOCKED):
                raise ModuleNotFoundError(f"blocked for test: {{name}}", name=name)
            return None

    sys.meta_path.insert(0, _Blocker())

    def loaded_vendor_modules():
        return sorted(m for m in sys.modules if any(m == b or m.startswith(b + ".") for b in BLOCKED))
    """
).format(blocked=BLOCKED)


def _run_blocked(body: str, tmp_path: Path, env_extra: dict[str, str] | None = None) -> dict:
    """Run *body* in a child interpreter with vendor SDKs blocked; it must print one JSON line."""
    script = tmp_path / "child.py"
    script.write_text(_BLOCKER + "\n" + textwrap.dedent(body))
    env = {k: v for k, v in os.environ.items() if k not in {"PINECONE_API_KEY", "ANTHROPIC_API_KEY", "GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"}}
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.update(env_extra or {})
    proc = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, f"child failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr[-4000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _make_shop_repo(root: Path) -> Path:
    repo = root / "shop"
    (repo / "shop").mkdir(parents=True)
    (repo / "shop" / "__init__.py").write_text("")
    (repo / "shop" / "cart.py").write_text(
        textwrap.dedent(
            '''
            class Cart:
                """A shopping cart."""

                def __init__(self):
                    self.items = []

                def add(self, product, qty=1):
                    self.items.append((product, qty))

                def total(self):
                    return sum(price_of(p) * q for p, q in self.items)


            def price_of(product):
                return 10


            def unused_helper():
                return None
            '''
        )
    )
    (repo / "shop" / "orders.py").write_text(
        textwrap.dedent(
            '''
            from shop.cart import Cart


            def place_order(products):
                """Place an order for a list of products."""
                cart = Cart()
                for p in products:
                    cart.add(p)
                return checkout(cart)


            def checkout(cart):
                return cart.total()
            '''
        )
    )
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


# ---------------------------------------------------------------------------
# extras helpers
# ---------------------------------------------------------------------------


def test_require_returns_module() -> None:
    assert require("embeddings", "json").dumps({}) == "{}"


def test_require_missing_names_the_extra() -> None:
    with pytest.raises(MissingExtraError) as exc:
        require("intent", "no_such_module_for_code_intel_test")
    assert exc.value.extra == "intent"
    assert "pip install 'code-intel[intent]'" in str(exc.value)
    assert isinstance(exc.value, ImportError)


def test_has_module_and_has_extra() -> None:
    assert has_module("json")
    assert not has_module("no_such_module_for_code_intel_test")
    assert has_extra("intent")  # the dev environment installs every extra
    assert not has_extra("no_such_extra")  # an unknown extra is never reported as installed


def test_vendor_sdks_are_not_core_dependencies() -> None:
    import tomllib

    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    core = " ".join(project["dependencies"]).lower()
    for dist in ("google-genai", "anthropic", "pinecone", "notion-client"):
        assert dist not in core, f"{dist} must be an optional extra, not a core dependency"
    extras = project["optional-dependencies"]
    assert {"embeddings", "synthesis", "intent", "all"} <= set(extras)


# ---------------------------------------------------------------------------
# core install with vendor SDKs blocked
# ---------------------------------------------------------------------------


def test_imports_and_help_without_vendor_sdks(tmp_path: Path) -> None:
    out = _run_blocked(
        """
        import json
        import code_intel.cli, code_intel.explorer.app, code_intel.mcp.server
        import code_intel.synthesis.synthesizer, code_intel.synthesis.store
        import code_intel.intent.store, code_intel.intent.notion_enricher, code_intel.intent.linear_enricher
        import search.embeddings, search.hybrid
        from click.testing import CliRunner
        res = CliRunner().invoke(code_intel.cli.cli, ["--help"])
        build_help = CliRunner().invoke(code_intel.cli.cli, ["build", "--help"])
        print(json.dumps({"help": res.exit_code, "build_help": build_help.exit_code, "loaded": loaded_vendor_modules()}))
        """,
        tmp_path,
    )
    assert out == {"help": 0, "build_help": 0, "loaded": []}


def test_build_and_core_mcp_tools_without_vendor_sdks(tmp_path: Path) -> None:
    repo = _make_shop_repo(tmp_path)
    # PINECONE_API_KEY is set on purpose: the intent tools must still be skipped because the extra is missing.
    out = _run_blocked(
        f"""
        import asyncio, json
        from pathlib import Path
        from click.testing import CliRunner
        from code_intel.cli import cli
        from code_intel.constants import NodeKind

        repo = Path({str(repo)!r})
        db = repo / ".code-intel" / "graph.db"
        build = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
        result = {{"build_exit": build.exit_code, "build_out": build.output[-2000:]}}

        from code_intel.explorer.app import create_mcp_server
        mcp = create_mcp_server(db)
        result["instructions"] = mcp.instructions

        async def main():
            tools = sorted(t.name for t in await mcp.list_tools())
            fn = f"shop/orders.py:place_order:{{NodeKind.FUNCTION}}"
            calls = {{
                "query": {{"query": "place order", "mode": "bm25"}},
                "query_hybrid_fallback": {{"query": "cart total", "mode": "hybrid"}},
                "context": {{"symbol": fn}},
                "impact": {{"symbol": f"shop/cart.py:price_of:{{NodeKind.FUNCTION}}", "include": ["all"]}},
                "cypher": {{"query": "MATCH (n:CodeNode) RETURN count(n)"}},
                "dead_code": {{"include": ["all"]}},
                "detect_changes": {{}},
            }}
            outputs = {{}}
            for key, args in calls.items():
                name = key.split("_hybrid")[0]
                res = await mcp.call_tool(name, args)
                content = res[0] if isinstance(res, tuple) else res
                outputs[key] = "".join(getattr(c, "text", "") for c in content)
            return tools, outputs

        tools, outputs = asyncio.run(main())
        result.update(tools=tools, outputs=outputs, loaded=loaded_vendor_modules())
        print(json.dumps(result))
        """,
        tmp_path,
        env_extra={"PINECONE_API_KEY": "test-not-a-real-key", "CODE_INTEL_TOOLS": "all"},
    )
    assert out["build_exit"] == 0, out["build_out"]
    # no semantic index: the build's note names the local model's step (no API key). The note's wording and the
    # absence of a warning are pinned in test_cli_touches; this test checks the build runs without vendor SDKs.
    assert "code-intel models pull" in out["build_out"]
    assert out["loaded"] == []

    tools = set(out["tools"])
    assert {"query", "context", "impact", "detect_changes", "diff_impact", "dead_code", "coupling", "cypher"} <= tools
    assert not tools & {"query_intent", "link_doc", "query_feature"}
    assert "query_intent" not in out["instructions"] and "query_feature" not in out["instructions"]

    outputs = out["outputs"]
    assert "place_order" in outputs["query"]
    assert "Hybrid unavailable" in outputs["query_hybrid_fallback"]
    assert "place_order" in outputs["context"]
    assert "total" in outputs["impact"], outputs["impact"]  # Cart.total calls price_of
    assert outputs["cypher"].strip()
    assert "unused_helper" in outputs["dead_code"]
    assert outputs["detect_changes"].strip()


def test_synthesize_without_extra_exits_with_hint(tmp_path: Path) -> None:
    out = _run_blocked(
        """
        import json
        from click.testing import CliRunner
        from code_intel.cli import cli
        res = CliRunner().invoke(cli, ["synthesize", "42"])
        print(json.dumps({"exit": res.exit_code, "out": res.output, "loaded": loaded_vendor_modules()}))
        """,
        tmp_path,
        env_extra={"ANTHROPIC_API_KEY": "test-not-a-real-key"},
    )
    assert out["exit"] == 1
    assert "pip install 'code-intel[synthesis]'" in out["out"]
    assert out["loaded"] == []


def test_instructions_list_intent_tools_only_when_registered() -> None:
    from code_intel.mcp.surface import enabled_tools, instructions

    everything = enabled_tools({"CODE_INTEL_TOOLS": "all"})
    without_intent = everything - {"query_intent", "link_doc", "query_feature"}
    assert "query_intent" not in instructions(without_intent)
    assert "query_intent" in instructions(everything)
    assert "GCP_CREDENTIALS_JSON" not in instructions(everything)
    # core tools (cypher among them) are named by their own descriptions, not the instructions
    for always in ("list_features", "feature_context", "feature_flag", "api_surface"):
        assert always in instructions(without_intent)
