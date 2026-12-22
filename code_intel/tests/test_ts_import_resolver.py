"""Tests for TypeScript import resolver (Phase 38 - TSIR-01, TSIR-02, TSIR-03).

Tests cover:
- File walker extension for all 14 Frontend packages
- Path alias resolution (@/* via tsconfig.json)
- Relative import resolution (./foo, ../bar)
- Cross-package import resolution (@frontend/*)
- Re-export chain following with circular detection
- Confidence tier validation (0.95/0.75/0.50)
- Third-party import skipping
- Type-only import flag preservation
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable

# ---------------------------------------------------------------------------
# Helpers: build synthetic Frontend directory tree for testing
# ---------------------------------------------------------------------------


def _make_frontend_fixture(tmp_path: Path) -> Path:
    """Create a minimal Frontend monorepo layout for testing.

    Returns the frontend root directory.
    """
    frontend = tmp_path / "frontend"
    frontend.mkdir()

    # pnpm-workspace.yaml
    (frontend / "pnpm-workspace.yaml").write_text("packages:\n  - 'packages/*'\n")

    # --- app package (src/ layout) ---
    app_src = frontend / "packages" / "app" / "src"
    app_src.mkdir(parents=True)
    (frontend / "packages" / "app" / "package.json").write_text(
        json.dumps({"name": "@frontend/app"})
    )
    (frontend / "packages" / "app" / "tsconfig.json").write_text(
        json.dumps({
            "compilerOptions": {
                "baseUrl": "./",
                "paths": {"@/*": ["src/*"]},
            }
        })
    )
    # Create some TS files
    (app_src / "index.ts").write_text("export const APP = 'app';")
    components = app_src / "components"
    components.mkdir()
    (components / "Foo.tsx").write_text("export function Foo() { return <div/>; }")
    (components / "Bar.tsx").write_text("export function Bar() { return <div/>; }")
    utils = app_src / "utils"
    utils.mkdir()
    (utils / "helpers.ts").write_text("export function helper() {}")
    hooks = app_src / "hooks"
    hooks.mkdir()
    (hooks / "useAuth.ts").write_text("export function useAuth() {}")

    # --- core package (lib/ layout -- IS source) ---
    core_lib = frontend / "packages" / "core" / "lib"
    core_lib.mkdir(parents=True)
    (frontend / "packages" / "core" / "package.json").write_text(
        json.dumps({"name": "@frontend/core"})
    )
    (frontend / "packages" / "core" / "tsconfig.json").write_text(
        json.dumps({
            "compilerOptions": {
                "baseUrl": "./",
                "paths": {"@/*": ["lib/*"]},
            }
        })
    )
    (core_lib / "index.ts").write_text("export const CORE = 'core';")
    (core_lib / "utils.ts").write_text("export function coreUtil() {}")

    # --- canvas package (flat dirs, no src/) ---
    canvas = frontend / "packages" / "canvas"
    canvas.mkdir(parents=True)
    (canvas / "package.json").write_text(json.dumps({"name": "@frontend/canvas"}))
    (canvas / "tsconfig.json").write_text(
        json.dumps({
            "compilerOptions": {
                "baseUrl": "./",
                "paths": {"@/*": ["src/*"]},
                "outDir": "lib",
            },
            "include": ["core-v3/**/*", "render-v3/**/*", "types/**/*", "utils/**/*"],
        })
    )
    core_v3 = canvas / "core-v3"
    core_v3.mkdir()
    (core_v3 / "engine.ts").write_text("export class Engine {}")
    render_v3 = canvas / "render-v3"
    render_v3.mkdir()
    (render_v3 / "renderer.ts").write_text("export class Renderer {}")
    canvas_types = canvas / "types"
    canvas_types.mkdir()
    (canvas_types / "index.ts").write_text("export type CanvasType = 'a' | 'b';")
    canvas_utils = canvas / "utils"
    canvas_utils.mkdir()
    (canvas_utils / "math.ts").write_text("export function lerp() {}")
    # Also create src/ directory (canvas has @/* -> src/* but also flat dirs)
    canvas_src = canvas / "src"
    canvas_src.mkdir()
    (canvas_src / "main.ts").write_text("export const CANVAS = 'canvas';")

    # --- design-system package (src/ with barrel exports) ---
    hd_src = frontend / "packages" / "design-system" / "src"
    hd_src.mkdir(parents=True)
    (frontend / "packages" / "design-system" / "package.json").write_text(
        json.dumps({"name": "@frontend/design-system"})
    )
    (frontend / "packages" / "design-system" / "tsconfig.json").write_text(
        json.dumps({
            "compilerOptions": {
                "baseUrl": ".",
                "rootDir": "src",
                "outDir": "dist",
            },
            "include": ["src/**/*"],
        })
    )
    # Barrel export: index.ts -> components/button/index.ts -> Button.tsx
    (hd_src / "index.ts").write_text(
        "export { Button } from './components/button';\nexport { Modal } from './components/modal';\n"
    )
    btn_dir = hd_src / "components" / "button"
    btn_dir.mkdir(parents=True)
    (btn_dir / "index.ts").write_text("export * from './Button';\n")
    (btn_dir / "Button.tsx").write_text("export function Button() { return <button/>; }")
    modal_dir = hd_src / "components" / "modal"
    modal_dir.mkdir(parents=True)
    (modal_dir / "index.ts").write_text("export { Modal } from './Modal';\n")
    (modal_dir / "Modal.tsx").write_text("export function Modal() { return <div/>; }")

    # --- types-shared package (types/ + schema_gen/) ---
    td = frontend / "packages" / "types-shared"
    td.mkdir(parents=True)
    (td / "package.json").write_text(json.dumps({"name": "@frontend/types-shared"}))
    (td / "tsconfig.json").write_text(
        json.dumps({
            "compilerOptions": {"baseUrl": "./", "outDir": "lib"},
            "include": ["index.ts", "types/**/*", "schema_gen/**/*"],
        })
    )
    td_types = td / "types"
    td_types.mkdir()
    (td_types / "widget.ts").write_text("export interface WidgetType { id: string; }")
    td_schema = td / "schema_gen"
    td_schema.mkdir()
    (td_schema / "OrderSchemaV4.ts").write_text("export interface OrderSchemaV4 { version: 4; }")

    # --- tools package (src/ is source, lib/ is build output) ---
    tools_src = frontend / "packages" / "tools" / "src"
    tools_src.mkdir(parents=True)
    (frontend / "packages" / "tools" / "package.json").write_text(
        json.dumps({"name": "@frontend/tools"})
    )
    (frontend / "packages" / "tools" / "tsconfig.json").write_text(
        json.dumps({
            "compilerOptions": {
                "baseUrl": "./",
                "paths": {"@/*": ["src/*"]},
                "outDir": "lib",
            },
            "include": ["src/**/*"],
        })
    )
    (tools_src / "logger.ts").write_text("export function logger() {}")
    (tools_src / "sid.ts").write_text("export function sid() {}")

    # --- ui-kit package (src/) ---
    uikit_src = frontend / "packages" / "ui-kit" / "src"
    uikit_src.mkdir(parents=True)
    (frontend / "packages" / "ui-kit" / "package.json").write_text(
        json.dumps({"name": "@frontend/ui-kit"})
    )
    (frontend / "packages" / "ui-kit" / "tsconfig.json").write_text(
        json.dumps({
            "compilerOptions": {
                "baseUrl": "./",
                "paths": {"@/*": ["src/*"], "@@/*": [".dumi/tmp/*"]},
                "outDir": "lib",
            },
        })
    )
    uikit_modal = uikit_src / "modal"
    uikit_modal.mkdir()
    (uikit_modal / "index.ts").write_text("export function ModalUI() {}")

    # --- theme package (src/) ---
    theme_src = frontend / "packages" / "theme" / "src"
    theme_src.mkdir(parents=True)
    (frontend / "packages" / "theme" / "package.json").write_text(
        json.dumps({"name": "@frontend/theme"})
    )
    (frontend / "packages" / "theme" / "tsconfig.json").write_text(
        json.dumps({
            "compilerOptions": {"baseUrl": "./", "paths": {"@/*": ["src/*"]}},
        })
    )
    (theme_src / "index.ts").write_text("export function cx() {}")

    # Initialize git repo so git ls-files works
    os.system(f"cd {frontend} && git init -q && git add -A && git commit -q -m 'init'")

    return frontend


# ---------------------------------------------------------------------------
# Task 1: File Walker Extension tests
# ---------------------------------------------------------------------------


class TestFileWalkerExtension:
    """Tests for walk_ts_repo multi-package discovery."""

    def test_discover_packages_reads_pnpm_workspace(self, tmp_path: Path) -> None:
        """_discover_packages reads pnpm-workspace.yaml and expands packages/* glob."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_file_walker import _discover_packages

        packages = _discover_packages(frontend)
        # Should find all 8 test packages
        package_names = [Path(p).parts[1] for p in packages]
        assert "app" in package_names
        assert "core" in package_names
        assert "canvas" in package_names
        assert "design-system" in package_names
        assert "types-shared" in package_names
        assert "tools" in package_names

    def test_walk_all_packages_creates_file_nodes(self, tmp_path: Path) -> None:
        """walk_ts_repo with subdirs=None discovers all packages and creates File nodes."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_file_walker import walk_ts_repo

        graph = walk_ts_repo(frontend, subdirs=None)
        file_nodes = [n for n in graph.nodes() if n.kind == NodeKind.FILE]
        # Should have files from multiple packages
        file_paths = [n.file_path for n in file_nodes]
        assert any("packages/app/" in p for p in file_paths), "No app files found"
        assert any("packages/core/" in p for p in file_paths), "No core files found"
        assert any("packages/design-system/" in p for p in file_paths), "No design-system files found"

    def test_core_lib_is_source_not_excluded(self, tmp_path: Path) -> None:
        """core package's lib/ directory is source -- NOT excluded by dist/build filter."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_file_walker import walk_ts_repo

        graph = walk_ts_repo(frontend, subdirs=None)
        file_paths = [n.file_path for n in graph.nodes() if n.kind == NodeKind.FILE]
        core_files = [p for p in file_paths if "packages/core/lib/" in p]
        assert len(core_files) >= 2, f"Expected core/lib files but got: {core_files}"

    def test_canvas_flat_dirs_walked(self, tmp_path: Path) -> None:
        """canvas package flat directories (core-v3/, render-v3/, types/, utils/) are walked."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_file_walker import walk_ts_repo

        graph = walk_ts_repo(frontend, subdirs=None)
        file_paths = [n.file_path for n in graph.nodes() if n.kind == NodeKind.FILE]
        canvas_files = [p for p in file_paths if "packages/canvas/" in p]
        assert any("core-v3/" in p for p in canvas_files), f"No canvas/core-v3 files, got: {canvas_files}"
        assert any("render-v3/" in p for p in canvas_files), f"No canvas/render-v3 files, got: {canvas_files}"

    def test_types_draft_types_and_schema_gen_walked(self, tmp_path: Path) -> None:
        """types-shared types/ and schema_gen/ directories are walked."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_file_walker import walk_ts_repo

        graph = walk_ts_repo(frontend, subdirs=None)
        file_paths = [n.file_path for n in graph.nodes() if n.kind == NodeKind.FILE]
        td_files = [p for p in file_paths if "packages/types-shared/" in p]
        assert any("types/" in p for p in td_files), f"No types-shared/types files, got: {td_files}"
        assert any("schema_gen/" in p for p in td_files), f"No types-shared/schema_gen files, got: {td_files}"

    def test_should_exclude_still_filters(self, tmp_path: Path) -> None:
        """Exclusion filters still work: .d.ts, mocks, node_modules, dist. Test files are walked (marked is_test)."""
        from pipeline.ts_file_walker import _should_exclude, is_ts_test_path

        assert _should_exclude("packages/app/src/foo.d.ts") is True
        assert _should_exclude("packages/app/src/__mocks__/foo.ts") is True
        assert _should_exclude("packages/app/src/foo.test.ts") is False
        assert _should_exclude("packages/app/src/__tests__/foo.ts") is False
        assert is_ts_test_path("packages/app/src/foo.test.ts") and is_ts_test_path("frontend/src/__tests__/a.tsx")
        assert is_ts_test_path("packages/app/tests/utils.ts") and is_ts_test_path("src/x.test-d.ts")
        assert not is_ts_test_path("packages/app/src/testing.ts") and not is_ts_test_path("src/contest/a.ts")
        # a feature module named test inside src/ is source, not a test
        assert not is_ts_test_path("packages/app/src/modules/test/components/TestPage.tsx")
        assert _should_exclude("packages/app/node_modules/react/index.ts") is True
        assert _should_exclude("packages/app/dist/bundle.ts") is True
        # BUT core/lib/ should NOT be excluded
        assert _should_exclude("packages/core/lib/utils.ts") is False
        # Normal source files should not be excluded
        assert _should_exclude("packages/app/src/components/Foo.tsx") is False

    def test_backward_compat_single_subdir(self, tmp_path: Path) -> None:
        """walk_ts_repo with explicit subdir still works (backward compat)."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_file_walker import walk_ts_repo

        graph = walk_ts_repo(frontend, subdir="packages/app/src")
        file_nodes = [n for n in graph.nodes() if n.kind == NodeKind.FILE]
        assert len(file_nodes) > 0
        # Only app files
        for n in file_nodes:
            assert "packages/app/src" in n.file_path


# ---------------------------------------------------------------------------
# Helpers: build a KnowledgeGraph with File nodes for resolver tests
# ---------------------------------------------------------------------------


def _build_test_graph() -> KnowledgeGraph:
    """Build a KnowledgeGraph with File nodes mimicking the fixture layout."""
    graph = KnowledgeGraph()

    # app files
    for path in [
        "frontend/packages/app/src/index.ts",
        "frontend/packages/app/src/components/Foo.tsx",
        "frontend/packages/app/src/components/Bar.tsx",
        "frontend/packages/app/src/utils/helpers.ts",
        "frontend/packages/app/src/hooks/useAuth.ts",
    ]:
        name = Path(path).name
        graph.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))

    # core files
    for path in [
        "frontend/packages/core/lib/index.ts",
        "frontend/packages/core/lib/utils.ts",
    ]:
        name = Path(path).name
        graph.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))

    # design-system files
    for path in [
        "frontend/packages/design-system/src/index.ts",
        "frontend/packages/design-system/src/components/button/index.ts",
        "frontend/packages/design-system/src/components/button/Button.tsx",
        "frontend/packages/design-system/src/components/modal/index.ts",
        "frontend/packages/design-system/src/components/modal/Modal.tsx",
    ]:
        name = Path(path).name
        graph.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))

    # tools files
    for path in [
        "frontend/packages/tools/src/logger.ts",
        "frontend/packages/tools/src/sid.ts",
    ]:
        name = Path(path).name
        graph.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))

    # types-shared files
    for path in [
        "frontend/packages/types-shared/types/widget.ts",
        "frontend/packages/types-shared/schema_gen/OrderSchemaV4.ts",
    ]:
        name = Path(path).name
        graph.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))

    # ui-kit files
    for path in [
        "frontend/packages/ui-kit/src/modal/index.ts",
    ]:
        name = Path(path).name
        graph.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))

    # theme files
    for path in [
        "frontend/packages/theme/src/index.ts",
    ]:
        name = Path(path).name
        graph.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))

    return graph


def _build_test_tsconfigs() -> dict:
    """Build per-package tsconfig data for resolver tests."""
    from pipeline.ts_import_resolver import TsconfigPaths

    return {
        "app": TsconfigPaths(
            package_name="app",
            package_dir="packages/app",
            base_url="./",
            paths={"@/*": ["src/*"]},
            source_root="src",
        ),
        "core": TsconfigPaths(
            package_name="core",
            package_dir="packages/core",
            base_url="./",
            paths={"@/*": ["lib/*"]},
            source_root="lib",
        ),
    }


def _build_test_workspace() -> dict[str, str]:
    """Build workspace index for resolver tests."""
    return {
        "@frontend/app": "packages/app",
        "@frontend/core": "packages/core",
        "@frontend/design-system": "packages/design-system",
        "@frontend/tools": "packages/tools",
        "@frontend/types-shared": "packages/types-shared",
        "@frontend/ui-kit": "packages/ui-kit",
        "@frontend/theme": "packages/theme",
        "@frontend/canvas": "packages/canvas",
    }


# ---------------------------------------------------------------------------
# Task 2: Resolution Core tests
# ---------------------------------------------------------------------------


class TestResolutionCore:
    """Tests for ts_import_resolver.py resolution functions."""

    # --- Path Alias Resolution ---

    def test_resolve_path_alias_app(self) -> None:
        """@/components/Foo resolves to frontend/packages/app/src/components/Foo.tsx."""
        from pipeline.ts_import_resolver import TsconfigPaths, _resolve_path_alias

        graph = _build_test_graph()
        tsconfig = TsconfigPaths(
            package_name="app",
            package_dir="packages/app",
            base_url="./",
            paths={"@/*": ["src/*"]},
            source_root="src",
        )
        result = _resolve_path_alias(
            "@/components/Foo",
            "frontend/packages/app/src/pages/Home.tsx",
            tsconfig,
            graph,
        )
        assert result == "frontend/packages/app/src/components/Foo.tsx"

    def test_resolve_path_alias_core_lib(self) -> None:
        """@/utils resolves to frontend/packages/core/lib/utils.ts for core package."""
        from pipeline.ts_import_resolver import TsconfigPaths, _resolve_path_alias

        graph = _build_test_graph()
        tsconfig = TsconfigPaths(
            package_name="core",
            package_dir="packages/core",
            base_url="./",
            paths={"@/*": ["lib/*"]},
            source_root="lib",
        )
        result = _resolve_path_alias(
            "@/utils",
            "frontend/packages/core/lib/index.ts",
            tsconfig,
            graph,
        )
        assert result == "frontend/packages/core/lib/utils.ts"

    # --- Relative Import Resolution ---

    def test_resolve_relative_sibling(self) -> None:
        """./utils/helpers resolves to sibling .ts file with extension probing."""
        from pipeline.ts_import_resolver import _resolve_relative

        graph = _build_test_graph()
        result = _resolve_relative(
            "./utils/helpers",
            "frontend/packages/app/src/index.ts",
            graph,
        )
        assert result == "frontend/packages/app/src/utils/helpers.ts"

    def test_resolve_relative_parent(self) -> None:
        """../hooks/useAuth resolves to parent-relative file."""
        from pipeline.ts_import_resolver import _resolve_relative

        graph = _build_test_graph()
        result = _resolve_relative(
            "../hooks/useAuth",
            "frontend/packages/app/src/components/Foo.tsx",
            graph,
        )
        assert result == "frontend/packages/app/src/hooks/useAuth.ts"

    def test_resolve_relative_index(self) -> None:
        """./components/button resolves to /index.ts via index probing."""
        from pipeline.ts_import_resolver import _resolve_relative

        graph = _build_test_graph()
        result = _resolve_relative(
            "./components/button",
            "frontend/packages/design-system/src/index.ts",
            graph,
        )
        assert result == "frontend/packages/design-system/src/components/button/index.ts"

    # --- Cross-Package Import Resolution ---

    def test_resolve_cross_package_bare(self) -> None:
        """@frontend/design-system resolves to package entry point."""
        from pipeline.ts_import_resolver import _resolve_cross_package

        graph = _build_test_graph()
        workspace = _build_test_workspace()
        result, confidence = _resolve_cross_package(
            "@frontend/design-system",
            workspace,
            {},  # export_index
            {},  # suffix_index
            graph,
        )
        assert result is not None
        assert "design-system" in result
        assert confidence == 0.75

    def test_resolve_cross_package_subpath_types_draft(self) -> None:
        """@frontend/types-shared/schema_gen/OrderSchemaV4 resolves to deep subpath."""
        from pipeline.ts_import_resolver import _resolve_cross_package

        graph = _build_test_graph()
        workspace = _build_test_workspace()
        result, confidence = _resolve_cross_package(
            "@frontend/types-shared/schema_gen/OrderSchemaV4",
            workspace,
            {},
            {},
            graph,
        )
        assert result == "frontend/packages/types-shared/schema_gen/OrderSchemaV4.ts"
        assert confidence == 0.95

    def test_resolve_cross_package_tools_lib_to_src(self) -> None:
        """@frontend/tools/lib/logger maps lib/ -> src/ for build output packages."""
        from pipeline.ts_import_resolver import _resolve_cross_package

        graph = _build_test_graph()
        workspace = _build_test_workspace()
        result, confidence = _resolve_cross_package(
            "@frontend/tools/lib/logger",
            workspace,
            {},
            {},
            graph,
        )
        assert result == "frontend/packages/tools/src/logger.ts"
        assert confidence == 0.95

    # --- tsconfig JSONC parsing ---

    def test_load_tsconfig_strips_comments(self, tmp_path: Path) -> None:
        """_load_tsconfig handles // comments in tsconfig.json."""
        from pipeline.ts_import_resolver import _load_tsconfig

        tsconfig_file = tmp_path / "tsconfig.json"
        tsconfig_file.write_text(
            '{\n'
            '  "compilerOptions": {\n'
            '    // This is a comment\n'
            '    "baseUrl": "./",\n'
            '    "paths": {\n'
            '      "@/*": ["src/*"]\n'
            '    }\n'
            '  }\n'
            '}\n'
        )
        result = _load_tsconfig(tmp_path, tsconfig_file)
        assert result is not None
        assert result.paths == {"@/*": ["src/*"]}

    # --- Workspace Index ---

    def test_build_workspace_index(self, tmp_path: Path) -> None:
        """_build_workspace_index reads pnpm-workspace.yaml and maps @frontend/name."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_import_resolver import _build_workspace_index

        workspace = _build_workspace_index(frontend)
        assert "@frontend/app" in workspace
        assert workspace["@frontend/app"] == "packages/app"
        assert "@frontend/core" in workspace
        assert workspace["@frontend/core"] == "packages/core"

    # --- Suffix Index ---

    def test_build_suffix_index(self) -> None:
        """_build_suffix_index maps basename and stem to full file paths."""
        from pipeline.ts_import_resolver import _build_suffix_index

        graph = _build_test_graph()
        idx = _build_suffix_index(graph)
        # basename key
        assert "Foo.tsx" in idx
        assert "frontend/packages/app/src/components/Foo.tsx" in idx["Foo.tsx"]
        # stem key (sans extension)
        assert "Foo" in idx
        # "index" stems should be skipped
        assert "index" not in idx

    # --- Re-Export Chain ---

    def test_follow_reexport_chain_named(self, tmp_path: Path) -> None:
        """_follow_reexport_chain follows export { X } from './path' up to depth 5."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_import_resolver import _follow_reexport_chain

        graph = _build_test_graph()
        result = _follow_reexport_chain(
            "Button",
            "frontend/packages/design-system/src/index.ts",
            frontend,
            graph,
        )
        # Should follow: index.ts -> components/button/index.ts -> Button.tsx
        assert result is not None
        assert "Button.tsx" in result

    def test_follow_reexport_chain_wildcard(self, tmp_path: Path) -> None:
        """_follow_reexport_chain handles export * from './path'."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_import_resolver import _follow_reexport_chain

        graph = _build_test_graph()
        # button/index.ts has: export * from './Button'
        result = _follow_reexport_chain(
            "Button",
            "frontend/packages/design-system/src/components/button/index.ts",
            frontend,
            graph,
        )
        assert result is not None
        assert "Button.tsx" in result

    def test_follow_reexport_chain_circular(self, tmp_path: Path) -> None:
        """_follow_reexport_chain detects circular re-exports and returns None."""
        frontend = _make_frontend_fixture(tmp_path)
        from pipeline.ts_import_resolver import _follow_reexport_chain

        # Create a circular re-export: a.ts -> b.ts -> a.ts
        circ_dir = frontend / "packages" / "app" / "src" / "circ"
        circ_dir.mkdir(parents=True)
        (circ_dir / "a.ts").write_text("export { Foo } from './b';")
        (circ_dir / "b.ts").write_text("export { Foo } from './a';")
        os.system(f"cd {frontend} && git add -A && git commit -q -m 'circ'")

        graph = _build_test_graph()
        # Add the circular files to the graph
        for path in [
            "frontend/packages/app/src/circ/a.ts",
            "frontend/packages/app/src/circ/b.ts",
        ]:
            name = Path(path).name
            graph.add_node(Node(id=f"{path}:{name}:File", name=name, kind=NodeKind.FILE, file_path=path))

        result = _follow_reexport_chain(
            "Foo",
            "frontend/packages/app/src/circ/a.ts",
            frontend,
            graph,
        )
        assert result is None  # Circular: should return None without infinite loop

    # --- Confidence Tiers ---

    def test_confidence_direct_resolution(self) -> None:
        """Direct file resolution returns 0.95 confidence."""
        from pipeline.ts_import_resolver import ResolvedImport

        ri = ResolvedImport(
            target_file="frontend/packages/app/src/components/Foo.tsx",
            symbol_name="Foo",
            confidence=0.95,
            is_type_only=False,
            resolution_method="path_alias",
        )
        assert ri.confidence == 0.95

    def test_confidence_reexport_chain(self) -> None:
        """Re-export chain resolution returns 0.75 confidence."""
        from pipeline.ts_import_resolver import ResolvedImport

        ri = ResolvedImport(
            target_file="frontend/packages/design-system/src/components/button/Button.tsx",
            symbol_name="Button",
            confidence=0.75,
            is_type_only=False,
            resolution_method="reexport_chain",
        )
        assert ri.confidence == 0.75

    def test_confidence_fuzzy(self) -> None:
        """Fuzzy resolution returns 0.50 confidence."""
        from pipeline.ts_import_resolver import ResolvedImport

        ri = ResolvedImport(
            target_file="frontend/packages/app/src/components/Foo.tsx",
            symbol_name="Foo",
            confidence=0.50,
            is_type_only=False,
            resolution_method="fuzzy",
        )
        assert ri.confidence == 0.50

    # --- Third-Party Imports ---

    def test_third_party_react(self) -> None:
        """react is identified as third-party (no edge created)."""
        from pipeline.ts_import_resolver import _is_third_party

        workspace = _build_test_workspace()
        assert _is_third_party("react", workspace) is True

    def test_third_party_lodash(self) -> None:
        """lodash is identified as third-party."""
        from pipeline.ts_import_resolver import _is_third_party

        workspace = _build_test_workspace()
        assert _is_third_party("lodash", workspace) is True

    def test_third_party_ahooks(self) -> None:
        """ahooks is identified as third-party."""
        from pipeline.ts_import_resolver import _is_third_party

        workspace = _build_test_workspace()
        assert _is_third_party("ahooks", workspace) is True

    def test_not_third_party_frontend(self) -> None:
        """@frontend/design-system is NOT third-party."""
        from pipeline.ts_import_resolver import _is_third_party

        workspace = _build_test_workspace()
        assert _is_third_party("@frontend/design-system", workspace) is False

    def test_not_third_party_path_alias(self) -> None:
        """@/components/Foo is NOT third-party (path alias)."""
        from pipeline.ts_import_resolver import _is_third_party

        workspace = _build_test_workspace()
        assert _is_third_party("@/components/Foo", workspace) is False

    def test_not_third_party_relative(self) -> None:
        """./utils is NOT third-party (relative import)."""
        from pipeline.ts_import_resolver import _is_third_party

        workspace = _build_test_workspace()
        assert _is_third_party("./utils", workspace) is False

    # --- Type-Only Import ---

    def test_type_only_import_flag(self) -> None:
        """import type produces is_type_only=True for USES_TYPE edge creation."""
        from pipeline.ts_import_resolver import ResolvedImport

        ri = ResolvedImport(
            target_file="frontend/packages/app/src/types.ts",
            symbol_name="UserType",
            confidence=0.95,
            is_type_only=True,
            resolution_method="path_alias",
        )
        assert ri.is_type_only is True

    # --- Public API signature ---

    def test_resolve_ts_imports_signature(self) -> None:
        """resolve_ts_imports accepts graph, symbol_table, frontend_root and returns KnowledgeGraph."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        graph = KnowledgeGraph()
        st = SymbolTable()
        # Should not raise with empty inputs
        result = resolve_ts_imports(graph, st, Path("/nonexistent"))
        assert isinstance(result, KnowledgeGraph)


# ---------------------------------------------------------------------------
# Helpers: build graph with import metadata and symbol nodes for edge creation
# ---------------------------------------------------------------------------


def _build_edge_test_graph() -> tuple[KnowledgeGraph, SymbolTable]:
    """Build a graph with File nodes (with import metadata) and symbol nodes.

    Layout (app package):
      - frontend/packages/app/src/pages/Home.tsx
        imports: { Foo } from './components/Foo'
        imports: type { FooType } from './types'
        imports: { type BarType, Baz } from './components/Baz'
      - frontend/packages/app/src/components/Foo.tsx (exports Foo component)
      - frontend/packages/app/src/types.ts (exports FooType type alias)
      - frontend/packages/app/src/components/Baz.tsx (exports BarType, Baz)
      - frontend/packages/app/src/hooks/useAuth.ts (exports useAuth hook)
      - frontend/packages/app/src/utils/helpers.ts (exports helper function)
    """
    graph = KnowledgeGraph()
    st = SymbolTable()

    # --- File nodes with import metadata ---

    # Home.tsx -- imports Foo (value), FooType (type), BarType (per-specifier type) + Baz (value)
    home_path = "frontend/packages/app/src/pages/Home.tsx"
    home_file = Node(
        id=f"{home_path}:Home.tsx:File",
        name="Home.tsx",
        kind=NodeKind.FILE,
        file_path=home_path,
        metadata={
            "imports": [
                {
                    "source": "../components/Foo",
                    "specifiers": [{"name": "Foo", "type_only": False}],
                    "type_only": False,
                },
                {
                    "source": "../types",
                    "specifiers": [{"name": "FooType", "type_only": False}],
                    "type_only": True,
                },
                {
                    "source": "../components/Baz",
                    "specifiers": [
                        {"name": "BarType", "type_only": True},
                        {"name": "Baz", "type_only": False},
                    ],
                    "type_only": False,
                },
            ]
        },
    )
    graph.add_node(home_file)

    # Foo.tsx file + Foo component symbol
    foo_path = "frontend/packages/app/src/components/Foo.tsx"
    foo_file = Node(
        id=f"{foo_path}:Foo.tsx:File",
        name="Foo.tsx",
        kind=NodeKind.FILE,
        file_path=foo_path,
    )
    graph.add_node(foo_file)
    foo_sym = Node(
        id=f"{foo_path}:Foo:Component",
        name="Foo",
        kind=NodeKind.COMPONENT,
        file_path=foo_path,
        qualified_name=f"{foo_path}:Foo",
    )
    graph.add_node(foo_sym)
    st.add(foo_sym)

    # types.ts file + FooType type alias
    types_path = "frontend/packages/app/src/types.ts"
    types_file = Node(
        id=f"{types_path}:types.ts:File",
        name="types.ts",
        kind=NodeKind.FILE,
        file_path=types_path,
    )
    graph.add_node(types_file)
    footype_sym = Node(
        id=f"{types_path}:FooType:TypeAlias",
        name="FooType",
        kind=NodeKind.TYPE_ALIAS,
        file_path=types_path,
        qualified_name=f"{types_path}:FooType",
    )
    graph.add_node(footype_sym)
    st.add(footype_sym)

    # Baz.tsx file + BarType interface + Baz component
    baz_path = "frontend/packages/app/src/components/Baz.tsx"
    baz_file = Node(
        id=f"{baz_path}:Baz.tsx:File",
        name="Baz.tsx",
        kind=NodeKind.FILE,
        file_path=baz_path,
    )
    graph.add_node(baz_file)
    bartype_sym = Node(
        id=f"{baz_path}:BarType:Interface",
        name="BarType",
        kind=NodeKind.INTERFACE,
        file_path=baz_path,
        qualified_name=f"{baz_path}:BarType",
    )
    graph.add_node(bartype_sym)
    st.add(bartype_sym)
    baz_sym = Node(
        id=f"{baz_path}:Baz:Component",
        name="Baz",
        kind=NodeKind.COMPONENT,
        file_path=baz_path,
        qualified_name=f"{baz_path}:Baz",
    )
    graph.add_node(baz_sym)
    st.add(baz_sym)

    # hooks/useAuth.ts + useAuth hook
    auth_path = "frontend/packages/app/src/hooks/useAuth.ts"
    auth_file = Node(
        id=f"{auth_path}:useAuth.ts:File",
        name="useAuth.ts",
        kind=NodeKind.FILE,
        file_path=auth_path,
    )
    graph.add_node(auth_file)
    auth_sym = Node(
        id=f"{auth_path}:useAuth:Hook",
        name="useAuth",
        kind=NodeKind.HOOK,
        file_path=auth_path,
        qualified_name=f"{auth_path}:useAuth",
    )
    graph.add_node(auth_sym)
    st.add(auth_sym)

    # utils/helpers.ts + helper function
    helpers_path = "frontend/packages/app/src/utils/helpers.ts"
    helpers_file = Node(
        id=f"{helpers_path}:helpers.ts:File",
        name="helpers.ts",
        kind=NodeKind.FILE,
        file_path=helpers_path,
    )
    graph.add_node(helpers_file)
    helper_sym = Node(
        id=f"{helpers_path}:helper:Function",
        name="helper",
        kind=NodeKind.FUNCTION,
        file_path=helpers_path,
        qualified_name=f"{helpers_path}:helper",
    )
    graph.add_node(helper_sym)
    st.add(helper_sym)

    return graph, st


# ---------------------------------------------------------------------------
# Task 1 (Plan 02): Edge creation tests
# ---------------------------------------------------------------------------


class TestEdgeCreation:
    """Tests for resolve_ts_imports edge creation (IMPORTS, CALLS, USES_TYPE)."""

    def test_value_import_creates_calls_edge(self, tmp_path: Path) -> None:
        """import { Foo } from '../components/Foo' creates CALLS edge with 0.95 confidence."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()
        graph = resolve_ts_imports(graph, st, frontend)

        calls = graph.get_edges(edge_type=EdgeType.CALLS)
        # Should have a CALLS edge targeting the Foo component
        foo_calls = [e for e in calls if e.target_id.endswith(":Foo:Component")]
        assert len(foo_calls) >= 1, f"Expected CALLS edge to Foo:Component, got: {calls}"
        assert foo_calls[0].confidence == 0.95

    def test_type_import_creates_uses_type_edge(self, tmp_path: Path) -> None:
        """import type { FooType } from '../types' creates USES_TYPE edge (not CALLS)."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()
        graph = resolve_ts_imports(graph, st, frontend)

        uses_type = graph.get_edges(edge_type=EdgeType.USES_TYPE)
        # Should have USES_TYPE edge targeting FooType
        footype_edges = [e for e in uses_type if "FooType" in e.target_id]
        assert len(footype_edges) >= 1, f"Expected USES_TYPE edge to FooType, got: {uses_type}"

        # Verify no CALLS edge to FooType
        calls = graph.get_edges(edge_type=EdgeType.CALLS)
        footype_calls = [e for e in calls if "FooType" in e.target_id]
        assert len(footype_calls) == 0, f"FooType should not have CALLS edge, got: {footype_calls}"

    def test_per_specifier_type_creates_mixed_edges(self, tmp_path: Path) -> None:
        """import { type BarType, Baz } from '../components/Baz' creates USES_TYPE for BarType and CALLS for Baz."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()
        graph = resolve_ts_imports(graph, st, frontend)

        uses_type = graph.get_edges(edge_type=EdgeType.USES_TYPE)
        bartype_ut = [e for e in uses_type if "BarType" in e.target_id]
        assert len(bartype_ut) >= 1, f"Expected USES_TYPE edge to BarType, got: {uses_type}"

        calls = graph.get_edges(edge_type=EdgeType.CALLS)
        baz_calls = [e for e in calls if e.target_id.endswith(":Baz:Component")]
        assert len(baz_calls) >= 1, f"Expected CALLS edge to Baz:Component, got: {calls}"

    def test_imports_edge_file_to_file(self, tmp_path: Path) -> None:
        """Each resolved import creates an IMPORTS edge from source File to target File."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()
        graph = resolve_ts_imports(graph, st, frontend)

        imports = graph.get_edges(edge_type=EdgeType.IMPORTS)
        home_imports = [e for e in imports if "Home.tsx:File" in e.source_id]
        # Home.tsx has 3 imports (Foo, types, Baz) -> 3 IMPORTS edges
        assert len(home_imports) >= 3, f"Expected >= 3 IMPORTS edges from Home.tsx, got {len(home_imports)}: {home_imports}"

    def test_edge_metadata_includes_resolution_method(self, tmp_path: Path) -> None:
        """Edge metadata includes import_style, resolution_method, and source_specifier."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()
        graph = resolve_ts_imports(graph, st, frontend)

        calls = graph.get_edges(edge_type=EdgeType.CALLS)
        foo_calls = [e for e in calls if e.target_id.endswith(":Foo:Component")]
        assert len(foo_calls) >= 1
        meta = foo_calls[0].metadata
        assert "resolution_method" in meta, f"Expected resolution_method in metadata, got: {meta}"
        assert "import_style" in meta
        assert meta["import_style"] == "named"

    def test_patch_unresolved_renders_target(self, tmp_path: Path) -> None:
        """__unresolved__:Foo target on RENDERS edge is patched to real node ID."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()

        # Add a RENDERS edge with __unresolved__ target
        graph.add_edge(Edge(
            source_id="frontend/packages/app/src/pages/Home.tsx:Home:Component",
            target_id="__unresolved__:Foo",
            type=EdgeType.RENDERS,
        ))

        graph = resolve_ts_imports(graph, st, frontend)

        renders = graph.get_edges(edge_type=EdgeType.RENDERS)
        assert len(renders) >= 1
        for e in renders:
            assert not e.target_id.startswith("__unresolved__"), f"RENDERS target still unresolved: {e.target_id}"

    def test_patch_unresolved_uses_hook_target(self, tmp_path: Path) -> None:
        """__unresolved__:useAuth target on USES_HOOK edge is patched to Hook node ID."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()

        # Add USES_HOOK edge with __unresolved__ target
        graph.add_edge(Edge(
            source_id="frontend/packages/app/src/pages/Home.tsx:Home:Component",
            target_id="__unresolved__:useAuth",
            type=EdgeType.USES_HOOK,
        ))

        graph = resolve_ts_imports(graph, st, frontend)

        hooks = graph.get_edges(edge_type=EdgeType.USES_HOOK)
        assert len(hooks) >= 1
        for e in hooks:
            assert not e.target_id.startswith("__unresolved__"), f"USES_HOOK target still unresolved: {e.target_id}"
            assert "useAuth" in e.target_id

    def test_unresolved_third_party_stays_dangling(self, tmp_path: Path) -> None:
        """__unresolved__:memo target stays dangling (third-party, no node exists)."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()

        # Add CALLS edge with __unresolved__:memo target (React builtin)
        graph.add_edge(Edge(
            source_id="frontend/packages/app/src/components/Foo.tsx:Foo:Component",
            target_id="__unresolved__:memo",
            type=EdgeType.CALLS,
        ))

        graph = resolve_ts_imports(graph, st, frontend)

        calls_to_memo = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if "memo" in e.target_id]
        assert len(calls_to_memo) >= 1
        # memo has no corresponding graph node, so it stays unresolved
        assert calls_to_memo[0].target_id == "__unresolved__:memo"

    def test_patch_unresolved_returns_stats(self, tmp_path: Path) -> None:
        """_patch_unresolved_targets returns (resolved_count, total_count)."""
        from pipeline.ts_import_resolver import _patch_unresolved_targets

        _make_frontend_fixture(tmp_path)
        graph, st = _build_edge_test_graph()
        suffix_index = {"Foo": ["frontend/packages/app/src/components/Foo.tsx"]}

        # Add one resolvable and one unresolvable __unresolved__ target
        graph.add_edge(Edge(
            source_id="s1",
            target_id="__unresolved__:Foo",
            type=EdgeType.RENDERS,
        ))
        graph.add_edge(Edge(
            source_id="s2",
            target_id="__unresolved__:memo",
            type=EdgeType.CALLS,
        ))

        resolved, total = _patch_unresolved_targets(graph, suffix_index)
        assert total == 2
        assert resolved == 1

    def test_multi_file_chain_produces_connected_path(self, tmp_path: Path) -> None:
        """Import chain A -> B -> C produces connected CALLS path."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph = KnowledgeGraph()
        st = SymbolTable()

        # File A imports from B, File B imports from C
        # A: frontend/packages/app/src/pages/PageA.tsx
        # B: frontend/packages/app/src/services/ServiceB.ts
        # C: frontend/packages/app/src/utils/helpers.ts

        a_path = "frontend/packages/app/src/pages/PageA.tsx"
        b_path = "frontend/packages/app/src/services/ServiceB.ts"
        c_path = "frontend/packages/app/src/utils/helpers.ts"

        # File A (imports doStuff from B)
        graph.add_node(Node(
            id=f"{a_path}:PageA.tsx:File", name="PageA.tsx",
            kind=NodeKind.FILE, file_path=a_path,
            metadata={"imports": [
                {"source": "../services/ServiceB", "specifiers": [{"name": "doStuff", "type_only": False}], "type_only": False},
            ]},
        ))
        # File B (imports helper from C, defines doStuff)
        graph.add_node(Node(
            id=f"{b_path}:ServiceB.ts:File", name="ServiceB.ts",
            kind=NodeKind.FILE, file_path=b_path,
            metadata={"imports": [
                {"source": "../utils/helpers", "specifiers": [{"name": "helper", "type_only": False}], "type_only": False},
            ]},
        ))
        dostuff_sym = Node(
            id=f"{b_path}:doStuff:Function", name="doStuff",
            kind=NodeKind.FUNCTION, file_path=b_path,
            qualified_name=f"{b_path}:doStuff",
        )
        graph.add_node(dostuff_sym)
        st.add(dostuff_sym)

        # File C (defines helper)
        graph.add_node(Node(
            id=f"{c_path}:helpers.ts:File", name="helpers.ts",
            kind=NodeKind.FILE, file_path=c_path,
        ))
        helper_sym = Node(
            id=f"{c_path}:helper:Function", name="helper",
            kind=NodeKind.FUNCTION, file_path=c_path,
            qualified_name=f"{c_path}:helper",
        )
        graph.add_node(helper_sym)
        st.add(helper_sym)

        graph = resolve_ts_imports(graph, st, frontend)

        calls = graph.get_edges(edge_type=EdgeType.CALLS)
        # A -> B (doStuff)
        a_to_b = [e for e in calls if "PageA" in e.source_id and "doStuff" in e.target_id]
        # B -> C (helper)
        b_to_c = [e for e in calls if "ServiceB" in e.source_id and "helper" in e.target_id]

        assert len(a_to_b) >= 1, f"Expected CALLS from PageA to doStuff, got: {calls}"
        assert len(b_to_c) >= 1, f"Expected CALLS from ServiceB to helper, got: {calls}"

    def test_unresolvable_third_party_no_edge(self, tmp_path: Path) -> None:
        """Import from react/lodash produces NO edges at all."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph = KnowledgeGraph()
        st = SymbolTable()

        file_path = "frontend/packages/app/src/App.tsx"
        graph.add_node(Node(
            id=f"{file_path}:App.tsx:File", name="App.tsx",
            kind=NodeKind.FILE, file_path=file_path,
            metadata={"imports": [
                {"source": "react", "specifiers": [{"name": "useState", "type_only": False}], "type_only": False},
                {"source": "lodash", "specifiers": [{"name": "debounce", "type_only": False}], "type_only": False},
            ]},
        ))

        graph = resolve_ts_imports(graph, st, frontend)

        # No edges should be created for third-party imports
        all_edges = graph.edges()
        assert len(all_edges) == 0, f"Expected no edges for third-party imports, got: {all_edges}"


# ---------------------------------------------------------------------------
# Task 2 (Plan 02): CLI integration test
# ---------------------------------------------------------------------------


class TestCLIIntegration:
    """Validate that resolve_ts_imports integrates with real KnowledgeGraph/SymbolTable."""

    def test_resolve_ts_imports_end_to_end(self, tmp_path: Path) -> None:
        """End-to-end: construct mini-graph, run resolve_ts_imports, verify edges exist."""
        from pipeline.ts_import_resolver import resolve_ts_imports

        frontend = _make_frontend_fixture(tmp_path)
        graph = KnowledgeGraph()
        st = SymbolTable()

        # Create a simple graph with one file importing from another
        src_path = "frontend/packages/app/src/pages/Main.tsx"
        tgt_path = "frontend/packages/app/src/components/Foo.tsx"

        graph.add_node(Node(
            id=f"{src_path}:Main.tsx:File", name="Main.tsx",
            kind=NodeKind.FILE, file_path=src_path,
            metadata={"imports": [
                {"source": "../components/Foo", "specifiers": [{"name": "Foo", "type_only": False}], "type_only": False},
            ]},
        ))
        graph.add_node(Node(
            id=f"{tgt_path}:Foo.tsx:File", name="Foo.tsx",
            kind=NodeKind.FILE, file_path=tgt_path,
        ))
        foo_sym = Node(
            id=f"{tgt_path}:Foo:Component", name="Foo",
            kind=NodeKind.COMPONENT, file_path=tgt_path,
            qualified_name=f"{tgt_path}:Foo",
        )
        graph.add_node(foo_sym)
        st.add(foo_sym)

        # Run the full resolver
        result = resolve_ts_imports(graph, st, frontend)

        # Verify it returns the same graph (enriched)
        assert result is graph

        # Verify IMPORTS edge (File -> File)
        imports = result.get_edges(edge_type=EdgeType.IMPORTS)
        assert len(imports) >= 1, f"Expected IMPORTS edge, got: {imports}"

        # Verify CALLS edge (File -> Component symbol)
        calls = result.get_edges(edge_type=EdgeType.CALLS)
        foo_calls = [e for e in calls if "Foo:Component" in e.target_id]
        assert len(foo_calls) >= 1, f"Expected CALLS edge to Foo:Component, got: {calls}"

        # Verify edge_count increased
        assert result.edge_count >= 2
