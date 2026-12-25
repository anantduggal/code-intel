"""Where a function is handed on as a value, whoever gets it can run it and need not name it: `impact` names each such line. Where it is only
compared, tested, or called, nobody can. A line that nothing proves to be harmless stays: without it an answer is told as whole that is not."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from code_intel.cli_graph.queries import impact_data
from code_intel.db import GraphStore
from code_intel.mcp.code import Source
from code_intel.tests.differential import Repo, build
from code_intel.tests.test_every_call_place import _db
from search.text_repr import load_source_roots

TS = "import { F, G, C, wrap, make, shop } from './lib'\n"
PY = "from .lib import F, G, C, wrap, make\n\n\n"
GO = "package shop\n\n"
OUT = "import { go } from 'x'\n"  # of a library: what it does with what it gets nobody here can say
#: By the name of a form: whom it is about, and the file, or several by their names. The lines from which it is handed on end in ``// HANDED``.
#: Each form has functions of its own, so that no line of another one says for it that somebody has the function.
FORMS: dict[str, dict[str, tuple[str, str | dict[str, str]]]] = {
    "ts": {
        "argument": ("F", TS + "export const a = () => wrap(F) // HANDED\n"),
        "of_a_set": ("F", TS + "export const a = (s: Set<unknown>) => s.has(F) // HANDED\n"),
        "in_an_object": ("F", TS + "export const a = { F } // HANDED\n"),
        "given_back": ("F", TS + "export const a = () => F // HANDED\n"),
        "a_default_of_a_pattern": ("F", TS + "export function a({ link = F }) { return link(1) } // HANDED\n"),
        "or_else": ("F", TS + "export const a = (x?: typeof G) => wrap(x ?? F) // HANDED\n"),
        "one_of_two": ("F", TS + "export const a = (x: boolean) => (x ? F : G) // HANDED\n"),
        "bound": ("F", TS + "export const a = () => wrap(F.bind(null, 1)) // HANDED\n"),
        "by_another_name": ("F", "import { F as fee, wrap } from './lib'\nexport const a = () => wrap(fee) // HANDED\n"),
        "by_its_name_beside_a_comparison": (
            "F",
            TS + "export const a = (x: unknown) => x === F || wrap(Reflect.get(shop, 'F')) // HANDED\n",
        ),
        "compared": ("F", TS + "export const a = (x: unknown) => x === F\n"),
        "compared_with_a_comment": ("F", TS + "export const a = (x: unknown) => x === F /* F itself */\n"),
        "asked_for_its_type": ("F", TS + "export const a = () => typeof F === 'function'\n"),
        "a_condition": ("F", TS + "export function a() {\n  if (F) return 1\n}\n"),
        "of_a_choice": ("F", TS + "export const a = () => (F ? 1 : 2)\n"),
        "before_and": ("F", TS + "export const a = () => F && 1\n"),
        "a_case": ("F", TS + "export function a(x: unknown) {\n  switch (x) {\n    case F:\n      return 1\n  }\n}\n"),
        "an_instance": ("C", TS + "export const a = (x: unknown) => x instanceof C\n"),
        "taken_out_and_called": ("H", TS + "export function a() {\n  const { H } = shop\n  return H(1)\n}\n"),
        "taken_out_and_handed_on": ("H", TS + "export function a() {\n  const { H } = shop // HANDED\n  return wrap(H)\n}\n"),
        "taken_out_by_another_name": ("H", TS + "export function a() {\n  const { H: h } = shop // HANDED\n  return wrap(h)\n}\n"),
        "taken_out_into_a_variable": (
            "H",
            TS + "let H: unknown\nexport function a(s: typeof shop) {\n  ;({ H } = s) // HANDED\n}\nexport const b = () => wrap(H)\n",
        ),
        "what_it_gave": ("F", TS + "const one = F(1)\nexport const a = [one] // HANDED\n"),
        "what_a_wrapped_one_is": ("G", TS + "const one = wrap(G) // HANDED\nexport const a = [one] // HANDED\n"),
        "a_part_of_it": ("C", TS + "const one = new C()\nexport const a = [one.total] // HANDED\n"),
        "what_calls_it_goes_to_a_callback": (
            "F",
            TS + "const all = [() => F(1)]\nexport function a(run: any) {\n  all.forEach(run) // HANDED\n}\n",
        ),
        "what_calls_it_gets_a_callback": (
            "F",
            TS + OUT + "const jobs = go(() => F(1))\nexport function a(run: any) {\n  jobs.each = run // HANDED\n}\n",
        ),
        "taken_out_beside_a_constant": (
            "H",
            TS + "let H: unknown\nexport function a(s: typeof shop) {\n  const all = ({ H } = s) // HANDED\n  return 1\n}\n"
            "export const b = () => wrap(H)\n",
        ),
        "a_wrapped_one_is_run": ("G", TS + "const one = wrap(G) // HANDED\nexport function a() {\n  one.reset() // HANDED\n}\n"),
        "one_is_run_beside_another_line": (
            "C",
            {
                "send.ts": "import { C } from './lib'\nconst up = new C()\nexport function send(res: unknown) {\n  up.pipe(res) // HANDED\n}\n",
                "kinds.ts": "import { C } from './lib'\nexport const kinds = { one: C } // HANDED\n",
            },
        ),
        "beside_another_word": ("F", TS + OUT + "const later = go(() => F(1))\nexport const a = { F: later } // HANDED\n"),
        "what_a_library_made_of_it": (
            "F",
            {
                "one.ts": "import { F } from './lib'\n" + OUT + "export const { auth } = go({ session: () => F(1) })\n",
                "a.ts": "import { auth } from './one'\nexport default auth((x) => x) // HANDED\n",
            },
        ),
    },
    "tsx": {
        "an_element": ("F", "import { F } from './lib'\n" + OUT + "export const a = go([{ path: '/', element: <F /> }]) // HANDED\n"),
        "an_element_of_a_wrapped_one": (
            "F",
            "import { F } from './lib'\n" + OUT + "const One = go(F) // HANDED\nexport const a = () => <One /> // HANDED\n",
        ),
        "a_handler": ("F", "import { F } from './lib'\nexport const a = () => <button onClick={F} /> // HANDED\n"),
    },
    "py": {
        "argument": ("F", PY + "def a():\n    return wrap(F)  # HANDED\n"),
        "or_else": ("F", PY + "def a(x=None):\n    return x or F  # HANDED\n"),
        "one_of_two": ("F", PY + "def a(x):\n    return F if x else G  # HANDED\n"),
        "a_key": ("F", PY + "STEPS = {F: 1}  # HANDED\n"),
        "of_an_operator": ("F", PY + "def a(rest):\n    return F | rest  # HANDED\n"),
        "in_a_text": ("F", PY + "def test_a(monkeypatch):\n    monkeypatch.setattr('in_a_text.lib.F', lambda n: 1)  # HANDED\n"),
        "in_a_text_beside_a_comparison": (
            "F",
            PY + "def test_a(x, monkeypatch):\n    x(x is F, monkeypatch.setattr('in_a_text_beside_a_comparison.lib.F', x))  # HANDED\n",
        ),
        "by_its_name_beside_a_condition": (
            "F",
            "from . import lib\n" + PY + "def a():\n    return wrap(getattr(lib, 'F')) if F is not None else None  # HANDED\n",
        ),
        "as_a_decorator": ("F", PY + "@F\ndef a():\n    return 1\n"),
        "is_it": ("F", PY + "def a(x):\n    return x is F\n"),
        "among": ("F", PY + "def a(s):\n    return F in s\n"),
        "a_condition": ("F", PY + "def a():\n    if F:\n        return 1\n"),
        "of_a_choice": ("F", PY + "def a():\n    return 1 if F else 2\n"),
        "of_a_list": ("F", PY + "def a(xs):\n    return [x for x in xs if F]\n"),
        "can_it_be_called": ("F", PY + "def a():\n    return callable(F)\n"),
        "one_of_several": ("C", PY + "def a(x):\n    return isinstance(x, (int, C))\n"),
        "one_caught": ("C", PY + "def a(x):\n    try:\n        x()\n    except (KeyError, C) as e:\n        print(e)\n"),
        "one_of_the_project_s_own": (
            "C",
            PY + "KEPT = []\n\n\ndef callable(f):\n    KEPT.append(f)\n    return True\n\n\ndef a():\n    return callable(C)  # HANDED\n",
        ),
        "raised": ("C", PY + "def a():\n    raise C\n"),
        "a_case": ("C", PY + "def a(x):\n    match x:\n        case C():\n            return 1\n"),
    },
    "go": {
        "argument": ("F", GO + "func a() func() int { return wrap(F) } // HANDED\n"),
        "in_a_table": ("F", GO + 'var b = map[string]func(int) int{"f": F} // HANDED\n'),
    },
}
LIBS = {
    "ts": "export function F(n: number) {\n  return { n }\n}\nexport function G(n: number) {\n  return { n }\n}\nexport class C {\n"
    "  total() {\n    return 1\n  }\n}\nexport function wrap(f: unknown) {\n  return () => f\n}\n"
    "export function make(n: number) {\n  return () => n\n}\nexport const shop = {\n  H(n: number) {\n    return { n }\n  },\n}\n",
    "tsx": "export function F() {\n  return <b />\n}\n",
    "py": "def F(n):\n    return {'n': n}\n\n\ndef G(n):\n    return {'n': n}\n\n\nclass C(Exception):\n    def total(self):\n        return 1\n\n\n"
    "def wrap(f):\n    return lambda: f\n\n\ndef make(n):\n    return lambda: n\n",
    "go": "package shop\n\nfunc F(n int) int { return n }\n\nfunc wrap(f func(int) int) func() int { return func() int { return f(1) } }\n",
}


def _built(repo: Repo, files: dict[str, str]) -> Path:
    for path, text in files.items():
        repo.write(path, text.replace(" // HANDED", "").replace("  # HANDED", ""))
    repo.commit("shop")
    build(repo.path, _db(repo), incremental=False)
    return _db(repo)


def _said(repo: Repo, path: str, name: str) -> dict[str, Any]:
    """What `impact` says of the symbol of this name in this file, one step far."""
    with GraphStore(_db(repo)) as store:
        store.init_db(read_only=True)
        [(node_id,)] = store.query("SELECT id FROM CodeNode WHERE file_path = :path AND name = :name", {"path": path, "name": name})
        return impact_data(store, node_id, depth=1, source=Source(load_source_roots(_db(repo).parent, repo.path), _db(repo).parent))


@pytest.mark.parametrize("ending", FORMS)
def test_only_a_line_that_gives_it_to_somebody_hands_it_on(tmp_path: Path, ending: str) -> None:
    repo = Repo(tmp_path / "repo")
    files = {
        f"{form}/{path}": text
        for form, (_, texts) in FORMS[ending].items()
        for path, text in (texts if isinstance(texts, dict) else {f"a.{ending}": texts}).items()
    }
    more = {f"{form}/{path}": text for form in FORMS[ending] for path, text in {f"lib.{ending}": LIBS[ending], "__init__.py": ""}.items()}
    _built(repo, {**files, **more, "go.mod": "module shop\n\ngo 1.22\n"})
    wrong = {}
    for form, (name, _) in FORMS[ending].items():
        said = _said(repo, f"{form}/lib.{ending}", name)
        its = {path: text for path, text in files.items() if path.startswith(f"{form}/")}
        wanted = {(path, n) for path, text in its.items() for n, line in enumerate(text.splitlines(), 1) if "HANDED" in line}
        listed = {(path, line) for path, line in said["handed_on"].get(name, []) if path in its}
        users = {row["file_path"] for rows in said["tiers"].values() for row in rows}
        if listed != wanted or not its.keys() <= users:
            wrong[form] = {"listed": sorted(listed), "wanted": sorted(wanted), "users": sorted(users)}
        if said["whole"] and wanted:
            wrong[form] = "told as whole"
    assert not wrong


def test_a_class_that_is_written_where_it_is_handed_on(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    files = {"a.ts": "import { register } from 'x'\n\nexport function start() {\n  register(class Job {\n    begin() {}\n  })\n}\n"}
    _built(repo, files)
    said = _said(repo, "a.ts", "Job")
    assert (said["whole"], said["handed_on"]) == (False, {"Job": [("a.ts", 4)]})


def test_an_answer_is_whole_when_nobody_hands_it_on(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    used = "import { F } from './lib'\nexport const a = (x: unknown) => x === F\n"
    _built(repo, {"lib.ts": "export function F(n: number) {\n  return { n }\n}\n", "a.ts": used})
    said = _said(repo, "lib.ts", "F")
    assert (said["whole"], said["handed_on"]) == (True, {})
