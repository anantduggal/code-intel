"""A component that is loaded when it is shown is linked to what shows it (pipeline/languages/ts_loaded.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

EDITOR = (
    "export default function Editor(p) { return <b /> }\nexport function Other() { return <i /> }\nexport function plain() { return 1 }\n"
)
PACKAGES = '{"name": "a", "dependencies": {"react": "18", "next": "14", "vue": "3", "@loadable/component": "5"}}'
LAZY, DYNAMIC = "import React, { lazy, createElement } from 'react'\n", "import dynamic from 'next/dynamic'\n"
LOADABLE = "import loadable, { lazy } from '@loadable/component'\n"
SHOWN = "export function Form() { return <div><Shown a={1} /></div> }\n"
SURE, MAY = 1.0, 0.6


def _shown(tmp_path: Path, files: dict[str, str]) -> dict[str, float]:
    """What is shown by ``Form``, or by a component file of that name, and how sure that is."""
    links = build_graph(tmp_path, {"package.json": PACKAGES, "src/editor.tsx": EDITOR, **files}).iter_edges()
    return {e.target_id.split(":")[1]: e.confidence for e in links if e.type == EdgeType.RENDERS and e.source_id.split(":")[1] == "Form"}


@pytest.mark.parametrize("ending", ["tsx", "js"])
@pytest.mark.parametrize(
    ("code", "shown"),
    [
        (LAZY + "const Shown = lazy(() => import('./editor'))", {"Editor": SURE}),
        (LAZY + "const Shown = React.lazy(() => import('./editor'))", {"Editor": SURE}),
        (LAZY + "const Shown = lazy(() => import('./editor').then((all) => ({ default: all.Other })))", {"Other": SURE}),
        (LAZY + "const Shown = lazy(() => import('./editor').then(({ Other }) => ({ default: Other })))", {"Other": SURE}),
        (
            LAZY + "const Shown = lazy(async () => { const { Other } = await import('./editor'); return { default: Other } })",
            {"Other": SURE},
        ),
        (LAZY + "const load = () => import('./editor')\nconst Shown = lazy(load)", {"Editor": SURE}),
        (LAZY + "const Shown = lazy(() => retry(() => import('./editor')))\nfunction retry(f) { return f() }", {"Editor": MAY}),
        (DYNAMIC + "const Shown = dynamic(() => import('./editor'))", {"Editor": SURE}),
        (DYNAMIC + "const Shown = dynamic(() => import('./editor').then((all) => all.Other), { ssr: false })", {"Other": SURE}),
        (DYNAMIC + "const Shown = dynamic(async () => { const all = await import('./editor'); return all.Other })", {"Other": SURE}),
        (DYNAMIC + "const Shown = dynamic({ loader: () => import('./editor') })", {"Editor": SURE}),
        (DYNAMIC + "const Shown = dynamic(() => import('./gone'), { loading: () => <Other /> })\nfunction Other() { return <i /> }", {}),
        (DYNAMIC + "const Shown = dynamic(() => (big ? import('./editor') : import('./small')))", {"Editor": MAY, "Small": MAY}),
        ("import { late } from './late'\nconst Shown = late(() => import('./editor'))", {"Editor": MAY}),  # nobody has said what it does
        (
            LAZY + "const Shown = lazy(async () => { let m = await import('./editor'); m = await import('./small'); return m })",
            {"Small": SURE},
        ),
        (
            LAZY + "const Shown = lazy(async () => { let m = await import('./editor'); if (big) m = await import('./small'); return m })",
            {"Editor": MAY, "Small": MAY},
        ),
        (
            LAZY + "const Shown = lazy(() => Promise.all([import('./editor'), wait(300)]).then(([all]) => all))",
            {"Editor": SURE},
        ),  # not before 300 ms
        (
            LAZY + "const Shown = lazy(async () => { const [, all] = await Promise.all([wait(300), import('./editor')]); return all })",
            {"Editor": SURE},
        ),
        (LAZY + "const Shown = React.memo(lazy(() => import('./editor')))", {"Shown": SURE, "Editor": SURE}),
        (LAZY + "const Shown = big ? lazy(() => import('./editor')) : lazy(() => import('./small'))", {"Editor": MAY, "Small": MAY}),
        (LOADABLE + "const Shown = loadable(() => import('./editor'))", {"Editor": SURE}),
        (LOADABLE + "const Shown = lazy(() => import('./editor'))", {"Editor": SURE}),
        (LOADABLE + "const Shown = loadable(() => import('./editor'), { fallback: <i /> })", {"Editor": SURE}),
        (LOADABLE + "const Shown = loadable(() => import('./editor'), { resolveComponent: (all) => all.Other })", {"Other": SURE}),
        (LOADABLE + "const Shown = loadable(() => import('./editor'), { resolveComponent({ Other }) { return Other } })", {"Other": SURE}),
        (LOADABLE + "const Shown = loadable(() => import('./editor'), { resolveComponent: (all, p) => all[p.name] })", {}),
        (LOADABLE + "const Shown = loadable(() => import('./editor'), options)", {"Editor": MAY}),
        (LAZY + "const Shown = lazy(() => import('./editor').catch(() => import('./small')))", {"Editor": MAY, "Small": MAY}),
        (LAZY + "const Shown = lazy(() => import('./editor').catch((e) => { throw new Error('late', e) }))", {"Editor": SURE}),
        (LAZY + "const Shown = lazy(() => import('./editor').catch(report))", {"Editor": MAY}),  # nobody has said what it gives
        (LAZY + "const Shown = lazy(() => import('./editor').catch(() => null))", {"Editor": SURE}),
        (LAZY + "const Shown = lazy(() => import('./editor').then((all) => all, () => import('./small')))", {"Editor": MAY, "Small": MAY}),
        (
            LAZY + "let load = () => import('./editor')\nif (big) load = () => import('./small')\nconst Shown = lazy(load)",
            {"Editor": MAY, "Small": MAY},
        ),
        (
            LAZY + "let pick = (all) => ({ default: all.Other })\nif (big) pick = (all) => all\n"
            "const Shown = lazy(() => import('./editor').then(pick))",
            {"Editor": MAY, "Other": MAY},
        ),
        (LAZY + "let load = () => import('./editor')\nif (big) load = other\nconst Shown = lazy(load)", {"Editor": MAY}),
        (
            LAZY
            + "let load = () => import('./editor')\nexport function set() { load = () => import('./small') }\nconst Shown = lazy(load)",
            {"Editor": SURE},
        ),  # it is handed over before anybody can call ``set``
        (
            LAZY
            + "let load = () => import('./editor')\nfunction set() { load = () => import('./small') }\nset()\nconst Shown = lazy(load)",
            {"Editor": MAY, "Small": MAY},
        ),
        (LAZY + "const Shown = lazy(() => import('./gone'))", {}),
        (LAZY + "const Shown = lazy(() => import(path))", {}),
    ],
)
def test_who_shows_a_component_that_is_loaded_then(tmp_path: Path, code: str, shown: dict[str, float], ending: str) -> None:
    small = "export default function Small() { return <i /> }\n"
    own = {} if "Shown = big ?" in code else {"Shown": SURE}  # what a call made is a symbol of its own, a choice between two is none
    assert _shown(tmp_path, {f"src/form.{ending}": f"{code}\n{SHOWN}", "src/small.tsx": small}) == own | shown


def test_the_constant_of_another_file_stays_shown_beside_it(tmp_path: Path) -> None:
    late = LAZY + "export const Shown = lazy(() => import('./editor'))\n"
    assert _shown(tmp_path, {"src/late.ts": late, "src/form.tsx": "import { Shown } from './late'\n" + SHOWN}) == {
        "Shown": SURE,
        "Editor": SURE,
    }


@pytest.mark.parametrize(
    "load", ["lazy(() => import('./editor'))", "lazy(() => import('./editor').then((all) => ({ default: all.default })))"]
)
def test_a_default_export_that_loads(tmp_path: Path, load: str) -> None:
    files = {"src/late.ts": f"{LAZY}export default {load}\n", "src/form.tsx": "import Shown from './late'\n" + SHOWN}
    assert _shown(tmp_path, files) == {"Editor": SURE}


@pytest.mark.parametrize(
    ("before", "made", "shown"),
    [
        ("import { createElement } from 'react'", "createElement(Shown, { a: 1 })", {"Editor": SURE}),
        ("import React from 'react'", "React.createElement(Shown)", {"Editor": SURE}),
        ("import * as React from 'react'", "React.createElement(Shown)", {"Editor": SURE}),
        ("import { createElement as make } from 'react'", "make(Shown)", {"Editor": SURE}),
        ("import React from 'react'\nconst make = React.createElement", "make(Shown)", {"Editor": SURE}),
        ("import React from 'react'\nexport const make = React.createElement", "make(Shown)", {"Editor": SURE}),
        ("import React from 'react'\nconst { createElement: make } = React", "make(Shown)", {"Editor": SURE}),
        ("import { make } from './dom'", "make(Shown)", {"Editor": SURE}),
        ("import { own } from './dom'", "own(Shown)", {"Editor": SURE}),
        ("import { createElement } from 'react'\nconst ui = { make: createElement }", "ui.make(Shown)", {"Editor": SURE}),
        ("const { createElement } = require('react')", "createElement(Shown)", {"Editor": SURE}),
        ("import { h } from 'vue'", "h(Shown)", {"Editor": SURE}),
        ("function createElement(x) { return x }", "createElement(Shown)", {}),
        ("import { createElement } from 'elsewhere'", "createElement(Shown)", {}),
    ],
)
def test_an_element_that_is_made_by_a_call(tmp_path: Path, before: str, made: str, shown: dict[str, float]) -> None:
    dom = "import { createElement } from 'react'\nexport { createElement as make } from 'react'\nexport const own = createElement\n"
    code = f"import {{ lazy }} from 'react'\n{before}\nconst Shown = lazy(() => import('./editor'))\nexport function Form() {{ return {made} }}\n"
    assert _shown(tmp_path, {"src/form.tsx": code, "src/dom.ts": dom}) == shown


@pytest.mark.parametrize("load", ["() => import('./Late.vue')", "{ loader: () => import('./Late.vue'), delay: 200 }"])
def test_a_component_of_vue(tmp_path: Path, load: str) -> None:
    form = f"""<script setup lang="ts">
