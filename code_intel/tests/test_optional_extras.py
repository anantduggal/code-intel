"""The core install works without any vendor SDK (optional extras).

Each check runs in a fresh interpreter with an import blocker on ``sys.meta_path`` that makes the
vendor SDKs look uninstalled, so the dev environment (which has every extra) cannot mask a stray import.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

from code_intel import extras
from code_intel.extras import EXTRA_MODULES, EXTRA_PACKAGES, LOCAL_SEARCH, MissingExtraError, has_extra, has_module, how_to_add, require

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
    assert str(exc.value).endswith(f"the optional 'intent' extra: {how_to_add('pinecone>=5.0', 'notion-client>=2.0')}")
    assert isinstance(exc.value, ImportError)


def _environment(monkeypatch: pytest.MonkeyPatch, prefix: Path, *modules: str) -> None:
    """code-intel runs in *prefix*, where these modules are."""
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", str(prefix / "bin" / "python"))
    monkeypatch.setattr(extras, "has_module", lambda module: module in modules)


def test_an_extra_is_added_to_the_environment_that_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only its packages: with our repository in the line, pip would put the newest version in place of the user's checkout."""
    intent = EXTRA_PACKAGES["intent"]
    _environment(monkeypatch, tmp_path, "pip", "anthropic")
    assert how_to_add(*intent) == f'{tmp_path}/bin/python -m pip install "pinecone>=5.0" "notion-client>=2.0"'
    _environment(monkeypatch, tmp_path)  # `uv venv` puts no pip in
    assert how_to_add(LOCAL_SEARCH) == f'uv pip install --python {tmp_path}/bin/python "fastembed>=0.10,<0.11"'
    _environment(monkeypatch, tmp_path / "with space", "pip")
    assert how_to_add(LOCAL_SEARCH).startswith(f'"{tmp_path}/with space/bin/python" -m pip install ')


PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"
US = "https://github.com/anantduggal/code-intel"


@pytest.mark.parametrize(("receipt", "command"), [  # the receipts are uv 0.7.5's own
    ([{"name": "code-intel", "git": US}], f'"code-intel @ git+{US}"'),
    ([{"name": "code-intel", "extras": ["embeddings"], "git": f"{US}?rev=v1.2"}, {"name": "pinecone"}],
     f'--with "pinecone" --with "anthropic>=0.40" "code-intel[embeddings] @ git+{US}@v1.2"'),
    ([{"name": "code-intel", "directory": "/my work/code-intel"}, {"name": "team-rules", "editable": "/plug"}],
     '--with-editable "/plug" --with "anthropic>=0.40" "code-intel @ file:///my%20work/code-intel"'),
    ([{"name": "code-intel", "editable": "/code-intel"}, {"name": "idna", "marker": "python_full_version >= '3.9'", "specifier": ">=3"}],
     """--with "idna>=3 ; python_full_version >= '3.9'" --with "anthropic>=0.40" -e "/code-intel\""""),
    ([{"name": "code-intel", "extras": ["intent"], "editable": "/code-intel"}, {"name": "plug", "extras": ["a", "b"], "editable": "/plug"}],
     '--with-editable "/plug[a,b]" --with "anthropic>=0.40" -e "/code-intel[intent]"'),
    ([{"name": "code-intel", "path": "/w/code_intel-1-py3-none-any.whl"}, {"name": "x", "git": "https://y/z?subdirectory=a&branch=b#c0"}],
     '--with "x @ git+https://y/z@b#subdirectory=a" --with "anthropic>=0.40" "code-intel @ file:///w/code_intel-1-py3-none-any.whl"'),
    ([{"name": "code-intel", "specifier": ">=1"}], f'"code-intel @ git+{US}"'),  # from its repository, not by its bare name
])
def test_uv_tool_is_given_the_same_installation_again(receipt: list, command: str) -> None:
    """`uv tool install --force` drops what its command does not name: a pinned version, an extra, somebody's own plug-in."""
    if "anthropic" not in command:
        command = f'--with "anthropic>=0.40" {command}'
    tool = {"requirements": receipt, "python": "3.12", "entrypoints": []}
    assert extras._uv_tool_again(tool, EXTRA_PACKAGES["synthesis"]) == f"uv tool install --force --python {PYTHON} {command}"


@pytest.mark.parametrize("more", [{"options": {"index": [{"url": "https://pypi.example.com"}]}}, {"constraints": [{"name": "numpy"}]}, {"python": "3.12", "new": 1},
                                  {"requirements": [{"name": "code-intel", "virtual": "/x"}]},
                                  # uv keeps an address as it was typed, and this text goes to logs and to a model: no password, no signature in it
                                  {"requirements": [{"name": "code-intel", "git": US}, {"name": "plug", "url": "https://robot:WORD@example.com/plug.whl"}]},
                                  {"requirements": [{"name": "code-intel", "git": US}, {"name": "plug", "url": "https://example.com/plug.whl?token=WORD"}]},
                                  {"requirements": [{"name": "code-intel", "git": US}, {"name": "plug", "git": "https://robot:WORD@example.com/plug?rev=v1"}]},
                                  {"requirements": [{"name": "code-intel", "git": US}, {"name": "plug", "git": "https://WORD@example.com/plug"}]},
                                  {"requirements": [{"name": "code-intel", "url": "https://robot:WORD@example.com/code_intel.whl"}]}])
