"""``$lib/shop`` of SvelteKit and ``~/shop`` of Nuxt lead to the file also in a clone in which the framework has not run yet."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.graph_fixture import build_graph
from pipeline.ts_modules import ModuleResolver

KIT = {"devDependencies": {"@sveltejs/kit": "^2.5.0"}}
KIT_3 = {"devDependencies": {"@sveltejs/kit": "^3.4.0"}}
NUXT_3 = {"dependencies": {"nuxt": "^3.13.0"}}
NUXT_4 = {"dependencies": {"nuxt": "4.0.1"}}


def _leads_to(root: Path, files: Mapping[str, object], importing: str, *specifiers: str) -> list[str | None]:
    """The files that the imports mean. A name with None is an empty source file."""
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content if isinstance(content, str) else json.dumps(content) if content is not None else "")
    modules = ModuleResolver(root, [f for f in files if f.endswith((".ts", ".js", ".vue", ".svelte"))])
    return [found.path if (found := modules.resolve(s, importing)) is not None else None for s in specifiers]


@pytest.mark.parametrize(
    ("config", "lib"),
    [
        ({}, "src/lib"),
        ({"svelte.config.js": "export default { kit: { files: { lib: 'code/shared' } } }\n"}, "code/shared"),
        ({"svelte.config.js": "const config = { kit: { files: { src: 'app' } } }\nexport default config\n"}, "app/lib"),
        (
            {
                "svelte.config.ts": "export default { kit: {} } satisfies Config\n",
                "tsconfig.json": {"extends": "./.svelte-kit/tsconfig.json"},
            },
            "src/lib",
        ),
        ({"jsconfig.json": {"extends": "./.svelte-kit/tsconfig.json"}}, "src/lib"),
    ],
)
@pytest.mark.parametrize("home", ["", "apps/web/"])
def test_the_lib_of_sveltekit(tmp_path: Path, config: dict[str, object], lib: str, home: str) -> None:
    files = {"package.json": KIT, "src/routes/+page.svelte": None, f"{lib}/shop.ts": None, f"{lib}/index.ts": None, **config}
    files = {home + name: content for name, content in files.items()}
    page = f"{home}src/routes/+page.svelte"
    assert _leads_to(tmp_path, files, page, "$lib/shop", "$lib") == [f"{home}{lib}/shop.ts", f"{home}{lib}/index.ts"]
    generated = {f"{home}.svelte-kit/tsconfig.json": {"compilerOptions": {"paths": {"$lib": [f"../{lib}"], "$lib/*": [f"../{lib}/*"]}}}}
    if any(name.endswith("sconfig.json") for name in config):  # the same answers once it is there
        assert _leads_to(tmp_path, files | generated, page, "$lib/shop", "$lib") == [f"{home}{lib}/shop.ts", f"{home}{lib}/index.ts"]


ALIAS = """{ $parts: 'src/parts', '$one/*': './src/one/*', one: 'src/one/a.ts', $made: make(), $url: fileURLToPath(new URL('./src/url', import.meta.url)) }"""


@pytest.mark.parametrize(
    ("package", "config"),
    [
        (KIT, {"svelte.config.js": f"export default {{ kit: {{ alias: {ALIAS} }} }}\n"}),
        (KIT_3, {"svelte.config.js": f"export default {{ kit: {{ alias: {ALIAS} }} }}\n"}),
        (KIT_3, {"vite.config.ts": f"export default defineConfig({{ plugins: [sveltekit({{ alias: {ALIAS} }})] }})\n"}),
    ],
)
def test_the_alias_of_sveltekit(tmp_path: Path, package: object, config: dict[str, object]) -> None:
    sources = dict.fromkeys(["src/app.ts", "src/parts/a.ts", "src/one/a.ts", "src/url/a.ts", "src/made/a.ts", "src/lib/a.ts"])
    found = _leads_to(
        tmp_path, {"package.json": package, **sources, **config}, "src/app.ts", "$parts/a", "$one/a", "one", "$url/a", "$made/a", "$lib/a"
    )
    assert found == ["src/parts/a.ts", "src/one/a.ts", "src/one/a.ts", "src/url/a.ts", None, "src/lib/a.ts" if package is KIT else None]


@pytest.mark.parametrize(
    ("package", "more", "src"),
    [
        (NUXT_3, {}, ""),
        (NUXT_3, {"app/x.ts": None}, ""),
        (
            NUXT_3,
            {"nuxt.config.ts": "export default defineNuxtConfig({ future: { compatibilityVersion: 4 } })\n", "app/x.ts": None},
            "app/",
        ),
        (NUXT_3, {"nuxt.config.ts": "export default defineNuxtConfig({ srcDir: 'client/' })\n"}, "client/"),
        (NUXT_3, {"nuxt.config.js": "module.exports = { srcDir: fileURLToPath(new URL('./client', import.meta.url)) }\n"}, "client/"),
        (NUXT_4, {"app/x.ts": None}, "app/"),
        (NUXT_4, {"app/x.ts": None, "tsconfig.json": {"files": [], "references": [{"path": "./.nuxt/tsconfig.app.json"}]}}, "app/"),
        (NUXT_4, {"pages/index.vue": None}, ""),
        (NUXT_4, {"pages/index.vue": None, "app/router.options.ts": None}, ""),
        (NUXT_4, {"app/router.options.ts": None}, "app/"),
    ],
)
def test_the_names_of_nuxt(tmp_path: Path, package: object, more: dict[str, object], src: str) -> None:
    files = {"package.json": package, **dict.fromkeys(["shop.ts", "app/shop.ts", "client/shop.ts", "shared/x.ts", "server/x.ts"]), **more}
    if src != "app/" or "app/router.options.ts" in more:  # another file in ``app/`` would say that the sources stand there
        del files["app/shop.ts"]
    wanted = [f"{src}shop.ts" if f"{src}shop.ts" in files else None] * 2 + [
        "shop.ts",
        "shop.ts",
        "shared/x.ts",
        None if src == "client/" else "server/x.ts",
    ]
    assert _leads_to(tmp_path, files, "server/api/a.ts", "~/shop", "@/shop", "~~/shop", "@@/shop", "#shared/x", "#server/x") == wanted


def test_the_server_of_nuxt_can_stand_elsewhere(tmp_path: Path) -> None:
    config = "export default defineNuxtConfig({ serverDir: './backend' })\n"
    files = {"package.json": NUXT_4, "nuxt.config.ts": config, "backend/x.ts": None, "server/x.ts": None}
    assert _leads_to(tmp_path, files, "backend/a.ts", "#server/x") == ["backend/x.ts"]
    moved = {"nuxt.config.ts": "export default defineNuxtConfig({ srcDir: 'src/' })\n", "src/server/x.ts": None, "server/x.ts": None}
    for number, (package, server) in enumerate([(NUXT_3, "src/server"), (NUXT_4, "server")]):  # version 3 has it below ``srcDir``
        assert _leads_to(tmp_path / str(number), {"package.json": package, **moved}, "src/a.ts", "#server/x") == [f"{server}/x.ts"]


def test_the_alias_of_nuxt(tmp_path: Path) -> None:
    config = "export default defineNuxtConfig({ alias: { parts: './parts', ui: '~/ui', url: fileURLToPath(new URL('./url', import.meta.url)) } })\n"
    files = {"package.json": NUXT_4, "nuxt.config.ts": config, **dict.fromkeys(["app/a.ts", "parts/a.ts", "app/ui/a.ts", "url/a.ts"])}
    assert _leads_to(tmp_path, files, "app/a.ts", "parts/a", "ui/a", "url/a") == ["parts/a.ts", "app/ui/a.ts", "url/a.ts"]


@pytest.mark.parametrize(
    ("wanted", "more", "is_four"),
    [
        ("3.x", {}, False),
        ("^4.0.0-rc.1", {}, True),
        (">=3.0.0", {}, False),
        ("latest", {}, True),
        (
            "latest",
            {
                "pnpm-lock.yaml": "importers:\n\n  .:\n    dependencies:\n      nuxt:\n        specifier: latest\n        version: 3.13.2(vite@5.0.0)\n"
            },
            False,
        ),
        ("latest", {"package-lock.json": {"packages": {"node_modules/nuxt": {"version": "3.1.0"}}}}, False),
        ("latest", {"yarn.lock": '"nuxt@npm:latest":\n  version: 3.2.0\n'}, False),
        ("latest", {"yarn.lock": 'nuxt@latest:\n  version "3.2.0"\n'}, False),
        ("latest", {"bun.lock": '{ "packages": { "nuxt": ["nuxt@3.2.0", "", {}] } }'}, False),
        ("catalog:", {"pnpm-workspace.yaml": "packages: []\ncatalog:\n  nuxt: ^3.1.0\n"}, False),
        ("catalog:old", {"pnpm-workspace.yaml": "catalogs:\n  old:\n    nuxt: ^3.1.0\n"}, False),
        ("catalog:old", {"pnpm-workspace.yaml": "catalogs: [old]\n"}, True),
    ],
)
def test_which_nuxt_it_is(tmp_path: Path, wanted: str, more: dict[str, object], is_four: bool) -> None:
    files = {"package.json": {"dependencies": {"nuxt": wanted}}, "app/shop.ts": None, "shop.ts": None, **more}
    assert _leads_to(tmp_path, files, "server/a.ts", "~/shop") == ["app/shop.ts" if is_four else "shop.ts"]


def test_other_projects_and_written_paths_are_as_before(tmp_path: Path) -> None:
    sources = dict.fromkeys(["src/lib/shop.ts", "shop.ts", "app/shop.ts", "own/shop.ts", "a.ts"])
    neither = {"package.json": {"dependencies": {"vue": "3"}}, **sources}
    assert _leads_to(tmp_path / "neither", neither, "a.ts", "$lib/shop", "~/shop", "@/shop") == [None, None, None]
    own = {"package.json": NUXT_4, "tsconfig.json": {"compilerOptions": {"paths": {"~/*": ["./own/*"]}}}, **sources}
    assert _leads_to(tmp_path / "own", own, "a.ts", "~/shop", "@/shop") == ["own/shop.ts", "app/shop.ts"]
    behind = {"compilerOptions": {"paths": {"$lib/*": ["./own/*"]}}}
    referred = {
        "package.json": KIT,
        "tsconfig.json": {"files": [], "references": [{"path": "./tsconfig.app.json"}]},
        "tsconfig.app.json": behind,
    }
    assert _leads_to(tmp_path / "referred", {**referred, **sources}, "a.ts", "$lib/shop") == ["own/shop.ts"]


PATH = 'import { resolve } from "node:path"\nimport path from "path"\nimport { createResolver } from "@nuxt/kit"\nimport { LIB, base } from "./settings"\n'
SOURCES = dict.fromkeys(["shop.ts", "app/shop.ts", "client/shop.ts", "src/shop.ts", "src/lib/shop.ts", "code/shop.ts", "code/lib/shop.ts"])


@pytest.mark.parametrize(
    ("config", "leads"),
    [
        ("{ srcDir: resolve(__dirname, 'client') }", "client/shop.ts"),
        ("{ srcDir: path.join(__dirname, 'client') }", "client/shop.ts"),
        ("{ srcDir: resolve(import.meta.dirname, './client') }", "client/shop.ts"),
        ("{ srcDir: createResolver(import.meta.url).resolve('./client') }", "client/shop.ts"),
        ("{ srcDir: CLIENT }", "client/shop.ts"),
        ("{ srcDir }", "client/shop.ts"),
        ("{ ...own, ssr: false }", "client/shop.ts"),
        ("{ ...base, srcDir: 'client', alias: {} }", "client/shop.ts"),
        ("{ alias: { '~': resolve(__dirname, 'client') } }", "client/shop.ts"),
        ("{ alias: { '~': './code', '~': './client' } }", "client/shop.ts"),
        # what is set and cannot be read is not the default
        ("{ srcDir: LIB }", None),
        ("{ srcDir: process.env.SRC }", None),
        ("{ srcDir: 'client', ...base }", None),
        ("{ ...base }", None),
        ("{ ...base, srcDir: 'client' }", None),  # an ``alias`` of the base may move it
        ("{ alias: { '~': LIB } }", None),
        ("{ alias: { ...base } }", None),
        ("{ alias: base }", None),
        ("base", None),
    ],
)
def test_a_setting_that_cannot_be_read_is_not_the_default(tmp_path: Path, config: str, leads: str | None) -> None:
    own = "const CLIENT = './client'\nconst srcDir = CLIENT\nconst own = { srcDir }\n"
    nuxt = {"package.json": NUXT_4, "nuxt.config.ts": f"{PATH}{own}export default defineNuxtConfig({config})\n", **SOURCES}
    assert _leads_to(tmp_path, nuxt, "server/a.ts", "~/shop") == [leads]


@pytest.mark.parametrize(
    ("kit", "leads"),
    [
        ("{ files: { lib: resolve('code') } }", "code/shop.ts"),
        ("{ files: { src: path.resolve(__dirname, 'code') } }", "code/lib/shop.ts"),
        ("{ alias: { $lib: './code' } }", "code/shop.ts"),
        ("{ files: { lib: LIB } }", None),
        ("{ files: { src: LIB } }", None),
        ("{ files: { ...base } }", None),
        ("{ files: { src: LIB, lib: 'code' } }", "code/shop.ts"),
        ("{ alias: { $lib: LIB } }", None),
        ("{ ...base }", None),
        ("base", None),
    ],
)
def test_nor_in_sveltekit(tmp_path: Path, kit: str, leads: str | None) -> None:
    files = {"package.json": KIT, "svelte.config.js": f"{PATH}export default {{ kit: {kit} }}\n", **SOURCES}
    assert _leads_to(tmp_path, files, "src/routes/a.ts", "$lib/shop") == [leads]


def test_a_function_of_the_file_that_is_called_resolve_is_another_one(tmp_path: Path) -> None:
    config = "function resolve(name) { return 'client' }\nexport default defineNuxtConfig({ srcDir: resolve('code') })\n"
    assert _leads_to(tmp_path, {"package.json": NUXT_4, "nuxt.config.ts": config, **SOURCES}, "server/a.ts", "~/shop") == [None]


@pytest.mark.parametrize("main", ["{}", "{ experimental: { localLayerAliases: false } }"])
def test_a_layer_of_nuxt_has_its_own_sources(tmp_path: Path, main: str) -> None:
    """https://nuxt.com/docs/4.x/guide/going-further/experimental-features#locallayeraliases"""
    files = {
        "package.json": NUXT_4,
        "nuxt.config.ts": f"export default defineNuxtConfig({main})\n",
        "layers/base/nuxt.config.ts": "export default defineNuxtConfig({})\n",
        "playground/nuxt.config.ts": "export default defineNuxtConfig({ extends: ['..'] })\n",
        **dict.fromkeys(["app/fmt.ts", "fmt.ts", "shared/x.ts", "layers/base/app/fmt.ts", "layers/base/fmt.ts", "layers/base/shared/x.ts"]),
        **dict.fromkeys(["playground/app/fmt.ts", "playground/shared/x.ts"]),
    }
    names = ("~/fmt", "@/fmt", "~~/fmt", "#shared/x")
    layer = "layers/base/" if main == "{}" else ""
    assert _leads_to(tmp_path, files, "layers/base/app/a.ts", *names) == [
        f"{layer}app/fmt.ts", f"{layer}app/fmt.ts", f"{layer}fmt.ts", "shared/x.ts",
    ]  # fmt: skip
    assert _leads_to(tmp_path, files, "app/a.ts", *names) == ["app/fmt.ts", "app/fmt.ts", "fmt.ts", "shared/x.ts"]
    assert _leads_to(tmp_path, files, "playground/app/a.ts", "~/fmt", "#shared/x") == ["playground/app/fmt.ts", "playground/shared/x.ts"]


