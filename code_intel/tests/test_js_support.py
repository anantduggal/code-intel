"""Plain JavaScript (.js/.jsx/.mjs/.cjs) goes through the TS walker, parser and resolver.

The fixture is a tiny shop site of browser ES modules: no package.json, no pnpm workspace.
"""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner
from tree_sitter import Parser

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.graph_diff import load_graph
from code_intel.tests.graph_fixture import build_graph
from pipeline.fingerprint import _is_ts_source
from pipeline.ts_file_walker import walk_ts_repo
from pipeline.ts_parser import TSX_LANGUAGE, _extract_imports

FILES = {
    "js/cart.js": """
        export function addToCart(cart, product) {
          cart.items.push(product);
          return cart;
        }

        export function cartTotal(cart) {
          return cart.items.reduce((sum, p) => sum + priceOf(p), 0);
        }

        function priceOf(product) {
          return product.price;
        }
    """,
    "js/checkout.js": """
        import { addToCart, cartTotal } from './cart.js';
        import { formatPrice } from './format';

        export function checkout(cart, product) {
          addToCart(cart, product);
          return formatPrice(cartTotal(cart));
        }
    """,
    "js/format.mjs": """
        export function formatPrice(n) {
          return `$${n.toFixed(2)}`;
        }
    """,
    "js/components/Widget.js": """
        import { checkout } from '../checkout.js';

        export function Widget({ cart, product }) {
          return <button onClick={() => checkout(cart, product)}>Buy</button>;
        }
    """,
    "js/components/Shop.jsx": """
        import { Widget } from './Widget.js';

        export function Shop({ cart, products }) {
          return <ul>{products.map((p) => <Widget cart={cart} product={p} />)}</ul>;
        }
    """,
    "js/legacy.cjs": """
        const { cartTotal } = require('./cart.js');
        const format = require('./format.mjs');

        function legacyTotal(cart) {
          return cartTotal(cart);
        }

        module.exports = { legacyTotal };
    """,
    "js/cart.test.js": "import { addToCart } from './cart.js';\n",
    "vendor/lib.min.js": "function a(){return 1}" * 20 + "\n",
    "index.html": '<script type="module" src="js/checkout.js"></script>\n',
}


def _site(root: Path) -> Path:
    site = root / "site"
    for rel, text in FILES.items():
        p = site / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text).lstrip())
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=site, check=True)
    subprocess.run([*g, "add", "-A"], cwd=site, check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], cwd=site, check=True)
    return site


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("js")
    site = _site(root)
    db = root / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(site), "--frontend", str(site), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return site, load_graph(db.parent)


def _dump(graph) -> str:
    lines = [n.id for n in sorted(graph.iter_nodes(), key=lambda n: n.id)]
    lines += [f"{e.type}: {e.source_id} -> {e.target_id}" for e in graph.iter_edges() if str(e.type) in ("CALLS", "IMPORTS", "RENDERS")]
    return "\n".join(lines)


def test_walker_takes_js_without_a_workspace(tmp_path: Path) -> None:
    site = _site(tmp_path)
    files = sorted(n.file_path for n in walk_ts_repo(site).iter_nodes() if str(n.kind) == "File")
    assert files == [
        "frontend/js/cart.js",
        "frontend/js/cart.test.js",
        "frontend/js/checkout.js",
        "frontend/js/components/Shop.jsx",
        "frontend/js/components/Widget.js",
        "frontend/js/format.mjs",
        "frontend/js/legacy.cjs",
    ]  # minified bundles are excluded; test files are walked and marked is_test, like their TS counterparts
    test_file = next(n for n in walk_ts_repo(site).iter_nodes() if n.file_path == "frontend/js/cart.test.js")
    assert test_file.is_test is True