def test_what_we_cannot_repeat_is_left_to_the_users_own_command(more: dict) -> None:
    tool = {"requirements": [{"name": "code-intel", "git": US}], "python": "3.12", "entrypoints": [], **more}
    said = extras._uv_tool_again(tool, (LOCAL_SEARCH,))
    assert said == 'repeat the `uv tool install` command of this installation, with --force and --with "fastembed>=0.10,<0.11" added'


def test_the_receipt_of_uv_tool_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "uv-receipt.toml").write_text(f'[tool]\nrequirements = [{{ name = "code-intel", git = "{US}" }}]\npython = "3.12"\n')
    _environment(monkeypatch, tmp_path, "pip")
    assert how_to_add(LOCAL_SEARCH).startswith("uv tool install --force ")


@pytest.mark.parametrize("there", [True, False])
def test_the_api_backend_names_the_package_only_where_it_is_missing(monkeypatch: pytest.MonkeyPatch, there: bool) -> None:
    from code_intel.review import backend

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(backend, "find_spec", lambda name: there or None)
    with pytest.raises(backend.NoBackend) as exc:
        backend.pick("api")
    assert "ANTHROPIC_API_KEY" in str(exc.value) and ("anthropic>=0.40" in str(exc.value)) is not there


def test_the_packages_of_each_extra_are_those_of_the_project() -> None:
    declared = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    assert {extra: list(packages) for extra, packages in EXTRA_PACKAGES.items()} == {extra: declared[extra] for extra in EXTRA_MODULES}


#: Where a text that a user reads can stand.
TEXTS = ("README.md", "docs/**/*.md", "code_intel/**/*.py", "code_intel/**/*.md", "pipeline/**/*.py", "search/**/*.py", ".env.example", "CONTRIBUTING.md")
#: code-intel is installed from its repository, not by its bare name, so such a command does not install it.
BARE_NAME = re.compile(
    r"""(?:\b(?:(?:pip|pipx|uv\ tool|uv\ pip)\ (?:install|inject|run)|uv\ add|uvx)\b[^\n&|;]*?[\ '"=]   # an installer, up to a word of its own
        |\binstall\ ['"`]*(?=code-intel\[))                                                      # or the words "install code-intel[..."
        code-intel(?:\[[\w,\ ]*\])?+(?![\w/.-]|['"]?\ *@)                                          # our name, and no address behind it""",
    re.VERBOSE,
)


def test_no_text_installs_code_intel_by_its_bare_name() -> None:
    for bare in ("pip install 'code-intel[intent]'", "pip install -U code-intel", "uv tool install --python 3.13 code-intel", "uvx code-intel build",
                 "uvx --from code-intel code-intel", "uv add code-intel==1.0", "pipx install code-intel", "install code-intel[embeddings] and set"):
        assert BARE_NAME.search(bare), bare
    for right in ('pip install "git+https://github.com/anantduggal/code-intel"', "pip install 'fastembed>=0.10' && code-intel models pull",
                  'uv tool install "code-intel[intent] @ git+https://github.com/anantduggal/code-intel"', "uv run code-intel build", "pip install -e .", "uvx ruff check\ncode-intel build"):
        assert not BARE_NAME.search(right), right
    files = [file for place in TEXTS for file in REPO_ROOT.glob(place) if "tests" not in file.parts]
    assert len(files) > 100
    found = [f"{file.relative_to(REPO_ROOT)}: {m[0]}" for file in files for m in BARE_NAME.finditer(file.read_text(encoding="utf-8"))]
    assert not found, found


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
        import code_intel.cli, code_intel.explorer.app, code_intel.mcp.stdio_server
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
                "sql": {{"query": "SELECT count(*) FROM CodeNode"}},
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
    assert {"query", "context", "impact", "detect_changes", "diff_impact", "dead_code", "coupling", "sql"} <= tools
    assert not tools & {"query_intent", "link_doc", "query_feature"}
    assert "query_intent" not in out["instructions"] and "query_feature" not in out["instructions"]

    outputs = out["outputs"]
    assert "place_order" in outputs["query"]
    assert "Hybrid unavailable" in outputs["query_hybrid_fallback"] and "set GCP_CREDENTIALS_JSON" in outputs["query_hybrid_fallback"]
    assert "place_order" in outputs["context"]
    assert "total" in outputs["impact"], outputs["impact"]  # Cart.total calls price_of
    assert outputs["sql"].strip()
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
    assert "Next: " in out["out"] and '"anthropic>=0.40"' in out["out"]
    assert out["loaded"] == []


def test_instructions_list_intent_tools_only_when_registered() -> None:
    from code_intel.mcp.surface import enabled_tools, instructions

    everything = enabled_tools({"CODE_INTEL_TOOLS": "all"})
    without_intent = everything - {"query_intent", "link_doc", "query_feature"}
    assert "query_intent" not in instructions(without_intent)
    assert "query_intent" in instructions(everything)
    assert "GCP_CREDENTIALS_JSON" not in instructions(everything)
    # core tools (sql among them) are named by their own descriptions, not the instructions
    for always in ("list_features", "feature_context", "api_surface"):
        assert always in instructions(without_intent)
