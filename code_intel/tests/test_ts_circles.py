"""A variable that is set from itself, ``wait = wait.info("...")``: its type comes to rest, however often the code does so."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages import ts_calls

CLASS = "class A { go() {} on() { return new A() } }\n"
FORMS = {  # what is there first, and a line that sets it again: ``#`` is another number in each
    "package": ('import wheel from "wheel"\nlet v = wheel().start()\n', "v = v.m#('a')"),
    "package, set later": ('import wheel from "wheel"\nlet v\nfunction first() { v = wheel() }\n', "v = v.m#('a')"),
    "package, made anew": ('import { Wheel } from "wheel"\nlet v = Wheel\n', "v = new v.M#()"),
    "package in a list": ('import wheel from "wheel"\nlet v = [wheel()]\n', "v = [v[0].m#()]"),
    "package in an object": ('import wheel from "wheel"\nlet v = { w: wheel() }\n', "v = { w: v.w.m#() }"),
    "two of a package": ('import wheel from "wheel"\nlet v = wheel(), w = wheel()\n', "v = w.a#(); w = v.b#()"),
    "list in a list": (CLASS + "let v = [new A()]\n", "v = [v, new A()]"),
    "object": (CLASS + "let v = { next: null, a: new A() }\n", "v = { next: v, a: new A(), n#: 1 }"),
    "spread": (CLASS + "let v = { a: new A() }\n", "v = { ...v, old: v, n#: { b: new A() } }"),
    "promise": (CLASS + "let v = Promise.resolve(new A())\n", "v = Promise.resolve(v)"),
    "list, mapped": (CLASS + "let v = [new A()]\n", "v = v.map((x) => ({ x, k: # }))"),
    "class": (CLASS + "let v = new A()\n", "v = v.on()"),
}


@pytest.fixture
def widest(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many types a value has at most. A build that goes on for ever ends here."""
    seen, agreed = [0], ts_calls._agreed

    def counted(types: list[Any]) -> Any:
        ty = agreed(types)
        seen[0] = max(seen[0], len(ty[1]) if ty is not None and ty[0] == "one of" else 1)
        assert seen[0] < 100, "the types grow"
        return ty

    monkeypatch.setattr(ts_calls, "_agreed", counted)
    return seen


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("file", ["steps.ts", "steps.js"])
def test_a_type_has_no_more_parts_than_the_code_has_places(tmp_path: Path, widest: list[int], form: str, file: str) -> None:
    first, again = FORMS[form]
    inside = "".join(f"export function f{i}() {{ {again.replace('#', str(i))} }}\n" for i in range(9))
    in_turn = "export function all() {\n" + "".join(f"  {again.replace('#', str(i))}\n" for i in range(9, 18)) + "}\n"
    build_graph(tmp_path, {file: f"{first}{inside}{in_turn}export function use() {{ v.go(); v[0].go(); v.a.go() }}\n"})
    assert widest[0] <= 40  # 18 lines, each on two values at most, and what stands there first


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("line", ["if (o.k#) {{ {} }}", "if (o.k#) {{ {} }} else {{ {} }}", "if (o.k#) {{ const before = v; {} }}"])
def test_nor_where_each_line_may_run_or_not(tmp_path: Path, widest: list[int], form: str, line: str) -> None:
    """``if (o.name) query = query.where(o.name)``, and so on: each of these lines doubled the ways to what the last one finds."""
    first, again = FORMS[form]
    halves = again.replace("m#", "m#a").replace("a#", "a#a"), again.replace("m#", "m#b").replace("a#", "a#b")
    lines = "".join(f"  {line.format(*halves).replace('#', str(i))}\n" for i in range(24))
    top = "".join(each for each in first.splitlines(True) if each.startswith(("import", "class")))
    code = f"{top}export function all(o: any) {{\n{first.removeprefix(top)}{lines}  v.go(); v[0].go(); v.a.go()\n}}\n"
    build_graph(tmp_path, {"steps.ts": code})
    assert widest[0] <= 60  # 24 lines, each with two values at most, and what stands there first


def _called(tmp_path: Path, code: str) -> set[tuple[str, bool]]:
    calls = (e for e in build_graph(tmp_path, {"a.ts": CLASS + code}).iter_edges() if e.type == EdgeType.CALLS)
    return {(e.target_id.split(":")[1], e.confidence >= 0.7) for e in calls if e.source_id == "a.ts:use:Function" and ".go:" in e.target_id}


def test_a_circle_keeps_what_does_not_go_on(tmp_path: Path, widest: list[int]) -> None:
    assert _called(tmp_path / "1", "let v: any\nexport function use() { v = v || new A(); v.go() }") == {("A.go", True)}
    assert _called(tmp_path / "2", "let v = new A()\nfunction more() { v = v.on() }\nexport function use() { v.go() }") == {("A.go", True)}


@pytest.mark.parametrize("kept", ["client = client || axios.create()", "client ??= axios.create()", "if (!client) client = axios.create()"])
def test_a_client_that_is_made_once_is_still_known(tmp_path: Path, kept: str) -> None:
    """``axios.create()`` stands in a circle there, too, and says who sends the request."""
    code = f'import axios from "axios"\nlet client\nexport function use() {{ {kept}; return client.get("/items") }}\n'
    found = _origins(tmp_path, code)
    assert found == {("axios", "default.create().get")}


def _origins(tmp_path: Path, code: str) -> set[tuple[str, str] | None]:
    """What the calls of ``client.get`` come from."""
    found: set[tuple[str, str] | None] = set()
    real: Callable[[Any, Any], Any] = ts_calls._Walker.origin

    def noted(self: Any, call: Any) -> Any:
        origin = real(self, call)
        if b"client.get(" in (call.text or b"")[:11]:
            found.add(origin)
        return origin

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ts_calls._Walker, "origin", noted)
        build_graph(tmp_path, {"api.js": code})
    return found