def test_walker_leaves_out_minified_javascript_named_like_source(tmp_path: Path) -> None:
    """A committed bundle (`static/assets/index-<hash>.js`) and a vendored library's minified locale file are left out:
    long lines with the whitespace taken out. A hand-written file of long SVG paths has long lines too, but a fifth of
    it is whitespace, and stays; so does an ordinary file."""
    body = ";".join(f"var a{i}=function(b){{return b.map(function(c){{return c+{i}}})}}" for i in range(60))
    paths = " ".join(f"L {i}.5 {i + 1}.25 C {i} {i} {i + 2} {i + 3}" for i in range(30))
    files = {
        "src/cart.js": "export function addToCart(cart, item) {\n  return [...cart, item];\n}\n",
        "src/icons.js": "".join(f'export const Icon{i} = () => <svg><path d="M 0 0 {paths} Z" /></svg>;\n' for i in range(5)),
        "static/assets/index-Z2AbOzqN.js": f"!function(){{{body}}}();\n" * 3,
        "vendor/select/i18n/fr.js": f"/*! Select 4.0 */\n!function(){{{body}}}();\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    walked = sorted(n.file_path for n in walk_ts_repo(tmp_path).iter_nodes() if str(n.kind) == "File")
    assert walked == ["frontend/src/cart.js", "frontend/src/icons.js"]


def test_walker_takes_a_workspace_whose_root_is_a_package(tmp_path: Path) -> None:
    site = _site(tmp_path)
    (site / "package.json").write_text('{"name": "shop"}\n', encoding="utf-8")
    (site / "pnpm-workspace.yaml").write_text("packages:\n  - .\n", encoding="utf-8")
    files = {n.file_path for n in walk_ts_repo(site).iter_nodes() if str(n.kind) == "File"}
    assert "frontend/js/cart.js" in files  # "." is the repo root, not a directory named "."


def test_change_detection_matches_the_walker() -> None:
    assert _is_ts_source("js/cart.js") and _is_ts_source("a/b.cjs") and _is_ts_source("c.mjs") and _is_ts_source("d.jsx")
    assert _is_ts_source("js/cart.test.js")  # walked (is_test), so a change to it must trigger a rebuild
    assert not _is_ts_source("types/lib.d.ts") and not _is_ts_source("x.json")


def test_symbols_from_js_with_jsx(built) -> None:
    _, graph = built
    names = {(n.file_path.removeprefix("frontend/"), n.name) for n in graph.iter_nodes() if str(n.kind) not in ("File", "Folder")}
    for want in [
        ("js/cart.js", "addToCart"),
        ("js/cart.js", "priceOf"),
        ("js/checkout.js", "checkout"),
        ("js/format.mjs", "formatPrice"),
        ("js/components/Widget.js", "Widget"),  # JSX inside a .js file parses with the TSX grammar
        ("js/components/Shop.jsx", "Shop"),
        ("js/legacy.cjs", "legacyTotal"),
    ]:
        assert want in names, _dump(graph)


def test_imports_resolve_with_and_without_extension(built) -> None:
    _, graph = built
    imports = {(e.source_id.split(":")[0], e.target_id.split(":")[0]) for e in graph.iter_edges() if str(e.type) == "IMPORTS"}
    f = "frontend/js/"
    for want in [
        (f + "checkout.js", f + "cart.js"),  # './cart.js' (ES module specifier with extension)
        (f + "checkout.js", f + "format.mjs"),  # './format' (extension probed)
        (f + "components/Widget.js", f + "checkout.js"),  # '../checkout.js'
        (f + "legacy.cjs", f + "cart.js"),  # CommonJS require
    ]:
        assert want in imports, _dump(graph)


def _calls(graph) -> set[tuple[str, str]]:
    return {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.iter_edges() if str(e.type) == "CALLS"}


def test_imported_symbols_link_files_to_definitions(built) -> None:
    _, graph = built
    imports = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.iter_edges() if str(e.type) == "IMPORTS"}
    for want in [("checkout.js", "addToCart"), ("checkout.js", "formatPrice"), ("Widget.js", "checkout"), ("legacy.cjs", "cartTotal")]:
        assert want in imports, _dump(graph)
    renders = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.iter_edges() if str(e.type) == "RENDERS"}
    assert ("Shop", "Widget") in renders, _dump(graph)


def test_function_level_calls(built) -> None:
    _, graph = built
    calls = _calls(graph)
    assert ("checkout", "addToCart") in calls and ("cartTotal", "priceOf") in calls


def test_commonjs_require_shapes() -> None:
    src = b"const a = require('./a');\nconst { b, c: d } = require(\"./b.js\");\nlet x = foo('./c');\n"
    tree = Parser(TSX_LANGUAGE).parse(src)
    assert _extract_imports(tree, src) == [
        {
            "source": source,
            "specifiers": [{"name": name, "type_only": False, "at": at} for name, at in names.items()],
            "type_only": False,
            "at": source_at,
            "loaded_by": "require",
        }
        for source, source_at, names in (("./a", [1, 18], {"a": [1, 6]}), ("./b.js", [2, 28], {"b": [2, 8], "c": [2, 11]}))
    ]


def test_a_module_named_in_backticks_is_loaded(tmp_path: Path) -> None:
    files = {
        "lib.ts": "export function make() {}\n",
        "use.js": """const { make } = require(`./lib`)
export function use() { make() }
export async function late() { (await import(`./lib`)).make() }
export function any(name) { return require(`./${name}`) }
""",
    }
    edges = list(build_graph(tmp_path, files).iter_edges())
    assert {e.source_id.split(":")[1] for e in edges if e.type == EdgeType.CALLS and "lib.ts:make:" in e.target_id} == {"use", "late"}
    assert ("use.js:use.js:File", "lib.ts:lib.ts:File") in {(e.source_id, e.target_id) for e in edges if e.type == EdgeType.IMPORTS}