import {{ defineAsyncComponent }} from 'vue'
const Shown = defineAsyncComponent({load})
</script>
<template><Shown /></template>
"""
    late = "<script setup>\nconst a = 1\n</script>\n<template><b>{{ a }}</b></template>\n"
    assert _shown(tmp_path, {"src/Form.vue": form, "src/Late.vue": late}) == {"Late": SURE}


@pytest.mark.parametrize(
    "code",
    [
        "const load = once(() => import('./editor'))\nexport function Form() { load(); return <div /> }",
        LAZY + "export function Form() { const load = React.useCallback(() => import('./editor'), []); return <a onClick={load} /> }",
        LAZY + "const Shown = lazy(() => import('./editor'))\nexport function Form() { return <a b={Shown} /> }",
    ],
)
def test_what_shows_nothing_has_no_such_link(tmp_path: Path, code: str) -> None:
    assert _shown(tmp_path, {"src/form.tsx": f"const once = (f) => f\n{code}\n"}) == {}


def test_one_file_loads_it_and_another_imports_it(tmp_path: Path) -> None:
    files = {
        "src/late.tsx": LOADABLE + "const Shown = loadable(() => import('./editor'))\nexport function Late() { return <Shown /> }\n",
        "src/now.tsx": "import Shown from './editor'\nexport function Now() { return <Shown /> }\n",
    }
    links = build_graph(tmp_path, {"package.json": PACKAGES, "src/editor.tsx": EDITOR, **files}).iter_edges()
    shows = {
        (e.source_id.split(":")[1], e.confidence)
        for e in links
        if e.type == EdgeType.RENDERS and e.target_id.startswith("src/editor.tsx:Editor:")
    }
    assert shows == {("Late", SURE), ("Now", SURE)}


@pytest.mark.parametrize(
    "wrapped", ["connect(state)(translated()(Panel))", "memo(connect(state)(Panel))", "connect(state)(translated()(Panel as any))"]
)
def test_a_component_in_several_wrappers(tmp_path: Path, wrapped: str) -> None:
    """``export default connect(state)(translated()(Panel))``, imported and loaded when it is shown."""
    panel = "import { connect, memo, translated } from 'pkg'\nconst state = {}\nexport function Panel() { return <p /> }\n"
    late = LOADABLE + "const Late = loadable(() => import('./panel'))\nexport function Page() { return <Late /> }\n"
    now = "import Now from './panel'\nexport function Home() { return <Now /> }\n"
    files = {"package.json": PACKAGES, "src/panel.tsx": f"{panel}export default {wrapped}\n", "src/page.tsx": late, "src/home.tsx": now}
    shows = {
        e.source_id.split(":")[1]
        for e in build_graph(tmp_path, files).iter_edges()
        if e.type == EdgeType.RENDERS and ":Panel:" in e.target_id
    }
    assert shows == {"Page", "Home"}


def test_a_loader_that_is_read_when_the_function_runs(tmp_path: Path) -> None:
    """``set`` can have been called by then: either one can be shown."""
    code = LAZY + "let load = () => import('./editor')\nexport function set() { load = () => import('./small') }\n"
    code += "export function Form() { const Shown = lazy(load); return <Shown /> }\n"
    small = "export default function Small() { return <i /> }\n"
    assert _shown(tmp_path, {"src/form.tsx": code, "src/small.tsx": small}) == {"Editor": MAY, "Small": MAY}