def test_a_version_or_a_lock_file_that_nobody_would_write_ends_no_build(tmp_path: Path) -> None:
    deep = '{"packages":' * 100_000 + "{}" + "}" * 100_000
    for number, wanted in enumerate(["9" * 5000, "latest"]):
        files = {"package.json": {"dependencies": {"nuxt": wanted}}, "package-lock.json": deep, "app/shop.ts": None}
        assert _leads_to(tmp_path / str(number), files, "server/a.ts", "~/shop") == ["app/shop.ts"]


@pytest.mark.parametrize("framework", ["SvelteKit", "Nuxt"])
def test_what_a_page_of_a_fresh_clone_calls_has_a_caller(tmp_path: Path, framework: str) -> None:
    shop = "export function money() {}\nexport function loaded() {}\nexport function unused() {}\n"
    if framework == "SvelteKit":
        files = {
            "package.json": json.dumps(KIT), "src/lib/shop.ts": shop,
            "src/routes/+page.svelte": "<script>\nimport { money } from '$lib/shop'\n</script>\n<b>{money()}</b>\n",
            "src/routes/+page.ts": "import { loaded } from '$lib/shop'\nexport function load() { return loaded() }\nload()\n",
        }  # fmt: skip
    else:
        files = {
            "package.json": json.dumps(NUXT_4), "app/shop.ts": shop,
            "app/pages/index.vue": "<script setup>\nimport { money } from '~/shop'\n</script>\n<template><b>{{ money() }}</b></template>\n",
            "server/api/a.ts": "import { loaded } from '~~/app/shop'\nexport function read() { return loaded() }\nread()\n",
        }  # fmt: skip
    graph = build_graph(tmp_path, files)
    called = {
        e.target_id.split(":")[1] for e in graph.iter_edges() if e.type == EdgeType.CALLS and e.target_id.split(":")[0].endswith("shop.ts")
    }
    dead = {n.name for n in graph.iter_nodes() if n.kind == NodeKind.FUNCTION and (n.metadata or {}).get("dead_status") == "dead"}
    assert called == {"money", "loaded"} and dead == {"unused"}