def test_a_require_that_only_some_runs_come_to_is_marked(tmp_path: Path) -> None:
    lines = {
        "if (run) require('./NAME')": True,
        "if (run) {} else { require('./NAME') }": True,
        "run && require('./NAME')": True,
        "const a = run ? require('./NAME') : null": True,
        "let b; b ??= require('./NAME')": True,
        "for (const c of [run]) require('./NAME')": True,
        "try { run } catch { require('./NAME') }": True,
        "switch (run) { case 1: require('./NAME') }": True,
        "if (require('./NAME')) run": False,
        "const d = require('./NAME') || run": False,
        "try { require('./NAME') } catch {}": False,
        "{ require('./NAME') }": False,
    }
    files = {f"m{n}.js": "module.exports = 1\n" for n in range(len(lines))}
    files["use.js"] = "const run = process.env.PROD\n" + "".join(line.replace("NAME", f"m{n}") + "\n" for n, line in enumerate(lines))
    edges = [e for e in build_graph(tmp_path, files).iter_edges() if e.type == EdgeType.IMPORTS]
    assert {e.target_id.split(":")[0]: bool(e.metadata.get("deferred")) for e in edges} == {
        f"m{n}.js": later for n, later in enumerate(lines.values())
    }


def test_a_require_is_an_import_wherever_it_stands(tmp_path: Path) -> None:
    files = {
        **{
            f"{name}.ts": "export const x = 1\nexport const y = 2\n"
            for name in ("top", "inside", "picked", "passed", "own", "given", "computed", "noted")
        },
        "use.ts": """const { x } = require("./top")
run(require("./passed"))
export const load = () => (process.env.TEST ? (() => { const { x } = require("./inside"); return x })() : null)
export function pick() { return require("./picked").y }
export function local() { const require = (n: string) => n; return require("./own") }
export const module = (require: any) => require("./given")
export function caught() { try { run() } catch (require) { return require("./own") } }
export function looped() { for (const require of [run]) return require("./own"); for (let require = run; ; ) return require("./own") }
export function hoisted() { if (run) { var require = run } return require("./own") }
export function noted() { return require(/* loader */ "./noted") }
export function any(name: string) { return require(`./${name}`) }
""",
    }
    g = build_graph(tmp_path, files)
    found = {e.target_id.rsplit(":", 1)[0]: bool(e.metadata.get("deferred")) for e in g.iter_edges() if e.type == EdgeType.IMPORTS}
    assert found == {
        "top.ts:top.ts": False,
        "top.ts:x": False,
        "passed.ts:passed.ts": False,
        "inside.ts:inside.ts": True,
        "inside.ts:x": True,
        "noted.ts:noted.ts": True,
        "picked.ts:picked.ts": True,
        "picked.ts:y": True,
    }


# ---------------------------------------------------------------------------
# Invariants: every TS/JS CALLS edge carries a resolution tier (`code-intel check`)
# ---------------------------------------------------------------------------


def test_check_passes_on_a_js_site_full_and_incremental(tmp_path: Path) -> None:
    site = _site(tmp_path)
    db = tmp_path / "out" / "graph.db"
    runner = CliRunner()
    assert runner.invoke(cli, ["build", "--repo", str(site), "--frontend", str(site), "--db", str(db)]).exit_code == 0
    g = load_graph(db.parent)
    calls = [e for e in g.iter_edges() if str(e.type) == "CALLS"]
    assert calls and all(e.metadata.get("resolution_tier") in ("import_resolved", "same_file", "receiver_method") for e in calls), calls
    assert any(e.source_id.endswith(":Function") for e in calls)  # function -> function, not only File -> symbol
    res = runner.invoke(cli, ["check", "--db", str(db)])
    assert res.exit_code == 0, res.output
    assert "0 violations" in res.output
    res = runner.invoke(cli, ["check", "--db", str(db), "--repo", str(site), "--frontend", str(site)])
    assert res.exit_code == 0, res.output
    assert g.get_node("frontend:frontend:Folder") is not None

    noop = runner.invoke(cli, ["build", "--repo", str(site), "--frontend", str(site), "--db", str(db), "--incremental"])
    assert noop.exit_code == 0, noop.output
    res = runner.invoke(cli, ["check", "--db", str(db)])
    assert res.exit_code == 0, res.output


def test_a_wrapper_call_has_a_tier() -> None:
    from pipeline.ts_parser import _extract_ts_symbols

    source = textwrap.dedent(
        """
        const Inner = () => <div />;
        export const Card = memo(Inner);
        """
    ).encode()
    tree = Parser(TSX_LANGUAGE).parse(source)
    _nodes, edges = _extract_ts_symbols(tree, source, "frontend/js/orders.jsx")
    calls = [e for e in edges if e.type == EdgeType.CALLS]
    assert [(e.metadata.get("wrapper"), e.metadata["resolution_tier"], e.confidence) for e in calls] == [("memo", "same_file", 1.0)]
